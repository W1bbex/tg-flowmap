from __future__ import annotations

import asyncio
import json

from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler, make_crawler_manual

from tg_flowmap.dast.models import PressOutcome
from tg_flowmap.dast.reports import generate_reports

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

    path = generate_reports(cfg, state, BOT)["graph"]
    graph = json.loads(path.read_text(encoding="utf-8"))
    text_by_id = {node["id"]: node["text"] for node in graph["nodes"]}
    assert any(
        edge["action"] == "Work"
        and text_by_id[edge["from"]] == "Target"
        and text_by_id[edge["to"]] == "Work Done"
        for edge in graph["edges"]
    )


def test_execute_direct_action_answers_buttonless_input_and_binds_target_route(cfg, state, tmp_path):
    cfg.navigation_mode = "graph"
    cfg.max_depth = 4

    start_msg = FakeMessage(1, "Home", reply_markup=inline_markup([[("Enter Email", b"ask")]]))
    ask_msg = FakeMessage(2, "Введите ваш email:", reply_markup=None)
    done_msg = FakeMessage(3, "Спасибо, принято", reply_markup=None)

    nav = FakeNavigator(start_msg, {b"ask": {"kind": "new", "msg": ask_msg}})
    nav.text_msg = done_msg
    cfg.allow_manual_answers = True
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


def test_exhausted_action_marks_crawl_incomplete_while_preserving_retries_and_siblings(cfg, state, tmp_path):
    from tg_flowmap.core.comparator import BotComparator
    from tg_flowmap.dast.reports import build_graph, generate_reports

    cfg.navigation_mode = "graph"
    cfg.max_replans_per_target = 2
    menu_msg = FakeMessage(
        1,
        "Menu",
        reply_markup=inline_markup([[("Check Network", b"net"), ("Description", b"desc")]]),
    )
    desc_msg = FakeMessage(2, "Description body", reply_markup=None)
    nav = FakeNavigator(
        menu_msg,
        {
            b"net": {"kind": "timeout", "msg": None},
            b"desc": {"kind": "edit", "msg": desc_msg},
        },
    )
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    status = asyncio.run(crawler.run())
    assert status == "done"
    assert b"desc" in nav.presses
    assert nav.presses.count(b"net") == 3  # 1 explore + 2 retries in execute_direct_action
    assert any("description body" in (s.get("text_norm") or "") for s in state.screens_all(BOT))

    graph = build_graph(state, BOT)
    meta = graph["crawl_meta"]
    assert meta["status"] == "done"
    assert meta["complete"] is False
    assert meta["exhausted_actions"] == 1
    assert "action_exhausted" in meta["incomplete_reasons"]
    details = meta["exhausted_action_details"]
    assert len(details) == 1
    assert details[0]["label"] == "Check Network"
    assert details[0]["attempts"] == 3
    assert "action_exhausted:" in details[0]["reason"]

    outputs = generate_reports(cfg, state, BOT)
    for key in ("report", "map_html", "map_svg", "map_mmd"):
        assert "исчерпаны повторы действий: 1" in outputs[key].read_text(encoding="utf-8")

    comp = BotComparator(
        BOT,
        graph,
        "@other",
        {"nodes": [], "edges": [], "crawl_meta": {"status": "done", "complete": True, "frontier_remaining": 0}},
    ).build_comparison_markdown()
    assert f"Неполный DAST-снимок {BOT}" in comp
    assert "исчерпаны повторы действий: 1" in comp


