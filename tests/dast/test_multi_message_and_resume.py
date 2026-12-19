"""Tests for multi-route convergence, crash resume, multi-message flows, and manual answer privacy."""

from __future__ import annotations

import asyncio

from conftest import FakeMessage, FakeNavigator, LimiterStub, inline_markup, make_crawler

from tg_flowmap.dast.crawler import BotCrawler
from tg_flowmap.dast.models import PressOutcome
from tg_flowmap.dast.navigator import EventRouter, Navigator
from tg_flowmap.dast.ratelimit import FloodGate
from tg_flowmap.dast.safety import SafetyFilter
from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter

BOT = "@fake_bot"


def test_two_paths_one_screen_two_routes(cfg, state, tmp_path):
    menu = FakeMessage(1, "Main menu", reply_markup=inline_markup([[("Way A", b"waya"), ("Way B", b"wayb")]]))
    same_target = FakeMessage(1, "Shared screen", reply_markup=inline_markup([[("Back", b"back")]]))
    transitions = {
        b"waya": {"kind": "edit", "msg": same_target},
        b"wayb": {"kind": "new", "msg": same_target},
        b"back": {"kind": "edit", "msg": menu},
    }
    nav = FakeNavigator(menu, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    status = asyncio.run(crawler.run())
    assert status == "done"

    screens = state.screens_all(BOT)
    shared = [s for s in screens if s["text_norm"].startswith("shared screen")]
    assert len(shared) == 1
    routes_to_shared = [r for r in state.routes_all(BOT) if r["screen_id"] == shared[0]["screen_id"]]
    assert len(routes_to_shared) == 2
    assert {r["path"][-1]["action"] for r in routes_to_shared} == {"Way A", "Way B"}


def test_same_route_not_duplicated(cfg, state, tmp_path):
    menu = FakeMessage(1, "Main menu", reply_markup=inline_markup([[("Go", b"go")], [("Go2", b"go2")]]))
    target = FakeMessage(1, "Target", reply_markup=inline_markup([[("Back", b"back")]]))
    transitions = {
        b"go": {"kind": "edit", "msg": target},
        b"go2": {"kind": "edit", "msg": target},
        b"back": {"kind": "edit", "msg": menu},
    }
    nav = FakeNavigator(menu, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    asyncio.run(crawler.run())
    crawler2, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    asyncio.run(crawler2.run(resume=True))
    routes = [r for r in state.routes_all(BOT) if r["screen_id"].startswith("s_")]
    fps = [r["route_fingerprint"] for r in routes]
    assert len(fps) == len(set(fps))


def test_crash_resume_requeues_running_frontier(cfg, state, tmp_path):
    state.push_frontier(BOT, "r1", "s_menu", [], 0)
    state.push_frontier(BOT, "r2", "s_cat", [], 1)
    item = state.pop_frontier(BOT)
    assert item["screen_id"] == "s_cat"

    state.close()
    state2 = type(state)(cfg.db_path)
    try:
        assert state2.frontier_active_count(BOT) == 2
        assert state2.frontier_pending_count(BOT) == 1
        assert state2.requeue_running_frontier(BOT) == 1
        assert state2.requeue_running_frontier(BOT) == 0
        assert state2.frontier_pending_count(BOT) == 2
        first = state2.pop_frontier(BOT)
        second = state2.pop_frontier(BOT)
        assert {first["screen_id"], second["screen_id"]} == {"s_menu", "s_cat"}
    finally:
        state2.close()


def test_crawler_resume_marks_interrupted_and_requeues(cfg, state, tmp_path):
    menu = FakeMessage(1, "Menu", reply_markup=inline_markup([[("Go", b"go")]]))
    target = FakeMessage(1, "Target", reply_markup=None)
    nav = FakeNavigator(menu, {b"go": {"kind": "edit", "msg": target}})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    asyncio.run(crawler.run())

    state.push_frontier(BOT, "rx", "s_nonexistent", [], 2)
    state.pop_frontier(BOT)
    state.timeline_create("aid_fake", BOT, "press", {"label": "X"})
    crawler2, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    status = asyncio.run(crawler2.run(resume=True))
    assert status == "done"
    tl = [t["status"] for t in state.timeline_all(BOT) if t["action_id"] == "aid_fake"]
    assert tl == ["interrupted"]
    skipped = state._query_one("SELECT status FROM frontier WHERE screen_id='s_nonexistent'")
    assert skipped["status"] == "skipped"


def test_processing_then_menu_extras_fully_captured(cfg, state, tmp_path):
    menu = FakeMessage(1, "Start", reply_markup=inline_markup([[("Open", b"open")]]))
    processing = FakeMessage(50, "Processing…")
    real_menu = FakeMessage(51, "Actual menu", reply_markup=inline_markup([[("Deep", b"deep")]]))
    deep_screen = FakeMessage(52, "Deep screen", reply_markup=None)
    transitions = {
        b"open": {"kind": "new", "msg": processing, "extras": [("new", real_menu)]},
        b"deep": {"kind": "edit", "msg": deep_screen},
    }
    nav = FakeNavigator(menu, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    status = asyncio.run(crawler.run())
    assert status == "done"
    assert b"deep" in nav.presses

    trs = state.transitions_all(BOT)
    deep_tr = [t for t in trs if t["action"] == "Deep"]
    assert deep_tr and deep_tr[0]["to_screen"]

    texts = [s["text_norm"] for s in state.screens_all(BOT)]
    assert any("processing" in t for t in texts)
    assert any(t.startswith("actual menu") for t in texts)
    menu_screen = [s for s in state.screens_all(BOT) if s["text_norm"].startswith("actual menu")][0]
    btns = state.buttons_for_screen(BOT, menu_screen["screen_id"])
    assert any(b.label == "Deep" and b.callback_data == b"deep" for b in btns)
    assert deep_tr[0]["from_screen"] == menu_screen["screen_id"]


def test_extra_message_event_type_preserved(cfg, state, tmp_path):
    menu = FakeMessage(1, "Menu", reply_markup=inline_markup([[("Go", b"go")]]))
    m1 = FakeMessage(60, "First")
    m2 = FakeMessage(61, "Second edited")
    transitions = {b"go": {"kind": "new", "msg": m1, "extras": [("edit", m2)]}}
    nav = FakeNavigator(menu, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    asyncio.run(crawler.run())
    ev1 = state._query_one("SELECT event_type FROM messages WHERE message_id=60")
    ev2 = state._query_one("SELECT event_type FROM messages WHERE message_id=61")
    assert ev1["event_type"] == "new"
    assert ev2["event_type"] == "edit"


def test_manual_answer_not_replayed_or_recorded_in_route(cfg, state, tmp_path):
    menu = FakeMessage(1, "Main menu", reply_markup=inline_markup([[("Ask code", b"ask")]]))
    input_screen = FakeMessage(1, "Введите код:", reply_markup=None)
    result_screen = FakeMessage(2, "Verified menu", reply_markup=inline_markup([[("Deep", b"deep"), ("More", b"more")]]))
    deep_screen = FakeMessage(3, "Deep screen", reply_markup=None)
    more_screen = FakeMessage(4, "More screen", reply_markup=None)
    transitions = {
        b"ask": {"kind": "edit", "msg": input_screen},
        b"deep": {"kind": "edit", "msg": deep_screen},
        b"more": {"kind": "edit", "msg": more_screen},
    }
    nav = FakeNavigator(menu, transitions, start_sequence=[menu, menu, menu, menu])
    nav.text_msg = result_screen
    manual = {BOT: {"screens": [{"match": "Введите код:", "match_type": "exact", "answer": "12345"}]}}
    cfg.allow_manual_answers = True
    writer = TimelineWriter(tmp_path / "manual.jsonl")
    try:
        logger = ActionLogger(state, writer)
        crawler = BotCrawler(cfg, state, logger, SafetyFilter(cfg), nav, manual, BOT, media_dir=tmp_path / "media")
        status = asyncio.run(crawler.run())
    finally:
        writer.close()
    assert status == "paused"

    sent = getattr(nav, "sent_texts", []).count("12345")
    assert sent == 1
    verified = [s for s in state.screens_all(BOT) if s["text_norm"].startswith("verified menu")][0]
    route = [r for r in state.routes_all(BOT) if r["screen_id"] == verified["screen_id"]][0]
    text_steps = [st for st in route["path"] if st.get("step_type") == "text"]
    assert text_steps and text_steps[0]["action"] == "manual answer: [скрыто]"
    assert all("text" not in step for step in text_steps)

    # Legacy rows can still exist, but nothing should be sent while replaying them.
    legacy_path = [
        dict(step, text="12345") if step.get("step_type") == "text" else step
        for step in route["path"]
    ]
    before = (nav.starts, list(nav.sent_texts), list(nav.presses))
    assert not asyncio.run(crawler.recovery.replay_path(verified["screen_id"], legacy_path, route["route_id"]))
    assert (nav.starts, nav.sent_texts, nav.presses) == before

    # Legacy parent steps are also redacted when copied to any newly written rows.
    route_id, _ = state.upsert_route(BOT, "copy-route", "copy-fp", route["route_id"], verified["screen_id"], legacy_path, 3)
    saved = next(row["path"] for row in state.routes_all(BOT) if row["route_id"] == route_id)
    assert saved == route["path"]


def test_start_multi_message_banner_then_menu_explored(cfg, state, tmp_path):
    processing = FakeMessage(1, "Processing…", reply_markup=None)
    menu = FakeMessage(2, "Actual menu", reply_markup=inline_markup([[("Deep", b"deep")]]))
    deep_screen = FakeMessage(3, "Deep screen", reply_markup=None)

    class MultiStartNavigator(FakeNavigator):
        async def send_start(self):
            self.starts += 1
            return PressOutcome(kind="new", message=processing, extra_messages=[("new", menu)], action_id="fake_start")

    nav = MultiStartNavigator(processing, {b"deep": {"kind": "edit", "msg": deep_screen}})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    status = asyncio.run(crawler.run())
    assert status == "done"
    assert state.frontier_active_count(BOT) == 0
    assert state.frontier_pending_count(BOT) == 0
    assert b"deep" in nav.presses

    screens = state.screens_all(BOT)
    assert len(screens) == 3
    proc_screen = [s for s in screens if "processing" in s["text_norm"]][0]
    menu_screen = [s for s in screens if "actual menu" in s["text_norm"]][0]
    deep_screen_obj = [s for s in screens if "deep screen" in s["text_norm"]][0]

    routes = state.routes_all(BOT)
    root_routes = [r for r in routes if r["parent_route"] is None]
    assert len(root_routes) == 1
    assert root_routes[0]["screen_id"] == menu_screen["screen_id"]
    assert len([r for r in routes if r["screen_id"] == proc_screen["screen_id"]]) == 0
    assert len(state._query("SELECT * FROM frontier WHERE bot=? AND screen_id=?", (BOT, proc_screen["screen_id"]))) == 0

    trs = state.transitions_all(BOT)
    deep_tr = [t for t in trs if t["action"] == "Deep"]
    assert deep_tr
    assert deep_tr[0]["from_screen"] == menu_screen["screen_id"]
    assert deep_tr[0]["to_screen"] == deep_screen_obj["screen_id"]


def test_real_navigator_and_event_router_multi_message_start(cfg, state, tmp_path):
    writer = TimelineWriter(tmp_path / "nav_router.jsonl")
    logger = ActionLogger(state, writer)
    router = EventRouter()

    banner = FakeMessage(201, "Приветственный баннер", out=False)
    menu = FakeMessage(202, "Клавиатура меню", out=False, reply_markup=inline_markup([[("Раздел", b"sec")]]))

    class FakeTelethonClient:
        async def send_message(self, chat, text):
            router.feed("new", banner)
            router.feed("new", menu)
            return None

    nav = Navigator(FakeTelethonClient(), BOT, "chat", router, cfg, state, logger, LimiterStub(), LimiterStub(), FloodGate())

    async def scenario():
        outcome = await nav.send_start()
        writer.close()
        return outcome

    outcome = asyncio.run(scenario())
    assert outcome.kind == "new"
    assert outcome.message.id == 201
    assert len(outcome.extra_messages) == 1
    assert outcome.extra_messages[0] == ("new", menu)


def test_replay_root_with_multi_message_start(cfg, state, tmp_path):
    processing = FakeMessage(1, "Processing…", reply_markup=None)
    menu = FakeMessage(2, "Actual menu", reply_markup=inline_markup([[("Deep", b"deep")]]))

    class MultiStartNav(FakeNavigator):
        async def send_start(self):
            self.starts += 1
            return PressOutcome(kind="new", message=processing, extra_messages=[("new", menu)], action_id="fake_start")

    nav = MultiStartNav(processing, {})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        started = await crawler._start_conversation()
        assert started is True
        root_routes = [r for r in state.routes_all(BOT) if r["parent_route"] is None]
        assert len(root_routes) == 1
        root_route = root_routes[0]
        menu_screen = [s for s in state.screens_all(BOT) if "actual menu" in s["text_norm"]][0]
        assert root_route["screen_id"] == menu_screen["screen_id"]

        ok = await crawler.recovery.replay_path(root_route["screen_id"], [], root_route["route_id"])
        assert ok is True
        assert state.routes_all(BOT)[0]["status"] == "active"
        assert crawler.context.current_screen_id == menu_screen["screen_id"]
        assert crawler.context.current_msg.id == menu.id

    asyncio.run(scenario())


def test_replay_non_empty_path_with_multi_message_start(cfg, state, tmp_path):
    processing = FakeMessage(1, "Processing…", reply_markup=None)
    menu = FakeMessage(2, "Actual menu", reply_markup=inline_markup([[("Section", b"sec")]]))
    section_screen = FakeMessage(3, "Section screen", reply_markup=inline_markup([[("Item", b"item")]]))

    class MultiStartNav(FakeNavigator):
        async def send_start(self):
            self.starts += 1
            return PressOutcome(kind="new", message=processing, extra_messages=[("new", menu)], action_id="fake_start")

    nav = MultiStartNav(processing, {b"sec": {"kind": "edit", "msg": section_screen}})
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)

    async def scenario():
        started = await crawler._start_conversation()
        assert started is True

        menu_screen = [s for s in state.screens_all(BOT) if "actual menu" in s["text_norm"]][0]
        buttons = state.buttons_for_screen(BOT, menu_screen["screen_id"])
        assert any(b.label == "Section" for b in buttons)

        item = state.pop_frontier(BOT)
        await crawler.action_runner.explore(item)

        sec_screen_obj = [s for s in state.screens_all(BOT) if "section screen" in s["text_norm"]][0]
        sec_route = [r for r in state.routes_all(BOT) if r["screen_id"] == sec_screen_obj["screen_id"]][0]

        crawler.context.current_screen_id = "s_other"
        crawler.context.current_msg = None

        ok = await crawler.recovery.replay_path(sec_screen_obj["screen_id"], sec_route["path"], sec_route["route_id"])
        assert ok is True
        assert crawler.context.current_screen_id == sec_screen_obj["screen_id"]
        assert crawler.context.current_msg.id == section_screen.id
        updated_sec_route = [r for r in state.routes_all(BOT) if r["route_id"] == sec_route["route_id"]][0]
        assert updated_sec_route["status"] == "active"

    asyncio.run(scenario())


def test_resume_with_pending_frontier_and_multi_message_start_pipeline(cfg, state, tmp_path):
    writer = TimelineWriter(tmp_path / "nav_router_resume.jsonl")
    logger = ActionLogger(state, writer)
    router = EventRouter()

    processing = FakeMessage(301, "Processing…", out=False)
    menu = FakeMessage(302, "Actual menu", out=False, reply_markup=inline_markup([[("Catalog", b"cat")]]))
    catalog_screen = FakeMessage(303, "Catalog items", out=False, reply_markup=inline_markup([[("Back", b"back")]]))

    class FullFakeClient:
        async def send_message(self, chat, text):
            router.feed("new", processing)
            router.feed("new", menu)
            return None

        async def get_messages(self, chat, ids=None):
            return None

    class Step1Nav(FakeNavigator):
        async def send_start(self):
            self.starts += 1
            return PressOutcome(kind="new", message=processing, extra_messages=[("new", menu)], action_id="fake_start")

    nav1 = Step1Nav(processing, {})
    crawler1, _ = make_crawler(cfg, state, nav1, BOT, tmp_path)

    async def init_state():
        await crawler1._start_conversation()

    asyncio.run(init_state())
    assert state.frontier_active_count(BOT) == 1

    nav2 = Navigator(FullFakeClient(), BOT, "chat", router, cfg, state, logger, LimiterStub(), LimiterStub(), FloodGate())

    async def fake_press_button(btn, msg_id):
        return PressOutcome(kind="edit", message=catalog_screen, action_id="press_cat")

    nav2.press_button = fake_press_button
    crawler2, _ = make_crawler(cfg, state, nav2, BOT, tmp_path)

    status = asyncio.run(crawler2.run(resume=True))
    writer.close()
    assert status == "done"

    frontier_rows = state._query("SELECT status FROM frontier WHERE bot=?", (BOT,))
    assert all(r["status"] == "done" for r in frontier_rows)
    assert not any(r["status"] == "skipped" for r in frontier_rows)

    trs = state.transitions_all(BOT)
    cat_tr = [t for t in trs if t["action"] == "Catalog"]
    assert len(cat_tr) == 1
    assert cat_tr[0]["result_type"] == "edit"
