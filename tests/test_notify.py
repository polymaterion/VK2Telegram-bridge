from app.constants import SESSION_EXPIRED_TEXT
from app.notify import Notifier
from tests.helpers import FakeBot


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make():
    bot, clock = FakeBot(), Clock()
    return Notifier(bot, 42, min_interval=600, clock=clock), bot, clock


async def test_one_notification_per_destination_and_error_class_per_interval():
    n, bot, clock = make()
    assert await n.delivery_error("news", "Чат А", "https://u/1", "TelegramForbiddenError", "kicked") is True
    assert await n.delivery_error("news", "Чат А", "https://u/2", "TelegramForbiddenError", "kicked") is False
    assert await n.delivery_error("team", "Чат А", "https://u/2", "TelegramForbiddenError", "kicked") is True
    assert await n.delivery_error("news", "Чат А", "https://u/3", "TelegramBadRequest", "bad") is True
    assert len(bot.of("send_message")) == 3
    clock.t = 601
    assert await n.delivery_error("news", "Чат А", "https://u/4", "TelegramForbiddenError", "kicked") is True
    assert len(bot.of("send_message")) == 4


async def test_message_is_plain_text_with_all_fields_and_short_error():
    n, bot, _ = make()
    await n.delivery_error("news", "Чат А", "https://vk.ru/im?sel=c1&msgid=5", "X", "e" * 500)
    ((args, kwargs),) = bot.of("send_message")
    text = args[1]
    assert args[0] == 42 and "parse_mode" not in kwargs
    assert "news" in text and "Чат А" in text and "https://vk.ru/im?sel=c1&msgid=5" in text
    assert text.splitlines()[-1] == "Ошибка: " + "e" * 200


async def test_suppressed_errors_are_logged_at_error_level(caplog):
    n, _, _ = make()
    with caplog.at_level("ERROR"):
        await n.delivery_error("news", "Чат А", "u", "X", "первая")
        await n.delivery_error("news", "Чат А", "u", "X", "вторая")
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 2


async def test_owner_unreachable_does_not_raise():
    n, bot, _ = make()
    bot.failures["send_message"] = [RuntimeError("owner blocked the bot")]
    await n.delivery_error("news", "Чат А", "u", "X", "e")   # не должно упасть


async def test_session_expired_text():
    n, bot, _ = make()
    await n.session_expired()
    ((args, _),) = bot.of("send_message")
    assert args[1] == SESSION_EXPIRED_TEXT == (
        "Сессия ВК недействительна. Выполните вход (python -m app.vk.login) и перезапустите сервис."
    )


async def test_session_expired_includes_reason_when_given():
    n, bot, _ = make()
    await n.session_expired("в профиле только анонимный токен")
    ((args, _),) = bot.of("send_message")
    assert args[1].startswith(SESSION_EXPIRED_TEXT) and args[1].endswith("Причина: в профиле только анонимный токен")
