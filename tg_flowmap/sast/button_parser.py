from __future__ import annotations

import ast
import re
from typing import Any

from tg_flowmap.core.models import Button
from tg_flowmap.sast.evaluator import _ast_to_value

_IGNORED_CALLBACK_FACTORY_NAMES = ("str", "int", "float", "len", "bool", "range", "pack")


def deduplicate_rows(rows: list[list[Button]]) -> list[list[Button]]:
    """Removes duplicate buttons within each keyboard row while preserving order."""
    deduped: list[list[Button]] = []
    for row in rows:
        clean_row: list[Button] = []
        seen_in_row: set[tuple[Any, ...]] = set()
        for btn in row:
            key = (
                btn.text,
                btn.callback_data,
                btn.url,
                btn.web_app,
                btn.switch_inline_query,
                btn.switch_inline_query_current_chat,
                btn.callback_dynamic,
                btn.switch_inline_query_chosen_chat,
                btn.copy_text,
                btn.login_url,
                btn.callback_game,
                btn.pay,
                btn.style,
                btn.icon_custom_emoji_id,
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
        f_lower.startswith("back")
        or f_lower.endswith(("_back", "_back_btn", "_back_button"))
        or f_lower in ("back", "back_button", "back_btn", "btn_back", "get_back_button")
    )
    if not is_back:
        return None
    target = "menu"
    if call_node.args:
        val = _ast_to_value(call_node.args[0], {}, active_constants)
        if val:
            target = str(val).strip("'\"")
    return Button(text="« Назад", callback_data=target, line_number=getattr(call_node, "lineno", None))


def _extract_action_field_value(
    raw_node: ast.AST | None,
    evaluated_val: Any,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    *,
    allow_empty_dict: bool = False,
) -> str | None:
    if evaluated_val is not None:
        if isinstance(evaluated_val, dict):
            for key in ("text", "url", "query"):
                inner = evaluated_val.get(key)
                if inner is not None and str(inner) != "":
                    return str(inner)
            if allow_empty_dict and evaluated_val == {}:
                return "{}"
            return str(evaluated_val) if evaluated_val else None
        return str(evaluated_val)
    if not isinstance(raw_node, ast.Call):
        return None
    for kw in raw_node.keywords:
        if kw.arg in ("text", "url", "query"):
            inner_val = _ast_to_value(kw.value, local_vars, active_constants)
            if inner_val is not None:
                return str(inner_val)
    if raw_node.args:
        arg_val = _ast_to_value(raw_node.args[0], local_vars, active_constants)
        if arg_val is not None:
            return str(arg_val)
    call_name = getattr(raw_node.func, "attr", None) or getattr(raw_node.func, "id", "")
    return str(call_name) if call_name else None


def _call_framework_hint(func_node: ast.AST, file_framework: str) -> str:
    parts: list[str] = []
    cur = func_node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr.lower())
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id.lower())
    joined = ".".join(reversed(parts))
    if "telebot" in joined:
        return "telebot"
    if "telegram" in joined:
        return "ptb"
    if "aiogram" in joined:
        return "aiogram"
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
            return local_vars[raw_node.id] in (None, "")
        if raw_node.id in active_constants:
            return active_constants[raw_node.id] in (None, "")
    return False


