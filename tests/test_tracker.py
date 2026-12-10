from app.pipeline.tracker import CursorTracker


async def test_cursor_waits_for_earlier_messages(redis):
    await redis.set("vk:cursor:2000000001", 10)
    t = CursorTracker(redis)
    t.register(2000000001, 11)
    t.register(2000000001, 12)
    await t.complete(2000000001, 12)
    assert await redis.get("vk:cursor:2000000001") == "10"   # 11 ещё не завершено
    await t.complete(2000000001, 11)
    assert await redis.get("vk:cursor:2000000001") == "12"
    assert t.pending(2000000001) == 0


async def test_cursor_advances_stepwise_and_per_chat(redis):
    t = CursorTracker(redis)
    for cmid in (1, 2, 3):
        t.register(2000000001, cmid)
    t.register(2000000002, 50)
    await t.complete(2000000001, 1)
    assert await redis.get("vk:cursor:2000000001") == "1"
    await t.complete(2000000002, 50)
    assert await redis.get("vk:cursor:2000000002") == "50"
    assert await redis.get("vk:cursor:2000000001") == "1"


async def test_unknown_and_repeated_completion_is_harmless(redis):
    t = CursorTracker(redis)
    t.register(2000000001, 5)
    await t.complete(2000000001, 99)
    await t.complete(2000000001, 5)
    await t.complete(2000000001, 5)
    assert await redis.get("vk:cursor:2000000001") == "5"
