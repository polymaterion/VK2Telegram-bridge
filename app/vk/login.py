"""CLI входа: python -m app.vk.login. Выполняется при остановленном приложении.

В Docker запускается через `docker compose exec login ...`: контейнер с VNC живёт сам по себе,
поэтому обрыв и повторный запуск скрипта не рвут VNC-соединение.
"""
from __future__ import annotations

import asyncio
import sys
import time

from app.config import load_vk_paths
from app.vk.auth import (
    JS_DUMP_LOCALSTORAGE,
    TokenStore,
    check_token,
    clear_stale_profile_locks,
    find_token,
    is_challenge,
    launch_kwargs,
    page_location,
    parse_tokens,
    pass_challenge,
    storage_summary,
)

LOGIN_TIMEOUT_SEC = 900
MAX_LAUNCHES = 5
STATUS_EVERY_SEC = 30


async def _session(p, profile_dir: str, store: TokenStore, t_end: float) -> str:
    """Одно открытие браузера. Возвращает ok / closed / timeout / error."""
    cleared = clear_stale_profile_locks(profile_dir)
    if cleared:
        print(f"Удалены устаревшие блокировки профиля Chromium: {', '.join(cleared)}")
    try:
        ctx = await p.chromium.launch_persistent_context(
            profile_dir, headless=False, timeout=60000, **launch_kwargs(False, login_window=True)
        )
    except Exception as e:
        print(f"Не удалось запустить Chromium: {type(e).__name__}: {str(e)[:400]}")
        return "error"

    closed = {"v": False}
    ctx.on("close", lambda *_: closed.update(v=True))
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    try:
        await page.goto("https://vk.ru/", wait_until="domcontentloaded", timeout=90000)
    except Exception as e:
        print(f"vk.ru грузится медленно ({type(e).__name__}); обновите страницу в окне (F5).")
    print("Войдите в аккаунт ВК в открывшемся окне и не закрывайте его.")

    t0 = time.monotonic()
    last_note = -STATUS_EVERY_SEC
    challenge_tried = False
    while time.monotonic() < t_end:
        if closed["v"]:
            return "closed"
        try:
            on_challenge = is_challenge(page.url)
        except Exception:
            on_challenge = False
        if on_challenge and not challenge_tried:
            challenge_tried = True
            print("ВК показал проверку браузера (challenge.html): нажимаю «Продолжить»...")
            passed = await pass_challenge(page)
            print("Проверка пройдена." if passed else
                  "Автоматически пройти не удалось: нажмите «Продолжить» или пройдите капчу в окне VNC.")
        elif not on_challenge:
            challenge_tried = False
        ls = None
        try:
            ls = await page.evaluate(JS_DUMP_LOCALSTORAGE)
        except Exception:
            pass
        info = find_token(ls) if ls is not None else None
        verdict = None
        if info:
            verdict = await check_token(info.token)
            if verdict == "OK":
                store.save(info.token)
                print("Токен найден и принят ВК. Закрепляю сессию в профиле (5 с)...")
                await asyncio.sleep(5)
                await ctx.close()
                return "ok"
        elapsed = time.monotonic() - t0
        if elapsed - last_note >= STATUS_EVERY_SEC:
            last_note = elapsed
            if on_challenge:
                state = "проверка браузера ВК: нажмите «Продолжить» в окне"
            elif info:
                state = f"авторизованный, но ВК его не принял ({verdict})"
            elif ls and parse_tokens(ls):
                state = "анонимный (вход ещё не завершён)"
            else:
                state = "нет"
            try:
                where = page_location(page.url)
            except Exception:
                where = "?"
            print(f"  ... {int(elapsed)} с | страница: {where} | токен в localStorage: {state}")
        await asyncio.sleep(2)

    if ls:
        print("Сводка localStorage на момент таймаута:", storage_summary(ls))
    await ctx.close()
    return "timeout"


async def login(token_file: str, profile_dir: str) -> int:
    from playwright.async_api import async_playwright

    store = TokenStore(token_file)
    t_end = time.monotonic() + LOGIN_TIMEOUT_SEC
    async with async_playwright() as p:
        for launch in range(1, MAX_LAUNCHES + 1):
            status = await _session(p, profile_dir, store, t_end)
            if status == "ok":
                print(f"Готово: токен сохранён в {token_file}. Теперь запустите сервис.")
                return 0
            if status == "timeout":
                print("Время вышло (15 минут): вход не завершён.")
                return 2
            reason = "окно браузера закрылось" if status == "closed" else "Chromium не запустился"
            if launch < MAX_LAUNCHES:
                print(f"{reason}; открываю браузер заново ({launch}/{MAX_LAUNCHES - 1})...")
                await asyncio.sleep(3)
    print("Не удалось удержать окно браузера открытым. Запустите `diagnose` и пришлите вывод.")
    return 2


def main() -> None:
    token_file, profile_dir = load_vk_paths()
    sys.exit(asyncio.run(login(token_file, profile_dir)))


if __name__ == "__main__":
    main()
