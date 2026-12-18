"""Извлечение текстов, toast-уведомлений и клавиатур из вызовов отправки в обработчиках."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from tg_flowmap.core.models import Keyboard
from tg_flowmap.sast.builder_utils import iter_scope_nodes
from tg_flowmap.sast.evaluator import ast_to_value
from tg_flowmap.sast.keyboard_parser import KeyboardParser
from tg_flowmap.sast.keyboard_store import KeyboardStore
from tg_flowmap.sast.markup_resolver import (
    DispatchBodyState,
    MarkupResolver,
    collect_dispatch_body_state,
    merge_keyboard_branches,
)
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file, resolve_handler_function

_DISPATCH_CALL_HINTS = (
    "send_message", "edit_message", "edit_text", "edit_caption",
    "send_photo", "sendphoto", "send_document", "send_video", "send_audio",
    "send_animation", "send_voice", "reply_photo", "reply_text", "reply_html",
    "reply_markdown", "reply_document", "reply_video", "reply_audio",
    "reply_animation", "reply_voice", "answer",
)
_SEND_MEDIA_WITH_CHAT_AND_FILE = frozenset({
    "send_photo", "sendphoto", "send_document", "send_video",
    "send_audio", "send_animation", "send_voice",
})
_REPLY_OR_ANSWER_MEDIA = frozenset({
    "answer_photo", "reply_photo", "answer_document", "reply_document",
    "answer_video", "reply_video", "answer_audio", "reply_audio",
    "answer_animation", "reply_animation", "answer_voice", "reply_voice",
})
_STICKER_CALLS = frozenset({"answer_sticker", "reply_sticker", "send_sticker", "sendsticker"})
_CALLBACK_CALLER_HINTS = ("call", "callback", "callback_query", "query", "cb")


def _extract_call_positional_text_args(subnode: ast.Call, func_low: str) -> list[ast.AST]:
    if func_low == "send_message" and len(subnode.args) >= 2:
        return list(subnode.args[1:])
    if func_low in _SEND_MEDIA_WITH_CHAT_AND_FILE:
        return list(subnode.args[2:])
    if func_low in _REPLY_OR_ANSWER_MEDIA:
        return list(subnode.args[1:])
    if func_low in _STICKER_CALLS:
        return []
    return list(subnode.args)


def _is_dispatch_call(func_low: str) -> bool:
    return func_low == "reply" or any(k in func_low for k in _DISPATCH_CALL_HINTS)


def _looks_like_chat_id(val: str) -> bool:
    s = val.strip()
    if s.startswith("@") and " " not in s:
        return True
    digits = s[1:] if s.startswith("-") else s
    return bool(digits) and digits.isascii() and digits.isdigit()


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


@dataclass(frozen=True)
class DispatchResult:
    """Extracted primary response payload and toast classification for a handler body."""

    text: str = ""
    kb_ref: Optional[str] = None
    inline_kb: Optional[Keyboard] = None
    is_toast_only: bool = False


class DispatchParser:
    """Извлекает основной текст ответа, уведомления и клавиатуры из тела обработчика."""

    def __init__(self, state: AstParseState, keyboard_parser: KeyboardParser, keyboards: KeyboardStore) -> None:
        self._state = state
        self.keyboard_parser = keyboard_parser
        self._keyboards = keyboards
        self._resolver = MarkupResolver(state, keyboard_parser, keyboards)

    @property
    def state(self) -> AstParseState:
        return self._state

    @state.setter
    def state(self, value: AstParseState) -> None:
        self._state = value
        self._resolver.state = value

    @property
    def keyboards(self) -> KeyboardStore:
        return self._keyboards

    @keyboards.setter
    def keyboards(self, value: KeyboardStore) -> None:
        self._keyboards = value
        self._resolver.keyboards = value

    def _extract_call_kw(
        self,
        subnode: ast.Call,
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> tuple[str, Optional[str], Optional[Keyboard], Optional[str]]:
        call_kw_text = ""
        call_kb_name: Optional[str] = None
        call_inline_kb: Optional[Keyboard] = None
        call_markup_var: Optional[str] = None
        call_lineno = getattr(subnode, "lineno", 0)
        for kw in subnode.keywords:
            if kw.arg in ("text", "caption") and not call_kw_text:
                val = ast_to_value(kw.value, state.local_body_vars, active_constants)
                if isinstance(val, str) and val:
                    call_kw_text = val
            elif kw.arg == "reply_markup":
                if isinstance(kw.value, ast.Name):
                    call_markup_var = kw.value.id
                lineno = getattr(kw.value, "lineno", call_lineno)
                cand_kb, cand_inline = self._resolver.resolve_reply_markup_kw(
                    kw.value, lineno, filepath, state, active_constants
                )
                call_inline_kb = call_inline_kb or cand_inline
                call_kb_name = call_kb_name or cand_kb
        return call_kw_text, call_kb_name, call_inline_kb, call_markup_var

    def _extract_call_pos_text(
        self,
        subnode: ast.Call,
        func_low: str,
        call_markup_var: Optional[str],
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> str:
        call_lineno = getattr(subnode, "lineno", 0)
        for arg in _extract_call_positional_text_args(subnode, func_low):
            val = ast_to_value(arg, state.local_body_vars, active_constants)
            if isinstance(val, str) and bool(val.strip()) and not val.startswith("$") and not _looks_like_chat_id(val):
                return val
            if isinstance(arg, ast.Name) and arg.id in state.tuple_call_bindings and not call_markup_var:
                t_call, t_idx = state.tuple_call_bindings[arg.id]
                if t_idx == 0:
                    h_text, _, _ = self._resolver.resolve_render_helper_call(
                        t_call, 0, call_lineno, filepath, state, active_constants
                    )
                    if h_text:
                        return h_text
        return ""

    def _inspect_dispatch_call(
        self,
        subnode: ast.Call,
        func_low: str,
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> tuple[bool, str, Optional[str], Optional[Keyboard], bool, int]:
        is_toast = _is_toast_call(subnode, func_low)
        is_markup_only = "reply_markup" in func_low
        call_lineno = getattr(subnode, "lineno", 0)
        kw_text, kb_name, inline_kb, markup_var = self._extract_call_kw(subnode, filepath, state, active_constants)
        pos_text = "" if kw_text else self._extract_call_pos_text(subnode, func_low, markup_var, filepath, state, active_constants)
        call_text = kw_text or pos_text
        if not call_text and markup_var and markup_var in state.helper_tuple_texts:
            call_text = state.helper_tuple_texts[markup_var]
        return is_toast, call_text, kb_name, inline_kb, is_markup_only, call_lineno

    def _collect_body_dispatches(
        self,
        body: list[ast.stmt],
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
        *,
        depth: int,
    ) -> tuple[list[tuple[str, Optional[str], Optional[Keyboard], bool, int]], Optional[str], list[ast.Call]]:
        fallback_toast: Optional[str] = None
        dispatches: list[tuple[str, Optional[str], Optional[Keyboard], bool, int]] = []
        helper_calls: list[ast.Call] = []
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for subnode in iter_scope_nodes(stmt):
                if not isinstance(subnode, ast.Call):
                    continue
                func_low = (getattr(subnode.func, "attr", None) or getattr(subnode.func, "id", "") or "").lower()
                if not _is_dispatch_call(func_low):
                    if depth == 0:
                        helper_calls.append(subnode)
                    continue
                is_toast, call_text, kb_name, inline_kb, is_markup_only, call_lineno = self._inspect_dispatch_call(
                    subnode, func_low, filepath, state, active_constants
                )
                if is_toast and not (kb_name or inline_kb):
                    if call_text and not fallback_toast:
                        fallback_toast = call_text
                    continue
                dispatches.append((call_text, kb_name, inline_kb, is_markup_only, call_lineno))
        return dispatches, fallback_toast, helper_calls

    def _pick_kb_branch(
        self, dispatches: list[tuple[str, Optional[str], Optional[Keyboard], bool, int]], filepath: Path
    ) -> Optional[tuple[str, Optional[str], Optional[Keyboard]]]:
        last_preceding_text = ""
        kb_branches: list[tuple[str, Optional[str], Optional[Keyboard], int]] = []
        for call_text, kb_name, inline_kb, is_markup_only, call_lineno in dispatches:
            if kb_name is not None or inline_kb is not None:
                chosen_text = call_text or (last_preceding_text if is_markup_only else "")
                kb_branches.append((chosen_text, kb_name, inline_kb, call_lineno))
            elif call_text and not last_preceding_text:
                last_preceding_text = call_text
        if not kb_branches:
            return None
        return merge_keyboard_branches(self.keyboard_parser, kb_branches, filepath, default_text=last_preceding_text)

    def _resolve_helper_dispatch(
        self,
        helper_calls: list[ast.Call],
        body: list[ast.stmt],
        dispatches: list[tuple[str, Optional[str], Optional[Keyboard], bool, int]],
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> Optional[DispatchResult]:
        first_text = next((t for t, _, _, _, _ in dispatches if t), "")
        for h_call in helper_calls:
            resolved_fn = resolve_handler_function(self.state, h_call.func, filepath)
            if resolved_fn is None:
                continue
            fn_node, fn_path = resolved_fn
            if fn_node.body is body or not _body_has_dispatch_call(fn_node.body):
                continue
            outer_text, outer_kb_name, outer_inline_kb, _ = self._extract_call_kw(h_call, filepath, state, active_constants)
            if not outer_text:
                outer_text = self._extract_call_pos_text(
                    h_call, getattr(h_call.func, "id", ""), None, filepath, state, active_constants
                )
            if outer_kb_name is not None or outer_inline_kb is not None:
                return DispatchResult(outer_text or first_text, outer_kb_name, outer_inline_kb)
            sub = self.find_message_dispatch(fn_node.body, fn_path, _depth=1)
            if sub.kb_ref is not None or sub.inline_kb is not None:
                return DispatchResult(sub.text or outer_text or first_text, sub.kb_ref, sub.inline_kb)
        return None

    def find_message_dispatch(
        self,
        body: list[ast.stmt],
        filepath: Path,
        *,
        _depth: int = 0,
    ) -> DispatchResult:
        """Извлекает основной текст ответа, ссылку на клавиатуру, inline-клавиатуру и признак toast-only."""
        self.state.current_filepath = filepath
        active_constants = get_constants_for_file(self.state, filepath)
        state = collect_dispatch_body_state(self.keyboard_parser, body, active_constants)
        dispatches, fallback_toast, helper_calls = self._collect_body_dispatches(
            body, filepath, state, active_constants, depth=_depth
        )

        picked = self._pick_kb_branch(dispatches, filepath)
        if picked is not None:
            return DispatchResult(picked[0], picked[1], picked[2])
        if _depth == 0 and helper_calls:
            helper_res = self._resolve_helper_dispatch(helper_calls, body, dispatches, filepath, state, active_constants)
            if helper_res is not None:
                return helper_res
        for call_text, _kb_name, _inline_kb, _is_markup_only, _lineno in dispatches:
            if call_text:
                return DispatchResult(call_text, None, None)
        is_toast_only = bool(_depth == 0 and fallback_toast is not None and not dispatches)
        return DispatchResult(fallback_toast or "", None, None, is_toast_only=is_toast_only)
