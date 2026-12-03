import ast
import asyncio
from unittest.mock import AsyncMock, MagicMock
from pathlib import Path
import pytest
from tg_flowmap.sast.evaluator import evaluate_ast_node
from tg_flowmap.dast.crawler import BotCrawler
from tg_flowmap.dast.config import Config
from tg_flowmap.dast.state import State
from tg_flowmap.dast.models import ButtonRef
from tg_flowmap.dast.safety import SafetyFilter
from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter


def test_evaluator_if_exp_condition_handling():
    # True condition -> body
    node_true = ast.parse('"admin" if True else "user"').body[0].value
    assert evaluate_ast_node(node_true, {}, {}) == "admin"

    # False condition -> orelse
    node_false = ast.parse('"admin" if False else "user"').body[0].value
    assert evaluate_ast_node(node_false, {}, {}) == "user"

    # Unresolvable variable condition -> None (does not blindly return body)
    node_unresolved = ast.parse('"admin" if is_admin else "user"').body[0].value
    assert evaluate_ast_node(node_unresolved, {}, {}) is None

    # Both branches identical -> resolves safely
    node_same = ast.parse('"same" if is_admin else "same"').body[0].value
    assert evaluate_ast_node(node_same, {}, {}) == "same"


def test_crawler_cancellation_sets_paused(tmp_path: Path):
    async def _run():
        db_file = tmp_path / "state.db"
        state = State(db_file)
        cfg = Config()
        writer = TimelineWriter(tmp_path / "timeline.jsonl")
        try:
            logger = ActionLogger(state, writer)
            safety = SafetyFilter(cfg)
            nav = MagicMock()
            crawler = BotCrawler(cfg, state, logger, safety, nav, {}, "test_bot", media_dir=tmp_path / "media")

            async def mock_loop():
                await asyncio.sleep(0.01)
                raise asyncio.CancelledError()

            crawler._loop = mock_loop
            crawler._start_conversation = AsyncMock(return_value=True)

            with pytest.raises(asyncio.CancelledError):
                await crawler.run()

            info = state.bot_info("test_bot")
            assert info is not None
            assert info["status"] == "paused"
        finally:
            writer.close()
            state.close()

    asyncio.run(_run())


def test_crawler_fail_closed_on_low_confidence_button(tmp_path: Path):
    async def _run():
        db_file = tmp_path / "state.db"
        state = State(db_file)
        cfg = Config()
        writer = TimelineWriter(tmp_path / "timeline.jsonl")
        try:
            logger = ActionLogger(state, writer)
            safety = SafetyFilter(cfg)
            nav = MagicMock()
            nav.press_button = AsyncMock()
            crawler = BotCrawler(cfg, state, logger, safety, nav, {}, "test_bot", media_dir=tmp_path / "media")

            crawler._current_msg = MagicMock(id=123)
            crawler._current_msg_rowid = 1
            crawler._current_screen_id = "screen_1"

            b = ButtonRef(row=0, col=0, label="Old Button", button_type="callback", callback_data=b"old_data")

            state._exec(
                "INSERT INTO messages (id, bot, chat_id, message_id, event_type, captured_at) VALUES (?, ?, ?, ?, ?, ?)",
                (1, "test_bot", 12345, 123, "new", "2026-01-01T00:00:00Z"),
            )
            state._exec(
                "INSERT INTO buttons (id, bot, screen_id, row, col, label, button_type, callback_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (1, "test_bot", "screen_1", 0, 0, "Old Button", "callback", b"old_data"),
            )
            state._exec(
                "INSERT INTO button_instances (bot, message_rowid, row, col, label, callback_data, action_id, button_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("test_bot", 1, 0, 0, "Different New Button", "new_data", "act_new", "callback"),
            )

            item = {"button": b, "screen_id": "screen_1", "path": [], "depth": 1}
            await crawler._explore(item)

            nav.press_button.assert_not_called()
        finally:
            writer.close()
            state.close()

    asyncio.run(_run())


