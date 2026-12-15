"""Async-клиент API ВК (раздел 4.1, FR-1, FR-3)."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

import httpx

from app.constants import (
    HISTORY_COUNT,
    TOKEN_REFRESH_MAX_FAILURES,
    TOKEN_REFRESH_PAUSES_SEC,
    VK_API_URL,
    VK_API_VERSION,
    VK_AUTH_ERROR_CODES,
    VK_FLOOD_ERROR_CODE,
    VK_HEADERS,
    VK_MIN_CALL_INTERVAL_SEC,
    VK_RATE_ERROR_CODE,
)
from app.vk.auth import TokenStore
from app.vk.models import VkMessage, parse_history

logger = logging.getLogger(__name__)


class VkError(Exception):
    def __init__(self, code: int, msg: str) -> None:
        super().__init__(f"VK error {code}: {msg}")
        self.code = code
        self.msg = msg


class TokenExpired(Exception):
    """Токен недействителен, и обновить его не удалось. `reason` — что именно пошло не так."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason or "токен ВК недействителен, обновить не удалось")
        self.reason = reason


def is_auth_error(code: object, msg: str) -> bool:
    """Ошибки авторизации: 5 и 1110 (ТЗ), а также 15 «Access denied: token required»."""
    if code in VK_AUTH_ERROR_CODES:
        return True
    return code == 15 and "token" in msg.lower()


class VkApi:
    def __init__(
        self,
        store: TokenStore,
        refresher: Any,
        client: httpx.AsyncClient | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        min_interval: float = VK_MIN_CALL_INTERVAL_SEC,
    ) -> None:
        self._store = store
        self._refresher = refresher
        self._own_client = client is None
        self._client = client or httpx.AsyncClient(headers=VK_HEADERS, timeout=30)
        self._sleep = sleep
        self._clock = clock
        self._min_interval = min_interval
        self._pace_lock = asyncio.Lock()
        self._last_start: float | None = None
        self._refresh_lock = asyncio.Lock()
        self._refresh_failures = 0
        self._last_auth_error = ""      # последняя ошибка авторизации от ВК
        self._last_refresh_error = ""   # почему не удалось обновить токен

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    # ---- низкий уровень ----

    async def _pace(self) -> None:
        async with self._pace_lock:
            now = self._clock()
            if self._last_start is not None:
                wait = self._last_start + self._min_interval - now
                if wait > 0:
                    await self._sleep(wait)
                    now = self._clock()
            self._last_start = now

    async def _post(self, method: str, params: dict[str, Any], token: str) -> dict:
        await self._pace()
        data = {k: v for k, v in params.items() if v is not None}
        data["access_token"] = token
        data["v"] = VK_API_VERSION
        resp = await self._client.post(VK_API_URL.format(method=method), data=data)
        try:
            body = resp.json()
        except ValueError as e:
            raise VkError(-1, f"ответ не JSON (HTTP {resp.status_code})") from e
        if not isinstance(body, dict):
            raise VkError(-1, "неожиданный формат ответа")
        return body

    async def _on_auth_error(self, stale: str | None) -> None:
        """Обновление токена под единым замком: параллельные вызовы ждут одного обновления."""
        async with self._refresh_lock:
            current = self._store.token
            if current and current != stale:
                return  # токен уже обновила другая корутина
            if self._refresh_failures >= TOKEN_REFRESH_MAX_FAILURES:
                parts = [p for p in (self._last_refresh_error,
                                     f"ответ ВК: {self._last_auth_error}" if self._last_auth_error else "") if p]
                raise TokenExpired("; ".join(parts))
            self._refresh_failures += 1
            pause = TOKEN_REFRESH_PAUSES_SEC[min(self._refresh_failures, len(TOKEN_REFRESH_PAUSES_SEC)) - 1]
            if pause:
                logger.info("пауза %s с перед повторным обновлением токена", pause)
                await self._sleep(pause)
            try:
                new_token = await self._refresher.refresh()
            except TokenExpired:
                raise
            except Exception as e:
                self._last_refresh_error = getattr(e, "reason", None) or f"{type(e).__name__}: {e}"
                logger.warning("обновление токена не удалось (%d/%d): %s",
                               self._refresh_failures, TOKEN_REFRESH_MAX_FAILURES, self._last_refresh_error)
                return
            self._last_refresh_error = ""
            if new_token:
                self._store.token = new_token

    async def call(self, method: str, **params: Any) -> Any:
        rate_retries = 0
        flood_retries = 0
        while True:
            token = self._store.token
            if not token:
                await self._on_auth_error(token)
                continue
            body = await self._post(method, params, token)
            if "response" in body:
                self._refresh_failures = 0
                return body["response"]
            err = body.get("error") or {}
            code = err.get("error_code")
            msg = str(err.get("error_msg", ""))
            if code == VK_RATE_ERROR_CODE:
                rate_retries += 1
                if rate_retries > 3:
                    raise VkError(code, msg)
                await self._sleep(1.5 * rate_retries)
                continue
            if code == VK_FLOOD_ERROR_CODE:
                flood_retries += 1
                if flood_retries > 3:
                    raise VkError(code, msg)
                await self._sleep(min(5.0 * 2 ** (flood_retries - 1), 60.0))
                continue
            if is_auth_error(code, msg):
                self._last_auth_error = f"{code} {msg}"
                await self._on_auth_error(token)
                continue
            raise VkError(code if isinstance(code, int) else -1, msg)

    # ---- методы ----

    async def get_history(self, peer_id: int, count: int = HISTORY_COUNT) -> list[VkMessage]:
        resp = await self.call(
            "messages.getHistory", peer_id=peer_id, count=count, offset=0, rev=0, extended=0
        )
        return parse_history(resp)

    async def get_long_poll_server(self) -> dict:
        return await self.call("messages.getLongPollServer", need_pts=1, lp_version=3)

    async def get_self_id(self) -> int:
        resp = await self.call("users.get")
        return int(resp[0]["id"])

    async def get_user_name(self, user_id: int) -> str:
        resp = await self.call("users.get", user_ids=user_id)
        user = resp[0]
        return f"{user.get('first_name', '')} {user.get('last_name', '')}".strip()

    async def get_group_name(self, group_id: int) -> str:
        resp = await self.call("groups.getById", group_id=group_id)
        items = resp.get("groups") if isinstance(resp, dict) else resp
        return str(items[0]["name"])

    async def get_conversation(self, peer_id: int) -> dict | None:
        """messages.getConversationsById: описание беседы или None, если аккаунту она недоступна."""
        resp = await self.call("messages.getConversationsById", peer_ids=peer_id, extended=0)
        items = resp.get("items") if isinstance(resp, dict) else None
        return items[0] if items else None
