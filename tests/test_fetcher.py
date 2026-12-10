import asyncio

from app.pipeline.fetcher import Fetcher
from app.pipeline.tracker import CursorTracker
from app.routes import RouteStore
from tests.helpers import FakeApi, msg, no_sleep

PEER = 2000000001
OTHER = 2000000002


async def build(redis, api, peers=(PEER,)):
    routes = RouteStore(redis)
    for p in peers:
        await routes.add(p, "5", f"Чат {p}", "Я")
    raw: asyncio.Queue = asyncio.Queue()
    tracker = CursorTracker(redis)
    fetcher = Fetcher(api, redis, routes, asyncio.Queue(), raw, tracker, sleep=no_sleep)
    return fetcher, raw, tracker, routes


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait().cmid)
    return out


async def test_first_start_sets_cursor_to_latest_and_publishes_nothing(redis):
    api = FakeApi()
    api.add(*(msg(c) for c in range(95, 101)))
    fetcher, raw, _, _ = await build(redis, api)
    await fetcher.init_cursors()
    assert await redis.get(f"vk:cursor:{PEER}") == "100"
    assert api.history_calls == [(PEER, 1)]
    await fetcher.fetch_peer(PEER)
    assert drain(raw) == []


async def test_second_start_picks_up_only_new_messages(redis):
    api = FakeApi()
    api.add(*(msg(c) for c in range(95, 101)))
    fetcher, _, _, _ = await build(redis, api)
    await fetcher.init_cursors()
    api.add(msg(101), msg(102), msg(103))          # пока сервис стоял
    fetcher2, raw2, tracker2, _ = await build(redis, api)
    await fetcher2.init_cursors()
    assert api.history_calls.count((PEER, 1)) == 1  # курсор уже был: «последнее» заново не читаем
    await fetcher2.fetch_peer(PEER)
    assert drain(raw2) == [101, 102, 103]
    assert tracker2.pending(PEER) == 3


async def test_repeated_fetch_does_not_duplicate(redis):
    api = FakeApi()
    api.add(msg(1))
    fetcher, raw, _, _ = await build(redis, api)
    await fetcher.init_cursors()
    api.add(msg(2), msg(3))
    assert await fetcher.fetch_peer(PEER) == 2
    assert await fetcher.fetch_peer(PEER) == 0
    assert drain(raw) == [2, 3]


async def test_empty_chat_gets_zero_cursor(redis):
    fetcher, _, _, _ = await build(redis, FakeApi())
    await fetcher.init_cursors()
    assert await redis.get(f"vk:cursor:{PEER}") == "0" and fetcher.enq_cursor[PEER] == 0


async def test_gap_larger_than_history_takes_latest_and_jumps_to_newest(redis):
    api = FakeApi()
    api.add(msg(10))
    fetcher, raw, _, _ = await build(redis, api)
    await fetcher.init_cursors()
    api.add(*(msg(c) for c in range(11, 211)))
    await fetcher.fetch_peer(PEER)
    got = drain(raw)
    assert len(got) == 50 and got[0] == 161 and got[-1] == 210
    assert fetcher.enq_cursor[PEER] == 210


async def test_poll_survives_vk_error_and_continues(redis):
    from app.vk.api import VkError

    class Flaky(FakeApi):
        async def get_history(self, peer_id, count=50):
            if peer_id == OTHER:
                raise VkError(7, "нет доступа")
            return await super().get_history(peer_id, count)

    api = Flaky()
    fetcher, raw, _, _ = await build(redis, api, peers=(OTHER, PEER))
    fetcher.enq_cursor.update({OTHER: 0, PEER: 0})
    api.add(msg(1))
    await fetcher.poll([OTHER, PEER])
    assert drain(raw) == [1]


async def test_route_added_while_running_starts_from_latest_message(redis):
    api = FakeApi()
    api.add(msg(1), msg(2), msg(3))
    fetcher, raw, _, routes = await build(redis, api)
    await fetcher.init_cursors()
    # новая беседа добавлена командой бота уже после старта; в ней есть старые сообщения
    api.add(*(msg(c, peer_id=OTHER) for c in (7, 8, 9)))
    await routes.add(OTHER, "5", "Новая", "Я")
    await fetcher.poll(routes.peer_ids())
    assert drain(raw) == []                                  # старое не пересылается
    assert await redis.get(f"vk:cursor:{OTHER}") == "9"
    api.add(msg(10, peer_id=OTHER))
    await fetcher.poll(routes.peer_ids())
    assert drain(raw) == [10]


async def test_peers_without_routes_are_not_polled(redis):
    api = FakeApi()
    fetcher, raw, _, routes = await build(redis, api)
    api.add(msg(1, peer_id=OTHER))
    await fetcher.poll([OTHER])
    assert (OTHER, 50) not in api.history_calls and raw.empty()


async def test_forget_resets_cursor_so_returning_chat_has_no_backfill(redis):
    api = FakeApi()
    api.add(msg(1), msg(2))
    fetcher, raw, tracker, routes = await build(redis, api)
    await fetcher.init_cursors()
    await routes.remove(PEER, "5")
    await fetcher.forget(PEER)
    assert await redis.get(f"vk:cursor:{PEER}") is None and PEER not in fetcher.enq_cursor
    api.add(msg(3), msg(4))                                  # пока маршрута не было
    await routes.add(PEER, "5", "Чат", "Я")                  # беседу вернули
    await fetcher.poll([PEER])
    assert drain(raw) == []                                  # пропущенное не пересылается
    assert await redis.get(f"vk:cursor:{PEER}") == "4"


async def test_run_loop_picks_up_signalled_and_new_chats(redis):
    api = FakeApi()
    api.add(msg(1))
    routes = RouteStore(redis)
    await routes.add(PEER, "5", "Чат", "Я")
    signals: asyncio.Queue = asyncio.Queue()
    raw: asyncio.Queue = asyncio.Queue()
    fetcher = Fetcher(api, redis, routes, signals, raw, CursorTracker(redis), poll_interval=0.05, sleep=no_sleep)
    await fetcher.init_cursors()
    task = asyncio.create_task(fetcher.run())
    api.add(msg(2))
    signals.put_nowait(PEER)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if not raw.empty():
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert drain(raw) == [2]
