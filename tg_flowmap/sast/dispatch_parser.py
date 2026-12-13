from __future__ import annotations

import ast
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.builder_utils import (
    BuilderAdjust,
    build_keyboard_from_builder,
    collect_stmt_builder_ops,
    extract_receiver_name,
    iter_scope_nodes,
    resolve_as_markup_call,
)
from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.keyboard_parser import KeyboardParser
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file, resolve_handler_function

if TYPE_CHECKING:
    from tg_flowmap.sast.keyboard_store import KeyboardStore

_DISPATCH_CALL_HINTS = (
    "send_message",
    "edit_message",
    "edit_text",
    "edit_caption",
    "send_photo",
    "sendphoto",
    "send_document",
    "send_video",
    "send_audio",
    "send_animation",
    "send_voice",
    "reply_photo",
    "reply_text",
    "reply_html",
    "reply_markdown",
    "reply_document",
    "reply_video",
    "reply_audio",
    "reply_animation",
    "reply_voice",
    "answer",
)
_SEND_MEDIA_WITH_CHAT_AND_FILE = frozenset({
    "send_photo",
    "sendphoto",
    "send_document",
    "send_video",
    "send_audio",
    "send_animation",
    "send_voice",
})
_REPLY_OR_ANSWER_MEDIA = frozenset({
    "answer_photo",
    "reply_photo",
    "answer_document",
    "reply_document",
    "answer_video",
    "reply_video",
    "answer_audio",
    "reply_audio",
    "answer_animation",
    "reply_animation",
    "answer_voice",
    "reply_voice",
})
_STICKER_CALLS = frozenset({
    "answer_sticker",
    "reply_sticker",
    "send_sticker",
    "sendsticker",
})
_CALLBACK_CALLER_HINTS = ("call", "callback", "callback_query", "query", "cb")


def _extract_call_positional_text_args(subnode: ast.Call, func_low: str) -> list[ast.AST]:
    """Returns only positional arguments that may hold text/caption for the given method."""
    if func_low == "send_message" and len(subnode.args) >= 2:
        return list(subnode.args[1:])
    if func_low in _SEND_MEDIA_WITH_CHAT_AND_FILE:
        return list(subnode.args[2:])
    if func_low in _REPLY_OR_ANSWER_MEDIA:
        return list(subnode.args[1:])
    if func_low in _STICKER_CALLS:
        return []
    return list(subnode.args)


@dataclass
class _DispatchBodyState:
    local_body_vars: dict[str, Any] = field(default_factory=dict)
    local_body_nodes: dict[str, list[ast.AST]] = field(default_factory=dict)
    list_mutations: dict[str, list[ast.AST]] = field(default_factory=dict)
    builders: dict[str, list[Button]] = field(default_factory=dict)
    builder_types: dict[str, str] = field(default_factory=dict)
    builder_adjust: dict[str, BuilderAdjust] = field(default_factory=dict)


def _is_dispatch_call(func_low: str) -> bool:
    return func_low == "reply" or any(k in func_low for k in _DISPATCH_CALL_HINTS)


def _looks_like_chat_id(val: str) -> bool:
    s = val.strip()
    if s.startswith("@") and " " not in s:
        return True
    digits = s[1:] if s.startswith("-") else s
    return bool(digits) and digits.isascii() and digits.isdigit()


def _scoped_inline_kb_name(prefix: str, filepath: Path, lineno: int) -> str:
    file_hash = hashlib.sha1(str(filepath).encode("utf-8")).hexdigest()[:6]
    return f"{prefix}_{filepath.stem}_{file_hash}_{lineno}"


def _is_toast_call(subnode: ast.Call, func_low: str) -> bool:
    has_markup = any(kw.arg == "reply_markup" for kw in subnode.keywords)
    has_alert = any(kw.arg in ("show_alert", "cache_time") for kw in subnode.keywords)
    if "callback" in func_low or "callbackquery" in func_low or has_alert:
        return True
    if func_low == "answer":
        caller_id = ""
        if isinstance(subnode.func, ast.Attribute) and isinstance(subnode.func.value, ast.Name):
            caller_id = subnode.func.value.id.lower()
        return caller_id in _CALLBACK_CALLER_HINTS and not has_markup
    return False


def _body_has_dispatch_call(body: list[ast.stmt]) -> bool:
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                fn = (getattr(node.func, "attr", None) or getattr(node.func, "id", "") or "").lower()
                if _is_dispatch_call(fn):
                    return True
    return False


