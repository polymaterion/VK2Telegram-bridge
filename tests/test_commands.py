from types import SimpleNamespace

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest

from app.bot.commands import RouteCommands, TelegramChecker, parse_tg_chat, parse_vk_peer
from app.routes import RouteStore
from app.vk.api import TokenExpired, VkError
from tests.helpers import tg_error

PEER = 2000000123
CHANNEL = -1001234567890
GROUP = -1009876543210


def chat(chat_id, kind, title="Название", **extra):
    return SimpleNamespace(id=chat_id, type=kind, title=title, **extra)


def member(status, **extra):
    return SimpleNamespace(status=status, **extra)


class FakeTgBot:
    def __init__(self, chats=None, members=None):
        self.chats = chats or {}
        self.members = members or {}

    async def get_chat(self, ref):
        item = self.chats.get(ref)
        if item is None:
            raise tg_error(TelegramBadRequest, "Bad Request: chat not found")
        return item

    async def me(self):
        return SimpleNamespace(id=999)

    async def get_chat_member(self, chat_id, user_id):
        item = self.members[chat_id]
        if isinstance(item, Exception):
            raise item
        return item


class FakeVk:
    def __init__(self, conv=None, error=None):
        self.conv, self.error, self.calls = conv, error, []

    async def get_conversation(self, peer_id):
        self.calls.append(peer_id)
        if self.error:
            raise self.error
        return self.conv


def vk_chat(title="Рабочий чат", state="in", kind="chat"):
    return {"peer": {"id": PEER, "type": kind}, "chat_settings": {"title": title, "state": state}}


async def build(redis, vk=None, tg_chats=None, tg_members=None):
    routes = RouteStore(redis)
    removed = []

    async def on_removed(peer):
        removed.append(peer)

    tg = TelegramChecker(FakeTgBot(tg_chats if tg_chats is not None else {CHANNEL: chat(CHANNEL, "channel")},
                                   tg_members if tg_members is not None
                                   else {CHANNEL: member("administrator", can_post_messages=True)}))
    cmds = RouteCommands(routes, vk or FakeVk(vk_chat()), tg, on_peer_removed=on_removed)
    return cmds, routes, removed


# ---------- разбор аргументов ----------

@pytest.mark.parametrize("text,expected", [
    ("2000000123", 2000000123), ("123", 2000000123), ("c123", 2000000123), ("С123", 2000000123),  # кириллическая «С»
    ("2000000001", 2000000001), ("1", 2000000001),
    ("0", None), ("abc", None), ("-5", None), ("2000000000", None), ("12.5", None), ("", None),
])
def test_parse_vk_peer(text, expected):
    assert parse_vk_peer(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("-1001234567890", -1001234567890), ("123456789", 123456789), ("@my_channel", "@my_channel"),
    ("0", None), ("@ab", None), ("канал", None), ("t.me/x", None), ("", None),
])
def test_parse_tg_chat(text, expected):
    assert parse_tg_chat(text) == expected


# ---------- /add_route: успех ----------

async def test_add_route_success_saves_route_and_confirms(redis):
    cmds, routes, _ = await build(redis)
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert text.startswith("✅ Маршрут добавлен")
    assert "«Рабочий чат» (2000000123)" in text and f"({CHANNEL})" in text
    assert routes.dests_for(PEER) == (str(CHANNEL),) and routes.title(PEER) == "Рабочий чат"
    fresh = RouteStore(redis)
    await fresh.load()
    assert fresh.dests_for(PEER) == (str(CHANNEL),)          # записано в базу


@pytest.mark.parametrize("arg", ["123", "c123", "2000000123"])
async def test_add_route_accepts_short_chat_numbers(redis, arg):
    cmds, routes, _ = await build(redis)
    await cmds.add_route(f"{arg} {CHANNEL}")
    assert PEER in routes


async def test_add_route_accepts_channel_username(redis):
    cmds, routes, _ = await build(
        redis, tg_chats={"@my_channel": chat(CHANNEL, "channel", "Мой канал")},
        tg_members={CHANNEL: member("creator")})
    text = await cmds.add_route("123 @my_channel")
    assert "✅" in text and routes.dests_for(PEER) == (str(CHANNEL),)


async def test_adding_the_same_route_again_reports_it_and_updates_titles(redis):
    cmds, routes, _ = await build(redis)
    await cmds.add_route(f"{PEER} {CHANNEL}")
    cmds2, _, _ = await build(redis, vk=FakeVk(vk_chat("Переименованный")))
    cmds2._routes = routes
    text = await cmds2.add_route(f"{PEER} {CHANNEL}")
    assert text.startswith("Такой маршрут уже есть") and routes.title(PEER) == "Переименованный"
    assert routes.dests_for(PEER) == (str(CHANNEL),)


