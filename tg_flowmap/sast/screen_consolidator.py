from __future__ import annotations

from typing import Set

from tg_flowmap.sast.parse_state import AstParseState


def _is_placeholder_text(text: str) -> bool:
    s = (text or "").strip()
    return not s or s.startswith(("Handler ", "Command /"))


def _norm_screen_text(text: str) -> str:
    return " ".join((text or "").split()).strip().lower()


def _texts_compatible(text_a: str, text_b: str) -> bool:
    if _is_placeholder_text(text_a) or _is_placeholder_text(text_b):
        return True
    return _norm_screen_text(text_a) == _norm_screen_text(text_b)


class ScreenConsolidator:
    """Consolidates duplicate screen representations and hub return handlers."""

    def __init__(self, state: AstParseState) -> None:
        self.state = state

    def consolidate_duplicate_screens(self) -> None:
        """Merges duplicate screens (e.g. /settings command with settings_menu callback)
        and converts pseudo-screens that just return to hub (like menu_close)
        into actions transitioning to the hub.
        """
        to_remove: Set[str] = set()

        # Pass A: Merge commands that open existing callback screens
        for node_id, node in list(self.state.nodes.items()):
            if node_id.startswith("cmd:") and node_id not in ("cmd:/start", "cmd:/help"):
                cmd_clean = node_id.split("cmd:/", 1)[-1] if "cmd:/" in node_id else node_id.split("cmd:", 1)[-1]
                cmd_clean = cmd_clean.strip().lstrip("/")
                if not node.keyboard:
                    continue

                target_screen = None
                for other_id, other_node in self.state.nodes.items():
                    if other_id == node_id or not other_id.startswith("cb:"):
                        continue
                    other_clean = other_id.split("cb:", 1)[-1]
                    explicit_menu_matches = other_clean in (
                        f"{cmd_clean}_menu",
                        f"{cmd_clean}_open",
                        f"open_{cmd_clean}",
                    )
                    bare_name_matches = other_clean == cmd_clean
                    exact_name_matches = explicit_menu_matches or bare_name_matches
                    prefix_matches = other_clean.startswith(f"{cmd_clean}_")
                    kb_matches = bool(other_node.keyboard and other_node.keyboard.name == node.keyboard.name)
                    if exact_name_matches and kb_matches and _texts_compatible(node.text_template, other_node.text_template):
                        target_screen = other_node
                        break
                    if (
                        prefix_matches
                        and kb_matches
                        and not _is_placeholder_text(node.text_template)
                        and not _is_placeholder_text(other_node.text_template)
                        and _norm_screen_text(node.text_template) == _norm_screen_text(other_node.text_template)
                    ):
                        target_screen = other_node
                        break
                    if (
                        not other_node.keyboard
                        and not other_node.is_alert
                        and other_node.node_type != "popup"
                    ):
                        if explicit_menu_matches:
                            target_screen = other_node
                            break
                        if (
                            bare_name_matches
                            and not _is_placeholder_text(node.text_template)
                            and not _is_placeholder_text(other_node.text_template)
                            and _norm_screen_text(node.text_template) == _norm_screen_text(other_node.text_template)
                        ):
                            target_screen = other_node
                            break

                if target_screen:
                    if not target_screen.keyboard and node.keyboard:
                        target_screen.keyboard = node.keyboard
                    cmd_alias = f"/{cmd_clean}"
                    if cmd_alias not in target_screen.aliases:
                        target_screen.aliases.append(cmd_alias)
                    self.state.screen_aliases[node_id] = target_screen.id
                    to_remove.add(node_id)

        # Pass B: Convert handlers that just re-send hub keyboard (only if explicitly named *_close, *_cancel, *_exit, *_back)
        hub_id = "cb:menu"
        hub_node = self.state.nodes.get(hub_id)
        if hub_node and hub_node.keyboard and getattr(hub_node.keyboard, "name", None):
            hub_kb_name = hub_node.keyboard.name
            for node_id, node in list(self.state.nodes.items()):
                if node_id in (hub_id, "cmd:/start") or node_id in to_remove:
                    continue

                node_clean = node_id.split(":", 1)[-1].lower()
                is_return_intent = any(node_clean.endswith(k) for k in ("_close", "_cancel", "_exit", "_back"))
                if is_return_intent and node.keyboard and node.keyboard.name == hub_kb_name:
                    node.node_type = "callback"
                    node.keyboard = None
                    self.state.hub_return_nodes.add(node_id)

        for rid in to_remove:
            self.state.nodes.pop(rid, None)