def test_unreachable_stale_route_marks_graph_incomplete_until_active_route_exists(cfg, state, tmp_path):
    from conftest import make_message_capture
    from tg_flowmap.core.comparator import BotComparator
    from tg_flowmap.dast.models import ButtonRef
    from tg_flowmap.dast.reports import build_graph, generate_reports

    state.register_bot(BOT)
    state.set_bot_status(BOT, "done")
    state.upsert_screen(BOT, "s_root", "fp_root", 0, "Root", False)
    state.upsert_screen(BOT, "s_branch", "fp_branch", 1, "Branch Info", False)

    rowid = state.insert_message(make_message_capture(BOT, message_id=10, raw_text="Branch Info"), "s_branch")
    btn = ButtonRef(row=0, col=0, label="Address", button_type="callback", callback_data=b"addr", message_id=10)
    state.insert_button_instances(BOT, "s_branch", rowid, [btn])
    state.upsert_route(BOT, "r_stale", "rfp_stale", None, "s_branch", [{"action": "Branch"}], 1)
    state.mark_route_stale(BOT, "r_stale")

    graph = build_graph(state, BOT)
    meta = graph["crawl_meta"]
    assert meta["complete"] is False
    assert meta["unreachable_stale_actions"] == 1
    assert "stale_routes" in meta["incomplete_reasons"]

    outputs = generate_reports(cfg, state, BOT)
    for key in ("report", "map_html", "map_svg", "map_mmd"):
        assert "потерянные маршруты (stale), пропущено действий: 1" in outputs[key].read_text(encoding="utf-8")

    comp = BotComparator(
        BOT,
        graph,
        "@other",
        {"nodes": [], "edges": [], "crawl_meta": {"status": "done", "complete": True, "frontier_remaining": 0}},
    ).build_comparison_markdown()
    assert "потерянные маршруты (stale), пропущено действий: 1" in comp

    state.upsert_route(BOT, "r_active", "rfp_active", None, "s_branch", [{"action": "Branch 2"}], 1)
    meta_recovered = build_graph(state, BOT)["crawl_meta"]
    assert meta_recovered["unreachable_stale_actions"] == 0
    assert meta_recovered["complete"] is True
    assert "incomplete_reasons" not in meta_recovered


def test_unified_button_press_and_recovery_start_accounting(cfg, state, tmp_path):
    from conftest import LimiterStub
    from tg_flowmap.dast.crawler_helpers import AbortScan
    from tg_flowmap.dast.models import ButtonRef
    from tg_flowmap.dast.navigator import EventRouter, Navigator
    from tg_flowmap.dast.navigation_graph import EdgeInfo
    from tg_flowmap.dast.ratelimit import FloodGate
    from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter

    cfg.navigation_mode = "graph"
    cfg.max_restarts_per_bot = 1
    root_msg = FakeMessage(
        1,
        "Root",
        reply_markup=inline_markup([[("Catalog", b"cat"), ("Profile", b"prof")]]),
    )
    cat_msg = FakeMessage(
        2,
        "Catalog",
        reply_markup=inline_markup([[("Back", b"back")]]),
    )
    prof_msg = FakeMessage(3, "Profile", reply_markup=None)
    nav = FakeNavigator(
        root_msg,
        {
            b"cat": {"kind": "edit", "msg": cat_msg},
            b"back": {"kind": "edit", "msg": root_msg},
            b"prof": {"kind": "edit", "msg": prof_msg},
        },
    )
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        # 1. Start + explore + local back return + replay
        assert await crawler._start_conversation() is True
        root_sid = crawler.context.current_screen_id
        assert root_sid is not None
        root_route = next(r for r in state.routes_all(BOT) if r["screen_id"] == root_sid)
        # Explore only Catalog first via direct explore call
        await crawler.action_runner.execute_direct_action(
            root_sid, state.actions_for_screen(BOT, root_sid)[0]["action_id"]
        )
        cat_sid = crawler.context.current_screen_id
        assert cat_sid != root_sid

        # Back-button return from Catalog -> Root records local_nav callback
        target_row = state.get_screen(BOT, root_sid)
        ok_back = await crawler.recovery._try_back_button_return(root_sid, target_row, [])
        assert ok_back is True

        # Local graph transition Root -> Catalog via execute_local_path records local_nav callback
        cat_action_id = next(
            a["action_id"] for a in state.actions_for_screen(BOT, root_sid) if a["label"] == "Catalog"
        )
        edge = EdgeInfo(source_screen_id=root_sid, action_id=cat_action_id, destination_screen_id=cat_sid)
        ok_local = await crawler.action_runner.execute_local_path([edge])
        assert ok_local is True

        # Replay Root -> Catalog records 1 recovery_start_count + 1 replay callback
        cat_route = next(r for r in state.routes_all(BOT) if r["screen_id"] == cat_sid)
        ok_replay = await crawler.recovery.replay_path(cat_sid, cat_route["path"], cat_route["route_id"])
        assert ok_replay is True

        # Second replay hits max_restarts_per_bot BEFORE send_start -> recovery_start_count stays 1
        try:
            await crawler.recovery.replay_path(root_sid, root_route["path"], root_route["route_id"])
            assert False, "Expected AbortScan on max_restarts_per_bot"
        except AbortScan:
            pass

        m = crawler.context.metrics
        assert m.start_count == 1
        assert m.recovery_start_count == 1
        assert m.explore_button_presses == 1
        assert m.local_nav_button_presses == 2
        assert m.replay_button_presses == 1
        assert m.callbacks_pressed == len(nav.presses) == 4
        assert (
            m.callbacks_pressed + m.reply_buttons_pressed
            == m.explore_button_presses + m.local_nav_button_presses + m.replay_button_presses
        )
        assert m.failed_button_sends == 0

        # Unsent error before reaching Telegram increments failed_button_sends, not callbacks_pressed
        unsent_outcome = PressOutcome(kind="error", error="pre-send failure", delivered=False)
        crawler.context.record_button_press("callback", unsent_outcome, purpose="explore")
        assert crawler.context.metrics.failed_button_sends == 1
        assert crawler.context.metrics.callbacks_pressed == 4

    asyncio.run(scenario())

    # Real Navigator failure before Telegram sets delivered=False
    class BrokenClient:
        async def __call__(self, _req):
            raise RuntimeError("socket closed")

    tl_writer = TimelineWriter(tmp_path / "nav_fail.jsonl")
    try:
        real_nav = Navigator(
            BrokenClient(),
            BOT,
            "chat",
            EventRouter(),
            cfg,
            state,
            ActionLogger(state, tl_writer),
            LimiterStub(),
            LimiterStub(),
            FloodGate(),
        )
        out = asyncio.run(
            real_nav.press_button(ButtonRef(0, 0, "Tap", "callback", callback_data=b"x"), 1)
        )
        assert out.kind == "error"
        assert out.delivered is False
    finally:
        tl_writer.close()


