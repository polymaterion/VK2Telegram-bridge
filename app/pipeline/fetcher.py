"""Чтение сообщений по курсору (FR-4, FR-5, FR-6). Беседы берутся из хранилища маршрутов."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Sequence

import httpx

from app.constants import HISTORY_COUNT, POLL_INTERVAL_SEC, VK_ERROR_PAUSE_SEC
from app.delivery.dedup import cursor_key
from app.routes import RouteStore
from app.vk.api import VkError

logger = logging.getLogger(__name__)


class Fetcher:
    def __init__(
        self,
        api: Any,
        redis: Any,
        routes: RouteStore,
        signals: "asyncio.Queue[int]",
        raw_queue: "asyncio.Queue[Any]",
        tracker: Any,
        *,
        poll_interval: float = POLL_INTERVAL_SEC,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = api
        self._redis = redis
        self._routes = routes
        self._signals = signals
        self._raw = raw_queue
        self._tracker = tracker
        self._poll = poll_interval
        self._sleep = sleep
        self._clock = clock
        self.enq_cursor: dict[int, int] = {}

    async def _ensure_cursor(self, peer_id: int) -> None:
        """FR-6: курсор из Redis; если его нет — последнее сообщение беседы (старое не пересылаем)."""
        if peer_id in self.enq_cursor:
            return
        value = await self._redis.get(cursor_key(peer_id))
        if value is not None:
            self.enq_cursor[peer_id] = int(value)
            return
        latest = await self._api.get_history(peer_id, 1)
        cursor = latest[0].cmid if latest else 0
        await self._redis.set(cursor_key(peer_id), cursor)
        self.enq_cursor[peer_id] = cursor
        logger.info("[%s] новая беседа в маршрутах: курсор = %s, пересылка со следующих сообщений",
                    self._routes.title(peer_id), cursor)

    async def init_cursors(self) -> None:
        for peer_id in self._routes.peer_ids():
            await self._ensure_cursor(peer_id)

    async def forget(self, peer_id: int) -> None:
        """У беседы не осталось маршрутов: сбросить курсор, чтобы при возврате не пересылать пропущенное."""
        self.enq_cursor.pop(peer_id, None)
        self._tracker.forget(peer_id)
        await self._redis.delete(cursor_key(peer_id))

    async def fetch_peer(self, peer_id: int) -> int:
        """FR-5: новые сообщения → tracker и raw_queue. Возвращает число поставленных в очередь."""
        await self._ensure_cursor(peer_id)
        history = await self._api.get_history(peer_id, HISTORY_COUNT)
        cursor = self.enq_cursor[peer_id]
        new = sorted((m for m in history if m.cmid > cursor), key=lambda m: m.cmid)
        if len(new) >= HISTORY_COUNT:
            logger.warning("peer %s: пропущено больше %s сообщений, берутся последние",
                           peer_id, HISTORY_COUNT)
        for message in new:
            if peer_id not in self._routes:   # маршрут удалили, пока шли запросы
                break
            self._tracker.register(peer_id, message.cmid)
            await self._raw.put(message)
            self.enq_cursor[peer_id] = message.cmid
        return len(new)

    async def poll(self, peer_ids: Sequence[int]) -> None:
        for peer_id in peer_ids:
            if peer_id not in self._routes:
                continue
            try:
                await self.fetch_peer(peer_id)
            except (VkError, httpx.HTTPError) as e:
                # TokenExpired не ловим: он завершает работу сервиса (FR-13)
                logger.error("fetcher: peer %s: %s", peer_id, e)
                await self._sleep(VK_ERROR_PAUSE_SEC)

    async def run(self) -> None:
        last_full: float | None = None
        while True:
            signalled: set[int] = set()
            try:
                signalled.add(await asyncio.wait_for(self._signals.get(), timeout=self._poll))
                while not self._signals.empty():
                    signalled.add(self._signals.get_nowait())
            except asyncio.TimeoutError:
                pass
            now = self._clock()
            if last_full is None or now - last_full >= self._poll:
                last_full = now
                targets = self._routes.peer_ids()
            else:
                targets = [p for p in self._routes.peer_ids() if p in signalled]
            await self.poll(targets)
