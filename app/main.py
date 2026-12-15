"""Запуск, задачи, завершение (FR-13, FR-14, FR-15)."""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
from typing import Any, Mapping

import httpx
from aiogram import Bot
from redis.asyncio import Redis

from app.bot.commands import RouteCommands, TelegramChecker
from app.bot.handlers import build_dispatcher, publish_menu
from app.config import ConfigError, load_settings
from app.constants import QUEUE_MAXSIZE, VK_BROWSER_UA
from app.delivery.dedup import Dedup
from app.delivery.dest_manager import DestManager
from app.delivery.dest_worker import DestWorker
from app.delivery.telegram_sink import TelegramSink
from app.logutil import redactor, setup_logging
from app.notify import Notifier
from app.pipeline.fetcher import Fetcher
from app.pipeline.preprocess import Preprocessor
from app.pipeline.tracker import CursorTracker
from app.routes import RouteStore
from app.vk.api import TokenExpired, VkApi, VkError
from app.vk.auth import TokenRefresher, TokenStore
from app.vk.longpoll import run_longpoll

logger = logging.getLogger("main")

SHUTDOWN_GRACE_SEC = 10


async def supervise(tasks: Mapping[str, "asyncio.Task[Any]"], stop: asyncio.Event, notifier: Any) -> int:
    """Ждёт сигнал остановки или падения любой задачи. Возвращает код выхода.

    TokenExpired → одно сообщение владельцу и код 0 (FR-13); прочие падения → код 1.
    """
    stop_task = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait([*tasks.values(), stop_task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop_task.cancel()

    failures: list[tuple[str, BaseException | None]] = []
    for name, task in tasks.items():
        if task in done:
            failures.append((name, None if task.cancelled() else task.exception()))

    expired = [exc for _, exc in failures if isinstance(exc, TokenExpired)]
    if expired:
        reason = getattr(expired[0], "reason", "")
        logger.error("сессия ВК недействительна, сервис останавливается. Причина: %s", reason or "не указана")
        await notifier.session_expired(reason)
        return 0
    if failures:
        for name, exc in failures:
            logger.error("задача %s завершилась неожиданно: %r", name, exc)
        return 1
    return 0  # сигнал остановки


async def shutdown(
    tasks: Mapping[str, "asyncio.Task[Any]"],
    workers: list[DestWorker],
    grace: float = SHUTDOWN_GRACE_SEC,
) -> None:
    """FR-14: остановить приём, дождаться текущих отправок (до grace секунд)."""
    for name in ("bot", "longpoll", "fetcher", "preprocess"):
        if name in tasks:
            tasks[name].cancel()
    for worker in workers:
        worker.stopping = True
        task = tasks.get(f"dest:{worker.dest_id}")
        if task is not None and not worker.busy:
            task.cancel()
    running = [t for t in tasks.values() if not t.done()]
    if running:
        _, pending = await asyncio.wait(running, timeout=grace)
        for task in pending:
            task.cancel()
    await asyncio.gather(*tasks.values(), return_exceptions=True)


async def amain() -> int:
    setup_logging("INFO")
    try:
        settings = load_settings()
    except ConfigError as e:
        logger.error("ошибка конфигурации: %s", e)
        return 1
    setup_logging(settings.log_level)
    redactor.add(settings.tg_bot_token)

    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await redis.ping()
    except Exception as e:
        logger.error("Redis недоступен: %s: %s", type(e).__name__, e)
        return 1

    routes = RouteStore(redis)
    await routes.load()

    bot = Bot(settings.tg_bot_token)
    notifier = Notifier(bot, settings.tg_owner_id)
    store = TokenStore(settings.vk_token_file)
    redactor.add(store.load())
    api = VkApi(store, TokenRefresher(store, settings.vk_profile_dir, headless=settings.vk_browser_headless))
    photo_http = httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": VK_BROWSER_UA})

    signals: asyncio.Queue[int] = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
    raw_queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
    tracker = CursorTracker(redis)
    manager = DestManager(Dedup(redis), TelegramSink(bot), notifier, tracker)

    exit_code = 1
    tasks: dict[str, asyncio.Task] = {}
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    try:
        try:
            self_id = await api.get_self_id()  # FR-3
            fetcher = Fetcher(api, redis, routes, signals, raw_queue, tracker)
            await fetcher.init_cursors()  # FR-6
        except TokenExpired as e:
            logger.error("сессия ВК недействительна при старте. Причина: %s", e.reason or "не указана")
            await notifier.session_expired(e.reason)
            return 0
        except (VkError, httpx.HTTPError) as e:
            logger.error("старт: ошибка ВК: %s", e)
            return 1

        preprocessor = Preprocessor(
            api=api, http=photo_http, routes=routes, dest_manager=manager, raw_queue=raw_queue,
            tracker=tracker, notifier=notifier, self_id=self_id,
        )
        commands = RouteCommands(routes, api, TelegramChecker(bot), on_peer_removed=fetcher.forget)
        dispatcher = build_dispatcher(commands, settings.tg_owner_id)
        await publish_menu(bot)

        tasks["longpoll"] = asyncio.create_task(run_longpoll(api, signals, routes))
        tasks["fetcher"] = asyncio.create_task(fetcher.run())
        tasks["preprocess"] = asyncio.create_task(preprocessor.run())
        tasks["bot"] = asyncio.create_task(
            dispatcher.start_polling(bot, handle_signals=False, allowed_updates=["message"])
        )
        logger.info("сервис запущен: маршрутов (бесед ВК): %d", len(routes))
        if not len(routes):
            logger.info("маршрутов нет: добавьте командой /add_route в личном чате с ботом")

        exit_code = await supervise(tasks, stop, notifier)
        return exit_code
    finally:
        # воркеры получателей создаются по мере появления маршрутов — берём актуальный список
        all_tasks = {**tasks, **{f"dest:{d}": t for d, t in manager.tasks.items()}}
        await shutdown(all_tasks, list(manager.workers.values()))
        await photo_http.aclose()
        await api.aclose()
        await bot.session.close()
        await redis.aclose()


def main() -> None:
    sys.exit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
