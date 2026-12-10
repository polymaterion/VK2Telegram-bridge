"""Получатели создаются по мере появления маршрутов: очередь и корутина на каждый чат Telegram."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from app.constants import DEST_MIN_INTERVAL_SEC, QUEUE_MAXSIZE
from app.delivery.dedup import Dedup
from app.delivery.dest_worker import DestWorker


class DestManager:
    def __init__(
        self,
        dedup: Dedup,
        sink: Any,
        notifier: Any,
        tracker: Any,
        *,
        min_interval: float = DEST_MIN_INTERVAL_SEC,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        autostart: bool = True,
    ) -> None:
        self._args = (dedup, sink, notifier, tracker)
        self._kwargs = {"min_interval": min_interval, "sleep": sleep, "clock": clock}
        self._autostart = autostart
        self.queues: dict[str, asyncio.Queue] = {}
        self.workers: dict[str, DestWorker] = {}
        self.tasks: dict[str, asyncio.Task] = {}

    def queue(self, dest_id: str) -> asyncio.Queue:
        """Очередь получателя; при первом обращении создаёт её и запускает воркер."""
        if dest_id not in self.queues:
            queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
            worker = DestWorker(dest_id, int(dest_id), queue, *self._args, **self._kwargs)
            self.queues[dest_id] = queue
            self.workers[dest_id] = worker
            if self._autostart:
                self.tasks[dest_id] = asyncio.create_task(worker.run())
        return self.queues[dest_id]
