from __future__ import annotations

import ast
from typing import Any

from tg_flowmap.sast.evaluator import StaticRecord, ast_to_value

_IGNORED_CALLBACK_FACTORY_NAMES = ("str", "int", "float", "len", "bool", "range", "pack")
_ACTION_FIELD_NAMES = ("action", "act", "type")


def fallback_dynamic_action(raw_node: ast.AST | None) -> str | None:
    if raw_node is None:
        return None
    if isinstance(raw_node, ast.Constant) and (raw_node.value is None or raw_node.value == ""):
        return None
    if isinstance(raw_node, ast.Name):
        return f"${raw_node.id}"
    if isinstance(raw_node, ast.Attribute):
        return f"${raw_node.attr}"
    return "$dynamic"


def resolve_var_call(expr: ast.AST, local_vars: dict[str, Any]) -> ast.Call | None:
    if isinstance(expr, ast.Call):
        return expr
    if isinstance(expr, ast.Name) and expr.id in local_vars:
        bound = local_vars[expr.id]
        items = bound if isinstance(bound, list) else [bound]
        for item in reversed(items):
            if isinstance(item, ast.Call):
                return item
    return None


def _is_static_field_val(val: Any) -> bool:
    if val is None or val == "":
        return False
    if isinstance(val, str):
        return not val.startswith("$") and "*" not in val
    return True


def _resolve_factory_target(
    value_node: ast.Call,
    local_vars: dict[str, Any],
    callback_prefixes: dict[str, str] | None,
    callback_fields: dict[str, tuple[str, ...]] | None,
) -> tuple[ast.Call, str, bool, bool] | None:
    call_node = value_node
    via_pack = isinstance(call_node.func, ast.Attribute) and call_node.func.attr == "pack"
    if via_pack and isinstance(call_node.func, ast.Attribute):
        inner = resolve_var_call(call_node.func.value, local_vars)
        if inner is None:
            return None
        call_node = inner

    via_create = False
    if isinstance(call_node.func, ast.Attribute) and call_node.func.attr == "create":
        owner_name = getattr(call_node.func.value, "id", None) or getattr(call_node.func.value, "attr", "")
        in_known = owner_name in (callback_prefixes or {}) or owner_name in (callback_fields or {})
        call_name = owner_name if owner_name and in_known else ""
        via_create = bool(call_name)
    else:
        call_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "")

    if not call_name or call_name in _IGNORED_CALLBACK_FACTORY_NAMES:
        return None
    return call_node, call_name, via_pack, via_create


def _format_factory_fields(
    call_node: ast.Call,
    fields: tuple[str, ...],
    effective_prefix: str,
    has_prefix: bool,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
) -> tuple[str, bool]:
    bound_nodes: dict[str, ast.AST] = {
        fields[idx]: arg_node for idx, arg_node in enumerate(call_node.args) if idx < len(fields)
    }
    for kw in call_node.keywords:
        if kw.arg and kw.arg in fields:
            bound_nodes[kw.arg] = kw.value

    parts: list[str] = []
    has_action_field = False
    action_static = True
    for fname in fields:
        if fname not in bound_nodes:
            parts.append("*")
            if fname in _ACTION_FIELD_NAMES:
                has_action_field = True
                action_static = False
            continue
        bound_expr = bound_nodes[fname]
        val = ast_to_value(bound_expr, local_vars, active_constants)
        if val is not None and str(val) != "":
            part_str = str(val)
            is_static = _is_static_field_val(val)
        else:
            part_str = fallback_dynamic_action(bound_expr) or "$dynamic"
            is_static = False
        parts.append(part_str)
        if fname in _ACTION_FIELD_NAMES:
            has_action_field = True
            if not is_static:
                action_static = False

    structured_static = (has_prefix or bool(fields)) and (not has_action_field or action_static)
    return f"{effective_prefix}:{':'.join(parts)}", structured_static


