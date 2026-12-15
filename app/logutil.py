"""Логирование: формат строк (FR-16) и защита секретов."""
from __future__ import annotations

import logging
import sys


class RedactFilter(logging.Filter):
    """Заменяет известные секреты в сообщениях на ***."""

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()

    def add(self, secret: str | None) -> None:
        if secret and len(secret) > 8:
            self._secrets.add(secret)

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            msg = record.getMessage()
            for s in self._secrets:
                msg = msg.replace(s, "***")
            record.msg, record.args = msg, ()
        return True


redactor = RedactFilter()


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.addFilter(redactor)
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # httpx пишет URL запросов (в них бывает ключ Long Poll)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)   # «Update ... is not handled» на каждое сообщение


def log_result(
    logger: logging.Logger,
    title: str,
    cmid: int,
    dest: str | None,
    result: str,
    level: int = logging.INFO,
) -> None:
    """Строка лога: чат, cmid, получатель, результат (FR-16)."""
    logger.log(level, "[%s] cmid=%s dest=%s %s", title, cmid, dest or "-", result)
