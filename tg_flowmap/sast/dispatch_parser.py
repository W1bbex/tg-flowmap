from __future__ import annotations

import ast
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.builder_utils import (
    BuilderAdjust,
    collect_assigned_builder_call,
    collect_builder_chain,
    extract_receiver_name,
    iter_scope_nodes,
    resolve_as_markup_call,
    unwind_call_chain,
)
from tg_flowmap.sast.evaluator import _ast_to_value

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
    "reply_document",
    "reply_video",
    "reply_audio",
    "reply_animation",
    "reply_voice",
    "answer",
    "send_player_card",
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
    return any(k in func_low for k in _DISPATCH_CALL_HINTS)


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


class DispatchParserMixin:
    """Mixin extracting response text, toasts, alerts, and keyboards dispatched from handlers."""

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
                if isinstance(sub, ast.Assign):
                    targets = [
                        name for t in sub.targets
                        if isinstance(t, (ast.Name, ast.Attribute))
                        for name in [extract_receiver_name(t)]
                        if name
                    ]
                    val_node = sub.value
                elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, (ast.Name, ast.Attribute)) and sub.value is not None:
                    rec_name = extract_receiver_name(sub.target)
                    targets = [rec_name] if rec_name else []
                    val_node = sub.value
                else:
                    targets = []
                    val_node = None

                if targets and val_node is not None:
                    val = _ast_to_value(val_node, state.local_body_vars, active_constants)
                    for target_name in targets:
                        state.local_body_nodes.setdefault(target_name, []).append(val_node)
                        if val is not None:
                            state.local_body_vars[target_name] = val
                    collect_assigned_builder_call(
                        target_names=targets,
                        val_node=val_node,
                        builders=state.builders,
                        builder_types=state.builder_types,
                        builder_adjust=state.builder_adjust,
                        parse_button_fn=self._parse_button_element,
                        local_vars=state.local_body_vars,
                        active_constants=active_constants,
                    )
                elif isinstance(sub, ast.Expr) and isinstance(sub.value, ast.Call):
                    var_name, chain = unwind_call_chain(sub.value)
                    if var_name:
                        collect_builder_chain(
                            var_name=var_name,
                            chain=chain,
                            builders=state.builders,
                            builder_adjust=state.builder_adjust,
                            parse_button_fn=self._parse_button_element,
                            local_vars=state.local_body_vars,
                            active_constants=active_constants,
                            list_mutations=state.list_mutations,
                        )
        return state

    def _is_known_keyboard(self, name: str, filepath: Path) -> bool:
        return (
            self.get_keyboard(name, filepath) is not None
            or any(k.endswith(f".{name}") for k in self.keyboards)
            or name.lstrip("_") in self.keyboards
        )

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
            return var_id, None

        for node_val in state.local_body_nodes[var_id]:
            if not isinstance(node_val, ast.Call):
                parsed_inline = self._parse_keyboard_expr(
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

            c_func = getattr(node_val.func, "attr", None) or getattr(node_val.func, "id", "") or ""
            qual_func = extract_receiver_name(node_val.func) or c_func
            lookup_name = str(qual_func if (isinstance(qual_func, str) and self._is_known_keyboard(qual_func, filepath)) else c_func)
            if c_func == "as_markup":
                built = resolve_as_markup_call(
                    call_node=node_val,
                    builders=state.builders,
                    builder_adjust=state.builder_adjust,
                    builder_types=state.builder_types,
                    parse_button_fn=self._parse_button_element,
                    local_vars=state.local_body_vars,
                    active_constants=active_constants,
                    kb_name=_scoped_inline_kb_name("inline", filepath, lineno),
                    filepath=filepath,
                    lineno=lineno,
                )
                if built and not inline_kb:
                    inline_kb = built

            if self._is_known_keyboard(lookup_name, filepath):
                if not kb_name:
                    kb_name = self._specialize_keyboard_call(node_val, lookup_name, state.local_body_vars, filepath)
            elif any(k in c_func.lower() for k in ("markup", "keyboard")):
                parsed_inline = self._parse_keyboard_expr(
                    node_val,
                    _scoped_inline_kb_name(var_id, filepath, lineno),
                    filepath,
                    lineno,
                    state.local_body_nodes,
                    state.list_mutations,
                )
                if parsed_inline and not inline_kb:
                    inline_kb = parsed_inline
                elif not kb_name and c_func != "as_markup":
                    kb_name = self._specialize_keyboard_call(node_val, lookup_name, state.local_body_vars, filepath)
            elif not kb_name and c_func != "as_markup":
                kb_name = self._specialize_keyboard_call(node_val, lookup_name, state.local_body_vars, filepath)

        return kb_name, inline_kb

    def _resolve_call_markup(
        self,
        call_val: ast.Call,
        lineno: int,
        filepath: Path,
        state: _DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        c_func = getattr(call_val.func, "attr", None) or getattr(call_val.func, "id", "") or ""
        qual_func = extract_receiver_name(call_val.func) or c_func
        lookup_name = str(qual_func if (isinstance(qual_func, str) and self._is_known_keyboard(qual_func, filepath)) else c_func)
        if c_func == "as_markup":
            inline_kb = resolve_as_markup_call(
                call_node=call_val,
                builders=state.builders,
                builder_adjust=state.builder_adjust,
                builder_types=state.builder_types,
                parse_button_fn=self._parse_button_element,
                local_vars=state.local_body_vars,
                active_constants=active_constants,
                kb_name=_scoped_inline_kb_name("inline", filepath, lineno),
                filepath=filepath,
                lineno=lineno,
            )
            return None, inline_kb

        if self.get_keyboard(lookup_name, filepath) is not None or c_func.lstrip("_") in self.keyboards:
            return self._specialize_keyboard_call(call_val, lookup_name, state.local_body_vars, filepath), None

        if any(k in c_func.lower() for k in ("markup", "keyboard")):
            parsed_inline = self._parse_keyboard_expr(
                call_val,
                _scoped_inline_kb_name("inline", filepath, lineno),
                filepath,
                lineno,
                state.local_body_nodes,
                state.list_mutations,
            )
            return None, parsed_inline

        return self._specialize_keyboard_call(call_val, lookup_name, state.local_body_vars, filepath), None

    def _resolve_reply_markup_kw(
        self,
        markup_node: ast.AST,
        lineno: int,
        filepath: Path,
        state: _DispatchBodyState,
        active_constants: dict[str, Any],
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        if isinstance(markup_node, ast.Dict):
            parsed = self._parse_keyboard_expr(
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
                if self.get_keyboard(cand, filepath) is not None:
                    return cand, None
            return attr_name, None
        if isinstance(markup_node, ast.Call):
            return self._resolve_call_markup(markup_node, lineno, filepath, state, active_constants)
        return None, None

    def _find_message_dispatch(
        self,
        body: list[ast.stmt],
        filepath: Path,
    ) -> tuple[str, Optional[str], Optional[Keyboard]]:
        self.state.current_filepath = filepath
        active_constants = self._get_constants_for_file(filepath)
        state = self._collect_dispatch_body_state(body, active_constants)

        fallback_toast: Optional[str] = None
        dispatches: list[tuple[str, Optional[str], Optional[Keyboard], bool]] = []

        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for subnode in iter_scope_nodes(stmt):
                if not isinstance(subnode, ast.Call):
                    continue
                func_name = getattr(subnode.func, "attr", None) or getattr(subnode.func, "id", "") or ""
                func_low = func_name.lower()
                if not _is_dispatch_call(func_low):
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

        for call_text, _kb_name, _inline_kb, _is_markup_only in dispatches:
            if call_text:
                return call_text, None, None

        return (fallback_toast or ""), None, None