def _fallback_dynamic_action(raw_node: ast.AST | None) -> str | None:
    if raw_node is None:
        return None
    if isinstance(raw_node, ast.Constant) and (raw_node.value is None or raw_node.value == ""):
        return None
    if isinstance(raw_node, ast.Name):
        return f"${raw_node.id}"
    if isinstance(raw_node, ast.Attribute):
        return f"${raw_node.attr}"
    return "$dynamic"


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
) -> Button:
    icon_emoji = fields.get("icon_custom_emoji_id")
    if icon_emoji:
        custom_emoji_ids.add(str(icon_emoji))
    style_val = fields.get("style")

    text = str(text_val) if (text_val is not None and text_val != "") else "Button"
    cb = str(cb_val) if (cb_val is not None and str(cb_val) != "") else None
    url = str(url_val) if (url_val is not None and str(url_val) != "") else None
    if cb is None and "callback_data" in raw_fields and not _is_known_empty_expr(raw_fields.get("callback_data"), local_vars, active_constants):
        cb = _fallback_dynamic_action(raw_fields.get("callback_data"))
    if url is None and "url" in raw_fields and not _is_known_empty_expr(raw_fields.get("url"), local_vars, active_constants):
        url = _fallback_dynamic_action(raw_fields.get("url"))
    web_app_val = _extract_action_field_value(raw_fields.get("web_app"), fields.get("web_app"), local_vars, active_constants)
    switch_inline_val = fields.get("switch_inline_query")
    switch_current_val = fields.get("switch_inline_query_current_chat")
    callback_expr = raw_fields.get("callback_data")
    callback_dynamic = (
        not isinstance(callback_expr, ast.Constant)
        and isinstance(cb, str)
        and ("*" in cb or re.search(r"\$[A-Za-z_][A-Za-z0-9_]*", cb) is not None)
    )
    switch_chosen_val = _extract_action_field_value(
        raw_fields.get("switch_inline_query_chosen_chat"),
        fields.get("switch_inline_query_chosen_chat"),
        local_vars,
        active_constants,
    )
    copy_text_val = _extract_action_field_value(
        raw_fields.get("copy_text"), fields.get("copy_text"), local_vars, active_constants
    )
    login_url_val = _extract_action_field_value(
        raw_fields.get("login_url"), fields.get("login_url"), local_vars, active_constants
    )
    callback_game_val = _extract_action_field_value(
        raw_fields.get("callback_game"), fields.get("callback_game"), local_vars, active_constants, allow_empty_dict=True
    )
    pay_val = bool(fields.get("pay")) if "pay" in fields else None

    return Button(
        text=text,
        callback_data=cb,
        callback_dynamic=callback_dynamic,
        url=url,
        web_app=web_app_val,
        switch_inline_query=str(switch_inline_val) if switch_inline_val is not None else None,
        switch_inline_query_current_chat=str(switch_current_val) if switch_current_val is not None else None,
        switch_inline_query_chosen_chat=switch_chosen_val,
        copy_text=copy_text_val,
        login_url=login_url_val,
        callback_game=callback_game_val,
        pay=pay_val,
        icon_custom_emoji_id=str(icon_emoji) if icon_emoji is not None else None,
        style=str(style_val) if style_val else None,
        line_number=lineno,
    )


def parse_button_dict(
    elt_node: ast.Dict,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    custom_emoji_ids: set[str],
) -> Button:
    """Parses a dict literal button representation like `{'text': '...', 'callback_data': '...'}`."""
    d: dict[str, Any] = {}
    raw_nodes: dict[str, ast.AST] = {}
    for k, v in zip(elt_node.keys, elt_node.values):
        if isinstance(k, ast.Constant):
            key_name = str(k.value)
            raw_nodes[key_name] = v
            val = _ast_to_value(v, local_vars, active_constants)
            if val is None and key_name == "callback_data" and isinstance(v, ast.Call):
                val = _extract_callback_factory_value(v, local_vars, active_constants)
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
    )


def _extract_callback_factory_value(
    value_node: ast.Call,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
) -> str | None:
    call_node = value_node
    if isinstance(call_node.func, ast.Attribute) and call_node.func.attr == "pack":
        if isinstance(call_node.func.value, ast.Call):
            call_node = call_node.func.value
    call_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "")
    if not call_name or call_name in _IGNORED_CALLBACK_FACTORY_NAMES:
        return None
    action_val = ""
    for inner_kw in call_node.keywords:
        if inner_kw.arg in ("action", "act", "type"):
            inner_v = _ast_to_value(inner_kw.value, local_vars, active_constants)
            action_val = f":{inner_v}" if (inner_v is not None and inner_v != "") else ""
    return f"{call_name}{action_val}"


