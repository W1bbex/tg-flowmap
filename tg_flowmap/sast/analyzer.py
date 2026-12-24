from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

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
    lint_skipped_directories,
    lint_skipped_files,
)
from tg_flowmap.sast.missing_back_linter import (
    KeyboardKey,
    collect_root_keyboard_names,
    lint_missing_back,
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


def _is_back_label(text: str) -> bool:
    return bool(_BACK_WORDS.search(text.lower())) or any(symbol in text for symbol in _BACK_SYMBOLS)


def _is_back_callback(btn: Button, cb: str) -> bool:
    cb_low = cb.lower()
    return (
        _is_back_label(btn.text or "")
        or cb_low in ("menu", "main", "home", "root", "back", "close", "dismiss", "cancel", "exit")
        or any(cb_low.endswith(s) for s in ("_close", "_cancel", "_back", "_exit", "_no"))
        or _BACK_CB_SEGMENT_RE.search(cb_low) is not None
    )


def _btn_source_file(btn: Button, node: MessageNode) -> str:
    if btn.line_number and node.keyboard and getattr(node.keyboard, "source_file", None):
        return node.keyboard.source_file
    return node.source_file


class GraphAnalyzer:
    """Resolves navigation edges across parsed handlers/keyboards and runs SAST lint passes."""

    def __init__(
        self,
        nodes: dict[str, MessageNode],
        keyboards: Mapping[str, Keyboard],
        screen_aliases: dict[str, str] | None = None,
        hub_return_nodes: set[str] | None = None,
        registered_commands: set[str] | None = None,
        has_set_my_commands: bool = False,
        skipped_files: list[tuple[Path, str]] | None = None,
        ambiguous_menu_commands: bool = False,
        no_python_sources: bool = False,
        target_path: Path | None = None,
        skipped_directories: list[tuple[Path, str]] | None = None,
        definite_menu_commands: set[str] | None = None,
        has_bot_signals: bool = False,
        unparsed_registrations: list[tuple[Path, int, str]] | None = None,
        discovered_callbacks: set[tuple[str, bool]] | None = None,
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
        self.edges: list[Edge] = []
        self.issues: list[Issue] = []

    def _match_reply_targets(self, text_val: str) -> dict[str, bool]:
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

    def _reply_route_is_ambiguous(self, targets: dict[str, bool]) -> bool:
        unscoped_handlers: set[tuple[str, str | int]] = set()
        handlers_by_scope: dict[str, set[tuple[str, str | int]]] = {}
        for nid in targets:
            screen = self.nodes.get(nid)
            hkey = (screen.source_file, screen.handler_id or screen.line_number or nid) if screen else ("", nid)
            scope = (screen.state_scope or "").strip() if screen else ""
            if scope:
                handlers_by_scope.setdefault(scope, set()).add(hkey)
            else:
                unscoped_handlers.add(hkey)
        return len(unscoped_handlers) > 1 or any(len(h) > 1 for h in handlers_by_scope.values())

    def _resolve_reply_button_edge(self, node_id: str, node: MessageNode, btn: Button) -> bool:
        if btn.unverified or btn.request_kind is not None:
            return False
        if not (node.keyboard and getattr(node.keyboard, "keyboard_type", "inline") == "reply" and btn.text):
            return False
        btn_is_back = _is_back_label(btn.text)
        raw_text = btn.text
        targets = self._match_reply_targets(raw_text)
        if not targets and raw_text.strip() != raw_text:
            targets = self._match_reply_targets(raw_text.strip())

        if not targets:
            btn.dead_end = True
            self.issues.append(
                Issue(
                    severity="warning",
                    issue_type="dead_end",
                    message=f"Reply-кнопка '{raw_text}' не имеет обработчика в коде.",
                    node_id=node_id,
                    source_file=_btn_source_file(btn, node),
                    line_number=btn.line_number or node.line_number,
                )
            )
            return False

        ambiguous = self._reply_route_is_ambiguous(targets)
        if ambiguous:
            self.issues.append(
                Issue(
                    severity="warning",
                    issue_type="ambiguous_reply_route",
                    message=f"Reply-кнопка '{btn.text}' подходит сразу под несколько обработчиков: {', '.join(sorted(targets))}",
                    node_id=node_id,
                    source_file=node.keyboard.source_file or node.source_file,
                    line_number=btn.line_number or node.line_number,
                )
            )
        for target, is_pattern in targets.items():
            self.edges.append(
                Edge(
                    from_node_id=node_id,
                    to_node_id=target,
                    button_text=btn.text,
                    callback_data=btn.text,
                    is_back=btn_is_back,
                    status="dynamic" if ambiguous or is_pattern else "ok",
                )
            )
        base_src_id = base_route_id(node)
        has_non_self_target = any(
            t != node_id and base_route_id(self.nodes[t]) != base_src_id for t in targets if t in self.nodes
        )
        return has_non_self_target and btn_is_back and base_src_id not in ROOT_NODE_IDS

    def _emit_callback_targets(self, node_id: str, node: MessageNode, btn: Button, base_node_id: str) -> bool:
        cb = btn.callback_data
        if not cb:
            return False
        has_back = False
        is_back = _is_back_callback(btn, cb)
        for target_node_id, status in self._resolve_targets(
            cb, btn.callback_dynamic, structured_static_route=btn.callback_structured_route
        ):
            if (
                is_back
                and base_node_id not in ("cb:menu", "cmd:/start", "cb:start")
                and target_node_id != node_id
                and target_node_id in self.nodes
                and base_route_id(self.nodes[target_node_id]) != base_node_id
            ):
                has_back = True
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
                self.issues.append(
                    Issue(
                        severity="error",
                        issue_type="dead_end",
                        message=f"Кнопка '{btn.text}' ведёт на коллбек '{cb}', для которого нет обработчика в коде!",
                        node_id=node_id,
                        source_file=_btn_source_file(btn, node),
                        line_number=btn.line_number or node.line_number,
                    )
                )
        return has_back

    def _resolve_node_edges(
        self,
        node_id: str,
        node: MessageNode,
        root_keyboards: set[KeyboardKey],
    ) -> bool:
        if not node.keyboard:
            return False
        del root_keyboards
        base_node_id = base_route_id(node)
        has_back_button = False
        for btn in node.keyboard.all_buttons():
            button_issues = lint_button(btn, node)
            self.issues.extend(button_issues)
            if any(issue.issue_type == "invalid_button" for issue in button_issues):
                continue
            if btn.url:
                self.edges.append(
                    Edge(from_node_id=node_id, to_node_id=f"url:{btn.url}", button_text=btn.text,
                         callback_data=btn.url, is_back=False, status="url")
                )
            elif btn.web_app:
                self.edges.append(
                    Edge(from_node_id=node_id, to_node_id=f"web_app:{btn.web_app}", button_text=btn.text,
                         callback_data=btn.web_app, is_back=False, status="web_app")
                )
            elif not btn.callback_data:
                if not btn.unverified and btn.request_kind is None and self._resolve_reply_button_edge(node_id, node, btn):
                    has_back_button = True
            elif self._emit_callback_targets(node_id, node, btn, base_node_id):
                has_back_button = True
        return has_back_button

    def _connect_hub_returns(self) -> None:
        hub_target = "cb:menu" if "cb:menu" in self.nodes else "cmd:/start"
        if hub_target not in self.nodes:
            return
        for ret_id in self.hub_return_nodes:
            if ret_id in self.nodes and not any(
                e.from_node_id == ret_id and e.to_node_id == hub_target for e in self.edges
            ):
                self.edges.append(
                    Edge(from_node_id=ret_id, to_node_id=hub_target, button_text="В меню",
                         callback_data="menu", is_back=True, status="ok")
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

        root_keyboards = collect_root_keyboard_names(self.nodes)
        explicit_back_nodes: set[str] = set()
        mapped_nodes = dict(self.nodes)
        for node_id, node in self.nodes.items():
            if node.keyboard is None:
                continue
            rows = [[replace(btn, dead_end=False) for btn in row] for row in node.keyboard.rows]
            mapped_nodes[node_id] = replace(node, keyboard=replace(node.keyboard, rows=rows))
            if self._resolve_node_edges(node_id, mapped_nodes[node_id], root_keyboards):
                explicit_back_nodes.add(node_id)

        self._connect_hub_returns()
        self.issues.extend(lint_missing_back(self.nodes, self.edges, root_keyboards, explicit_back_nodes))
        incomplete_coverage = bool(
            self.unparsed_registrations or self.skipped_files or self.skipped_directories
        )
        self.issues.extend(
            lint_dangling_handlers(
                self.nodes, self.edges, self.keyboards,
                discovered_callbacks=self.discovered_callbacks,
                has_incomplete_coverage=incomplete_coverage,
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
                unparsed_registrations=incomplete_coverage,
                has_partial_handlers=any(getattr(n, "has_partial_filter", False) for n in self.nodes.values()),
            )
        )

        stats = compute_map_stats(mapped_nodes, self.edges, self.issues)
        return BotMap(nodes=mapped_nodes, edges=list(self.edges), issues=list(self.issues), stats=stats)

    def _resolve_targets(
        self,
        cb: str,
        dynamic: bool | None = None,
        *,
        structured_static_route: bool = False,
    ) -> list[tuple[str, str]]:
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

    def _resolve_target(self, cb: str) -> tuple[str, str]:
        return self._resolve_targets(cb)[0]
