"""Цикл Long Poll v3 (раздел 4.2, FR-2). Из событий берётся только peer_id."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Container

import httpx

from app.constants import (
    LONGPOLL_MODE,
    LONGPOLL_VERSION,
    LONGPOLL_WAIT_SEC,
    VK_BROWSER_UA,
    VK_ERROR_PAUSE_SEC,
)
from app.vk.api import VkError

logger = logging.getLogger(__name__)

NEW_MESSAGE_CODE = 4


def _server_url(server: str) -> str:
    return server if server.startswith(("http://", "https://")) else f"https://{server}"


async def run_longpoll(
    api: Any,
    signals: "asyncio.Queue[int]",
    chat_ids: Container[int],
    *,
    http: httpx.AsyncClient | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    own = http is None
    http = http or httpx.AsyncClient(headers={"User-Agent": VK_BROWSER_UA})
    state: dict[str, Any] | None = None
    try:
        while True:
            if state is None:
                try:
                    state = dict(await api.get_long_poll_server())
                except VkError as e:
                    logger.error("Long Poll: getLongPollServer: %s", e)
                    await sleep(VK_ERROR_PAUSE_SEC)
                    continue
                except httpx.HTTPError as e:
                    logger.warning("Long Poll: сеть при getLongPollServer: %s", type(e).__name__)
                    await sleep(2)
                    continue
            try:
                resp = await http.get(
                    _server_url(state["server"]),
                    params={
                        "act": "a_check",
                        "key": state["key"],
                        "ts": state["ts"],
                        "wait": LONGPOLL_WAIT_SEC,
                        "mode": LONGPOLL_MODE,
                        "version": LONGPOLL_VERSION,
                    },
                    timeout=LONGPOLL_WAIT_SEC + 20,
                )
                data = resp.json()
                if not isinstance(data, dict):
                    raise ValueError("не словарь")
            except (httpx.HTTPError, ValueError):
                logger.warning("Long Poll: сеть или невалидный JSON, пауза 2 с")
                await sleep(2)
                state = None
                continue

            if "failed" in data:
                if data["failed"] == 1 and "ts" in data:
                    state["ts"] = data["ts"]
                else:
                    state = None
                continue

            state["ts"] = data.get("ts", state["ts"])
            for update in data.get("updates") or []:
                if (
                    isinstance(update, list)
                    and len(update) >= 4
                    and update[0] == NEW_MESSAGE_CODE
                    and update[3] in chat_ids
                ):
                    try:
                        signals.put_nowait(update[3])
                    except asyncio.QueueFull:
                        pass  # допустимо: fetcher опрашивает чаты периодически
    finally:
        if own:
            await http.aclose()
