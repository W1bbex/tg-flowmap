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
