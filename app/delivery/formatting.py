"""HTML-формат публикации, подпись, разбиение длинного текста (FR-10, FR-11)."""
from __future__ import annotations

import html
from dataclasses import dataclass, field

from app.constants import TEXT_LIMIT


@dataclass
class Post:
    title: str
    author_name: str
    author_url: str
    text: str
    other_types: list[str] = field(default_factory=list)
    message_url: str = ""


def _esc(value: str) -> str:
    return html.escape(value, quote=False)


def _header(post: Post) -> str:
    href = html.escape(post.author_url, quote=True)
    return f'{_esc(post.title)}\n<a href="{href}">{_esc(post.author_name)}</a>'


def _tail(post: Post) -> str:
    lines = []
    if post.text and post.other_types:
        lines.append(f"[вложения: {_esc(', '.join(post.other_types))}]")
    href = html.escape(post.message_url, quote=True)
    lines.append(f'<a href="{href}">Ссылка на сообщение</a>')
    return "\n".join(lines)


def build_html(post: Post) -> str:
    """Публикация целиком, одной строкой HTML."""
    parts = [_header(post)]
    if post.text:
        parts.append(_esc(post.text))
    parts.append(_tail(post))
    return "\n".join(parts)


def _take_chunk(text: str, budget: int) -> tuple[str, str]:
    """Отрезает от text начало, у которого длина после экранирования ≤ budget.

    Граница — пробел или перевод строки; если её нет — по символам.
    """
    budget = max(budget, 1)
    used = 0
    n = 0
    for ch in text:
        size = len(_esc(ch))
        if used + size > budget:
            break
        used += size
        n += 1
    if n >= len(text):
        return text, ""
    cut = max(text.rfind(" ", 0, n + 1), text.rfind("\n", 0, n + 1))
    if cut > 0:
        return text[:cut].rstrip(), text[cut:].lstrip()
    return text[:n], text[n:]


def split_post(post: Post, limit: int = TEXT_LIMIT) -> list[str]:
    """Части текстовой публикации; длина HTML каждой ≤ limit.

    Шапка — в первой части, строки «[вложения]» и ссылка — в последней.
    """
    full = build_html(post)
    if len(full) <= limit:
        return [full]

    head = _header(post)
    tail = _tail(post)
    chunks: list[str] = []
    rest = post.text
    first = True
    while rest:
        budget = limit - len(head) - 1 if first else limit
        chunk, rest = _take_chunk(rest, budget)
        if not chunk:  # защита от зацикливания
            chunk, rest = rest[:1], rest[1:]
        chunks.append(_esc(chunk))
        first = False

    parts = list(chunks)
    parts[0] = f"{head}\n{parts[0]}"
    if len(parts[-1]) + 1 + len(tail) <= limit:
        parts[-1] = f"{parts[-1]}\n{tail}"
    else:
        parts.append(tail)
    return parts
