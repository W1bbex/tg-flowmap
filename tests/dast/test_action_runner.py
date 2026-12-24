"""Focused behavioral tests for `tg_flowmap.dast.action_runner` edge and failure paths."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tg_flowmap.dast.action_runner import ActionRunner, _is_back_action
from tg_flowmap.dast.config import Config
from tg_flowmap.dast.crawler_context import CrawlerContext
from tg_flowmap.dast.models import ButtonRef, PressOutcome, ScreenRef
from tg_flowmap.dast.navigation_executor import StepExecutionResult
from tg_flowmap.dast.navigation_graph import EdgeInfo, NavigationGraph
from tg_flowmap.dast.route_planner import RoutePlanner
from tg_flowmap.dast.state import State


def _build_runner(tmp_path, *, executor=None, recovery=None, observer=None, safety=None):
    cfg = Config(root=tmp_path, max_replans_per_target=1, max_depth=3, max_actions_per_bot=50)
    state = State(tmp_path / "ar.db")
    state.register_bot("@ar_bot")
    graph = NavigationGraph("@ar_bot", state=state)
    planner = RoutePlanner("@ar_bot", graph)
    ctx = CrawlerContext(
        cfg=cfg,
        state=state,
        logger=SimpleNamespace(start_action=AsyncMock(), finish_action=AsyncMock()),
        safety=safety,
        navigator=AsyncMock(),
        manual_answers={},
        bot="@ar_bot",
        media_dir=None,
        volatile=[],
        graph=graph,
        planner=planner,
        executor=executor or SimpleNamespace(execute_action_by_id=AsyncMock()),
    )
    obs = observer or SimpleNamespace(observe_outcome_for_step=AsyncMock(return_value=(None, None, None)))
    rec = recovery or SimpleNamespace(maybe_answer_input=AsyncMock())
    return ActionRunner(ctx, obs, rec), state


def test_is_back_action_fallback_without_safety_filter(tmp_path) -> None:
    runner, state = _build_runner(tmp_path, safety=None)
    try:
        assert _is_back_action(runner.ctx, " Назад ") is True
        assert _is_back_action(runner.ctx, "Каталог") is False
    finally:
        state.close()


def test_direct_action_missing_msg_and_blocked_failure(tmp_path) -> None:
    runner, state = _build_runner(tmp_path)
    try:
        ctx = runner.ctx
        state.upsert_screen("@ar_bot", "s1", "fp1", 0, "Menu", False)
        rowid = state.insert_message(
            SimpleNamespace(
                bot="@ar_bot", chat_id=1, message_id=10, version=1, event_type="new",
                captured_at="2026-01-01T00:00:00+00:00", raw_text="Menu", html="Menu",
                date=None, edit_date=None, reply_to_msg_id=None, has_force_reply=False,
                emojis=[], entities=[], media=[],
            ),
            "s1",
        )
        btn = ButtonRef(0, 0, "Open", "callback", callback_data=b"open")
        btn2 = ButtonRef(0, 1, "Pay", "callback", callback_data=b"pay")
        btn3 = ButtonRef(0, 2, "Retry", "callback", callback_data=b"retry")
        state.insert_buttons("@ar_bot", "s1", rowid, [btn, btn2, btn3], ["fp_open", "fp_pay", "fp_retry"])
        state.insert_button_instances("@ar_bot", "s1", rowid, [btn, btn2, btn3])
        acts = {a["label"]: a["action_id"] for a in state.actions_for_screen("@ar_bot", "s1")}
        act_open_id = acts["Open"]
        act_pay_id = acts["Pay"]
        act_retry_id = acts["Retry"]

        asyncio.run(runner.execute_direct_action("s1", ""))
        assert state.errors_list("@ar_bot") == []

        ctx.current_screen_id = "s1"
        ctx.current_msg = None
        asyncio.run(runner.execute_direct_action("s1", act_open_id))
        assert any(e["kind"] == "action_no_current_msg" for e in state.errors_list("@ar_bot"))

        runner._handle_failed_direct_action("s1", act_pay_id, "button_blocked_by_safety: danger")
        assert ctx.action_retries.get(act_pay_id) is None
        assert state.actions_all("@ar_bot")[act_pay_id]["explored"] == 1

        runner._handle_failed_direct_action("s1", act_retry_id, "PEER_ID_BLOCKED")
        assert any(
            e["kind"] == "action_exhausted" and "PEER_ID_BLOCKED" in e["message"]
            for e in state.errors_list("@ar_bot")
        )
        assert state.actions_all("@ar_bot")[act_retry_id]["exhausted_reason"] == "action_exhausted:PEER_ID_BLOCKED"
    finally:
        state.close()


def test_local_edge_outcome_answer_only_and_mismatch_handling(tmp_path) -> None:
    runner, state = _build_runner(tmp_path)
    try:
        ctx = runner.ctx
        state.upsert_screen("@ar_bot", "s1", "fp1", 0, "Home", False)
        state.upsert_screen("@ar_bot", "s2", "fp2", 1, "Shop", False)
        state.upsert_screen("@ar_bot", "s3", "fp3", 1, "Other", False)
        edge_self = EdgeInfo("s1", "act_toast", "s1")
        edge_move = EdgeInfo("s1", "act_shop", "s2")
        ctx.graph.record_transition("s1", "act_shop", "s2")

        res_bad = StepExecutionResult(
            success=True,
            outcome=PressOutcome(kind="error", message=None),
            actual_screen_ref=None,
            reason="no_valid_response",
        )
        assert runner._commit_local_edge_outcome(edge_self, {"button_type": "callback"}, 1, res_bad) is False

        res_mismatch = StepExecutionResult(
            success=True,
            outcome=PressOutcome(kind="edit", message=object()),
            actual_screen_ref=ScreenRef("s3", "fp3", 1, False),
            nav_msg=object(),
            nav_rowid=None,
            reason="success",
        )
        assert runner._commit_local_edge_outcome(edge_move, {"button_type": "callback", "label": "Shop"}, 1, res_mismatch) is False
        assert ctx.current_screen_id == "s3"
        assert ctx.graph.edges[("s1", "act_shop", "s2")].is_stable is False
        assert any(r["screen_id"] == "s3" for r in state.routes_all("@ar_bot"))

        # Early return when current screen does not match edge source
        ctx.current_screen_id = "s9"
        assert asyncio.run(runner.execute_local_path([edge_move])) is False
    finally:
        state.close()
