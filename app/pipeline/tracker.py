"""Продвижение курсора: до наибольшего cmid, перед которым всё завершено (FR-7)."""
from __future__ import annotations

from collections import deque

from app.delivery.dedup import cursor_key


class CursorTracker:
    def __init__(self, redis) -> None:
        self._redis = redis
        self._order: dict[int, deque[int]] = {}
        self._done: dict[int, set[int]] = {}

    def register(self, peer_id: int, cmid: int) -> None:
        self._order.setdefault(peer_id, deque()).append(cmid)
        self._done.setdefault(peer_id, set())

    async def complete(self, peer_id: int, cmid: int) -> None:
        order = self._order.get(peer_id)
        if not order or cmid not in order:
            return
        self._done[peer_id].add(cmid)
        advanced: int | None = None
        while order and order[0] in self._done[peer_id]:
            advanced = order.popleft()
            self._done[peer_id].discard(advanced)
        if advanced is not None:
            await self._redis.set(cursor_key(peer_id), advanced)

    def pending(self, peer_id: int) -> int:
        return len(self._order.get(peer_id, ()))

    def forget(self, peer_id: int) -> None:
        """Беседа убрана из маршрутов: незавершённые сообщения больше не ждём."""
        self._order.pop(peer_id, None)
        self._done.pop(peer_id, None)
