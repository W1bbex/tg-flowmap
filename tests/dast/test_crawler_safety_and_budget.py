import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from tg_flowmap.dast.config import Config
from tg_flowmap.dast.crawler import BotCrawler
from tg_flowmap.dast.models import ButtonRef
from tg_flowmap.dast.safety import SafetyFilter
from tg_flowmap.dast.state import State
from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter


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

            crawler.context.current_msg = MagicMock(id=123)
            crawler.context.current_msg_rowid = 1
            crawler.context.current_screen_id = "screen_1"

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
            await crawler.action_runner.explore(item)

            nav.press_button.assert_not_called()
        finally:
            writer.close()
            state.close()

    asyncio.run(_run())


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
        crawler.context.set_position("s0", msg, msg_rowid)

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
            act_log_id = await crawler.context.logger.start_action("@live", "replay", {})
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
        crawler.context.set_position("s0", MagicMock(id=1, raw_text="Root", message="Root"), msg_rowid)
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
        crawler.context.set_position("s_else", menu, 1)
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
        cfg = Config(root=tmp_path, allow_manual_answers=True, wait_response_timeout=0.05, wait_stabilization=0.01)
        ask_msg = FakeMessage(
            1,
            "Введите код:",
            reply_markup=inline_markup([[("Отмена", b"away")]]),
        )
        other_msg = FakeMessage(2, "Other screen", reply_markup=inline_markup([[("Stay", b"stay")]]))
        nav = FakeNavigator(ask_msg, {b"away": {"kind": "new", "msg": other_msg}})
        nav.text_msg = FakeMessage(3, "Answered", reply_markup=None)
        manual = {"@inp_bot": {"screens": [{"match": "Введите код:", "match_type": "exact", "answer": "SECRET"}]}}
        crawler, _ = make_crawler(cfg, state, nav, "@inp_bot", tmp_path)
        crawler.context.manual_answers = manual

        async def _check_input_guard():
            ref, _, rowid = await crawler.observer.observe(ask_msg, "new", 0, None, [], "/start", None, create_route=True)
            assert ref.requires_input is True
            crawler.context.set_position(ref.screen_id, ask_msg, rowid)
            crawler.recovery.return_to_screen = AsyncMock(return_value=False)
            item = state.pop_frontier("@inp_bot")
            ok = await crawler.action_runner.explore(item)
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
            ref, _, rowid = await crawler2.observer.observe(msg_two, "new", 0, None, [], "/start", None, create_route=True)
            crawler2.context.set_position(ref.screen_id, msg_two, rowid)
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
            r0, _, rowid0 = await crawler.observer.observe(s0_msg, "new", 0, None, [], "/start", None, create_route=True)
            r1, _, _ = await crawler.observer.observe(s1_msg, "edit", 1, None, [], "Step1", None, create_route=False)
            r2, _, _ = await crawler.observer.observe(s2_msg, "edit", 2, None, [], "Step2", None, create_route=False)
            crawler.context.set_position(r0.screen_id, s0_msg, rowid0)

            act1 = state.actions_for_screen("@budget_bot", r0.screen_id)[0]
            act2 = state.actions_for_screen("@budget_bot", r1.screen_id)[0]
            edge1 = EdgeInfo(source_screen_id=r0.screen_id, action_id=act1["action_id"], destination_screen_id=r1.screen_id)
            edge2 = EdgeInfo(source_screen_id=r1.screen_id, action_id=act2["action_id"], destination_screen_id=r2.screen_id)

            with pytest.raises(AbortScan, match="max_actions_per_bot reached"):
                await crawler.action_runner.execute_local_path([edge1, edge2])
            assert nav.presses == [b"step1"]

            act3 = state.actions_for_screen("@budget_bot", r2.screen_id)[0]
            with pytest.raises(AbortScan, match="max_actions_per_bot reached"):
                await crawler.action_runner.execute_direct_action(r2.screen_id, act3["action_id"])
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

        assert crawler.context.stopped is True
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


