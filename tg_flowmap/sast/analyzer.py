from __future__ import annotations

from collections.abc import Mapping
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from tg_flowmap.core.models import BotMap, Button, Edge, Issue, Keyboard, MessageNode
from tg_flowmap.sast.decorator_filters import match_callback_regex
from tg_flowmap.sast.linter import (
    ROOT_NODE_IDS,
    compute_map_stats,
    lint_button,
    lint_dangling_handlers,
    lint_duplicate_screens,
    lint_no_sources,
    lint_orphan_commands,
    lint_skipped_files,
)

_BACK_TEXT_KEYWORDS = (
    "назад", "back", "«", "‹", "↩", "отмена", "cancel", "закрыть", "close", "выход", "меню"
)


KeyboardKey = Tuple[str, str, Optional[int]]


def _keyboard_def_key(kb: Optional[Keyboard]) -> Optional[KeyboardKey]:
    if not kb or not getattr(kb, "name", None):
        return None
    return (kb.name, getattr(kb, "source_file", ""), getattr(kb, "line_number", None))


def _match_text_pattern(text: str, pattern: str) -> bool:
    """Matches a reply button label against a static `text_pattern` filter."""
    if not text or not pattern:
        return False
    if pattern.startswith("re:"):
        raw_regex = pattern[3:]
        if not raw_regex or len(raw_regex) > 256:
            return False
        try:
            return re.search(raw_regex, text) is not None
        except re.error:
            return False
    if len(pattern) > 2 and pattern.startswith("*") and pattern.endswith("*"):
        return pattern[1:-1] in text
    if len(pattern) > 1 and pattern.endswith("*"):
        return text.startswith(pattern[:-1])
    if len(pattern) > 1 and pattern.startswith("*"):
        return text.endswith(pattern[1:])
    return text == pattern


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
    ):
        self.nodes = nodes
        self.keyboards = keyboards
        self.screen_aliases = screen_aliases or {}
        self.hub_return_nodes = hub_return_nodes or set()
        self.registered_commands = set(registered_commands) if registered_commands else set()
        self.has_set_my_commands = has_set_my_commands
        self.skipped_files = skipped_files or []
        self.ambiguous_menu_commands = ambiguous_menu_commands
        self.no_python_sources = no_python_sources
        self.target_path = target_path
        self.edges: List[Edge] = []
        self.issues: List[Issue] = []

    def _collect_root_keyboard_names(self) -> Set[KeyboardKey]:
        root_kbs: Set[KeyboardKey] = set()
        for root_id in ROOT_NODE_IDS:
            node = self.nodes.get(root_id)
            kb_key = _keyboard_def_key(node.keyboard if node else None)
            if kb_key is not None:
                root_kbs.add(kb_key)
        return root_kbs

    def _resolve_reply_button_edge(self, node_id: str, node: MessageNode, btn: Button) -> bool:
        if not (node.keyboard and getattr(node.keyboard, "keyboard_type", "inline") == "reply" and btn.text):
            return False
        btn_text_low = btn.text.lower()
        btn_is_back = any(k in btn_text_low for k in _BACK_TEXT_KEYWORDS)
        text_target = btn.text.strip()
        if text_target.startswith("/"):
            cmd_candidate = f"cmd:{text_target}"
            matched_id = cmd_candidate if cmd_candidate in self.nodes else self.screen_aliases.get(cmd_candidate)
        else:
            txt_candidate = f"txt:{text_target}"
            matched_id = txt_candidate if txt_candidate in self.nodes else self.screen_aliases.get(txt_candidate)
        if not matched_id:
            for nid, n in self.nodes.items():
                if hasattr(n, "aliases") and text_target in n.aliases:
                    matched_id = nid
                    break
        if matched_id:
            self.edges.append(
                Edge(
                    from_node_id=node_id,
                    to_node_id=matched_id,
                    button_text=btn.text,
                    callback_data=btn.text,
                    is_back=btn_is_back,
                    status="ok",
                )
            )
            return (
                matched_id in self.nodes
                and btn_is_back
                and re.sub(r"#\d+$", "", node_id) not in ("cb:menu", "cmd:/start", "cb:start")
            )

        pattern_matches: List[str] = []
        for nid, n in self.nodes.items():
            if getattr(n, "trigger_type", "") == "text_pattern":
                candidates = [getattr(n, "trigger_pattern", "") or nid.removeprefix("txt:")]
                for alias in getattr(n, "aliases", []):
                    if alias and alias not in candidates:
                        candidates.append(alias)
                if any(_match_text_pattern(text_target, pat) for pat in candidates):
                    pattern_matches.append(nid)
        pattern_matches.sort()

        if len(pattern_matches) == 1:
            matched_pat_id = pattern_matches[0]
            self.edges.append(
                Edge(
                    from_node_id=node_id,
                    to_node_id=matched_pat_id,
                    button_text=btn.text,
                    callback_data=btn.text,
                    is_back=btn_is_back,
                    status="dynamic",
                )
            )
            return (
                matched_pat_id in self.nodes
                and btn_is_back
                and re.sub(r"#\d+$", "", node_id) not in ("cb:menu", "cmd:/start", "cb:start")
            )

        if len(pattern_matches) > 1:
            btn_source = (
                node.keyboard.source_file
                if (btn.line_number and node.keyboard and getattr(node.keyboard, "source_file", None))
                else node.source_file
            )
            self.issues.append(
                Issue(
                    severity="warning",
                    issue_type="ambiguous_reply_route",
                    message=(
                        f"Reply-кнопка '{btn.text}' подходит сразу под несколько текстовых шаблонов: "
                        f"{', '.join(pattern_matches)}"
                    ),
                    node_id=node_id,
                    source_file=btn_source,
                    line_number=btn.line_number or node.line_number,
                )
            )
            for mid in pattern_matches:
                self.edges.append(
                    Edge(
                        from_node_id=node_id,
                        to_node_id=mid,
                        button_text=btn.text,
                        callback_data=btn.text,
                        is_back=btn_is_back,
                        status="dynamic",
                    )
                )
        return False

    def _resolve_node_edges(self, node_id: str, node: MessageNode, root_keyboards: Set[KeyboardKey]) -> None:
        if not node.keyboard:
            return

        base_node_id = re.sub(r"#\d+$", "", node_id)
        has_back_button = False
        for btn in node.keyboard.all_buttons():
            self.issues.extend(lint_button(btn, node))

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
                if self._resolve_reply_button_edge(node_id, node, btn):
                    has_back_button = True
                continue

            cb = btn.callback_data
            cb_low = cb.lower()
            btn_text = btn.text or ""
            is_back = (
                (
                    any(k in btn_text.lower() for k in _BACK_TEXT_KEYWORDS)
                    if btn_text
                    else False
                )
                or cb_low in ("menu", "main")
                or any(cb_low.endswith(s) for s in ("_close", "_cancel", "_back", "_exit", "_no"))
                or "cancel" in cb_low
            )
            for target_node_id, status in self._resolve_targets(cb):
                if (
                    is_back
                    and base_node_id not in ("cb:menu", "cmd:/start", "cb:start")
                    and target_node_id is not None
                    and target_node_id in self.nodes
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

        is_root_kb = False
        kb_key = _keyboard_def_key(node.keyboard)
        if kb_key is not None and node.keyboard is not None:
            kb_n = node.keyboard.name.lower()
            is_root_kb = kb_key in root_keyboards or any(
                k in kb_n for k in ("main_menu", "mainmenu", "root_menu", "start_menu")
            )
        if not has_back_button and base_node_id not in ROOT_NODE_IDS and not is_root_kb:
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
        self.issues.extend(lint_no_sources(self.no_python_sources, self.target_path))

        root_keyboards = self._collect_root_keyboard_names()
        for node_id, node in self.nodes.items():
            self._resolve_node_edges(node_id, node, root_keyboards)

        self._connect_hub_returns()
        self.issues.extend(lint_dangling_handlers(self.nodes, self.edges, self.keyboards))
        self.issues.extend(lint_duplicate_screens(self.nodes))
        self.issues.extend(
            lint_orphan_commands(
                self.nodes,
                self.registered_commands,
                self.has_set_my_commands,
                ambiguous_menu_commands=self.ambiguous_menu_commands,
            )
        )

        stats = compute_map_stats(self.nodes, self.edges, self.issues)
        return BotMap(
            nodes=dict(self.nodes),
            edges=list(self.edges),
            issues=list(self.issues),
            stats=stats,
        )

    def _resolve_targets(self, cb: str) -> List[Tuple[str, str]]:
        cb = str(cb) if cb is not None else ""
        exact_id = f"cb:{cb}"
        if exact_id in self.nodes:
            exact_matches = [exact_id]
            suffix = 2
            while f"{exact_id}#{suffix}" in self.nodes:
                exact_matches.append(f"{exact_id}#{suffix}")
                suffix += 1
            if len(exact_matches) == 1:
                return [(exact_id, "ok")]
            return [(nid, "dynamic") for nid in exact_matches]

        wildcard_targets: List[str] = []
        regex_targets: List[str] = []
        for node_id, node in self.nodes.items():
            is_callback = node_id.startswith("cb:")
            aliases = node.callback_aliases
            if aliases is None:
                aliases = node.aliases if is_callback else []
            if cb in aliases:
                return [(node_id, "ok")]

            base_pattern = re.sub(r"#\d+$", "", node_id[3:]) if is_callback else ""
            primary_patterns = (
                (node.trigger_pattern, base_pattern)
                if is_callback and node.trigger_pattern and node.trigger_pattern != base_pattern
                else ((base_pattern,) if is_callback else ())
            )
            patterns = (*primary_patterns, *aliases)
            if any(
                len(pattern) > 1
                and pattern.endswith("*")
                and cb.startswith(pattern[:-1])
                for pattern in patterns
            ):
                wildcard_targets.append(node_id)
            elif any(
                pattern.startswith("re:")
                and match_callback_regex(cb, pattern[3:])
                for pattern in patterns
            ):
                regex_targets.append(node_id)
        if wildcard_targets:
            return [(nid, "dynamic") for nid in wildcard_targets]
        if regex_targets:
            return [(nid, "dynamic") for nid in regex_targets]

        if "$" in cb:
            return [(f"dynamic:{cb}", "dynamic")]

        return [(f"unresolved:{cb}", "dead_end")]

    def _resolve_target(self, cb: str) -> Tuple[str, str]:
        return self._resolve_targets(cb)[0]
