from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from tg_flowmap.core.models import BotMap, Button, Edge, Issue, Keyboard, MessageNode
from tg_flowmap.core.routes import RouteKind
from tg_flowmap.sast.decorator_filters import callback_is_dynamic, callback_matches_route
from tg_flowmap.sast.linter import (
    ROOT_NODE_IDS,
    base_route_id,
    compute_map_stats,
    lint_button,
    lint_dangling_handlers,
    lint_duplicate_screens,
    lint_incomplete_coverage,
    lint_no_sources,
    lint_orphan_commands,
    lint_skipped_files,
    lint_skipped_directories,
)

_BACK_TEXT_KEYWORDS = (
    "назад", "back", "«", "‹", "↩", "отмена", "cancel", "закрыть", "close", "выход", "меню"
)


_BACK_WORDS = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in _BACK_TEXT_KEYWORDS if k.isalnum()) + r")\b")
_BACK_SYMBOLS = tuple(k for k in _BACK_TEXT_KEYWORDS if not k.isalnum())


_BACK_CB_SEGMENT_RE = re.compile(
    r"(?:^|[:_-])(?:back|close|dismiss|cancel|return|exit|home|menu|main_menu|root_menu)(?:$|[:_-])"
    r"|(?:^|[:_-])back_"
    r"|(?:^|[:_-])no$"
)
_ROOT_KB_KEYWORDS = (
    "main_menu",
    "mainmenu",
    "root_menu",
    "start_menu",
    "hub_root",
    "root_kb",
    "start_stop",
)


def _is_back_label(text: str) -> bool:
    return bool(_BACK_WORDS.search(text.lower())) or any(symbol in text for symbol in _BACK_SYMBOLS)


KeyboardKey = Tuple[str, str, Optional[int]]


def _keyboard_def_key(kb: Optional[Keyboard]) -> Optional[KeyboardKey]:
    if not kb or not getattr(kb, "name", None):
        return None
    return (kb.name, getattr(kb, "source_file", ""), getattr(kb, "line_number", None))




