"""Обработка заданий одним получателем (FR-9)."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from app.constants import DEST_MIN_INTERVAL_SEC
from app.delivery.dedup import Dedup
from app.delivery.formatting import Post
from app.delivery.telegram_sink import DeliveryError
from app.logutil import log_result
from app.pipeline.preprocess import Job

logger = logging.getLogger(__name__)


class DestWorker:
    def __init__(
        self,
        dest_id: str,
        chat_id: int,
        queue: "asyncio.Queue[Job]",
        dedup: Dedup,
        sink: Any,
        notifier: Any,
        tracker: Any,
        *,
        min_interval: float = DEST_MIN_INTERVAL_SEC,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.dest_id = dest_id
        self._chat_id = chat_id
        self._queue = queue
        self._dedup = dedup
        self._sink = sink
        self._notifier = notifier
        self._tracker = tracker
        self._min_interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._last_send: float | None = None
        self.busy = False
        self.stopping = False

    async def run(self) -> None:
        while not self.stopping:
            job = await self._queue.get()
            self.busy = True
            try:
                await self.handle(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                # воркер должен жить: сбой Redis или баг не останавливает получателя
                logger.exception("dest %s: ошибка обработки задания cmid=%s", self.dest_id, job.cmid)
            finally:
                self.busy = False
                self._queue.task_done()

    async def handle(self, job: Job) -> None:
        try:
            await self._handle(job)
        finally:
            # после любого исхода: уменьшить счётчик, при нуле — завершить сообщение
            job.remaining -= 1
            if job.remaining <= 0:
                await self._tracker.complete(job.peer_id, job.cmid)

    async def _handle(self, job: Job) -> None:
        title, cmid, dest = job.chat_title, job.cmid, self.dest_id

        # дедупликация «а»: то же сообщение этому получателю
        if await self._dedup.seen_msg(dest, job.peer_id, cmid):
            log_result(logger, title, cmid, dest, "дубль (а)")
            return
        # дедупликация «б»: тот же контент этому получателю за 7 суток
        first = await self._dedup.seen_content(dest, job.content_hash)
        if first is not None:
            log_result(logger, title, cmid, dest, f"дубль (б) of {first}")
            return

        await self._pace()
        post = Post(
            title=title,
            author_name=job.author_name,
            author_url=job.author_url,
            text=job.text,
            other_types=job.other_types,
            message_url=job.message_url,
        )
        try:
            await self._sink.send_post(self._chat_id, post, job.photos)
        except DeliveryError as e:
            await self._fail(job, e.error_class, e.text)
            return
        except Exception as e:  # неожиданная ошибка не должна останавливать получателя
            logger.exception("dest %s: неожиданная ошибка отправки", dest)
            await self._fail(job, type(e).__name__, str(e) or type(e).__name__)
            return
        finally:
            self._last_send = self._clock()

        await self._dedup.mark(dest, job.peer_id, cmid, job.content_hash)
        log_result(logger, title, cmid, dest, f"отправлено → {dest}")

    async def _fail(self, job: Job, error_class: str, text: str) -> None:
        log_result(logger, job.chat_title, job.cmid, self.dest_id,
                   f"ошибка: {error_class}", logging.ERROR)
        await self._notifier.delivery_error(
            self.dest_id, job.chat_title, job.message_url, error_class, text
        )

    async def _pace(self) -> None:
        """Пауза DEST_MIN_INTERVAL_SEC между отправками в один чат."""
        if self._last_send is None:
            return
        wait = self._last_send + self._min_interval - self._clock()
        if wait > 0:
            await self._sleep(wait)