class DispatchParser:
    """Extracts response text, toasts, alerts, and keyboards dispatched from handlers."""

    def __init__(self, state: AstParseState, keyboard_parser: KeyboardParser, keyboards: KeyboardStore) -> None:
        self.state = state
        self.keyboard_parser = keyboard_parser
        self.keyboards = keyboards
        self.last_is_toast_only: bool = False

    def _collect_dispatch_body_state(
        self,
        body: list[ast.stmt],
        active_constants: dict[str, Any],
    ) -> _DispatchBodyState:
        state = _DispatchBodyState()
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for sub in iter_scope_nodes(stmt):
                collect_stmt_builder_ops(
                    sub,
                    builders=state.builders,
                    builder_types=state.builder_types,
                    builder_adjust=state.builder_adjust,
                    parse_button_fn=self.keyboard_parser.parse_button_element,
                    local_vars=state.local_body_vars,
                    active_constants=active_constants,
                    list_mutations=state.list_mutations,
                    local_body_nodes=state.local_body_nodes,
                    evaluate_assigned=True,
                    parse_buttons_fn=self.keyboard_parser.parse_button_elements,
                )
        return state

    def _is_known_keyboard(self, name: str, filepath: Path) -> bool:
        return (
            self.keyboard_parser.get_keyboard(name, filepath) is not None
            or any(k.endswith(f".{name}") for k in self.keyboards)
            or name.lstrip("_") in self.keyboards
        )

    def _resolve_markup_call_node(
        self,
        call_val: ast.Call,
        inline_prefix: str,
        lineno: int,
        filepath: Path,
        state: _DispatchBodyState,
        active_constants: dict[str, Any],
        *,
        allow_fallback_alias: bool,
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        c_func = getattr(call_val.func, "attr", None) or getattr(call_val.func, "id", "") or ""
        qual_func = extract_receiver_name(call_val.func) or c_func
        lookup_name = str(
            qual_func if (isinstance(qual_func, str) and self._is_known_keyboard(qual_func, filepath)) else c_func
        )
        inline_kb: Optional[Keyboard] = None
        kb_name: Optional[str] = None

        if c_func == "as_markup":
            inline_kb = resolve_as_markup_call(
                call_node=call_val,
                builders=state.builders,
                builder_adjust=state.builder_adjust,
                builder_types=state.builder_types,
                parse_button_fn=self.keyboard_parser.parse_button_element,
                local_vars=state.local_body_vars,
                active_constants=active_constants,
                kb_name=_scoped_inline_kb_name("inline", filepath, lineno),
                filepath=filepath,
                lineno=lineno,
                parse_buttons_fn=self.keyboard_parser.parse_button_elements,
            )
            if not allow_fallback_alias:
                return None, inline_kb

        is_known = (
            self._is_known_keyboard(lookup_name, filepath)
            if allow_fallback_alias
            else (
                self.keyboard_parser.get_keyboard(lookup_name, filepath) is not None
                or c_func.lstrip("_") in self.keyboards
            )
        )
        if is_known:
            kb_name = self.keyboard_parser.specialize_keyboard_call(
                call_val, lookup_name, state.local_body_vars, filepath
            )
            if not allow_fallback_alias:
                return kb_name, None
        elif any(k in c_func.lower() for k in ("markup", "keyboard")):
            parsed_inline = self.keyboard_parser.parse_keyboard_expr(
                call_val,
                _scoped_inline_kb_name(inline_prefix, filepath, lineno),
                filepath,
                lineno,
                state.local_body_nodes,
                state.list_mutations,
            )
            if parsed_inline:
                inline_kb = inline_kb or parsed_inline
            elif c_func != "as_markup":
                kb_name = self.keyboard_parser.specialize_keyboard_call(
                    call_val, lookup_name, state.local_body_vars, filepath
                )
        elif c_func != "as_markup":
            kb_name = self.keyboard_parser.specialize_keyboard_call(
                call_val, lookup_name, state.local_body_vars, filepath
            )

        return kb_name, inline_kb

    def _resolve_name_markup(
        self,
        var_id: str,
        lineno: int,
        filepath: Path,
        state: _DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        kb_name: Optional[str] = None
        inline_kb: Optional[Keyboard] = None
        if var_id not in state.local_body_nodes:
            if var_id in state.builders and state.builders[var_id]:
                built = build_keyboard_from_builder(
                    b_name=var_id,
                    builders=state.builders,
                    builder_adjust=state.builder_adjust,
                    builder_types=state.builder_types,
                    kb_name=_scoped_inline_kb_name(var_id, filepath, lineno),
                    filepath=filepath,
                    lineno=lineno,
                )
                if built and built.rows:
                    return None, built
            return var_id, None

        if var_id in state.builders and state.builders[var_id]:
            built = build_keyboard_from_builder(
                b_name=var_id,
                builders=state.builders,
                builder_adjust=state.builder_adjust,
                builder_types=state.builder_types,
                kb_name=_scoped_inline_kb_name(var_id, filepath, lineno),
                filepath=filepath,
                lineno=lineno,
            )
            if built and built.rows:
                return None, built

        for node_val in state.local_body_nodes[var_id]:
            if not isinstance(node_val, ast.Call):
                parsed_inline = self.keyboard_parser.parse_keyboard_expr(
                    node_val,
                    _scoped_inline_kb_name(var_id, filepath, lineno),
                    filepath,
                    lineno,
                    state.local_body_nodes,
                    state.list_mutations,
                )
                if parsed_inline and not inline_kb:
                    inline_kb = parsed_inline
                continue

            cand_kb, cand_inline = self._resolve_markup_call_node(
                node_val,
                var_id,
                lineno,
                filepath,
                state,
                active_constants,
                allow_fallback_alias=True,
            )
            if cand_inline and not inline_kb:
                inline_kb = cand_inline
            if cand_kb and not kb_name:
                kb_name = cand_kb

        return kb_name, inline_kb

    def _resolve_call_markup(
        self,
        call_val: ast.Call,
        lineno: int,
        filepath: Path,
        state: _DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        return self._resolve_markup_call_node(
            call_val,
            "inline",
            lineno,
            filepath,
            state,
            active_constants,
            allow_fallback_alias=False,
        )

    def _resolve_reply_markup_kw(
        self,
        markup_node: ast.AST,
        lineno: int,
        filepath: Path,
        state: _DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        if isinstance(markup_node, ast.Dict):
            parsed = self.keyboard_parser.parse_keyboard_expr(
                markup_node,
                _scoped_inline_kb_name("inline", filepath, lineno),
                filepath,
                lineno,
                state.local_body_nodes,
                state.list_mutations,
            )
            return None, parsed
        if isinstance(markup_node, ast.Name):
            return self._resolve_name_markup(markup_node.id, lineno, filepath, state, active_constants)
        if isinstance(markup_node, ast.Attribute):
            attr_name = markup_node.attr
            full_name = extract_receiver_name(markup_node) or attr_name
            if full_name in state.local_body_nodes:
                return self._resolve_name_markup(full_name, lineno, filepath, state, active_constants)
            parts = full_name.split(".")
            candidates = [full_name]
            if len(parts) > 2:
                candidates.append(".".join(parts[-2:]))
            candidates.append(attr_name)
            for cand in candidates:
                if self.keyboard_parser.get_keyboard(cand, filepath) is not None:
                    return cand, None
            return attr_name, None
        if isinstance(markup_node, ast.Call):
            return self._resolve_call_markup(markup_node, lineno, filepath, state, active_constants)
        return None, None

    def find_message_dispatch(
        self,
        body: list[ast.stmt],
        filepath: Path,
        *,
        _depth: int = 0,
    ) -> tuple[str, Optional[str], Optional[Keyboard]]:
        """Extracts primary response text, keyboard ref, and inline keyboard from handler body."""
        if _depth == 0:
            self.last_is_toast_only = False
        self.state.current_filepath = filepath
        active_constants = get_constants_for_file(self.state, filepath)
        state = self._collect_dispatch_body_state(body, active_constants)

        fallback_toast: Optional[str] = None
        dispatches: list[tuple[str, Optional[str], Optional[Keyboard], bool]] = []
        helper_calls: list[ast.Call] = []

        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for subnode in iter_scope_nodes(stmt):
                if not isinstance(subnode, ast.Call):
                    continue
                func_name = getattr(subnode.func, "attr", None) or getattr(subnode.func, "id", "") or ""
                func_low = func_name.lower()
                if not _is_dispatch_call(func_low):
                    if _depth == 0:
                        helper_calls.append(subnode)
                    continue

                is_toast = _is_toast_call(subnode, func_low)
                is_markup_only = "reply_markup" in func_low
                call_kw_text = ""
                call_pos_text = ""
                call_kb_name: Optional[str] = None
                call_inline_kb: Optional[Keyboard] = None

                for kw in subnode.keywords:
                    if kw.arg in ("text", "caption") and not call_kw_text:
                        val = _ast_to_value(kw.value, state.local_body_vars, active_constants)
                        if isinstance(val, str) and val:
                            call_kw_text = val
                    elif kw.arg == "reply_markup":
                        lineno = getattr(kw.value, "lineno", getattr(subnode, "lineno", 0))
                        cand_kb_name, cand_inline_kb = self._resolve_reply_markup_kw(
                            kw.value, lineno, filepath, state, active_constants
                        )
                        if cand_inline_kb and not call_inline_kb:
                            call_inline_kb = cand_inline_kb
                        if cand_kb_name and not call_kb_name:
                            call_kb_name = cand_kb_name

                if not call_kw_text:
                    for arg in _extract_call_positional_text_args(subnode, func_low):
                        val = _ast_to_value(arg, state.local_body_vars, active_constants)
                        if (
                            isinstance(val, str)
                            and bool(val.strip())
                            and not val.startswith("$")
                            and not _looks_like_chat_id(val)
                        ):
                            call_pos_text = val
                            break

                call_text = call_kw_text or call_pos_text
                if is_toast and not (call_kb_name or call_inline_kb):
                    if call_text and not fallback_toast:
                        fallback_toast = call_text
                    continue
                dispatches.append((call_text, call_kb_name, call_inline_kb, is_markup_only))

        last_preceding_text = ""
        for call_text, call_kb_name, call_inline_kb, is_markup_only in dispatches:
            if call_kb_name is not None or call_inline_kb is not None:
                chosen_text = call_text or (last_preceding_text if is_markup_only else "")
                return chosen_text, call_kb_name, call_inline_kb
            if call_text and not last_preceding_text:
                last_preceding_text = call_text

        if _depth == 0 and helper_calls:
            for h_call in helper_calls:
                resolved_fn = resolve_handler_function(self.state, h_call.func, filepath)
                if resolved_fn is None:
                    continue
                fn_node, fn_path = resolved_fn
                if fn_node.body is body or not _body_has_dispatch_call(fn_node.body):
                    continue
                outer_text = ""
                outer_kb_name: Optional[str] = None
                outer_inline_kb: Optional[Keyboard] = None
                for kw in h_call.keywords:
                    if kw.arg in ("text", "caption") and not outer_text:
                        val = _ast_to_value(kw.value, state.local_body_vars, active_constants)
                        if isinstance(val, str) and val:
                            outer_text = val
                    elif kw.arg == "reply_markup":
                        lineno = getattr(kw.value, "lineno", getattr(h_call, "lineno", 0))
                        outer_kb_name, outer_inline_kb = self._resolve_reply_markup_kw(
                            kw.value, lineno, filepath, state, active_constants
                        )
                if not outer_text:
                    for arg in _extract_call_positional_text_args(h_call, getattr(h_call.func, "id", "")):
                        val = _ast_to_value(arg, state.local_body_vars, active_constants)
                        if (
                            isinstance(val, str)
                            and bool(val.strip())
                            and not val.startswith("$")
                            and not _looks_like_chat_id(val)
                        ):
                            outer_text = val
                            break
                if outer_kb_name is not None or outer_inline_kb is not None:
                    first_text = next((t for t, _, _, _ in dispatches if t), "")
                    return outer_text or first_text, outer_kb_name, outer_inline_kb
                sub_text, sub_kb_ref, sub_inline_kb = self.find_message_dispatch(
                    fn_node.body, fn_path, _depth=1
                )
                if sub_kb_ref is not None or sub_inline_kb is not None:
                    first_text = next((t for t, _, _, _ in dispatches if t), "")
                    return sub_text or outer_text or first_text, sub_kb_ref, sub_inline_kb

        for call_text, _kb_name, _inline_kb, _is_markup_only in dispatches:
            if call_text:
                return call_text, None, None

        if _depth == 0:
            self.last_is_toast_only = bool(fallback_toast is not None and not dispatches)
        return (fallback_toast or ""), None, None
