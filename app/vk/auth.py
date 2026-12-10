"""Токен ВК: хранилище, чтение из Chromium-профиля, обновление (раздел 4.3)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from app.constants import VK_API_URL, VK_API_VERSION, VK_HEADERS

logger = logging.getLogger(__name__)

KEY_MARK = "web_token:login:auth"
CHROME_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    # меньше признаков автоматизации: в проверке на живом ВК вход с этими
    # флагами не сбрасывался (отклонение от ТЗ, см. README)
    "--disable-blink-features=AutomationControlled",
]
JS_DUMP_LOCALSTORAGE = (
    "() => { const o = {}; for (let i = 0; i < localStorage.length; i++)"
    " { const k = localStorage.key(i); o[k] = localStorage.getItem(k); } return o; }"
)


class RefreshError(Exception):
    """Не удалось получить рабочий токен из браузера."""


def launch_kwargs() -> dict:
    return {"args": list(CHROME_ARGS), "ignore_default_args": ["--enable-automation"]}


def _dig(obj, name: str) -> str | None:
    if isinstance(obj, dict):
        if isinstance(obj.get(name), str) and obj[name]:
            return obj[name]
        for value in obj.values():
            found = _dig(value, name)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _dig(value, name)
            if found:
                return found
    return None


def extract_token(local_storage: dict[str, str]) -> str | None:
    """Токен из localStorage: ключ содержит `web_token:login:auth`, значение — JSON."""
    for key, raw in local_storage.items():
        if KEY_MARK not in key:
            continue
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        token = _dig(data, "access_token")
        if token:
            return token
    return None


class TokenStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.token: str | None = None

    def load(self) -> str | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.token = data.get("access_token") or None
        except (OSError, ValueError, AttributeError):
            self.token = None
        return self.token

    def save(self, token: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps({"access_token": token}), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        self.token = token


async def validate_token(token: str, client: httpx.AsyncClient | None = None) -> bool:
    """Токен принят ВК и принадлежит реальному пользователю (users.get)."""
    own = client is None
    client = client or httpx.AsyncClient(headers=VK_HEADERS, timeout=20)
    try:
        resp = await client.post(
            VK_API_URL.format(method="users.get"),
            data={"access_token": token, "v": VK_API_VERSION},
        )
        body = resp.json().get("response")
        return isinstance(body, list) and bool(body) and "id" in body[0]
    except (httpx.HTTPError, ValueError, AttributeError):
        return False
    finally:
        if own:
            await client.aclose()


class TokenRefresher:
    """Открывает headless Chromium с постоянным профилем и берёт токен из localStorage."""

    def __init__(
        self,
        store: TokenStore,
        profile_dir: str | Path,
        *,
        timeout: float = 30.0,
        poll_interval: float = 2.0,
        validate: Callable[[str], Awaitable[bool]] = validate_token,
    ) -> None:
        self._store = store
        self._profile_dir = str(profile_dir)
        self._timeout = timeout
        self._poll = poll_interval
        self._validate = validate
        self._lock = asyncio.Lock()  # профиль Chromium открывает один процесс за раз

    async def refresh(self) -> str:
        async with self._lock:
            token = await self._read_from_browser()
            if not await self._validate(token):
                raise RefreshError("ВК не принял токен, полученный из браузера")
            self._store.save(token)
            logger.info("токен ВК обновлён")
            return token

    async def _read_from_browser(self) -> str:
        from playwright.async_api import async_playwright  # импорт здесь: тесты без браузера

        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(
                self._profile_dir, headless=True, **launch_kwargs()
            )
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                try:
                    await page.goto("https://vk.ru/", wait_until="domcontentloaded", timeout=45000)
                except Exception as e:  # страница может грузиться долго, токен читаем всё равно
                    logger.warning("vk.ru грузится медленно: %s", type(e).__name__)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + self._timeout
                while True:
                    try:
                        token = extract_token(await page.evaluate(JS_DUMP_LOCALSTORAGE))
                    except Exception:
                        token = None
                    if token:
                        return token
                    if loop.time() >= deadline:
                        raise RefreshError("токен не найден в localStorage за отведённое время")
                    await asyncio.sleep(self._poll)
            finally:
                await ctx.close()
