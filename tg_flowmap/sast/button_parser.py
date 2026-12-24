from __future__ import annotations

import ast
import re
from typing import Any

from tg_flowmap.core.models import Button
from tg_flowmap.sast.callback_factory_parser import (
    apply_three_pos_args,
    apply_two_pos_args,
    eval_callback_expr,
    extract_callback_factory_info,
    fallback_dynamic_action,
    resolve_var_call,
)
from tg_flowmap.sast.evaluator import StaticRecord, ast_to_value

_BUTTON_CTOR_NAMES = frozenset(
    {"inlinekeyboardbutton", "keyboardbutton", "inline_keyboard_button", "keyboard_button"}
)
_ACTION_KWARG_NAMES = (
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
)
_REQUEST_KWARG_TO_KIND = {
    "request_contact": "contact",
    "request_location": "location",
    "request_poll": "poll",
    "request_user": "user",
    "request_users": "users",
    "request_chat": "chat",
}


def _detect_request_kind(fields: dict[str, Any], raw_fields: dict[str, ast.AST]) -> str | None:
    for kw_name, kind in _REQUEST_KWARG_TO_KIND.items():
        if kw_name not in raw_fields and kw_name not in fields:
            continue
        raw_node = raw_fields.get(kw_name)
        val = fields.get(kw_name)
        if isinstance(raw_node, ast.Constant) and raw_node.value in (None, False, 0, ""):
            continue
        if val in (None, False, 0, "") and not isinstance(raw_node, (ast.Call, ast.Dict)):
            continue
        return kind
    return None


def _name_has_dynamic_source(
    name: str,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    seen: set[str],
) -> bool:
    if name in seen:
        return True
    if name in local_vars:
        bound = local_vars[name]
        if isinstance(bound, list):
            next_seen = seen | {name}
            return any(
                _expr_has_dynamic_source(item, local_vars, active_constants, next_seen)
                for item in bound
                if isinstance(item, ast.AST)
            )
        if isinstance(bound, str) and not (bound.startswith("$") or "*" in bound):
            return False
        if isinstance(bound, (int, float, bool)):
            return False
    if name in active_constants and isinstance(active_constants[name], (str, int, float, bool)):
        return False
    return True


def _expr_has_dynamic_source(
    expr: ast.AST | None,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    _seen: set[str] | None = None,
) -> bool:
    if expr is None or isinstance(expr, ast.Constant):
        return False
    if isinstance(expr, ast.JoinedStr):
        for part in expr.values:
            if not isinstance(part, ast.FormattedValue):
                continue
            if _expr_has_dynamic_source(part.value, local_vars, active_constants, _seen):
                return True
            val = ast_to_value(part.value, local_vars, active_constants)
            if val is None or (isinstance(val, str) and (val.startswith("$") or "*" in val)):
                return True
        return False
    if isinstance(expr, ast.BinOp):
        return _expr_has_dynamic_source(expr.left, local_vars, active_constants, _seen) or _expr_has_dynamic_source(
            expr.right, local_vars, active_constants, _seen
        )
    if isinstance(expr, ast.Name):
        return _name_has_dynamic_source(expr.id, local_vars, active_constants, _seen or set())
    return True


def is_button_constructor_call(call_node: ast.Call) -> bool:
    """Returns True if `call_node` invokes a Telegram button constructor or builder `.button()`."""
    func_name = (getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "") or "").lower()
    if func_name in _BUTTON_CTOR_NAMES:
        return True
    return isinstance(call_node.func, ast.Attribute) and func_name == "button"


