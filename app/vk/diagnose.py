"""python -m app.vk.diagnose — факты о сессии ВК и окружении (без секретов).

Отделяет подтверждённые причины от предположений: показывает, авторизован ли профиль,
принимает ли ВК токен, не осталось ли блокировок профиля, одинаковы ли IP у Python и браузера,
какие куки сессионные (теряются при закрытии браузера), и что даёт принудительное обновление токена.

  docker compose run --rm app python -m app.vk.diagnose            # профиль и токен
  docker compose run --rm app python -m app.vk.diagnose --force-renew
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import socket
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import load_vk_paths
from app.constants import VK_BROWSER_UA
from app.vk.auth import (
    JS_DUMP_LOCALSTORAGE,
    JS_REMOVE_TOKEN_KEYS,
    KEY_MARK,
    check_token,
    clear_stale_profile_locks,
    describe_vk_result,
    find_token,
    inspect_profile_locks,
    is_challenge,
    launch_kwargs,
    page_location,
    pass_challenge,
    storage_summary,
)

VK_COOKIE_DOMAINS = ("vk.ru", "vk.com", "userapi")


def fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:8]


def mask_ip(ip: str | None) -> str | None:
    if not ip:
        return None
    if ":" in ip:
        return ":".join(ip.split(":")[:2]) + ":…"
    return ".".join(ip.split(".")[:2]) + ".x.x"


def summarize_cookies(cookies: list[dict], now: float | None = None) -> dict:
    """Какие куки ВК переживут закрытие браузера (persistent) и какие нет (session)."""
    now = now if now is not None else time.time()
    vk = [c for c in cookies if any(d in (c.get("domain") or "") for d in VK_COOKIE_DOMAINS)]
    persistent = [c for c in vk if (c.get("expires") or -1) > 0]
    auth_like = []
    for c in vk:
        name = c.get("name", "")
        if name.lower().startswith("remix") or "sid" in name.lower():
            exp = c.get("expires") or -1
            auth_like.append({
                "name": name,
                "persistent": exp > 0,
                "days_left": round((exp - now) / 86400, 1) if exp > 0 else None,
            })
    return {
        "vk_cookies_total": len(vk),
        "persistent": len(persistent),
        "session_only": len(vk) - len(persistent),
        "auth_like": sorted(auth_like, key=lambda a: a["name"]),
    }


def _dir_size_mb(path: Path) -> float | None:
    if not path.exists():
        return None
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return round(total / 1048576, 1)


async def _ip(url: str, local: str | None = None) -> str | None:
    try:
        transport = httpx.AsyncHTTPTransport(local_address=local) if local else None
        async with httpx.AsyncClient(transport=transport, timeout=15, headers={"User-Agent": VK_BROWSER_UA}) as c:
            return (await c.get(url)).text.strip()
    except Exception:
        return None


async def _in_page_check(page: Any, token: str) -> str:
    try:
        body = await page.evaluate(
            """async (t) => {
                const b = new URLSearchParams({access_token: t, v: '5.199'});
                const r = await fetch('https://api.vk.ru/method/users.get', {method: 'POST', body: b});
                return await r.json(); }""", token)
        return describe_vk_result(body)
    except Exception as e:
        return f"ошибка вызова: {type(e).__name__}"


def environment_report(token_file: str, profile_dir: str) -> dict:
    try:
        from importlib.metadata import version
        pw = version("playwright")
    except Exception:
        pw = "?"
    profile = Path(profile_dir)
    tf = Path(token_file)
    return {
        "python": platform.python_version(),
        "playwright": pw,
        "hostname": socket.gethostname(),
        "display": os.environ.get("DISPLAY"),
        "profile_dir_exists": profile.exists(),
        "profile_size_mb": _dir_size_mb(profile),
        "profile_locks": inspect_profile_locks(profile_dir),   # симлинк «хост-PID»: чужой хост = зависшая блокировка
        "token_file_exists": tf.exists(),
        "token_file_age_hours": round((time.time() - tf.stat().st_mtime) / 3600, 2) if tf.exists() else None,
    }


async def browser_report(profile_dir: str, headless: bool, force_renew: bool, saved_token: str | None) -> dict:
    from playwright.async_api import async_playwright

    out: dict[str, Any] = {"mode": "headless(chromium)" if headless else "headed"}
    cleared = clear_stale_profile_locks(profile_dir)
    out["stale_locks_removed"] = cleared
    async with async_playwright() as p:
        try:
            ctx = await p.chromium.launch_persistent_context(
                profile_dir, headless=headless, timeout=60000, **launch_kwargs(headless))
        except Exception as e:
            out["launch_error"] = f"{type(e).__name__}: {str(e)[:400]}"
            return out
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            try:
                await page.goto("https://vk.ru/", wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                out["goto_error"] = type(e).__name__
            await page.wait_for_timeout(8000)
            if is_challenge(page.url):
                challenge: dict[str, Any] = {"detected": True}
                try:
                    challenge["page_text"] = (await page.inner_text("body"))[:300]
                except Exception:
                    pass
                challenge["passed_by_click"] = await pass_challenge(page)
                out["challenge"] = challenge
                await page.wait_for_timeout(8000)
            out["final_page"] = page_location(page.url)
            out["user_agent"] = await page.evaluate("navigator.userAgent")
            out["navigator_webdriver"] = await page.evaluate("navigator.webdriver")
            out["cookies"] = summarize_cookies(await ctx.cookies())
            ls = await page.evaluate(JS_DUMP_LOCALSTORAGE)
            out["local_storage"] = storage_summary(ls)
            info = find_token(ls)
            if info is None:
                out["token"] = "нет токена авторизованного пользователя (профиль не авторизован или токен анонимный)"
                return out
            out["token"] = {
                "fingerprint": fingerprint(info.token),
                "same_as_saved_file": info.token == saved_token,
                "vk_check_from_python": await check_token(info.token),
                "vk_check_from_page": await _in_page_check(page, info.token),
            }
            if force_renew:
                removed = await page.evaluate(JS_REMOVE_TOKEN_KEYS, KEY_MARK)
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=45000)
                except Exception:
                    pass
                renewal: dict[str, Any] = {"keys_removed": removed, "new_token_appeared": False}
                for _ in range(15):
                    await page.wait_for_timeout(2000)
                    new = find_token(await page.evaluate(JS_DUMP_LOCALSTORAGE))
                    if new:
                        renewal.update(
                            new_token_appeared=True,
                            different_from_before=new.token != info.token,
                            vk_check_from_python=await check_token(new.token),
                        )
                        break
                out["force_renew"] = renewal
        finally:
            await ctx.close()
    return out


async def collect(args: argparse.Namespace) -> dict:
    token_file, profile_dir = load_vk_paths()
    report: dict[str, Any] = {"environment": environment_report(token_file, profile_dir)}

    v4 = await _ip("https://api.ipify.org", "0.0.0.0")
    v6 = await _ip("https://api6.ipify.org", "::")
    report["egress_ip_python"] = {"ipv4": mask_ip(v4), "ipv6": mask_ip(v6)}

    saved = None
    try:
        saved = json.loads(Path(token_file).read_text(encoding="utf-8")).get("access_token")
    except (OSError, ValueError, AttributeError):
        pass
    report["saved_token"] = (
        {"fingerprint": fingerprint(saved), "vk_check": await check_token(saved)} if saved else "файла токена нет"
    )
    if not args.no_browser:
        report["browser"] = await browser_report(profile_dir, args.headless, args.force_renew, saved)
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--headless", action="store_true", help="открыть браузер без окна (по умолчанию с Xvfb)")
    ap.add_argument("--no-browser", action="store_true", help="не открывать браузер")
    ap.add_argument("--force-renew", action="store_true", help="удалить ключ токена и проверить, выдаст ли ВК новый")
    args = ap.parse_args()
    print(json.dumps(asyncio.run(collect(args)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.exit(main())