def test_crawler_stops_on_input_screen_with_buttons_and_blocks_price_actions(tmp_path: Path):
    from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler

    state = State(tmp_path / "safety_e2e.db")
    try:
        cfg = Config(root=tmp_path, allow_manual_answers=True, wait_response_timeout=0.05, wait_stabilization=0.01)
        menu = FakeMessage(1, "Меню", reply_markup=inline_markup([[("Ввод", b"to_inp"), ("Тариф", b"to_price")]]))
        ask_msg = FakeMessage(
            2,
            "Введите ваш email для продолжения",
            reply_markup=inline_markup([[("Пропустить", b"skip"), ("Каталог", b"cat"), ("Назад", b"back_in")]]),
        )
        price_msg = FakeMessage(
            3,
            "Тариф Pro — 990 ₽",
            reply_markup=inline_markup([[("Активировать", b"act_pro"), ("Назад", b"back_pro")]]),
        )
        nav = FakeNavigator(
            menu,
            {
                b"to_inp": {"kind": "edit", "msg": ask_msg},
                b"back_in": {"kind": "edit", "msg": menu},
                b"to_price": {"kind": "edit", "msg": price_msg},
                b"back_pro": {"kind": "edit", "msg": menu},
            },
        )
        crawler, _ = make_crawler(cfg, state, nav, "@guard_bot", tmp_path)
        status = asyncio.run(crawler.run())
        assert status == "done"
        assert b"skip" not in nav.presses
        assert b"cat" not in nav.presses
        assert b"act_pro" not in nav.presses
        inp_screens = [s for s in state.screens_all("@guard_bot") if "email" in s["text_norm"]]
        assert inp_screens and inp_screens[0]["requires_input"] == 1
    finally:
        state.close()

    strict_state = State(tmp_path / "strict_e2e.db")
    try:
        strict_cfg = Config(
            root=tmp_path,
            strict_allowlist=True,
            allowed_button_labels=["Открыть"],
            wait_response_timeout=0.05,
            wait_stabilization=0.01,
        )
        root_msg = FakeMessage(
            1,
            "Главная",
            reply_markup=inline_markup([[("Открыть", b"open_ok"), ("Mystery", b"mystery")]]),
        )
        sub_msg = FakeMessage(2, "Раздел", reply_markup=inline_markup([[("Назад", b"back_s")]]))
        strict_nav = FakeNavigator(
            root_msg,
            {
                b"open_ok": {"kind": "edit", "msg": sub_msg},
                b"back_s": {"kind": "edit", "msg": root_msg},
            },
        )
        strict_crawler, _ = make_crawler(strict_cfg, strict_state, strict_nav, "@strict_bot", tmp_path)
        strict_status = asyncio.run(strict_crawler.run())
        assert strict_status == "done"
        assert b"open_ok" in strict_nav.presses
        assert b"mystery" not in strict_nav.presses
    finally:
        strict_state.close()


def test_live_safety_uses_raw_text_with_price_and_force_reply_not_text_norm(tmp_path: Path):
    from conftest import FakeMessage, FakeNavigator, make_crawler
    from telethon.tl.types import ReplyKeyboardForceReply

    from tg_flowmap.dast.navigator import PressOutcome

    state = State(tmp_path / "live_raw.db")
    try:
        cfg = Config(root=tmp_path, wait_response_timeout=0.05, wait_stabilization=0.01)
        nav = FakeNavigator(FakeMessage(1, "Root"), {})
        nav.press_button = AsyncMock(return_value=PressOutcome(kind="edit", message=None))
        crawler, _ = make_crawler(cfg, state, nav, "@raw_bot", tmp_path)

        # DB text_norm had prices stripped, while live message raw_text still has the price.
        state.upsert_screen("@raw_bot", "s_price", "fp_price", 0, "тариф pro")
        price_msg = FakeMessage(10, "Тариф Pro — 990 ₽")
        btn = ButtonRef(
            row=0,
            col=0,
            label="Активировать",
            button_type="callback",
            callback_data=b"act_pro",
            blocked_reason=None,
            message_id=10,
        )
        with state._db.transaction() as conn:
            conn.execute(
                "INSERT INTO messages(bot, chat_id, message_id, version, event_type, captured_at, screen_id, raw_text) "
                "VALUES(?,?,?,?,?,?,?,?)",
                ("@raw_bot", 1, 10, 1, "new", "t", "s_price", "Тариф Pro — 990 ₽"),
            )
            msg_rowid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        state.insert_button_instances("@raw_bot", "s_price", msg_rowid, [btn])
        state.insert_buttons("@raw_bot", "s_price", msg_rowid, [btn], [btn.button_fp])

        crawler.context.set_position("s_price", price_msg, msg_rowid)

        async def _check():
            await crawler.action_runner.explore({"screen_id": "s_price", "path": [], "depth": 0, "route_id": None})
            assert nav.press_button.await_count == 0

            step = {
                "screen_id": "s_next",
                "action": "Активировать",
                "label": "Активировать",
                "button_type": "callback",
                "button_fp": btn.button_fp,
                "row": 0,
                "col": 0,
            }
            replay_btn, reason = crawler.recovery._prepare_replay_step_button(step)
            assert replay_btn is None
            assert reason and "price_screen_unknown_action" in reason

            crawler.context.alt_entry_routes = [{
                "from_screen": "s_price",
                "action_id": btn.button_fp,
                "label": "Активировать",
                "parent_route_id": None,
                "parent_path": [],
            }]
            out, entered_btn = await crawler.alt_prober.enter_branch(crawler.context.alt_entry_routes[0])
            assert out is None and entered_btn is None

            # Neutral text + ReplyKeyboardForceReply must also block via live safety.
            force_msg = FakeMessage(11, "Нейтральный экран", reply_markup=ReplyKeyboardForceReply(single_use=True))
            crawler.context.set_position("s_price", force_msg, msg_rowid)
            replay_btn2, reason2 = crawler.recovery._prepare_replay_step_button(step)
            assert replay_btn2 is None
            assert reason2 and "input_required_screen" in reason2

        asyncio.run(_check())
    finally:
        state.close()