async def test_title_falls_back_to_chat_number_when_vk_gives_none(redis):
    cmds, routes, _ = await build(redis, vk=FakeVk({"peer": {"type": "chat"}, "chat_settings": {}}))
    await cmds.add_route(f"{PEER} {CHANNEL}")
    assert routes.title(PEER) == "Беседа 123"


async def test_private_chat_destination_is_ok(redis):
    cmds, routes, _ = await build(
        redis, tg_chats={555: SimpleNamespace(id=555, type="private", title=None, first_name="Иван", last_name="П")})
    text = await cmds.add_route(f"{PEER} 555")
    assert "✅" in text and "«Иван П»" in text and routes.dests_for(PEER) == ("555",)


# ---------- /add_route: ошибки аргументов ----------

@pytest.mark.parametrize("args", [None, "", "123", f"123 {CHANNEL} лишнее"])
async def test_wrong_argument_count_shows_usage(redis, args):
    cmds, routes, _ = await build(redis)
    assert (await cmds.add_route(args)).startswith("Использование: /add_route")
    assert len(routes) == 0


async def test_unparseable_arguments_are_explained(redis):
    cmds, routes, _ = await build(redis)
    text = await cmds.add_route("абв канал")
    assert "Не понял беседу ВК «абв»" in text and "Не понял чат Telegram «канал»" in text
    assert len(routes) == 0


# ---------- /add_route: Telegram ----------

async def test_telegram_chat_not_visible_to_bot(redis):
    cmds, routes, _ = await build(redis, tg_chats={})
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert text.startswith("Маршрут не добавлен") and "бот не видит чат" in text and "добавьте бота" in text
    assert len(routes) == 0


async def test_channel_where_bot_is_only_a_member(redis):
    cmds, routes, _ = await build(redis, tg_members={CHANNEL: member("member")})
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert "не администратор" in text and "права публикации" in text or "правом публикации" in text
    assert len(routes) == 0


async def test_channel_admin_without_post_right(redis):
    cmds, routes, _ = await build(redis, tg_members={CHANNEL: member("administrator", can_post_messages=False)})
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert "нет права публиковать сообщения" in text and len(routes) == 0


@pytest.mark.parametrize("status", ["left", "kicked"])
async def test_bot_removed_from_chat(redis, status):
    cmds, routes, _ = await build(redis, tg_members={CHANNEL: member(status)})
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert "бот удалён" in text and len(routes) == 0


async def test_group_where_bot_is_plain_member_is_fine(redis):
    cmds, routes, _ = await build(
        redis, tg_chats={GROUP: chat(GROUP, "supergroup", permissions=SimpleNamespace(can_send_messages=True))},
        tg_members={GROUP: member("member")})
    assert "✅" in await cmds.add_route(f"{PEER} {GROUP}")


async def test_group_where_members_cannot_write(redis):
    cmds, routes, _ = await build(
        redis, tg_chats={GROUP: chat(GROUP, "group", permissions=SimpleNamespace(can_send_messages=False))},
        tg_members={GROUP: member("member")})
    text = await cmds.add_route(f"{PEER} {GROUP}")
    assert "боту запрещено писать" in text and len(routes) == 0


async def test_group_with_restricted_bot(redis):
    cmds, _, _ = await build(
        redis, tg_chats={GROUP: chat(GROUP, "group")},
        tg_members={GROUP: member("restricted", can_send_messages=False)})
    assert "боту запрещено писать" in await cmds.add_route(f"{PEER} {GROUP}")


async def test_group_admin_may_write_even_if_members_cannot(redis):
    cmds, _, _ = await build(
        redis, tg_chats={GROUP: chat(GROUP, "group", permissions=SimpleNamespace(can_send_messages=False))},
        tg_members={GROUP: member("administrator")})
    assert "✅" in await cmds.add_route(f"{PEER} {GROUP}")


async def test_telegram_api_error_while_reading_rights(redis):
    cmds, routes, _ = await build(redis, tg_members={CHANNEL: tg_error(TelegramBadRequest, "что-то пошло не так")})
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert "не удалось узнать права бота" in text and len(routes) == 0


# ---------- /add_route: ВК ----------

