"""Сборка всего конвейера задачами, как в main: fetcher → preprocess → получатели."""
import asyncio

import httpx

from app.delivery.dedup import Dedup
from app.delivery.dest_manager import DestManager
from app.pipeline.fetcher import Fetcher
from app.pipeline.preprocess import Preprocessor
from app.pipeline.tracker import CursorTracker
from app.routes import RouteStore
from tests.helpers import FakeApi, FakeNotifier, FakeSink, msg, no_sleep

PEER = 2000000001
NEW_PEER = 2000000002


async def test_full_flow_with_running_tasks_restart_and_route_added_at_runtime(redis):
    api = FakeApi()
    api.add(msg(1, "старое"), msg(2, "старое 2"))
    sink = FakeSink()
    routes = RouteStore(redis)
    await routes.add(PEER, "5", "Чат", "Я")

    async def start():
        await routes.load()
        signals: asyncio.Queue = asyncio.Queue()
        raw: asyncio.Queue = asyncio.Queue()
        tracker = CursorTracker(redis)
        fetcher = Fetcher(api, redis, routes, signals, raw, tracker, poll_interval=0.05)
        await fetcher.init_cursors()
        manager = DestManager(Dedup(redis), sink, FakeNotifier(), tracker, min_interval=0, sleep=no_sleep)
        pre = Preprocessor(api=api, http=httpx.AsyncClient(), routes=routes, dest_manager=manager,
                           raw_queue=raw, tracker=tracker, notifier=FakeNotifier(), self_id=1, sleep=no_sleep)
        tasks = [asyncio.create_task(c) for c in (fetcher.run(), pre.run())]
        return tasks, signals, manager

    async def stop(tasks, manager):
        for t in [*tasks, *manager.tasks.values()]:
            t.cancel()
        await asyncio.gather(*tasks, *manager.tasks.values(), return_exceptions=True)

    async def wait_for(predicate):
        for _ in range(200):
            await asyncio.sleep(0.01)
            if predicate():
                return

    tasks, signals, manager = await start()
    await asyncio.sleep(0.1)
    assert sink.sent == []                                   # первый запуск: ничего не пересылаем

    api.add(msg(3, "новое"))
    signals.put_nowait(PEER)
    await wait_for(lambda: sink.sent)
    assert [p.text for _, p, _ in sink.sent] == ["новое"]
    await asyncio.sleep(0.05)
    assert await redis.get(f"vk:cursor:{PEER}") == "3"

    # маршрут добавлен «на лету»: новый получатель и новая беседа без перезапуска
    api.add(msg(1, "старое в новой", peer_id=NEW_PEER))
    await routes.add(NEW_PEER, "77", "Новая беседа", "Канал")
    await asyncio.sleep(0.15)                                # полный опрос подхватывает беседу
    assert len(sink.sent) == 1                               # её старые сообщения не пересылаются
    api.add(msg(2, "свежее в новой", peer_id=NEW_PEER))
    await wait_for(lambda: len(sink.sent) == 2)
    assert sink.sent[1][0] == 77 and sink.sent[1][1].text == "свежее в новой"
    await stop(tasks, manager)

    # перезапуск: сообщения, пришедшие пока сервис стоял, пересылаются один раз
    api.add(msg(4, "пока стояли"))
    tasks, _, manager = await start()
    await wait_for(lambda: len(sink.sent) >= 3)
    await asyncio.sleep(0.1)
    assert [p.text for _, p, _ in sink.sent] == ["новое", "свежее в новой", "пока стояли"]
    await stop(tasks, manager)
