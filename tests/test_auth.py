import json
import os

import httpx
import pytest

from app.vk.auth import (
    KEY_MARK,
    RefreshError,
    acquire_token,
    check_token,
    clear_stale_profile_locks,
    extract_token,
    find_token,
    is_challenge,
    inspect_profile_locks,
    launch_kwargs,
    page_location,
    parse_tokens,
    pass_challenge,
    storage_summary,
)
from app.vk.diagnose import mask_ip, summarize_cookies


def entry(user_id, token="vk1.a.TOKEN", logout_hash="x" * 18, expires=1_900_000_000, key_prefix=None):
    key = f"{user_id if key_prefix is None else key_prefix}:{KEY_MARK}"
    value = {"access_token": token, "expires": expires, "user_id": user_id, "logout_hash": logout_hash}
    return key, json.dumps(value)


def ls(*entries):
    return dict(entries)


# ---------- разбор localStorage ----------

def test_anonymous_token_is_not_a_login():
    anonymous = ls(entry(0, "ANON", logout_hash=""))
    assert find_token(anonymous) is None and extract_token(anonymous) is None
    assert len(parse_tokens(anonymous)) == 1            # токен есть, но он анонимный


def test_authorized_token_is_found_next_to_anonymous_one():
    data = ls(entry(0, "ANON", logout_hash=""), entry(123, "REAL"))
    info = find_token(data)
    assert info and info.token == "REAL" and info.user_id == 123 and info.logout_hash_len == 18


def test_user_id_is_taken_from_key_prefix_when_value_has_none():
    value = json.dumps({"access_token": "T"})
    assert find_token({f"0:{KEY_MARK}": value}) is None        # префикс 0 → анонимный
    assert find_token({f"55:{KEY_MARK}": value}).user_id == 55


def test_unknown_user_id_is_not_discarded():
    value = json.dumps({"access_token": "T"})
    assert find_token({KEY_MARK: value}).token == "T"           # формат мог измениться: решит users.get


def test_get_anonym_token_key_is_ignored_and_broken_values_skipped():
    data = {
        "1:get_anonym_token:login:auth": json.dumps({"access_token": "ANON"}),
        f"1:{KEY_MARK}": "не json",
        f"2:{KEY_MARK}": json.dumps({"no": "token"}),
        "other": "x",
    }
    assert parse_tokens(data) == []


def test_token_with_logout_hash_preferred():
    data = ls(entry(5, "NOHASH", logout_hash="", key_prefix=5), entry(7, "WITHHASH"))
    assert find_token(data).token == "WITHHASH"


def test_storage_summary_contains_no_secrets():
    secret = "vk1.a.SUPERSECRET"
    summary = json.dumps(storage_summary(ls(entry(123456, secret))), ensure_ascii=False)
    assert secret not in summary and "123456" not in summary
    assert "N:web_token:login:auth" in summary and "user_id_positive" in summary


# ---------- ожидание токена в браузере ----------

class FakePage:
    """Страница с localStorage; reload() может «выдать» новый токен."""

    def __init__(self, states, url="https://vk.ru/feed", after_reload=None):
        self.state = states
        self.url = url
        self.after_reload = after_reload
        self.removed = 0
        self.reloads = 0

    async def evaluate(self, js, arg=None):
        if "removeItem" in js:
            self.removed += sum(1 for k in list(self.state) if arg in k)
            self.state = {k: v for k, v in self.state.items() if arg not in k}
            return self.removed
        return dict(self.state)

    async def reload(self, **kwargs):
        self.reloads += 1
        if self.after_reload is not None:
            self.state = dict(self.after_reload)


async def fast(_):
    return None


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


async def test_acquire_returns_authorized_token_immediately():
    page = FakePage(ls(entry(1, "GOOD")))
    info = await acquire_token(page, rejected=None, timeout=10, sleep=fast, clock=Clock())
    assert info.token == "GOOD" and page.reloads == 0


async def test_acquire_explains_anonymous_only_profile():
    page = FakePage(ls(entry(0, "ANON", logout_hash="")), url="https://vk.ru/index.php?secret=1")
    with pytest.raises(RefreshError) as exc:
        await acquire_token(page, rejected=None, timeout=3, sleep=fast, clock=Clock())
    assert "анонимный токен" in exc.value.reason and "не авторизована" in exc.value.reason
    assert "vk.ru/index.php" in exc.value.reason and "secret" not in exc.value.reason   # параметры адреса скрыты


