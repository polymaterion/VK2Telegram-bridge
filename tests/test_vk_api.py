import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from app.constants import VK_HEADERS
from app.vk.api import TokenExpired, VkApi, VkError
from app.vk.auth import TokenStore
from tests.helpers import SleepRecorder


def error(code, msg="err"):
    return {"error": {"error_code": code, "error_msg": msg, "request_params": []}}


def form(request: httpx.Request) -> dict:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


class Refresher:
    def __init__(self, tokens=("T1", "T2", "T3", "T4")):
        self.tokens = list(tokens)
        self.calls = 0

    async def refresh(self):
        self.calls += 1
        await asyncio.sleep(0.01)  # даём параллельным вызовам «встать в очередь»
        return self.tokens.pop(0)


def make_api(handler, refresher=None, token="T0", tmp_path=None):
    store = TokenStore((tmp_path or __import__("pathlib").Path("/tmp")) / "tok.json")
    store.token = token
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=VK_HEADERS)
    sleeper = SleepRecorder()
    api = VkApi(store, refresher or Refresher(), client, sleep=sleeper, min_interval=0)
    return api, store, sleeper


async def test_request_format():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"response": [{"id": 7}]})

    api, _, _ = make_api(handler)
    assert await api.get_self_id() == 7
    req = seen[0]
    assert str(req.url) == "https://api.vk.ru/method/users.get"
    assert form(req)["access_token"] == "T0" and form(req)["v"] == "5.199"
    assert req.headers["origin"] == "https://vk.ru" and "Chrome" in req.headers["user-agent"]


async def test_error_6_retries_with_growing_pauses():
    answers = [error(6), error(6), {"response": 1}]
    api, _, sleeper = make_api(lambda r: httpx.Response(200, json=answers.pop(0)))
    assert await api.call("x") == 1
    assert sleeper.calls == [1.5, 3.0]


async def test_error_6_gives_up_after_three_retries():
    api, _, sleeper = make_api(lambda r: httpx.Response(200, json=error(6)))
    with pytest.raises(VkError) as exc:
        await api.call("x")
    assert exc.value.code == 6 and sleeper.calls == [1.5, 3.0, 4.5]


async def test_error_9_flood_doubles_pause():
    answers = [error(9), error(9), error(9), {"response": "ok"}]
    api, _, sleeper = make_api(lambda r: httpx.Response(200, json=answers.pop(0)))
    assert await api.call("x") == "ok"
    assert sleeper.calls == [5.0, 10.0, 20.0]


async def test_error_9_gives_up():
    api, _, _ = make_api(lambda r: httpx.Response(200, json=error(9)))
    with pytest.raises(VkError):
        await api.call("x")


async def test_other_error_is_vk_error():
    api, _, _ = make_api(lambda r: httpx.Response(200, json=error(113, "invalid user")))
    with pytest.raises(VkError) as exc:
        await api.call("x")
    assert exc.value.code == 113 and exc.value.msg == "invalid user"


@pytest.mark.parametrize("code", [5, 1110])
async def test_concurrent_auth_errors_refresh_once(code):
    def handler(request):
        if form(request)["access_token"] == "T0":
            return httpx.Response(200, json=error(code, "expired"))
        return httpx.Response(200, json={"response": "ok"})

    refresher = Refresher()
    api, store, _ = make_api(handler, refresher)
    results = await asyncio.gather(*(api.call("m") for _ in range(5)))
    assert results == ["ok"] * 5
    assert refresher.calls == 1 and store.token == "T1"


async def test_token_expired_after_three_failed_refreshes():
    refresher = Refresher()
    api, _, _ = make_api(lambda r: httpx.Response(200, json=error(5)), refresher)
    with pytest.raises(TokenExpired):
        await api.call("m")
    assert refresher.calls == 3


async def test_refresh_exceptions_count_as_failures():
    class Broken:
        calls = 0

        async def refresh(self):
            Broken.calls += 1
            raise RuntimeError("браузер не запустился")

    api, _, _ = make_api(lambda r: httpx.Response(200, json=error(5)), Broken())
    with pytest.raises(TokenExpired):
        await api.call("m")
    assert Broken.calls == 3