def test_dast_storage_and_navigation_invariants(tmp_path: Path):
    from tg_flowmap.dast.auth import create_client
    from tg_flowmap.dast.models import CallbackResult, PressOutcome
    from tg_flowmap.dast.navigation_graph import EdgeInfo, NavigationGraph
    from tg_flowmap.dast.route_planner import RoutePlanner
    from tg_flowmap.dast.tl_serial import clean

    # 1. tl_serial DAG reuse & non-finite float
    shared = {"x": 1}
    dag = {"a": shared, "b": shared, "bad_float": float("nan")}
    cleaned_dag = clean(dag)
    assert cleaned_dag["a"] == {"x": 1} and cleaned_dag["b"] == {"x": 1}
    assert cleaned_dag["bad_float"] is None

    # 2. Placeholder auth credentials fail fast
    bad_cfg = Config(root=tmp_path, api_id=12345, api_hash="YOUR_TELEGRAM_API_HASH")
    with pytest.raises(RuntimeError, match="API credentials"):
        asyncio.run(create_client(bad_cfg))

    # 3. Nested Database.transaction + SQLite chunked messages_all (>999 rows) + NULL metrics/progress
    state = State(tmp_path / "bulk.db")
    writer = TimelineWriter(tmp_path / "bulk.jsonl")
    try:
        state.register_bot("@bulk", 10)
        state.upsert_screen("@bulk", "s0", "fp0", 0, "Root")
        with state._db.transaction() as conn:
            conn.execute("INSERT INTO metrics(bot, key, value) VALUES(?, ?, NULL)", ("@bulk", "null_metric"))
            with state._db.transaction():
                state._db.exec("INSERT INTO scan_progress(bot, key, value) VALUES(?, ?, NULL)", ("@bulk", "null_prog"))
        assert state.metric_get("@bulk", "null_metric", 7) == 7
        assert state.metrics_all("@bulk") == {}
        assert state.progress_get("@bulk", "null_prog", "5") == "5"
        assert state.progress_incr("@bulk", "null_prog") == 1

        # Insert 1050 messages to exceed SQLite 999 variable limit on single IN(...)
        with state._db.transaction() as conn:
            for i in range(1050):
                conn.execute(
                    "INSERT INTO messages(bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    ("@bulk", 10, i + 1, 1, "new", "2026-11-29T00:00:00Z", "s0", f"msg {i}"),
                )
        msgs = state.messages_all("@bulk")
        assert len(msgs) == 1050

        # 4. RoutePlanner filters stale routes and picks shortest depth + propagates route_id
        state.upsert_route("@bulk", "r_stale", "rfp1", None, "s1", [{"screen_id": "s1", "action": "stale"}], 1)
        state.mark_route_stale("@bulk", "r_stale")
        state.upsert_route("@bulk", "r_short", "rfp2", None, "s1", [{"screen_id": "s1", "action": "short"}], 1)
        state.upsert_route("@bulk", "r_deep", "rfp3", None, "s1", [{"screen_id": "s1", "action": "s1"}, {"screen_id": "s1", "action": "s1"}], 2)
        planner = RoutePlanner("@bulk", NavigationGraph("@bulk", state), frontier_strategy="bfs")
        plan = planner.plan_next_step(
            current_screen_id=None,
            unexplored_actions_by_screen={"s1": [{"action_id": "act_x"}]},
            known_routes=state.routes_all("@bulk"),
        )
        assert plan.plan_type == "recovery_start"
        assert plan.recovery_route_id == "r_short"
        assert len(plan.recovery_path_steps) == 1

        # 5. insert_button_instances preserves existing action_id and avoids double emoji_occurrences
        b1 = ButtonRef(row=0, col=0, label="Menu", button_type="callback", callback_data=b"m", custom_emoji_id="999001", message_id=1)
        state.insert_button_instances("@bulk", "s0", 1, [b1])
        first_aid = b1.button_fp
        state.insert_buttons("@bulk", "s0", 1, [b1], [first_aid])
        assert len(state.emoji_occurrences_all("@bulk")) == 1

        b2 = ButtonRef(row=0, col=0, label="Menu", button_type="callback", callback_data=b"m2", url="https://changed.example", message_id=2)
        state.insert_button_instances("@bulk", "s0", 2, [b2])
        assert b2.button_fp == first_aid
        assert len(state.actions_all("@bulk")) == 1
        assert state.callbacks_all("@bulk") == []
        state.add_callback("@bulk", b1.db_id, first_aid, CallbackResult(message="hi"))
        assert len(state.callbacks_all("@bulk")) == 1

        # 6. Recovery refuses stale historical cand & answer_only in execute_local_path does NOT teleport position
        async def _check_recovery_and_local_path():
            cfg = Config()
            nav = MagicMock()
            nav.press_button = AsyncMock(return_value=PressOutcome(kind="answer_only", message=None))
            crawler = BotCrawler(cfg, state, ActionLogger(state, writer), SafetyFilter(cfg), nav, {}, "@bulk")
            msg = MagicMock(id=1, raw_text="Root", message="Root")
            crawler._set_position("s0", msg, 1)

            # Empty cur_instances must yield None instead of stale button from DB history
            assert crawler.recovery._select_replay_button({"action": "Menu", "label": "Menu"}, []) is None

            edge = EdgeInfo(source_screen_id="s0", action_id=first_aid, destination_screen_id="s1")
            ok = await crawler._execute_local_path([edge])
            assert ok is False
            assert crawler._current_screen_id == "s0"

        asyncio.run(_check_recovery_and_local_path())
    finally:
        writer.close()
        state.close()


