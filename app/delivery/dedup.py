"""Ключи Redis и дедупликация «а» / «б» (FR-9)."""
from __future__ import annotations

import hashlib

from app.constants import DEDUP_TTL_SEC


def cursor_key(peer_id: int) -> str:
    return f"vk:cursor:{peer_id}"


def msg_key(dest_id: str, peer_id: int, cmid: int) -> str:
    return f"vk:seen:msg:{dest_id}:{peer_id}:{cmid}"


def content_key(dest_id: str, content_hash: str) -> str:
    return f"vk:seen:content:{dest_id}:{content_hash}"


def content_hash(text: str, photo_bytes: list[bytes]) -> str:
    norm = " ".join(text.casefold().split())
    photo_part = b"\x00".join(hashlib.sha256(b).hexdigest().encode() for b in photo_bytes)
    return hashlib.sha256(norm.encode() + b"\x00" + photo_part).hexdigest()


class Dedup:
    def __init__(self, redis, ttl: int = DEDUP_TTL_SEC) -> None:
        self._redis = redis
        self._ttl = ttl

    async def seen_msg(self, dest_id: str, peer_id: int, cmid: int) -> bool:
        return bool(await self._redis.exists(msg_key(dest_id, peer_id, cmid)))

    async def seen_content(self, dest_id: str, chash: str) -> str | None:
        """Значение ключа («peer_id:cmid» первой публикации) или None."""
        value = await self._redis.get(content_key(dest_id, chash))
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    async def mark(self, dest_id: str, peer_id: int, cmid: int, chash: str) -> None:
        await self._redis.set(msg_key(dest_id, peer_id, cmid), "1", ex=self._ttl)
        await self._redis.set(content_key(dest_id, chash), f"{peer_id}:{cmid}", ex=self._ttl)
