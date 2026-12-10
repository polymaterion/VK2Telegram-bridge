"""Разбор ответа messages.getHistory в датаклассы."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class VkMessage:
    id: int
    conversation_message_id: int
    peer_id: int
    from_id: int
    out: bool
    text: str
    has_action: bool = False
    attachments: list[dict] = field(default_factory=list)
    fwd_messages: list["VkMessage"] = field(default_factory=list)

    @property
    def cmid(self) -> int:
        return self.conversation_message_id


def parse_message(d: dict[str, Any]) -> VkMessage:
    return VkMessage(
        id=int(d.get("id") or 0),
        conversation_message_id=int(d.get("conversation_message_id") or 0),
        peer_id=int(d.get("peer_id") or 0),
        from_id=int(d.get("from_id") or 0),
        out=bool(d.get("out")),
        text=d.get("text") or "",
        has_action="action" in d,
        attachments=[a for a in (d.get("attachments") or []) if isinstance(a, dict)],
        fwd_messages=[parse_message(x) for x in (d.get("fwd_messages") or []) if isinstance(x, dict)],
    )


def parse_history(resp: Any) -> list[VkMessage]:
    items = (resp or {}).get("items") or []
    return [parse_message(x) for x in items if isinstance(x, dict)]