def test_safety_filter_blocks_inflected_danger_words_and_preserves_word_boundaries():
    cfg = Config()
    sf = SafetyFilter(cfg)

    for label in (
        "Оплатите заказ",
        "Купите доступ",
        "Подтвердите",
        "Удалите",
        "Вывести средства",
        "Перевести",
        "Confirmed",
        "Withdraw",
    ):
        ok, reason = sf.button_verdict(label, "callback", "Обычный экран")
        assert ok is False, f"Expected {label!r} to be blocked"
        assert reason and reason.startswith("danger_word:")

    for safe_label in ("Urban", "Preset"):
        ok, reason = sf.button_verdict(safe_label, "callback", "Обычный экран")
        assert ok is True, f"Expected {safe_label!r} to remain allowed, got {reason}"


def test_safety_filter_blocks_destructive_emoji_on_nonsensitive_screen():
    sf = SafetyFilter(Config())
    for emoji in ("🗑", "🗑️", "❌", "🚫"):
        ok, reason = sf.button_verdict(emoji, "callback", "Главное меню")
        assert ok is False
        assert reason == "destructive_emoji_button"


def test_explore_and_recovery_respect_live_safety_filter(tmp_path: Path):
    from tg_flowmap.dast.navigator import PressOutcome

    db_file = tmp_path / "live_safety.db"
    state = State(db_file)
    writer = TimelineWriter(tmp_path / "live_safety.jsonl")
    try:
        state.upsert_screen("@live", "s0", "fp0", 0, "Главное меню")
        btn = ButtonRef(
            row=0,
            col=0,
            label="Удалить профиль",
            button_type="callback",
            callback_data=b"del_profile",
            blocked_reason=None,
            message_id=1,
        )
        with state._db.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("@live", 1, 1, 1, "new", "t", "s0", "Главное меню"),
            )
            msg_rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        state.insert_button_instances("@live", "s0", msg_rowid, [btn])
        aid = btn.button_fp
        state.insert_buttons("@live", "s0", msg_rowid, [btn], [aid])

        nav = MagicMock()
        nav.press_button = AsyncMock(return_value=PressOutcome(kind="edit", message=None))
        cfg = Config(max_depth=4)
        crawler = BotCrawler(cfg, state, ActionLogger(state, writer), SafetyFilter(cfg), nav, {}, "@live")
        msg = MagicMock(id=1, raw_text="Главное меню", message="Главное меню")
        crawler._set_position("s0", msg, msg_rowid)

        async def _run():
            await crawler.action_runner.explore({"screen_id": "s0", "path": [], "depth": 0, "route_id": None})
            assert nav.press_button.await_count == 0

            step = {
                "screen_id": "s1",
                "action": "Удалить профиль",
                "label": "Удалить профиль",
                "button_type": "callback",
                "button_fp": btn.button_fp,
                "row": 0,
                "col": 0,
            }
            act_log_id = await crawler.logger.start_action("@live", "replay", {})
            ok = await crawler.recovery._replay_step(0, step, [step], None, act_log_id)
            assert ok is False
            assert nav.press_button.await_count == 0

        asyncio.run(_run())
    finally:
        writer.close()
        state.close()


