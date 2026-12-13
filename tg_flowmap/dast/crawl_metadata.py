from __future__ import annotations

from typing import Any

from .state import State


def build_crawl_metadata(state: State, bot: str) -> dict[str, Any]:
    info = state.bot_info(bot) or {}
    crawl_status = str(info.get("status") or "unknown")
    frontier_remaining = state.frontier_active_count(bot)
    raw_depth_limited = state.progress_get(bot, "depth_limited_actions", "0").strip()
    depth_limited_actions = (
        int(raw_depth_limited)
        if raw_depth_limited.isascii() and raw_depth_limited.isdigit()
        else 0
    )
    limit_reason = state.progress_get(bot, "limit_reason", "").strip()
    raw_run_started = state.progress_get(bot, "run_started", "").strip()
    raw_run_actions = state.progress_get(bot, "run_actions", "").strip()
    include_reply = state.progress_get(bot, "press_reply_keyboard", "").strip() != "0"
    unreachable_stale_actions = state.unreachable_stale_actions_count(bot, include_reply=include_reply)
    exhausted_rows = state.exhausted_actions_list(bot, include_reply=include_reply)
    exhausted_actions = len(exhausted_rows)
    truncated_by_depth = depth_limited_actions > 0 or limit_reason == "max_depth"
    aborted_by_limit = limit_reason in ("max_actions_per_bot", "max_restarts_per_bot")
    run_not_started = raw_run_started == "0"
    incomplete_reasons: list[str] = []
    if run_not_started:
        incomplete_reasons.append("run_not_started")
    if aborted_by_limit:
        incomplete_reasons.append(limit_reason)
    if truncated_by_depth:
        incomplete_reasons.append("max_depth")
    if frontier_remaining > 0:
        incomplete_reasons.append("frontier_remaining")
    if unreachable_stale_actions > 0:
        incomplete_reasons.append("stale_routes")
    if exhausted_actions > 0:
        incomplete_reasons.append("action_exhausted")
    if crawl_status != "done" and not aborted_by_limit:
        incomplete_reasons.append(crawl_status)

    crawl_meta: dict[str, Any] = {
        "status": crawl_status,
        "complete": (
            crawl_status == "done"
            and frontier_remaining == 0
            and not truncated_by_depth
            and not aborted_by_limit
            and not run_not_started
            and unreachable_stale_actions == 0
            and exhausted_actions == 0
        ),
        "frontier_remaining": frontier_remaining,
        "depth_limited_actions": depth_limited_actions,
        "unreachable_stale_actions": unreachable_stale_actions,
        "exhausted_actions": exhausted_actions,
    }
    if incomplete_reasons:
        crawl_meta["incomplete_reasons"] = incomplete_reasons
    if exhausted_rows:
        crawl_meta["exhausted_action_details"] = [
            {
                "action_id": row["action_id"],
                "screen_id": row["source_screen_id"],
                "label": row["label"],
                "button_type": row["button_type"],
                "attempts": int(row.get("exhausted_attempts") or 0),
                "reason": row["exhausted_reason"],
            }
            for row in exhausted_rows
        ]
    if raw_run_started in ("0", "1"):
        crawl_meta["run_started"] = raw_run_started == "1"
    if raw_run_actions.isascii() and raw_run_actions.isdigit():
        crawl_meta["run_actions"] = int(raw_run_actions)
    if limit_reason:
        crawl_meta["limit_reason"] = limit_reason
    err = info.get("error") or info.get("last_error")
    if err:
        crawl_meta["error"] = str(err)

    return crawl_meta