def test_alt_entry_persistence_max_depth_loading_and_distinct_route_ids(cfg, state):
    from conftest import FakeNavigator
    from tg_flowmap.dast.crawler import BotCrawler
    from tg_flowmap.dast.fingerprint import route_fingerprint, screen_fingerprint
    from tg_flowmap.dast.models import PressOutcome
    from tg_flowmap.dast.safety import SafetyFilter
    from tg_flowmap.dast.timeline_log import ActionLogger

    # 1. route_fingerprint distinguishes same-label buttons via entry_action_id
    rf_1 = route_fingerprint("fp", "r0", "Open", entry_action_id="act_row0")
    rf_2 = route_fingerprint("fp", "r0", "Open", entry_action_id="act_row1")
    assert rf_1 != rf_2

    state.register_bot(BOT)
    cfg.max_depth = 1
    crawler = BotCrawler(
        cfg, state, ActionLogger(state, None), SafetyFilter(cfg),
        FakeNavigator(FakeMessage(1, "Start"), {}), {}, BOT,
    )
    alt = {
        "original_screen_id": "s_dup",
        "base_fp": "fp_dup",
        "entry_context": "ctx_alt",
        "parent_route_id": "r0",
        "parent_path": [],
        "from_screen": "s0",
        "action_id": "act1",
        "label": "Sub",
        "entry_extra": None,
        "route_id": "r1",
        "path": [],
        "depth": 1,
        "callbacks_by_pos": {(0, 0, "callback"): b"cb_bytes"},
    }
    crawler.context.alt_entry_routes.append(alt)
    crawler.context.save_divergent_contexts()

    # Pending alt_entry_routes marks abort as limit_reached, not done
    assert crawler._handle_abort_status("max_actions_per_bot reached") == "limit_reached"

    # Reloaded crawler restores alt_entry_routes with bytes callbacks & respects max_depth
    crawler2 = BotCrawler(
        cfg, state, ActionLogger(state, None), SafetyFilter(cfg),
        FakeNavigator(FakeMessage(1, "Start"), {}), {}, BOT,
    )
    crawler2.context.load_divergent_contexts()
    assert len(crawler2.context.alt_entry_routes) == 1
    assert crawler2.context.alt_entry_routes[0]["callbacks_by_pos"][(0, 0, "callback")] == b"cb_bytes"
    assert asyncio.run(crawler2.alt_prober.probe_next()) is False
    assert crawler2.context.depth_limited_alt_probes == 1

    # 2. _probe_next_alt_entry uses select_nav_index so Loading does not hide divergent real destination
    cfg.max_depth = 3
    bot_probe = "@bot_probe_alt"
    state.register_bot(bot_probe)
    root_msg = FakeMessage(1, "Root", reply_markup=inline_markup([[("Go", b"go")]]))
    alt_entry_msg = FakeMessage(2, "Shared", reply_markup=inline_markup([[("Next", b"next_alt")]]))
    loading_msg = FakeMessage(3, "Loading...")
    real_dest_msg = FakeMessage(4, "Divergent Destination", reply_markup=inline_markup([[("Done", b"done")]]))
    expected_fp = screen_fingerprint("Expected Same", [], [], [], [])

    class ProbeNav(FakeNavigator):
        def __init__(self):
            super().__init__(root_msg, {})

        async def press_button(self, btn, msg_id):
            if btn.label == "Go":
                return PressOutcome(kind="new", message=alt_entry_msg, callback=None)
            return PressOutcome(
                kind="new",
                message=loading_msg,
                extra_messages=[("new", real_dest_msg)],
                callback=None,
            )

    crawler3 = BotCrawler(
        cfg, state, ActionLogger(state, None), SafetyFilter(cfg),
        ProbeNav(), {}, bot_probe,
    )

    async def run_probe_test():
        r0, _, _ = await crawler3.observer.observe(root_msg, "command", 0, None, [], "/start", None, create_route=True)
        crawler3.context.set_position(r0.screen_id, root_msg, 1, route_id=crawler3.context.last_observed_route_id)
        shared_ref, _, _ = await crawler3.observer.observe(alt_entry_msg, "callback", 1, crawler3.context.current_route_id, [], "Primary", "a_prim", create_route=True)
        crawler3.context.primary_entry_context[shared_ref.fingerprint] = "prim_ctx"
        dest_same_id = f"s_{expected_fp[:16]}"
        state.upsert_screen(bot_probe, dest_same_id, expected_fp, 2, "Expected Same", False)
        shared_btns = crawler3.observer.capture_and_fp(alt_entry_msg, "callback")[1]
        state.insert_buttons(bot_probe, shared_ref.screen_id, 1, shared_btns, ["bfp1"])
        act_id_shared = state.actions_for_screen(bot_probe, shared_ref.screen_id)[0]["action_id"]
        crawler3.context.graph.record_transition(shared_ref.screen_id, act_id_shared, dest_same_id, "new", True)
        root_act = state.actions_for_screen(bot_probe, r0.screen_id)[0]["action_id"]
        crawler3.context.alt_entry_routes = [{
            "original_screen_id": shared_ref.screen_id,
            "base_fp": shared_ref.fingerprint,
            "entry_context": "alt_ctx",
            "parent_route_id": crawler3.context.current_route_id,
            "parent_path": [],
            "from_screen": r0.screen_id,
            "action_id": root_act,
            "label": "Go",
            "entry_extra": None,
            "route_id": "r_alt",
            "path": [{"screen_id": r0.screen_id, "action": "Go", "button_fp": root_act, "step_type": "button", "row": 0, "col": 0, "button_type": "callback"}],
            "depth": 1,
            "callbacks_by_pos": {(0, 0, "callback"): b"other"},
        }]
        return await crawler3.alt_prober.probe_next()

    diverged = asyncio.run(run_probe_test())
    assert diverged is True
    assert any("divergent destination" in (s["text_norm"] or "").lower() for s in state.screens_all(bot_probe))