def test_record_press_does_not_mark_timeout_as_explored(tmp_path: Path):
    from tg_flowmap.dast.navigator import PressOutcome

    db_file = tmp_path / "record_press.db"
    state = State(db_file)
    writer = TimelineWriter(tmp_path / "record_press.jsonl")
    try:
        state.upsert_screen("@rp", "s0", "fp0", 0, "Root")
        btn = ButtonRef(row=0, col=0, label="Open", button_type="callback", callback_data=b"open", message_id=1)
        with state._db.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("@rp", 1, 1, 1, "new", "t", "s0", "Root"),
            )
            msg_rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        state.insert_button_instances("@rp", "s0", msg_rowid, [btn])
        aid = btn.button_fp
        state.insert_buttons("@rp", "s0", msg_rowid, [btn], [aid])
        btn.db_id = state.button_db_id("@rp", "s0", 0, 0)

        crawler = BotCrawler(Config(), state, ActionLogger(state, writer), SafetyFilter(Config()), MagicMock(), {}, "@rp")
        crawler._set_position("s0", MagicMock(id=1, raw_text="Root", message="Root"), msg_rowid)
        item = {"screen_id": "s0", "path": [], "depth": 0, "route_id": None}

        async def _run():
            await crawler.action_runner.record_press(btn, item, PressOutcome(kind="timeout", message=None), depth=0)
            acts = state.actions_all("@rp")
            assert acts[aid]["explored"] == 0

            await crawler.action_runner.record_press(btn, item, PressOutcome(kind="answer_only", message=None), depth=0)
            acts2 = state.actions_all("@rp")
            assert acts2[aid]["explored"] == 1

        asyncio.run(_run())
    finally:
        writer.close()
        state.close()


def test_comparison_deduplicates_root_sections_per_bot():
    from tg_flowmap.dast.comparison import build_comparison_md

    stats = [
        {
            "bot": "@shop",
            "screens": 3,
            "buttons": 5,
            "blocked_buttons": 0,
            "product_screens": 1,
            "photo_product_screens": 0,
            "max_depth": 2,
            "timeouts_errors": 0,
            "transitions": 2,
            "metrics": {},
            "root_sections": ["Каталог 1", "Каталог 2"],
            "result_counts": {"edit": 1, "new": 1},
            "price_examples": [],
            "no_stock_hits": 0,
            "blocked_reasons": {},
            "checkout_zone_screens": [],
        }
    ]
    md = build_comparison_md(stats)
    assert "**Каталог/товары** — у 1 из 1 ботов" in md
    assert "у 2 из 1 ботов" not in md


def test_upsert_screen_updates_depth_min_to_shorter_depth(tmp_path: Path):
    state = State(tmp_path / "depth.db")
    try:
        _, created = state.upsert_screen("@bot", "s1", "fp_same", 4, "Catalog")
        assert created is True
        assert state.get_screen("@bot", "s1")["depth_min"] == 4

        _, created2 = state.upsert_screen("@bot", "s1_dup", "fp_same", 1, "Catalog")
        assert created2 is False
        assert state.get_screen("@bot", "s1")["depth_min"] == 1

        state.upsert_screen("@bot", "s1_dup2", "fp_same", 3, "Catalog")
        assert state.get_screen("@bot", "s1")["depth_min"] == 1
    finally:
        state.close()


def test_format_bot_report_escapes_triple_backticks_in_tree():
    from tg_flowmap.dast.report_formatters import format_report_markdown

    md = format_report_markdown(
        bot="@tree",
        screens=[
            {"id": 1, "screen_id": "s0", "depth_min": 0, "requires_input": False},
            {"id": 2, "screen_id": "s1", "depth_min": 1, "requires_input": False},
        ],
        transitions=[
            {
                "from_screen": "s0",
                "to_screen": "s1",
                "action": "code ```block```",
                "action_type": "callback",
                "result_type": "edit",
            }
        ],
        routes=[],
        buttons=[],
        texts={"s0": "Root", "s1": "Next"},
        metrics={},
        actions_total=1,
        starts_total=1,
        premium_by_screen={},
        versions_by_screen={},
        media_by_screen={},
        price_re=Config().compiled_price(),
    )
    assert "````" in md


