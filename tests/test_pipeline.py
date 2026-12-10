"""Сквозные проверки preprocess → dest_worker (маршруты, дедупликация, фильтры, фото)."""
import asyncio
import logging

import httpx

from app.delivery.dedup import Dedup
from app.delivery.dest_manager import DestManager
from app.delivery.formatting import build_html
from app.delivery.telegram_sink import DeliveryError
from app.notify import Notifier
from app.pipeline.preprocess import Preprocessor
from app.pipeline.tracker import CursorTracker
from app.routes import RouteStore
from tests.helpers import FakeApi, FakeBot, FakeNotifier, FakeSink, msg, no_sleep, photo

A, B, C = 2000000001, 2000000002, 2000000003
SELF_ID = 1
DEST = {"news": "-100", "team": "-200", "me": "300"}   # короткие имена получателей → chat_id
TITLES = {A: "Чат А", B: "Чат Б", C: "Чат В"}
ROUTES = [  # беседа ВК → получатели (как в прежнем config.yaml)
    (A, "news"), (B, "news"), (A, "team"), (A, "me"), (C, "team"),
]

IMAGES = {
    "/big.jpg": b"B" * (10 * 1024 * 1024 + 1),
    "/small.jpg": b"small",
    "/same1.jpg": b"same-bytes",
    "/same2.jpg": b"same-bytes",
    "/other.jpg": b"other-bytes",
}


class Harness:
    def __init__(self, redis, notifier=None, photo_handler=None, autostart=False):
        self.redis = redis
        self.api = FakeApi()
        self.tracker = CursorTracker(redis)
        self.notifier = notifier or FakeNotifier()
        self.requested: list[str] = []
        self.routes = RouteStore(redis)

        def default_handler(request: httpx.Request):
            self.requested.append(request.url.path)
            body = IMAGES.get(request.url.path)
            return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(photo_handler or default_handler))
        self.sink = FakeSink()
        self.manager = DestManager(Dedup(redis), self.sink, self.notifier, self.tracker,
                                   min_interval=0, sleep=no_sleep, autostart=autostart)
        self.pre = Preprocessor(
            api=self.api, http=self.http, routes=self.routes, dest_manager=self.manager,
            raw_queue=asyncio.Queue(), tracker=self.tracker, notifier=self.notifier,
            self_id=SELF_ID, sleep=no_sleep,
        )

    async def setup(self):
        for peer, name in ROUTES:
            await self.routes.add(peer, DEST[name], TITLES[peer], name)
        return self

    async def deliver(self, *messages):
        for m in messages:
            self.tracker.register(m.peer_id, m.cmid)
            await self.pre.process(m)
        await self.drain()

    async def drain(self):
        for dest, queue in list(self.manager.queues.items()):
            while not queue.empty():
                await self.manager.workers[dest].handle(queue.get_nowait())

    def sent(self, name):
        return [e for e in self.sink.sent if e[0] == int(DEST[name])]

    def texts(self, name):
        return [p.text for _, p, _ in self.sent(name)]


async def make(redis, **kw):
    return await Harness(redis, **kw).setup()


async def test_message_from_chat_in_two_routes_reaches_union_once(redis):
    h = await make(redis)
    await h.deliver(msg(1, "привет", peer_id=A))
    assert [len(h.sent(d)) for d in ("news", "team", "me")] == [1, 1, 1]
    chat_ids = {d: h.sent(d)[0][0] for d in ("news", "team", "me")}
    assert chat_ids == {"news": -100, "team": -200, "me": 300}
    assert len(h.sent("news")) == 1                       # объединение маршрутов, без повторов


async def test_chat_only_goes_to_its_own_destinations(redis):
    h = await make(redis)
    await h.deliver(msg(1, "из чата В", peer_id=C))
    assert [len(h.sent(d)) for d in ("news", "team", "me")] == [0, 1, 0]


