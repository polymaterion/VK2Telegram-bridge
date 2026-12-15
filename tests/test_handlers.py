"""Диспетчер aiogram: реальные обновления проходят через фильтры и доходят до команд."""
from types import SimpleNamespace

from aiogram import Bot
from aiogram.client.session.base import BaseSession

from app.bot.commands import RouteCommands, TelegramChecker
from app.bot.handlers import _answer, build_dispatcher
from app.routes import RouteStore
from tests.test_commands import CHANNEL, PEER, FakeTgBot, FakeVk, chat, member, vk_chat

OWNER = 42


class RecordingSession(BaseSession):
    """Вместо сети запоминает, что бот собирался отправить."""

    def __init__(self):
        super().__init__()
        self.sent: list[dict] = []

    async def close(self):
        return None

    async def stream_content(self, *args, **kwargs):  # pragma: no cover
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.sent.append({"method": type(method).__name__, "chat_id": method.chat_id, "text": method.text})
        return True


def update(text, user_id=OWNER, chat_type="private", update_id=1):
    command_len = len(text.split()[0])
    entities = [{"type": "bot_command", "offset": 0, "length": command_len}] if text.startswith("/") else []
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1700000000,
            "chat": {"id": user_id, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "first_name": "Тест"},
            "text": text,
            "entities": entities,
        },
    }


async def make(redis):
    routes = RouteStore(redis)
    removed = []

    async def on_removed(peer):
        removed.append(peer)

    tg = TelegramChecker(FakeTgBot({CHANNEL: chat(CHANNEL, "channel", "Новости")},
                                   {CHANNEL: member("administrator", can_post_messages=True)}))
    commands = RouteCommands(routes, FakeVk(vk_chat()), tg, on_peer_removed=on_removed)
    session = RecordingSession()
    bot = Bot("123456:TEST-TOKEN", session=session)
    return build_dispatcher(commands, OWNER), bot, session, routes, removed


async def test_owner_adds_lists_and_deletes_route_through_the_dispatcher(redis):
    dp, bot, session, routes, removed = await make(redis)

    await dp.feed_raw_update(bot, update(f"/add_route {PEER} {CHANNEL}", update_id=1))
    assert session.sent[-1]["chat_id"] == OWNER and session.sent[-1]["text"].startswith("✅ Маршрут добавлен")
    assert routes.dests_for(PEER) == (str(CHANNEL),)

    await dp.feed_raw_update(bot, update("/routes", update_id=2))
    assert "«Рабочий чат» (2000000123)" in session.sent[-1]["text"]

    await dp.feed_raw_update(bot, update(f"/del_route {PEER} {CHANNEL}", update_id=3))
    assert session.sent[-1]["text"].startswith("Маршрут удалён") and removed == [PEER]
    assert PEER not in routes


async def test_failed_check_is_explained_in_the_chat(redis):
    dp, bot, session, routes, _ = await make(redis)
    await dp.feed_raw_update(bot, update(f"/add_route {PEER} -100999", update_id=1))   # бот этого чата не видит
    assert "Маршрут не добавлен" in session.sent[-1]["text"] and "бот не видит чат" in session.sent[-1]["text"]
    assert len(routes) == 0


async def test_help_and_start(redis):
    dp, bot, session, *_ = await make(redis)
    await dp.feed_raw_update(bot, update("/start", update_id=1))
    assert "/add_route" in session.sent[-1]["text"]
    await dp.feed_raw_update(bot, update("/help", update_id=2))
    assert "/del_route" in session.sent[-1]["text"]


async def test_stranger_cannot_manage_routes_and_sees_his_own_id(redis):
    dp, bot, session, routes, _ = await make(redis)
    await dp.feed_raw_update(bot, update(f"/add_route {PEER} {CHANNEL}", user_id=777, update_id=1))
    assert "только владельцу" in session.sent[-1]["text"] and "777" in session.sent[-1]["text"]
    assert len(routes) == 0
    for i, cmd in enumerate(["/routes", f"/del_route {PEER} {CHANNEL}", "/help"], start=2):
        await dp.feed_raw_update(bot, update(cmd, user_id=777, update_id=i))
        assert "только владельцу" in session.sent[-1]["text"]


async def test_commands_in_groups_are_ignored(redis):
    dp, bot, session, routes, _ = await make(redis)
    await dp.feed_raw_update(bot, update(f"/add_route {PEER} {CHANNEL}", chat_type="supergroup", update_id=1))
    assert session.sent == [] and len(routes) == 0


async def test_unexpected_error_gives_friendly_message(redis):
    dp, bot, session, routes, _ = await make(redis)

    async def boom(args):
        raise RuntimeError("секрет")

    dp.workflow_data["commands"].add_route = boom
    await dp.feed_raw_update(bot, update(f"/add_route {PEER} {CHANNEL}"))
    text = session.sent[-1]["text"]
    assert "Внутренняя ошибка" in text and "секрет" not in text


async def test_long_answers_are_split_into_telegram_sized_messages():
    sent = []

    async def answer(text):
        sent.append(text)

    message = SimpleNamespace(answer=answer)
    await _answer(message, "\n".join(f"строка {i} " + "x" * 90 for i in range(200)))
    assert len(sent) > 1 and all(len(t) <= 4096 for t in sent)
    assert "".join(sent).count("строка") == 200


async def test_unknown_messages_get_a_hint_instead_of_silence(redis):
    dp, bot, session, routes, _ = await make(redis)
    for i, text in enumerate(["привет", "/unknown_command"], start=1):
        await dp.feed_raw_update(bot, update(text, update_id=i))
        assert "Не понял сообщение" in session.sent[-1]["text"] and "/help" in session.sent[-1]["text"]
    await dp.feed_raw_update(bot, update("привет", user_id=777, update_id=3))
    assert "только владельцу" in session.sent[-1]["text"]
    assert len(routes) == 0
