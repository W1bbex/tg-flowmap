from __future__ import annotations

import ast
from pathlib import Path
from typing import Optional

from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file


class CommandParser:
    """Extracts bot command menus registered in set_my_commands / setMyCommands."""

    def __init__(self, state: AstParseState) -> None:
        self.state = state

    def extract_set_my_commands(self, tree: ast.AST, filepath: Path) -> None:
        """Extracts bot commands registered in set_my_commands / setMyCommands calls."""
        active_constants = get_constants_for_file(self.state, filepath)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue

            func_name = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
            if func_name not in ("set_my_commands", "setMyCommands"):
                continue

            self.state.has_set_my_commands = True
            commands_node = None

            for kw in node.keywords:
                if kw.arg in ("commands", "custom_commands"):
                    commands_node = kw.value
                    break

            if commands_node is None and node.args:
                commands_node = node.args[0]

            if commands_node is None:
                continue

            self.parse_commands_list(commands_node, tree, active_constants=active_constants)

    def parse_commands_list(
        self,
        node: ast.AST,
        tree: Optional[ast.AST] = None,
        visited_names: Optional[set] = None,
        active_constants: Optional[dict] = None,
    ) -> None:
        """Parses a list/tuple of BotCommand objects or variable reference."""
        consts = active_constants if active_constants is not None else get_constants_for_file(self.state)
        if isinstance(node, (ast.List, ast.Tuple)):
            for elt in node.elts:
                cmd_name = self._extract_single_bot_command(elt, active_constants=consts)
                if cmd_name:
                    self.state.registered_menu_commands.add(str(cmd_name).strip().lstrip("/"))
        elif isinstance(node, ast.Name):
            var_val = consts.get(node.id)
            found_any = False
            has_unresolved = False
            if isinstance(var_val, list):
                for item in var_val:
                    if isinstance(item, str):
                        self.state.registered_menu_commands.add(item.strip().lstrip("/"))
                        found_any = True
                    elif isinstance(item, dict) and "command" in item:
                        self.state.registered_menu_commands.add(str(item["command"]).strip().lstrip("/"))
                        found_any = True
                    else:
                        has_unresolved = True
            if (not found_any or has_unresolved) and tree is not None:
                if visited_names is None:
                    visited_names = set()
                if node.id in visited_names:
                    return
                visited_names.add(node.id)
                for n in ast.walk(tree):
                    if isinstance(n, (ast.Assign, ast.AnnAssign)):
                        targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                        for t in targets:
                            if isinstance(t, ast.Name) and t.id == node.id and n.value:
                                self.parse_commands_list(
                                    n.value, tree, visited_names=visited_names, active_constants=consts
                                )
                                return

    def _extract_single_bot_command(
        self, elt: ast.AST, active_constants: Optional[dict] = None
    ) -> Optional[str]:
        """Extracts command name from BotCommand call, dict, tuple or constant."""
        consts = active_constants if active_constants is not None else get_constants_for_file(self.state)
        if isinstance(elt, ast.Call):
            for kw in elt.keywords:
                if kw.arg in ("command", "cmd"):
                    val = _ast_to_value(kw.value, {}, consts)
                    if val is not None:
                        return str(val)
            if elt.args:
                val = _ast_to_value(elt.args[0], {}, consts)
                if val is not None:
                    return str(val)
        elif isinstance(elt, ast.Dict):
            for k, v in zip(elt.keys, elt.values):
                if isinstance(k, ast.Constant) and k.value in ("command", "cmd"):
                    val = _ast_to_value(v, {}, consts)
                    if val is not None:
                        return str(val)
        elif isinstance(elt, (ast.Tuple, ast.List)) and elt.elts:
            val = _ast_to_value(elt.elts[0], {}, consts)
            if val is not None:
                return str(val)
        elif isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            return elt.value
        return None
