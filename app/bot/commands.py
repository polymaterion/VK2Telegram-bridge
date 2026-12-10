"""Логика команд управления маршрутами: проверки Telegram и ВК, понятные сообщения."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError

from app.config import MIN_PEER_ID
from app.routes import RouteStore
from app.vk.api import TokenExpired, VkError

logger = logging.getLogger(__name__)

VK_PEER_BASE = 2_000_000_000
# ошибки ВК, означающие «беседа недоступна этому аккаунту»
VK_NO_ACCESS_CODES = {7, 15, 100, 917}

HELP_TEXT = (
    "Команды (только для владельца):\n"
    "/add_route <беседа ВК> <чат Telegram> — добавить маршрут\n"
    "/del_route <беседа ВК> <чат Telegram> — удалить маршрут\n"
    "/routes — список маршрутов\n\n"
    "Беседа ВК: peer_id (например 2000000123) или номер из адреса vk.ru/im?sel=c123 (то есть 123).\n"
    "Чат Telegram: числовой id (у канала вида -1001234567890) или @имя публичного канала.\n\n"
    "Условия: бот должен быть в чате Telegram (в канале — администратором с правом публикации, "
    "в группе — участником; для личного чата нажмите Start у бота), а аккаунт ВК сервиса — "
    "участником беседы."
)
ADD_USAGE = (
    "Использование: /add_route <беседа ВК> <чат Telegram>\n"
    "Пример: /add_route 2000000123 -1001234567890"
)
DEL_USAGE = (
    "Использование: /del_route <беседа ВК> <чат Telegram>\n"
    "Пример: /del_route 2000000123 -1001234567890"
)


def parse_vk_peer(text: str) -> int | None:
    """peer_id (≥ 2000000001) или номер беседы из адреса (`123` или `c123`)."""
    match = re.fullmatch(r"[cCсС]?(\d+)", text.strip())  # латинская и кириллическая «c»
    if not match:
        return None
    number = int(match.group(1))
    if number >= MIN_PEER_ID:
        return number
    if 1 <= number < VK_PEER_BASE:
        return VK_PEER_BASE + number
    return None


def parse_tg_chat(text: str) -> int | str | None:
    """Числовой chat_id или @имя публичного чата."""
    text = text.strip()
    if re.fullmatch(r"-?\d+", text):
        value = int(text)
        return value if value != 0 else None
    if re.fullmatch(r"@[A-Za-z0-9_]{4,}", text):
        return text
    return None


@dataclass
class TgCheck:
    chat_id: int | None = None
    title: str = ""
    problem: str | None = None


class TelegramChecker:
    """Проверяет, что бот видит чат и может в него публиковать."""

    def __init__(self, bot: Any) -> None:
        self._bot = bot

    async def check(self, ref: int | str) -> TgCheck:
        try:
            chat = await self._bot.get_chat(ref)
        except (TelegramBadRequest, TelegramForbiddenError):
            return TgCheck(problem=(
                f"Telegram: бот не видит чат {ref}. Проверьте id и добавьте бота в чат: "
                "в канал — администратором с правом публикации сообщений, в группу — участником. "
                "Для личного чата нажмите Start у бота."
            ))
        except TelegramAPIError as e:
            return TgCheck(problem=f"Telegram: не удалось проверить чат {ref} ({e}).")

        title = (
            getattr(chat, "title", None)
            or " ".join(p for p in (getattr(chat, "first_name", None), getattr(chat, "last_name", None)) if p)
            or getattr(chat, "username", None)
            or str(chat.id)
        )
        kind = getattr(chat, "type", "")
        if kind == "private":
            return TgCheck(chat.id, title)

        try:
            me = await self._bot.me()
            member = await self._bot.get_chat_member(chat.id, me.id)
        except TelegramAPIError as e:
            return TgCheck(chat.id, title, f"Telegram: не удалось узнать права бота в «{title}» ({e}).")

        status = getattr(member, "status", "")
        problem: str | None = None
        if status in ("left", "kicked"):
            problem = f"Telegram: бот удалён из «{title}» или вышел из него. Добавьте бота обратно."
        elif kind == "channel":
            if status == "member":
                problem = (f"Telegram: бот состоит в канале «{title}», но не администратор. "
                           "Сделайте бота администратором с правом публикации сообщений.")
            elif status == "administrator" and not getattr(member, "can_post_messages", False):
                problem = (f"Telegram: у бота в канале «{title}» нет права публиковать сообщения. "
                           "Включите «Публикация сообщений» в правах администратора.")
        else:  # group / supergroup
            muted = (
                status == "restricted" and getattr(member, "can_send_messages", True) is False
            ) or (
                status == "member"
                and getattr(getattr(chat, "permissions", None), "can_send_messages", True) is False
            )
            if muted:
                problem = (f"Telegram: боту запрещено писать в «{title}». Дайте боту право "
                           "отправлять сообщения или сделайте его администратором.")
        return TgCheck(chat.id, title, problem)


class RouteCommands:
    def __init__(
        self,
        routes: RouteStore,
        vk: Any,
        tg: TelegramChecker,
        on_peer_removed: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self._routes = routes
        self._vk = vk
        self._tg = tg
        self._on_peer_removed = on_peer_removed

    # ---- проверки ----

    async def _check_vk(self, peer_id: int) -> tuple[str, str | None]:
        """(название беседы, проблема)."""
        number = peer_id - VK_PEER_BASE
        fallback = f"Беседа {number}"
        not_member = (
            f"ВК: аккаунт сервиса не состоит в беседе {peer_id} (или такой беседы нет). "
            "Добавьте этот аккаунт в беседу и повторите команду."
        )
        try:
            conv = await self._vk.get_conversation(peer_id)
        except TokenExpired:
            return fallback, "ВК: сессия недействительна. Выполните вход (python -m app.vk.login) и перезапустите сервис."
        except VkError as e:
            if e.code in VK_NO_ACCESS_CODES:
                return fallback, not_member
            return fallback, f"ВК: не удалось проверить беседу ({e.msg or e.code})."
        except httpx.HTTPError as e:
            return fallback, f"ВК: нет связи с сервером ({type(e).__name__})."

        if not conv:
            return fallback, not_member
        peer = conv.get("peer") or {}
        if peer.get("type") and peer["type"] != "chat":
            return fallback, f"ВК: {peer_id} — не групповая беседа. Нужен peer_id беседы (от {MIN_PEER_ID})."
        settings = conv.get("chat_settings") or {}
        state = settings.get("state")
        if state in ("left", "kicked"):
            reason = "вышел из беседы" if state == "left" else "исключён из беседы"
            return settings.get("title") or fallback, (
                f"ВК: аккаунт сервиса {reason} {peer_id}. Верните его в беседу и повторите команду."
            )
        return settings.get("title") or fallback, None

    # ---- команды ----

    def help_text(self) -> str:
        return HELP_TEXT

    async def add_route(self, args: str | None) -> str:
        parts = (args or "").split()
        if len(parts) != 2:
            return ADD_USAGE
        peer_id = parse_vk_peer(parts[0])
        tg_ref = parse_tg_chat(parts[1])
        errors = []
        if peer_id is None:
            errors.append(
                f"Не понял беседу ВК «{parts[0]}». Укажите peer_id (число от {MIN_PEER_ID}) "
                "или номер из адреса vk.ru/im?sel=c123."
            )
        if tg_ref is None:
            errors.append(
                f"Не понял чат Telegram «{parts[1]}». Укажите числовой id (например -1001234567890) "
                "или @имя публичного канала."
            )
        if errors:
            return "\n".join(errors) + "\n\n" + ADD_USAGE

        assert peer_id is not None and tg_ref is not None
        tg = await self._tg.check(tg_ref)
        vk_title, vk_problem = await self._check_vk(peer_id)
        problems = [p for p in (vk_problem, tg.problem) if p]
        if problems:
            return "Маршрут не добавлен:\n" + "\n".join(f"❌ {p}" for p in problems)

        assert tg.chat_id is not None
        is_new = await self._routes.add(peer_id, str(tg.chat_id), vk_title, tg.title)
        logger.info("маршрут %s: %s → %s", "добавлен" if is_new else "обновлён", peer_id, tg.chat_id)
        head = "✅ Маршрут добавлен" if is_new else "Такой маршрут уже есть, названия обновлены"
        return (
            f"{head}\n"
            f"Беседа ВК: «{vk_title}» ({peer_id})\n"
            f"Чат Telegram: «{tg.title}» ({tg.chat_id})\n"
            "Пересылаются сообщения, пришедшие после добавления."
        )

    async def del_route(self, args: str | None) -> str:
        parts = (args or "").split()
        if len(parts) != 2:
            return DEL_USAGE
        peer_id = parse_vk_peer(parts[0])
        tg_ref = parse_tg_chat(parts[1])
        if peer_id is None or tg_ref is None:
            return "Не понял аргументы.\n\n" + DEL_USAGE
        dest_id = await self._resolve_dest(peer_id, tg_ref)
        if dest_id is None:
            return f"Такого маршрута нет: беседа {peer_id} → {tg_ref}. Список: /routes"
        removed, peer_gone = await self._routes.remove(peer_id, dest_id)
        if not removed:
            return f"Такого маршрута нет: беседа {peer_id} → {tg_ref}. Список: /routes"
        if peer_gone and self._on_peer_removed:
            await self._on_peer_removed(peer_id)
        logger.info("маршрут удалён: %s → %s", peer_id, dest_id)
        tail = " Беседа больше не отслеживается." if peer_gone else ""
        return f"Маршрут удалён: беседа {peer_id} → {dest_id}.{tail}"

    async def _resolve_dest(self, peer_id: int, tg_ref: int | str) -> str | None:
        if isinstance(tg_ref, int):
            return str(tg_ref) if self._routes.has(peer_id, str(tg_ref)) else None
        # @имя: сопоставляем через Telegram (бот не хранит username)
        check = await self._tg.check(tg_ref)
        if check.chat_id is not None and self._routes.has(peer_id, str(check.chat_id)):
            return str(check.chat_id)
        return None

    async def list_routes(self) -> str:
        entries = self._routes.entries()
        if not entries:
            return "Маршрутов пока нет. Добавьте: /add_route <беседа ВК> <чат Telegram>"
        lines = ["Маршруты (беседа ВК → чаты Telegram):"]
        for entry in entries:
            lines.append(f"\n«{entry.title}» ({entry.peer_id})")
            for chat_id, title in entry.dests.items():
                lines.append(f"  → «{title}» ({chat_id})")
        return "\n".join(lines)
