"""Маршруты «беседа ВК → чаты Telegram». Хранятся в Redis, управляются командами бота."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterator

ROUTES_KEY = "vk:routes"  # hash: peer_id -> JSON {"title": str, "dests": {chat_id: название чата TG}}


@dataclass
class RouteEntry:
    peer_id: int
    title: str
    dests: dict[str, str] = field(default_factory=dict)  # chat_id (строкой) -> название чата Telegram


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class RouteStore:
    """Кэш в памяти + запись в Redis. Идентификатор получателя — chat_id Telegram строкой."""

    def __init__(self, redis) -> None:
        self._redis = redis
        self._routes: dict[int, RouteEntry] = {}

    async def load(self) -> None:
        routes: dict[int, RouteEntry] = {}
        for peer, blob in (await self._redis.hgetall(ROUTES_KEY)).items():
            try:
                data = json.loads(_text(blob))
                entry = RouteEntry(
                    peer_id=int(_text(peer)),
                    title=str(data.get("title") or _text(peer)),
                    dests={str(k): str(v) for k, v in (data.get("dests") or {}).items()},
                )
            except (ValueError, TypeError, AttributeError):
                continue
            if entry.dests:
                routes[entry.peer_id] = entry
        self._routes = routes

    # ---- чтение (синхронное: используют fetcher, Long Poll, preprocess) ----

    def __contains__(self, peer_id: object) -> bool:
        return peer_id in self._routes

    def __iter__(self) -> Iterator[int]:
        return iter(sorted(self._routes))

    def __len__(self) -> int:
        return len(self._routes)

    def peer_ids(self) -> list[int]:
        return sorted(self._routes)

    def dests_for(self, peer_id: int) -> tuple[str, ...]:
        entry = self._routes.get(peer_id)
        return tuple(entry.dests) if entry else ()

    def title(self, peer_id: int) -> str:
        entry = self._routes.get(peer_id)
        return entry.title if entry else str(peer_id)

    def entries(self) -> list[RouteEntry]:
        return [self._routes[p] for p in sorted(self._routes)]

    def has(self, peer_id: int, dest_id: str) -> bool:
        entry = self._routes.get(peer_id)
        return bool(entry and dest_id in entry.dests)

    # ---- запись ----

    async def _save(self, entry: RouteEntry) -> None:
        blob = json.dumps({"title": entry.title, "dests": entry.dests}, ensure_ascii=False)
        await self._redis.hset(ROUTES_KEY, str(entry.peer_id), blob)

    async def add(self, peer_id: int, dest_id: str, vk_title: str, tg_title: str) -> bool:
        """True — маршрут новый; False — такой уже был (названия обновлены)."""
        entry = self._routes.get(peer_id)
        is_new = entry is None or dest_id not in entry.dests
        if entry is None:
            entry = RouteEntry(peer_id, vk_title)
            self._routes[peer_id] = entry
        entry.title = vk_title
        entry.dests[dest_id] = tg_title
        await self._save(entry)
        return is_new

    async def remove(self, peer_id: int, dest_id: str) -> tuple[bool, bool]:
        """(маршрут был удалён, у беседы не осталось ни одного маршрута)."""
        entry = self._routes.get(peer_id)
        if entry is None or dest_id not in entry.dests:
            return False, False
        del entry.dests[dest_id]
        if entry.dests:
            await self._save(entry)
            return True, False
        del self._routes[peer_id]
        await self._redis.hdel(ROUTES_KEY, str(peer_id))
        return True, True