def test_db_busy_timeout_matches_connection_timeout(tmp_path: Path):
    from tg_flowmap.dast.storage.db import Database

    db = Database(tmp_path / "pragmas.db")
    try:
        busy = db.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert busy == 10000
    finally:
        db.close()


def test_latest_messages_details_map_matches_screen_texts_map_ordering(tmp_path: Path):
    from tg_flowmap.dast.reports import build_graph

    state = State(tmp_path / "latest_order.db")
    try:
        state.register_bot("@order_bot")
        state.upsert_screen("@order_bot", "s1", "fp_s1", 0, "hello")
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
            "VALUES (1, '@order_bot', 100, 20, 1, 'new', '2026-01-01T00:00:00Z', 's1', 'Older capture higher msg_id')"
        )
        state._exec(
            "INSERT INTO entities (message_rowid, type, offset, length) VALUES (1, 'url', 0, 5)"
        )
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
            "VALUES (2, '@order_bot', 100, 10, 1, 'new', '2026-01-01T00:00:05Z', 's1', 'Latest capture lower msg_id')"
        )
        state._exec(
            "INSERT INTO entities (message_rowid, type, offset, length) VALUES (2, 'bold', 0, 6)"
        )

        texts = state.screen_texts_map("@order_bot")
        details = state.latest_messages_details_map("@order_bot")
        assert texts["s1"] == "Latest capture lower msg_id"
        assert details["s1"]["raw_text"] == "Latest capture lower msg_id"
        assert [e["type"] for e in details["s1"]["entities"]] == ["bold"]

        graph = build_graph(state, "@order_bot")
        node = graph["nodes"][0]
        assert node["text"] == "Latest capture lower msg_id"
        assert [e["type"] for e in node["entities"]] == ["bold"]
    finally:
        state.close()


def test_press_reply_keyboard_false_skips_reply_buttons_without_burning_budget(tmp_path: Path):
    from conftest import FakeMessage, FakeNavigator, make_crawler
    from telethon.tl.types import KeyboardButton, KeyboardButtonRow, ReplyKeyboardMarkup

    cfg = Config(root=tmp_path, press_reply_keyboard=False, wait_response_timeout=0.05, wait_stabilization=0.01)
    state = State(tmp_path / "reply_skip.db")
    try:
        menu = FakeMessage(
            1,
            "Menu",
            reply_markup=ReplyKeyboardMarkup(rows=[KeyboardButtonRow(buttons=[KeyboardButton(text="ReplyGo")])]),
        )
        nav = FakeNavigator(menu, {})
        crawler, _ = make_crawler(cfg, state, nav, "@reply_bot", tmp_path)
        status = asyncio.run(crawler.run())
        assert status == "done"
        assert nav.presses == []
        assert state.errors_list("@reply_bot") == []
        assert state.unexplored_actions_all("@reply_bot", include_reply=False) == {}
    finally:
        state.close()


def test_stale_route_does_not_poison_screen_with_active_route(tmp_path: Path):
    state = State(tmp_path / "stale_routes.db")
    try:
        state.register_bot("@r_bot")
        state.upsert_screen("@r_bot", "s1", "fp1", 1, "Screen 1")
        btn = ButtonRef(row=0, col=0, label="Go", button_type="callback", callback_data=b"go", message_id=1)
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, event_type, captured_at, screen_id) "
            "VALUES (1, '@r_bot', 1, 1, 'new', '2026-01-01T00:00:00Z', 's1')"
        )
        state.insert_button_instances("@r_bot", "s1", 1, [btn])
        state.upsert_route("@r_bot", "r_stale", "rfp1", None, "s1", [], 1)
        state.mark_route_stale("@r_bot", "r_stale")
        state.upsert_route("@r_bot", "r_active", "rfp2", None, "s1", [], 1)

        assert "s1" in state.unexplored_actions_all("@r_bot")

        state.mark_route_stale("@r_bot", "r_active")
        assert "s1" not in state.unexplored_actions_all("@r_bot")
    finally:
        state.close()