def deduplicate_rows(rows: list[list[Button]]) -> list[list[Button]]:
    """Removes duplicate buttons within each keyboard row while preserving order."""
    deduped: list[list[Button]] = []
    for row in rows:
        clean_row: list[Button] = []
        seen_in_row: set[tuple[Any, ...]] = set()
        for btn in row:
            key = (
                btn.text, btn.callback_data, btn.url, btn.web_app,
                btn.switch_inline_query, btn.switch_inline_query_current_chat,
                btn.callback_dynamic, btn.unverified, btn.switch_inline_query_chosen_chat,
                btn.copy_text, btn.login_url, btn.callback_game, btn.pay,
                btn.style, btn.icon_custom_emoji_id,
            )
            if key not in seen_in_row:
                seen_in_row.add(key)
                clean_row.append(btn)
        if clean_row:
            deduped.append(clean_row)
    return deduped


def parse_helper_call(call_node: ast.Call, active_constants: dict[str, Any]) -> Button | None:
    """Detects helper back-button calls such as `back_button('menu')`."""
    func_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "") or ""
    f_lower = func_name.lower()
    is_back = (
        f_lower.startswith(("back_", "btn_back"))
        or f_lower.endswith(("_back", "_back_btn", "_back_button"))
        or f_lower in ("back", "backbutton", "backbtn", "back_button", "back_btn", "btn_back", "get_back_button")
    )
    if not is_back:
        return None
    target = "menu"
    if call_node.args:
        val = ast_to_value(call_node.args[0], {}, active_constants)
        if val:
            target = str(val).strip("'\"")
    return Button(text="« Назад", callback_data=target, line_number=getattr(call_node, "lineno", None))


def _extract_call_action_field(
    raw_node: ast.Call,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
) -> str | None:
    for kw in raw_node.keywords:
        if kw.arg in ("text", "url", "query"):
            inner_val = ast_to_value(kw.value, local_vars, active_constants)
            if inner_val is not None:
                return str(inner_val)
    if raw_node.args:
        arg_val = ast_to_value(raw_node.args[0], local_vars, active_constants)
        if arg_val is not None:
            return str(arg_val)
    call_name = getattr(raw_node.func, "attr", None) or getattr(raw_node.func, "id", "")
    return str(call_name) if call_name else None


def _extract_action_field_value(
    raw_node: ast.AST | None,
    evaluated_val: Any,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    *,
    allow_empty_dict: bool = False,
) -> str | None:
    if isinstance(evaluated_val, dict):
        for key in ("text", "url", "query"):
            inner = evaluated_val.get(key)
            if inner is not None and str(inner) != "":
                return str(inner)
        if allow_empty_dict and evaluated_val == {}:
            return "{}"
        return str(evaluated_val) if evaluated_val else None
    if evaluated_val is not None:
        return str(evaluated_val)
    if isinstance(raw_node, ast.Call):
        return _extract_call_action_field(raw_node, local_vars, active_constants)
    return None


def _call_framework_hint(func_node: ast.AST, file_framework: str) -> str:
    parts: list[str] = []
    cur = func_node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr.lower())
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id.lower())
    joined = ".".join(reversed(parts))
    for hint, fw in (("telebot", "telebot"), ("telegram", "ptb"), ("aiogram", "aiogram")):
        if hint in joined:
            return fw
    return file_framework


def _is_known_empty_expr(
    raw_node: ast.AST | None,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
) -> bool:
    if raw_node is None:
        return True
    if isinstance(raw_node, ast.Constant):
        return raw_node.value is None or raw_node.value == ""
    if isinstance(raw_node, ast.Name):
        if raw_node.id in local_vars:
            bound = local_vars[raw_node.id]
            if isinstance(bound, list):
                return len(bound) == 1 and isinstance(bound[0], ast.Constant) and bound[0].value in (None, "")
            return bound in (None, "")
        if raw_node.id in active_constants:
            return active_constants[raw_node.id] in (None, "")
    return False


