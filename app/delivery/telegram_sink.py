"""Отправка в Telegram: режимы FR-11, повторы и ошибки FR-12."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import BufferedInputFile, InputMediaPhoto, LinkPreviewOptions

from app.constants import (
    ALBUM_LIMIT,
    CAPTION_LIMIT,
    DEST_MIN_INTERVAL_SEC,
    RETRY_ATTEMPTS,
    RETRY_BACKOFF_SEC,
)
from app.delivery.formatting import Post, build_html, split_post

logger = logging.getLogger(__name__)

ACCESS_MARKERS = ("chat not found", "bot was kicked", "bot was blocked", "bot is not a member")


class DeliveryError(Exception):
    """Публикация не удалась (после повторов или сразу при ошибке доступа)."""

    def __init__(self, error_class: str, text: str, *, access: bool = False) -> None:
        super().__init__(text)
        self.error_class = error_class
        self.text = text
        self.access = access


def _is_access_error(exc: Exception) -> bool:
    if isinstance(exc, TelegramForbiddenError):
        return True
    if isinstance(exc, TelegramBadRequest):
        message = str(exc).lower()
        return any(marker in message for marker in ACCESS_MARKERS)
    return False


class TelegramSink:
    def __init__(
        self,
        bot: Any,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        min_interval: float = DEST_MIN_INTERVAL_SEC,
    ) -> None:
        self._bot = bot
        self._sleep = sleep
        self._min_interval = min_interval

    async def _call(self, factory: Callable[[], Awaitable[Any]]) -> Any:
        """Вызов Telegram: до RETRY_ATTEMPTS попыток; ошибки доступа — без повторов."""
        last: Exception | None = None
        for attempt in range(RETRY_ATTEMPTS):
            try:
                return await factory()
            except TelegramRetryAfter as e:
                last = e
                if attempt < RETRY_ATTEMPTS - 1:
                    await self._sleep(e.retry_after)
            except TelegramAPIError as e:
                if _is_access_error(e):
                    raise DeliveryError(type(e).__name__, str(e), access=True) from e
                last = e
                if attempt < RETRY_ATTEMPTS - 1:
                    await self._sleep(RETRY_BACKOFF_SEC[attempt])
            except (asyncio.TimeoutError, OSError) as e:
                last = e
                if attempt < RETRY_ATTEMPTS - 1:
                    await self._sleep(RETRY_BACKOFF_SEC[attempt])
        assert last is not None
        raise DeliveryError(type(last).__name__, str(last) or type(last).__name__)

    # ---- примитивы ----

    async def _text(self, chat_id: int, html_text: str) -> None:
        await self._call(
            lambda: self._bot.send_message(
                chat_id,
                html_text,
                parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        )

    async def _photos(self, chat_id: int, photos: list[bytes], caption: str | None) -> None:
        photos = photos[:ALBUM_LIMIT]
        if len(photos) == 1:
            await self._call(
                lambda: self._bot.send_photo(
                    chat_id,
                    BufferedInputFile(photos[0], filename="photo1.jpg"),
                    caption=caption,
                    parse_mode="HTML" if caption else None,
                )
            )
            return

        def media() -> list[InputMediaPhoto]:
            # объекты создаются заново для каждой попытки и каждого получателя
            return [
                InputMediaPhoto(
                    media=BufferedInputFile(data, filename=f"photo{i + 1}.jpg"),
                    caption=caption if i == 0 else None,
                    parse_mode="HTML" if (i == 0 and caption) else None,
                )
                for i, data in enumerate(photos)
            ]

        await self._call(lambda: self._bot.send_media_group(chat_id, media=media()))

    # ---- публикация ----

    async def send_post(self, chat_id: int, post: Post, photos: list[bytes]) -> None:
        full = build_html(post)
        if not photos:
            await self._send_text_parts(chat_id, post)
        elif len(full) <= CAPTION_LIMIT:
            await self._photos(chat_id, photos, full)
        else:
            await self._photos(chat_id, photos, None)
            await self._sleep(self._min_interval)
            await self._send_text_parts(chat_id, post)

    async def _send_text_parts(self, chat_id: int, post: Post) -> None:
        for i, part in enumerate(split_post(post)):
            if i:
                await self._sleep(self._min_interval)
            await self._text(chat_id, part)
