"""Тесты для новой state-aware graph-first навигации, opaque callback_data,
locality planning, визуальных карт и миграций.
"""

from __future__ import annotations

import asyncio
import random

from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler, make_message_capture

from tg_flowmap.dast.models import ButtonRef, PressOutcome
from tg_flowmap.dast.navigation_graph import NavigationGraph
from tg_flowmap.dast.route_planner import RoutePlanner
from tg_flowmap.dast.screen_identity import (
    match_button_instance,
    screen_fingerprint,
)
from tg_flowmap.dast.state import State

BOT = "@graph_test_bot"


def menu_msg():
    return FakeMessage(1, "Main menu", reply_markup=inline_markup([
        [("Catalog", b"cat"), ("Profile", b"prof")]
    ]))


# 1. Random callback token при каждом render
def test_random_callback_same_canonical_screen_different_instances(cfg, state, tmp_path):
    """Случайный callback token при каждом рендере сохраняет один canonical screen,
    но создаёт разные button instances и нажимает актуальный токен."""
    # Версия 1 сообщения
    btn_v1 = [[("Catalog", b"rnd_tok_1111")]]
    msg_v1 = FakeMessage(1, "Main Store Menu", reply_markup=inline_markup(btn_v1))

    # Версия 2 сообщения (бот обновил токен на rnd_tok_2222 при перерисовке)
    btn_v2 = [[("Catalog", b"rnd_tok_2222")]]
    msg_v2 = FakeMessage(1, "Main Store Menu", reply_markup=inline_markup(btn_v2))

    fp1 = screen_fingerprint("Main Store Menu", [], [{"row": 0, "col": 0, "label": "Catalog", "button_type": "callback", "callback_data": b"rnd_tok_1111"}], [])
    fp2 = screen_fingerprint("Main Store Menu", [], [{"row": 0, "col": 0, "label": "Catalog", "button_type": "callback", "callback_data": b"rnd_tok_2222"}], [])
    assert fp1 == fp2, "Fingerprint канонического экрана не должен меняться от случайных callback_data"

    cat_screen = FakeMessage(1, "Catalog Screen", reply_markup=inline_markup([[("Item 1", b"i1")]]))
    transitions = {
        b"rnd_tok_1111": {"kind": "edit", "msg": cat_screen},
        b"rnd_tok_2222": {"kind": "edit", "msg": cat_screen},
    }
    nav = FakeNavigator(msg_v1, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        # Старт — наблюдаем v1
        await crawler._start_conversation()
        screens = state.screens_all(BOT)
        assert len(screens) == 1

        # Симулируем edit сообщения на v2
        await crawler.observer.observe(msg_v2, "edit", 0, None, [], None, None, create_route=False)
        screens_after = state.screens_all(BOT)
        assert len(screens_after) == 1, "Новый экран не должен создаваться при смене токена"

        # Проверяем, что button_instances сохранены для обеих версий
        msgs = state.messages_all(BOT)
        assert len(msgs) == 2
        inst_v1 = state.button_instances_for_message(msgs[0]["id"])
        inst_v2 = state.button_instances_for_message(msgs[1]["id"])
        assert inst_v1[0]["callback_data"] == b"rnd_tok_1111"
        assert inst_v1[0]["callback_b64"] == ButtonRef(0, 0, "", "callback", callback_data=b"rnd_tok_1111").callback_b64
        assert inst_v2[0]["callback_data"] == b"rnd_tok_2222"
        assert inst_v2[0]["callback_b64"] == ButtonRef(0, 0, "", "callback", callback_data=b"rnd_tok_2222").callback_b64

        # При нажатии кнопки берется актуальный экземпляр
        act = state.actions_for_screen(BOT, screens[0]["screen_id"])[0]
        matched_inst, conf, _ = match_button_instance(act, inst_v2)
        assert conf == 1.0
        assert matched_inst["callback_data"] == b"rnd_tok_2222"

    asyncio.run(scenario())


# 2. Callback bytes полностью бинарные
def test_binary_callback_bytes_exact_roundtrip(cfg, state):
    """Бинарные байты сохраняются без потерь (включая невалидный UTF-8, null-байты, 0xFF)."""
    raw_bytes = bytes([0x00, 0xFF, 0xFE, 0x12, 0x34, 0x80, 0x99, 0xAA])
    bref = ButtonRef(0, 0, "Binary Test", "callback", callback_data=raw_bytes)

    rowid = state.insert_message(
        make_message_capture(BOT, raw_text="Binary"),
        "s_bin_test",
    )
    state.insert_button_instances(BOT, "s_bin_test", rowid, [bref])

    instances = state.button_instances_for_message(rowid)
    assert len(instances) == 1
    assert instances[0]["callback_hex"] == "00fffe12348099aa"
    assert instances[0]["callback_b64"] is not None
    assert instances[0]["callback_data"] == raw_bytes


# 3. Один callback на двух исходных экранах
def test_same_callback_on_different_screens_distinct_transitions(cfg, state, tmp_path):
    """Одинаковый callback (например, b'help') на Screen A и Screen B — два разных перехода."""
    graph = NavigationGraph(BOT, state)
    graph.record_transition("s_screen_a", "act_help", "s_help_from_a", "edit")
    graph.record_transition("s_screen_b", "act_help", "s_help_from_b", "edit")

    out_a = graph.get_outgoing("s_screen_a")
    out_b = graph.get_outgoing("s_screen_b")
    assert len(out_a) == 1 and out_a[0].destination_screen_id == "s_help_from_a"
    assert len(out_b) == 1 and out_b[0].destination_screen_id == "s_help_from_b"
    assert out_a[0].is_stable is True and out_b[0].is_stable is True


# 4. Одинаковая надпись Back: Product -> Category -> Main
def test_back_button_source_specific_resolution(cfg, state):
    """Кнопка 'Назад' на экране товара ведёт в категорию, а в категории — в главное меню."""
    graph = NavigationGraph(BOT, state)
    graph.record_transition("s_product", "act_back", "s_category", "edit")
    graph.record_transition("s_category", "act_back", "s_main_menu", "edit")

    path_to_main = graph.find_shortest_path("s_product", "s_main_menu")
    assert path_to_main is not None
    assert len(path_to_main) == 2
    assert path_to_main[0].destination_screen_id == "s_category"
    assert path_to_main[1].destination_screen_id == "s_main_menu"


# 5. Back неожиданно ведёт домой
def test_back_unexpected_destination_updates_graph_and_replanning(cfg, state):
    """Если Back неожиданно вернул сразу в Main (вместо Category), граф фиксирует ребро
    и Дейкстра находит правильный кратчайший путь."""
    graph = NavigationGraph(BOT, state)
    # Исходно ожидали s_prod -> s_cat -> s_main
    graph.record_transition("s_prod", "act_back", "s_main", "edit")

    path = graph.find_shortest_path("s_prod", "s_main")
    assert len(path) == 1
    assert path[0].destination_screen_id == "s_main"


# 6. Изучение трёх соседних товаров с локальным возвратом (без /start перед каждым)
def test_three_products_explored_via_local_backtracking(cfg, state, tmp_path):
    """Каталог -> Товар 1 -> Назад -> Товар 2 -> Назад -> Товар 3:
    - /start выполняется ровно 1 раз при первоначальном входе;
    - перемещения между товарами происходят локально через Back;
    - общее число Telegram-действий минимально."""
    main_menu = FakeMessage(1, "Main Menu", reply_markup=inline_markup([[("Catalog", b"cat")]]))
    catalog = FakeMessage(1, "Catalog", reply_markup=inline_markup([
        [("Prod 1", b"p1"), ("Prod 2", b"p2"), ("Prod 3", b"p3")]
    ]))
    p1_screen = FakeMessage(1, "Product 1 Details", reply_markup=inline_markup([[("Back", b"back_cat")]]))
    p2_screen = FakeMessage(1, "Product 2 Details", reply_markup=inline_markup([[("Back", b"back_cat")]]))
    p3_screen = FakeMessage(1, "Product 3 Details", reply_markup=inline_markup([[("Back", b"back_cat")]]))

    transitions = {
        b"cat": {"kind": "edit", "msg": catalog},
        b"p1": {"kind": "edit", "msg": p1_screen},
        b"p2": {"kind": "edit", "msg": p2_screen},
        b"p3": {"kind": "edit", "msg": p3_screen},
        b"back_cat": {"kind": "edit", "msg": catalog},
    }
    nav = FakeNavigator(main_menu, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        status = await crawler.run()
        assert status == "done"

        # Проверяем, что /start вызвался ровно 1 раз
        assert nav.starts == 1, f"Ожидался ровно 1 /start, фактически было {nav.starts}"

        # Все три товара были исследованы
        screens = [s["text_norm"] for s in state.screens_all(BOT)]
        assert any("product 1 details" in t for t in screens)
        assert any("product 2 details" in t for t in screens)
        assert any("product 3 details" in t for t in screens)

        # Проверяем метрики
        metrics = state.metrics_all(BOT)
        assert metrics.get("start_count", 0) == 1
        assert metrics.get("successful_local_returns", 0) >= 2

    asyncio.run(scenario())


# 7. Устаревший button instance
def test_outdated_button_instance_not_pressed(cfg, state, tmp_path):
    """Если сообщение отредактировано, callback старой версии не используется."""
    msg_v1 = FakeMessage(1, "Step 1", reply_markup=inline_markup([[("Next", b"old_token")]]))
    msg_v2 = FakeMessage(1, "Step 1", reply_markup=inline_markup([[("Next", b"new_token")]]))
    step2 = FakeMessage(1, "Step 2", reply_markup=None)

    transitions = {
        b"new_token": {"kind": "edit", "msg": step2},
    }
    nav = FakeNavigator(msg_v1, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        await crawler._start_conversation()
        # Пришёл edit на v2
        await crawler.observer.observe(msg_v2, "edit", 0, None, [], None, None, create_route=False)

        # Выполняем обход оставшегося
        await crawler._loop()
        assert b"old_token" not in nav.presses
        assert b"new_token" in nav.presses

    asyncio.run(scenario())


# 8. Неоднозначное структурное сопоставление (безопасный отказ)
def test_ambiguous_structural_match_safely_refused(cfg, state):
    """Если на экране несколько одинаковых кнопок без точной позиции, сопоставление безопасно отказывает."""
    action = {"row": 5, "col": 5, "label": "Same Label", "button_type": "callback"}
    instances = [
        {"row": 0, "col": 0, "label": "Same Label", "button_type": "callback"},
        {"row": 1, "col": 0, "label": "Same Label", "button_type": "callback"},
    ]
    matched, conf, reason = match_button_instance(action, instances)
    assert matched is None
    assert conf == 0.0
    assert reason == "ambiguous_multiple_matches"


# 9. Learned edge mismatch (edge становится unstable + replan)
def test_edge_mismatch_marks_unstable_and_replanned(cfg, state):
    """При несовпадении наблюдаемого экрана с ожидаемым, ребро помечается как unstable и confidence снижается."""
    graph = NavigationGraph(BOT, state)
    graph.record_transition("s_a", "act_go", "s_b", "edit", success=True)
    assert graph.edges[("s_a", "act_go", "s_b")].is_stable is True

    # Симулируем сбой перехода
    graph.mark_edge_unstable("s_a", "act_go")
    edge = graph.edges[("s_a", "act_go", "s_b")]
    assert edge.is_stable is False
    assert edge.confidence < 1.0


# 10. Multi-message после callback (Processing -> Actual screen)
def test_multi_message_after_callback_fully_captured(cfg, state, tmp_path):
    """После нажатия кнопки бот присылает Processing... и Actual Screen:
    оба сохраняются, краулер продолжает с экрана с кнопками."""
    menu = FakeMessage(1, "Main", reply_markup=inline_markup([[("Order", b"ord")]]))
    proc = FakeMessage(2, "Processing your order...", reply_markup=None)
    actual = FakeMessage(3, "Order Details", reply_markup=inline_markup([[("Confirm View", b"cv")]]))

    class MultiCallbackNav(FakeNavigator):
        async def press_button(self, button, message_id):
            self.presses.append(button.callback_data)
            return PressOutcome(
                kind="new", message=proc,
                extra_messages=[("new", actual)],
                action_id="act_multi"
            )

    nav = MultiCallbackNav(menu, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        await crawler._start_conversation()
        # Нажимаем Order
        item = state.pop_frontier(BOT)
        await crawler.action_runner.explore(item)

        # Проверяем, что оба сообщения сохранены
        screens = state.screens_all(BOT)
        texts = [s["text_norm"] for s in screens]
        assert any("processing your order" in t for t in texts)
        assert any("order details" in t for t in texts)

        # Текущая позиция — экран с кнопками (Order Details)
        assert "order details" in state.get_screen(BOT, crawler.context.current_screen_id)["text_norm"]

    asyncio.run(scenario())


# 11. Multi-message во время recovery /start
def test_multi_message_during_recovery_start(cfg, state, tmp_path):
    """Во время recovery /start бот присылает banner + menu: recovery корректно выбирает menu."""
    banner = FakeMessage(1, "Banner Welcome", reply_markup=None)
    menu = FakeMessage(2, "Actual Menu", reply_markup=inline_markup([[("Section", b"sec")]]))

    class BannerStartNav(FakeNavigator):
        async def send_start(self):
            self.starts += 1
            return PressOutcome(
                kind="new", message=banner,
                extra_messages=[("new", menu)],
                action_id="act_start"
            )

    nav = BannerStartNav(banner, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        await crawler._start_conversation()
        root_sid = crawler.context.current_screen_id

        # Сбиваем позицию и вызываем replay
        crawler.context.current_screen_id = "s_lost"
        crawler.context.current_msg = None
        ok = await crawler.recovery.replay_path(root_sid, [], None)
        assert ok is True
        assert crawler.context.current_screen_id == root_sid
        assert crawler.context.current_msg.id == menu.id

    asyncio.run(scenario())


# 12. Циклы: Main -> Catalog -> Main
def test_cyclic_navigation_does_not_duplicate_screens(cfg, state, tmp_path):
    """Цикл Main -> Catalog -> Main не плодит новые канонические экраны и обход корректно завершается."""
    main_msg = FakeMessage(1, "Main", reply_markup=inline_markup([[("Catalog", b"cat")]]))
    cat_msg = FakeMessage(1, "Catalog", reply_markup=inline_markup([[("Main", b"to_main")]]))

    transitions = {
        b"cat": {"kind": "edit", "msg": cat_msg},
        b"to_main": {"kind": "edit", "msg": main_msg},
    }
    nav = FakeNavigator(main_msg, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        status = await crawler.run()
        assert status == "done"
        screens = state.screens_all(BOT)
        assert len(screens) == 2, f"Ожидалось ровно 2 экрана в цикле, получено {len(screens)}"

    asyncio.run(scenario())


# 13. Resume после закрытия/повторного открытия SQLite
def test_resume_preserves_graph_and_frontier(cfg, tmp_path):
    """После закрытия и повторного открытия State все экраны, рёбра графа и метрики восстанавливаются."""
    db_file = tmp_path / "resume_test.db"
    s1 = State(db_file)
    try:
        s1.register_bot(BOT)
        s1.upsert_screen(BOT, "s_root", "fp_root", 0, "Root Screen", False)
        s1.upsert_graph_edge(BOT, {
            "source_screen_id": "s_root", "action_id": "act_1",
            "destination_screen_id": "s_sec", "confidence": 0.95
        })
        s1.metric_incr(BOT, "telegram_actions", 5)
    finally:
        s1.close()

    # Открываем заново
    s2 = State(db_file)
    try:
        edges = s2.graph_edges_all(BOT)
        assert len(edges) == 1
        assert edges[0]["action_id"] == "act_1"
        assert s2.metric_get(BOT, "telegram_actions") == 5
    finally:
        s2.close()


# 14. Ctrl+C: crawler корректно останавливается
def test_ctrl_c_pause_and_clean_stop(cfg, state, tmp_path):
    """Остановка через crawler.stop() переводит статус бота в 'paused' и сохраняет очередь."""
    menu = menu_msg()
    nav = FakeNavigator(menu, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        await crawler._start_conversation()
        crawler.stop()
        status = await crawler.run()
        assert status == "paused"
        assert state.bot_info(BOT)["status"] == "paused"

    asyncio.run(scenario())


# 19. Safety: Planner никогда не предлагает опасную кнопку
def test_safety_blocked_button_never_selected_by_planner(cfg, state):
    """Заблокированная кнопка (Buy/Pay) не попадает в список действий для планировщика."""
    state.register_bot(BOT)
    state.upsert_screen(BOT, "s_shop", "fp_shop", 0, "Shop Screen", False)

    # Вставляем сообщение для получения message_rowid
    rowid = state.insert_message(
        make_message_capture(BOT, raw_text="Shop Screen"),
        "s_shop",
    )

    # Кнопка 'Buy Now' заблокирована
    btn = ButtonRef(0, 0, "Buy Now", "callback", callback_data=b"buy", blocked_reason="danger_word:buy")
    state.insert_button_instances(BOT, "s_shop", rowid, [btn])

    unexplored = state.unexplored_actions_all(BOT)
    assert "s_shop" not in unexplored or len(unexplored["s_shop"]) == 0


# 20. The crawler stops when the configured action budget is reached.
def test_crawler_stops_when_action_budget_is_reached(cfg, state, tmp_path):
    """Превышение max_actions_per_bot прерывает обход со статусом limit_reached."""
    cfg.max_actions_per_bot = 2
    menu = menu_msg()
    nav = FakeNavigator(menu, {b"cat": {"kind": "edit", "msg": menu}})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        status = await crawler.run()
        assert status == "limit_reached"
        assert crawler.context.actions_count() >= 2

    asyncio.run(scenario())


# 21. Property/fuzz test: случайные callback bytes и циклические графы
def test_fuzz_random_callback_bytes_and_cycles(cfg, state):
    """Fuzzing тест: 50 случайных комбинаций callback bytes и переходов в циклических графах."""
    rng = random.Random(42)
    graph = NavigationGraph(BOT, state)

    msg_rowids: dict[str, int] = {}
    for idx in range(1, 6):
        cur = state._exec(
            "INSERT INTO messages (bot, chat_id, message_id, event_type, captured_at, screen_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (BOT, 100, idx, "new", "2026-01-01T00:00:00Z", f"s_{idx}"),
        )
        msg_rowids[f"s_{idx}"] = cur.lastrowid

    expected_bytes: dict[int, bytes] = {}
    for i in range(50):
        cb_bytes = rng.randbytes(rng.randint(1, 64))
        expected_bytes[i] = cb_bytes
        src = f"s_{rng.randint(1, 5)}"
        dst = f"s_{rng.randint(1, 5)}"
        btn = ButtonRef(
            row=i // 4,
            col=i % 4,
            label=f"Fuzz {i}",
            button_type="callback",
            callback_data=cb_bytes,
            message_id=int(src.split("_")[1]),
        )
        ids = state.insert_button_instances(BOT, src, msg_rowids[src], [btn])
        assert len(ids) == 1
        assert btn.button_fp is not None
        graph.record_transition(src, btn.button_fp, dst, "edit")

    persisted_by_label: dict[str, bytes] = {}
    for rowid in msg_rowids.values():
        for inst in state.button_instances_for_message(rowid):
            persisted_by_label[inst["label"]] = bytes(inst["callback_data"])
    assert len(persisted_by_label) == 50
    for i, cb_bytes in expected_bytes.items():
        assert persisted_by_label[f"Fuzz {i}"] == cb_bytes

    # Поиск путей не должен падать или зацикливаться бесконечно
    for start in range(1, 6):
        for target in range(1, 6):
            path = graph.find_shortest_path(f"s_{start}", f"s_{target}")
            if path is not None:
                assert isinstance(path, list)


# 22. Recovery replay использует актуальный callback token при изменении
def test_replay_uses_fresh_callback_token_never_old_token(cfg, state, tmp_path):
    """Callback токен меняется между первоначальным обходом и replay:
    - old token никогда не нажимается;
    - new token успешно нажимается."""
    # При первом /start возвращается меню с токеном v1
    menu_v1 = FakeMessage(1, "Main Store", reply_markup=inline_markup([[("Catalog", b"tok_v1")]]))
    # При replay /start возвращается то же меню, но бот сгенерировал токен v2
    menu_v2 = FakeMessage(1, "Main Store", reply_markup=inline_markup([[("Catalog", b"tok_v2")]]))

    cat_screen = FakeMessage(1, "Catalog Screen", reply_markup=inline_markup([[("Item 1", b"i1")]]))
    transitions = {
        b"tok_v1": {"kind": "edit", "msg": cat_screen},
        b"tok_v2": {"kind": "edit", "msg": cat_screen},
    }
    nav = FakeNavigator(menu_v1, transitions, start_sequence=[menu_v1, menu_v2])
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        await crawler._start_conversation()
        # Позиционируемся в Catalog
        ref, _, _ = await crawler.observer.observe(cat_screen, "edit", 1, None, [], "Catalog", None, create_route=True)
        cat_sid = ref.screen_id

        # Сбиваем текущую позицию
        crawler.context.current_screen_id = "s_lost"
        crawler.context.current_msg = None

        # Запускаем replay до cat_sid
        routes = state.routes_all(BOT)
        cat_route = next(r for r in routes if r["screen_id"] == cat_sid)
        replay_start = len(nav.presses)
        ok = await crawler.recovery.replay_path(cat_sid, cat_route["path"], cat_route["route_id"])
        assert ok is True
        replay_presses = nav.presses[replay_start:]
        assert b"tok_v2" in replay_presses
        assert b"tok_v1" not in replay_presses

    asyncio.run(scenario())


# 23. Ошибки действий: transient timeout -> повтор -> success
def test_transient_action_timeout_retried_and_succeeds(cfg, state, tmp_path):
    """При первом таймауте действие не помечается explored=1, а повторяется и завершается успехом."""
    cfg.max_replans_per_target = 2
    menu = menu_msg()
    cat_msg = FakeMessage(1, "Catalog", reply_markup=None)

    attempts = 0

    class RetryNavigator(FakeNavigator):
        async def press_button(self, button, message_id):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                # Первый раз — таймаут
                return PressOutcome(kind="timeout")
            # Второй раз — успех
            return PressOutcome(kind="edit", message=cat_msg)

    nav = RetryNavigator(menu, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        await crawler._start_conversation()
        screens = state.screens_all(BOT)
        root_sid = screens[0]["screen_id"]
        actions = state.actions_for_screen(BOT, root_sid)
        cat_act = next(a for a in actions if a["label"] == "Catalog")

        # 1-я попытка (таймаут)
        await crawler.action_runner.execute_direct_action(root_sid, cat_act["action_id"])
        # explored должен остаться 0!
        unexplored = state.unexplored_actions_all(BOT)
        assert root_sid in unexplored
        assert any(a["action_id"] == cat_act["action_id"] for a in unexplored[root_sid])

        # 2-я попытка (успех)
        await crawler.action_runner.execute_direct_action(root_sid, cat_act["action_id"])
        # explored должен стать 1!
        unexplored_after = state.unexplored_actions_all(BOT)
        assert root_sid not in unexplored_after or not any(a["action_id"] == cat_act["action_id"] for a in unexplored_after[root_sid])

    asyncio.run(scenario())


# 25. Подключение frontier_strategy (graph_only, bfs, dfs)
def test_frontier_strategy_graph_only_and_bfs_dfs(cfg, state):
    """Проверка влияния frontier_strategy на выбор целей в RoutePlanner."""
    graph = NavigationGraph(BOT, state)
    graph.record_transition("s_root", "act_1", "s_cat", "edit")

    # 1. graph_only не использует /start при отсутствии пути
    planner_graph_only = RoutePlanner(BOT, graph, frontier_strategy="graph_only")
    plan = planner_graph_only.plan_next_step("s_unconnected", {"s_target": [{"action_id": "act_t"}]})
    assert plan.plan_type == "exhausted"

    # 2. bfs выбирает цель с наименьшей глубиной
    planner_bfs = RoutePlanner(BOT, graph, frontier_strategy="bfs")
    routes = [
        {"screen_id": "s_deep", "depth": 5, "path": []},
        {"screen_id": "s_shallow", "depth": 1, "path": []},
    ]
    plan_bfs = planner_bfs.plan_next_step(
        None,
        {"s_deep": [{"action_id": "act_d"}], "s_shallow": [{"action_id": "act_s"}]},
        known_routes=routes,
    )
    assert plan_bfs.target_screen_id == "s_shallow"

    # 3. dfs выбирает цель с наибольшей глубиной
    planner_dfs = RoutePlanner(BOT, graph, frontier_strategy="dfs")
    plan_dfs = planner_dfs.plan_next_step(
        None,
        {"s_deep": [{"action_id": "act_d"}], "s_shallow": [{"action_id": "act_s"}]},
        known_routes=routes,
    )
    assert plan_dfs.target_screen_id == "s_deep"


# 27. Повторное планирование целевого экрана при неудачном recovery и исключение по лимиту
def test_recovery_replan_retry_and_exhaustion(cfg, state, tmp_path):
    """При первой неудаче recovery target планируется повторно; после max_replans_per_target исключается."""
    cfg.max_replans_per_target = 2
    menu = menu_msg()
    start_attempts = 0

    class FailingStartNavigator(FakeNavigator):
        async def send_start(self):
            nonlocal start_attempts
            start_attempts += 1
            self.starts += 1
            # Всегда ошибка при recovery
            return PressOutcome(kind="error", message=None)

    nav = FailingStartNavigator(menu, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        # Регистрация целевого экрана
        tgt_msg = FakeMessage(2, "Target Screen", reply_markup=inline_markup([[("Do Something", b"do_tgt")]]))
        ref, _, rowid = await crawler.observer.observe(tgt_msg, "new", 1, None, [], "Target", None, create_route=True)
        tgt_sid = ref.screen_id
        routes = state.routes_all(BOT)
        assert any(r["screen_id"] == tgt_sid for r in routes)

        # Очищаем очередь frontier, чтобы тестировать напрямую планировщик
        while state.pop_frontier(BOT) is not None:
            pass

        # Сбиваем позицию
        crawler.context.current_screen_id = "s_lost"
        crawler.context.current_msg = None

        # Запускаем _loop()
        await crawler._loop()

        # Должно быть ровно max_replans_per_target=2 попытки recovery
        assert start_attempts == 2
        errs = state.errors_list(BOT)
        assert any(e["kind"] == "recovery_exhausted" for e in errs)
        assert crawler.context.planner.replan_counts.get(tgt_sid, 0) >= 2

    asyncio.run(scenario())


# 28. Успешный recovery сбрасывает счётчик replan/retry для target
def test_successful_recovery_clears_replan_counter(cfg, state, tmp_path):
    """После временной неудачи recovery успешный recovery сбрасывает счётчик replan_counts."""
    cfg.max_replans_per_target = 2
    menu = menu_msg()
    target_msg = FakeMessage(2, "Target Screen", reply_markup=None)
    start_attempts = 0

    class RetryStartNavigator(FakeNavigator):
        async def send_start(self):
            nonlocal start_attempts
            start_attempts += 1
            self.starts += 1
            if start_attempts == 1:
                # 1-й раз — ошибка recovery
                return PressOutcome(kind="error", message=None)
            # 2-й раз — успех recovery
            return PressOutcome(kind="new", message=target_msg)

    nav = RetryStartNavigator(menu, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        # Регистрация целевого экрана через observe для точного совпадения fingerprint
        ref, _, rowid = await crawler.observer.observe(target_msg, "new", 0, None, [], "/start", None, create_route=True)
        tgt_sid = ref.screen_id
        routes = state.routes_all(BOT)
        tgt_route = next(r for r in routes if r["screen_id"] == tgt_sid)

        # 1-й recovery: ошибка
        ok1 = await crawler.recovery.replay_path(tgt_sid, tgt_route["path"], tgt_route["route_id"])
        assert ok1 is False
        crawler.context.planner.record_replan_failure(tgt_sid)
        assert crawler.context.planner.replan_counts.get(tgt_sid) == 1

        # 2-й recovery: успех
        ok2 = await crawler.recovery.replay_path(tgt_sid, tgt_route["path"], tgt_route["route_id"])
        assert ok2 is True
        crawler.context.planner.clear_replan_failures(tgt_sid)
        assert tgt_sid not in crawler.context.planner.replan_counts

    asyncio.run(scenario())


def test_navigation_graph_outgoing_index_handles_instability_and_failures():
    graph = NavigationGraph(bot="@idx_test")
    e1 = graph.record_transition("scr_a", "act_open", "scr_b", success=True)
    assert e1.is_stable is True
    assert e1.confidence == 1.0

    # Recording a second destination for the same (source, action) marks both unstable via outgoing lookup
    e2 = graph.record_transition("scr_a", "act_open", "scr_c", success=True)
    assert e1.is_stable is False
    assert e2.is_stable is False
    assert e1.confidence <= 0.5
    assert e2.confidence <= 0.5

    # Another screen's edge with the same action_id must not be affected
    other = graph.record_transition("scr_other", "act_open", "scr_z", success=True)
    graph.mark_edge_unstable("scr_a", "act_open")
    assert other.is_stable is True
    assert other.failure_count == 0
    assert e1.failure_count == 1
    assert e2.failure_count == 1


def _run_collision_suite(cfg, state, tmp_path, *, fsm_same_callbacks: bool):
    from tg_flowmap.dast.reports import build_graph

    class CollisionBotNavigator(FakeNavigator):
        def __init__(self, fsm_mode: bool):
            self.branch: str | None = None
            self.fsm_mode = fsm_mode
            self.root_msg = FakeMessage(
                1,
                "Главное меню",
                reply_markup=inline_markup([
                    [("Северный филиал", b"north"), ("Южный филиал", b"south")]
                ]),
            )
            super().__init__(self.root_msg, {})

        def _info_msg(self, branch_key: str) -> FakeMessage:
            if self.fsm_mode:
                btns = [[("Контакты", b"contacts"), ("Назад", b"back_root")]]
            else:
                cb_contacts = b"c_north" if branch_key == "north" else b"c_south"
                btns = [[("Контакты", cb_contacts), ("Назад", b"back_root")]]
            return FakeMessage(2, "Информация о филиале", reply_markup=inline_markup(btns))

        def _addr_msg(self, branch_key: str) -> FakeMessage:
            text = "Северная улица, 1" if branch_key == "north" else "Южная улица, 2"
            return FakeMessage(3, text, reply_markup=inline_markup([[("В меню", b"to_menu")]]))

        async def send_start(self):
            self.starts += 1
            self.branch = None
            return PressOutcome(kind="new", message=self.root_msg)

        async def press_button(self, button, message_id):
            data = button.callback_data
            self.presses.append(data)
            if data == b"north":
                self.branch = "north"
                return PressOutcome(kind="edit", message=self._info_msg("north"))
            if data == b"south":
                self.branch = "south"
                return PressOutcome(kind="edit", message=self._info_msg("south"))
            if data in (b"c_north", b"c_south", b"contacts"):
                active = (
                    "north" if data == b"c_north"
                    else ("south" if data == b"c_south" else (self.branch or "north"))
                )
                return PressOutcome(kind="edit", message=self._addr_msg(active))
            if data in (b"back_root", b"to_menu"):
                self.branch = None
                return PressOutcome(kind="edit", message=self.root_msg)
            return PressOutcome(kind="timeout")

    nav = CollisionBotNavigator(fsm_same_callbacks)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    assert asyncio.run(crawler.run()) == "done"

    graph = build_graph(state, BOT)
    meta = graph["crawl_meta"]
    assert meta["complete"] is True
    assert meta["unreachable_stale_actions"] == 0
    assert not [e for e in state.errors_list(BOT) if e["kind"] == "replay_mismatch"]

    nodes = {n["id"]: n for n in graph["nodes"]}
    assert len(nodes) == 5
    directed_pairs = {(e["from"], e["to"], e["action"]) for e in graph["edges"] if e["to"]}
    assert len(directed_pairs) == 8

    north_addr_id = next(nid for nid, n in nodes.items() if "Северная улица" in n["text"])
    south_addr_id = next(nid for nid, n in nodes.items() if "Южная улица" in n["text"])
    north_branch_edges = [e for e in directed_pairs if e[2] == "Северный филиал"]
    south_branch_edges = [e for e in directed_pairs if e[2] == "Южный филиал"]
    assert len(north_branch_edges) == 1 and len(south_branch_edges) == 1
    north_info_id = north_branch_edges[0][1]
    south_info_id = south_branch_edges[0][1]
    assert north_info_id != south_info_id
    assert (north_info_id, north_addr_id, "Контакты") in directed_pairs
    assert (south_info_id, south_addr_id, "Контакты") in directed_pairs


def test_collision_split_distinct_callbacks(cfg, state, tmp_path):
    _run_collision_suite(cfg, state, tmp_path, fsm_same_callbacks=False)


def test_collision_split_identical_callbacks_with_fsm(cfg, state, tmp_path):
    _run_collision_suite(cfg, state, tmp_path, fsm_same_callbacks=True)


def test_twins_stock_and_shared_submenu_without_spurious_splits(cfg, state, tmp_path):
    from tg_flowmap.dast.reports import build_graph

    # 1) twins: distinct branch titles -> 5 screens, 8 edges
    root = FakeMessage(1, "Меню", reply_markup=inline_markup([[("Север", b"n"), ("Юг", b"s")]]))
    n_msg = FakeMessage(2, "Северный филиал", reply_markup=inline_markup([[("Контакты", b"cn"), ("Назад", b"back")]]))
    s_msg = FakeMessage(3, "Южный филиал", reply_markup=inline_markup([[("Контакты", b"cs"), ("Назад", b"back")]]))
    an = FakeMessage(4, "Адрес Север", reply_markup=inline_markup([[("В меню", b"back")]]))
    as_ = FakeMessage(5, "Адрес Юг", reply_markup=inline_markup([[("В меню", b"back")]]))
    nav_twins = FakeNavigator(root, {
        b"n": {"kind": "edit", "msg": n_msg},
        b"s": {"kind": "edit", "msg": s_msg},
        b"cn": {"kind": "edit", "msg": an},
        b"cs": {"kind": "edit", "msg": as_},
        b"back": {"kind": "edit", "msg": root},
    })
    c_twins, _ = make_crawler(cfg, state, nav_twins, "@twins", tmp_path)
    assert asyncio.run(c_twins.run()) == "done"
    g_twins = build_graph(state, "@twins")
    assert g_twins["crawl_meta"]["complete"] is True
    assert len(g_twins["nodes"]) == 5
    assert len({(e["from"], e["to"], e["action"]) for e in g_twins["edges"]}) == 8

    # 2) stock: changing stock count + random callback tokens -> stays 3 screens
    class StockNav(FakeNavigator):
        def __init__(self):
            self.stock = 5
            self.menu = FakeMessage(1, "Меню", reply_markup=inline_markup([[("Склад", b"stock")]]))
            super().__init__(self.menu, {})

        async def press_button(self, button, message_id):
            self.presses.append(button.callback_data)
            if button.callback_data == b"stock":
                self.stock -= 1
                tok = f"card_tok_{self.stock}".encode()
                card = FakeMessage(
                    2,
                    f"Товар X\nВ наличии: {self.stock}",
                    reply_markup=inline_markup([[("Обновить", tok), ("Назад", b"back")]]),
                )
                return PressOutcome(kind="edit", message=card)
            if (button.callback_data or b"").startswith(b"card_tok_"):
                return PressOutcome(kind="edit", message=FakeMessage(3, "Подробности позиции", reply_markup=None))
            if button.callback_data == b"back":
                return PressOutcome(kind="edit", message=self.menu)
            return PressOutcome(kind="timeout")

    c_stock, _ = make_crawler(cfg, state, StockNav(), "@stock", tmp_path)
    assert asyncio.run(c_stock.run()) == "done"
    g_stock = build_graph(state, "@stock")
    assert len(g_stock["nodes"]) == 3
    assert g_stock["crawl_meta"]["complete"] is True

    # 3) non-divergent shared submenu -> stays 4 screens (Root, A, B, Help) without splitting Help
    s_root = FakeMessage(1, "Root", reply_markup=inline_markup([[("A", b"a"), ("B", b"b")]]))
    s_a = FakeMessage(2, "Branch A", reply_markup=inline_markup([[("Help", b"h1"), ("Back", b"r")]]))
    s_b = FakeMessage(3, "Branch B", reply_markup=inline_markup([[("Help", b"h2"), ("Back", b"r")]]))
    s_help = FakeMessage(4, "Shared Help", reply_markup=inline_markup([[("FAQ", b"faq"), ("Back", b"r")]]))
    s_faq = FakeMessage(5, "FAQ Body", reply_markup=inline_markup([[("Menu", b"r")]]))
    nav_shared = FakeNavigator(s_root, {
        b"a": {"kind": "edit", "msg": s_a},
        b"b": {"kind": "edit", "msg": s_b},
        b"h1": {"kind": "edit", "msg": s_help},
        b"h2": {"kind": "edit", "msg": s_help},
        b"faq": {"kind": "edit", "msg": s_faq},
        b"r": {"kind": "edit", "msg": s_root},
    })
    c_shared, _ = make_crawler(cfg, state, nav_shared, "@shared", tmp_path)
    assert asyncio.run(c_shared.run()) == "done"
    g_shared = build_graph(state, "@shared")
    assert len(g_shared["nodes"]) == 5  # Root, A, B, Shared Help, FAQ Body (no duplicate Help)
    assert g_shared["crawl_meta"]["complete"] is True


def test_catalog_back_button_optimization_cuts_redundant_actions(cfg, state, tmp_path):
    from tg_flowmap.dast.reports import build_graph

    cfg.max_actions_per_bot = 500
    cfg.max_depth = 8

    cat_rows = [[(f"Cat {c}", f"cat_{c}".encode())] for c in range(8)]
    root_msg = FakeMessage(1, "Catalog Root", reply_markup=inline_markup(cat_rows))
    transitions: dict[bytes, dict] = {}
    for c in range(8):
        prod_rows = [[(f"Prod {c}_{p}", f"prod_{c}_{p}".encode())] for p in range(12)]
        prod_rows.append([("Back", b"back_root")])
        cat_msg = FakeMessage(10 + c, f"Category {c}", reply_markup=inline_markup(prod_rows))
        transitions[f"cat_{c}".encode()] = {"kind": "edit", "msg": cat_msg}
        for p in range(12):
            prod_msg = FakeMessage(
                100 + c * 20 + p,
                f"Product {c} / {p}",
                reply_markup=inline_markup([[("Back", f"back_cat_{c}".encode())]]),
            )
            transitions[f"prod_{c}_{p}".encode()] = {"kind": "edit", "msg": prod_msg}
        transitions[f"back_cat_{c}".encode()] = {"kind": "edit", "msg": cat_msg}
    transitions[b"back_root"] = {"kind": "edit", "msg": root_msg}

    nav = FakeNavigator(root_msg, transitions)
    crawler, _ = make_crawler(cfg, state, nav, "@catalog", tmp_path)
    assert asyncio.run(crawler.run()) == "done"

    graph = build_graph(state, "@catalog")
    assert graph["crawl_meta"]["complete"] is True
    assert len(graph["nodes"]) == 105
    directed_edges = {(e["from"], e["to"], e["action"]) for e in graph["edges"] if e["to"]}
    assert len(directed_edges) == 208
    # Baseline without optimization took 432 actions (431 presses); now well under 280.
    assert crawler.context.actions_count() <= 280


def test_divergent_back_button_return_is_not_marked_explored(cfg, state, tmp_path):
    root_msg = FakeMessage(1, "Root", reply_markup=inline_markup([[("Next", b"next")]]))
    next_msg = FakeMessage(2, "Next", reply_markup=inline_markup([[("Back", b"weird_back")]]))
    other_msg = FakeMessage(3, "Unexpected", reply_markup=None)
    nav = FakeNavigator(root_msg, {
        b"next": {"kind": "edit", "msg": next_msg},
        b"weird_back": {"kind": "edit", "msg": other_msg},
    })
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        await crawler._start_conversation()
        root_sid = crawler.context.current_screen_id
        root_row = state.get_screen(BOT, root_sid)
        next_ref, _, next_rowid = await crawler.observer.observe(
            next_msg, "edit", 1, None, [], "Next", None, create_route=True
        )
        crawler.context.set_position(next_ref.screen_id, next_msg, next_rowid)

        ok = await crawler.recovery._try_back_button_return(root_sid, root_row, [])
        assert ok is False
        back_act = next(a for a in state.actions_for_screen(BOT, next_ref.screen_id) if a["label"] == "Back")
        assert back_act["explored"] == 0

    asyncio.run(scenario())



