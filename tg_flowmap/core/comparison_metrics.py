"""Pure metric and schema adaptation for comparison snapshots."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any


def _is_dast_nodes_dict(data: dict[str, Any]) -> bool:
    nodes_val = data.get("nodes")
    if not isinstance(nodes_val, dict):
        return False
    if "crawl_meta" in data:
        return True
    if isinstance(data.get("stats"), dict) or isinstance(data.get("issues"), list):
        return False
    dict_items = [v for v in nodes_val.values() if isinstance(v, dict)]
    if not dict_items:
        return isinstance(data.get("edges"), list)
    has_sast_marker = any("keyboard" in v or "trigger_type" in v or "node_type" in v for v in dict_items)
    has_dast_marker = any(
        "buttons" in v or "depth_min" in v or "screen_id" in v or "text_normalized" in v
        for v in dict_items
    )
    return has_dast_marker and not has_sast_marker


def _is_dast_graph_snapshot(data: dict[str, Any]) -> bool:
    return (
        isinstance(data.get("nodes"), list)
        or _is_dast_nodes_dict(data)
        or isinstance(data.get("screens"), (list, dict))
    )


def _first_not_none(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        val = mapping.get(key)
        if val is not None:
            return val
    return default


def _count_node_keyboard_buttons(node: dict[str, Any]) -> int:
    kb = node.get("keyboard")
    if not isinstance(kb, dict):
        return 0
    rows = kb.get("rows")
    if not isinstance(rows, (list, tuple)):
        return 0
    return sum(len(row) for row in rows if isinstance(row, (list, tuple)))


def issue_type_of(issue: Any) -> str:
    """Extracts normalized issue_type from either a dict snapshot or an Issue object."""
    if isinstance(issue, dict):
        return str(issue.get("issue_type") or "")
    return str(getattr(issue, "issue_type", "") or "")


def extract_sast_screens(bot_map: Any) -> list[dict[str, Any]]:
    """Projects a SAST BotMap's nodes into the comparison/LLM export screen format."""
    return [
        {
            "screen_id": nid,
            "title": node.title,
            "buttons": [b.text for b in node.keyboard.all_buttons()] if node.keyboard else [],
        }
        for nid, node in bot_map.nodes.items()
    ]


def _count_issue_type(issues: Any, issue_type: str) -> int:
    return sum(1 for iss in issues if issue_type_of(iss) == issue_type)


def _bot_map_metrics(screens_count: int, buttons_count: int, issues: Any) -> dict[str, Any]:
    return {
        "screens_count": screens_count,
        "buttons_count": buttons_count,
        "dead_ends": _count_issue_type(issues, "dead_end"),
        "missing_back": _count_issue_type(issues, "missing_back"),
        "max_depth": "AST Static",
    }


