from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from tg_flowmap.core.models import Button
from tg_flowmap.sast.builder_utils import (
    collect_stmt_builder_ops,
    extract_receiver_name,
    iter_scope_nodes,
)
from tg_flowmap.sast.button_parser import (
    is_button_constructor_call,
    parse_button_call,
    parse_button_dict,
)
from tg_flowmap.sast.callback_factory_parser import (
    extract_callback_factory_info,
    fallback_dynamic_action,
    resolve_var_call,
)
from tg_flowmap.sast.evaluator import ast_to_value
from tg_flowmap.sast.parse_state import (
    AstParseState,
    find_module_files,
    get_callback_fields_for_file,
    get_callback_prefixes_for_file,
    get_constants_for_file,
    resolve_handler_function,
)

RegisteredHelper = tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]
_BUTTON_DICT_ACTION_KEYS = frozenset(
    {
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


def ast_uses_name(node: ast.AST, name: str) -> bool:
    return any(isinstance(sub, ast.Name) and sub.id == name for sub in ast.walk(node))


def is_button_dict_expr(node: ast.AST) -> bool:
    if not isinstance(node, ast.Dict):
        return False
    keys = {str(k.value) for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    if "inline_keyboard" in keys or "keyboard" in keys:
        return False
    return "text" in keys or bool(keys & _BUTTON_DICT_ACTION_KEYS)


def _is_keyboard_like_return(ret: ast.AST) -> bool:
    if isinstance(ret, ast.Call):
        r_name = (getattr(ret.func, "attr", None) or getattr(ret.func, "id", "") or "").lower()
        return "markup" in r_name or ("keyboard" in r_name and "button" not in r_name)
    if isinstance(ret, ast.Dict):
        dict_keys = {str(k.value) for k in ret.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        return "inline_keyboard" in dict_keys or "keyboard" in dict_keys
    return False


def _is_button_return_stmt(ret: ast.AST, local_assigns: dict[str, ast.AST]) -> bool | None:
    if isinstance(ret, ast.Name) and ret.id in local_assigns:
        ret = local_assigns[ret.id]
    if _is_keyboard_like_return(ret):
        return False
    if isinstance(ret, ast.Call) and is_button_constructor_call(ret):
        return True
    if isinstance(ret, ast.Dict) and is_button_dict_expr(ret):
        return True
    return None


def is_button_helper_function(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    local_assigns: dict[str, ast.AST] = {}
    has_button_return = False
    for stmt in iter_scope_nodes(func_node):
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    local_assigns[tgt.id] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            local_assigns[stmt.target.id] = stmt.value
        elif isinstance(stmt, ast.Return) and stmt.value is not None:
            verdict = _is_button_return_stmt(stmt.value, local_assigns)
            if verdict is False:
                return False
            if verdict is True:
                has_button_return = True
    return has_button_return


def _collect_row_list_vars(stmt: ast.AST, local_list_vars: set[str]) -> None:
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        val = stmt.value
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        if isinstance(val, (ast.List, ast.ListComp)):
            for tgt in targets:
                if isinstance(tgt, ast.Name):
                    local_list_vars.add(tgt.id)
    elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        if isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr in ("append", "extend"):
            if isinstance(stmt.value.func.value, ast.Name):
                local_list_vars.add(stmt.value.func.value.id)


def is_row_helper_function(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    has_button_expr = False
    has_list_return = False
    local_list_vars: set[str] = set()
    for stmt in iter_scope_nodes(func_node):
        _collect_row_list_vars(stmt, local_list_vars)
        if isinstance(stmt, ast.Call) and is_button_constructor_call(stmt):
            has_button_expr = True
        elif isinstance(stmt, ast.Return) and stmt.value is not None:
            ret = stmt.value
            if _is_keyboard_like_return(ret):
                return False
            if isinstance(ret, (ast.List, ast.ListComp)):
                has_list_return = True
            elif isinstance(ret, ast.Name) and ret.id in local_list_vars:
                has_list_return = True
    return has_button_expr and has_list_return


def lookup_registered_helper(
    state: AstParseState,
    call_node: ast.Call,
    filepath: Path | None,
    lookup_scoped: Callable[[AstParseState, str, Path | None], RegisteredHelper | None],
    module_helpers: Mapping[str, Mapping[str, RegisteredHelper]],
) -> RegisteredHelper | None:
    qual_name = extract_receiver_name(call_node.func)
    bare_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "") or ""
    if qual_name:
        found = lookup_scoped(state, qual_name, filepath)
        if found is not None:
            return found
        if "." in qual_name:
            mod_part, fn_part = qual_name.rsplit(".", 1)
            target_file = filepath or state.current_filepath
            imports = state.file_imports.get(str(target_file), {}) if target_file is not None else {}
            if mod_part in imports:
                candidate_files = find_module_files(state, imports[mod_part])
            elif "." not in mod_part:
                candidate_files = sorted(state.stem_to_files.get(mod_part, set()))
            else:
                candidate_files = []
            hits = [
                helper
                for owner_file in dict.fromkeys(candidate_files)
                if (helper := module_helpers.get(owner_file, {}).get(fn_part)) is not None
            ]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                return None
    return lookup_scoped(state, bare_name, filepath) if bare_name else None


def _bind_single_helper_arg(
    pname: str,
    arg_expr: ast.AST,
    eval_locals: dict[str, Any],
    eval_consts: dict[str, Any],
    prefixes: dict[str, str],
    fields: dict[str, tuple[str, ...]],
    helper_locals: dict[str, Any],
) -> None:
    val = ast_to_value(arg_expr, eval_locals, eval_consts)
    if val is None:
        cb_call = resolve_var_call(arg_expr, eval_locals)
        if cb_call is not None:
            packed, is_struct = extract_callback_factory_info(
                cb_call, eval_locals, eval_consts, prefixes, fields
            )
            if packed is not None:
                val = packed
                if is_struct:
                    helper_locals[f"__structured_{pname}"] = True
    if val is None:
        val = fallback_dynamic_action(arg_expr) or f"${pname}"
    helper_locals[pname] = [ast.Constant(value=val)]


def bind_call_locals(
    state: AstParseState,
    call_node: ast.Call,
    helper_fn: ast.FunctionDef | ast.AsyncFunctionDef,
    helper_file: Path,
    caller_locals: dict[str, Any] | None,
    filepath: Path | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str], dict[str, tuple[str, ...]], str]:
    caller_file = filepath or state.current_filepath
    c_locals = caller_locals or {}
    caller_constants = get_constants_for_file(state, caller_file)
    caller_prefixes = get_callback_prefixes_for_file(state, caller_file)
    caller_fields = get_callback_fields_for_file(state, caller_file)

    helper_constants = get_constants_for_file(state, helper_file)
    helper_prefixes = get_callback_prefixes_for_file(state, helper_file)
    helper_fields = get_callback_fields_for_file(state, helper_file)
    helper_fw = state.file_frameworks.get(str(helper_file), "")

    all_prefixes = {**caller_prefixes, **helper_prefixes}
    all_fields = {**caller_fields, **helper_fields}
    helper_locals: dict[str, Any] = {}
    fn_args = getattr(helper_fn, "args", None)
    if fn_args is None:
        return helper_locals, helper_constants, all_prefixes, all_fields, helper_fw

    all_pos = [
        *[a.arg for a in getattr(fn_args, "posonlyargs", [])],
        *[a.arg for a in getattr(fn_args, "args", [])],
    ]
    defaults = list(getattr(fn_args, "defaults", []))
    default_start = len(all_pos) - len(defaults)
    has_cls_receiver = isinstance(call_node.func, ast.Attribute) and bool(all_pos) and all_pos[0] in ("self", "cls")
    pos_bind = all_pos[1:] if has_cls_receiver else all_pos

    for idx, arg_expr in enumerate(call_node.args):
        if idx < len(pos_bind):
            _bind_single_helper_arg(
                pos_bind[idx], arg_expr, c_locals, caller_constants, all_prefixes, all_fields, helper_locals
            )
    for kw in call_node.keywords:
        if kw.arg:
            _bind_single_helper_arg(
                kw.arg, kw.value, c_locals, caller_constants, all_prefixes, all_fields, helper_locals
            )
    for idx, pname in enumerate(all_pos):
        if not (idx == 0 and has_cls_receiver) and pname not in helper_locals and idx >= default_start:
            _bind_single_helper_arg(
                pname, defaults[idx - default_start], {}, helper_constants, helper_prefixes, helper_fields, helper_locals
            )
    for kw_arg, kw_def in zip(getattr(fn_args, "kwonlyargs", []), getattr(fn_args, "kw_defaults", []), strict=True):
        if kw_arg.arg not in helper_locals and kw_def is not None:
            _bind_single_helper_arg(
                kw_arg.arg, kw_def, {}, helper_constants, helper_prefixes, helper_fields, helper_locals
            )

    return helper_locals, helper_constants, all_prefixes, all_fields, helper_fw


def _collect_row_return_nodes(
    ret: ast.AST,
    helper_locals: dict[str, Any],
    list_mutations: dict[str, list[ast.AST]],
) -> list[ast.AST]:
    nodes: list[ast.AST] = []
    if isinstance(ret, ast.List):
        nodes.extend(ret.elts)
    elif isinstance(ret, ast.ListComp):
        nodes.append(ret)
    elif isinstance(ret, ast.Name):
        bound = helper_locals.get(ret.id, [])
        for item in bound if isinstance(bound, list) else [bound]:
            if isinstance(item, ast.List):
                nodes.extend(item.elts)
            elif isinstance(item, ast.ListComp):
                nodes.append(item)
        if ret.id in list_mutations:
            nodes.extend(list_mutations[ret.id])
    return nodes


def resolve_row_helper_call(
    state: AstParseState,
    call_node: ast.Call,
    found: RegisteredHelper,
    caller_locals: dict[str, Any] | None,
    filepath: Path | None,
    *,
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
    expand_list_comp_fn: Callable[[ast.ListComp, dict[str, list[ast.AST]]], list[Button]],
) -> list[Button]:
    helper_fn, helper_file = found
    helper_locals, helper_constants, _, _, _ = bind_call_locals(
        state, call_node, helper_fn, helper_file, caller_locals, filepath
    )
    list_mutations: dict[str, list[ast.AST]] = {}
    for stmt in iter_scope_nodes(helper_fn):
        collect_stmt_builder_ops(
            stmt,
            builders={},
            builder_types={},
            builder_adjust={},
            parse_button_fn=parse_button_fn,
            local_vars=helper_locals,
            active_constants=helper_constants,
            list_mutations=list_mutations,
            evaluate_assigned=False,
        )

    buttons: list[Button] = []
    seen_keys: set[tuple[str, str | None]] = set()
    prev_file = state.current_filepath
    state.current_filepath = helper_file
    try:
        for stmt in iter_scope_nodes(helper_fn):
            if not (isinstance(stmt, ast.Return) and stmt.value is not None):
                continue
            for elt in _collect_row_return_nodes(stmt.value, helper_locals, list_mutations):
                if isinstance(elt, ast.ListComp):
                    parsed_list = expand_list_comp_fn(elt, helper_locals)
                elif isinstance(elt, ast.Call):
                    parsed_list = parse_buttons_fn(elt, helper_locals, allow_row_helper=False)
                else:
                    one = parse_button_fn(elt, helper_locals)
                    parsed_list = [one] if one is not None else []
                for btn in parsed_list:
                    if btn.line_number is None:
                        btn.line_number = getattr(call_node, "lineno", None)
                    key = (btn.text, btn.callback_data)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        buttons.append(btn)
    finally:
        state.current_filepath = prev_file
    return buttons


def _resolve_return_button_node(
    ret_node: ast.AST,
    helper_locals: dict[str, Any],
    helper_constants: dict[str, Any],
    custom_emoji_ids: set[str],
    helper_fw: str,
    all_prefixes: dict[str, str],
    all_fields: dict[str, tuple[str, ...]],
) -> Button | None:
    resolved_node: ast.AST | None = ret_node
    if isinstance(ret_node, ast.Name) and ret_node.id in helper_locals:
        bound = helper_locals[ret_node.id]
        items = bound if isinstance(bound, list) else [bound]
        resolved_node = next((item for item in reversed(items) if isinstance(item, (ast.Call, ast.Dict))), None)
    if isinstance(resolved_node, ast.Call) and is_button_constructor_call(resolved_node):
        return parse_button_call(
            resolved_node, helper_locals, helper_constants, custom_emoji_ids,
            framework=helper_fw, callback_prefixes=all_prefixes, callback_fields=all_fields,
        )
    if isinstance(resolved_node, ast.Dict) and is_button_dict_expr(resolved_node):
        return parse_button_dict(
            resolved_node, helper_locals, helper_constants, custom_emoji_ids,
            callback_prefixes=all_prefixes, callback_fields=all_fields,
        )
    return None


def resolve_button_helper_call(
    state: AstParseState,
    call_node: ast.Call,
    found: RegisteredHelper,
    caller_locals: dict[str, Any] | None,
    filepath: Path | None,
) -> Button | None:
    helper_fn, helper_file = found
    helper_locals, helper_constants, all_prefixes, all_fields, helper_fw = bind_call_locals(
        state, call_node, helper_fn, helper_file, caller_locals, filepath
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
        btn = _resolve_return_button_node(
            stmt.value, helper_locals, helper_constants, state.custom_emoji_ids,
            helper_fw, all_prefixes, all_fields,
        )
        if btn is not None:
            btn.line_number = getattr(call_node, "lineno", None) or btn.line_number
            return btn
    return None


def resolve_scalar_helper_call(
    state: AstParseState,
    call_node: ast.Call,
    caller_locals: dict[str, Any] | None = None,
) -> str | None:
    """Evaluates simple pure callback-maker helpers (e.g. `return f"{PREFIX}:{idx}"`)."""
    target = state.current_filepath
    if target is None:
        return None
    resolved = resolve_handler_function(state, call_node.func, target)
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
    if len(ret_exprs) != 1 or not isinstance(ret_exprs[0], (ast.JoinedStr, ast.BinOp, ast.Constant)):
        return None
    helper_locals, helper_constants, _, _, _ = bind_call_locals(
        state, call_node, helper_fn, helper_file, caller_locals, target
    )
    val = ast_to_value(ret_exprs[0], helper_locals, helper_constants)
    return val if isinstance(val, str) and val and not val.startswith("$") else None


def flatten_branch_exprs(exprs: Sequence[ast.AST]) -> list[ast.expr]:
    out: list[ast.expr] = []
    for item in exprs:
        if isinstance(item, ast.IfExp):
            out.extend(flatten_branch_exprs([item.body, item.orelse]))
        elif isinstance(item, ast.expr):
            out.append(item)
    return out


def extract_callback_expr_variants(
    call_node: ast.Call,
    local_vars: dict[str, Any] | None,
) -> tuple[str, list[ast.expr]] | None:
    """Detects `callback_data=var` or `IfExp` with multiple branch expressions."""
    cb_expr: ast.AST | None = next((kw.value for kw in call_node.keywords if kw.arg == "callback_data"), None)
    if cb_expr is None and len(call_node.args) >= 3:
        cb_expr = call_node.args[2]
    elif cb_expr is None and len(call_node.args) == 2:
        cb_expr = call_node.args[1]
    if isinstance(cb_expr, ast.IfExp):
        return "__ifexp__", flatten_branch_exprs([cb_expr])
    if local_vars and isinstance(cb_expr, ast.Name) and cb_expr.id in local_vars:
        bound = local_vars[cb_expr.id]
        if (
            isinstance(bound, list)
            and bound
            and all(isinstance(item, ast.expr) and not ast_uses_name(item, cb_expr.id) for item in bound)
        ):
            if len(bound) == 1 and isinstance(bound[0], ast.IfExp):
                flattened = flatten_branch_exprs(bound)
                if len(flattened) > 1 and all(not isinstance(item, ast.Name) for item in flattened):
                    return cb_expr.id, flattened
            elif len(bound) > 1:
                return cb_expr.id, flatten_branch_exprs(bound)
    return None
