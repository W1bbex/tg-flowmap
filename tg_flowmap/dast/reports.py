"""Crawl artifact exporters: graph.json, report.md, messages.json, callbacks.json, previews, and maps."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from tg_flowmap.core.fs_utils import atomic_write_text, safe_bot_slug

from .config import Config
from .crawl_metadata import build_crawl_metadata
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


def _write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _routes_export(state: State, bot: str) -> list[dict[str, Any]]:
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


def _clip_single_entity(ent: Any, text: str, max_u16: int) -> dict[str, Any] | None:
    if not isinstance(ent, dict):
        return None
    offset = ent.get("offset")
    length = ent.get("length")
    if type(offset) is not int or type(length) is not int or length <= 0:
        return None
    if offset >= max_u16 or offset + length <= 0:
        return None
    start = max(0, offset)
    new_len = min(max_u16, offset + length) - start
    if new_len <= 0:
        return None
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
    return item


def _clip_entities_to_text(entities: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    max_u16 = utf16_length(text)
    if max_u16 <= 0 or not entities:
        return []
    clipped: list[dict[str, Any]] = []
    for ent in entities:
        item = _clip_single_entity(ent, text, max_u16)
        if item is not None:
            clipped.append(item)
    return clipped


def build_graph(state: State, bot: str) -> dict[str, Any]:
    screens = state.screens_all(bot)
    texts = state.screen_texts_map(bot)
    buttons = state.buttons_all(bot)
    latest_details = state.latest_messages_details_map(bot)
    by_screen: dict[str, list[dict[str, Any]]] = defaultdict(list)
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
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[Any, ...]] = set()
    for t in state.transitions_all(bot):
        if not t["from_screen"]:
            continue
        edge_key = (
            t["from_screen"], t["to_screen"], t["action"], t["action_type"],
            t["result_type"], t.get("button_rowid"), t.get("action_id"),
        )
        if edge_key in seen_edges:
            continue
        seen_edges.add(edge_key)
        edges.append({
            "from": t["from_screen"],
            "to": t["to_screen"],
            "action": t["action"],
            "action_type": t["action_type"],
            "result_type": t["result_type"],
            "button_rowid": t.get("button_rowid"),
            "action_id": t.get("action_id"),
        })
    return {
        "nodes": nodes,
        "edges": edges,
        "routes": _routes_export(state, bot),
        "crawl_meta": build_crawl_metadata(state, bot),
    }


def build_callbacks_json(state: State, bot: str) -> list[dict[str, Any]]:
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


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _clean_log_field(val: Any) -> str:
    return str(val if val is not None else "").replace("\r", " ").replace("\n", "\\n").replace("\t", " ")


def build_report_md(cfg: Config, state: State, bot: str) -> str:
    screens = state.screens_all(bot)
    transitions = state.transitions_all(bot)
    routes = state.routes_all(bot)
    buttons = state.buttons_all(bot)
    texts = state.screen_texts_map(bot)
    metrics = state.metrics_all(bot)
    raw_tg_actions = metrics.get("telegram_actions")
    actions_total = _safe_int(
        state.progress_get(bot, "actions", str(_safe_int(raw_tg_actions, 0))),
        _safe_int(raw_tg_actions, 0),
    )
    raw_starts = metrics.get("start_count")
    starts_total = (
        _safe_int(raw_starts, 0)
        if raw_starts is not None
        else _safe_int(state.progress_get(bot, "start_count", "0"), 0)
    )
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
        crawl_meta=build_crawl_metadata(state, bot),
    )


def write_previews(
    cfg: Config, state: State, bot: str, bot_dir: Path, *, previous_ids: frozenset[str] = frozenset()
) -> None:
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
    preview_names = set()
    for s in state.screens_all(bot):
        sid = s["screen_id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", sid):
            raise ValueError(f"Недопустимый идентификатор экрана: {sid!r}")
        html_doc = render_screen_preview_html(
            bot=bot,
            screen_id=sid,
            depth=s["depth_min"],
            text=texts.get(sid) or "(пусто)",
            button_rows=buttons_by_screen.get(sid, {}),
        )
        atomic_write_text(preview_dir / f"{sid}.html", html_doc)
        preview_names.add(f"{sid}.html")
    for path in preview_dir.glob("*.html"):
        if path.name not in preview_names and (
            path.stem in previous_ids or re.fullmatch(r"s_[0-9a-f]{16}", path.stem)
        ):
            path.unlink(missing_ok=True)


def generate_reports(cfg: Config, state: State, bot: str) -> dict[str, Path]:
    safe_bot = safe_bot_slug(bot)
    bot_dir = cfg.output_dir / safe_bot
    bot_dir.mkdir(parents=True, exist_ok=True)

    graph_path = bot_dir / "graph.json"
    try:
        previous_graph = json.loads(graph_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        previous_graph = None
    previous_nodes = previous_graph.get("nodes") if isinstance(previous_graph, dict) else None
    previous_ids = frozenset(
        node["id"] for node in previous_nodes
        if isinstance(node, dict) and isinstance(node.get("id"), str)
    ) if isinstance(previous_nodes, list) else frozenset()
    graph = build_graph(state, bot)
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
    else:
        (bot_dir / "timeline.json").unlink(missing_ok=True)

    atomic_write_text(bot_dir / "report.md", build_report_md(cfg, state, bot))

    errs = state.errors_list(bot, limit=10000)
    err_lines = [
        "\t".join([
            _clean_log_field(e["ts"]),
            _clean_log_field(e["kind"]),
            _clean_log_field(e["message"]),
            _clean_log_field(e["context"]),
        ])
        for e in reversed(errs)
    ]
    atomic_write_text(bot_dir / "errors.log", "\n".join(err_lines))

    write_previews(cfg, state, bot, bot_dir, previous_ids=previous_ids)
    maps = generate_maps(state, bot, bot_dir)
    _write_json(graph_path, graph)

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