def extract_callback_factory_info(
    value_node: ast.Call,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str | None, bool]:
    """Serializes an aiogram `CallbackData(...).pack()` / `.create(...)` call and reports static action certainty."""
    target = _resolve_factory_target(value_node, local_vars, callback_prefixes, callback_fields)
    if target is None:
        return None, False
    call_node, call_name, via_pack, via_create = target

    prefix = (callback_prefixes or {}).get(call_name)
    fields = (callback_fields or {}).get(call_name)
    if not via_pack and not via_create and prefix is None and not fields:
        return None, False
    effective_prefix = prefix or call_name

    if fields:
        return _format_factory_fields(
            call_node, fields, effective_prefix, prefix is not None, local_vars, active_constants
        )

    action_val = ""
    action_static = False
    for inner_kw in call_node.keywords:
        if inner_kw.arg in _ACTION_FIELD_NAMES:
            inner_v = ast_to_value(inner_kw.value, local_vars, active_constants)
            if inner_v is not None and inner_v != "":
                action_val = f":{inner_v}"
                action_static = _is_static_field_val(inner_v)
    return f"{effective_prefix}{action_val}", bool(prefix is not None and action_static)


def extract_callback_factory_value(
    value_node: ast.Call,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
) -> str | None:
    packed, _ = extract_callback_factory_info(
        value_node, local_vars, active_constants, callback_prefixes, callback_fields
    )
    return packed


def eval_callback_expr(
    expr: ast.AST,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None,
    callback_fields: dict[str, tuple[str, ...]] | None,
    scalar_helper_resolver: Any,
) -> tuple[Any, bool]:
    """Evaluates a callback_data AST expression via literal eval, CallbackData factory, or scalar helper."""
    val = ast_to_value(expr, local_vars, active_constants)
    if isinstance(val, StaticRecord):
        val = None
    structured = False
    if val is None:
        cb_call = resolve_var_call(expr, local_vars)
        if cb_call is not None:
            val, structured = extract_callback_factory_info(
                cb_call, local_vars, active_constants, callback_prefixes, callback_fields
            )
            if val is None and scalar_helper_resolver is not None:
                val = scalar_helper_resolver(cb_call, local_vars)
    elif isinstance(val, str) and not val.startswith("$"):
        if isinstance(expr, ast.Name) and local_vars.get(f"__structured_{expr.id}"):
            structured = True
    return val, structured


def apply_three_pos_args(
    elt_node: ast.Call,
    raw_kwargs: dict[str, ast.AST],
    cb_val: Any,
    url_val: Any,
    structured_cb: bool,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None,
    callback_fields: dict[str, tuple[str, ...]] | None,
    scalar_helper_resolver: Any,
) -> tuple[Any, Any, bool]:
    if url_val is None:
        pos_url = ast_to_value(elt_node.args[1], local_vars, active_constants)
        if isinstance(pos_url, str) and pos_url != "":
            url_val = pos_url
        elif pos_url is None:
            raw_kwargs.setdefault("url", elt_node.args[1])
    if cb_val is None:
        pos_cb, pos_struct = eval_callback_expr(
            elt_node.args[2], local_vars, active_constants, callback_prefixes, callback_fields, scalar_helper_resolver
        )
        if isinstance(pos_cb, str) and pos_cb != "":
            cb_val = pos_cb
            structured_cb = pos_struct
        raw_kwargs.setdefault("callback_data", elt_node.args[2])
    return cb_val, url_val, structured_cb


def apply_two_pos_args(
    elt_node: ast.Call,
    raw_kwargs: dict[str, ast.AST],
    cb_val: Any,
    url_val: Any,
    structured_cb: bool,
    call_fw: str,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None,
    callback_fields: dict[str, tuple[str, ...]] | None,
    scalar_helper_resolver: Any,
) -> tuple[Any, Any, bool]:
    second_arg = elt_node.args[1]
    second_val, second_struct = eval_callback_expr(
        second_arg, local_vars, active_constants, callback_prefixes, callback_fields, scalar_helper_resolver
    )
    is_str_second = isinstance(second_val, str)
    is_url_literal = is_str_second and second_val.strip().lower().startswith(("http://", "https://", "tg://"))
    if call_fw in ("telebot", "ptb") or is_url_literal:
        if url_val is None and is_str_second and second_val != "":
            url_val = second_val
        elif url_val is None:
            raw_kwargs.setdefault("url", second_arg)
    elif cb_val is None:
        if is_str_second:
            cb_val = second_val
            structured_cb = second_struct
        raw_kwargs.setdefault("callback_data", second_arg)
    return cb_val, url_val, structured_cb