def count_dast_buttons(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> int:
    """Counts edges as a fallback for graphs saved without button metadata."""
    if any("buttons" in node and isinstance(node.get("buttons"), list) for node in nodes):
        return sum(len(btns) for node in nodes if isinstance((btns := node.get("buttons")), list))
    return len(edges) if isinstance(edges, list) else 0


def collect_dast_schema_warnings(data: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    raw_summary = data.get("summary")
    if "summary" in data and raw_summary is not None and not isinstance(raw_summary, dict):
        warnings.append("Некорректный тип поля `summary`: ожидался JSON-объект.")
    elif isinstance(raw_summary, dict):
        for key in ("screens_count", "total_screens", "screens", "buttons_count", "total_buttons", "buttons", "dead_ends", "missing_back", "max_depth"):
            val = raw_summary.get(key)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
                warnings.append(f"Некорректное значение `summary.{key}` ({val!r}): ожидалось целое число >= 0.")
        raw_nodes = data.get("nodes") if "nodes" in data else data.get("screens")
        if isinstance(raw_nodes, (list, dict)):
            actual_screens = len(raw_nodes)
            sum_screens = _first_not_none(raw_summary, "screens_count", "total_screens", "screens")
            if isinstance(sum_screens, int) and not isinstance(sum_screens, bool) and sum_screens != actual_screens:
                warnings.append(
                    f"Противоречие в снимке: `summary` указывает {sum_screens} экранов, но фактически найдено {actual_screens}."
                )
    raw_meta = data.get("crawl_meta")
    if "crawl_meta" in data and raw_meta is not None and not isinstance(raw_meta, dict):
        warnings.append("Некорректный тип поля `crawl_meta`: ожидался JSON-объект.")
    elif isinstance(raw_meta, dict):
        comp = raw_meta.get("complete")
        if "complete" in raw_meta and comp is not None and not isinstance(comp, bool):
            warnings.append("Некорректный тип поля `crawl_meta.complete`: ожидалось булево значение.")
    return warnings


def extract_metrics_from_bot_map(bot_map: Any) -> dict[str, Any]:
    """Extracts normalized metrics from a SAST BotMap object or dict."""
    if hasattr(bot_map, "nodes"):
        buttons_count = sum(
            len(n.keyboard.all_buttons())
            for n in bot_map.nodes.values()
            if n.keyboard
        )
        return _bot_map_metrics(len(bot_map.nodes), buttons_count, bot_map.issues)
    if isinstance(bot_map, dict):
        raw_nodes = bot_map.get("nodes")
        nodes = raw_nodes if isinstance(raw_nodes, (dict, list)) else {}
        raw_issues = bot_map.get("issues")
        issues = raw_issues if isinstance(raw_issues, list) else []
        node_iterable = nodes.values() if isinstance(nodes, dict) else nodes
        buttons_count = sum(
            _count_node_keyboard_buttons(n)
            for n in node_iterable
            if isinstance(n, dict)
        )
        return _bot_map_metrics(len(nodes), buttons_count, issues)
    return {"screens_count": 0, "buttons_count": 0, "dead_ends": 0, "missing_back": 0, "max_depth": "N/A"}


def extract_metrics_from_dast(dast_summary: dict[str, Any]) -> dict[str, Any]:
    """Extracts normalized metrics from DAST scan result or state summary."""
    raw_summary = dast_summary.get("summary") if isinstance(dast_summary, dict) else None
    summary = (
        raw_summary
        if isinstance(raw_summary, dict)
        else (dast_summary if isinstance(dast_summary, dict) else {})
    )
    return {
        "screens_count": _first_not_none(summary, "screens_count", "total_screens", "screens", default=0),
        "buttons_count": _first_not_none(summary, "buttons_count", "total_buttons", "buttons", default=0),
        "dead_ends": summary.get("dead_ends"),
        "missing_back": summary.get("missing_back"),
        "max_depth": summary.get("max_depth"),
    }


def _extract_metrics_from_dast_graph(data: dict[str, Any]) -> dict[str, Any]:
    raw_nodes = data.get("nodes") if data.get("nodes") is not None else data.get("screens")
    nodes_seq = raw_nodes.values() if isinstance(raw_nodes, dict) else (raw_nodes or [])
    nodes = [n for n in nodes_seq if isinstance(n, dict)]
    edges = data.get("edges") or []
    return extract_metrics_from_dast_graph(data, nodes, edges)


def extract_metrics_from_dast_graph(
    data: dict[str, Any], nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
) -> dict[str, Any]:
    raw_summary = data.get("summary")
    summary = raw_summary if isinstance(raw_summary, dict) else {}

    def _valid_int(v: Any) -> int | None:
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

    buttons = _valid_int(_first_not_none(summary, "buttons_count", "total_buttons", "buttons"))
    depth = _valid_int(summary.get("max_depth"))
    if depth is None:
        depth = max((n["depth"] for n in nodes if type(n.get("depth")) is int and n["depth"] >= 0), default=None)
    screens_sum = _valid_int(_first_not_none(summary, "screens_count", "total_screens", "screens"))
    return {
        "screens_count": screens_sum if screens_sum is not None else len(nodes),
        "buttons_count": count_dast_buttons(nodes, edges) if buttons is None else buttons,
        "dead_ends": _valid_int(summary.get("dead_ends")),
        "missing_back": _valid_int(summary.get("missing_back")),
        "max_depth": depth,
    }


def extract_snapshot_metrics(
    data: Any,
    *,
    bot_map_extractor: Callable[[Any], dict[str, Any]] = extract_metrics_from_bot_map,
    dast_extractor: Callable[[Any], dict[str, Any]] = extract_metrics_from_dast,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        return bot_map_extractor(data) if hasattr(data, "nodes") else dast_extractor(data)
    raw_metrics = data.get("metrics")
    if isinstance(raw_metrics, dict):
        return {str(k): v for k, v in raw_metrics.items()}
    if _is_dast_graph_snapshot(data):
        return _extract_metrics_from_dast_graph(data)
    if isinstance(data.get("summary"), dict):
        summary = data["summary"]
        s_screens = _first_not_none(summary, "screens_count", "total_screens", "screens")
        s_buttons = _first_not_none(summary, "buttons_count", "total_buttons", "buttons")
        if (s_screens is None or s_buttons is None) and ("nodes" in data or "screens" in data):
            fallback = bot_map_extractor(data) if "nodes" in data else {}
            return {
                "screens_count": s_screens if s_screens is not None else fallback.get("screens_count", 0),
                "buttons_count": s_buttons if s_buttons is not None else fallback.get("buttons_count", 0),
                "dead_ends": summary["dead_ends"] if summary.get("dead_ends") is not None else fallback.get("dead_ends"),
                "missing_back": summary["missing_back"] if summary.get("missing_back") is not None else fallback.get("missing_back"),
                "max_depth": summary["max_depth"] if summary.get("max_depth") is not None else fallback.get("max_depth"),
            }
        return dast_extractor(summary)
    if "nodes" in data:
        extracted = bot_map_extractor(data)
        if extracted:
            return extracted
    return dast_extractor(data)
