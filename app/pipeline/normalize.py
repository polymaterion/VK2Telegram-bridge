"""Разбор сообщения: текст, фото, типы прочих вложений (FR-8, шаг 2)."""
from __future__ import annotations

from dataclasses import dataclass, field

from app.vk.models import VkMessage

TYPE_NAMES = {
    "video": "видео",
    "doc": "документ",
    "audio": "аудио",
    "audio_message": "голосовое",
    "sticker": "стикер",
    "link": "ссылка",
    "poll": "опрос",
    "wall": "запись",
    "market": "товар",
    "graffiti": "граффити",
}


@dataclass(frozen=True)
class PhotoRef:
    # (url, width, height), по убыванию площади
    variants: tuple[tuple[str, int, int], ...]


@dataclass
class Normalized:
    combined_text: str = ""
    photos: list[PhotoRef] = field(default_factory=list)
    other_types: list[str] = field(default_factory=list)


def _variants(photo: dict) -> tuple[tuple[str, int, int], ...]:
    items = []
    for size in photo.get("sizes") or []:
        if isinstance(size, dict) and size.get("url"):
            items.append((size["url"], int(size.get("width") or 0), int(size.get("height") or 0)))
    items.sort(key=lambda v: v[1] * v[2], reverse=True)
    return tuple(items)


def normalize(message: VkMessage) -> Normalized:
    """Обход сообщения и всех fwd_messages в глубину в порядке документа.

    reply_message не разбирается: участвует только собственный текст сообщения.
    """
    texts: list[str] = []
    photos: list[PhotoRef] = []
    other: list[str] = []

    def visit(node: VkMessage) -> None:
        text = (node.text or "").strip()
        if text:
            texts.append(text)
        for att in node.attachments:
            kind = att.get("type")
            if kind == "photo":
                body = att.get("photo")
                if isinstance(body, dict):
                    variants = _variants(body)
                    if variants:
                        photos.append(PhotoRef(variants))
            elif kind:
                name = TYPE_NAMES.get(kind, str(kind))
                if name not in other:
                    other.append(name)
        for fwd in node.fwd_messages:
            visit(fwd)

    visit(message)
    return Normalized("\n".join(texts), photos, other)