def _build_button_from_fields(
    fields: dict[str, Any],
    raw_fields: dict[str, ast.AST],
    text_val: Any,
    cb_val: Any,
    url_val: Any,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    custom_emoji_ids: set[str],
    lineno: int | None,
    *,
    callback_structured_route: bool = False,
    unverified: bool = False,
    request_kind: str | None = None,
) -> Button:
    icon_emoji = fields.get("icon_custom_emoji_id")
    if icon_emoji:
        custom_emoji_ids.add(str(icon_emoji))

    cb = str(cb_val) if (cb_val is not None and str(cb_val) != "") else None
    url = str(url_val) if (url_val is not None and str(url_val) != "") else None
    if cb is None and "callback_data" in raw_fields and not _is_known_empty_expr(raw_fields.get("callback_data"), local_vars, active_constants):
        cb = fallback_dynamic_action(raw_fields.get("callback_data"))
    if url is None and "url" in raw_fields and not _is_known_empty_expr(raw_fields.get("url"), local_vars, active_constants):
        url = fallback_dynamic_action(raw_fields.get("url"))

    callback_expr = raw_fields.get("callback_data")
    callback_dynamic = bool(
        callback_expr is not None
        and isinstance(cb, str)
        and _expr_has_dynamic_source(callback_expr, local_vars, active_constants)
        and (re.search(r"\$[A-Za-z_][A-Za-z0-9_]*", cb) is not None or "*" in cb)
    )

    def _af(name: str, *, allow_empty_dict: bool = False) -> str | None:
        return _extract_action_field_value(
            raw_fields.get(name), fields.get(name), local_vars, active_constants, allow_empty_dict=allow_empty_dict
        )

    switch_inline, switch_current, style_val = (
        fields.get("switch_inline_query"),
        fields.get("switch_inline_query_current_chat"),
        fields.get("style"),
    )
    return Button(
        text=str(text_val) if (text_val is not None and text_val != "") else "Button",
        callback_data=cb,
        callback_dynamic=callback_dynamic,
        callback_structured_route=callback_structured_route,
        unverified=bool(unverified or request_kind is not None),
        request_kind=request_kind,
        url=url,
        web_app=_af("web_app"),
        switch_inline_query=str(switch_inline) if switch_inline is not None else None,
        switch_inline_query_current_chat=str(switch_current) if switch_current is not None else None,
        switch_inline_query_chosen_chat=_af("switch_inline_query_chosen_chat"),
        copy_text=_af("copy_text"),
        login_url=_af("login_url"),
        callback_game=_af("callback_game", allow_empty_dict=True),
        pay=bool(fields.get("pay")) if "pay" in fields else None,
        icon_custom_emoji_id=str(icon_emoji) if icon_emoji is not None else None,
        style=str(style_val) if style_val else None,
        line_number=lineno,
    )


def parse_button_dict(
    elt_node: ast.Dict,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    custom_emoji_ids: set[str],
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
) -> Button:
    """Parses a dict literal button representation like `{'text': '...', 'callback_data': '...'}`."""
    d: dict[str, Any] = {}
    raw_nodes: dict[str, ast.AST] = {}
    structured_cb = False
    for k, v in zip(elt_node.keys, elt_node.values, strict=True):
        if not isinstance(k, ast.Constant):
            continue
        key_name = str(k.value)
        raw_nodes[key_name] = v
        val = ast_to_value(v, local_vars, active_constants)
        if isinstance(val, StaticRecord):
            val = None
        if val is None and key_name == "callback_data":
            cb_call = resolve_var_call(v, local_vars)
            if cb_call is not None:
                val, structured_cb = extract_callback_factory_info(
                    cb_call, local_vars, active_constants, callback_prefixes, callback_fields
                )
        d[key_name] = val
    return _build_button_from_fields(
        fields=d,
        raw_fields=raw_nodes,
        text_val=d.get("text"),
        cb_val=d.get("callback_data"),
        url_val=d.get("url"),
        local_vars=local_vars,
        active_constants=active_constants,
        custom_emoji_ids=custom_emoji_ids,
        lineno=getattr(elt_node, "lineno", None),
        callback_structured_route=structured_cb,
        request_kind=_detect_request_kind(d, raw_nodes),
    )


