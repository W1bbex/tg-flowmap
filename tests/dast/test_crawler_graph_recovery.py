from __future__ import annotations

import asyncio

from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler, make_crawler_manual

from tg_flowmap.dast.models import PressOutcome

BOT = "@fake_bot"


def test_graph_mode_returns_paused_when_unexplored_targets_fail(cfg, state, tmp_path):
    cfg.max_replans_per_target = 1
    cfg.navigation_mode = "graph"
    root_msg = FakeMessage(1, "Root", reply_markup=None)
    tgt_msg = FakeMessage(2, "Target", reply_markup=inline_markup([[("Act", b"act")]]))

    class FailingStartNav(FakeNavigator):
        async def send_start(self):
            self.starts += 1
            return PressOutcome(kind="error", message=None)

    nav = FailingStartNav(root_msg, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        ref, _, _ = await crawler.observer.observe(tgt_msg, "new", 1, None, [], "go_tgt", None, create_route=True)
        while state.pop_frontier(BOT) is not None:
            pass
        crawler.context.current_screen_id = "lost_screen"
        crawler.context.current_msg = None
        await crawler._loop()
        status = crawler._finalize_loop_status()
        assert status == "paused"
        assert crawler.context.exhausted_unexplored is True
        assert ref.screen_id in {s["screen_id"] for s in state.screens_all(BOT)}

    asyncio.run(scenario())


def test_single_button_failure_does_not_block_sibling_buttons_on_same_screen(cfg, state, tmp_path):
    cfg.max_replans_per_target = 1
    cfg.navigation_mode = "graph"
    good_msg = FakeMessage(2, "Good Screen", reply_markup=None)
    start_msg = FakeMessage(
        1,
        "Menu",
        reply_markup=inline_markup([[("BadBtn", b"bad"), ("GoodBtn", b"good")]]),
    )
    nav = FakeNavigator(
        start_msg,
        {
            b"bad": {"kind": "timeout", "msg": None},
            b"good": {"kind": "edit", "msg": good_msg},
        },
    )
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    status = asyncio.run(crawler.run())
    assert status == "done"
    assert b"bad" in nav.presses
    assert b"good" in nav.presses
    assert crawler.context.planner.replan_counts == {}


def test_local_path_failure_falls_back_to_recovery_start(cfg, state, tmp_path):
    cfg.max_replans_per_target = 1
    cfg.navigation_mode = "graph"
    cfg.frontier_strategy = "graph_locality"

    start_msg = FakeMessage(1, "Start", reply_markup=inline_markup([[("GoTgt", b"go_tgt")]]))
    other_msg = FakeMessage(2, "Other", reply_markup=inline_markup([[("FlakyLocal", b"flaky")]]))
    tgt_msg = FakeMessage(3, "Target", reply_markup=inline_markup([[("Work", b"work")]]))
    work_done_msg = FakeMessage(4, "Work Done", reply_markup=None)

    nav = FakeNavigator(
        start_msg,
        {
            b"go_tgt": {"kind": "new", "msg": tgt_msg},
            b"flaky": {"kind": "timeout", "msg": None},
            b"work": {"kind": "edit", "msg": work_done_msg},
        },
    )
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        s_ref, _, _ = await crawler.observer.observe(start_msg, "new", 0, None, [], "/start", None, create_route=True)
        o_ref, _, o_rowid = await crawler.observer.observe(other_msg, "new", 1, None, [], "other", None, create_route=False)
        routes = state.routes_all(BOT)
        s_route_id = routes[0]["route_id"]
        go_btn_fp = state.actions_for_screen(BOT, s_ref.screen_id)[0]["action_id"]
        t_ref, _, _ = await crawler.observer.observe(
            tgt_msg,
            "new",
            1,
            s_route_id,
            [{"screen_id": s_ref.screen_id, "action": "GoTgt", "action_id": go_btn_fp, "button_fp": go_btn_fp, "step_type": "callback", "label": "GoTgt"}],
            "GoTgt",
            go_btn_fp,
            create_route=True,
        )
        # Only leave Work unexplored, mark GoTgt & FlakyLocal explored
        state.mark_action_explored(BOT, state.actions_for_screen(BOT, s_ref.screen_id)[0]["action_id"])
        flaky_act_id = state.actions_for_screen(BOT, o_ref.screen_id)[0]["action_id"]
        state.mark_action_explored(BOT, flaky_act_id)
        crawler.context.graph.record_transition(o_ref.screen_id, flaky_act_id, t_ref.screen_id, success=True)
        while state.pop_frontier(BOT) is not None:
            pass

        crawler.context.set_position(o_ref.screen_id, other_msg, o_rowid)
        await crawler._loop()

        assert b"flaky" in nav.presses
        assert b"go_tgt" in nav.presses
        assert b"work" in nav.presses
        assert nav.starts >= 1

    asyncio.run(scenario())


def test_execute_direct_action_answers_buttonless_input_and_binds_target_route(cfg, state, tmp_path):
    cfg.navigation_mode = "graph"
    cfg.max_depth = 4

    start_msg = FakeMessage(1, "Home", reply_markup=inline_markup([[("Enter Email", b"ask")]]))
    ask_msg = FakeMessage(2, "Введите ваш email:", reply_markup=None)
    done_msg = FakeMessage(3, "Спасибо, принято", reply_markup=None)

    nav = FakeNavigator(start_msg, {b"ask": {"kind": "new", "msg": ask_msg}})
    nav.text_msg = done_msg
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    crawler.context.manual_answers = {
        BOT: {"screens": [{"match": "Введите ваш email:", "match_type": "exact", "answer": "user@example.com"}]}
    }

    status = asyncio.run(crawler.run())
    assert status == "done"
    assert getattr(nav, "sent_texts", []) == ["user@example.com"]

    routes = state.routes_all(BOT)
    ask_sid = next(s["screen_id"] for s in state.screens_all(BOT) if "email" in (s["text_norm"] or "").lower())
    done_sid = next(s["screen_id"] for s in state.screens_all(BOT) if "спасибо" in (s["text_norm"] or "").lower())
    ask_route = next(r for r in routes if r["screen_id"] == ask_sid)
    done_route = next(r for r in routes if r["screen_id"] == done_sid)
    assert done_route["parent_route"] == ask_route["route_id"]


def test_replay_path_verifies_target_handles_cancel_and_bumps_after_send(cfg, state, tmp_path):
    root_msg = FakeMessage(1, "Root", reply_markup=inline_markup([[("Step", b"step")]]))
    wrong_msg = FakeMessage(2, "Wrong Dest", reply_markup=None)
    expected_msg = FakeMessage(3, "Expected Dest", reply_markup=None)

    class FailingPressNav(FakeNavigator):
        async def press_button(self, button, message_id):
            raise RuntimeError("transport error before send")

    nav = FailingPressNav(root_msg, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        r_ref, _, _ = await crawler.observer.observe(root_msg, "new", 0, None, [], "/start", None, create_route=True)
        e_ref, _, _ = await crawler.observer.observe(expected_msg, "new", 1, None, [], "Step", None, create_route=True)
        wrong_ref, _, _ = await crawler.observer.observe(wrong_msg, "new", 1, None, [], "Wrong", None, create_route=False)
        route_row = next(r for r in state.routes_all(BOT) if r["screen_id"] == e_ref.screen_id)

        # (a) non-empty path ending on wrong screen fails and marks route stale
        ok = await crawler.recovery.replay_path(
            target_screen_id=e_ref.screen_id,
            path=[{"screen_id": r_ref.screen_id, "action": "noop", "button_fp": "noop", "label": "Step"}],
            route_id=route_row["route_id"],
        )
        assert ok is False
        reloaded = next(r for r in state.routes_all(BOT) if r["route_id"] == route_row["route_id"])
        assert reloaded["status"] == "stale"

        # (b)CancelledError finalizes timeline action as interrupted (not pending)
        class CancellingNav(FakeNavigator):
            async def send_start(self):
                raise asyncio.CancelledError()

        crawler.context.navigator = CancellingNav(root_msg, {})
        try:
            await crawler.recovery.replay_path(e_ref.screen_id, [], None)
        except asyncio.CancelledError:
            pass
        replay_rows = [row for row in state.timeline_all(BOT) if row["action"] == "replay"]
        assert any(row["status"] == "interrupted" for row in replay_rows)

        # (c) press_button raising before send does not inflate actions or callbacks_pressed
        crawler.context.navigator = nav
        act_before = crawler.context.actions_count()
        cb_before = crawler.context.metrics.callbacks_pressed
        crawler.context.set_position(r_ref.screen_id, root_msg, 1)
        try:
            await crawler.recovery._replay_step(
                0,
                {"screen_id": wrong_ref.screen_id, "label": "Step", "action": "Step", "step_type": "callback"},
                [],
                None,
                replay_rows[-1]["action_id"],
            )
        except RuntimeError:
            pass
        assert crawler.context.actions_count() == act_before
        assert crawler.context.metrics.callbacks_pressed == cb_before

    asyncio.run(scenario())


def test_observer_updates_depth_min_and_requeues_screen_inside_max_depth(cfg, state, tmp_path):
    cfg.max_depth = 2
    deep_msg = FakeMessage(10, "Shared Submenu", reply_markup=inline_markup([[("Inner", b"inner")]]))
    crawler, _ = make_crawler(cfg, state, FakeNavigator(deep_msg, {}), BOT, tmp_path)

    async def scenario():
        ref1, created1, _ = await crawler.observer.observe(
            deep_msg, "new", 2, None, [], "deep_way", "fp_deep", create_route=True
        )
        assert created1 is True
        assert state.get_screen(BOT, ref1.screen_id)["depth_min"] == 2
        assert state.frontier_active_count(BOT) == 0

        ref2, created2, _ = await crawler.observer.observe(
            deep_msg, "new", 1, None, [], "short_way", "fp_short", create_route=True
        )
        assert created2 is False
        assert ref2.screen_id == ref1.screen_id
        assert state.get_screen(BOT, ref1.screen_id)["depth_min"] == 1
        assert state.frontier_active_count(BOT) == 1

    asyncio.run(scenario())


def test_navigation_graph_get_outgoing_copy_and_confidence_threshold(cfg, state, tmp_path):
    cfg.edge_confidence_threshold = 0.8
    dummy = FakeMessage(1, "Dummy")
    crawler, _ = make_crawler(cfg, state, FakeNavigator(dummy, {}), BOT, tmp_path)

    e = crawler.context.graph.record_transition("s0", "act_go", "s1", success=True)
    e.confidence = 0.5  # Below threshold 0.8, above legacy hardcoded 0.2

    out = crawler.context.graph.get_outgoing("s0")
    assert len(out) == 1
    out.clear()
    assert len(crawler.context.graph.get_outgoing("s0")) == 1

    crawler.context.current_screen_id = "s0"
    assert crawler.recovery._find_local_return_path("s1") is None


def test_recovery_refuses_stale_candidate_and_answer_only_local_path_no_teleport(cfg, state, tmp_path):
    from unittest.mock import AsyncMock, MagicMock
    from tg_flowmap.dast.models import PressOutcome
    from tg_flowmap.dast.navigation_graph import EdgeInfo

    state.register_bot(BOT, 10)
    state.upsert_screen(BOT, "s0", "fp0", 0, "Root")
    nav = FakeNavigator(FakeMessage(1, "Root"), {})
    nav.press_button = AsyncMock(return_value=PressOutcome(kind="answer_only", message=None))
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    msg = MagicMock(id=1, raw_text="Root", message="Root")
    crawler.context.set_position("s0", msg, 1)

    assert crawler.recovery._select_replay_button({"action": "Menu", "label": "Menu"}, []) is None

    async def scenario():
        edge = EdgeInfo(source_screen_id="s0", action_id="act_1", destination_screen_id="s1")
        ok = await crawler.action_runner.execute_local_path([edge])
        assert ok is False
        assert crawler.context.current_screen_id == "s0"

    asyncio.run(scenario())


def test_maybe_answer_input_blocks_sensitive_screens(cfg, state, tmp_path):
    from unittest.mock import AsyncMock

    manual = {BOT: {"screens": [{"match": ".*", "match_type": "regex", "answer": "my-secret"}]}}
    nav = FakeNavigator(FakeMessage(1, "Root"), {})
    nav.send_text = AsyncMock()

    state.register_bot(BOT, 10)
    pw_msg = FakeMessage(10, "Введите пароль:")
    del_msg = FakeMessage(11, "Вы уверены, что хотите удалить аккаунт?")

    crawler = make_crawler_manual(cfg, state, nav, manual=manual, tmp_path=tmp_path, bot=BOT)

    async def scenario():
        pw_ref, _, _ = await crawler.observer.observe(pw_msg, "new", 1, None, [], "pw", None, create_route=True)
        del_ref, _, _ = await crawler.observer.observe(del_msg, "new", 1, None, [], "del", None, create_route=True)

        await crawler.recovery.maybe_answer_input(pw_ref.screen_id, None)
        await crawler.recovery.maybe_answer_input(del_ref.screen_id, None)
        assert nav.send_text.await_count == 0

    asyncio.run(scenario())


def test_maybe_answer_input_marks_answered_on_delivered_timeout_and_skips_pre_send_error(cfg, state, tmp_path):
    from tg_flowmap.dast.navigator import EventRouter, Navigator
    from tg_flowmap.dast.ratelimit import FloodGate, GlobalLimiter, PerBotLimiter
    from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter

    cfg.wait_response_timeout = 0.05
    cfg.wait_stabilization = 0.02
    manual = {BOT: {"screens": [{"match": ".*", "match_type": "regex", "answer": "user@example.com"}]}}
    state.register_bot(BOT, 10)
    ask_msg = FakeMessage(20, "Введите email:")
    ask_msg.reply_markup = None

    writer = TimelineWriter(tmp_path / "tl.jsonl")
    action_logger = ActionLogger(state, writer)

    class SendThenTimeoutClient:
        def __init__(self):
            self.sent: list[str] = []
            self.fail_send = False

        async def send_message(self, _chat, text):
            if self.fail_send:
                raise RuntimeError("network drop before send")
            self.sent.append(text)

    client = SendThenTimeoutClient()
    nav = Navigator(
        client,
        BOT,
        "chat",
        EventRouter(),
        cfg,
        state,
        action_logger,
        PerBotLimiter(0.0, 0.0),
        GlobalLimiter(0.0),
        FloodGate(),
    )
    crawler = make_crawler_manual(cfg, state, nav, manual=manual, tmp_path=tmp_path, bot=BOT)

    async def scenario():
        ask_ref, _, rowid = await crawler.observer.observe(ask_msg, "new", 1, None, [], "ask", None, create_route=True)
        assert state.get_screen(BOT, ask_ref.screen_id)["requires_input"] == 1
        crawler.context.set_position(ask_ref.screen_id, ask_msg, rowid)

        client.fail_send = True
        await crawler.recovery.maybe_answer_input(ask_ref.screen_id, None)
        assert client.sent == []
        assert state.progress_get(BOT, f"answered:{ask_ref.screen_id}", "") == ""

        client.fail_send = False
        await crawler.recovery.maybe_answer_input(ask_ref.screen_id, None)
        assert client.sent == ["user@example.com"]
        assert state.progress_get(BOT, f"answered:{ask_ref.screen_id}", "") == "1"

        await crawler.recovery.maybe_answer_input(ask_ref.screen_id, None)
        assert client.sent == ["user@example.com"]

    try:
        asyncio.run(scenario())
    finally:
        writer.close()

