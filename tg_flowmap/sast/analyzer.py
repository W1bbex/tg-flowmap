from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from tg_flowmap.core.models import BotMap, Button, Edge, Issue, Keyboard, MessageNode
from tg_flowmap.sast.linter import (
    ROOT_NODE_IDS,
    compute_map_stats,
    lint_button,
    lint_dangling_handlers,
    lint_duplicate_screens,
    lint_orphan_commands,
    lint_skipped_files,
)


class GraphAnalyzer:
    """Resolves navigation edges across parsed handlers/keyboards and runs SAST lint passes."""

    def __init__(
        self,
        nodes: Dict[str, MessageNode],
        keyboards: Dict[str, Keyboard],
        screen_aliases: Optional[Dict[str, str]] = None,
        hub_return_nodes: Optional[Set[str]] = None,
        registered_commands: Optional[Set[str]] = None,
        has_set_my_commands: bool = False,
        skipped_files: Optional[List[Tuple[Path, str]]] = None,
    ):
        self.nodes = nodes
        self.keyboards = keyboards
        self.screen_aliases = screen_aliases or {}
        self.hub_return_nodes = hub_return_nodes or set()
        self.registered_commands = set(registered_commands) if registered_commands else set()
        self.has_set_my_commands = has_set_my_commands
        self.skipped_files = skipped_files or []
        self.edges: List[Edge] = []
        self.issues: List[Issue] = []

    def _collect_root_keyboard_names(self) -> Set[str]:
        root_kbs: Set[str] = set()
        for root_id in ROOT_NODE_IDS:
            node = self.nodes.get(root_id)
            if node and node.keyboard and getattr(node.keyboard, "name", None):
                root_kbs.add(node.keyboard.name)
        return root_kbs

    def _resolve_reply_button_edge(self, node_id: str, node: MessageNode, btn: Button) -> bool:
        if not (node.keyboard and getattr(node.keyboard, "keyboard_type", "inline") == "reply" and btn.text):
            return False
        btn_text_low = btn.text.lower()
        btn_is_back = any(k in btn_text_low for k in ("назад", "back", "«", "‹", "↩"))
        text_target = btn.text.strip()
        cmd_candidate = f"cmd:/{text_target.lstrip('/')}"
        matched_id = cmd_candidate if cmd_candidate in self.nodes else None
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
        return btn_is_back and node_id not in ("cb:menu", "cmd:/start", "cb:start")

    def _resolve_node_edges(self, node_id: str, node: MessageNode, root_keyboards: Set[str]) -> None:
        if not node.keyboard:
            return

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

            if not btn.callback_data:
                if self._resolve_reply_button_edge(node_id, node, btn):
                    has_back_button = True
                continue

            cb = btn.callback_data
            cb_low = cb.lower()
            btn_text = btn.text or ""
            is_back = (
                (
                    any(
                        k in btn_text.lower()
                        for k in ("назад", "back", "«", "‹", "↩", "отмена", "cancel", "закрыть", "close", "выход", "меню")
                    )
                    if btn_text
                    else False
                )
                or cb_low in ("menu", "main")
                or any(cb_low.endswith(s) for s in ("_close", "_cancel", "_back", "_exit", "_no"))
                or "cancel" in cb_low
            )
            if is_back and node_id not in ("cb:menu", "cmd:/start", "cb:start"):
                has_back_button = True

            target_node_id, status = self._resolve_target(cb)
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
        if getattr(node.keyboard, "name", None):
            kb_n = node.keyboard.name.lower()
            is_root_kb = node.keyboard.name in root_keyboards or any(
                k in kb_n for k in ("main_menu", "mainmenu", "root_menu", "start_menu")
            )
        if not has_back_button and node_id not in ROOT_NODE_IDS and not is_root_kb:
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
            if ret_id in self.nodes:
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

        root_keyboards = self._collect_root_keyboard_names()
        for node_id, node in self.nodes.items():
            self._resolve_node_edges(node_id, node, root_keyboards)

        self._connect_hub_returns()
        self.issues.extend(lint_dangling_handlers(self.nodes, self.edges, self.keyboards))
        self.issues.extend(lint_duplicate_screens(self.nodes))
        self.issues.extend(lint_orphan_commands(self.nodes, self.registered_commands, self.has_set_my_commands))

        stats = compute_map_stats(self.nodes, self.edges, self.issues)
        return BotMap(nodes=self.nodes, edges=self.edges, issues=self.issues, stats=stats)

    def _inspect_button_lint(self, btn: Button, node: MessageNode) -> None:
        self.issues.extend(lint_button(btn, node))

    def _resolve_target(self, cb: str) -> Tuple[str, str]:
        cb = str(cb) if cb is not None else ""
        exact_id = f"cb:{cb}"
        if exact_id in self.nodes:
            return exact_id, "ok"

        for alias_key in (cb, f"cmd:/{cb}", f"cb:{cb}"):
            if alias_key in self.screen_aliases:
                return self.screen_aliases[alias_key], "ok"

        cmd_candidate = f"cmd:/{cb.lstrip('/')}"
        if cmd_candidate in self.nodes:
            return cmd_candidate, "ok"

        for node_id, node in self.nodes.items():
            if hasattr(node, "aliases") and (cb in node.aliases or f"/{cb}" in node.aliases or f"cb:{cb}" in node.aliases):
                return node_id, "ok"

        for node_id in self.nodes:
            if node_id.startswith("cb:") and node_id.endswith("*"):
                prefix = node_id[3:-1]
                if prefix and cb.startswith(prefix):
                    return node_id, "dynamic"

        for sep in (":", "_"):
            if sep in cb:
                prefix = cb.split(sep, 1)[0]
                for cand in (f"cb:{prefix}:*", f"cb:{prefix}{sep}*", f"cb:{prefix}_*", f"cb:{prefix}"):
                    if cand in self.nodes:
                        return cand, "dynamic"

        if cb in ("menu", "main", "dashboard"):
            for hub_id in ("cb:menu", "cmd:/start", "cmd:/menu"):
                if hub_id in self.nodes:
                    return hub_id, "ok"

        if cb.startswith("$"):
            return f"dynamic:{cb}", "dynamic"

        return f"unresolved:{cb}", "dead_end"