async def test_acquire_forces_renewal_when_browser_holds_the_rejected_token():
    page = FakePage(ls(entry(1, "REJECTED")), after_reload=ls(entry(1, "FRESH")))
    info = await acquire_token(page, rejected="REJECTED", timeout=10, sleep=fast, clock=Clock())
    assert info.token == "FRESH" and page.removed == 1 and page.reloads == 1


async def test_acquire_gives_up_with_clear_reason_when_token_never_changes():
    page = FakePage(ls(entry(1, "REJECTED")), after_reload=ls(entry(1, "REJECTED")))
    with pytest.raises(RefreshError) as exc:
        await acquire_token(page, rejected="REJECTED", timeout=5, sleep=fast, clock=Clock())
    assert "тот же токен, который ВК отклонил" in exc.value.reason
    assert page.reloads == 1                              # принудительное обновление пробуем один раз


async def test_acquire_reports_empty_storage_and_read_errors():
    page = FakePage({})
    with pytest.raises(RefreshError) as exc:
        await acquire_token(page, rejected=None, timeout=3, sleep=fast, clock=Clock())
    assert "нет токена" in exc.value.reason

    class Broken(FakePage):
        async def evaluate(self, js, arg=None):
            raise RuntimeError("страница закрыта")

    with pytest.raises(RefreshError) as exc:
        await acquire_token(Broken({}), rejected=None, timeout=3, sleep=fast, clock=Clock())
    assert "не удалось прочитать localStorage" in exc.value.reason


# ---------- блокировки профиля Chromium ----------

def test_stale_profile_locks_from_another_container_are_removed(tmp_path):
    os.symlink("old-container-id-123", tmp_path / "SingletonLock")      # «хост-PID» прошлого контейнера
    os.symlink("/tmp/.org.chromium.Chromium.abc/SingletonSocket", tmp_path / "SingletonSocket")
    (tmp_path / "SingletonCookie").write_text("x")
    (tmp_path / "Default").mkdir()
    (tmp_path / "Default" / "Cookies").write_text("данные профиля")

    before = inspect_profile_locks(tmp_path)
    assert before["SingletonLock"] == "old-container-id-123" and before["SingletonCookie"] == "file"
    assert sorted(clear_stale_profile_locks(tmp_path)) == ["SingletonCookie", "SingletonLock", "SingletonSocket"]
    assert all(v is None for v in inspect_profile_locks(tmp_path).values())
    assert (tmp_path / "Default" / "Cookies").read_text() == "данные профиля"   # сам профиль не тронут


def test_clearing_locks_in_missing_profile_is_harmless(tmp_path):
    assert clear_stale_profile_locks(tmp_path / "нет такой папки") == []


def test_dangling_symlink_lock_is_removed_too(tmp_path):
    os.symlink("host-999", tmp_path / "SingletonLock")                  # битая ссылка: exists() даст False
    assert not (tmp_path / "SingletonLock").exists()
    assert clear_stale_profile_locks(tmp_path) == ["SingletonLock"]


# ---------- параметры запуска ----------

def test_headless_uses_full_chromium_not_headless_shell():
    assert launch_kwargs(True)["channel"] == "chromium"
    assert "channel" not in launch_kwargs(False)
    assert launch_kwargs(False)["ignore_default_args"] == ["--enable-automation"]


def test_login_window_has_fixed_geometry():
    kwargs = launch_kwargs(False, login_window=True)
    assert "--window-size=1366,768" in kwargs["args"] and kwargs["no_viewport"] is True
    assert "--no-sandbox" in kwargs["args"] and "--disable-dev-shm-usage" in kwargs["args"]


def test_page_location_hides_query_and_fragment():
    assert page_location("https://vk.ru/feed?access_token=SECRET#x") == "vk.ru/feed"
    assert page_location("") == "?"


# ---------- проверка токена ----------

async def test_check_token_reports_ok_and_reasons():
    def make(payload):
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))

    assert await check_token("T", make({"response": [{"id": 7}]})) == "OK"
    assert await check_token("T", make({"error": {"error_code": 5, "error_msg": "was given to another ip address"}})) \
        == "ошибка 5: was given to another ip address"
    assert await check_token("T", make({"response": []})) != "OK"

    def boom(request):
        raise httpx.ConnectError("нет сети")

    client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    assert (await check_token("T", client)).startswith("ошибка сети")