async def test_post_contents_title_author_and_link(redis):
    h = await make(redis)
    h.api.users[555] = "Иван Петров"
    await h.deliver(msg(7, "текст", peer_id=A, from_id=555))
    _, post, _ = h.sent("news")[0]
    html_text = build_html(post)
    assert html_text.startswith("Чат А\n")
    assert '<a href="https://vk.ru/id555">Иван Петров</a>' in html_text
    assert "https://vk.ru/im?sel=c1&amp;msgid=7" in html_text


async def test_group_author_uses_club_link(redis):
    h = await make(redis)
    h.api.groups[77] = "Новости"
    await h.deliver(msg(1, "от сообщества", peer_id=A, from_id=-77))
    _, post, _ = h.sent("news")[0]
    assert post.author_name == "Новости" and post.author_url == "https://vk.ru/club77"


async def test_author_lookup_failure_falls_back_to_id(redis):
    h = await make(redis)
    h.api.fail_names = True
    await h.deliver(msg(1, "текст", peer_id=A, from_id=555))
    _, post, _ = h.sent("news")[0]
    assert post.author_name == "id555" and post.author_url == "https://vk.ru/id555"


async def test_dedup_a_same_message_not_resent_to_same_destination(redis, caplog):
    h = await make(redis)
    m = msg(1, "привет", peer_id=A)
    with caplog.at_level(logging.INFO):
        await h.deliver(m)
        await h.deliver(m)
    assert len(h.sent("news")) == 1
    assert "дубль (а)" in caplog.text


async def test_dedup_b_is_per_destination(redis, caplog):
    # Чат А → news, team, me; Чат Б → news. Один и тот же текст.
    h = await make(redis)
    with caplog.at_level(logging.INFO):
        await h.deliver(msg(1, "Одинаковый текст", peer_id=A))
        await h.deliver(msg(2, "одинаковый   ТЕКСТ", peer_id=B))        # регистр и пробелы не важны
    assert len(h.sent("news")) == 1                                       # у news — дубль (б)
    assert "дубль (б) of" in caplog.text and f"{A}:1" in caplog.text
    # получатель, у которого этого контента не было, получает его
    h2 = await make(redis)
    await h2.deliver(msg(3, "Другой текст", peer_id=C))                   # только team
    await h2.deliver(msg(4, "Другой текст", peer_id=B))                   # только news
    assert len(h2.sent("team")) == 1 and len(h2.sent("news")) == 1


async def test_dedup_keys_have_ttl_and_content_value(redis):
    h = await make(redis)
    await h.deliver(msg(5, "ключи", peer_id=C))
    keys = [k async for k in redis.scan_iter("vk:seen:*")]
    assert len(keys) == 2
    for key in keys:
        assert 0 < await redis.ttl(key) <= 604800
    content_key = next(k for k in keys if ":content:" in k)
    assert await redis.get(content_key) == f"{C}:5"
    assert f"vk:seen:msg:-200:{C}:5" in keys


async def test_same_text_and_same_photo_bytes_from_two_chats_published_once(redis):
    h = await make(redis)
    await h.deliver(msg(1, "тот же текст", peer_id=A, attachments=[photo(("https://img.test/same1.jpg", 10, 10))]))
    await h.deliver(msg(2, "тот же текст", peer_id=B, attachments=[photo(("https://img.test/same2.jpg", 10, 10))]))
    assert len(h.sent("news")) == 1


async def test_same_text_but_different_photo_bytes_are_different_messages(redis):
    h = await make(redis)
    await h.deliver(msg(1, "тот же текст", peer_id=A, attachments=[photo(("https://img.test/same1.jpg", 10, 10))]))
    await h.deliver(msg(2, "тот же текст", peer_id=B, attachments=[photo(("https://img.test/other.jpg", 10, 10))]))
    assert len(h.sent("news")) == 2


async def test_photo_bytes_are_shared_and_album_is_limited_to_ten(redis):
    h = await make(redis)
    atts = [photo(("https://img.test/small.jpg", 10, 10)) for _ in range(12)]
    await h.deliver(msg(1, "", peer_id=A, attachments=atts))
    assert all(len(p) == 10 for _, _, p in h.sent("news"))
    assert h.sent("news")[0][2] == [b"small"] * 10