def parse_button_call(
    elt_node: ast.Call,
    local_vars: dict[str, Any],
    active_constants: dict[str, Any],
    custom_emoji_ids: set[str],
    framework: str = "",
) -> Button:
    """Parses `InlineKeyboardButton(...)` / `KeyboardButton(...)` / `CallbackData.pack()`."""
    kwargs: dict[str, Any] = {}
    raw_kwargs: dict[str, ast.AST] = {}
    for kw in elt_node.keywords:
        if not kw.arg:
            continue
        raw_kwargs[kw.arg] = kw.value
        val = _ast_to_value(kw.value, local_vars, active_constants)
        if val is None and kw.arg == "callback_data" and isinstance(kw.value, ast.Call):
            val = _extract_callback_factory_value(kw.value, local_vars, active_constants)
        kwargs[kw.arg] = val

    text_val = kwargs.get("text")
    if text_val is None and elt_node.args:
        text_val = _ast_to_value(elt_node.args[0], local_vars, active_constants)

    call_fw = _call_framework_hint(elt_node.func, framework)
    func_name = (getattr(elt_node.func, "attr", None) or getattr(elt_node.func, "id", "") or "").lower()
    is_reply_btn = "keyboardbutton" in func_name and "inline" not in func_name
    cb_val = kwargs.get("callback_data")
    url_val = kwargs.get("url")
    if not is_reply_btn and len(elt_node.args) >= 3:
        if url_val is None:
            pos_url = _ast_to_value(elt_node.args[1], local_vars, active_constants)
            if isinstance(pos_url, str) and pos_url != "":
                url_val = pos_url
            elif pos_url is None:
                raw_kwargs.setdefault("url", elt_node.args[1])
        if cb_val is None:
            pos_cb = _ast_to_value(elt_node.args[2], local_vars, active_constants)
            if isinstance(pos_cb, str) and pos_cb != "":
                cb_val = pos_cb
            elif pos_cb is None and isinstance(elt_node.args[2], ast.Call):
                cb_val = _extract_callback_factory_value(elt_node.args[2], local_vars, active_constants)
            raw_kwargs.setdefault("callback_data", elt_node.args[2])
    elif not is_reply_btn and len(elt_node.args) == 2:
        second_arg = elt_node.args[1]
        second_val = _ast_to_value(second_arg, local_vars, active_constants)
        second_factory = (
            _extract_callback_factory_value(second_arg, local_vars, active_constants)
            if second_val is None and isinstance(second_arg, ast.Call)
            else None
        )
        is_str_second = isinstance(second_val, str)
        is_url_literal = is_str_second and second_val.strip().lower().startswith(
            ("http://", "https://", "tg://")
        )
        if call_fw in ("telebot", "ptb") or is_url_literal:
            if url_val is None and is_str_second and second_val != "":
                url_val = second_val
            elif url_val is None:
                raw_kwargs.setdefault("url", second_arg)
        elif cb_val is None:
            if is_str_second:
                cb_val = second_val
            elif second_factory is not None:
                cb_val = second_factory
            raw_kwargs.setdefault("callback_data", second_arg)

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
    )


def parse_button_element(
    elt_node: ast.AST,
    local_vars: dict[str, Any] | None,
    active_constants: dict[str, Any],
    custom_emoji_ids: set[str],
    framework: str = "",
) -> Button | None:
    """Parses a button AST node from dict literal or constructor call."""
    vars_map = local_vars or {}
    if isinstance(elt_node, ast.Dict):
        return parse_button_dict(elt_node, vars_map, active_constants, custom_emoji_ids)
    if isinstance(elt_node, ast.Call):
        return parse_button_call(elt_node, vars_map, active_constants, custom_emoji_ids, framework=framework)
    return None
