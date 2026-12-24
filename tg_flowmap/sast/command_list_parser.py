"""Разбор списков/выражений BotCommand в `set_my_commands` и хелперах команд."""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tg_flowmap.sast.ast_bindings import (
    MAX_STATIC_LOOP_ITERS,
    BindingsMap,
    bind_loop_target,
    build_eval_locals,
    clone_bindings,
    first_exprs,
    resolve_dict_node,
    resolve_static_iterable,
)
from tg_flowmap.sast.builder_utils import extract_receiver_name
from tg_flowmap.sast.evaluator import ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_command_helper_for_file, get_constants_for_file


def clean_command_value(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned or "$" in cleaned or "*" in cleaned:
        return None
    return cleaned


class CommandListParser:
    """Резолвит списки, генераторы, словари и хелперы команд в `set_my_commands`."""

    def __init__(
        self,
        state: AstParseState,
        module_bindings_by_file: dict[str, BindingsMap],
        global_module_bindings: BindingsMap,
        scan_block_fn: Callable[..., set[str]],
    ) -> None:
        self.state = state
        self._module_bindings_by_file = module_bindings_by_file
        self._global_module_bindings = global_module_bindings
        self._scan_block_fn = scan_block_fn

    def record_command(self, command: str, definite: bool) -> None:
        name = command.strip().lstrip("/")
        self.state.registered_menu_commands.add(name)
        if definite:
            self.state.definite_menu_commands.add(name)

    def _resolve_bound_exprs(
        self,
        exprs: list[ast.AST],
        tree: ast.AST | None,
        visited_names: set[str],
        active_constants: dict[str, Any],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        definite: bool,
        current_filepath: Path | None,
    ) -> None:
        if not exprs or len(exprs) > 1:
            self.state.ambiguous_menu_commands = True
        for expr in exprs:
            self.parse_commands_list(
                expr,
                tree,
                visited_names=set(visited_names),
                active_constants=active_constants,
                scope_bindings=scope_bindings,
                module_bindings=module_bindings,
                definite=definite and len(exprs) == 1,
                current_filepath=current_filepath,
            )

    def _lookup_command_helper(
        self,
        call_node: ast.Call,
        current_filepath: Path | None,
    ) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path] | None:
        filepath = current_filepath or self.state.current_filepath
        qual_name = extract_receiver_name(call_node.func)
        bare_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "") or ""
        if qual_name:
            found = get_command_helper_for_file(self.state, qual_name, filepath)
            if found is not None:
                return found
            if "." in qual_name:
                mod_part, fn_part = qual_name.rsplit(".", 1)
                stem_owners = self.state.stem_to_files.get(mod_part, set())
                if len(stem_owners) == 1:
                    owner_file = next(iter(stem_owners))
                    found = self.state.module_command_helpers.get(owner_file, {}).get(fn_part)
                    if found is not None:
                        return found
        if bare_name:
            return get_command_helper_for_file(self.state, bare_name, filepath)
        return None

    def _extract_command_from_name(
        self,
        elt: ast.Name,
        consts: dict[str, Any],
        scope_bindings: BindingsMap | None,
        module_bindings: BindingsMap | None,
        visited_names: set[str] | None,
        local_vars: dict[str, Any],
        eval_consts: dict[str, Any],
    ) -> str | None:
        visited = set(visited_names or ())
        if elt.id not in visited:
            visited.add(elt.id)
            for bindings in (scope_bindings, module_bindings):
                if bindings and elt.id in bindings:
                    exprs = bindings[elt.id]
                    if len(exprs) != 1:
                        return None
                    return self.extract_single_bot_command(
                        exprs[0],
                        active_constants=consts,
                        scope_bindings=scope_bindings,
                        module_bindings=module_bindings,
                        visited_names=visited,
                    )
        return clean_command_value(ast_to_value(elt, local_vars, eval_consts))

    def extract_single_bot_command(
        self,
        elt: ast.AST,
        active_constants: dict[str, Any] | None = None,
        scope_bindings: BindingsMap | None = None,
        module_bindings: BindingsMap | None = None,
        visited_names: set[str] | None = None,
    ) -> str | None:
        """Извлекает имя команды из BotCommand-вызова, словаря, кортежа, имени или константы."""
        consts = active_constants if active_constants is not None else get_constants_for_file(self.state)
        local_vars, eval_consts = build_eval_locals(scope_bindings, module_bindings, consts)
        if isinstance(elt, ast.Name):
            return self._extract_command_from_name(
                elt, consts, scope_bindings, module_bindings, visited_names, local_vars, eval_consts
            )
        if isinstance(elt, ast.Call):
            for kw in elt.keywords:
                if kw.arg in ("command", "cmd"):
                    return clean_command_value(ast_to_value(kw.value, local_vars, eval_consts))
            return clean_command_value(ast_to_value(elt.args[0], local_vars, eval_consts)) if elt.args else None
        if isinstance(elt, ast.Dict):
            for k, v in zip(elt.keys, elt.values, strict=True):
                if isinstance(k, ast.Constant) and k.value in ("command", "cmd"):
                    return clean_command_value(ast_to_value(v, local_vars, eval_consts))
        if isinstance(elt, (ast.Tuple, ast.List)) and elt.elts:
            return clean_command_value(ast_to_value(elt.elts[0], local_vars, eval_consts))
        if isinstance(elt, ast.Constant):
            return clean_command_value(elt.value)
        return None

    def _parse_sequence(
        self,
        node: ast.List | ast.Tuple,
        tree: ast.AST | None,
        visited_names: set[str] | None,
        consts: dict[str, Any],
        scope_bindings: BindingsMap | None,
        module_bindings: BindingsMap | None,
        definite: bool,
        visited_helpers: set[str] | None,
        current_filepath: Path | None,
    ) -> None:
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                self.parse_commands_list(
                    elt.value, tree, visited_names=set(visited_names or ()), active_constants=consts,
                    scope_bindings=scope_bindings, module_bindings=module_bindings,
                    definite=definite, visited_helpers=visited_helpers, current_filepath=current_filepath,
                )
                continue
            cmd_name = self.extract_single_bot_command(
                elt, active_constants=consts, scope_bindings=scope_bindings, module_bindings=module_bindings
            )
            if cmd_name:
                self.record_command(cmd_name, definite)
            else:
                self.state.ambiguous_menu_commands = True

    def _parse_comprehension(
        self,
        node: ast.ListComp,
        consts: dict[str, Any],
        scope_bindings: BindingsMap | None,
        module_bindings: BindingsMap | None,
        definite: bool,
    ) -> bool:
        if len(node.generators) != 1:
            return False
        comp = node.generators[0]
        items = resolve_static_iterable(
            comp.iter, scope_bindings, module_bindings, consts, global_bindings=self._global_module_bindings
        )
        if items is None or len(items) > MAX_STATIC_LOOP_ITERS:
            return False
        if not items:
            return True
        has_ifs = bool(comp.ifs)
        for item in items:
            comp_scope = clone_bindings(scope_bindings or {})
            if not bind_loop_target(comp.target, item, comp_scope):
                self.state.ambiguous_menu_commands = True
                continue
            cmd_name = self.extract_single_bot_command(
                node.elt, active_constants=consts, scope_bindings=comp_scope, module_bindings=module_bindings
            )
            if cmd_name:
                self.record_command(cmd_name, definite and not has_ifs)
            else:
                self.state.ambiguous_menu_commands = True
        if has_ifs:
            self.state.ambiguous_menu_commands = True
        return True

    def _parse_dict_lookup(
        self,
        dict_node: ast.Dict,
        key_expr: ast.expr,
        default_expr: ast.expr | None,
        tree: ast.AST | None,
        visited_names: set[str] | None,
        consts: dict[str, Any],
        scope_bindings: BindingsMap | None,
        module_bindings: BindingsMap | None,
        definite: bool,
        visited_helpers: set[str] | None,
        current_filepath: Path | None,
    ) -> None:
        first = first_exprs(scope_bindings or {})
        lookup_key = ast_to_value(key_expr, first, consts)
        if isinstance(lookup_key, (str, int, bool)) and not (isinstance(lookup_key, str) and lookup_key.startswith("$")):
            matched_vals = [
                val_expr for k_expr, val_expr in zip(dict_node.keys, dict_node.values, strict=True)
                if k_expr is not None and ast_to_value(k_expr, first, consts) == lookup_key
            ]
            target_vals = matched_vals if matched_vals else ([default_expr] if default_expr is not None else [])
            if target_vals:
                for val_expr in target_vals:
                    self.parse_commands_list(
                        val_expr, tree, visited_names=set(visited_names or ()), active_constants=consts,
                        scope_bindings=scope_bindings, module_bindings=module_bindings,
                        definite=definite and len(target_vals) == 1,
                        visited_helpers=visited_helpers, current_filepath=current_filepath,
                    )
                return
        candidates = list(dict_node.values)
        if default_expr is not None:
            candidates.append(default_expr)
        for cand_expr in candidates:
            self.parse_commands_list(
                cand_expr, tree, visited_names=set(visited_names or ()), active_constants=consts,
                scope_bindings=scope_bindings, module_bindings=module_bindings,
                definite=definite and len(candidates) == 1,
                visited_helpers=visited_helpers, current_filepath=current_filepath,
            )
        if len(candidates) > 1:
            self.state.ambiguous_menu_commands = True

    def _parse_helper_call(
        self,
        node: ast.Call,
        definite: bool,
        visited_helpers: set[str] | None,
        current_filepath: Path | None,
    ) -> bool:
        found_helper = self._lookup_command_helper(node, current_filepath)
        if found_helper is None:
            return False
        helper_fn, helper_file = found_helper
        helper_key = f"{helper_file}:{helper_fn.name}"
        seen_helpers = set(visited_helpers or ())
        if helper_key in seen_helpers:
            return False
        seen_helpers.add(helper_key)
        helper_consts = get_constants_for_file(self.state, helper_file)
        helper_mod_bindings = self._module_bindings_by_file.get(str(helper_file), {})
        helper_scope: BindingsMap = {
            param.arg: []
            for param in [
                *getattr(helper_fn.args, "posonlyargs", []),
                *getattr(helper_fn.args, "args", []),
                *getattr(helper_fn.args, "kwonlyargs", []),
            ]
        }
        return_entries: list[tuple[ast.expr, BindingsMap]] = []
        self._scan_block_fn(
            list(helper_fn.body), tree=None, scope_bindings=helper_scope,
            module_bindings=helper_mod_bindings, active_constants=helper_consts,
            return_entries=return_entries,
        )
        if not return_entries:
            return False
        is_multi_ret = len(return_entries) > 1
        if is_multi_ret:
            self.state.ambiguous_menu_commands = True
        for ret_expr, ret_bindings in return_entries:
            self.parse_commands_list(
                ret_expr, tree=None, visited_names=set(), active_constants=helper_consts,
                scope_bindings=ret_bindings, module_bindings=helper_mod_bindings,
                definite=definite and not is_multi_ret, visited_helpers=seen_helpers,
                current_filepath=helper_file,
            )
        return True

    def _parse_call(
        self,
        node: ast.Call,
        tree: ast.AST | None,
        visited_names: set[str] | None,
        consts: dict[str, Any],
        scope_bindings: BindingsMap | None,
        module_bindings: BindingsMap | None,
        definite: bool,
        visited_helpers: set[str] | None,
        current_filepath: Path | None,
    ) -> bool:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
            dict_node = resolve_dict_node(
                node.func.value, scope_bindings, module_bindings, consts,
                global_bindings=self._global_module_bindings,
            )
            if dict_node is not None and dict_node.values:
                default_expr = (
                    node.args[1] if len(node.args) >= 2
                    else next((kw.value for kw in node.keywords if kw.arg == "default"), None)
                )
                self._parse_dict_lookup(
                    dict_node, node.args[0], default_expr, tree, visited_names, consts,
                    scope_bindings, module_bindings, definite, visited_helpers, current_filepath,
                )
                return True
        return self._parse_helper_call(node, definite, visited_helpers, current_filepath)

    def _parse_const_command_list(self, var_val: Any, definite: bool) -> tuple[bool, bool]:
        found_any = False
        has_unresolved = False
        if not isinstance(var_val, list):
            return False, False
        for item in var_val:
            if isinstance(item, str):
                cleaned = clean_command_value(item)
                if cleaned is not None:
                    self.record_command(cleaned, definite)
                    found_any = True
                else:
                    has_unresolved = True
            elif isinstance(item, dict) and "command" in item:
                cleaned = clean_command_value(item["command"])
                if cleaned is not None:
                    self.record_command(cleaned, definite)
                    found_any = True
                else:
                    has_unresolved = True
            else:
                has_unresolved = True
        return found_any, has_unresolved

    def _parse_fallback_tree_assign(
        self, name_id: str, tree: ast.AST, visited: set[str], consts: dict[str, Any]
    ) -> None:
        for n in ast.walk(tree):
            if not isinstance(n, (ast.Assign, ast.AnnAssign)) or not n.value:
                continue
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if any(isinstance(t, ast.Name) and t.id == name_id for t in targets):
                self.parse_commands_list(n.value, tree, visited_names=visited, active_constants=consts)
                return

    def _parse_name(
        self,
        node: ast.Name,
        tree: ast.AST | None,
        visited_names: set[str] | None,
        consts: dict[str, Any],
        scope_bindings: BindingsMap | None,
        module_bindings: BindingsMap | None,
        definite: bool,
        current_filepath: Path | None,
    ) -> None:
        visited = set(visited_names or ())
        if node.id in visited:
            return
        visited.add(node.id)
        if scope_bindings is not None or module_bindings is not None:
            s_map = scope_bindings or {}
            m_map = module_bindings or {}
            for bmap in (s_map, m_map, self._global_module_bindings):
                if node.id in bmap:
                    self._resolve_bound_exprs(
                        bmap[node.id], tree, visited, consts, s_map, m_map, definite, current_filepath
                    )
                    return

        found_any, has_unresolved = self._parse_const_command_list(consts.get(node.id), definite)
        if found_any and not has_unresolved:
            return
        if scope_bindings is not None or module_bindings is not None:
            self.state.ambiguous_menu_commands = True
            return
        if (not found_any or has_unresolved) and tree is not None:
            self._parse_fallback_tree_assign(node.id, tree, visited, consts)

    def parse_commands_list(
        self,
        node: ast.AST,
        tree: ast.AST | None = None,
        visited_names: set[str] | None = None,
        active_constants: dict[str, Any] | None = None,
        scope_bindings: BindingsMap | None = None,
        module_bindings: BindingsMap | None = None,
        definite: bool = True,
        visited_helpers: set[str] | None = None,
        current_filepath: Path | None = None,
    ) -> None:
        """Разбирает списки, конкатенации, словари, генераторы и хелперы BotCommand."""
        consts = active_constants if active_constants is not None else get_constants_for_file(self.state)
        if isinstance(node, (ast.List, ast.Tuple)):
            self._parse_sequence(
                node, tree, visited_names, consts, scope_bindings, module_bindings,
                definite, visited_helpers, current_filepath,
            )
            return
        if isinstance(node, ast.ListComp) and self._parse_comprehension(
            node, consts, scope_bindings, module_bindings, definite
        ):
            return
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            base_visited = set(visited_names or ())
            for part in (node.left, node.right):
                self.parse_commands_list(
                    part, tree, visited_names=set(base_visited), active_constants=consts,
                    scope_bindings=scope_bindings, module_bindings=module_bindings,
                    definite=definite, visited_helpers=visited_helpers, current_filepath=current_filepath,
                )
            return
        if isinstance(node, ast.Subscript):
            dict_node = resolve_dict_node(
                node.value, scope_bindings, module_bindings, consts, global_bindings=self._global_module_bindings
            )
            if dict_node is not None and dict_node.values:
                self._parse_dict_lookup(
                    dict_node, node.slice, None, tree, visited_names, consts,
                    scope_bindings, module_bindings, definite, visited_helpers, current_filepath,
                )
                return
        if isinstance(node, ast.Call) and self._parse_call(
            node, tree, visited_names, consts, scope_bindings, module_bindings,
            definite, visited_helpers, current_filepath,
        ):
            return
        if isinstance(node, ast.Name):
            self._parse_name(node, tree, visited_names, consts, scope_bindings, module_bindings, definite, current_filepath)
            return
        self.state.ambiguous_menu_commands = True