def test_set_bot_status_running_clears_finished_at_index_and_emoji_dedup(tmp_path: Path):
    state = State(tmp_path / "status_emoji.db")
    try:
        state.register_bot("@st_bot")
        state.set_bot_status("@st_bot", "done")
        assert state.bot_info("@st_bot")["finished_at"] is not None

        state.set_bot_status("@st_bot", "running")
        assert state.bot_info("@st_bot")["finished_at"] is None

        idx = state._query_one(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_messages_bot_screen'"
        )
        assert idx is not None

        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, event_type, captured_at, screen_id) "
            "VALUES (1, '@st_bot', 1, 10, 'new', '2026-01-01T00:00:00Z', 's_emo')"
        )
        btn = ButtonRef(row=0, col=0, label="VIP", button_type="callback", callback_data=b"v", custom_emoji_id="777001", message_id=10)
        state.insert_button_instances("@st_bot", "s_emo", 1, [btn])
        state.insert_button_instances("@st_bot", "s_emo", 1, [btn])

        assert len(state.emoji_occurrences_all("@st_bot")) == 1
        assert "777001" in state.screen_premium_emojis("@st_bot")["s_emo"]
    finally:
        state.close()


def test_map_payload_omits_bloated_messages_and_comparison_zero_edit(tmp_path: Path):
    from tg_flowmap.dast.comparison import build_comparison_md
    from tg_flowmap.dast.map_render import build_map_payload

    state = State(tmp_path / "map_zero.db")
    try:
        state.register_bot("@m_bot")
        state.upsert_screen("@m_bot", "s0", "fp0", 0, "Root")
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, event_type, captured_at, screen_id, raw_text) "
            "VALUES (1, '@m_bot', 1, 1, 'new', '2026-01-01T00:00:00Z', 's0', 'Root full text')"
        )
        nodes, _ = build_map_payload(state, "@m_bot")
        assert len(nodes) == 1
        assert nodes[0]["messages_count"] == 1
        assert "messages" not in nodes[0]
    finally:
        state.close()

    md = build_comparison_md([
        {
            "bot": "@zero_bot",
            "screens": 1,
            "buttons": 0,
            "blocked_buttons": 0,
            "routes": 1,
            "dead_ends": 0,
            "missing_back": 0,
            "product_screens": 0,
            "photo_product_screens": 0,
            "max_depth": 0,
            "timeouts_errors": 0,
            "transitions": 0,
            "metrics": {},
            "root_sections": [],
            "result_counts": {"edit": 0, "new": 0},
            "price_examples": [],
            "no_stock_hits": 0,
            "blocked_reasons": {},
            "checkout_zone_screens": [],
        }
    ])
    assert "переключение экранов через `edit_message`" not in md


def test_exhausted_and_max_restarts_return_non_done_statuses(tmp_path: Path):
    from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler

    state = State(tmp_path / "limits.db")
    try:
        cfg_restarts = Config(root=tmp_path, max_restarts_per_bot=0, wait_response_timeout=0.05, wait_stabilization=0.01)
        menu = FakeMessage(1, "Menu", reply_markup=inline_markup([[("Sub", b"sub")]]))
        sub = FakeMessage(2, "Sub", reply_markup=inline_markup([[("Leaf", b"leaf")]]))
        nav = FakeNavigator(menu, {b"sub": {"kind": "new", "msg": sub}})
        crawler, _ = make_crawler(cfg_restarts, state, nav, "@rst_bot", tmp_path)

        state.upsert_screen("@rst_bot", "s_sub", "fp_sub", 1, "Sub")
        state.push_frontier("@rst_bot", "r0", "s_sub", [{"screen_id": "s_sub", "action": "Go"}], 1)
        crawler._set_position("s_else", menu, 1)
        assert asyncio.run(crawler.run(resume=True)) == "limit_reached"

        cfg_exhausted = Config(
            root=tmp_path,
            frontier_strategy="graph_only",
            wait_response_timeout=0.05,
            wait_stabilization=0.01,
        )
        nav2 = FakeNavigator(FakeMessage(1, "Root", reply_markup=None), {})
        crawler2, _ = make_crawler(cfg_exhausted, state, nav2, "@exh_bot", tmp_path)
        state.upsert_screen("@exh_bot", "s_unreach", "fp_unreach", 1, "Unreachable")
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, event_type, captured_at, screen_id) "
            "VALUES (99, '@exh_bot', 1, 99, 'new', '2026-01-01T00:00:00Z', 's_unreach')"
        )
        btn = ButtonRef(row=0, col=0, label="Act", button_type="callback", callback_data=b"act", message_id=99)
        state.insert_button_instances("@exh_bot", "s_unreach", 99, [btn])
        assert asyncio.run(crawler2.run()) == "paused"
    finally:
        state.close()


