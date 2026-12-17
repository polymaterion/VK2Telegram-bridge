"""Токен ВК: хранилище, чтение из Chromium-профиля, обновление (раздел 4.3 ТЗ)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

from app.constants import VK_API_URL, VK_API_VERSION, VK_HEADERS

logger = logging.getLogger(__name__)

KEY_MARK = "web_token:login:auth"
CHROME_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
]
LOGIN_WINDOW_ARGS = ["--window-size=1366,768", "--window-position=0,0"]
# Chromium хранит блокировку профиля как симлинк «имя_хоста-PID». В Docker имя хоста у каждого
# контейнера своё, поэтому после аварийной остановки (SIGKILL, обрыв терминала, OOM) блокировка
# остаётся и следующий запуск считает профиль занятым «другим компьютером».
PROFILE_LOCKS = ("SingletonLock", "SingletonCookie", "SingletonSocket")
JS_DUMP_LOCALSTORAGE = (
    "() => { const o = {}; for (let i = 0; i < localStorage.length; i++)"
    " { const k = localStorage.key(i); o[k] = localStorage.getItem(k); } return o; }"
)
JS_REMOVE_TOKEN_KEYS = (
    "(mark) => { let n = 0; for (let i = localStorage.length - 1; i >= 0; i--)"
    " { const k = localStorage.key(i); if (k && k.includes(mark)) { localStorage.removeItem(k); n++; } } return n; }"
)


class RefreshError(Exception):
    """Не удалось получить рабочий токен из браузера. `reason` — понятная причина."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------- разбор localStorage

@dataclass
class TokenInfo:
    token: str
    key: str
    user_id: int | None
    logout_hash_len: int
    expires: float | None

    @property
    def authorized(self) -> bool:
        """Анонимный токен (user_id == 0) — это не вход в аккаунт. Неизвестный user_id не отбрасываем."""
        return self.user_id is None or self.user_id > 0


