from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.builder_utils import (
    BuilderAdjust,
    build_keyboard_from_builder,
    collect_stmt_builder_ops,
    extract_receiver_name,
    iter_scope_nodes,
    resolve_as_markup_call,
)
from tg_flowmap.sast.button_parser import (
    deduplicate_rows,
    parse_button_element,
    parse_helper_call,
)
from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file

if TYPE_CHECKING:
    from tg_flowmap.sast.keyboard_store import KeyboardStore

_KEYBOARD_VAR_HINTS = ("markup", "keyboard", "buttons", "menu", "kb")


def _is_keyboard_var_name(name: str) -> bool:
    name_lower = name.lower()
    return any(k in name_lower for k in _KEYBOARD_VAR_HINTS)


def _lookup_in_kb_dict(
    kb_dict: Dict[str, Keyboard] | None,
    kb_ref: str,
    aliases: Optional[Dict[str, str]] = None,
) -> Optional[Keyboard]:
    if not kb_dict:
        return None
    alias_name = aliases.get(kb_ref, "") if aliases else ""
    return (
        kb_dict.get(kb_ref)
        or (kb_dict.get(alias_name) if alias_name else None)
        or kb_dict.get(kb_ref.split(".")[-1])
        or kb_dict.get(kb_ref.lstrip("_"))
    )