@pytest.mark.parametrize("vk", [
    FakeVk(None),
    FakeVk(error=VkError(917, "You don't have access to this chat")),
    FakeVk(error=VkError(15, "Access denied")),
])
async def test_vk_account_not_in_conversation(redis, vk):
    cmds, routes, _ = await build(redis, vk=vk)
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert "не состоит в беседе 2000000123" in text and "Добавьте этот аккаунт в беседу" in text
    assert len(routes) == 0


@pytest.mark.parametrize("state,word", [("left", "вышел из беседы"), ("kicked", "исключён из беседы")])
async def test_vk_account_left_or_kicked(redis, state, word):
    cmds, routes, _ = await build(redis, vk=FakeVk(vk_chat(state=state)))
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert word in text and len(routes) == 0


async def test_vk_peer_is_not_a_group_chat(redis):
    cmds, routes, _ = await build(redis, vk=FakeVk(vk_chat(kind="user")))
    assert "не групповая беседа" in await cmds.add_route(f"{PEER} {CHANNEL}")
    assert len(routes) == 0


async def test_vk_session_expired(redis):
    cmds, routes, _ = await build(redis, vk=FakeVk(error=TokenExpired("x")))
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert "сессия недействительна" in text and "python -m app.vk.login" in text and len(routes) == 0


async def test_other_vk_error_is_shown_with_reason(redis):
    cmds, routes, _ = await build(redis, vk=FakeVk(error=VkError(6, "Too many requests")))
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert "не удалось проверить беседу (Too many requests)" in text and len(routes) == 0


async def test_vk_network_error(redis):
    cmds, routes, _ = await build(redis, vk=FakeVk(error=httpx.ConnectError("нет сети")))
    assert "нет связи с сервером" in await cmds.add_route(f"{PEER} {CHANNEL}")
    assert len(routes) == 0


async def test_both_problems_are_reported_together_and_nothing_is_saved(redis):
    cmds, routes, _ = await build(redis, vk=FakeVk(None), tg_members={CHANNEL: member("member")})
    text = await cmds.add_route(f"{PEER} {CHANNEL}")
    assert text.count("❌") == 2 and "ВК:" in text and "Telegram:" in text
    assert len(routes) == 0


# ---------- /del_route и /routes ----------

async def test_del_route_removes_one_of_several(redis):
    cmds, routes, removed = await build(redis)
    await routes.add(PEER, str(CHANNEL), "Чат", "Канал")
    await routes.add(PEER, "555", "Чат", "Я")
    text = await cmds.del_route(f"{PEER} {CHANNEL}")
    assert text.startswith("Маршрут удалён") and "больше не отслеживается" not in text
    assert routes.dests_for(PEER) == ("555",) and removed == []


async def test_del_last_route_stops_tracking_chat(redis):
    cmds, routes, removed = await build(redis)
    await routes.add(PEER, str(CHANNEL), "Чат", "Канал")
    text = await cmds.del_route(f"123 {CHANNEL}")
    assert "Беседа больше не отслеживается" in text and removed == [PEER] and PEER not in routes


async def test_del_unknown_route(redis):
    cmds, routes, removed = await build(redis)
    await routes.add(PEER, str(CHANNEL), "Чат", "Канал")
    text = await cmds.del_route(f"{PEER} 777")
    assert "Такого маршрута нет" in text and "/routes" in text and removed == []
    assert routes.dests_for(PEER) == (str(CHANNEL),)


async def test_del_route_usage_and_bad_arguments(redis):
    cmds, _, _ = await build(redis)
    assert (await cmds.del_route("1")).startswith("Использование: /del_route")
    assert (await cmds.del_route("абв 5")).startswith("Не понял аргументы")


async def test_del_route_by_channel_username(redis):
    cmds, routes, _ = await build(redis, tg_chats={"@my_channel": chat(CHANNEL, "channel")})
    await routes.add(PEER, str(CHANNEL), "Чат", "Канал")
    assert (await cmds.del_route(f"{PEER} @my_channel")).startswith("Маршрут удалён")


async def test_list_routes(redis):
    cmds, routes, _ = await build(redis)
    assert "Маршрутов пока нет" in await cmds.list_routes()
    await routes.add(PEER, str(CHANNEL), "Рабочий чат", "Новости")
    await routes.add(PEER, "555", "Рабочий чат", "Я")
    text = await cmds.list_routes()
    assert "«Рабочий чат» (2000000123)" in text
    assert f"→ «Новости» ({CHANNEL})" in text and "→ «Я» (555)" in text


def test_help_mentions_all_commands(redis):
    text = RouteCommands(None, None, None).help_text()
    for word in ("/add_route", "/del_route", "/routes", "Start", "администратором"):
        assert word in text