def _dig(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        if name in obj and obj[name] not in (None, ""):
            return obj[name]
        for value in obj.values():
            found = _dig(value, name)
            if found not in (None, ""):
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _dig(value, name)
            if found not in (None, ""):
                return found
    return None


def _to_int(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def parse_tokens(local_storage: dict[str, str]) -> list[TokenInfo]:
    """Все токены под ключами `<id>:web_token:login:auth` (с разбором user_id и logout_hash)."""
    result: list[TokenInfo] = []
    for key, raw in local_storage.items():
        if KEY_MARK not in key:
            continue
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        token = _dig(data, "access_token")
        if not isinstance(token, str) or not token:
            continue
        user_id = _to_int(_dig(data, "user_id"))
        if user_id is None:
            prefix = re.match(r"(\d+):", key)
            user_id = int(prefix.group(1)) if prefix else None
        logout_hash = _dig(data, "logout_hash")
        expires = _dig(data, "expires")
        result.append(TokenInfo(
            token=token,
            key=key,
            user_id=user_id,
            logout_hash_len=len(logout_hash) if isinstance(logout_hash, str) else 0,
            expires=float(expires) if isinstance(expires, (int, float)) else None,
        ))
    return result


def find_token(local_storage: dict[str, str]) -> TokenInfo | None:
    """Лучший токен авторизованного пользователя; анонимные токены игнорируются."""
    candidates = [t for t in parse_tokens(local_storage) if t.authorized]
    if not candidates:
        return None
    return max(candidates, key=lambda t: (t.logout_hash_len > 0, t.expires or 0))


def extract_token(local_storage: dict[str, str]) -> str | None:
    info = find_token(local_storage)
    return info.token if info else None


# ---------------------------------------------------------------- хранилище токена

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


# ---------------------------------------------------------------- проверка токена

def describe_vk_result(body: Any) -> str:
    """'OK' для ответа users.get авторизованного пользователя, иначе «ошибка <код>: <текст>»."""
    resp = body.get("response") if isinstance(body, dict) else None
    if isinstance(resp, list) and resp and isinstance(resp[0], dict) and "id" in resp[0]:
        return "OK"
    err = body.get("error", {}) if isinstance(body, dict) else {}
    return f"ошибка {err.get('error_code')}: {err.get('error_msg')}"


async def check_token(token: str, client: httpx.AsyncClient | None = None) -> str:
    """users.get с токеном: 'OK' или причина отказа (без самого токена)."""
    own = client is None
    client = client or httpx.AsyncClient(headers=VK_HEADERS, timeout=20)
    try:
        resp = await client.post(
            VK_API_URL.format(method="users.get"),
            data={"access_token": token, "v": VK_API_VERSION},
        )
        return describe_vk_result(resp.json())
    except (httpx.HTTPError, ValueError) as e:
        return f"ошибка сети: {type(e).__name__}"
    finally:
        if own:
            await client.aclose()


async def validate_token(token: str, client: httpx.AsyncClient | None = None) -> bool:
    return await check_token(token, client) == "OK"


# ---------------------------------------------------------------- профиль Chromium

def launch_kwargs(headless: bool, *, login_window: bool = False) -> dict:
    """Параметры запуска. Для headless берём полный Chromium (channel="chromium"), а не
    chromium-headless-shell: иначе браузер при обновлении токена — не тот, которым входили."""
    args = list(CHROME_ARGS)
    if login_window:
        args += LOGIN_WINDOW_ARGS
    kwargs: dict[str, Any] = {"args": args, "ignore_default_args": ["--enable-automation"]}
    if headless:
        kwargs["channel"] = "chromium"
    if login_window:
        kwargs["no_viewport"] = True
    return kwargs


def inspect_profile_locks(profile_dir: str | Path) -> dict[str, str | None]:
    """name -> None (нет файла) или цель симлинка/«file» (для диагностики)."""
    out: dict[str, str | None] = {}
    for name in PROFILE_LOCKS:
        path = Path(profile_dir) / name
        if not os.path.lexists(path):
            out[name] = None
        else:
            try:
                out[name] = os.readlink(path)
            except OSError:
                out[name] = "file"
    return out


def clear_stale_profile_locks(profile_dir: str | Path) -> list[str]:
    """Удаляет блокировки профиля. Безопасно: профиль открывает один процесс за раз
    (в приложении — под замком, вход выполняется при остановленном приложении)."""
    removed: list[str] = []
    for name in PROFILE_LOCKS:
        path = Path(profile_dir) / name
        if os.path.lexists(path):
            try:
                path.unlink()
                removed.append(name)
            except OSError as e:
                logger.warning("не удалось удалить %s: %s", path, e)
    return removed


CHALLENGE_PATH = "challenge.html"
CONTINUE_RE = re.compile(r"^\s*(Продолжить|Continue)\s*$", re.IGNORECASE)
CHALLENGE_HINT = (
    "ВК показывает проверку браузера (challenge.html). Автоматически пройти её не удалось: "
    "откройте профиль через VNC (docker compose exec login python -m app.vk.login) "
    "и нажмите «Продолжить» или пройдите капчу вручную"
)


def is_challenge(url: str) -> bool:
    """Страница проверки браузера ВК (anti-bot): `vk.ru/challenge.html?...`."""
    return CHALLENGE_PATH in (urlparse(url or "").path or "")


async def pass_challenge(
    page: Any,
    *,
    attempts: int = 2,
    wait: float = 10.0,
    poll: float = 0.5,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """Нажимает «Продолжить» на странице проверки браузера, как это делает пользователь.

    Капчу и другие виды проверок не обходит: если страница не ушла с challenge.html, возвращает False.
    """
    for _ in range(attempts):
        if not is_challenge(page.url):
            return True
        for locator in (
            page.get_by_role("button", name=CONTINUE_RE),
            page.get_by_text(CONTINUE_RE),
            page.locator("button"),
        ):
            try:
                await locator.first.click(timeout=5000)
                break
            except Exception:
                continue
        waited = 0.0
        while waited < wait:
            if not is_challenge(page.url):
                return True
            await sleep(poll)
            waited += poll
    return not is_challenge(page.url)


def page_location(url: str) -> str:
    """host+path без параметров (в адресе бывают служебные токены)."""
    parsed = urlparse(url or "")
    return f"{parsed.hostname or '?'}{parsed.path}"


async def acquire_token(
    page: Any,
    *,
    rejected: str | None,
    timeout: float = 30.0,
    poll_interval: float = 2.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> TokenInfo:
    """Ждёт в `page` токен авторизованного пользователя, отличный от `rejected`.

    Если браузер хранит тот же токен, который ВК уже отклонил, — удаляет ключ токена и
    перезагружает страницу, чтобы веб-клиент запросил новый (один раз). Причина неудачи
    возвращается в RefreshError, а не теряется.
    """
    deadline = clock() + timeout
    renewed = False
    challenge_tries = 0
    state = "в localStorage нет токена"
    while True:
        if is_challenge(getattr(page, "url", "")):
            if challenge_tries < 2:
                challenge_tries += 1
                if await pass_challenge(page, sleep=sleep):
                    logger.info("пройдена проверка браузера ВК (challenge.html)")
                    continue
            state = CHALLENGE_HINT
            if clock() >= deadline:
                raise RefreshError(f"{state}; страница: {page_location(getattr(page, 'url', ''))}")
            await sleep(poll_interval)
            continue
        try:
            ls = await page.evaluate(JS_DUMP_LOCALSTORAGE)
        except Exception as e:
            ls = None
            state = f"не удалось прочитать localStorage ({type(e).__name__})"
        if ls is not None:
            info = find_token(ls)
            if info and info.token != rejected:
                return info
            if info:  # тот же токен, который ВК отклонил
                state = "браузер хранит тот же токен, который ВК отклонил"
                if not renewed:
                    renewed = True
                    removed = await page.evaluate(JS_REMOVE_TOKEN_KEYS, KEY_MARK)
                    logger.info("принудительное обновление: удалено ключей токена: %s, страница перезагружается", removed)
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=45000)
                    except Exception as e:
                        logger.warning("перезагрузка страницы: %s", type(e).__name__)
            elif parse_tokens(ls):
                state = "в профиле только анонимный токен: сессия ВК не авторизована (нужен повторный вход)"
            else:
                state = "в localStorage нет токена авторизованного пользователя"
        if clock() >= deadline:
            raise RefreshError(f"{state}; страница: {page_location(getattr(page, 'url', ''))}")
        await sleep(poll_interval)


class TokenRefresher:
    """Открывает Chromium с постоянным профилем и берёт из localStorage токен ВК."""

    def __init__(
        self,
        store: TokenStore,
        profile_dir: str | Path,
        *,
        headless: bool = False,
        timeout: float = 45.0,
        poll_interval: float = 2.0,
        validate: Callable[[str], Awaitable[str]] = check_token,
    ) -> None:
        self._store = store
        self._profile_dir = str(profile_dir)
        self._headless = headless
        self._timeout = timeout
        self._poll = poll_interval
        self._check = validate
        self._lock = asyncio.Lock()  # профиль Chromium открывает один процесс за раз

    async def refresh(self) -> str:
        async with self._lock:
            info = await self._read_from_browser(rejected=self._store.token)
            verdict = await self._check(info.token)
            if verdict != "OK":
                raise RefreshError(
                    f"ВК не принял токен из браузера (users.get: {verdict}); "
                    f"user_id>0: {info.authorized}, logout_hash: {info.logout_hash_len} симв."
                )
            self._store.save(info.token)
            logger.info("токен ВК обновлён")
            return info.token

    def _effective_headless(self) -> bool:
        if not self._headless and sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
            logger.warning("DISPLAY не задан: Chromium запускается в headless-режиме")
            return True
        return self._headless

    async def _read_from_browser(self, *, rejected: str | None) -> TokenInfo:
        from playwright.async_api import async_playwright  # импорт здесь: тесты без браузера

        cleared = clear_stale_profile_locks(self._profile_dir)
        if cleared:
            logger.warning("удалены устаревшие блокировки профиля Chromium: %s", ", ".join(cleared))
        headless = self._effective_headless()
        async with async_playwright() as p:
            try:
                ctx = await p.chromium.launch_persistent_context(
                    self._profile_dir, headless=headless, timeout=60000, **launch_kwargs(headless)
                )
            except Exception as e:
                raise RefreshError(f"не удалось запустить Chromium: {type(e).__name__}: {str(e)[:300]}") from e
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                try:
                    await page.goto("https://vk.ru/", wait_until="domcontentloaded", timeout=45000)
                except Exception as e:  # страница может грузиться долго, токен читаем всё равно
                    logger.warning("vk.ru грузится медленно: %s", type(e).__name__)
                return await acquire_token(
                    page, rejected=rejected, timeout=self._timeout, poll_interval=self._poll
                )
            finally:
                await ctx.close()


def storage_summary(local_storage: dict[str, str]) -> dict:
    """Безопасная сводка localStorage: без значений токенов, цифры в ключах замаскированы."""
    tokens = []
    for t in parse_tokens(local_storage):
        entry: dict[str, Any] = {
            "key": re.sub(r"\d+", "N", t.key),
            "authorized": t.authorized,
            "user_id_positive": bool(t.user_id and t.user_id > 0),
            "logout_hash_len": t.logout_hash_len,
        }
        if t.expires:
            ts = t.expires / 1000 if t.expires > 1e12 else t.expires
            entry["hours_to_expires"] = round((ts - time.time()) / 3600, 1)
        tokens.append(entry)
    return {
        "keys_total": len(local_storage),
        "token_like_keys": sorted({re.sub(r"\d+", "N", k) for k in local_storage
                                   if "token" in k.lower() or "auth" in k.lower()})[:20],
        "web_tokens": tokens,
    }
