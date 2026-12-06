from __future__ import annotations

import asyncio
import threading
import time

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