class KeyboardParser:
    """Extracts, resolves, and specializes Telegram keyboards from AST."""

    def __init__(self, state: AstParseState, keyboards: KeyboardStore) -> None:
        self.state = state
        self.keyboards = keyboards

    def _register_keyboard(
        self,
        filepath: Path,
        name: str,
        kb: Keyboard,
        class_name: Optional[str] = None,
    ) -> None:
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        file_dict = self.state.module_keyboards.setdefault(file_str, {})
        file_dict[name] = kb
        if class_name:
            qualified = f"{class_name}.{name}"
            file_dict[qualified] = kb
            self.keyboards.set_direct(qualified, kb)

        self.state.keyboard_source_modules.setdefault(name, set()).add(file_str)
        if not self.keyboards.has_direct(name):
            self.keyboards.set_direct(name, kb)

    def _extract_assign_keyboard(
        self,
        stmt: ast.AST,
        filepath: Path,
        class_name: Optional[str] = None,
    ) -> None:
        lineno = getattr(stmt, "lineno", 0)
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and _is_keyboard_var_name(target.id):
                    kb = self.parse_keyboard_expr(stmt.value, target.id, filepath, lineno, {})
                    if kb and kb.rows:
                        self._register_keyboard(filepath, target.id, kb, class_name=class_name)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.value and _is_keyboard_var_name(stmt.target.id):
                kb = self.parse_keyboard_expr(stmt.value, stmt.target.id, filepath, lineno, {})
                if kb and kb.rows:
                    self._register_keyboard(filepath, stmt.target.id, kb, class_name=class_name)

    def extract_keyboards(self, tree: ast.AST, filepath: Path) -> None:
        """Finds functions, class methods, or module assignments constructing Telegram keyboards."""
        self.state.current_filepath = filepath
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        self.state.module_keyboards.setdefault(file_str, {})

        for node in getattr(tree, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kb = self._parse_keyboard_function(node, filepath)
                if kb and kb.rows:
                    self._register_keyboard(filepath, node.name, kb)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        kb = self._parse_keyboard_function(item, filepath, class_name=node.name)
                        if kb and kb.rows:
                            self._register_keyboard(filepath, item.name, kb, class_name=node.name)
                    else:
                        self._extract_assign_keyboard(item, filepath, class_name=node.name)
            else:
                self._extract_assign_keyboard(node, filepath)

    def _collect_param_defaults(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        active_constants: Dict[str, Any],
        local_vars: Dict[str, List[ast.AST]],
        filepath: Optional[Path] = None,
        class_name: Optional[str] = None,
    ) -> None:
        if not getattr(func_node, "args", None):
            return
        pos_args = [a.arg for a in getattr(func_node.args, "args", [])]
        defaults = list(getattr(func_node.args, "defaults", []))
        default_offset = len(pos_args) - len(defaults)
        param_info: List[Tuple[str, Optional[str]]] = []

        for idx, arg_name in enumerate(pos_args):
            def_str: Optional[str] = None
            if idx >= default_offset:
                def_node = defaults[idx - default_offset]
                local_vars.setdefault(arg_name, []).append(def_node)
                val = _ast_to_value(def_node, {}, active_constants)
                if isinstance(val, str) and val:
                    def_str = val
            if arg_name not in ("self", "cls"):
                param_info.append((arg_name, def_str))

        for kw_arg, kw_def in zip(
            getattr(func_node.args, "kwonlyargs", []),
            getattr(func_node.args, "kw_defaults", []),
        ):
            def_str = None
            if kw_def is not None:
                local_vars.setdefault(kw_arg.arg, []).append(kw_def)
                val = _ast_to_value(kw_def, {}, active_constants)
                if isinstance(val, str) and val:
                    def_str = val
            param_info.append((kw_arg.arg, def_str))

        if param_info:
            qualified_key = f"{class_name}.{func_node.name}" if class_name else func_node.name
            if filepath is not None:
                mod_defaults = self.state.module_param_defaults.setdefault(str(filepath), {})
                mod_defaults[qualified_key] = param_info
                if qualified_key == func_node.name or func_node.name not in mod_defaults:
                    mod_defaults[func_node.name] = param_info
            if qualified_key not in self.state.keyboard_param_defaults:
                self.state.keyboard_param_defaults[qualified_key] = param_info
            if func_node.name not in self.state.keyboard_param_defaults:
                self.state.keyboard_param_defaults[func_node.name] = param_info

    def _collect_function_body_state(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        active_constants: Dict[str, Any],
        local_vars: Dict[str, List[ast.AST]],
    ) -> tuple[Dict[str, List[ast.AST]], Dict[str, List[Button]], Dict[str, str], Dict[str, BuilderAdjust]]:
        list_mutations: Dict[str, List[ast.AST]] = {}
        builders: Dict[str, List[Button]] = {}
        builder_types: Dict[str, str] = {}
        builder_adjust: Dict[str, BuilderAdjust] = {}

        for stmt in iter_scope_nodes(func_node):
            collect_stmt_builder_ops(
                stmt,
                builders=builders,
                builder_types=builder_types,
                builder_adjust=builder_adjust,
                parse_button_fn=self.parse_button_element,
                local_vars=local_vars,
                active_constants=active_constants,
                list_mutations=list_mutations,
                evaluate_assigned=False,
            )

        return list_mutations, builders, builder_types, builder_adjust

    def _parse_keyboard_function(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
        class_name: Optional[str] = None,
    ) -> Optional[Keyboard]:
        self.state.current_filepath = filepath
        active_constants = get_constants_for_file(self.state, filepath)
        kb_name = func_node.name
        local_vars: Dict[str, List[ast.AST]] = {}

        self._collect_param_defaults(
            func_node, active_constants, local_vars, filepath=filepath, class_name=class_name
        )
        list_mutations, builders, builder_types, builder_adjust = self._collect_function_body_state(
            func_node, active_constants, local_vars
        )

        branch_kbs: List[Keyboard] = []
        seen_builder_returns: set[str] = set()
        for stmt in iter_scope_nodes(func_node):
            if not (isinstance(stmt, ast.Return) and stmt.value):
                continue
            if isinstance(stmt.value, ast.Call):
                delegated_name = getattr(stmt.value.func, "attr", None) or getattr(stmt.value.func, "id", None)
                if delegated_name and delegated_name != kb_name and delegated_name != "as_markup":
                    self.state.module_keyboard_aliases.setdefault(str(filepath), {})[kb_name] = delegated_name
                    if kb_name not in self.state.keyboard_aliases:
                        self.state.keyboard_aliases[kb_name] = delegated_name
            as_markup_call = (
                stmt.value
                if isinstance(stmt.value, ast.Call) and getattr(stmt.value.func, "attr", "") == "as_markup"
                else None
            )
            if as_markup_call is None and isinstance(stmt.value, ast.Name) and stmt.value.id in local_vars:
                for cand in reversed(local_vars[stmt.value.id]):
                    if isinstance(cand, ast.Call) and getattr(cand.func, "attr", "") == "as_markup":
                        as_markup_call = cand
                        break
            if as_markup_call is not None:
                b_rec = extract_receiver_name(getattr(as_markup_call.func, "value", None))
                if b_rec and b_rec in seen_builder_returns:
                    continue
                built_kb = resolve_as_markup_call(
                    call_node=as_markup_call,
                    builders=builders,
                    builder_adjust=builder_adjust,
                    builder_types=builder_types,
                    parse_button_fn=self.parse_button_element,
                    local_vars=local_vars,
                    active_constants=active_constants,
                    kb_name=kb_name,
                    filepath=filepath,
                    lineno=stmt.lineno,
                )
                if built_kb and built_kb.rows:
                    if b_rec:
                        seen_builder_returns.add(b_rec)
                    branch_kbs.append(built_kb)
                    continue

            kb = self.parse_keyboard_expr(stmt.value, kb_name, filepath, stmt.lineno, local_vars, list_mutations)
            if kb and kb.rows:
                branch_kbs.append(kb)

        if branch_kbs:
            if len(branch_kbs) == 1:
                return branch_kbs[0]
            merged_rows: List[List[Button]] = []
            for b_kb in branch_kbs:
                merged_rows.extend(b_kb.rows)
            primary = branch_kbs[0]
            return Keyboard(
                name=kb_name,
                rows=deduplicate_rows(merged_rows),
                keyboard_type=primary.keyboard_type,
                source_file=primary.source_file or str(filepath),
                line_number=primary.line_number or func_node.lineno,
            )

        for b_name in builders:
            fallback_kb = build_keyboard_from_builder(
                b_name=b_name,
                builders=builders,
                builder_adjust=builder_adjust,
                builder_types=builder_types,
                kb_name=kb_name,
                filepath=filepath,
                lineno=func_node.lineno,
            )
            if fallback_kb:
                return fallback_kb
        return None

    def _rows_from_list_candidates(
        self,
        candidate_vals: List[ast.AST],
        local_vars: Dict[str, List[ast.AST]],
        list_mutations: Dict[str, List[ast.AST]],
    ) -> List[List[Button]]:
        rows: List[List[Button]] = []
        for val_node in candidate_vals:
            if isinstance(val_node, ast.List):
                for row_node in val_node.elts:
                    row = self._parse_button_row(row_node, local_vars, list_mutations)
                    if row:
                        rows.append(row)
        return rows

    def parse_keyboard_expr(
        self,
        expr_node: ast.AST,
        name: str,
        filepath: Path,
        lineno: int,
        local_vars: Dict[str, List[ast.AST]],
        list_mutations: Optional[Dict[str, List[ast.AST]]] = None,
    ) -> Optional[Keyboard]:
        """Parses a keyboard expression from AST (dict, list, or markup constructor call)."""
        muts = list_mutations or {}
        candidate_exprs = (
            local_vars[expr_node.id]
            if isinstance(expr_node, ast.Name) and expr_node.id in local_vars
            else [expr_node]
        )

        for expr in candidate_exprs:
            kb = self._parse_single_keyboard_expr(expr, name, filepath, lineno, local_vars, muts)
            if kb:
                return kb
        return None

    def _collect_rows_from_value_node(
        self,
        val_node: ast.AST,
        local_vars: Dict[str, List[ast.AST]],
        list_mutations: Dict[str, List[ast.AST]],
    ) -> List[List[Button]]:
        var_id = val_node.id if isinstance(val_node, ast.Name) else None
        candidate_vals = local_vars[var_id] if var_id and var_id in local_vars else [val_node]
        rows = self._rows_from_list_candidates(candidate_vals, local_vars, list_mutations)
        if var_id and var_id in list_mutations:
            for mutated in list_mutations[var_id]:
                row = self._parse_button_row(mutated, local_vars, list_mutations)
                if row:
                    rows.append(row)
        return rows

    def _parse_single_keyboard_expr(
        self,
        expr: ast.AST,
        name: str,
        filepath: Path,
        lineno: int,
        local_vars: Dict[str, List[ast.AST]],
        list_mutations: Dict[str, List[ast.AST]],
    ) -> Optional[Keyboard]:
        if isinstance(expr, ast.Dict):
            rows: List[List[Button]] = []
            kb_type = "inline"
            for k, v in zip(expr.keys, expr.values):
                if not (isinstance(k, ast.Constant) and k.value in ("inline_keyboard", "keyboard")):
                    continue
                if k.value == "keyboard":
                    kb_type = "reply"
                rows.extend(self._collect_rows_from_value_node(v, local_vars, list_mutations))
            deduped = deduplicate_rows(rows)
            if deduped:
                return Keyboard(name=name, rows=deduped, keyboard_type=kb_type, source_file=str(filepath), line_number=lineno)
            return None

        if isinstance(expr, ast.List):
            deduped = deduplicate_rows(self._rows_from_list_candidates([expr], local_vars, list_mutations))
            if deduped:
                return Keyboard(name=name, rows=deduped, keyboard_type="inline", source_file=str(filepath), line_number=lineno)
            return None

        if isinstance(expr, ast.Call):
            func_name = getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or ""
            if not any(k in func_name.lower() for k in ("markup", "keyboard")):
                return None
            kb_type = "reply" if "reply" in func_name.lower() else "inline"
            candidate_kw = next(
                (kw.value for kw in expr.keywords if kw.arg in ("inline_keyboard", "keyboard")),
                expr.args[0] if expr.args else None,
            )
            if not candidate_kw:
                return None
            deduped = deduplicate_rows(self._collect_rows_from_value_node(candidate_kw, local_vars, list_mutations))
            if deduped:
                return Keyboard(name=name, rows=deduped, keyboard_type=kb_type, source_file=str(filepath), line_number=lineno)
        return None

    def _expand_list_comp_row(
        self,
        candidate: ast.ListComp,
        local_vars: Dict[str, List[ast.AST]],
    ) -> List[Button]:
        elt_btn = self.parse_button_element(candidate.elt, local_vars)
        if not elt_btn:
            return []
        if candidate.generators:
            iter_obj = getattr(candidate.generators[0], "iter", None)
            if isinstance(iter_obj, ast.Name):
                items_val = get_constants_for_file(self.state).get(iter_obj.id)
                if isinstance(items_val, list):
                    return [
                        replace(elt_btn, text=str(item_str))
                        for item_str in items_val
                    ]
        return [elt_btn]

    def _extract_buttons_from_nodes(
        self,
        nodes: Sequence[ast.AST],
        local_vars: Dict[str, List[ast.AST]],
    ) -> List[Button]:
        buttons: List[Button] = []
        for elt in nodes:
            candidate_elts: List[Any] = [elt]
            if isinstance(elt, ast.Name) and elt.id in local_vars:
                vars_list = local_vars[elt.id]
                if isinstance(vars_list, list) and vars_list:
                    candidate_elts = list(vars_list)
                elif vars_list is not None:
                    candidate_elts = [vars_list]
            for c_elt in candidate_elts:
                sub_elts = [c_elt.body, c_elt.orelse] if isinstance(c_elt, ast.IfExp) else [c_elt]
                for s_elt in sub_elts:
                    btn = (
                        self._parse_helper_call(s_elt)
                        if isinstance(s_elt, ast.Call)
                        else None
                    ) or self.parse_button_element(s_elt, local_vars)
                    if btn:
                        buttons.append(btn)
        return buttons

    def _parse_button_row(
        self,
        row_node: ast.AST,
        local_vars: Dict[str, List[ast.AST]],
        list_mutations: Optional[Dict[str, List[ast.AST]]] = None,
    ) -> List[Button]:
        row: List[Button] = []
        muts = list_mutations or {}
        row_var_id = row_node.id if isinstance(row_node, ast.Name) else None
        candidate_rows = local_vars[row_var_id] if row_var_id and row_var_id in local_vars else [row_node]

        for candidate in candidate_rows:
            if isinstance(candidate, ast.ListComp):
                row.extend(self._expand_list_comp_row(candidate, local_vars))
            elif isinstance(candidate, ast.List):
                row.extend(self._extract_buttons_from_nodes(candidate.elts, local_vars))
            elif isinstance(candidate, ast.Call):
                btn = self._parse_helper_call(candidate) or self.parse_button_element(candidate, local_vars)
                if btn:
                    row.append(btn)
            elif isinstance(candidate, ast.Dict):
                btn = self.parse_button_element(candidate, local_vars)
                if btn:
                    row.append(btn)

        if row_var_id and row_var_id in muts:
            row.extend(self._extract_buttons_from_nodes(muts[row_var_id], local_vars))

        return row

    def _parse_helper_call(self, call_node: ast.Call) -> Optional[Button]:
        return parse_helper_call(call_node, get_constants_for_file(self.state))

    def parse_button_element(
        self,
        elt_node: ast.AST,
        local_vars: Optional[Dict[str, Any]] = None,
    ) -> Optional[Button]:
        """Parses a button AST node using current file framework hints and constants."""
        target = self.state.current_filepath
        framework = self.state.file_frameworks.get(str(target), "") if target is not None else ""
        return parse_button_element(
            elt_node=elt_node,
            local_vars=local_vars,
            active_constants=get_constants_for_file(self.state),
            custom_emoji_ids=self.state.custom_emoji_ids,
            framework=framework,
        )

    def get_keyboard(self, kb_ref: str, filepath: Optional[Path] = None) -> Optional[Keyboard]:
        """Resolves a keyboard by reference name, respecting file/module scope and unambiguous fallbacks."""
        if not kb_ref:
            return None

        is_ambiguous_mod_ref = False

        # 1. Qualified module lookup: e.g. "admin.menu_kb" or "admin.handlers.menu_kb"
        if "." in kb_ref:
            parts = kb_ref.split(".")
            for split_idx in range(len(parts) - 1, 1, -1):
                prefix_parts = tuple(parts[:split_idx])
                attr_part = ".".join(parts[split_idx:])
                matched_files = [
                    fk for fk in self.state.module_keyboards
                    if Path(fk).with_suffix("").parts[-len(prefix_parts):] == prefix_parts
                ]
                if len(matched_files) == 1:
                    kb = _lookup_in_kb_dict(self.state.module_keyboards.get(matched_files[0]), attr_part)
                    if kb:
                        return kb
                elif len(matched_files) > 1:
                    is_ambiguous_mod_ref = True

            mod_part, name_part = kb_ref.split(".", 1)
            stem_owners = self.state.stem_to_files.get(mod_part, set())
            if len(stem_owners) == 1:
                owner_file = next(iter(stem_owners))
                kb = _lookup_in_kb_dict(
                    self.state.module_keyboards.get(owner_file),
                    name_part,
                    self.state.module_keyboard_aliases.get(owner_file),
                )
                if kb:
                    return kb
            elif len(stem_owners) > 1:
                is_ambiguous_mod_ref = True

        # 2. Local file/module lookup (exact file path prioritized over unambiguous stem)
        target = filepath or self.state.current_filepath
        if target is not None and not is_ambiguous_mod_ref:
            file_str = str(target)
            file_aliases = self.state.module_keyboard_aliases.get(file_str, self.state.keyboard_aliases)
            local_dict = self.state.module_keyboards.get(file_str)
            kb = _lookup_in_kb_dict(local_dict, kb_ref, file_aliases)
            if kb:
                return kb
            stem_owners = self.state.stem_to_files.get(target.stem, set())
            if len(stem_owners) == 1:
                owner_file = next(iter(stem_owners))
                kb = _lookup_in_kb_dict(
                    self.state.module_keyboards.get(owner_file),
                    kb_ref,
                    self.state.module_keyboard_aliases.get(owner_file, file_aliases),
                )
                if kb:
                    return kb

        # 3. Direct/unambiguous fallback in store storage
        if is_ambiguous_mod_ref and not self.keyboards.has_direct(kb_ref):
            return None
        base_name = kb_ref.split(".")[-1]
        is_multi_owner = (
            len(self.state.keyboard_source_modules.get(kb_ref, set())) > 1
            or (
                not self.keyboards.has_direct(kb_ref)
                and len(self.state.keyboard_source_modules.get(base_name, set())) > 1
            )
        )
        if is_multi_owner and (target is not None or is_ambiguous_mod_ref):
            return None
        return (
            self.keyboards.get_direct(kb_ref)
            or self.keyboards.get_direct(self.state.keyboard_aliases.get(kb_ref, ""))
            or self.keyboards.get_direct(base_name)
            or self.keyboards.get_direct(kb_ref.lstrip("_"))
        )

    def resolve_keyboard_aliases(self) -> None:
        """Resolves transitive keyboard alias chains (kb_a -> kb_b -> kb_c) to a fixed point."""
        for file_str, mod_aliases in self.state.module_keyboard_aliases.items():
            mod_dict = self.state.module_keyboards.setdefault(file_str, {})
            changed = True
            while changed:
                changed = False
                for alias, target in mod_aliases.items():
                    if target in mod_dict and alias not in mod_dict:
                        mod_dict[alias] = mod_dict[target]
                        changed = True
        changed = True
        while changed:
            changed = False
            for alias, target in self.state.keyboard_aliases.items():
                if target in self.keyboards and alias not in self.keyboards:
                    self.keyboards[alias] = self.keyboards[target]
                    changed = True

    def specialize_keyboard_call(
        self,
        call_node: ast.Call,
        kb_name: str,
        local_body_vars: Dict[str, Any],
        filepath: Optional[Path] = None,
    ) -> str:
        """Clones a parameterized keyboard when called with custom callback_data prefix strings."""
        target_file = filepath or self.state.current_filepath
        active_constants = get_constants_for_file(self.state, target_file)
        base_kb = self.get_keyboard(kb_name, target_file)
        if not base_kb:
            return kb_name

        param_info = None
        if target_file is not None:
            mod_defaults = self.state.module_param_defaults.get(str(target_file), {})
            param_info = mod_defaults.get(kb_name) or mod_defaults.get(base_kb.name)
        if not param_info:
            param_info = (
                self.state.keyboard_param_defaults.get(kb_name)
                or self.state.keyboard_param_defaults.get(base_kb.name)
            )
        if not param_info:
            return kb_name

        substitutions: Dict[str, str] = {}
        param_substitutions: Dict[str, str] = {}
        for idx, arg_node in enumerate(call_node.args):
            if idx >= len(param_info):
                continue
            param_name, def_str = param_info[idx]
            if not def_str:
                continue
            passed = _ast_to_value(arg_node, local_body_vars, active_constants)
            if isinstance(passed, str) and passed and not passed.startswith("$") and passed != def_str:
                substitutions[def_str] = passed
                param_substitutions[param_name] = passed

        param_dict = dict(param_info)
        for kw in call_node.keywords:
            if not (kw.arg and kw.arg in param_dict and param_dict[kw.arg]):
                continue
            def_str = param_dict[kw.arg]
            passed = _ast_to_value(kw.value, local_body_vars, active_constants)
            if def_str and isinstance(passed, str) and passed and not passed.startswith("$") and passed != def_str:
                substitutions[def_str] = passed
                param_substitutions[kw.arg] = passed

        if not substitutions:
            return kb_name

        suffix = "&".join(
            f"{p_name}={quote(val, safe='')}"
            for p_name, val in sorted(param_substitutions.items())
        )
        spec_name = f"{base_kb.name}:{suffix}"
        local_kbs = (
            self.state.module_keyboards.get(str(target_file), {})
            if target_file is not None
            else self.keyboards
        )
        if spec_name in local_kbs:
            return spec_name

        new_rows: List[List[Button]] = []
        changed = False
        for row in base_kb.rows:
            new_row: List[Button] = []
            for btn in row:
                new_cb = btn.callback_data
                if new_cb:
                    for old_s, new_s in substitutions.items():
                        if old_s in new_cb:
                            new_cb = new_cb.replace(old_s, new_s)
                            changed = True
                new_row.append(replace(btn, callback_data=new_cb))
            new_rows.append(new_row)

        if not changed:
            return kb_name

        spec_kb = Keyboard(
            name=spec_name,
            rows=new_rows,
            keyboard_type=base_kb.keyboard_type,
            source_file=base_kb.source_file,
            line_number=base_kb.line_number,
        )
        if target_file is None or spec_name not in self.keyboards:
            self.keyboards[spec_name] = spec_kb
        if target_file is not None:
            file_str = str(target_file)
            self.state.stem_to_files.setdefault(target_file.stem, set()).add(file_str)
            self.state.module_keyboards.setdefault(file_str, {})[spec_name] = spec_kb
        return spec_name
