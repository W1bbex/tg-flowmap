"""Crawl artifact exporters: graph.json, report.md, messages.json, callbacks.json, previews, and maps."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from tg_flowmap.core.fs_utils import atomic_write_text, safe_bot_slug
from .config import Config
from .map_render import generate_maps
from .models import ButtonRef
from .report_formatters import (
    PRICE_WORDS_HINT,
    format_report_markdown,
    render_screen_preview_html,
    render_tree,
)
from .state import State
from .utf16 import utf16_length, utf16_slice

__all__ = [
    "PRICE_WORDS_HINT",
    "build_callbacks_json",
    "build_graph",
    "build_report_md",
    "generate_reports",
    "render_tree",
    "write_previews",
]


def _write_json(path: Path, data) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _routes_export(state: State, bot: str) -> list[dict]:
    out = []
    for r in state.routes_all(bot):
        path = []
        for step in r["path"]:
            s = dict(step)
            if s.get("step_type") == "text":
                s["text"] = "[hidden]"
            path.append(s)
        out.append({
            "route_id": r["route_id"],
            "screen_id": r["screen_id"],
            "parent_route": r["parent_route"],
            "depth": r["depth"],
            "status": r["status"],
            "path": path,
        })
    return out


def _clip_entities_to_text(entities: list[dict], text: str) -> list[dict]:
    max_u16 = utf16_length(text)
    if max_u16 <= 0 or not entities:
        return []
    clipped: list[dict] = []
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        offset = ent.get("offset")
        length = ent.get("length")
        if type(offset) is not int or type(length) is not int or length <= 0:
            continue
        if offset >= max_u16 or offset + length <= 0:
            continue
        start = max(0, offset)
        end = min(max_u16, offset + length)
        new_len = end - start
        if new_len <= 0:
            continue
        item = dict(ent)
        item["offset"] = start
        item["length"] = new_len
        if "utf16_offset" in item:
            item["utf16_offset"] = start
        if start != offset or new_len != length:
            sliced = utf16_slice(text, start, new_len)
            if "text" in item:
                item["text"] = sliced
            if item.get("symbol") is not None:
                item["symbol"] = sliced
        clipped.append(item)
    return clipped


def build_graph(state: State, bot: str) -> dict:
    screens = state.screens_all(bot)
    texts = state.screen_texts_map(bot)
    buttons = state.buttons_all(bot)
    latest_details = state.latest_messages_details_map(bot)
    by_screen: dict[str, list[dict]] = defaultdict(list)
    for b in buttons:
        by_screen[b["screen_id"]].append(b)

    nodes = []
    for s in screens:
        sid = s["screen_id"]
        msg = latest_details.get(sid)
        raw_text = msg.get("raw_text") if msg is not None else texts.get(sid)
        exported_text = (raw_text or "")[:2000]
        nodes.append({
            "id": sid,
            "bot": bot,
            "text": exported_text,
            "entities": _clip_entities_to_text((msg or {}).get("entities", []), exported_text),
            "buttons": [
                {
                    "row": b["row"],
                    "col": b["col"],
                    "label": b["label"],
                    "button_type": b["button_type"],
                    "callback_data": b["callback_b64"],
                    "callback_hex": b["callback_hex"],
                    "url": b["url"],
                    "blocked_reason": b["blocked_reason"],
                    "style": {
                        "bg_primary": bool(b.get("style_bg_primary")),
                        "bg_success": bool(b.get("style_bg_success")),
                        "bg_danger": bool(b.get("style_bg_danger")),
                        "icon_document_id": b.get("style_icon_id"),
                        "requires_password": bool(b.get("style_requires_password")),
                    },
                }
                for b in by_screen.get(sid, [])
            ],
            "media": (msg or {}).get("media", []),
            "requires_input": bool(s["requires_input"]),
            "depth": s["depth_min"],
        })
    edges: list[dict] = []
    seen_edges: set[tuple[Any, ...]] = set()
    for t in state.transitions_all(bot):
        if not t["from_screen"]:
            continue
        edge_key = (t["from_screen"], t["to_screen"], t["action"], t["action_type"], t["result_type"])
        if edge_key in seen_edges:
            continue
        seen_edges.add(edge_key)
        edges.append({
            "from": t["from_screen"],
            "to": t["to_screen"],
            "action": t["action"],
            "action_type": t["action_type"],
            "result_type": t["result_type"],
        })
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
    truncated_by_depth = depth_limited_actions > 0 or limit_reason == "max_depth"
    aborted_by_limit = limit_reason in ("max_actions_per_bot", "max_restarts_per_bot")
    run_not_started = raw_run_started == "0"
    crawl_meta: dict[str, Any] = {
        "status": crawl_status,
        "complete": (
            crawl_status == "done"
            and frontier_remaining == 0
            and not truncated_by_depth
            and not aborted_by_limit
            and not run_not_started
        ),
        "frontier_remaining": frontier_remaining,
        "depth_limited_actions": depth_limited_actions,
    }
    if raw_run_started in ("0", "1"):
        crawl_meta["run_started"] = raw_run_started == "1"
    if raw_run_actions.isascii() and raw_run_actions.isdigit():
        crawl_meta["run_actions"] = int(raw_run_actions)
    if limit_reason:
        crawl_meta["limit_reason"] = limit_reason
    if info.get("last_error"):
        crawl_meta["error"] = str(info["last_error"])

    return {
        "nodes": nodes,
        "edges": edges,
        "routes": _routes_export(state, bot),
        "crawl_meta": crawl_meta,
    }


def build_callbacks_json(state: State, bot: str) -> list[dict]:
    trans_by_btn_action = state.transitions_by_button_and_action_id(bot)
    trans_unkeyed_by_btn = state.transitions_unkeyed_by_button_rowid(bot)
    out = []
    for c in state.callbacks_all(bot):
        row = {
            "bot": bot,
            "from_screen": c.get("from_screen_id"),
            "button": c.get("label"),
            "callback_data_b64": c.get("callback_b64"),
            "callback_data_hex": c.get("callback_hex"),
            "action_id": c["action_id"],
            "answer": c["answer_message"],
            "alert": bool(c["is_alert"]),
            "url": c["url"],
            "cache_time": c["cache_time"],
            "duration_ms": c["duration_ms"],
            "exception": c["exception"],
        }
        if c["raw_json"]:
            try:
                row["raw"] = json.loads(c["raw_json"])
            except json.JSONDecodeError:
                row["raw"] = None
        aid = str(c.get("action_id") or "").strip()
        btn_rowid = c.get("button_rowid")
        t = trans_by_btn_action.get((int(btn_rowid), aid)) if (btn_rowid is not None and aid) else None
        if t is None and btn_rowid is not None:
            t = trans_unkeyed_by_btn.get(int(btn_rowid))
        if t:
            row["next_screen"] = t["to_screen"]
            row["result"] = t["result_type"]
        out.append(row)
    return out


def build_report_md(cfg: Config, state: State, bot: str) -> str:
    screens = state.screens_all(bot)
    transitions = state.transitions_all(bot)
    routes = state.routes_all(bot)
    buttons = state.buttons_all(bot)
    texts = state.screen_texts_map(bot)
    metrics = state.metrics_all(bot)
    actions_total = int(state.progress_get(bot, "actions", str(metrics.get("telegram_actions", 0))) or 0)
    starts_total = metrics.get("start_count", int(state.progress_get(bot, "start_count", "0") or 0))
    premium_by_screen = state.screen_premium_emojis(bot)
    versions_by_screen = state.screen_message_versions_map(bot)
    media_by_screen = state.screen_media_rows_map(bot)

    return format_report_markdown(
        bot=bot,
        screens=screens,
        transitions=transitions,
        routes=routes,
        buttons=buttons,
        texts=texts,
        metrics=metrics,
        actions_total=actions_total,
        starts_total=starts_total,
        premium_by_screen=premium_by_screen,
        versions_by_screen=versions_by_screen,
        media_by_screen=media_by_screen,
        price_re=cfg.compiled_price(),
    )


def write_previews(cfg: Config, state: State, bot: str, bot_dir: Path) -> None:
    preview_dir = bot_dir / "screenshots_or_previews"
    preview_dir.mkdir(parents=True, exist_ok=True)
    texts = state.screen_texts_map(bot)
    buttons_by_screen: dict[str, dict[int, list[ButtonRef]]] = defaultdict(lambda: defaultdict(list))
    for b in state.buttons_all(bot):
        b_ref = ButtonRef(
            row=b["row"],
            col=b["col"],
            label=b["label"] or "",
            button_type=b["button_type"] or "other",
            url=b["url"],
            blocked_reason=b["blocked_reason"],
        )
        buttons_by_screen[b["screen_id"]][b_ref.row].append(b_ref)
    for s in state.screens_all(bot):
        sid = s["screen_id"]
        html_doc = render_screen_preview_html(
            bot=bot,
            screen_id=sid,
            depth=s["depth_min"],
            text=texts.get(sid) or "(пусто)",
            button_rows=buttons_by_screen.get(sid, {}),
        )
        atomic_write_text(preview_dir / f"{sid}.html", html_doc)


def generate_reports(cfg: Config, state: State, bot: str) -> dict[str, Path]:
    safe_bot = safe_bot_slug(bot)
    bot_dir = cfg.output_dir / safe_bot
    bot_dir.mkdir(parents=True, exist_ok=True)

    _write_json(bot_dir / "graph.json", build_graph(state, bot))
    _write_json(bot_dir / "messages.json", state.messages_all(bot))
    _write_json(bot_dir / "callbacks.json", build_callbacks_json(state, bot))
    _write_json(bot_dir / "premium_emojis.json", {
        "documents": state.emoji_documents_all(bot),
        "occurrences": state.emoji_occurrences_all(bot),
    })
    if cfg.export_timeline_json:
        timeline = state.timeline_all(bot)
        for row in timeline:
            raw_payload = row.pop("payload_json", None)
            try:
                row["payload"] = json.loads(raw_payload or "null")
            except (json.JSONDecodeError, TypeError):
                row["payload"] = raw_payload
        _write_json(bot_dir / "timeline.json", timeline)

    atomic_write_text(bot_dir / "report.md", build_report_md(cfg, state, bot))

    errs = state.errors_list(bot, limit=10000)
    err_lines = [
        "\t".join([
            str(e["ts"]),
            str(e["kind"]),
            (e["message"] or "").replace("\r", " ").replace("\n", "\\n").replace("\t", " "),
            (e["context"] or "").replace("\r", " ").replace("\n", "\\n").replace("\t", " "),
        ])
        for e in reversed(errs)
    ]
    atomic_write_text(bot_dir / "errors.log", "\n".join(err_lines))

    write_previews(cfg, state, bot, bot_dir)
    maps = generate_maps(state, bot, bot_dir)

    return {
        "graph": bot_dir / "graph.json",
        "report": bot_dir / "report.md",
        "messages": bot_dir / "messages.json",
        "callbacks": bot_dir / "callbacks.json",
        "premium_emojis": bot_dir / "premium_emojis.json",
        "errors": bot_dir / "errors.log",
        "map_html": maps["html"],
        "map_svg": maps["svg"],
        "map_mmd": maps["mmd"],
    }
