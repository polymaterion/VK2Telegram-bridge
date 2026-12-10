import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)

from app.constants import CAPTION_LIMIT, TEXT_LIMIT
from app.delivery.formatting import Post, build_html
from app.delivery.telegram_sink import DeliveryError, TelegramSink
from tests.helpers import FakeBot, SleepRecorder, tg_error

CHAT = -1001


def post(text="Привет", **kw):
    base = dict(title="Чат А", author_name="Иван", author_url="https://vk.ru/id1",
                text=text, other_types=[], message_url="https://vk.ru/im?sel=c1&msgid=5")
    base.update(kw)
    return Post(**base)


def make(bot=None):
    bot = bot or FakeBot()
    sleeper = SleepRecorder()
    return TelegramSink(bot, sleep=sleeper, min_interval=0), bot, sleeper


async def test_text_only_uses_html_and_disables_link_preview():
    sink, bot, _ = make()
    await sink.send_post(CHAT, post(), [])
    ((args, kwargs),) = bot.of("send_message")
    assert args[0] == CHAT and kwargs["parse_mode"] == "HTML"
    assert kwargs["link_preview_options"].is_disabled is True
    assert args[1] == build_html(post())


async def test_one_photo_with_short_text_goes_as_caption():
    sink, bot, _ = make()
    await sink.send_post(CHAT, post(), [b"img1"])
    ((args, kwargs),) = bot.of("send_photo")
    assert kwargs["caption"] == build_html(post()) and kwargs["parse_mode"] == "HTML"
    assert args[1].data == b"img1"
    assert not bot.of("send_message")


async def test_album_caption_only_on_first_photo():
    sink, bot, _ = make()
    await sink.send_post(CHAT, post(), [b"a", b"b", b"c"])
    ((args, kwargs),) = bot.of("send_media_group")
    media = kwargs["media"]
    assert [m.media.data for m in media] == [b"a", b"b", b"c"]
    assert media[0].caption == build_html(post()) and media[1].caption is None and media[2].caption is None
    assert not bot.of("send_message")


async def test_caption_boundary_1024_is_caption_above_is_separate_message():
    sink, bot, _ = make()
    short = post("x" * 200)
    assert len(build_html(short)) <= CAPTION_LIMIT
    await sink.send_post(CHAT, short, [b"a", b"b"])
    assert bot.of("send_media_group") and not bot.of("send_message")

    sink2, bot2, _ = make()
    long = post("x" * 1500)
    assert len(build_html(long)) > CAPTION_LIMIT
    await sink2.send_post(CHAT, long, [b"a", b"b"])
    assert [n for n, _, _ in bot2.calls] == ["send_media_group", "send_message"]   # текст — после альбома
    ((_, kwargs),) = bot2.of("send_media_group")
    assert all(m.caption is None for m in kwargs["media"])
    ((margs, _),) = bot2.of("send_message")
    assert margs[1] == build_html(long)


async def test_single_long_photo_post_sends_photo_without_caption_then_text():
    sink, bot, _ = make()
    await sink.send_post(CHAT, post("y" * 2000), [b"only"])
    assert [n for n, _, _ in bot.calls] == ["send_photo", "send_message"]
    ((_, kwargs),) = bot.of("send_photo")
    assert kwargs["caption"] is None


async def test_text_over_4096_is_sent_in_several_messages_in_order():
    sink, bot, _ = make()
    words = " ".join(f"слово{i}" for i in range(3000))
    await sink.send_post(CHAT, post(words), [])
    texts = [a[1] for a, _ in bot.of("send_message")]
    assert len(texts) >= 3 and all(len(t) <= TEXT_LIMIT for t in texts)
    assert texts[0].startswith("Чат А") and texts[-1].endswith("Ссылка на сообщение</a>")


async def test_more_than_ten_photos_are_truncated_to_album_limit():
    sink, bot, _ = make()
    await sink.send_post(CHAT, post(), [bytes([i]) for i in range(12)])
    ((_, kwargs),) = bot.of("send_media_group")
    assert len(kwargs["media"]) == 10


async def test_forbidden_error_ends_immediately_without_retries():
    sink, bot, sleeper = make()
    bot.failures["send_message"] = [tg_error(TelegramForbiddenError, "Forbidden: bot was kicked from the channel chat")]
    with pytest.raises(DeliveryError) as exc:
        await sink.send_post(CHAT, post(), [])
    assert len(bot.calls) == 1 and exc.value.access and exc.value.error_class == "TelegramForbiddenError"
    assert sleeper.calls == []


async def test_chat_not_found_ends_immediately():
    sink, bot, _ = make()
    bot.failures["send_message"] = [tg_error(TelegramBadRequest, "Bad Request: chat not found")]
    with pytest.raises(DeliveryError) as exc:
        await sink.send_post(CHAT, post(), [])
    assert len(bot.calls) == 1 and exc.value.access


async def test_other_errors_get_three_attempts_with_backoff():
    sink, bot, sleeper = make()
    bot.failures["send_message"] = [tg_error(TelegramBadRequest, "Bad Request: can't parse entities")] * 3
    with pytest.raises(DeliveryError) as exc:
        await sink.send_post(CHAT, post(), [])
    assert len(bot.calls) == 3 and not exc.value.access
    assert sleeper.calls == [1, 2]


async def test_network_error_then_success():
    sink, bot, sleeper = make()
    bot.failures["send_message"] = [tg_error(TelegramNetworkError, "timeout"), None]
    await sink.send_post(CHAT, post(), [])
    assert len(bot.calls) == 2 and sleeper.calls == [1]


async def test_retry_after_waits_and_counts_as_attempt():
    sink, bot, sleeper = make()
    bot.failures["send_message"] = [tg_error(TelegramRetryAfter, "flood", retry_after=7), None]
    await sink.send_post(CHAT, post(), [])
    assert len(bot.calls) == 2 and sleeper.calls == [7]


async def test_retry_after_three_times_fails():
    sink, bot, sleeper = make()
    bot.failures["send_message"] = [tg_error(TelegramRetryAfter, "flood", retry_after=3)] * 3
    with pytest.raises(DeliveryError):
        await sink.send_post(CHAT, post(), [])
    assert len(bot.calls) == 3


async def test_each_attempt_builds_fresh_input_files():
    sink, bot, _ = make()
    bot.failures["send_photo"] = [tg_error(TelegramNetworkError, "x"), None]
    await sink.send_post(CHAT, post(), [b"img"])
    first, second = (args[1] for args, _ in bot.of("send_photo"))
    assert first is not second and first.data == second.data == b"img"
