from __future__ import annotations

import re
from collections import deque

from tg_flowmap.core.models import Edge, Issue, Keyboard, MessageNode

ROOT_NODE_IDS = ("cb:menu", "cmd:/start", "cb:start", "cmd:/menu")
_ROOT_KB_KEYWORDS = (
    "main_menu", "mainmenu", "root_menu", "start_menu", "hub_root", "root_kb", "start_stop",
)
_ROOT_KB_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:" + "|".join(re.escape(k) for k in _ROOT_KB_KEYWORDS) + r")(?:$|[^a-z0-9])"
)
KeyboardKey = tuple[str, str, int | None]


def base_route_id(node: MessageNode) -> str:
    if node.routes is not None:
        return f"{node.id.partition(':')[0]}:{node.trigger_pattern}"
    return re.sub(r"#\d+$", "", node.id)


def keyboard_def_key(kb: Keyboard | None) -> KeyboardKey | None:
    if not kb or not getattr(kb, "name", None):
        return None
    return (kb.name, getattr(kb, "source_file", ""), getattr(kb, "line_number", None))


def collect_root_keyboard_names(nodes: dict[str, MessageNode]) -> set[KeyboardKey]:
    root_kbs: set[KeyboardKey] = set()
    for root_id in (*ROOT_NODE_IDS, "cb:hub:root"):
        node = nodes.get(root_id)
        kb_key = keyboard_def_key(node.keyboard if node else None)
        if kb_key is not None:
            root_kbs.add(kb_key)
    return root_kbs


def _is_root_screen(node: MessageNode, root_keyboards: set[KeyboardKey]) -> bool:
    if base_route_id(node) in ROOT_NODE_IDS:
        return True
    kb_key = keyboard_def_key(node.keyboard)
    if kb_key is not None and node.keyboard is not None:
        return kb_key in root_keyboards or _ROOT_KB_RE.search(node.keyboard.name.lower()) is not None
    return False


def _build_route_adjacency(
    nodes: dict[str, MessageNode],
    edges: list[Edge],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    adj: dict[str, set[str]] = {}
    incoming_sources: dict[str, set[str]] = {}
    for edge in edges:
        if (
            edge.status not in ("ok", "dynamic")
            or edge.to_node_id is None
            or edge.to_node_id not in nodes
            or edge.from_node_id not in nodes
        ):
            continue
        src_base = base_route_id(nodes[edge.from_node_id])
        dst_base = base_route_id(nodes[edge.to_node_id])
        if src_base == dst_base:
            continue
        adj.setdefault(src_base, set()).add(dst_base)
        incoming_sources.setdefault(dst_base, set()).add(src_base)
    return adj, incoming_sources


def _compute_root_depths(
    nodes: dict[str, MessageNode],
    adj: dict[str, set[str]],
    root_keyboards: set[KeyboardKey],
) -> dict[str, int]:
    depths: dict[str, int] = {}
    queue: deque[str] = deque()
    for node in nodes.values():
        base = base_route_id(node)
        if _is_root_screen(node, root_keyboards) and base not in depths:
            depths[base] = 0
            queue.append(base)
    while queue:
        cur = queue.popleft()
        depth = depths[cur]
        for nxt in adj.get(cur, ()):
            if nxt not in depths:
                depths[nxt] = depth + 1
                queue.append(nxt)
    return depths


def _has_structural_back_edge(
    base_node_id: str,
    adj: dict[str, set[str]],
    incoming_sources: dict[str, set[str]],
    depths: dict[str, int],
    nodes_with_kb: set[str],
) -> bool:
    src_depth = depths.get(base_node_id)
    for dst_base in adj.get(base_node_id, ()):
        if dst_base in ROOT_NODE_IDS:
            return True
        dst_depth = depths.get(dst_base)
        if src_depth is not None and dst_depth is not None and dst_depth < src_depth:
            return True
        if (
            dst_base in incoming_sources.get(base_node_id, ())
            and src_depth is not None
            and dst_depth is not None
            and dst_depth < src_depth
        ):
            return True
        if (
            len(incoming_sources.get(dst_base, ())) >= 3
            and dst_base in nodes_with_kb
            and (dst_depth is not None and (src_depth is None or dst_depth <= src_depth))
        ):
            return True
    return False


def lint_missing_back(
    nodes: dict[str, MessageNode],
    edges: list[Edge],
    root_keyboards: set[KeyboardKey],
    explicit_back_nodes: set[str],
) -> list[Issue]:
    """Reports non-root keyboard screens lacking an explicit or structural back navigation edge."""
    adj, incoming_sources = _build_route_adjacency(nodes, edges)
    depths = _compute_root_depths(nodes, adj, root_keyboards)
    nodes_with_kb = {base_route_id(n) for n in nodes.values() if n.keyboard and n.keyboard.rows}
    issues: list[Issue] = []

    for node_id, node in nodes.items():
        if not node.keyboard or _is_root_screen(node, root_keyboards):
            continue
        base_node_id = base_route_id(node)
        if node_id in explicit_back_nodes or _has_structural_back_edge(
            base_node_id, adj, incoming_sources, depths, nodes_with_kb
        ):
            continue
        issues.append(
            Issue(
                severity="warning",
                issue_type="missing_back",
                message=(
                    f"В экране '{node.title}' нет кнопки возврата (« Назад / В меню »). "
                    f"Пользователь может оказаться в тупике."
                ),
                node_id=node_id,
                source_file=node.source_file,
                line_number=node.line_number,
            )
        )
    return issues