# ---------- diagnose ----------

def test_cookie_summary_separates_session_and_persistent_cookies():
    now = 1_700_000_000
    cookies = [
        {"name": "remixsid", "domain": ".vk.ru", "expires": -1},
        {"name": "remixua", "domain": ".vk.ru", "expires": now + 86400 * 30},
        {"name": "random", "domain": ".vk.ru", "expires": now + 100},
        {"name": "other_site", "domain": ".example.com", "expires": -1},
    ]
    summary = summarize_cookies(cookies, now=now)
    assert summary["vk_cookies_total"] == 3 and summary["session_only"] == 1 and summary["persistent"] == 2
    auth = {c["name"]: c for c in summary["auth_like"]}
    assert auth["remixsid"]["persistent"] is False and auth["remixua"]["days_left"] == 30.0


def test_mask_ip():
    assert mask_ip("203.0.113.45") == "203.0.x.x" and mask_ip("2001:db8:1::5") == "2001:db8:…" and mask_ip(None) is None


# ---------- проверка браузера ВК (challenge.html) ----------

class FakeLocator:
    def __init__(self, page, works):
        self.page, self.works = page, works

    @property
    def first(self):
        return self

    async def click(self, timeout=None):
        if not self.works:
            raise RuntimeError("элемент не найден")
        self.page.clicks += 1
        if self.page.passes:
            self.page.url = "https://vk.ru/feed"
            self.page.state = dict(self.page.after_challenge)


class ChallengePage(FakePage):
    """Страница на challenge.html: после нажатия «Продолжить» может открыться лента с токеном."""

    def __init__(self, passes=True, button=True, after=None):
        super().__init__({}, url="https://vk.ru/challenge.html?redirect=%2F")
        self.passes, self.button, self.clicks = passes, button, 0
        self.after_challenge = after if after is not None else ls(entry(1, "AFTER"))

    def get_by_role(self, role, name=None):
        return FakeLocator(self, self.button)

    def get_by_text(self, pattern):
        return FakeLocator(self, self.button)

    def locator(self, selector):
        return FakeLocator(self, self.button)


def test_is_challenge_detects_only_the_check_page():
    assert is_challenge("https://vk.ru/challenge.html?redirect=%2Fim")
    assert is_challenge("https://vk.com/challenge.html")
    assert not is_challenge("https://vk.ru/feed?x=challenge.html")        # слово в параметрах — не страница
    assert not is_challenge("https://vk.ru/index.php") and not is_challenge("")


async def test_pass_challenge_clicks_continue_and_leaves_the_page():
    page = ChallengePage()
    assert await pass_challenge(page, sleep=fast) is True
    assert page.clicks == 1 and page.url == "https://vk.ru/feed"


async def test_pass_challenge_reports_failure_when_page_does_not_change():
    page = ChallengePage(passes=False)
    assert await pass_challenge(page, attempts=2, wait=1.0, poll=0.5, sleep=fast) is False
    assert page.clicks == 2                       # две попытки нажатия, капчу не обходим


async def test_pass_challenge_without_a_button_fails_quietly():
    page = ChallengePage(button=False)
    assert await pass_challenge(page, attempts=1, wait=0.5, poll=0.5, sleep=fast) is False
    assert page.clicks == 0


async def test_pass_challenge_on_a_normal_page_does_nothing():
    page = FakePage({}, url="https://vk.ru/feed")
    assert await pass_challenge(page, sleep=fast) is True


async def test_acquire_token_passes_challenge_then_returns_the_token():
    page = ChallengePage(passes=True)
    info = await acquire_token(page, rejected=None, timeout=30, sleep=fast, clock=Clock())
    assert info.token == "AFTER" and page.clicks == 1


async def test_acquire_token_explains_persistent_challenge():
    page = ChallengePage(passes=False)
    with pytest.raises(RefreshError) as exc:
        await acquire_token(page, rejected=None, timeout=60, sleep=fast, clock=Clock())
    assert "проверку браузера" in exc.value.reason and "challenge.html" in exc.value.reason
    assert "docker compose exec login" in exc.value.reason and "redirect" not in exc.value.reason