async def test_oversized_largest_variant_falls_back_to_next(redis):
    h = await make(redis)
    att = photo(("https://img.test/small.jpg", 100, 100), ("https://img.test/big.jpg", 2000, 3000))
    await h.deliver(msg(1, "", peer_id=C, attachments=[att]))
    assert h.requested == ["/big.jpg", "/small.jpg"]       # сначала крупнейший, затем следующий
    assert h.sent("team")[0][2] == [b"small"]


async def test_photo_download_failure_notifies_each_destination_and_completes(redis):
    calls = []

    def always_500(request):
        calls.append(1)
        return httpx.Response(500)

    h = await make(redis, photo_handler=always_500)
    await redis.set(f"vk:cursor:{A}", 0)
    await h.deliver(msg(1, "с фото", peer_id=A, attachments=[photo(("https://img.test/x.jpg", 10, 10))]))
    assert len(calls) == 3                                  # RETRY_ATTEMPTS
    assert sorted(e[0] for e in h.notifier.errors) == ["-100", "-200", "300"]
    assert all(not h.sent(d) for d in ("news", "team", "me"))
    assert await redis.get(f"vk:cursor:{A}") == "1"        # сообщение завершено


async def test_filter_skips_outgoing_own_and_service_messages(redis, caplog):
    h = await make(redis)
    await redis.set(f"vk:cursor:{A}", 0)
    with caplog.at_level(logging.INFO):
        await h.deliver(
            msg(1, "исходящее", peer_id=A, out=1),
            msg(2, "моё", peer_id=A, from_id=SELF_ID),
            msg(3, "", peer_id=A, action={"type": "chat_pin_message"}),
            msg(4, "служебное с текстом", peer_id=A, action={"type": "chat_title_update"}),
        )
    assert all(not h.sent(d) for d in ("news", "team", "me"))
    assert await redis.get(f"vk:cursor:{A}") == "4"        # все завершены, курсор продвинулся
    assert caplog.text.count("пропущено") == 4


async def test_video_only_message_is_skipped_silently(redis, caplog):
    h = await make(redis)
    with caplog.at_level(logging.INFO):
        await h.deliver(msg(1, "", peer_id=A, attachments=[{"type": "video", "video": {}}]))
    assert not h.sent("news") and "пропущено: нет текста и фото" in caplog.text


async def test_text_with_video_has_attachments_line(redis):
    h = await make(redis)
    await h.deliver(msg(1, "смотрите", peer_id=A, attachments=[{"type": "video", "video": {}}]))
    _, post, _ = h.sent("news")[0]
    assert "[вложения: видео]" in build_html(post)


async def test_photo_without_text_has_no_attachments_line_even_with_other_types(redis):
    h = await make(redis)
    atts = [photo(("https://img.test/small.jpg", 10, 10)), {"type": "video", "video": {}}]
    await h.deliver(msg(1, "", peer_id=C, attachments=atts))
    _, post, photos = h.sent("team")[0]
    assert "[вложения" not in build_html(post) and photos == [b"small"]


async def test_cursor_advances_only_after_all_destinations_finish(redis):
    h = await make(redis)
    await redis.set(f"vk:cursor:{A}", 0)
    m = msg(1, "привет", peer_id=A)
    h.tracker.register(A, 1)
    await h.pre.process(m)
    for name in ("news", "team"):
        dest = DEST[name]
        await h.manager.workers[dest].handle(h.manager.queues[dest].get_nowait())
    assert await redis.get(f"vk:cursor:{A}") == "0"        # «me» ещё не отработал
    await h.manager.workers["300"].handle(h.manager.queues["300"].get_nowait())
    assert await redis.get(f"vk:cursor:{A}") == "1"


