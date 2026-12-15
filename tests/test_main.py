import asyncio
import json
import stat

import pytest

from app.main import amain, shutdown, supervise
from app.vk.api import TokenExpired
from app.vk.auth import RefreshError, TokenInfo, TokenRefresher, TokenStore, extract_token
from tests.helpers import FakeNotifier


async def test_token_expired_notifies_owner_once_and_exits_zero():
    notifier = FakeNotifier()

    async def dies():
        raise TokenExpired("в профиле только анонимный токен")

    async def lives():
        await asyncio.sleep(3600)

    tasks = {"fetcher": asyncio.create_task(dies()), "longpoll": asyncio.create_task(lives())}
    code = await supervise(tasks, asyncio.Event(), notifier)
    assert code == 0 and notifier.session_expired_calls == 1
    assert notifier.session_expired_reasons == ["в профиле только анонимный токен"]   # причина доходит до владельца
    tasks["longpoll"].cancel()
    await asyncio.gather(*tasks.values(), return_exceptions=True)


async def test_other_crash_exits_with_code_one_without_session_message():
    notifier = FakeNotifier()

    async def dies():
        raise RuntimeError("баг")

    tasks = {"preprocess": asyncio.create_task(dies())}
    assert await supervise(tasks, asyncio.Event(), notifier) == 1
    assert notifier.session_expired_calls == 0


async def test_stop_signal_ends_supervision_with_zero():
    stop = asyncio.Event()

    async def lives():
        await asyncio.sleep(3600)

    tasks = {"longpoll": asyncio.create_task(lives())}
    asyncio.get_running_loop().call_later(0.05, stop.set)
    assert await supervise(tasks, stop, FakeNotifier()) == 0
    tasks["longpoll"].cancel()
    await asyncio.gather(*tasks.values(), return_exceptions=True)


class FakeWorker:
    def __init__(self, dest_id, busy):
        self.dest_id, self.busy, self.stopping, self.finished = dest_id, busy, False, False


async def test_shutdown_lets_current_send_finish_and_cancels_idle_workers():
    busy, idle = FakeWorker("a", True), FakeWorker("b", False)

    async def busy_task():
        await asyncio.sleep(0.1)
        busy.finished = True

    async def forever():
        await asyncio.sleep(3600)

    tasks = {
        "longpoll": asyncio.create_task(forever()),
        "fetcher": asyncio.create_task(forever()),
        "preprocess": asyncio.create_task(forever()),
        "dest:a": asyncio.create_task(busy_task()),
        "dest:b": asyncio.create_task(forever()),
    }
    await asyncio.sleep(0)
    await shutdown(tasks, [busy, idle], grace=2)
    assert busy.finished                       # текущая отправка дождалась завершения
    assert all(t.done() for t in tasks.values())
    assert busy.stopping and idle.stopping


async def test_shutdown_gives_up_after_grace_period():
    worker = FakeWorker("a", True)

    async def stuck():
        await asyncio.sleep(3600)

    tasks = {"dest:a": asyncio.create_task(stuck())}
    await asyncio.sleep(0)
    await shutdown(tasks, [worker], grace=0.05)
    assert tasks["dest:a"].done()


async def test_startup_exits_with_code_one_without_bot_token(monkeypatch):
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TG_OWNER_ID", "42")
    assert await amain() == 1


async def test_startup_exits_with_code_one_when_owner_id_is_not_a_number(monkeypatch):
    monkeypatch.setenv("TG_BOT_TOKEN", "123456:ABCDEFGHIJ")
    monkeypatch.setenv("TG_OWNER_ID", "не число")
    assert await amain() == 1


async def test_startup_exits_with_code_one_when_redis_unavailable(monkeypatch):
    monkeypatch.setenv("TG_BOT_TOKEN", "123456:ABCDEFGHIJ")
    monkeypatch.setenv("TG_OWNER_ID", "42")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    assert await amain() == 1


# ---- токен ----

def test_extract_token_from_localstorage_key_with_user_id_prefix():
    ls = {
        "123:get_anonym_token:login:auth": json.dumps({"access_token": "ANON"}),
        "123:web_token:login:auth": json.dumps({"access_token": "vk1.a.TOKEN", "expires": 1, "user_id": 123}),
        "other": "x",
    }
    assert extract_token(ls) == "vk1.a.TOKEN"


@pytest.mark.parametrize("ls", [{}, {"x:web_token:login:auth": "not json"}, {"x:web_token:login:auth": "{}"}])
def test_extract_token_returns_none_when_missing(ls):
    assert extract_token(ls) is None


def test_token_store_roundtrip_and_permissions(tmp_path):
    path = tmp_path / "sub" / "web_token.json"
    store = TokenStore(path)
    assert store.load() is None
    store.save("vk1.a.SECRET")
    assert json.loads(path.read_text()) == {"access_token": "vk1.a.SECRET"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert TokenStore(path).load() == "vk1.a.SECRET"


def test_token_store_ignores_broken_file(tmp_path):
    path = tmp_path / "t.json"
    path.write_text("{oops", encoding="utf-8")
    assert TokenStore(path).load() is None


async def test_refresher_saves_only_validated_token(tmp_path):
    store = TokenStore(tmp_path / "t.json")

    async def ok(_):
        return "OK"

    refresher = TokenRefresher(store, tmp_path / "profile", validate=ok)

    async def read(rejected):
        return TokenInfo("vk1.a.NEW", "1:web_token:login:auth", 1, 18, None)

    refresher._read_from_browser = lambda rejected: read(rejected)
    assert await refresher.refresh() == "vk1.a.NEW" and store.token == "vk1.a.NEW"


async def test_refresher_rejects_token_that_vk_does_not_accept_and_explains(tmp_path):
    store = TokenStore(tmp_path / "t.json")
    store.save("vk1.a.OLD")

    async def no(_):
        return "ошибка 15: Access denied"

    refresher = TokenRefresher(store, tmp_path / "profile", validate=no)

    async def read(rejected):
        return TokenInfo("vk1.a.JUNK", "1:web_token:login:auth", 1, 0, None)

    refresher._read_from_browser = lambda rejected: read(rejected)
    with pytest.raises(RefreshError) as exc:
        await refresher.refresh()
    assert "Access denied" in exc.value.reason and "logout_hash: 0" in exc.value.reason
    assert store.token == "vk1.a.OLD"           # рабочий токен не затёрт


async def test_refresher_passes_the_rejected_token_to_the_browser_step(tmp_path):
    store = TokenStore(tmp_path / "t.json")
    store.save("vk1.a.REJECTED")
    seen = []

    async def ok(_):
        return "OK"

    refresher = TokenRefresher(store, tmp_path / "profile", validate=ok)

    async def read(rejected):
        seen.append(rejected)
        return TokenInfo("vk1.a.FRESH", "1:web_token:login:auth", 1, 18, None)

    refresher._read_from_browser = lambda rejected: read(rejected)
    await refresher.refresh()
    assert seen == ["vk1.a.REJECTED"]


async def test_refresher_is_single_flight(tmp_path):
    store = TokenStore(tmp_path / "t.json")
    active = {"now": 0, "max": 0}

    async def ok(_):
        return "OK"

    refresher = TokenRefresher(store, tmp_path / "profile", validate=ok)

    async def read(rejected):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.02)
        active["now"] -= 1
        return TokenInfo("vk1.a.T", "1:web_token:login:auth", 1, 18, None)

    refresher._read_from_browser = lambda rejected: read(rejected)
    await asyncio.gather(*(refresher.refresh() for _ in range(4)))
    assert active["max"] == 1                   # профиль Chromium открывает один процесс за раз
