from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.builder_utils import (
    BuilderAdjust,
    build_keyboard_from_builder,
    collect_builder_chain,
    detect_builder_type,
    extract_receiver_name,
    iter_scope_nodes,
    resolve_as_markup_call,
    unwind_call_chain,
)
from tg_flowmap.sast.button_parser import (
    deduplicate_rows,
    parse_button_element,
    parse_helper_call,
)
from tg_flowmap.sast.evaluator import _ast_to_value

_KEYBOARD_VAR_HINTS = ("markup", "keyboard", "buttons", "menu", "kb")


class KeyboardStore(dict):
    """Dictionary-compatible container that dynamically resolves module-scoped keyboards."""

    def __init__(self, parser_ref: Any):
        super().__init__()
        self._parser = parser_ref

    def _all_items(self) -> list[tuple[str, Keyboard]]:
        items: list[tuple[str, Keyboard]] = []
        seen_ids: set[int] = set()
        used_keys: set[str] = set()
        for k, kb in dict.items(self):
            items.append((k, kb))
            seen_ids.add(id(kb))
            used_keys.add(k)
        for mod_key, mod_dict in self._parser.module_keyboards.items():
            for k, kb in mod_dict.items():
                if id(kb) in seen_ids:
                    continue
                seen_ids.add(id(kb))
                out_key = k if k not in used_keys else f"{mod_key}:{k}"
                used_keys.add(out_key)
                items.append((out_key, kb))
        return items

    def keys(self):  # type: ignore[override]
        return [k for k, _ in self._all_items()]

    def values(self):  # type: ignore[override]
        return [kb for _, kb in self._all_items()]

    def items(self):  # type: ignore[override]
        return self._all_items()

    def __iter__(self):
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self._all_items())

    def __getitem__(self, key: str) -> Keyboard:
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        kb = self._parser.get_keyboard(key)
        if kb is not None:
            return kb
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        if dict.__contains__(self, key):
            return True
        if isinstance(key, str) and self._parser.get_keyboard(key) is not None:
            return True
        return False

    def get(self, key: str, default: Any = None) -> Any:
        if dict.__contains__(self, key):
            return dict.get(self, key, default)
        kb = self._parser.get_keyboard(key)
        if kb is not None:
            return kb
        return default


def _is_keyboard_var_name(name: str) -> bool:
    name_lower = name.lower()
    return any(k in name_lower for k in _KEYBOARD_VAR_HINTS)