def test_manual_answers_blocked_by_default_without_opt_in(tmp_path: Path):
    from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler

    state = State(tmp_path / "manual_optin.db")
    try:
        cfg = Config(root=tmp_path, wait_response_timeout=0.05, wait_stabilization=0.01)
        assert cfg.allow_manual_answers is False
        menu = FakeMessage(1, "Menu", reply_markup=inline_markup([[("Ask", b"ask")]]))
        ask = FakeMessage(2, "Введите код:", reply_markup=None)
        nav = FakeNavigator(menu, {b"ask": {"kind": "edit", "msg": ask}})
        nav.text_msg = FakeMessage(3, "After", reply_markup=None)
        crawler, _ = make_crawler(cfg, state, nav, "@optin_bot", tmp_path)
        crawler.context.manual_answers = {
            "@optin_bot": {"screens": [{"match": "Введите код:", "match_type": "exact", "answer": "SECRET"}]}
        }
        status = asyncio.run(crawler.run())
        assert status == "done"
        assert getattr(nav, "sent_texts", []) == []
    finally:
        state.close()


def test_back_word_detection_in_observer_and_alt_probe_uses_word_boundaries(tmp_path: Path):
    from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler

    state = State(tmp_path / "back_bounds.db")
    try:
        cfg = Config(root=tmp_path, wait_response_timeout=0.05, wait_stabilization=0.01)
        root = FakeMessage(1, "Root", reply_markup=inline_markup([[("Cashback", b"cash")]]))
        sub = FakeMessage(2, "Sub", reply_markup=inline_markup([[("Cashback", b"sub_cash"), ("⬅ Назад", b"sub_back")]]))
        leaf = FakeMessage(3, "Leaf", reply_markup=None)
        nav = FakeNavigator(
            root,
            {
                b"cash": {"kind": "edit", "msg": sub},
                b"sub_cash": {"kind": "edit", "msg": leaf},
                b"sub_back": {"kind": "edit", "msg": root},
            },
        )
        crawler, _ = make_crawler(cfg, state, nav, "@back_bot", tmp_path)
        crawler.context.primary_entry_context["base_fp_demo"] = "other_ctx"

        async def _check():
            ref, _, _ = await crawler.observer.observe(
                sub, "edit", 1, "r_root", [{"screen_id": "s_root", "action": "Cashback"}], "Cashback", "act_cash",
                create_route=True, context_key="ctx_cash",
            )
            crawler.alt_prober.queue_entry_if_eligible(
                screen_id=ref.screen_id,
                base_fp="base_fp_demo",
                existing_depth=1,
                parent_route_id="r_root",
                parent_path=[{"screen_id": "s_root", "action": "Cashback"}],
                entry_action="Cashback",
                entry_button_fp="act_cash",
                entry_extra=None,
                path_steps=[],
                route_id="r_sub",
                depth=1,
                context_key="ctx_cash",
                buttons=[],
            )
            assert len(crawler.context.alt_entry_routes) == 1

            acts = state.actions_for_screen("@back_bot", ref.screen_id)
            cash_act = next(a for a in acts if a["label"] == "Cashback")
            back_act = next(a for a in acts if a["label"] == "⬅ Назад")
            crawler.context.graph.record_transition(ref.screen_id, cash_act["action_id"], "s_leaf", "edit", True)
            crawler.context.graph.record_transition(ref.screen_id, back_act["action_id"], "s_root", "edit", True)
            cands = crawler.alt_prober.probe_candidates(ref.screen_id, {"callbacks_by_pos": {}})
            cand_labels = [a["label"] for a, _ in cands]
            assert "Cashback" in cand_labels
            assert "⬅ Назад" not in cand_labels

        asyncio.run(_check())
    finally:
        state.close()

