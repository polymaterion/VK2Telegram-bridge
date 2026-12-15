"""Общие заглушки для тестов: бот, API, приёмники, фабрики сообщений."""
from __future__ import annotations

import asyncio
from typing import Any

from aiogram.methods import SendMessage

from app.vk.models import VkMessage, parse_message


async def no_sleep(_seconds: float) -> None:
    return None


class SleepRecorder:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def tg_error(cls, message: str = "boom", **kwargs):
    """aiogram-исключения требуют объект метода; подставляем любой."""
    method = SendMessage(chat_id=1, text="x")
    return cls(method=method, message=message, **kwargs)


def msg(
    cmid: int,
    text: str = "",
    *,
    peer_id: int = 2000000001,
    from_id: int = 555,
    out: int = 0,
    attachments: list | None = None,
    fwd: list | None = None,
    action: dict | None = None,
    msg_id: int | None = None,
) -> VkMessage:
    data: dict[str, Any] = {
        "id": msg_id if msg_id is not None else cmid + 100000,
        "conversation_message_id": cmid,
        "peer_id": peer_id,
        "from_id": from_id,
        "out": out,
        "text": text,
        "attachments": attachments or [],
        "fwd_messages": fwd or [],
    }
    if action is not None:
        data["action"] = action
    return parse_message(data)


def photo(*sizes: tuple[str, int, int]) -> dict:
    return {
        "type": "photo",
        "photo": {"sizes": [{"url": u, "width": w, "height": h, "type": "x"} for u, w, h in sizes]},
    }


def fwd_dict(text: str = "", attachments: list | None = None, fwd: list | None = None) -> dict:
    return {
        "id": 1,
        "conversation_message_id": 1,
        "peer_id": 2000000001,
        "from_id": 7,
        "text": text,
        "attachments": attachments or [],
        "fwd_messages": fwd or [],
    }


class FakeBot:
    """Записывает вызовы; ошибки задаются очередью по имени метода."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.failures: dict[str, list[Exception | None]] = {}

    def _maybe_fail(self, name: str) -> None:
        queue = self.failures.get(name)
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                raise exc

    async def send_message(self, *args, **kwargs):
        self.calls.append(("send_message", args, kwargs))
        self._maybe_fail("send_message")

    async def send_photo(self, *args, **kwargs):
        self.calls.append(("send_photo", args, kwargs))
        self._maybe_fail("send_photo")

    async def send_media_group(self, *args, **kwargs):
        self.calls.append(("send_media_group", args, kwargs))
        self._maybe_fail("send_media_group")

    def of(self, name: str) -> list[tuple[tuple, dict]]:
        return [(a, k) for n, a, k in self.calls if n == name]


class FakeApi:
    def __init__(self) -> None:
        self.history: dict[int, list[VkMessage]] = {}
        self.history_calls: list[tuple[int, int]] = []
        self.users: dict[int, str] = {}
        self.groups: dict[int, str] = {}
        self.fail_names = False

    def add(self, *messages: VkMessage) -> None:
        for m in messages:
            self.history.setdefault(m.peer_id, []).append(m)

    async def get_history(self, peer_id: int, count: int = 50) -> list[VkMessage]:
        self.history_calls.append((peer_id, count))
        items = sorted(self.history.get(peer_id, []), key=lambda m: m.cmid, reverse=True)
        return items[:count]

    async def get_user_name(self, user_id: int) -> str:
        if self.fail_names:
            from app.vk.api import VkError
            raise VkError(113, "invalid user")
        return self.users.get(user_id, f"Имя{user_id} Фамилия{user_id}")

    async def get_group_name(self, group_id: int) -> str:
        return self.groups.get(group_id, f"Группа{group_id}")


class FakeSink:
    """Общий приёмник публикаций для всех получателей: ошибки и «затворы» задаются по chat_id."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, Any, list[bytes]]] = []
        self.errors: dict[int, Exception] = {}
        self.gates: dict[int, asyncio.Event] = {}

    async def send_post(self, chat_id, post, photos) -> None:
        gate = self.gates.get(chat_id)
        if gate is not None:
            await gate.wait()
        if chat_id in self.errors:
            raise self.errors[chat_id]
        self.sent.append((chat_id, post, photos))


class FakeNotifier:
    def __init__(self) -> None:
        self.errors: list[tuple] = []
        self.session_expired_calls = 0
        self.session_expired_reasons: list[str] = []

    async def delivery_error(self, dest_id, chat_title, message_url, error_class, error_text):
        self.errors.append((dest_id, chat_title, message_url, error_class, error_text))
        return True

    async def session_expired(self, reason: str = "") -> None:
        self.session_expired_calls += 1
        self.session_expired_reasons.append(reason)