def test_maybe_answer_input_and_mid_screen_reposition_failure(tmp_path: Path):
    from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler

    state = State(tmp_path / "reposition.db")
    try:
        cfg = Config(root=tmp_path, wait_response_timeout=0.05, wait_stabilization=0.01)
        ask_msg = FakeMessage(
            1,
            "Введите код:",
            reply_markup=inline_markup([[("Away", b"away")]]),
        )
        other_msg = FakeMessage(2, "Other screen", reply_markup=inline_markup([[("Stay", b"stay")]]))
        nav = FakeNavigator(ask_msg, {b"away": {"kind": "new", "msg": other_msg}})
        nav.text_msg = FakeMessage(3, "Answered", reply_markup=None)
        manual = {"@inp_bot": {"screens": [{"match": "Введите код:", "match_type": "exact", "answer": "SECRET"}]}}
        crawler, _ = make_crawler(cfg, state, nav, "@inp_bot", tmp_path)
        crawler.manual_answers = manual

        async def _check_input_guard():
            ref, _, rowid = await crawler._observe(ask_msg, "new", 0, None, [], "/start", None, create_route=True)
            crawler._set_position(ref.screen_id, ask_msg, rowid)
            crawler.recovery.return_to_screen = AsyncMock(return_value=False)
            item = state.pop_frontier("@inp_bot")
            ok = await crawler._explore(item)
            assert ok is True
            assert getattr(nav, "sent_texts", []) == []

        asyncio.run(_check_input_guard())

        msg_two = FakeMessage(
            10,
            "Two buttons",
            reply_markup=inline_markup([[("First", b"first"), ("Second", b"second")]]),
        )
        nav2 = FakeNavigator(msg_two, {b"first": {"kind": "new", "msg": other_msg}})
        crawler2, _ = make_crawler(cfg, state, nav2, "@mid_bot", tmp_path)

        async def _check_mid_fail():
            ref, _, rowid = await crawler2._observe(msg_two, "new", 0, None, [], "/start", None, create_route=True)
            crawler2._set_position(ref.screen_id, msg_two, rowid)
            crawler2.recovery.return_to_screen = AsyncMock(return_value=False)
            item = state.pop_frontier("@mid_bot")
            visits = {}
            failed = set()
            await crawler2._handle_frontier_item(item, visits, failed)
            assert ref.screen_id in failed
            row = state._query_one("SELECT status FROM frontier WHERE id=?", (item["id"],))
            assert row["status"] == "skipped"

        asyncio.run(_check_mid_fail())
    finally:
        state.close()


def test_action_budget_enforced_before_local_path_and_direct_action(tmp_path: Path):
    """Проверка бюджета до внешнего клика в execute_local_path и execute_direct_action."""
    from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler
    from tg_flowmap.dast.crawler_helpers import AbortScan
    from tg_flowmap.dast.navigation_graph import EdgeInfo

    db_file = tmp_path / "budget_precheck.db"
    state = State(db_file)
    try:
        cfg = Config(root=tmp_path, max_actions_per_bot=1, wait_response_timeout=0.05, wait_stabilization=0.01)
        s0_msg = FakeMessage(1, "Screen 0", reply_markup=inline_markup([[("Step1", b"step1")]]))
        s1_msg = FakeMessage(2, "Screen 1", reply_markup=inline_markup([[("Step2", b"step2")]]))
        s2_msg = FakeMessage(3, "Screen 2", reply_markup=inline_markup([[("Leaf", b"leaf")]]))
        nav = FakeNavigator(
            s0_msg,
            {
                b"step1": {"kind": "edit", "msg": s1_msg},
                b"step2": {"kind": "edit", "msg": s2_msg},
                b"leaf": {"kind": "answer_only", "text": "ok"},
            },
        )
        crawler, _ = make_crawler(cfg, state, nav, "@budget_bot", tmp_path)

        async def _scenario():
            r0, _, rowid0 = await crawler._observe(s0_msg, "new", 0, None, [], "/start", None, create_route=True)
            r1, _, _ = await crawler._observe(s1_msg, "edit", 1, None, [], "Step1", None, create_route=False)
            r2, _, _ = await crawler._observe(s2_msg, "edit", 2, None, [], "Step2", None, create_route=False)
            crawler._set_position(r0.screen_id, s0_msg, rowid0)

            act1 = state.actions_for_screen("@budget_bot", r0.screen_id)[0]
            act2 = state.actions_for_screen("@budget_bot", r1.screen_id)[0]
            edge1 = EdgeInfo(source_screen_id=r0.screen_id, action_id=act1["action_id"], destination_screen_id=r1.screen_id)
            edge2 = EdgeInfo(source_screen_id=r1.screen_id, action_id=act2["action_id"], destination_screen_id=r2.screen_id)

            with pytest.raises(AbortScan, match="max_actions_per_bot reached"):
                await crawler._execute_local_path([edge1, edge2])
            assert nav.presses == [b"step1"]

            act3 = state.actions_for_screen("@budget_bot", r2.screen_id)[0]
            with pytest.raises(AbortScan, match="max_actions_per_bot reached"):
                await crawler._execute_direct_action(r2.screen_id, act3["action_id"])
            assert nav.presses == [b"step1"]

        asyncio.run(_scenario())
    finally:
        state.close()


