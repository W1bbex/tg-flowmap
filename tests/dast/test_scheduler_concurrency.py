from __future__ import annotations

import asyncio
import threading

from tg_flowmap.dast import scheduler
from tg_flowmap.dast.state import State
from tg_flowmap.dast.timeline_log import TimelineWriter


def test_collect_progress_lines_reads_start_count_from_metrics(tmp_path):
    state = State(tmp_path / "progress_metrics.db")
    try:
        state.register_bot("@prog_bot")
        state.set_bot_status("@prog_bot", "running")
        state.metric_incr("@prog_bot", "start_count", 4)
        state.progress_set("@prog_bot", "actions", "12")

        lines = scheduler._collect_progress_lines(state, ["@prog_bot"])
        assert len(lines) == 1
        assert "starts: 4" in lines[0]
        assert "actions: 12" in lines[0]
    finally:
        state.close()


def test_progress_monitor_runs_off_loop_and_teardown_drains_before_close(tmp_path, monkeypatch):
    state = State(tmp_path / "teardown_drain.db")
    writer = TimelineWriter(tmp_path / "tl.jsonl")
    in_thread = threading.Event()
    allow_finish = threading.Event()
    call_threads: list[int] = []
    close_order: list[str] = []

    def slow_collect(st, bots):
        call_threads.append(threading.get_ident())
        in_thread.set()
        allow_finish.wait(timeout=1.5)
        res = st.screens_all(bots[0])
        close_order.append("collect_done")
        return [f"ok:{len(res)}"]

    orig_close = state.close

    def tracked_close():
        close_order.append("state_close")
        orig_close()

    monkeypatch.setattr(scheduler, "_collect_progress_lines", slow_collect)
    monkeypatch.setattr(state, "close", tracked_close)

    class FakeClient:
        def remove_event_handler(self, _h):
            return None

        async def disconnect(self):
            return None

    async def scenario():
        loop_tid = threading.get_ident()
        progress_task = asyncio.create_task(scheduler._progress_monitor(state, ["@drain_bot"], interval=0.01))
        while not in_thread.is_set():
            await asyncio.sleep(0.005)
        assert call_threads and call_threads[0] != loop_tid

        teardown_task = asyncio.create_task(
            scheduler._teardown_scan(FakeClient(), progress_task, [], {}, [], [writer], state)
        )
        await asyncio.sleep(0.02)
        allow_finish.set()
        await teardown_task

    asyncio.run(scenario())
    assert close_order == ["collect_done", "state_close"]


def test_scheduler_dedupes_same_bot():
    from tg_flowmap.dast.scheduler import _dedupe_bots

    assert _dedupe_bots(["@a", "a", "@b", ""]) == ["@a", "@b"]
    assert _dedupe_bots([]) == []
    assert _dedupe_bots(["@A"]) == ["@a"]


def test_run_scan_no_duplicate_crawlers(cfg, state, tmp_path):
    from tg_flowmap.dast.scheduler import _dedupe_bots

    bots = ["@shop", "shop", "@SHOP"]
    deduped = _dedupe_bots(bots)
    assert len(deduped) == 1


def test_scheduler_feed_incoming_skips_outgoing():
    from tg_flowmap.dast.navigator import EventRouter
    from conftest import FakeMessage

    async def scenario():
        router = EventRouter()
        our_start = FakeMessage(1, "/start", out=True)
        our_reply = FakeMessage(2, "Мой ответ", out=True)
        bot_reply = FakeMessage(3, "Ответ бота", out=False)
        scheduler._feed_incoming(router, "new", our_start)
        scheduler._feed_incoming(router, "new", our_reply)
        scheduler._feed_incoming(router, "edit", our_reply)
        scheduler._feed_incoming(router, "new", bot_reply)
        return await router.wait_result(timeout=1, stabilization=0.02)

    primary, extras = asyncio.run(scenario())
    assert primary is not None
    assert primary[1].id == 3 and primary[1].out is False
    assert extras == []


def test_scheduler_telethon_handler_is_async():
    import inspect
    from tg_flowmap.dast.navigator import EventRouter
    from conftest import FakeMessage

    async def scenario():
        router = EventRouter()
        handler = scheduler._make_event_handler(router, "edit")
        assert inspect.iscoroutinefunction(handler)
        msg = FakeMessage(4, "Edited", out=False)
        await handler(type("Event", (), {"message": msg})())
        return await router.wait_result(timeout=1, stabilization=0.02)

    primary, extras = asyncio.run(scenario())
    assert primary is not None and primary[0] == "edit"
    assert primary[1].id == 4
    assert extras == []


def test_scheduler_completes_other_bot_after_crawler_failure(cfg, monkeypatch):
    """The real scheduler catches one child's error and waits for the other child."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    client = MagicMock()
    client.disconnect = AsyncMock()
    monkeypatch.setattr(scheduler, "create_client", AsyncMock(return_value=client))
    monkeypatch.setattr(scheduler, "ensure_authorized", AsyncMock(return_value=True))
    monkeypatch.setattr(
        scheduler,
        "_resolve_entity",
        AsyncMock(side_effect=[SimpleNamespace(id=111, bot=True), SimpleNamespace(id=222, bot=True)]),
    )
    monkeypatch.setattr(scheduler, "setup_logging", lambda **_: None)
    attempted = []
    cfg.max_parallel_bots = 2

    async def run_child(crawler, resume=False):
        attempted.append(crawler.context.bot)
        if crawler.context.bot == "@bot_err":
            raise RuntimeError("simulated crawler failure")
        await asyncio.sleep(0)
        crawler.context.state.set_bot_status(crawler.context.bot, "done")
        return "done"

    monkeypatch.setattr(scheduler.BotCrawler, "run", run_child)
    result = asyncio.run(scheduler.run_scan(cfg, ["@bot_err", "@bot_ok"]))

    assert result == {"@bot_err": "error", "@bot_ok": "done"}
    assert sorted(attempted) == ["@bot_err", "@bot_ok"]
    client.disconnect.assert_awaited_once()
    saved = State(cfg.db_path)
    try:
        assert saved.bot_info("@bot_err")["status"] == "error"
        assert saved.bot_info("@bot_ok")["status"] == "done"
    finally:
        saved.close()


def test_scheduler_rejects_non_bot_entity_without_sending_start(cfg, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    client = MagicMock()
    client.disconnect = AsyncMock()
    client.add_event_handler = MagicMock()
    monkeypatch.setattr(scheduler, "create_client", AsyncMock(return_value=client))
    monkeypatch.setattr(scheduler, "ensure_authorized", AsyncMock(return_value=True))
    monkeypatch.setattr(
        scheduler,
        "_resolve_entity",
        AsyncMock(side_effect=[SimpleNamespace(id=999, bot=False), SimpleNamespace(id=998)]),
    )
    monkeypatch.setattr(scheduler, "setup_logging", lambda **_: None)
    run_spy = AsyncMock(side_effect=AssertionError("BotCrawler.run must not be called for non-bot entities"))
    monkeypatch.setattr(scheduler.BotCrawler, "run", run_spy)

    result = asyncio.run(scheduler.run_scan(cfg, ["@regular_user", "@some_channel"]))

    assert result == {
        "@regular_user": "error: target is not a Telegram bot",
        "@some_channel": "error: target is not a Telegram bot",
    }
    client.add_event_handler.assert_not_called()
    run_spy.assert_not_called()
    saved = State(cfg.db_path)
    try:
        assert saved.bot_info("@regular_user")["status"] == "error"
        assert saved.bot_info("@some_channel")["status"] == "error"
    finally:
        saved.close()