class KeyboardParserMixin:
    """Mixin extracting, resolving, and specializing Telegram keyboards from AST."""

    @staticmethod
    def _deduplicate_rows(rows: List[List[Button]]) -> List[List[Button]]:
        return deduplicate_rows(rows)

    def _register_keyboard(
        self,
        filepath: Path,
        name: str,
        kb: Keyboard,
        class_name: Optional[str] = None,
    ) -> None:
        stem = filepath.stem
        mod_dict = self.module_keyboards.setdefault(stem, {})
        file_dict = self.module_keyboards.setdefault(str(filepath), {})
        mod_dict[name] = kb
        file_dict[name] = kb
        if class_name:
            qualified = f"{class_name}.{name}"
            mod_dict[qualified] = kb
            file_dict[qualified] = kb
            dict.__setitem__(self.keyboards, qualified, kb)

        self._keyboard_source_modules.setdefault(name, set()).add(str(filepath))
        if not dict.__contains__(self.keyboards, name):
            dict.__setitem__(self.keyboards, name, kb)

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
                    kb = self._parse_keyboard_expr(stmt.value, target.id, filepath, lineno, {})
                    if kb and kb.rows:
                        self._register_keyboard(filepath, target.id, kb, class_name=class_name)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.value and _is_keyboard_var_name(stmt.target.id):
                kb = self._parse_keyboard_expr(stmt.value, stmt.target.id, filepath, lineno, {})
                if kb and kb.rows:
                    self._register_keyboard(filepath, stmt.target.id, kb, class_name=class_name)

    def _extract_keyboards(self, tree: ast.AST, filepath: Path) -> None:
        """Finds functions, class methods, or module assignments constructing Telegram keyboards."""
        self._current_filepath = filepath
        self.module_keyboards.setdefault(filepath.stem, {})
        self.module_keyboards.setdefault(str(filepath), {})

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
                mod_defaults = self.module_param_defaults.setdefault(str(filepath), {})
                mod_defaults[qualified_key] = param_info
                if qualified_key == func_node.name or func_node.name not in mod_defaults:
                    mod_defaults[func_node.name] = param_info
            if qualified_key not in self.keyboard_param_defaults:
                self.keyboard_param_defaults[qualified_key] = param_info
            if func_node.name not in self.keyboard_param_defaults:
                self.keyboard_param_defaults[func_node.name] = param_info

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
            if isinstance(stmt, ast.Assign):
                b_type = detect_builder_type(stmt.value) if isinstance(stmt.value, ast.Call) else None
                for target in stmt.targets:
                    rec_name = extract_receiver_name(target)
                    if not rec_name:
                        continue
                    local_vars.setdefault(rec_name, []).append(stmt.value)
                    if b_type:
                        builder_types[rec_name] = b_type
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                rec_name = extract_receiver_name(stmt.target)
                if rec_name:
                    local_vars.setdefault(rec_name, []).append(stmt.value)
                    if isinstance(stmt.value, ast.Call):
                        b_type = detect_builder_type(stmt.value)
                        if b_type:
                            builder_types[rec_name] = b_type
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                var_name, chain = unwind_call_chain(stmt.value)
                if var_name:
                    collect_builder_chain(
                        var_name=var_name,
                        chain=chain,
                        builders=builders,
                        builder_adjust=builder_adjust,
                        parse_button_fn=self._parse_button_element,
                        local_vars=local_vars,
                        active_constants=active_constants,
                        list_mutations=list_mutations,
                    )

        return list_mutations, builders, builder_types, builder_adjust

    def _parse_keyboard_function(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
        class_name: Optional[str] = None,
    ) -> Optional[Keyboard]:
        self._current_filepath = filepath
        active_constants = self._get_constants_for_file(filepath)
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
                    self.module_keyboard_aliases.setdefault(str(filepath), {})[kb_name] = delegated_name
                    if kb_name not in self.keyboard_aliases:
                        self.keyboard_aliases[kb_name] = delegated_name
                if getattr(stmt.value.func, "attr", "") == "as_markup":
                    b_rec = extract_receiver_name(getattr(stmt.value.func, "value", None))
                    if b_rec and b_rec in seen_builder_returns:
                        continue
                    built_kb = resolve_as_markup_call(
                        call_node=stmt.value,
                        builders=builders,
                        builder_adjust=builder_adjust,
                        builder_types=builder_types,
                        parse_button_fn=self._parse_button_element,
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

            kb = self._parse_keyboard_expr(stmt.value, kb_name, filepath, stmt.lineno, local_vars, list_mutations)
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

    def _parse_keyboard_expr(
        self,
        expr_node: ast.AST,
        name: str,
        filepath: Path,
        lineno: int,
        local_vars: Dict[str, List[ast.AST]],
        list_mutations: Optional[Dict[str, List[ast.AST]]] = None,
    ) -> Optional[Keyboard]:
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
            func_name = getattr(expr.func, "attr", None) or getattr(expr.func, "id", "")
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
        elt_btn = self._parse_button_element(candidate.elt, local_vars)
        if not elt_btn:
            return []
        if candidate.generators:
            iter_obj = getattr(candidate.generators[0], "iter", None)
            if isinstance(iter_obj, ast.Name):
                items_val = self._get_constants_for_file().get(iter_obj.id)
                if isinstance(items_val, list):
                    return [
                        replace(elt_btn, text=str(item_str))
                        for item_str in items_val
                    ]
        return [elt_btn]

    def _extract_buttons_from_nodes(
        self,
        nodes: List[ast.AST],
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
                    ) or self._parse_button_element(s_elt, local_vars)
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
                btn = self._parse_helper_call(candidate) or self._parse_button_element(candidate, local_vars)
                if btn:
                    row.append(btn)
            elif isinstance(candidate, ast.Dict):
                btn = self._parse_button_element(candidate, local_vars)
                if btn:
                    row.append(btn)

        if row_var_id and row_var_id in muts:
            row.extend(self._extract_buttons_from_nodes(muts[row_var_id], local_vars))

        return row

    def _parse_helper_call(self, call_node: ast.Call) -> Optional[Button]:
        return parse_helper_call(call_node, self._get_constants_for_file())

    def _parse_button_element(
        self,
        elt_node: ast.AST,
        local_vars: Optional[Dict[str, Any]] = None,
    ) -> Optional[Button]:
        target = getattr(self, "_current_filepath", None)
        framework = ""
        if target is not None and hasattr(self, "_file_frameworks"):
            framework = self._file_frameworks.get(str(target), "")
        return parse_button_element(
            elt_node=elt_node,
            local_vars=local_vars,
            active_constants=self._get_constants_for_file(),
            custom_emoji_ids=self.custom_emoji_ids,
            framework=framework,
        )

    def _specialize_keyboard_call(
        self,
        call_node: ast.Call,
        kb_name: str,
        local_body_vars: Dict[str, Any],
        filepath: Optional[Path] = None,
    ) -> str:
        """Clones a parameterized keyboard when called with custom callback_data prefix strings."""
        target_file = filepath or self._current_filepath
        active_constants = self._get_constants_for_file(target_file)
        base_kb = self.get_keyboard(kb_name, target_file)
        if not base_kb:
            return kb_name

        param_info = None
        if target_file is not None:
            mod_defaults = self.module_param_defaults.get(str(target_file), {})
            param_info = mod_defaults.get(kb_name) or mod_defaults.get(base_kb.name)
        if not param_info:
            param_info = self.keyboard_param_defaults.get(kb_name) or self.keyboard_param_defaults.get(base_kb.name)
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
        local_kbs = self.module_keyboards.get(str(target_file), {}) if target_file is not None else self.keyboards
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
                new_row.append(
                    Button(
                        text=btn.text,
                        callback_data=new_cb,
                        url=btn.url,
                        web_app=btn.web_app,
                        switch_inline_query=btn.switch_inline_query,
                        pay=btn.pay,
                        icon_custom_emoji_id=btn.icon_custom_emoji_id,
                        style=btn.style,
                        line_number=btn.line_number,
                    )
                )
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
            self.module_keyboards.setdefault(target_file.stem, {})[spec_name] = spec_kb
            self.module_keyboards.setdefault(str(target_file), {})[spec_name] = spec_kb
        return spec_name
