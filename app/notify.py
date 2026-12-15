"""Уведомления владельцу (FR-13, FR-17)."""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

from app.constants import OWNER_NOTIFY_MIN_INTERVAL_SEC, SESSION_EXPIRED_TEXT

logger = logging.getLogger(__name__)


class Notifier:
    def __init__(
        self,
        bot: Any,
        owner_id: int,
        *,
        min_interval: float = OWNER_NOTIFY_MIN_INTERVAL_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bot = bot
        self._owner_id = owner_id
        self._min_interval = min_interval
        self._clock = clock
        self._last: dict[tuple[str, str], float] = {}

    async def _send(self, text: str) -> None:
        try:
            await self._bot.send_message(self._owner_id, text)  # простой текст, без parse_mode
        except Exception as e:  # владелец мог не запустить бота — это не должно ронять конвейер
            logger.error("не удалось уведомить владельца: %s: %s", type(e).__name__, e)

    async def delivery_error(
        self,
        dest_id: str,
        chat_title: str,
        message_url: str,
        error_class: str,
        error_text: str,
    ) -> bool:
        """Не чаще одного раза за OWNER_NOTIFY_MIN_INTERVAL_SEC на пару (получатель, класс ошибки).

        Остальные случаи только в лог (уровень ERROR). Возвращает True, если уведомление отправлено.
        """
        short = (error_text or error_class)[:200]
        logger.error("ошибка доставки → %s (%s): %s", dest_id, error_class, short)
        key = (dest_id, error_class)
        now = self._clock()
        last = self._last.get(key)
        if last is not None and now - last < self._min_interval:
            return False
        self._last[key] = now
        await self._send(
            "Ошибка доставки\n"
            f"Получатель: {dest_id}\n"
            f"Чат ВК: {chat_title}\n"
            f"Сообщение: {message_url}\n"
            f"Ошибка: {short}"
        )
        return True

    async def session_expired(self, reason: str = "") -> None:
        text = SESSION_EXPIRED_TEXT
        if reason:
            text += f"\nПричина: {reason[:300]}"
        await self._send(text)
