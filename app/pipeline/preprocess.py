"""Фильтр, разбор, фото, хэш, автор, раздача по получателям (FR-8)."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from app.constants import (
    ALBUM_LIMIT,
    MSG_LINK_ID_FIELD,
    PHOTO_MAX_BYTES,
    RETRY_ATTEMPTS,
    RETRY_BACKOFF_SEC,
)
from app.delivery.dedup import content_hash
from app.logutil import log_result
from app.pipeline.normalize import PhotoRef, normalize
from app.vk.api import TokenExpired, VkError
from app.vk.models import VkMessage

logger = logging.getLogger(__name__)


@dataclass
class Job:
    peer_id: int
    cmid: int
    chat_title: str
    author_name: str
    author_url: str
    text: str
    other_types: list[str]
    photos: list[bytes]
    content_hash: str
    message_url: str
    remaining: int
    dests: list[str] = field(default_factory=list)


class PhotoDownloadError(Exception):
    pass


class Preprocessor:
    def __init__(
        self,
        *,
        api: Any,
        http: httpx.AsyncClient,
        routes: Any,          # RouteStore: dests_for(peer), title(peer)
        dest_manager: Any,    # DestManager: queue(dest_id)
        raw_queue: "asyncio.Queue[VkMessage]",
        tracker: Any,
        notifier: Any,
        self_id: int,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api = api
        self._http = http
        self._routes = routes
        self._dests = dest_manager
        self._raw = raw_queue
        self._tracker = tracker
        self._notifier = notifier
        self._self_id = self_id
        self._sleep = sleep
        self._authors: dict[int, tuple[str, str]] = {}

    async def run(self) -> None:
        while True:
            message = await self._raw.get()
            try:
                await self.process(message)
            except (TokenExpired, asyncio.CancelledError):
                raise
            except Exception:
                # курсор не продвигаем: после перезапуска сообщение будет обработано заново,
                # дубли отсекает дедупликация
                logger.exception("preprocess: необработанная ошибка, cmid=%s", message.cmid)

    # ---- шаги FR-8 ----

    async def process(self, m: VkMessage) -> None:
        title = self._routes.title(m.peer_id)

        # 1. фильтр
        reason = None
        if m.out:
            reason = "исходящее"
        elif m.from_id == self._self_id:
            reason = "собственное"
        elif m.has_action:
            reason = "служебное событие беседы"
        if reason:
            log_result(logger, title, m.cmid, None, f"пропущено: {reason}")
            await self._tracker.complete(m.peer_id, m.cmid)
            return

        # 2. разбор
        norm = normalize(m)

        # 3. пустое сообщение
        if not norm.combined_text and not norm.photos:
            log_result(logger, title, m.cmid, None, "пропущено: нет текста и фото")
            await self._tracker.complete(m.peer_id, m.cmid)
            return

        dests = list(self._routes.dests_for(m.peer_id))
        message_url = self._message_url(m)

        # 4. фото
        photos: list[bytes] = []
        try:
            for ref in norm.photos[:ALBUM_LIMIT]:
                photos.append(await self._download_photo(ref))
        except PhotoDownloadError as e:
            log_result(logger, title, m.cmid, None, f"пропущено: фото не скачано ({e})", logging.ERROR)
            for dest in dests:
                await self._notifier.delivery_error(
                    dest, title, message_url, "PhotoDownloadError", f"не удалось скачать фото: {e}"
                )
            await self._tracker.complete(m.peer_id, m.cmid)
            return

        # 5. хэш содержимого
        chash = content_hash(norm.combined_text, photos)

        # 6. автор
        author_name, author_url = await self._author(m.from_id)

        # 8. раздача
        if not dests:
            await self._tracker.complete(m.peer_id, m.cmid)
            return
        job = Job(
            peer_id=m.peer_id,
            cmid=m.cmid,
            chat_title=title,
            author_name=author_name,
            author_url=author_url,
            text=norm.combined_text,
            other_types=norm.other_types,
            photos=photos,
            content_hash=chash,
            message_url=message_url,
            remaining=len(dests),
            dests=dests,
        )
        for dest in dests:
            await self._dests.queue(dest).put(job)

    def _message_url(self, m: VkMessage) -> str:
        # 7. ссылка на сообщение (в живом ВК она открывает беседу, без прокрутки к сообщению)
        value = getattr(m, MSG_LINK_ID_FIELD)
        return f"https://vk.ru/im?sel=c{m.peer_id - 2000000000}&msgid={value}"

    async def _download_photo(self, ref: PhotoRef) -> bytes:
        """Крупнейший вариант; если больше PHOTO_MAX_BYTES — следующий по убыванию."""
        for url, _w, _h in ref.variants:
            data = await self._download(url)
            if len(data) <= PHOTO_MAX_BYTES:
                return data
        raise PhotoDownloadError("все варианты фото больше лимита")

    async def _download(self, url: str) -> bytes:
        last = "ошибка"
        for attempt in range(RETRY_ATTEMPTS):
            try:
                resp = await self._http.get(url)
                if resp.status_code == 200:
                    return resp.content
                last = f"HTTP {resp.status_code}"
            except httpx.HTTPError as e:
                last = type(e).__name__
            if attempt < RETRY_ATTEMPTS - 1:
                await self._sleep(RETRY_BACKOFF_SEC[attempt])
        raise PhotoDownloadError(last)

    async def _author(self, from_id: int) -> tuple[str, str]:
        if from_id in self._authors:
            return self._authors[from_id]
        url = f"https://vk.ru/id{from_id}" if from_id > 0 else f"https://vk.ru/club{abs(from_id)}"
        try:
            if from_id > 0:
                name = await self._api.get_user_name(from_id)
            else:
                name = await self._api.get_group_name(abs(from_id))
            if not name:
                raise VkError(-1, "пустое имя")
        except (VkError, httpx.HTTPError, KeyError, IndexError, TypeError) as e:
            logger.warning("автор %s: не удалось получить имя (%s)", from_id, type(e).__name__)
            return f"id{from_id}", url  # без кэша: попробуем снова на следующем сообщении
        self._authors[from_id] = (name, url)
        return name, url
