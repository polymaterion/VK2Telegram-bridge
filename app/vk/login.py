"""CLI входа: python -m app.vk.login — один раз, при остановленном приложении."""
from __future__ import annotations

import asyncio
import logging
import sys
import time

from app.config import load_vk_paths
from app.vk.auth import (
    JS_DUMP_LOCALSTORAGE,
    TokenStore,
    extract_token,
    launch_kwargs,
    validate_token,
)

LOGIN_TIMEOUT_SEC = 900
logger = logging.getLogger("login")


async def login(token_file: str, profile_dir: str) -> int:
    from playwright.async_api import async_playwright

    store = TokenStore(token_file)
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(profile_dir, headless=False, **launch_kwargs())
        closed = {"v": False}
        ctx.on("close", lambda *_: closed.update(v=True))
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.goto("https://vk.ru/", wait_until="domcontentloaded", timeout=90000)
        except Exception as e:
            print(f"vk.ru грузится медленно ({type(e).__name__}); обновите страницу в окне (Cmd/Ctrl+R).")
        print("Войдите в аккаунт ВК в открывшемся окне и НЕ закрывайте его. Жду до 15 минут...")
        t0 = time.monotonic()
        last_note = 0.0
        while time.monotonic() - t0 < LOGIN_TIMEOUT_SEC:
            if closed["v"]:
                print("Окно закрыто до завершения входа. Запустите вход ещё раз.")
                return 2
            token = None
            try:
                token = extract_token(await page.evaluate(JS_DUMP_LOCALSTORAGE))
            except Exception:
                pass
            if token and await validate_token(token):
                store.save(token)
                print("Токен найден и принят ВК. Закрепляю сессию в профиле (5 с)...")
                await asyncio.sleep(5)
                await ctx.close()
                print(f"Готово: токен сохранён в {token_file}. Теперь запустите сервис.")
                return 0
            if time.monotonic() - last_note > 30:
                last_note = time.monotonic()
                state = "есть, но ВК его не принял" if token else "нет"
                print(f"  ... жду вход ({int(last_note - t0)} с), токен в localStorage: {state}")
            await asyncio.sleep(2)
        print("Время вышло (15 минут): вход не завершён.")
        await ctx.close()
        return 2


def main() -> None:
    token_file, profile_dir = load_vk_paths()
    sys.exit(asyncio.run(login(token_file, profile_dir)))


if __name__ == "__main__":
    main()