async def test_missing_token_triggers_refresh():
    api, store, _ = make_api(lambda r: httpx.Response(200, json={"response": "ok"}), token=None)
    assert await api.call("m") == "ok"
    assert store.token == "T1"


async def test_success_resets_failure_counter():
    answers = {"n": 0}

    def handler(request):
        answers["n"] += 1
        return httpx.Response(200, json=error(5) if form(request)["access_token"] in ("T0", "T9") else {"response": 1})

    refresher = Refresher()
    api, store, _ = make_api(handler, refresher)
    assert await api.call("m") == 1          # T0 -> T1
    store.token = "T9"                      # токен снова «сломался»
    assert await api.call("m") == 1          # T9 -> T2, счётчик начался заново
    assert refresher.calls == 2


async def test_pacing_between_request_starts():
    now = {"t": 0.0}
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
        now["t"] += s

    store = TokenStore("/tmp/tok2.json")
    store.token = "T0"
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"response": 1})))
    api = VkApi(store, Refresher(), client, sleep=fake_sleep, clock=lambda: now["t"], min_interval=0.35)
    await api.call("a")
    await api.call("b")
    assert sleeps == [pytest.approx(0.35)]


async def test_history_is_parsed():
    payload = {"response": {"count": 1, "items": [
        {"id": 5, "conversation_message_id": 9, "peer_id": 2000000001, "from_id": 3, "out": 0,
         "text": "hi", "attachments": [], "fwd_messages": [], "action": {"type": "chat_pin_message"}}]}}
    seen = []

    def handler(request):
        seen.append(form(request))
        return httpx.Response(200, json=payload)

    api, _, _ = make_api(handler)
    (m,) = await api.get_history(2000000001, 50)
    assert m.cmid == 9 and m.has_action and m.text == "hi"
    assert seen[0]["peer_id"] == "2000000001" and seen[0]["rev"] == "0" and seen[0]["extended"] == "0"


async def test_group_name_accepts_both_response_forms():
    for payload in ([{"id": 1, "name": "Паблик"}], {"groups": [{"id": 1, "name": "Паблик"}]}):
        api, _, _ = make_api(lambda r, p=payload: httpx.Response(200, json={"response": p}))
        assert await api.get_group_name(1) == "Паблик"


async def test_code_15_token_required_triggers_refresh_but_other_15_does_not():
    def handler(request):
        if form(request)["access_token"] == "T0":
            return httpx.Response(200, json=error(15, "Access denied: token required"))
        return httpx.Response(200, json={"response": "ok"})

    refresher = Refresher()
    api, _, _ = make_api(handler, refresher)
    assert await api.call("m") == "ok" and refresher.calls == 1

    api2, _, _ = make_api(lambda r: httpx.Response(200, json=error(15, "Access denied: no access to this chat")))
    with pytest.raises(VkError) as exc:
        await api2.call("m")
    assert exc.value.code == 15


async def test_token_expired_explains_why_refresh_failed():
    class Broken:
        calls = 0

        async def refresh(self):
            Broken.calls += 1
            from app.vk.auth import RefreshError
            raise RefreshError("в профиле только анонимный токен: сессия ВК не авторизована")

    api, _, _ = make_api(lambda r: httpx.Response(200, json=error(5, "access_token has expired")), Broken())
    with pytest.raises(TokenExpired) as exc:
        await api.call("m")
    assert "анонимный токен" in exc.value.reason and "access_token has expired" in exc.value.reason
    assert Broken.calls == 3


async def test_token_expired_reason_when_vk_keeps_rejecting_fresh_tokens():
    refresher = Refresher()
    api, _, _ = make_api(lambda r: httpx.Response(200, json=error(5, "was given to another ip address")), refresher)
    with pytest.raises(TokenExpired) as exc:
        await api.call("m")
    assert "another ip address" in exc.value.reason          # ответ ВК виден в причине остановки


async def test_refresh_attempts_are_spaced_out_instead_of_burst():
    refresher = Refresher()
    api, _, sleeper = make_api(lambda r: httpx.Response(200, json=error(5)), refresher)
    with pytest.raises(TokenExpired):
        await api.call("m")
    assert refresher.calls == 3
    assert sleeper.calls == [30, 120]          # перед 1-й попыткой пауза не нужна