def test_divergent_contexts_rejects_bool_and_invalid_entries(cfg, state):
    import json
    from conftest import FakeNavigator
    from tg_flowmap.dast.crawler import BotCrawler
    from tg_flowmap.dast.divergent_contexts import (
        deserialize_alt_route,
        load_divergent_contexts,
        serialize_alt_route,
    )
    from tg_flowmap.dast.safety import SafetyFilter
    from tg_flowmap.dast.timeline_log import ActionLogger

    encoded = serialize_alt_route({
        "original_screen_id": "s1",
        "entry_context": "ctx1",
        "callbacks_by_pos": {(0, 1, "callback"): b"ok", (1, 0, "callback"): "txt"},
    })
    decoded = deserialize_alt_route(encoded)
    assert decoded is not None
    assert decoded["callbacks_by_pos"] == {(0, 1, "callback"): b"ok", (1, 0, "callback"): "txt"}
    assert deserialize_alt_route({"original_screen_id": "s1"}) is None

    state.register_bot(BOT)
    state.progress_set(
        BOT,
        "divergent_contexts",
        json.dumps({
            "depth_limited_alt_probes": True,
            "alt_entry_routes": [
                {
                    "original_screen_id": "s2",
                    "entry_context": "ctx2",
                    "callbacks_by_pos": [[0, 0, "callback", "b64", "%%%invalid%%%"]],
                }
            ],
        }),
    )
    crawler = BotCrawler(
        cfg, state, ActionLogger(state, None), SafetyFilter(cfg),
        FakeNavigator(FakeMessage(1, "Start"), {}), {}, BOT,
    )
    load_divergent_contexts(crawler.context)
    assert crawler.context.depth_limited_alt_probes == 0
    assert crawler.context.alt_entry_routes[0]["callbacks_by_pos"] == {}