class GraphAnalyzer:
    """Resolves navigation edges across parsed handlers/keyboards and runs SAST lint passes."""

    def __init__(
        self,
        nodes: Dict[str, MessageNode],
        keyboards: Mapping[str, Keyboard],
        screen_aliases: Optional[Dict[str, str]] = None,
        hub_return_nodes: Optional[Set[str]] = None,
        registered_commands: Optional[Set[str]] = None,
        has_set_my_commands: bool = False,
        skipped_files: Optional[List[Tuple[Path, str]]] = None,
        ambiguous_menu_commands: bool = False,
        no_python_sources: bool = False,
        target_path: Optional[Path] = None,
        skipped_directories: Optional[List[Tuple[Path, str]]] = None,
        definite_menu_commands: Optional[Set[str]] = None,
        has_bot_signals: bool = False,
        unparsed_registrations: Optional[List[Tuple[Path, int, str]]] = None,
        discovered_callbacks: Optional[Set[Tuple[str, bool]]] = None,
    ):
        self.nodes = nodes
        self.keyboards = keyboards
        self.screen_aliases = screen_aliases or {}
        self.hub_return_nodes = hub_return_nodes or set()
        self.registered_commands = set(registered_commands) if registered_commands else set()
        self.has_set_my_commands = has_set_my_commands
        self.skipped_files = skipped_files or []
        self.skipped_directories = skipped_directories or []
        self.ambiguous_menu_commands = ambiguous_menu_commands
        self.definite_menu_commands = set(definite_menu_commands or ())
        self.no_python_sources = no_python_sources
        self.target_path = target_path
        self.has_bot_signals = has_bot_signals
        self.unparsed_registrations = unparsed_registrations or []
        self.discovered_callbacks = set(discovered_callbacks or ())
        self.edges: List[Edge] = []
        self.issues: List[Issue] = []

    def _collect_root_keyboard_names(self) -> Set[KeyboardKey]:
        root_kbs: Set[KeyboardKey] = set()
        for root_id in (*ROOT_NODE_IDS, "cb:hub:root"):
            node = self.nodes.get(root_id)
            kb_key = _keyboard_def_key(node.keyboard if node else None)
            if kb_key is not None:
                root_kbs.add(kb_key)
        return root_kbs

    def _resolve_reply_button_edge(self, node_id: str, node: MessageNode, btn: Button) -> bool:
        if btn.unverified or btn.request_kind is not None:
            return False
        if not (node.keyboard and getattr(node.keyboard, "keyboard_type", "inline") == "reply" and btn.text):
            return False
        btn_is_back = _is_back_label(btn.text)
        raw_text = btn.text
        stripped_text = raw_text.strip()

        def _match_targets(text_val: str) -> dict[str, bool]:
            if not text_val:
                return {}
            kinds: tuple[RouteKind, ...] = ("command", "text") if text_val.startswith("/") else ("text",)
            found = {
                nid: all(route.match != "exact" for route in matches)
                for nid, screen in self.nodes.items()
                if (matches := [route for kind in kinds for route in screen.route_patterns(kind) if route.matches(text_val)])
            }
            alias_cands = (f"cmd:{text_val}", f"txt:{text_val}") if text_val.startswith("/") else (f"txt:{text_val}",)
            for candidate in alias_cands:
                alias = self.screen_aliases.get(candidate)
                if alias in self.nodes and alias not in found:
                    found[alias] = False
            return found

        targets = _match_targets(raw_text)
        if not targets and stripped_text != raw_text:
            targets = _match_targets(stripped_text)

        if not targets:
            btn.dead_end = True
            btn_source = (
                node.keyboard.source_file
                if (btn.line_number and node.keyboard and getattr(node.keyboard, "source_file", None))
                else node.source_file
            )
            self.issues.append(
                Issue(
                    severity="warning",
                    issue_type="dead_end",
                    message=f"Reply-кнопка '{raw_text}' не имеет обработчика в коде.",
                    node_id=node_id,
                    source_file=btn_source,
                    line_number=btn.line_number or node.line_number,
                )
            )
            return False

        unscoped_handlers: set[tuple[str, str | int]] = set()
        handlers_by_scope: dict[str, set[tuple[str, str | int]]] = {}
        for nid in targets:
            screen = self.nodes.get(nid)
            hkey = (
                (screen.source_file, screen.handler_id or screen.line_number or nid)
                if screen
                else ("", nid)
            )
            scope = (screen.state_scope or "").strip() if screen else ""
            if scope:
                handlers_by_scope.setdefault(scope, set()).add(hkey)
            else:
                unscoped_handlers.add(hkey)

        ambiguous = len(unscoped_handlers) > 1 or any(len(h) > 1 for h in handlers_by_scope.values())
        if ambiguous:
            self.issues.append(Issue(
                severity="warning",
                issue_type="ambiguous_reply_route",
                message=f"Reply-кнопка '{btn.text}' подходит сразу под несколько обработчиков: {', '.join(sorted(targets))}",
                node_id=node_id,
                source_file=node.keyboard.source_file or node.source_file,
                line_number=btn.line_number or node.line_number,
            ))
        for target, is_pattern in targets.items():
            self.edges.append(Edge(
                from_node_id=node_id,
                to_node_id=target,
                button_text=btn.text,
                callback_data=btn.text,
                is_back=btn_is_back,
                status="dynamic" if ambiguous or is_pattern else "ok",
            ))
        base_src_id = base_route_id(node)
        has_non_self_target = any(
            t != node_id and base_route_id(self.nodes[t]) != base_src_id
            for t in targets
            if t in self.nodes
        )
        return has_non_self_target and btn_is_back and base_src_id not in ROOT_NODE_IDS

    def _resolve_node_edges(
        self,
        node_id: str,
        node: MessageNode,
        root_keyboards: Set[KeyboardKey],
    ) -> bool:
        if not node.keyboard:
            return False

        base_node_id = base_route_id(node)
        has_back_button = False
        for btn in node.keyboard.all_buttons():
            button_issues = lint_button(btn, node)
            self.issues.extend(button_issues)
            if any(issue.issue_type == "invalid_button" for issue in button_issues):
                continue

            if btn.url:
                self.edges.append(
                    Edge(
                        from_node_id=node_id,
                        to_node_id=f"url:{btn.url}",
                        button_text=btn.text,
                        callback_data=btn.url,
                        is_back=False,
                        status="url",
                    )
                )
                continue

            if btn.web_app:
                self.edges.append(
                    Edge(
                        from_node_id=node_id,
                        to_node_id=f"web_app:{btn.web_app}",
                        button_text=btn.text,
                        callback_data=btn.web_app,
                        is_back=False,
                        status="web_app",
                    )
                )
                continue

            if not btn.callback_data:
                if btn.unverified or btn.request_kind is not None:
                    continue
                if self._resolve_reply_button_edge(node_id, node, btn):
                    has_back_button = True
                continue

            cb = btn.callback_data
            cb_low = cb.lower()
            btn_text = btn.text or ""
            is_back = (
                _is_back_label(btn_text or "")
                or cb_low in ("menu", "main", "home", "root", "back", "close", "dismiss", "cancel", "exit")
                or any(cb_low.endswith(s) for s in ("_close", "_cancel", "_back", "_exit", "_no"))
                or _BACK_CB_SEGMENT_RE.search(cb_low) is not None
            )
            for target_node_id, status in self._resolve_targets(
                cb,
                btn.callback_dynamic,
                structured_static_route=btn.callback_structured_route,
            ):
                if (
                    is_back
                    and base_node_id not in ("cb:menu", "cmd:/start", "cb:start")
                    and target_node_id is not None
                    and target_node_id != node_id
                    and target_node_id in self.nodes
                    and base_route_id(self.nodes[target_node_id]) != base_node_id
                ):
                    has_back_button = True
                self.edges.append(
                    Edge(
                        from_node_id=node_id,
                        to_node_id=target_node_id,
                        button_text=btn.text,
                        callback_data=cb,
                        is_back=is_back,
                        status=status,
                    )
                )
                if status == "dead_end":
                    btn.dead_end = True
                    btn_source = (
                        node.keyboard.source_file
                        if (btn.line_number and node.keyboard and getattr(node.keyboard, "source_file", None))
                        else node.source_file
                    )
                    self.issues.append(
                        Issue(
                            severity="error",
                            issue_type="dead_end",
                            message=f"Кнопка '{btn.text}' ведёт на коллбек '{cb}', для которого нет обработчика в коде!",
                            node_id=node_id,
                            source_file=btn_source,
                            line_number=btn.line_number or node.line_number,
                        )
                    )

        return has_back_button

    def _lint_missing_back(
        self,
        root_keyboards: Set[KeyboardKey],
        explicit_back_nodes: Set[str],
    ) -> None:
        from collections import deque

        adj: Dict[str, Set[str]] = {}
        incoming_sources: Dict[str, Set[str]] = {}
        for edge in self.edges:
            if (
                edge.status not in ("ok", "dynamic")
                or edge.to_node_id is None
                or edge.to_node_id not in self.nodes
                or edge.from_node_id not in self.nodes
            ):
                continue
            src_base = base_route_id(self.nodes[edge.from_node_id])
            dst_base = base_route_id(self.nodes[edge.to_node_id])
            if src_base == dst_base:
                continue
            adj.setdefault(src_base, set()).add(dst_base)
            incoming_sources.setdefault(dst_base, set()).add(src_base)

        depths: Dict[str, int] = {}
        queue: deque[str] = deque()
        for nid, node in self.nodes.items():
            base = base_route_id(node)
            kb_key = _keyboard_def_key(node.keyboard)
            is_root_kb = (
                kb_key is not None
                and node.keyboard is not None
                and (kb_key in root_keyboards or any(k in node.keyboard.name.lower() for k in _ROOT_KB_KEYWORDS))
            )
            if base in ROOT_NODE_IDS or is_root_kb:
                if base not in depths:
                    depths[base] = 0
                    queue.append(base)
        while queue:
            cur = queue.popleft()
            d = depths[cur]
            for nxt in adj.get(cur, ()):
                if nxt not in depths:
                    depths[nxt] = d + 1
                    queue.append(nxt)

        nodes_with_kb: Set[str] = {
            base_route_id(n) for n in self.nodes.values() if n.keyboard and n.keyboard.rows
        }

        for node_id, node in self.nodes.items():
            if not node.keyboard:
                continue
            base_node_id = base_route_id(node)
            kb_key = _keyboard_def_key(node.keyboard)
            is_root_kb = False
            if kb_key is not None and node.keyboard is not None:
                is_root_kb = kb_key in root_keyboards or any(k in node.keyboard.name.lower() for k in _ROOT_KB_KEYWORDS)
            if base_node_id in ROOT_NODE_IDS or is_root_kb:
                continue

            has_back = node_id in explicit_back_nodes
            if not has_back:
                src_depth = depths.get(base_node_id)
                for dst_base in adj.get(base_node_id, ()):
                    if dst_base in ROOT_NODE_IDS:
                        has_back = True
                        break
                    dst_depth = depths.get(dst_base)
                    if src_depth is not None and dst_depth is not None and dst_depth < src_depth:
                        has_back = True
                        break
                    if dst_base in incoming_sources.get(base_node_id, ()):
                        has_back = True
                        break
                    if (
                        len(incoming_sources.get(dst_base, ())) >= 3
                        and dst_base in nodes_with_kb
                        and (dst_depth is not None and (src_depth is None or dst_depth <= src_depth))
                    ):
                        has_back = True
                        break

            if not has_back:
                self.issues.append(
                    Issue(
                        severity="warning",
                        issue_type="missing_back",
                        message=f"В экране '{node.title}' нет кнопки возврата (« Назад / В меню »). Пользователь может оказаться в тупике.",
                        node_id=node_id,
                        source_file=node.source_file,
                        line_number=node.line_number,
                    )
                )

    def _connect_hub_returns(self) -> None:
        hub_target = "cb:menu" if "cb:menu" in self.nodes else "cmd:/start"
        if hub_target not in self.nodes:
            return
        for ret_id in self.hub_return_nodes:
            if ret_id in self.nodes and not any(
                e.from_node_id == ret_id and e.to_node_id == hub_target for e in self.edges
            ):
                self.edges.append(
                    Edge(
                        from_node_id=ret_id,
                        to_node_id=hub_target,
                        button_text="В меню",
                        callback_data="menu",
                        is_back=True,
                        status="ok",
                    )
                )

    def build_map(self) -> BotMap:
        """Builds full BotMap graph and collects SAST lint issues and statistics."""
        self.edges.clear()
        self.issues.clear()
        self.issues.extend(lint_skipped_files(self.skipped_files))
        self.issues.extend(lint_skipped_directories(self.skipped_directories))
        self.issues.extend(lint_no_sources(self.no_python_sources, self.target_path))
        self.issues.extend(
            lint_incomplete_coverage(
                self.nodes,
                has_bot_signals=self.has_bot_signals,
                unparsed_registrations=self.unparsed_registrations,
                no_python_sources=self.no_python_sources,
                target_path=self.target_path,
            )
        )

        root_keyboards = self._collect_root_keyboard_names()
        explicit_back_nodes: Set[str] = set()
        mapped_nodes = dict(self.nodes)
        for node_id, node in self.nodes.items():
            if node.keyboard is None:
                continue
            # Dead-end flags belong to this map, not the parser or earlier builds.
            rows = [[replace(btn, dead_end=False) for btn in row] for row in node.keyboard.rows]
            mapped_nodes[node_id] = replace(node, keyboard=replace(node.keyboard, rows=rows))
            if self._resolve_node_edges(node_id, mapped_nodes[node_id], root_keyboards):
                explicit_back_nodes.add(node_id)

        self._connect_hub_returns()
        self._lint_missing_back(root_keyboards, explicit_back_nodes)
        self.issues.extend(
            lint_dangling_handlers(
                self.nodes,
                self.edges,
                self.keyboards,
                discovered_callbacks=self.discovered_callbacks,
                has_incomplete_coverage=bool(self.unparsed_registrations),
            )
        )
        self.issues.extend(lint_duplicate_screens(self.nodes))
        self.issues.extend(
            lint_orphan_commands(
                self.nodes,
                self.registered_commands,
                self.has_set_my_commands,
                ambiguous_menu_commands=self.ambiguous_menu_commands,
                definite_menu_commands=self.definite_menu_commands,
                unparsed_registrations=bool(self.unparsed_registrations),
                has_partial_handlers=any(getattr(n, "has_partial_filter", False) for n in self.nodes.values()),
            )
        )

        stats = compute_map_stats(mapped_nodes, self.edges, self.issues)
        return BotMap(
            nodes=mapped_nodes,
            edges=list(self.edges),
            issues=list(self.issues),
            stats=stats,
        )

    def _resolve_targets(
        self,
        cb: str,
        dynamic: bool | None = None,
        *,
        structured_static_route: bool = False,
    ) -> List[Tuple[str, str]]:
        is_dynamic = callback_is_dynamic(cb, dynamic)
        targets = {
            nid: all(route.match != "exact" for route in matches)
            for nid, node in self.nodes.items()
            if (matches := [r for r in node.route_patterns("callback") if callback_matches_route(cb, r, is_dynamic)])
        }
        if targets:
            ambiguous = len(targets) > 1
            return [(nid, "dynamic" if ambiguous or is_pattern else "ok") for nid, is_pattern in targets.items()]
        if is_dynamic and not structured_static_route:
            return [(f"dynamic:{cb}", "dynamic")]
        return [(f"unresolved:{cb}", "dead_end")]

    def _resolve_target(self, cb: str) -> Tuple[str, str]:
        return self._resolve_targets(cb)[0]
