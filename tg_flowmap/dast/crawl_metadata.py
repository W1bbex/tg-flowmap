from __future__ import annotations

from typing import Any

from .state import State


def _parse_nonneg_int(raw: str) -> int | None:
    return int(raw) if raw.isascii() and raw.isdigit() else None


def _collect_incomplete_reasons(
    *,
    crawl_status: str,
    run_not_started: bool,
    aborted_by_limit: bool,
    limit_reason: str,
    truncated_by_depth: bool,
    frontier_remaining: int,
    unreachable_stale_actions: int,
    exhausted_actions: int,
) -> list[str]:
    checks = (
        (run_not_started, "run_not_started"),
        (aborted_by_limit, limit_reason),
        (truncated_by_depth, "max_depth"),
        (frontier_remaining > 0, "frontier_remaining"),
        (unreachable_stale_actions > 0, "stale_routes"),
        (exhausted_actions > 0, "action_exhausted"),
        (crawl_status != "done" and not aborted_by_limit, crawl_status),
    )
    return [reason for condition, reason in checks if condition]


def _format_exhausted_details(exhausted_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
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


def build_crawl_metadata(state: State, bot: str) -> dict[str, Any]:
    info = state.bot_info(bot) or {}
    crawl_status = str(info.get("status") or "unknown")
    frontier_remaining = state.frontier_active_count(bot)
    depth_limited_actions = _parse_nonneg_int(state.progress_get(bot, "depth_limited_actions", "0").strip()) or 0
    limit_reason = state.progress_get(bot, "limit_reason", "").strip()
    raw_run_started = state.progress_get(bot, "run_started", "").strip()
    run_actions = _parse_nonneg_int(state.progress_get(bot, "run_actions", "").strip())
    include_reply = state.progress_get(bot, "press_reply_keyboard", "").strip() != "0"
    unreachable_stale_actions = state.unreachable_stale_actions_count(bot, include_reply=include_reply)
    exhausted_rows = state.exhausted_actions_list(bot, include_reply=include_reply)
    exhausted_actions = len(exhausted_rows)
    truncated_by_depth = depth_limited_actions > 0 or limit_reason == "max_depth"
    aborted_by_limit = limit_reason in ("max_actions_per_bot", "max_restarts_per_bot")
    incomplete_reasons = _collect_incomplete_reasons(
        crawl_status=crawl_status,
        run_not_started=(raw_run_started == "0"),
        aborted_by_limit=aborted_by_limit,
        limit_reason=limit_reason,
        truncated_by_depth=truncated_by_depth,
        frontier_remaining=frontier_remaining,
        unreachable_stale_actions=unreachable_stale_actions,
        exhausted_actions=exhausted_actions,
    )
    crawl_meta: dict[str, Any] = {
        "status": crawl_status,
        "complete": not incomplete_reasons,
        "frontier_remaining": frontier_remaining,
        "depth_limited_actions": depth_limited_actions,
        "unreachable_stale_actions": unreachable_stale_actions,
        "exhausted_actions": exhausted_actions,
    }
    if incomplete_reasons:
        crawl_meta["incomplete_reasons"] = incomplete_reasons
    if exhausted_rows:
        crawl_meta["exhausted_action_details"] = _format_exhausted_details(exhausted_rows)
    if raw_run_started in ("0", "1"):
        crawl_meta["run_started"] = raw_run_started == "1"
    if run_actions is not None:
        crawl_meta["run_actions"] = run_actions
    if limit_reason:
        crawl_meta["limit_reason"] = limit_reason
    err = info.get("error") or info.get("last_error")
    if err:
        crawl_meta["error"] = str(err)
    return crawl_meta