def test_crawler_keyboard_interrupt_sets_paused(tmp_path: Path):
    """KeyboardInterrupt в BotCrawler.run() переводит бота в paused/interrupted."""
    from conftest import FakeMessage, FakeNavigator, make_crawler

    db_file = tmp_path / "kbd_interrupt.db"
    state = State(db_file)
    try:
        cfg = Config(root=tmp_path, max_actions_per_bot=5, wait_response_timeout=0.05, wait_stabilization=0.01)
        nav = FakeNavigator(FakeMessage(1, "Root"), {})
        crawler, _ = make_crawler(cfg, state, nav, "@kbd_bot", tmp_path)

        async def _raise_kbd():
            raise KeyboardInterrupt

        crawler._loop = _raise_kbd
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(crawler.run())

        assert crawler.stopped is True
        info = state.bot_info("@kbd_bot")
        assert info is not None
        assert info["status"] == "paused"
        assert info["error"] == "interrupted"
    finally:
        state.close()


def test_dast_hot_coroutines_offload_state_calls_to_thread(tmp_path: Path):
    """Горячие DAST-корутины не вызывают методы State на потоке event loop."""
    import threading
    from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler

    db_file = tmp_path / "thread_offload.db"
    state = State(db_file)
    try:
        cfg = Config(root=tmp_path, max_actions_per_bot=10, wait_response_timeout=0.05, wait_stabilization=0.01)
        s0_msg = FakeMessage(1, "Root", reply_markup=inline_markup([[("Go", b"go")]]))
        s1_msg = FakeMessage(2, "Sub", reply_markup=inline_markup([[("Leaf", b"leaf")], [("Back", b"back")]]))
        nav = FakeNavigator(
            s0_msg,
            {
                b"go": {"kind": "edit", "msg": s1_msg},
                b"leaf": {"kind": "answer_only", "text": "ok"},
                b"back": {"kind": "edit", "msg": s0_msg},
            },
        )
        crawler, _ = make_crawler(cfg, state, nav, "@thread_bot", tmp_path)

        call_threads: list[tuple[str, int]] = []
        tracked = (
            "set_bot_status",
            "requeue_running_frontier",
            "unexplored_actions_all",
            "mark_action_explored",
            "timeline_create",
            "timeline_update",
            "progress_incr",
            "pop_frontier",
            "finish_frontier",
            "upsert_graph_edge",
        )
        for name in tracked:
            orig = getattr(state, name)

            def _make_wrapper(method_name: str, fn):
                def _wrapped(*args, **kwargs):
                    call_threads.append((method_name, threading.get_ident()))
                    return fn(*args, **kwargs)

                return _wrapped

            setattr(state, name, _make_wrapper(name, orig))

        async def _scenario():
            loop_tid = threading.get_ident()
            await crawler.run()
            return loop_tid

        loop_tid = asyncio.run(_scenario())
        assert call_threads
        on_loop = [(name, tid) for name, tid in call_threads if tid == loop_tid]
        assert on_loop == [], f"Sync State calls ran on event loop thread: {on_loop}"
    finally:
        state.close()

