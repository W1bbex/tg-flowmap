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
    _fallback_dynamic_action,
    _resolve_var_call,
    deduplicate_rows,
    extract_callback_factory_info,
    is_button_constructor_call,
    parse_button_call,
    parse_button_dict,
    parse_button_element,
    parse_helper_call,
)
from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.parse_state import (
    AstParseState,
    _find_module_files,
    get_button_helper_for_file,
    get_callback_fields_for_file,
    get_callback_prefixes_for_file,
    get_constants_for_file,
    get_row_helper_for_file,
    resolve_handler_function,
)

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


def _ast_uses_name(node: ast.AST, name: str) -> bool:
    return any(isinstance(sub, ast.Name) and sub.id == name for sub in ast.walk(node))


class KeyboardParser:
    """Extracts, resolves, and specializes Telegram keyboards from AST."""

    def __init__(self, state: AstParseState, keyboards: KeyboardStore) -> None:
        self.state = state
        self.keyboards = keyboards
        self._keyboard_fn_defs: Dict[
            Tuple[str, str], Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path, Optional[str]]
        ] = {}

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

    def _register_button_helper(
        self,
        filepath: Path,
        name: str,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        class_name: Optional[str] = None,
    ) -> None:
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        mod_helpers = self.state.module_button_helpers.setdefault(file_str, {})
        entry = (func_node, filepath)
        mod_helpers[name] = entry
        if class_name:
            qualified = f"{class_name}.{name}"
            mod_helpers[qualified] = entry
            self.state.button_helper_source_modules.setdefault(qualified, set()).add(file_str)
            if len(self.state.button_helper_source_modules[qualified]) > 1:
                self.state.global_button_helpers.pop(qualified, None)
            else:
                self.state.global_button_helpers[qualified] = entry
        self.state.button_helper_source_modules.setdefault(name, set()).add(file_str)
        if len(self.state.button_helper_source_modules[name]) > 1:
            self.state.global_button_helpers.pop(name, None)
        else:
            self.state.global_button_helpers[name] = entry

    @staticmethod
    def _is_button_dict_expr(node: ast.AST) -> bool:
        if not isinstance(node, ast.Dict):
            return False
        keys = {str(k.value) for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        if "inline_keyboard" in keys or "keyboard" in keys:
            return False
        return "text" in keys or bool(
            keys
            & {
                "callback_data",
                "url",
                "web_app",
                "switch_inline_query",
                "switch_inline_query_current_chat",
                "switch_inline_query_chosen_chat",
                "copy_text",
                "login_url",
                "callback_game",
                "pay",
            }
        )

    @classmethod
    def _is_button_helper_function(cls, func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        local_assigns: Dict[str, ast.AST] = {}
        has_button_return = False
        for stmt in iter_scope_nodes(func_node):
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        local_assigns[tgt.id] = stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                local_assigns[stmt.target.id] = stmt.value
            elif isinstance(stmt, ast.Return) and stmt.value is not None:
                ret: ast.AST = stmt.value
                if isinstance(ret, ast.Name) and ret.id in local_assigns:
                    ret = local_assigns[ret.id]
                if isinstance(ret, ast.Call):
                    r_name = (getattr(ret.func, "attr", None) or getattr(ret.func, "id", "") or "").lower()
                    if "markup" in r_name or ("keyboard" in r_name and "button" not in r_name):
                        return False
                    if is_button_constructor_call(ret):
                        has_button_return = True
                elif isinstance(ret, ast.Dict):
                    dict_keys = {
                        str(k.value) for k in ret.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "inline_keyboard" in dict_keys or "keyboard" in dict_keys:
                        return False
                    if cls._is_button_dict_expr(ret):
                        has_button_return = True
        return has_button_return

    def extract_button_helpers(self, tree: ast.AST, filepath: Path) -> None:
        """Collects single-button and row helper functions returning Telegram buttons."""
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(str(filepath))
        self.state.module_button_helpers.setdefault(str(filepath), {})
        self.state.module_row_helpers.setdefault(str(filepath), {})
        for node in getattr(tree, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if self._is_button_helper_function(node):
                    self._register_button_helper(filepath, node.name, node)
                elif self._is_row_helper_function(node):
                    self._register_row_helper(filepath, node.name, node)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if self._is_button_helper_function(item):
                            self._register_button_helper(filepath, item.name, item, class_name=node.name)
                        elif self._is_row_helper_function(item):
                            self._register_row_helper(filepath, item.name, item, class_name=node.name)

    def _register_row_helper(
        self,
        filepath: Path,
        name: str,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        class_name: Optional[str] = None,
    ) -> None:
        file_str = str(filepath)
        mod_helpers = self.state.module_row_helpers.setdefault(file_str, {})
        entry = (func_node, filepath)
        mod_helpers[name] = entry
        if class_name:
            qualified = f"{class_name}.{name}"
            mod_helpers[qualified] = entry
            self.state.row_helper_source_modules.setdefault(qualified, set()).add(file_str)
            if len(self.state.row_helper_source_modules[qualified]) > 1:
                self.state.global_row_helpers.pop(qualified, None)
            else:
                self.state.global_row_helpers[qualified] = entry
        self.state.row_helper_source_modules.setdefault(name, set()).add(file_str)
        if len(self.state.row_helper_source_modules[name]) > 1:
            self.state.global_row_helpers.pop(name, None)
        else:
            self.state.global_row_helpers[name] = entry

    @classmethod
    def _is_row_helper_function(cls, func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        has_button_expr = False
        has_list_return = False
        local_list_vars: set[str] = set()
        for stmt in iter_scope_nodes(func_node):
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                val = stmt.value
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if isinstance(val, (ast.List, ast.ListComp)):
                    for t in targets:
                        if isinstance(t, ast.Name):
                            local_list_vars.add(t.id)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                if isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr in ("append", "extend"):
                    if isinstance(stmt.value.func.value, ast.Name):
                        local_list_vars.add(stmt.value.func.value.id)
            if isinstance(stmt, ast.Call) and is_button_constructor_call(stmt):
                has_button_expr = True
            elif isinstance(stmt, ast.Return) and stmt.value is not None:
                ret = stmt.value
                if isinstance(ret, ast.Call):
                    r_name = (getattr(ret.func, "attr", None) or getattr(ret.func, "id", "") or "").lower()
                    if "markup" in r_name or ("keyboard" in r_name and "button" not in r_name):
                        return False
                elif isinstance(ret, ast.Dict):
                    dict_keys = {
                        str(k.value) for k in ret.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "inline_keyboard" in dict_keys or "keyboard" in dict_keys:
                        return False
                elif isinstance(ret, (ast.List, ast.ListComp)):
                    has_list_return = True
                elif isinstance(ret, ast.Name) and ret.id in local_list_vars:
                    has_list_return = True
        return has_button_expr and has_list_return

    def _lookup_row_helper(
        self,
        call_node: ast.Call,
        filepath: Optional[Path],
    ) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
        qual_name = extract_receiver_name(call_node.func)
        bare_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "") or ""
        if qual_name:
            found = get_row_helper_for_file(self.state, qual_name, filepath)
            if found is not None:
                return found
            if "." in qual_name:
                mod_part, fn_part = qual_name.rsplit(".", 1)
                target_file = filepath or self.state.current_filepath
                imports = self.state.file_imports.get(str(target_file), {}) if target_file is not None else {}
                candidate_files: list[str] = []
                if mod_part in imports:
                    candidate_files = _find_module_files(self.state, imports[mod_part])
                elif "." not in mod_part:
                    candidate_files = sorted(self.state.stem_to_files.get(mod_part, set()))
                hits = [
                    helper
                    for owner_file in dict.fromkeys(candidate_files)
                    if (helper := self.state.module_row_helpers.get(owner_file, {}).get(fn_part)) is not None
                ]
                if len(hits) == 1:
                    return hits[0]
                if len(hits) > 1:
                    return None
        if bare_name:
            return get_row_helper_for_file(self.state, bare_name, filepath)
        return None

    def _lookup_button_helper(
        self,
        call_node: ast.Call,
        filepath: Optional[Path],
    ) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
        qual_name = extract_receiver_name(call_node.func)
        bare_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "") or ""
        if qual_name:
            found = get_button_helper_for_file(self.state, qual_name, filepath)
            if found is not None:
                return found
            if "." in qual_name:
                mod_part, fn_part = qual_name.rsplit(".", 1)
                target_file = filepath or self.state.current_filepath
                imports = self.state.file_imports.get(str(target_file), {}) if target_file is not None else {}
                candidate_files: list[str] = []
                if mod_part in imports:
                    candidate_files = _find_module_files(self.state, imports[mod_part])
                elif "." not in mod_part:
                    candidate_files = sorted(self.state.stem_to_files.get(mod_part, set()))
                hits = [
                    helper
                    for owner_file in dict.fromkeys(candidate_files)
                    if (helper := self.state.module_button_helpers.get(owner_file, {}).get(fn_part)) is not None
                ]
                if len(hits) == 1:
                    return hits[0]
                if len(hits) > 1:
                    return None
        if bare_name:
            return get_button_helper_for_file(self.state, bare_name, filepath)
        return None

    def _bind_call_locals(
        self,
        call_node: ast.Call,
        helper_fn: ast.FunctionDef | ast.AsyncFunctionDef,
        helper_file: Path,
        caller_locals: Optional[Dict[str, Any]],
        filepath: Optional[Path],
    ) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, str], Dict[str, Tuple[str, ...]], str]:
        caller_file = filepath or self.state.current_filepath
        c_locals = caller_locals or {}
        caller_constants = get_constants_for_file(self.state, caller_file)
        caller_prefixes = get_callback_prefixes_for_file(self.state, caller_file)
        caller_fields = get_callback_fields_for_file(self.state, caller_file)

        helper_constants = get_constants_for_file(self.state, helper_file)
        helper_prefixes = get_callback_prefixes_for_file(self.state, helper_file)
        helper_fields = get_callback_fields_for_file(self.state, helper_file)
        helper_fw = self.state.file_frameworks.get(str(helper_file), "")

        all_prefixes = {**caller_prefixes, **helper_prefixes}
        all_fields = {**caller_fields, **helper_fields}

        fn_args = getattr(helper_fn, "args", None)
        helper_locals: Dict[str, Any] = {}
        if fn_args is None:
            return helper_locals, helper_constants, all_prefixes, all_fields, helper_fw
        posonly = [a.arg for a in getattr(fn_args, "posonlyargs", [])]
        reg_args = [a.arg for a in getattr(fn_args, "args", [])]
        all_pos = [*posonly, *reg_args]
        defaults = list(getattr(fn_args, "defaults", []))
        default_start = len(all_pos) - len(defaults)
        has_cls_receiver = isinstance(call_node.func, ast.Attribute) and bool(all_pos) and all_pos[0] in ("self", "cls")
        pos_bind = all_pos[1:] if has_cls_receiver else all_pos

        def _bind_arg_expr(pname: str, arg_expr: ast.AST, eval_locals: Dict[str, Any], eval_consts: Dict[str, Any], prefixes: Dict[str, str], fields: Dict[str, Tuple[str, ...]]) -> None:
            val = _ast_to_value(arg_expr, eval_locals, eval_consts)
            if val is None:
                cb_call = _resolve_var_call(arg_expr, eval_locals)
                if cb_call is not None:
                    packed, is_struct = extract_callback_factory_info(
                        cb_call, eval_locals, eval_consts, prefixes, fields
                    )
                    if packed is not None:
                        val = packed
                        if is_struct:
                            helper_locals[f"__structured_{pname}"] = True
            if val is None:
                val = _fallback_dynamic_action(arg_expr) or f"${pname}"
            helper_locals[pname] = [ast.Constant(value=val)]

        for idx, arg_expr in enumerate(call_node.args):
            if idx < len(pos_bind):
                _bind_arg_expr(pos_bind[idx], arg_expr, c_locals, caller_constants, all_prefixes, all_fields)

        for kw in call_node.keywords:
            if kw.arg:
                _bind_arg_expr(kw.arg, kw.value, c_locals, caller_constants, all_prefixes, all_fields)

        for idx, pname in enumerate(all_pos):
            if idx == 0 and has_cls_receiver:
                continue
            if pname not in helper_locals and idx >= default_start:
                _bind_arg_expr(pname, defaults[idx - default_start], {}, helper_constants, helper_prefixes, helper_fields)

        for kw_arg, kw_def in zip(getattr(fn_args, "kwonlyargs", []), getattr(fn_args, "kw_defaults", [])):
            if kw_arg.arg not in helper_locals and kw_def is not None:
                _bind_arg_expr(kw_arg.arg, kw_def, {}, helper_constants, helper_prefixes, helper_fields)

        return helper_locals, helper_constants, all_prefixes, all_fields, helper_fw

    def _resolve_row_helper_call(
        self,
        call_node: ast.Call,
        caller_locals: Optional[Dict[str, Any]],
        filepath: Optional[Path],
    ) -> List[Button]:
        found = self._lookup_row_helper(call_node, filepath)
        if found is None:
            return []
        helper_fn, helper_file = found
        helper_locals, helper_constants, all_prefixes, all_fields, helper_fw = self._bind_call_locals(
            call_node, helper_fn, helper_file, caller_locals, filepath
        )
        list_mutations: Dict[str, List[ast.AST]] = {}
        for stmt in iter_scope_nodes(helper_fn):
            collect_stmt_builder_ops(
                stmt,
                builders={},
                builder_types={},
                builder_adjust={},
                parse_button_fn=self.parse_button_element,
                local_vars=helper_locals,
                active_constants=helper_constants,
                list_mutations=list_mutations,
                evaluate_assigned=False,
            )

        buttons: List[Button] = []
        seen_keys: set[tuple[str, str | None]] = set()
        prev_file = self.state.current_filepath
        self.state.current_filepath = helper_file
        try:
            for stmt in iter_scope_nodes(helper_fn):
                if not (isinstance(stmt, ast.Return) and stmt.value is not None):
                    continue
                ret = stmt.value
                nodes_to_extract: list[ast.AST] = []
                if isinstance(ret, ast.List):
                    nodes_to_extract.extend(ret.elts)
                elif isinstance(ret, ast.ListComp):
                    nodes_to_extract.append(ret)
                elif isinstance(ret, ast.Name):
                    bound = helper_locals.get(ret.id, [])
                    for item in bound if isinstance(bound, list) else [bound]:
                        if isinstance(item, ast.List):
                            nodes_to_extract.extend(item.elts)
                        elif isinstance(item, ast.ListComp):
                            nodes_to_extract.append(item)
                    if ret.id in list_mutations:
                        nodes_to_extract.extend(list_mutations[ret.id])
                for elt in nodes_to_extract:
                    if isinstance(elt, ast.ListComp):
                        parsed_list = self._expand_list_comp_row(elt, helper_locals)
                    elif isinstance(elt, ast.Call):
                        parsed_list = self.parse_button_elements(elt, helper_locals, allow_row_helper=False)
                    else:
                        one = self.parse_button_element(elt, helper_locals)
                        parsed_list = [one] if one is not None else []
                    for b in parsed_list:
                        if b.line_number is None:
                            b.line_number = getattr(call_node, "lineno", None)
                        key = (b.text, b.callback_data)
                        if key not in seen_keys:
                            seen_keys.add(key)
                            buttons.append(b)
        finally:
            self.state.current_filepath = prev_file
        return buttons

    def _resolve_button_helper_call(
        self,
        call_node: ast.Call,
        caller_locals: Optional[Dict[str, Any]],
        filepath: Optional[Path],
    ) -> Optional[Button]:
        found = self._lookup_button_helper(call_node, filepath)
        if found is None:
            return None
        helper_fn, helper_file = found
        helper_locals, helper_constants, all_prefixes, all_fields, helper_fw = self._bind_call_locals(
            call_node, helper_fn, helper_file, caller_locals, filepath
        )

        for stmt in iter_scope_nodes(helper_fn):
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        helper_locals.setdefault(tgt.id, []).append(stmt.value)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                helper_locals.setdefault(stmt.target.id, []).append(stmt.value)

        for stmt in iter_scope_nodes(helper_fn):
            if not (isinstance(stmt, ast.Return) and stmt.value is not None):
                continue
            ret_node: Optional[ast.AST] = stmt.value
            if isinstance(ret_node, ast.Name) and ret_node.id in helper_locals:
                bound = helper_locals[ret_node.id]
                items = bound if isinstance(bound, list) else [bound]
                ret_node = next(
                    (item for item in reversed(items) if isinstance(item, (ast.Call, ast.Dict))),
                    None,
                )
            btn: Optional[Button] = None
            if isinstance(ret_node, ast.Call) and is_button_constructor_call(ret_node):
                btn = parse_button_call(
                    ret_node,
                    helper_locals,
                    helper_constants,
                    self.state.custom_emoji_ids,
                    framework=helper_fw,
                    callback_prefixes=all_prefixes,
                    callback_fields=all_fields,
                )
            elif isinstance(ret_node, ast.Dict) and self._is_button_dict_expr(ret_node):
                btn = parse_button_dict(
                    ret_node,
                    helper_locals,
                    helper_constants,
                    self.state.custom_emoji_ids,
                    callback_prefixes=all_prefixes,
                    callback_fields=all_fields,
                )
            if btn is not None:
                btn.line_number = getattr(call_node, "lineno", None) or btn.line_number
                return btn

        return None

    def _register_keyboard_tree_node(
        self,
        filepath: Path,
        name: str,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        class_name: Optional[str] = None,
    ) -> None:
        key = (str(filepath), f"{class_name}.{name}" if class_name else name)
        self._keyboard_fn_defs[key] = (func_node, filepath, class_name)
        self._keyboard_fn_defs.setdefault((str(filepath), name), (func_node, filepath, class_name))

    def extract_keyboards(self, tree: ast.AST, filepath: Path) -> None:
        """Finds functions, class methods, or module assignments constructing Telegram keyboards."""
        self.state.current_filepath = filepath
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        self.state.module_keyboards.setdefault(file_str, {})
        active_constants = get_constants_for_file(self.state, filepath)

        mod_local_vars: Dict[str, List[ast.AST]] = {}
        mod_list_mutations: Dict[str, List[ast.AST]] = {}
        mod_builders: Dict[str, List[Button]] = {}
        mod_builder_types: Dict[str, str] = {}
        mod_builder_adjust: Dict[str, BuilderAdjust] = {}

        for node in getattr(tree, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                kb = self._parse_keyboard_function(node, filepath)
                if kb and kb.rows:
                    self._register_keyboard(filepath, node.name, kb)
                    self._register_keyboard_tree_node(filepath, node.name, node)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        kb = self._parse_keyboard_function(item, filepath, class_name=node.name)
                        if kb and kb.rows:
                            self._register_keyboard(filepath, item.name, kb, class_name=node.name)
                            self._register_keyboard_tree_node(filepath, item.name, item, class_name=node.name)
                    else:
                        self._extract_assign_keyboard(item, filepath, class_name=node.name)
            else:
                collect_stmt_builder_ops(
                    node,
                    builders=mod_builders,
                    builder_types=mod_builder_types,
                    builder_adjust=mod_builder_adjust,
                    parse_button_fn=self.parse_button_element,
                    local_vars=mod_local_vars,
                    active_constants=active_constants,
                    list_mutations=mod_list_mutations,
                    evaluate_assigned=False,
                    parse_buttons_fn=self.parse_button_elements,
                )
                self._extract_assign_keyboard(node, filepath)

        for b_name, b_btns in mod_builders.items():
            if not b_btns or b_name.startswith("__"):
                continue
            built_kb = build_keyboard_from_builder(
                b_name=b_name,
                builders=mod_builders,
                builder_adjust=mod_builder_adjust,
                builder_types=mod_builder_types,
                kb_name=b_name,
                filepath=filepath,
                lineno=getattr(mod_local_vars.get(b_name, [None])[0], "lineno", 0) or 0,
            )
            if built_kb and built_kb.rows:
                self._register_keyboard(filepath, b_name, built_kb)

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
                parse_buttons_fn=self.parse_button_elements,
            )

        return list_mutations, builders, builder_types, builder_adjust

    def _parse_keyboard_function(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
        class_name: Optional[str] = None,
        initial_locals: Optional[Dict[str, List[ast.AST]]] = None,
        kb_name_override: Optional[str] = None,
    ) -> Optional[Keyboard]:
        self.state.current_filepath = filepath
        active_constants = get_constants_for_file(self.state, filepath)
        kb_name = kb_name_override or func_node.name
        local_vars: Dict[str, List[ast.AST]] = {}

        self._collect_param_defaults(
            func_node, active_constants, local_vars, filepath=filepath, class_name=class_name
        )
        if initial_locals:
            for k, v in initial_locals.items():
                local_vars[k] = list(v)
        list_mutations, builders, builder_types, builder_adjust = self._collect_function_body_state(
            func_node, active_constants, local_vars
        )

        branch_kbs: List[Keyboard] = []
        seen_builder_returns: set[str] = set()
        for stmt in iter_scope_nodes(func_node):
            if not (isinstance(stmt, ast.Return) and stmt.value):
                continue
            return_exprs = (
                [stmt.value.body, stmt.value.orelse]
                if isinstance(stmt.value, ast.IfExp)
                else [stmt.value]
            )
            for ret_expr in return_exprs:
                if isinstance(ret_expr, ast.Constant) and ret_expr.value is None:
                    continue
                if isinstance(ret_expr, ast.Call):
                    delegated_name = getattr(ret_expr.func, "attr", None) or getattr(ret_expr.func, "id", None)
                    if delegated_name and delegated_name != kb_name and delegated_name != "as_markup":
                        self.state.module_keyboard_aliases.setdefault(str(filepath), {})[kb_name] = delegated_name
                        if kb_name not in self.state.keyboard_aliases:
                            self.state.keyboard_aliases[kb_name] = delegated_name
                as_markup_call = (
                    ret_expr
                    if isinstance(ret_expr, ast.Call) and getattr(ret_expr.func, "attr", "") == "as_markup"
                    else None
                )
                if as_markup_call is None and isinstance(ret_expr, ast.Name) and ret_expr.id in local_vars:
                    for cand in reversed(local_vars[ret_expr.id]):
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
                        parse_buttons_fn=self.parse_button_elements,
                    )
                    if built_kb and built_kb.rows:
                        if b_rec:
                            seen_builder_returns.add(b_rec)
                        branch_kbs.append(built_kb)
                        continue

                if isinstance(ret_expr, ast.Name) and ret_expr.id in builders and builders[ret_expr.id]:
                    if ret_expr.id not in seen_builder_returns:
                        built_kb = build_keyboard_from_builder(
                            b_name=ret_expr.id,
                            builders=builders,
                            builder_adjust=builder_adjust,
                            builder_types=builder_types,
                            kb_name=kb_name,
                            filepath=filepath,
                            lineno=stmt.lineno,
                        )
                        if built_kb and built_kb.rows:
                            seen_builder_returns.add(ret_expr.id)
                            branch_kbs.append(built_kb)
                            continue

                kb = self.parse_keyboard_expr(ret_expr, kb_name, filepath, stmt.lineno, local_vars, list_mutations)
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
            elif isinstance(val_node, ast.ListComp):
                elt = val_node.elt
                if isinstance(elt, ast.Subscript) and isinstance(elt.value, ast.Name):
                    src_nodes: list[ast.AST] = []
                    for item in local_vars.get(elt.value.id, []):
                        if isinstance(item, (ast.List, ast.Tuple)):
                            src_nodes.extend(item.elts)
                        else:
                            src_nodes.append(item)
                    src_nodes.extend(list_mutations.get(elt.value.id, []))
                    flat_buttons = self._extract_buttons_from_nodes(src_nodes, local_vars)
                    if flat_buttons:
                        rows.extend([b] for b in flat_buttons)
                        continue
                row = self._parse_button_row(elt, local_vars, list_mutations)
                if row:
                    rows.append(row)
                else:
                    comp_btns = self._expand_list_comp_row(val_node, local_vars)
                    if comp_btns:
                        rows.append(comp_btns)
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
                    if isinstance(s_elt, ast.ListComp):
                        buttons.extend(self._expand_list_comp_row(s_elt, local_vars))
                    else:
                        buttons.extend(self.parse_button_elements(s_elt, local_vars))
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
                row.extend(self.parse_button_elements(candidate, local_vars))
            elif isinstance(candidate, ast.Dict):
                btn = self.parse_button_element(candidate, local_vars)
                if btn:
                    row.append(btn)

        if row_var_id and row_var_id in muts:
            row.extend(self._extract_buttons_from_nodes(muts[row_var_id], local_vars))

        return row

    def _parse_helper_call(self, call_node: ast.Call) -> Optional[Button]:
        return parse_helper_call(call_node, get_constants_for_file(self.state))

    @staticmethod
    def _flatten_branch_exprs(exprs: Sequence[ast.AST]) -> List[ast.expr]:
        out: List[ast.expr] = []
        for item in exprs:
            if isinstance(item, ast.IfExp):
                out.extend(KeyboardParser._flatten_branch_exprs([item.body, item.orelse]))
            elif isinstance(item, ast.expr):
                out.append(item)
        return out

    @staticmethod
    def _extract_callback_expr_variants(
        call_node: ast.Call,
        local_vars: Optional[Dict[str, Any]],
    ) -> Optional[Tuple[str, List[ast.expr]]]:
        """Detects `callback_data=var` or `IfExp` with multiple branch expressions."""
        cb_expr: Optional[ast.AST] = None
        for kw in call_node.keywords:
            if kw.arg == "callback_data":
                cb_expr = kw.value
                break
        if cb_expr is None and len(call_node.args) >= 3:
            cb_expr = call_node.args[2]
        elif cb_expr is None and len(call_node.args) == 2:
            cb_expr = call_node.args[1]
        if isinstance(cb_expr, ast.IfExp):
            return "__ifexp__", KeyboardParser._flatten_branch_exprs([cb_expr])
        if local_vars and isinstance(cb_expr, ast.Name) and cb_expr.id in local_vars:
            bound = local_vars[cb_expr.id]
            if (
                isinstance(bound, list)
                and bound
                and all(isinstance(item, ast.expr) and not _ast_uses_name(item, cb_expr.id) for item in bound)
            ):
                if len(bound) == 1 and isinstance(bound[0], ast.IfExp):
                    flattened = KeyboardParser._flatten_branch_exprs(bound)
                    if len(flattened) > 1 and all(not isinstance(item, ast.Name) for item in flattened):
                        return cb_expr.id, flattened
                elif len(bound) > 1:
                    return cb_expr.id, KeyboardParser._flatten_branch_exprs(bound)
        return None

    def parse_button_elements(
        self,
        elt_node: ast.AST,
        local_vars: Optional[Dict[str, Any]] = None,
        *,
        allow_row_helper: bool = True,
    ) -> List[Button]:
        """Parses an AST node into one or more `Button`s (row helpers, button helpers, multi-branch `cb`)."""
        target = self.state.current_filepath
        if isinstance(elt_node, ast.Call) and not is_button_constructor_call(elt_node):
            if allow_row_helper:
                row_btns = self._resolve_row_helper_call(elt_node, local_vars, target)
                if row_btns:
                    return row_btns
            resolved = self._resolve_button_helper_call(elt_node, local_vars, target)
            if resolved is not None:
                return [resolved]
            helper_btn = self._parse_helper_call(elt_node)
            if helper_btn is not None:
                return [helper_btn]

        if isinstance(elt_node, ast.Call):
            variants = self._extract_callback_expr_variants(elt_node, local_vars)
            if variants is not None:
                var_name, branch_exprs = variants
                out: List[Button] = []
                seen_cbs: set[str | None] = set()
                for b_expr in branch_exprs:
                    if var_name == "__ifexp__" and isinstance(b_expr, ast.expr):
                        cloned = ast.Call(
                            func=elt_node.func,
                            args=[b_expr if idx == 2 or (len(elt_node.args) == 2 and idx == 1) else a for idx, a in enumerate(elt_node.args)],
                            keywords=[
                                ast.keyword(arg=kw.arg, value=b_expr if kw.arg == "callback_data" else kw.value)
                                for kw in elt_node.keywords
                            ],
                        )
                        ast.copy_location(cloned, elt_node)
                        btn = self.parse_button_element(cloned, local_vars)
                    else:
                        branch_locals = dict(local_vars or {})
                        branch_locals[var_name] = [b_expr]
                        btn = self.parse_button_element(elt_node, branch_locals)
                    if btn is not None and btn.callback_data not in seen_cbs:
                        seen_cbs.add(btn.callback_data)
                        out.append(btn)
                if out:
                    return out

        btn = self.parse_button_element(elt_node, local_vars)
        return [btn] if btn is not None else []

    def _resolve_scalar_helper_call(
        self,
        call_node: ast.Call,
        caller_locals: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Evaluates simple pure callback-maker helpers (e.g. `return f\"{PREFIX}:{idx}\"`)"""
        target = self.state.current_filepath
        if target is None:
            return None
        resolved = resolve_handler_function(self.state, call_node.func, target)
        if resolved is None:
            return None
        helper_fn, helper_file = resolved
        if helper_fn.body and len(helper_fn.body) > 6:
            return None
        ret_exprs = [
            stmt.value
            for stmt in iter_scope_nodes(helper_fn)
            if isinstance(stmt, ast.Return) and stmt.value is not None
        ]
        if len(ret_exprs) != 1:
            return None
        ret_val = ret_exprs[0]
        if not isinstance(ret_val, (ast.JoinedStr, ast.BinOp, ast.Constant)):
            return None
        helper_locals, helper_constants, _, _, _ = self._bind_call_locals(
            call_node, helper_fn, helper_file, caller_locals, target
        )
        val = _ast_to_value(ret_val, helper_locals, helper_constants)
        if isinstance(val, str) and val and not val.startswith("$"):
            return val
        return None

    def parse_button_element(
        self,
        elt_node: ast.AST,
        local_vars: Optional[Dict[str, Any]] = None,
    ) -> Optional[Button]:
        """Parses a button AST node using current file framework hints and constants."""
        target = self.state.current_filepath
        framework = self.state.file_frameworks.get(str(target), "") if target is not None else ""
        if isinstance(elt_node, ast.Call) and not is_button_constructor_call(elt_node):
            resolved = self._resolve_button_helper_call(elt_node, local_vars, target)
            if resolved is not None:
                return resolved
        return parse_button_element(
            elt_node=elt_node,
            local_vars=local_vars,
            active_constants=get_constants_for_file(self.state),
            custom_emoji_ids=self.state.custom_emoji_ids,
            framework=framework,
            callback_prefixes=get_callback_prefixes_for_file(self.state, target),
            callback_fields=get_callback_fields_for_file(self.state, target),
            scalar_helper_resolver=self._resolve_scalar_helper_call,
        )

    def _lookup_in_files(
        self,
        file_strs: Sequence[str],
        kb_name: str,
    ) -> tuple[Optional[Keyboard], bool]:
        """Looks up `kb_name` across candidate files; returns `(kb, is_ambiguous)`."""
        hits: list[Keyboard] = []
        for fstr in dict.fromkeys(file_strs):
            kb = _lookup_in_kb_dict(
                self.state.module_keyboards.get(fstr),
                kb_name,
                self.state.module_keyboard_aliases.get(fstr),
            )
            if kb is not None:
                hits.append(kb)
        if len(hits) == 1:
            return hits[0], False
        if len(hits) > 1:
            return None, True
        return None, False

    def get_keyboard(self, kb_ref: str, filepath: Optional[Path] = None) -> Optional[Keyboard]:
        """Resolves a keyboard by reference name, respecting imports, file/module scope, and ambiguity."""
        if not kb_ref:
            return None

        target = filepath or self.state.current_filepath
        imports = self.state.file_imports.get(str(target), {}) if target is not None else {}
        is_ambiguous_mod_ref = False

        # 1. Qualified module lookup: e.g. "admin.menu_kb" or "app.keyboards.currency.keyboard"
        if "." in kb_ref:
            parts = kb_ref.split(".")
            for split_idx in range(len(parts) - 1, 1, -1):
                prefix_parts = tuple(parts[:split_idx])
                attr_part = ".".join(parts[split_idx:])
                matched_files = [
                    fk for fk in self.state.module_keyboards
                    if Path(fk).with_suffix("").parts[-len(prefix_parts):] == prefix_parts
                ]
                kb, amb = self._lookup_in_files(matched_files, attr_part)
                if kb is not None:
                    return kb
                if amb:
                    is_ambiguous_mod_ref = True

            if not is_ambiguous_mod_ref and imports:
                # 1a. Resolve via explicit imports (e.g. `from app.keyboards import currency`, `currency.keyboard`)
                for split_idx in range(len(parts) - 1, 0, -1):
                    head = parts[0]
                    if head not in imports:
                        continue
                    imported_base = imports[head]
                    if split_idx > 1:
                        mod_dotted = f"{imported_base}.{'.'.join(parts[1:split_idx])}"
                    else:
                        mod_dotted = imported_base
                    attr_part = ".".join(parts[split_idx:])
                    mod_files = _find_module_files(self.state, mod_dotted)
                    kb, amb = self._lookup_in_files(mod_files, attr_part)
                    if kb is not None:
                        return kb
                    if amb:
                        is_ambiguous_mod_ref = True
                        break
                    # Handle `from mod import HelperClass` with `HelperClass.build`
                    if split_idx == 1 and "." in imported_base:
                        parent_mod, sym_name = imported_base.rsplit(".", 1)
                        parent_files = _find_module_files(self.state, parent_mod)
                        kb, amb = self._lookup_in_files(parent_files, f"{sym_name}.{attr_part}")
                        if kb is not None:
                            return kb
                        if amb:
                            is_ambiguous_mod_ref = True
                            break

            if not is_ambiguous_mod_ref:
                mod_part, name_part = kb_ref.split(".", 1)
                stem_owners = sorted(self.state.stem_to_files.get(mod_part, set()))
                kb, amb = self._lookup_in_files(stem_owners, name_part)
                if kb is not None:
                    return kb
                if amb:
                    is_ambiguous_mod_ref = True

        # 2. Local file/module lookup (exact file path prioritized over direct import & stem)
        if target is not None and not is_ambiguous_mod_ref:
            file_str = str(target)
            file_aliases = self.state.module_keyboard_aliases.get(file_str, self.state.keyboard_aliases)
            local_dict = self.state.module_keyboards.get(file_str)
            kb = _lookup_in_kb_dict(local_dict, kb_ref, file_aliases)
            if kb:
                return kb
            if "." not in kb_ref and kb_ref in imports and "." in imports[kb_ref]:
                mod_part, sym_name = imports[kb_ref].rsplit(".", 1)
                mod_files = _find_module_files(self.state, mod_part)
                kb, amb = self._lookup_in_files(mod_files, sym_name)
                if kb is not None:
                    return kb
                if amb:
                    is_ambiguous_mod_ref = True
            if not is_ambiguous_mod_ref:
                stem_owners = sorted(self.state.stem_to_files.get(target.stem, set()))
                kb, amb = self._lookup_in_files(stem_owners, kb_ref)
                if kb is not None:
                    return kb
                if amb:
                    is_ambiguous_mod_ref = True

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
        reparse_locals: Dict[str, List[ast.AST]] = {}
        reparse_suffix_parts: Dict[str, str] = {}
        reparse_param_hints = ("prefix", "cb_prefix", "callback_prefix", "callback_data", "cb", "action")
        for idx, arg_node in enumerate(call_node.args):
            if idx >= len(param_info):
                continue
            param_name, def_str = param_info[idx]
            passed = _ast_to_value(arg_node, local_body_vars, active_constants)
            if isinstance(passed, str) and passed:
                if not passed.startswith("$") and param_name.lower() in reparse_param_hints:
                    reparse_locals[param_name] = [ast.Constant(value=passed)]
                    reparse_suffix_parts[param_name] = passed
                if def_str and not passed.startswith("$") and passed != def_str:
                    substitutions[def_str] = passed
                    param_substitutions[param_name] = passed

        param_dict = dict(param_info)
        for kw in call_node.keywords:
            if not (kw.arg and kw.arg in param_dict):
                continue
            def_str = param_dict[kw.arg]
            passed = _ast_to_value(kw.value, local_body_vars, active_constants)
            if isinstance(passed, str) and passed:
                if not passed.startswith("$") and kw.arg.lower() in reparse_param_hints:
                    reparse_locals[kw.arg] = [ast.Constant(value=passed)]
                    reparse_suffix_parts[kw.arg] = passed
                if def_str and not passed.startswith("$") and passed != def_str:
                    substitutions[def_str] = passed
                    param_substitutions[kw.arg] = passed

        local_kbs = (
            self.state.module_keyboards.get(str(target_file), {})
            if target_file is not None
            else self.keyboards
        )

        if not substitutions and reparse_locals and reparse_suffix_parts:
            fn_entry = self._keyboard_fn_defs.get((base_kb.source_file, base_kb.name)) or self._keyboard_fn_defs.get(
                (str(target_file or ""), base_kb.name)
            )
            if fn_entry is not None:
                fn_node, fn_path, fn_cls = fn_entry
                suffix = "&".join(
                    f"{p_name}={quote(val, safe='')}"
                    for p_name, val in sorted(reparse_suffix_parts.items())
                )
                spec_name = f"{base_kb.name}:{suffix}"
                if spec_name in local_kbs:
                    return spec_name
                spec_kb = self._parse_keyboard_function(
                    fn_node,
                    fn_path,
                    class_name=fn_cls,
                    initial_locals=reparse_locals,
                    kb_name_override=spec_name,
                )
                if spec_kb and spec_kb.rows:
                    if target_file is None or spec_name not in self.keyboards:
                        self.keyboards[spec_name] = spec_kb
                    if target_file is not None:
                        file_str = str(target_file)
                        self.state.stem_to_files.setdefault(target_file.stem, set()).add(file_str)
                        self.state.module_keyboards.setdefault(file_str, {})[spec_name] = spec_kb
                    return spec_name

        if not substitutions:
            return kb_name

        suffix = "&".join(
            f"{p_name}={quote(val, safe='')}"
            for p_name, val in sorted(param_substitutions.items())
        )
        spec_name = f"{base_kb.name}:{suffix}"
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

    def collect_file_callbacks(self, tree: ast.AST, filepath: Path) -> None:
        """Records static/dynamic callback values from button calls anywhere in `tree`."""
        from tg_flowmap.sast.decorator_filters import callback_is_dynamic

        prev_file = self.state.current_filepath
        self.state.current_filepath = filepath
        active_constants = get_constants_for_file(self.state, filepath)

        def _scan_scope(scope_node: ast.AST, scope_locals: Dict[str, List[ast.AST]]) -> None:
            for node in iter_scope_nodes(scope_node):
                collect_stmt_builder_ops(
                    node,
                    builders={},
                    builder_types={},
                    builder_adjust={},
                    parse_button_fn=self.parse_button_element,
                    local_vars=scope_locals,
                    active_constants=active_constants,
                    list_mutations={},
                    evaluate_assigned=False,
                )
                if isinstance(node, ast.Call) and is_button_constructor_call(node):
                    for btn in self.parse_button_elements(node, scope_locals, allow_row_helper=False):
                        if btn.callback_data and btn.callback_data not in ("$dynamic", "*"):
                            is_dyn = callback_is_dynamic(btn.callback_data, btn.callback_dynamic)
                            self.state.discovered_callbacks.add((btn.callback_data, is_dyn))
                elif isinstance(node, ast.Dict) and self._is_button_dict_expr(node):
                    dict_btn = self.parse_button_element(node, scope_locals)
                    if dict_btn is not None and dict_btn.callback_data and dict_btn.callback_data not in ("$dynamic", "*"):
                        is_dyn = callback_is_dynamic(dict_btn.callback_data, dict_btn.callback_dynamic)
                        self.state.discovered_callbacks.add((dict_btn.callback_data, is_dyn))

        try:
            mod_locals: Dict[str, List[ast.AST]] = {}
            _scan_scope(tree, mod_locals)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn_locals = {k: list(v) for k, v in mod_locals.items()}
                    self._collect_param_defaults(node, active_constants, fn_locals, filepath=filepath)
                    _scan_scope(node, fn_locals)
        finally:
            self.state.current_filepath = prev_file
