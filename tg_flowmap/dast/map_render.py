"""Visual map generation for crawled Telegram bot interfaces (map.html, map.svg, map.mmd)."""

from __future__ import annotations

import hashlib
import html
import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from tg_flowmap.core.fs_utils import atomic_write_text, escape_js_json

from .crawl_metadata import build_crawl_metadata
from .report_formatters import crawl_coverage_notice
from .state import State

_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "dast_map.html"


def build_map_payload(state: State, bot: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Projects persisted bot screens, message counts, buttons, and edges into diagram DTO lists."""
    screens = state.screens_all(bot)
    msg_counts = state.screen_message_counts(bot)
    buttons = state.buttons_all(bot)
    transitions = state.transitions_all(bot)
    edges = state.graph_edges_all(bot)
    actions = state.actions_all(bot)
    btns_by_screen: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for b in buttons:
        if b.get("screen_id"):
            btns_by_screen[b["screen_id"]].append(b)

    nodes = []
    for s in screens:
        sid = s["screen_id"]
        s_btns = btns_by_screen.get(sid, [])

        is_checkout = any(b.get("blocked_reason") for b in s_btns)
        is_input = bool(s.get("requires_input"))
        node_type = "blocked" if is_checkout else ("input" if is_input else "normal")

        raw_norm = s.get("text_norm") or ""
        preview_text = raw_norm[:40] + ("…" if len(raw_norm) > 40 else "")

        nodes.append({
            "id": sid,
            "label": f"{sid}\n{preview_text}",
            "text_norm": raw_norm,
            "fingerprint": s.get("fingerprint", ""),
            "depth_min": 0 if s.get("depth_min") is None else s.get("depth_min"),
            "requires_input": is_input,
            "type": node_type,
            "messages_count": msg_counts.get(sid, 0),
            "buttons": [
                {
                    "row": b.get("row"),
                    "col": b.get("col"),
                    "label": b.get("label", ""),
                    "button_type": b.get("button_type", ""),
                    "callback_hex": b.get("callback_hex"),
                    "callback_b64": b.get("callback_b64"),
                    "url": b.get("url"),
                    "blocked_reason": b.get("blocked_reason"),
                    "style_icon_id": b.get("style_icon_id"),
                }
                for b in s_btns
            ],
        })

    graph_edges = [
        {
            "source": e["source_screen_id"],
            "target": e["destination_screen_id"],
            "action_id": e["action_id"],
            "label": actions.get(e["action_id"], {}).get("label", e["action_id"]),
            "result_type": e.get("result_type", "edit"),
            "confidence": float(e["confidence"]) if e.get("confidence") is not None else 1.0,
            "is_stable": bool(e["is_stable"]) if e.get("is_stable") is not None else True,
            "observations_count": int(e["observations_count"]) if e.get("observations_count") is not None else 1,
        }
        for e in edges
    ]

    if not graph_edges:
        for t in transitions:
            if t.get("from_screen") and t.get("to_screen"):
                graph_edges.append({
                    "source": t["from_screen"],
                    "target": t["to_screen"],
                    "action_id": str(t.get("action_id") or t.get("button_rowid") or f"transition:{t['id']}"),
                    "label": t.get("action", "transition"),
                    "result_type": t.get("result_type", "edit"),
                    "confidence": 1.0,
                    "is_stable": True,
                    "observations_count": 1,
                })

    return nodes, graph_edges


def _render_map_html(
    bot: str,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    crawl_meta: dict[str, Any] | None = None,
) -> str:
    """Renders offline interactive HTML diagram using external dast_map.html template."""
    safe_bot = html.escape(bot)
    escaped_data = escape_js_json({"nodes": nodes, "edges": edges, "bot": bot})
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    notice = crawl_coverage_notice(crawl_meta)
    replacements = {
        "__CRAWL_NOTICE__": f'<p role="status">{html.escape(notice)}</p>' if notice else "",
        "__BOT_TITLE__": safe_bot,
        "__BOT_HEADING__": safe_bot,
        "__ESCAPED_DATA__": escaped_data,
    }
    pattern = re.compile("|".join(re.escape(key) for key in replacements))
    return pattern.sub(lambda match: replacements[match.group(0)], template)


def _render_map_svg(
    bot: str,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    crawl_meta: dict[str, Any] | None = None,
) -> str:
    """Generates a static SVG transition graph diagram."""
    node_map = {}
    cols = max(1, int(len(nodes) ** 0.5))
    width = max(800, cols * 240 + 200)
    rows = max(1, (len(nodes) + cols - 1) // cols)
    height = max(600, rows * 200 + 200)

    for i, n in enumerate(nodes):
        r = i // cols
        c = i % cols
        node_map[n["id"]] = (120 + c * 240, 100 + r * 200, n)

    svg_lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" style="background:#1e1e24;font-family:sans-serif;">',
        "<defs>",
        '  <marker id="arrow" viewBox="0 0 10 10" refX="22" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">',
        '    <path d="M 0 0 L 10 5 L 0 10 z" fill="#888899"/>',
        "  </marker>",
        "</defs>",
        f'<text x="20" y="35" fill="#ffffff" font-size="18" font-weight="bold">Карта интерфейса: {html.escape(bot)}</text>',
    ]
    if notice := crawl_coverage_notice(crawl_meta):
        svg_lines.append(f'<text x="20" y="54" fill="#ffb74d" font-size="12">{html.escape(notice)}</text>')
    svg_lines.append('<g id="edges">')

    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for edge in edges:
        groups[(edge["source"], edge["target"])].append(edge)
    for (source, target), group in groups.items():
        src = node_map.get(source)
        dst = node_map.get(target)
        if not src or not dst:
            continue
        x1, y1, _ = src
        x2, y2, _ = dst
        for index, edge in enumerate(group):
            if source == target:
                radius = 30 + 9 * index
                path = f"M {x1-10} {y1-12} C {x1-radius} {y1-radius} {x1+radius} {y1-radius} {x1+10} {y1-12}"
            else:
                dx, dy = x2 - x1, y2 - y1
                distance = math.hypot(dx, dy)
                spacing = min(24, 100 / len(group))
                offset = (index - (len(group) - 1) / 2) * spacing
                if (target, source) in groups:
                    offset += spacing * len(group) / 2
                cx = (x1 + x2) / 2 - dy / distance * offset
                cy = (y1 + y2) / 2 + dx / distance * offset
                path = f"M {x1} {y1} Q {cx:g} {cy:g} {x2} {y2}"
            color = "#666677" if edge.get("is_stable", True) else "#9C27B0"
            dash = ' stroke-dasharray="4"' if not edge.get("is_stable", True) else ""
            svg_lines.append(
                f'  <path d="{path}" fill="none" stroke="{color}" stroke-width="1.5"{dash} marker-end="url(#arrow)"/>'
            )

    svg_lines.append('</g>\n<g id="nodes">')
    for x, y, n in node_map.values():
        fill = "#FFC107" if n.get("requires_input") else ("#FF9800" if n.get("type") == "blocked" else "#4CAF50")
        label = html.escape(n["id"])
        text_preview = html.escape((n.get("text_norm") or "")[:20])
        svg_lines.append(f'  <g transform="translate({x},{y})">')
        svg_lines.append(f'    <circle r="16" fill="{fill}" stroke="#ffffff" stroke-width="2"/>')
        svg_lines.append(f'    <text y="28" fill="#e0e0e0" font-size="10" text-anchor="middle">{label}</text>')
        svg_lines.append(f'    <text y="40" fill="#888888" font-size="8" text-anchor="middle">{text_preview}</text>')
        svg_lines.append("  </g>")

    svg_lines.append("</g>\n</svg>")
    return "\n".join(svg_lines)


_MMD_ESCAPE_MAP = {
    "\\": "\\\\",
    '"': "'",
    "\r": "",
    "\n": " ",
    "\u2028": " ",
    "\u2029": " ",
    "%%": "% %",
    ";": "&#59;",
    "#": "&#35;",
    "`": "'",
    "{": "(",
    "}": ")",
    "|": "/",
    "[": "(",
    "]": ")",
    "<": "(",
    ">": ")",
}
_MMD_ESCAPE_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(_MMD_ESCAPE_MAP, key=len, reverse=True))
)


def _escape_mmd_text(raw: Any) -> str:
    if raw is None:
        return ""
    return _MMD_ESCAPE_RE.sub(lambda m: _MMD_ESCAPE_MAP[m.group(0)], str(raw))


_SAFE_MMD_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")
_MMD_RESERVED_IDS = frozenset({
    "end", "subgraph", "graph", "flowchart", "class", "classdef",
    "style", "click", "direction", "default", "linkstyle", "_crawl_notice",
})


def _safe_mmd_node_id(raw: object) -> str:
    text = str(raw if raw is not None else "")
    if (
        _SAFE_MMD_ID_RE.fullmatch(text)
        and text.lower() not in _MMD_RESERVED_IDS
        and not text.startswith("node_")
    ):
        return text
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_") or "node"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"node_{slug}_{digest}"


def _sanitize_mmd_comment(raw: Any) -> str:
    return (
        str(raw if raw is not None else "")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\u2028", " ")
        .replace("\u2029", " ")
        .replace("%%", "% %")
    )


def _render_map_mmd(
    bot: str,
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    crawl_meta: dict[str, Any] | None = None,
) -> str:
    """Generates a Mermaid transition diagram."""
    safe_bot_comment = _sanitize_mmd_comment(bot)
    lines = ["graph TD", f"  %% Bot interface map: {safe_bot_comment}"]
    if notice := crawl_coverage_notice(crawl_meta):
        safe_notice = _sanitize_mmd_comment(notice)
        lines.append(f"  %% {safe_notice}")
        lines.append(f'  _crawl_notice["{_escape_mmd_text(notice)}"]')
        lines.append("  style _crawl_notice fill:#422006,stroke:#f59e0b,color:#fed7aa")
    for n in nodes:
        sid = n["id"]
        node_id = _safe_mmd_node_id(sid)
        text_preview = _escape_mmd_text((n.get("text_norm") or "")[:25])
        lines.append(f'  {node_id}["{_escape_mmd_text(sid)}<br/>{text_preview}"]')

    for e in edges:
        src = _safe_mmd_node_id(e["source"])
        dst = _safe_mmd_node_id(e["target"])
        raw_lbl = e.get("label")
        label = _escape_mmd_text("" if raw_lbl is None else raw_lbl).strip() or "go"
        arrow = f'-.->|"recovery: {label}"|' if e.get("result_type") == "recovery" else f'-->|"{label}"|'
        lines.append(f"  {src} {arrow} {dst}")

    return "\n".join(lines)


def generate_maps(state: State, bot: str, output_dir: Path) -> dict[str, Path]:
    """Generates map.html, map.svg, and map.mmd for the specified bot."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    nodes, graph_edges = build_map_payload(state, bot)

    html_path = output_dir / "map.html"
    svg_path = output_dir / "map.svg"
    mmd_path = output_dir / "map.mmd"

    crawl_meta = build_crawl_metadata(state, bot)
    atomic_write_text(html_path, _render_map_html(bot, nodes, graph_edges, crawl_meta))
    atomic_write_text(svg_path, _render_map_svg(bot, nodes, graph_edges, crawl_meta))
    atomic_write_text(mmd_path, _render_map_mmd(bot, nodes, graph_edges, crawl_meta))

    return {"html": html_path, "svg": svg_path, "mmd": mmd_path}