def parse_button_call(
    elt_node: ast.Call,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    custom_emoji_ids: set[str],
    framework: str = "",
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
    scalar_helper_resolver: Any = None,
) -> Button:
    """Parses `InlineKeyboardButton(...)` / `KeyboardButton(...)` / `CallbackData.pack()`."""
    is_ctor = is_button_constructor_call(elt_node)
    kwargs: dict[str, Any] = {}
    raw_kwargs: dict[str, ast.AST] = {}
    structured_cb = False
    for kw in elt_node.keywords:
        if not kw.arg:
            continue
        raw_kwargs[kw.arg] = kw.value
        if kw.arg == "callback_data":
            val, structured_cb = eval_callback_expr(
                kw.value, local_vars, active_constants, callback_prefixes, callback_fields, scalar_helper_resolver
            )
        else:
            val = ast_to_value(kw.value, local_vars, active_constants)
            if isinstance(val, StaticRecord):
                val = None
        kwargs[kw.arg] = val

    text_val = kwargs.get("text")
    if text_val is None and elt_node.args:
        text_val = ast_to_value(elt_node.args[0], local_vars, active_constants)

    func_name = (getattr(elt_node.func, "attr", None) or getattr(elt_node.func, "id", "") or "").lower()
    is_reply_btn = "keyboardbutton" in func_name and "inline" not in func_name
    cb_val, url_val = kwargs.get("callback_data"), kwargs.get("url")
    if is_ctor and not is_reply_btn and len(elt_node.args) >= 3:
        cb_val, url_val, structured_cb = apply_three_pos_args(
            elt_node, raw_kwargs, cb_val, url_val, structured_cb,
            local_vars, active_constants, callback_prefixes, callback_fields, scalar_helper_resolver,
        )
    elif is_ctor and not is_reply_btn and len(elt_node.args) == 2:
        cb_val, url_val, structured_cb = apply_two_pos_args(
            elt_node, raw_kwargs, cb_val, url_val, structured_cb, _call_framework_hint(elt_node.func, framework),
            local_vars, active_constants, callback_prefixes, callback_fields, scalar_helper_resolver,
        )

    req_kind = _detect_request_kind(kwargs, raw_kwargs)
    is_unverified = (req_kind is not None) or (
        not is_ctor and not any(name in raw_kwargs for name in _ACTION_KWARG_NAMES)
    )
    if is_unverified and req_kind is None and (text_val is None or text_val == ""):
        text_val = (getattr(elt_node.func, "attr", None) or getattr(elt_node.func, "id", "")) or "Button"

    return _build_button_from_fields(
        fields=kwargs,
        raw_fields=raw_kwargs,
        text_val=text_val,
        cb_val=cb_val,
        url_val=url_val,
        local_vars=local_vars,
        active_constants=active_constants,
        custom_emoji_ids=custom_emoji_ids,
        lineno=getattr(elt_node, "lineno", None),
        callback_structured_route=structured_cb,
        unverified=is_unverified,
        request_kind=req_kind,
    )


def parse_button_element(
    elt_node: ast.AST,
    local_vars: dict[str, Any] | None,
    active_constants: dict[str, Any],
    custom_emoji_ids: set[str],
    framework: str = "",
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
    scalar_helper_resolver: Any = None,
) -> Button | None:
    """Parses a button AST node dict literal or constructor call."""
    vars_map = local_vars or {}
    if isinstance(elt_node, ast.Dict):
        return parse_button_dict(
            elt_node,
            vars_map,
            active_constants,
            custom_emoji_ids,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
        )
    if isinstance(elt_node, ast.Call):
        return parse_button_call(
            elt_node,
            vars_map,
            active_constants,
            custom_emoji_ids,
            framework=framework,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
            scalar_helper_resolver=scalar_helper_resolver,
        )
    return None
