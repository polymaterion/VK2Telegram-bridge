import asyncio

import httpx

from app.vk.longpoll import run_longpoll
from tests.helpers import SleepRecorder

CHAT = 2000000001


class FakeLpApi:
    def __init__(self):
        self.calls = 0

    async def get_long_poll_server(self):
        self.calls += 1
        return {"server": "lp.example.test/path", "key": f"key{self.calls}", "ts": 10, "pts": 1}


def event(peer):
    return [4, 1, 0, peer, 0, "text", {}, {}, 1]


async def run(script, expect_signals=1, chats=None):
    """Запускает longpoll со сценарием ответов; когда сценарий кончился — виснет."""
    seen: list[httpx.Request] = []
    items = list(script)

    async def handler(request):
        seen.append(request)
        if not items:
            await asyncio.sleep(3600)
        item = items.pop(0)
        if isinstance(item, Exception):
            raise item
        return httpx.Response(200, json=item)

    api = FakeLpApi()
    signals: asyncio.Queue = asyncio.Queue()
    sleeper = SleepRecorder()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = asyncio.create_task(
        run_longpoll(api, signals, chats or {CHAT}, http=http, sleep=sleeper)
    )
    got = []
    try:
        for _ in range(expect_signals):
            got.append(await asyncio.wait_for(signals.get(), 2))
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await http.aclose()
    return api, seen, got, sleeper, signals


async def test_failed_1_continues_with_new_ts():
    api, seen, got, _, _ = await run([{"failed": 1, "ts": 50}, {"ts": 51, "updates": [event(CHAT)]}])
    assert got == [CHAT]
    assert api.calls == 1                      # сервер заново не запрашивали
    assert seen[1].url.params["ts"] == "50"    # новый ts из ответа failed=1


async def test_failed_2_requests_server_again():
    api, seen, got, _, _ = await run([{"failed": 2}, {"ts": 5, "updates": [event(CHAT)]}])
    assert got == [CHAT] and api.calls == 2
    assert seen[0].url.params["key"] == "key1" and seen[1].url.params["key"] == "key2"


async def test_only_configured_chats_with_code_4_give_signals():
    updates = [event(2000000099), [62, 1, 2], [6, 1, 2, 3], event(CHAT)]
    _, _, got, _, signals = await run([{"ts": 2, "updates": updates}])
    assert got == [CHAT] and signals.empty()


async def test_request_parameters_and_scheme_added():
    _, seen, _, _, _ = await run([{"ts": 2, "updates": [event(CHAT)]}])
    req = seen[0]
    assert str(req.url).startswith("https://lp.example.test/path")
    params = req.url.params
    assert (params["act"], params["wait"], params["mode"], params["version"]) == ("a_check", "25", "234", "3")


async def test_network_error_pauses_and_requests_new_server():
    api, _, got, sleeper, _ = await run(
        [httpx.ConnectError("нет сети"), {"ts": 3, "updates": [event(CHAT)]}]
    )
    assert got == [CHAT] and api.calls == 2 and sleeper.calls[:1] == [2]


async def test_invalid_json_pauses_and_requests_new_server():
    seen = []

    async def handler(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(200, content=b"<html>not json")
        if len(seen) == 2:
            return httpx.Response(200, json={"ts": 9, "updates": [event(CHAT)]})
        await asyncio.sleep(3600)

    api = FakeLpApi()
    signals: asyncio.Queue = asyncio.Queue()
    sleeper = SleepRecorder()
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = asyncio.create_task(run_longpoll(api, signals, {CHAT}, http=http, sleep=sleeper))
    assert await asyncio.wait_for(signals.get(), 2) == CHAT
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert api.calls == 2 and sleeper.calls[:1] == [2]


async def test_full_signal_queue_does_not_block():
    signals: asyncio.Queue = asyncio.Queue(maxsize=1)
    items = [{"ts": 2, "updates": [event(CHAT), event(CHAT)]}]

    async def handler(request):
        if items:
            return httpx.Response(200, json=items.pop(0))
        await asyncio.sleep(3600)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = asyncio.create_task(run_longpoll(FakeLpApi(), signals, {CHAT}, http=http, sleep=SleepRecorder()))
    await asyncio.sleep(0.1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert signals.qsize() == 1 and not items