async def test_failure_of_one_destination_does_not_block_or_mark_it(redis):
    h = await make(redis)
    h.sink.errors[-100] = DeliveryError("TelegramForbiddenError", "bot was kicked", access=True)
    await h.deliver(msg(1, "привет", peer_id=A))
    assert len(h.sent("team")) == 1 and len(h.sent("me")) == 1 and not h.sent("news")
    assert not await redis.exists(f"vk:seen:msg:-100:{A}:1")    # ключи при ошибке не ставятся
    assert [e[0] for e in h.notifier.errors] == ["-100"]
    # ошибочная доставка повторится при следующей попытке: дубль её не блокирует
    del h.sink.errors[-100]
    await h.deliver(msg(1, "привет", peer_id=A))
    assert len(h.sent("news")) == 1 and len(h.sent("team")) == 1   # team — дубль (а)


async def test_slow_destination_does_not_delay_the_others(redis):
    h = await make(redis, autostart=True)
    gate = asyncio.Event()
    h.sink.gates[-100] = gate
    try:
        h.tracker.register(A, 1)
        await h.pre.process(msg(1, "привет", peer_id=A))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if h.sent("team") and h.sent("me"):
                break
        assert h.sent("team") and h.sent("me") and not h.sent("news")   # news заблокирован
        gate.set()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if h.sent("news"):
                break
        assert h.sent("news")
    finally:
        for t in h.manager.tasks.values():
            t.cancel()
        await asyncio.gather(*h.manager.tasks.values(), return_exceptions=True)


async def test_owner_gets_at_most_one_notification_per_destination_and_error_class(redis):
    bot = FakeBot()
    notifier = Notifier(bot, 42, min_interval=600, clock=lambda: 0.0)
    h = await make(redis, notifier=notifier)
    h.sink.errors[-100] = DeliveryError("TelegramForbiddenError", "bot was kicked", access=True)
    await h.deliver(msg(1, "первое", peer_id=A), msg(2, "второе", peer_id=A), msg(3, "третье", peer_id=B))
    news_alerts = [c for c in bot.of("send_message") if "Получатель: -100" in c[0][1]]
    assert len(news_alerts) == 1
    assert len(h.sent("team")) == 2                          # остальные получатели доставляют всё


async def test_messages_to_one_destination_keep_chat_order(redis):
    h = await make(redis)
    await h.deliver(*(msg(c, f"сообщение {c}", peer_id=C) for c in range(1, 6)))
    assert h.texts("team") == [f"сообщение {c}" for c in range(1, 6)]


async def test_unexpected_error_in_run_loop_keeps_cursor_and_continues(redis):
    h = await make(redis)
    await redis.set(f"vk:cursor:{C}", 0)
    original = h.pre.process
    calls = {"n": 0}

    async def flaky(m):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("баг")
        await original(m)

    h.pre.process = flaky
    task = asyncio.create_task(h.pre.run())
    for cmid in (1, 2):
        m = msg(cmid, f"т{cmid}", peer_id=C)
        h.tracker.register(C, cmid)
        await h.pre._raw.put(m)
    await asyncio.sleep(0.1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert calls["n"] == 2 and h.manager.queues["-200"].qsize() == 1
    assert await redis.get(f"vk:cursor:{C}") == "0"          # сообщение 1 не завершено → курсор не ушёл вперёд


async def test_route_added_after_start_creates_destination_on_first_message(redis):
    h = await make(redis)
    assert "999" not in h.manager.queues
    await h.routes.add(C, "999", "Чат В", "Новый канал")      # команда бота добавила получателя
    await h.deliver(msg(1, "для нового получателя", peer_id=C))
    assert [e[0] for e in h.sink.sent if e[0] == 999] == [999]
    assert "999" in h.manager.workers


async def test_removed_route_stops_delivery_and_message_is_completed(redis):
    h = await make(redis)
    await redis.set(f"vk:cursor:{C}", 0)
    await h.routes.remove(C, "-200")                         # у беседы В больше нет маршрутов
    await h.deliver(msg(1, "уже без маршрута", peer_id=C))
    assert not h.sink.sent
    assert await redis.get(f"vk:cursor:{C}") == "1"          # сообщение завершено, очередь не копится
