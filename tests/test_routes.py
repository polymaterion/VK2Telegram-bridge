from app.routes import ROUTES_KEY, RouteStore

A, B = 2000000001, 2000000002


async def test_add_persist_and_reload(redis):
    store = RouteStore(redis)
    assert await store.add(A, "-100", "Чат А", "Канал") is True
    assert await store.add(A, "300", "Чат А", "Я") is True
    assert await store.add(B, "-100", "Чат Б", "Канал") is True

    fresh = RouteStore(redis)                    # «перезапуск»: всё читается из Redis
    await fresh.load()
    assert fresh.peer_ids() == [A, B]
    assert fresh.dests_for(A) == ("-100", "300") and fresh.dests_for(B) == ("-100",)
    assert fresh.title(A) == "Чат А"
    assert [e.dests for e in fresh.entries()][0] == {"-100": "Канал", "300": "Я"}


async def test_adding_existing_route_updates_titles_and_reports_not_new(redis):
    store = RouteStore(redis)
    await store.add(A, "-100", "Старое имя", "Канал")
    assert await store.add(A, "-100", "Новое имя", "Канал 2") is False
    assert store.title(A) == "Новое имя" and store.entries()[0].dests == {"-100": "Канал 2"}
    assert store.dests_for(A) == ("-100",)       # без повторов


async def test_remove_reports_when_peer_has_no_routes_left(redis):
    store = RouteStore(redis)
    await store.add(A, "-100", "Чат", "К")
    await store.add(A, "300", "Чат", "Я")
    assert await store.remove(A, "-100") == (True, False)
    assert A in store and store.dests_for(A) == ("300",)
    assert await store.remove(A, "300") == (True, True)
    assert A not in store and await redis.hget(ROUTES_KEY, str(A)) is None
    assert await store.remove(A, "300") == (False, False)


async def test_unknown_peer_has_no_destinations(redis):
    store = RouteStore(redis)
    assert store.dests_for(A) == () and A not in store and len(store) == 0
    assert store.title(A) == str(A)


async def test_load_skips_corrupt_records(redis):
    await redis.hset(ROUTES_KEY, "2000000001", "{не json")
    await redis.hset(ROUTES_KEY, "2000000002", '{"title": "Ок", "dests": {"5": "Я"}}')
    await redis.hset(ROUTES_KEY, "2000000003", '{"title": "Пусто", "dests": {}}')
    store = RouteStore(redis)
    await store.load()
    assert store.peer_ids() == [B]
