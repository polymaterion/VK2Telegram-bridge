"""aiogram: приём команд владельца в личном чате с ботом."""
from __future__ import annotations

import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, Message

from app.bot.commands import RouteCommands

logger = logging.getLogger(__name__)

MENU = [
    BotCommand(command="add_route", description="Добавить маршрут: беседа ВК → чат Telegram"),
    BotCommand(command="del_route", description="Удалить маршрут"),
    BotCommand(command="routes", description="Список маршрутов"),
    BotCommand(command="help", description="Справка"),
]


async def _guard(message: Message, owner_id: int) -> bool:
    user = message.from_user
    if user is not None and user.id == owner_id:
        return True
    await message.answer(
        f"Команды доступны только владельцу бота. Ваш Telegram id: {user.id if user else 'неизвестен'}."
    )
    return False


async def _answer(message: Message, text: str) -> None:
    """Сообщения Telegram ограничены 4096 символами: длинный ответ режем по строкам."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 4000:
            await message.answer(chunk)
            chunk = ""
        chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        await message.answer(chunk)


async def on_help(message: Message, commands: RouteCommands, owner_id: int) -> None:
    if await _guard(message, owner_id):
        await _answer(message, commands.help_text())


async def on_add_route(message: Message, command: CommandObject, commands: RouteCommands, owner_id: int) -> None:
    if not await _guard(message, owner_id):
        return
    try:
        await _answer(message, await commands.add_route(command.args))
    except Exception:
        logger.exception("/add_route: необработанная ошибка")
        await message.answer("Внутренняя ошибка при добавлении маршрута. Подробности в логах сервиса.")


async def on_del_route(message: Message, command: CommandObject, commands: RouteCommands, owner_id: int) -> None:
    if not await _guard(message, owner_id):
        return
    try:
        await _answer(message, await commands.del_route(command.args))
    except Exception:
        logger.exception("/del_route: необработанная ошибка")
        await message.answer("Внутренняя ошибка при удалении маршрута. Подробности в логах сервиса.")


async def on_routes(message: Message, commands: RouteCommands, owner_id: int) -> None:
    if await _guard(message, owner_id):
        await _answer(message, await commands.list_routes())


async def on_other(message: Message, owner_id: int) -> None:
    """Любое другое сообщение в личном чате: подсказка вместо молчания."""
    if await _guard(message, owner_id):
        await message.answer("Не понял сообщение. Команды: /add_route, /del_route, /routes, /help.")


def build_dispatcher(commands: RouteCommands, owner_id: int) -> Dispatcher:
    dp = Dispatcher()
    router = Router()
    router.message.filter(F.chat.type == "private")
    router.message.register(on_help, Command("start", "help"))
    router.message.register(on_add_route, Command("add_route"))
    router.message.register(on_del_route, Command("del_route"))
    router.message.register(on_routes, Command("routes"))
    router.message.register(on_other)   # последним: всё, что не подошло под команды
    dp.include_router(router)
    dp.workflow_data.update(commands=commands, owner_id=owner_id)
    return dp


async def publish_menu(bot: Bot) -> None:
    try:
        await bot.set_my_commands(MENU)
    except Exception as e:  # меню — удобство, а не необходимость
        logger.warning("не удалось задать меню команд: %s", type(e).__name__)
