from __future__ import annotations

import re

from tg_flowmap.core.models import Keyboard, MessageNode
from tg_flowmap.sast.parse_state import AstParseState


def _is_placeholder_text(text: str) -> bool:
    s = (text or "").strip()
    return not s or s.startswith(("Handler ", "Command /", "Экран "))


def _norm_screen_text(text: str) -> str:
    return " ".join((text or "").split()).strip().lower()


def _texts_compatible(text_a: str, text_b: str) -> bool:
    if _is_placeholder_text(text_a) or _is_placeholder_text(text_b):
        return True
    return _norm_screen_text(text_a) == _norm_screen_text(text_b)


def _same_keyboard(kb_a: Keyboard | None, kb_b: Keyboard | None) -> bool:
    """Checks whether two keyboards refer to the same definition across modules."""
    if kb_a is None or kb_b is None:
        return False
    if kb_a is kb_b:
        return True
    if not kb_a.name or kb_a.name != kb_b.name:
        return False
    return kb_a.source_file == kb_b.source_file and kb_a.line_number == kb_b.line_number


def _same_non_placeholder_text(node_a: MessageNode, node_b: MessageNode) -> bool:
    return (
        not _is_placeholder_text(node_a.text_template)
        and not _is_placeholder_text(node_b.text_template)
        and _norm_screen_text(node_a.text_template) == _norm_screen_text(node_b.text_template)
    )


def _matches_command_screen(cmd_clean: str, node: MessageNode, other_id: str, other_node: MessageNode) -> bool:
    other_clean = other_id.split("cb:", 1)[-1]
    exact_name_matches = other_clean in (f"{cmd_clean}_menu", f"{cmd_clean}_open", f"open_{cmd_clean}", cmd_clean)
    kb_matches = _same_keyboard(other_node.keyboard, node.keyboard)
    if exact_name_matches and kb_matches and _texts_compatible(node.text_template, other_node.text_template):
        return True
    if other_clean.startswith(f"{cmd_clean}_") and kb_matches and _same_non_placeholder_text(node, other_node):
        return True
    if not other_node.keyboard and not other_node.is_alert and other_node.node_type != "popup":
        return exact_name_matches and _same_non_placeholder_text(node, other_node)
    return False


class ScreenConsolidator:
    """Consolidates duplicate screen representations and hub return handlers."""

    def __init__(self, state: AstParseState) -> None:
        self.state = state

    def _find_command_target_screen(self, node_id: str, cmd_clean: str, node: MessageNode) -> MessageNode | None:
        for other_id, other_node in self.state.nodes.items():
            if other_id != node_id and other_id.startswith("cb:"):
                if _matches_command_screen(cmd_clean, node, other_id, other_node):
                    return other_node
        return None

    def _merge_command_aliases(self, node: MessageNode, target_screen: MessageNode) -> None:
        node_cb_aliases = set(node.callback_aliases or [])
        command_aliases = {r.value for r in node.routes or [] if r.kind == "command"}
        for alias in node.aliases:
            if alias not in target_screen.aliases:
                target_screen.aliases.append(alias)
            if alias in command_aliases or (node.routes is None and alias.startswith("/")):
                self.state.screen_aliases[f"cmd:{alias}"] = target_screen.id
            elif alias not in node_cb_aliases:
                self.state.screen_aliases.setdefault(f"txt:{alias}", target_screen.id)

        if not node.callback_aliases:
            return
        if target_screen.callback_aliases is None:
            target_screen.callback_aliases = [a for a in target_screen.aliases if not a.startswith("/")]
        for cb_alias in node.callback_aliases:
            if cb_alias not in target_screen.callback_aliases:
                target_screen.callback_aliases.append(cb_alias)

    def _merge_command_into_screen(
        self,
        node_id: str,
        cmd_clean: str,
        node: MessageNode,
        target_screen: MessageNode,
    ) -> None:
        if not target_screen.keyboard and node.keyboard:
            target_screen.keyboard = node.keyboard
        if _is_placeholder_text(target_screen.text_template) and not _is_placeholder_text(node.text_template):
            target_screen.text_template = node.text_template
        if node.has_partial_filter:
            target_screen.has_partial_filter = True
        if not target_screen.state_scope and node.state_scope:
            target_screen.state_scope = node.state_scope
        cmd_alias = f"/{cmd_clean}"
        if cmd_alias not in target_screen.aliases:
            target_screen.aliases.append(cmd_alias)
        if node.routes is not None:
            if target_screen.routes is None:
                target_screen.routes = list(node.routes)
            else:
                target_screen.routes = list(dict.fromkeys([*target_screen.routes, *node.routes]))
        self._merge_command_aliases(node, target_screen)
        self.state.screen_aliases[node_id] = target_screen.id

    def _collapse_hub_returns(self, removed_ids: set[str]) -> None:
        hub_id = "cb:menu"
        hub_node = self.state.nodes.get(hub_id)
        if not (hub_node and hub_node.keyboard and getattr(hub_node.keyboard, "name", None)):
            return
        for node_id, node in list(self.state.nodes.items()):
            if node_id in (hub_id, "cmd:/start") or node_id in removed_ids:
                continue
            node_clean = node_id.split(":", 1)[-1].lower()
            if any(node_clean.endswith(sfx) for sfx in ("_close", "_cancel", "_exit", "_back")):
                if _same_keyboard(node.keyboard, hub_node.keyboard):
                    node.node_type = "callback"
                    node.keyboard = None
                    self.state.hub_return_nodes.add(node_id)

    def consolidate_duplicate_screens(self) -> None:
        """Merges duplicate screens (e.g. /settings command with settings_menu callback)
        and converts pseudo-screens that just return to hub (like menu_close)
        into actions transitioning to the hub.
        """
        to_remove: set[str] = set()
        for node_id, node in list(self.state.nodes.items()):
            if not (node_id.startswith("cmd:") and node_id not in ("cmd:/start", "cmd:/help")):
                continue
            if not node.keyboard:
                continue
            cmd_clean = (node_id.split("cmd:/", 1)[-1] if "cmd:/" in node_id else node_id.split("cmd:", 1)[-1])
            cmd_clean = re.sub(r"#\d+$", "", cmd_clean.strip().lstrip("/"))
            target_screen = self._find_command_target_screen(node_id, cmd_clean, node)
            if target_screen:
                self._merge_command_into_screen(node_id, cmd_clean, node, target_screen)
                to_remove.add(node_id)

        self._collapse_hub_returns(to_remove)
        for rid in to_remove:
            self.state.nodes.pop(rid, None)
