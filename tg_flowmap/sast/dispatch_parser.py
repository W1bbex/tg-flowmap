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
from tg_flowmap.sast.button_parser import deduplicate_rows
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
    tuple_call_bindings: dict[str, tuple[ast.Call, int]] = field(default_factory=dict)
    helper_tuple_texts: dict[str, str] = field(default_factory=dict)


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
        initial_vars: dict[str, Any] | None = None,
    ) -> _DispatchBodyState:
        state = _DispatchBodyState()
        if initial_vars:
            state.local_body_vars.update(initial_vars)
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
                    tuple_call_bindings=state.tuple_call_bindings,
                )
        return state

    @staticmethod
    def _bind_call_arguments(
        fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
        call_val: ast.Call,
        outer_vars: dict[str, Any],
        outer_consts: dict[str, Any],
    ) -> dict[str, Any]:
        bound: dict[str, Any] = {}
        pos_args = [a.arg for a in getattr(fn_node.args, "posonlyargs", ())] + [
            a.arg for a in getattr(fn_node.args, "args", ())
        ]
        for idx, arg_expr in enumerate(call_val.args):
            if idx >= len(pos_args):
                break
            val = _ast_to_value(arg_expr, outer_vars, outer_consts)
            if val is not None:
                bound[pos_args[idx]] = val
        for kw in call_val.keywords:
            if kw.arg:
                val = _ast_to_value(kw.value, outer_vars, outer_consts)
                if val is not None:
                    bound[kw.arg] = val
        return bound

    @staticmethod
    def _iter_return_nodes(body: list[ast.stmt]) -> list[ast.Return]:
        returns: list[ast.Return] = []

        def _walk(stmts: list[ast.stmt]) -> None:
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(stmt, ast.Return):
                    returns.append(stmt)
                    continue
                for child_list_name in ("body", "orelse", "finalbody"):
                    child_list = getattr(stmt, child_list_name, None)
                    if isinstance(child_list, list):
                        _walk(child_list)
                for handler in getattr(stmt, "handlers", ()) or ():
                    if isinstance(getattr(handler, "body", None), list):
                        _walk(handler.body)
                for case in getattr(stmt, "cases", ()) or ():
                    if isinstance(getattr(case, "body", None), list):
                        _walk(case.body)

        _walk(body)
        return returns

    def _merge_keyboard_branches(
        self,
        branches: list[tuple[str, Optional[str], Optional[Keyboard], int]],
        filepath: Path,
        default_text: str = "",
    ) -> tuple[str, Optional[str], Optional[Keyboard]]:
        if not branches:
            return default_text, None, None
        resolved_pairs: list[tuple[str, Optional[str], Optional[Keyboard], Optional[Keyboard], int]] = []
        for text, kb_name, inline_kb, lineno in branches:
            resolved_kb = inline_kb
            if resolved_kb is None and kb_name:
                resolved_kb = self.keyboard_parser.get_keyboard(kb_name, filepath)
            resolved_pairs.append((text, kb_name, inline_kb, resolved_kb, lineno))

        if len(resolved_pairs) == 1:
            t, kbn, ikb, _, _ = resolved_pairs[0]
            return t or default_text, kbn, ikb

        ref_names = [kbn for _, kbn, ikb, _, _ in resolved_pairs if kbn and ikb is None]
        if len(ref_names) == len(resolved_pairs) and len(set(ref_names)) == 1:
            first_text = next((t for t, _, _, _, _ in resolved_pairs if t), default_text)
            return first_text, ref_names[0], None

        non_empty = [p for p in resolved_pairs if p[3] is not None and p[3].rows]
        if not non_empty:
            for t, kbn, ikb, _, _ in resolved_pairs:
                if kbn or ikb:
                    return t or default_text, kbn, ikb
            return default_text, None, None
        if len(non_empty) == 1:
            t, kbn, ikb, _, _ = non_empty[0]
            return t or default_text, kbn, ikb

        primary_type = getattr(non_empty[0][3], "keyboard_type", "inline") or "inline"
        compatible = [p for p in non_empty if (getattr(p[3], "keyboard_type", "inline") or "inline") == primary_type]
        if len(compatible) == 1:
            t, kbn, ikb, _, _ = compatible[0]
            return t or default_text, kbn, ikb

        merged_rows_raw: list[list[Button]] = []
        best_text = default_text
        best_btn_count = -1
        for t, _, _, kb_obj, _ in compatible:
            assert kb_obj is not None
            merged_rows_raw.extend(kb_obj.rows)
            cnt = len(kb_obj.all_buttons())
            if t and cnt > best_btn_count:
                best_text = t
                best_btn_count = cnt
        if not best_text:
            best_text = next((t for t, _, _, _, _ in resolved_pairs if t), default_text)
        merged_rows = deduplicate_rows(merged_rows_raw)
        anchor_lineno = compatible[0][4] or 0
        merged_kb = Keyboard(
            name=_scoped_inline_kb_name("merged", filepath, anchor_lineno),
            rows=merged_rows,
            keyboard_type=primary_type,
            source_file=str(filepath),
            line_number=anchor_lineno or None,
        )
        return best_text, None, merged_kb

    def _resolve_render_helper_call(
        self,
        call_val: ast.Call,
        tuple_idx: Optional[int],
        lineno: int,
        filepath: Path,
        outer_state: _DispatchBodyState,
        outer_consts: dict[str, Any],
        *,
        _helper_depth: int = 0,
    ) -> tuple[Optional[str], Optional[str], Optional[Keyboard]]:
        if _helper_depth >= 3:
            return None, None, None
        resolved_fn = resolve_handler_function(self.state, call_val.func, filepath)
        if resolved_fn is None:
            return None, None, None
        fn_node, fn_path = resolved_fn
        fn_consts = get_constants_for_file(self.state, fn_path)
        bound_vars = self._bind_call_arguments(fn_node, call_val, outer_state.local_body_vars, outer_consts)
        fn_state = self._collect_dispatch_body_state(fn_node.body, fn_consts, initial_vars=bound_vars)

        branches: list[tuple[str, Optional[str], Optional[Keyboard], int]] = []
        fallback_text: Optional[str] = None
        for ret in self._iter_return_nodes(fn_node.body):
            if ret.value is None:
                continue
            ret_val = ret.value.value if isinstance(ret.value, ast.Await) else ret.value
            if tuple_idx is not None:
                if not isinstance(ret_val, (ast.Tuple, ast.List)) or len(ret_val.elts) <= tuple_idx:
                    continue
                target_expr = ret_val.elts[tuple_idx]
                text_str = ""
                if tuple_idx != 0 and ret_val.elts:
                    tv = _ast_to_value(ret_val.elts[0], fn_state.local_body_vars, fn_consts)
                    if isinstance(tv, str) and tv:
                        text_str = tv
                        if fallback_text is None:
                            fallback_text = tv
            else:
                target_expr = ret_val
                text_str = ""
            if isinstance(target_expr, ast.Constant) and target_expr.value is None:
                continue
            kb_name, inline_kb = self._resolve_reply_markup_kw(
                target_expr,
                getattr(ret, "lineno", lineno),
                fn_path,
                fn_state,
                fn_consts,
                _helper_depth=_helper_depth + 1,
            )
            if kb_name is not None or inline_kb is not None:
                branches.append((text_str, kb_name, inline_kb, getattr(ret, "lineno", lineno)))

        if not branches:
            return fallback_text, None, None
        merged_text, merged_kb_name, merged_inline = self._merge_keyboard_branches(
            branches, fn_path, default_text=fallback_text or ""
        )
        return (merged_text or fallback_text), merged_kb_name, merged_inline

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
        _helper_depth: int = 0,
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
                _, h_kb_name, h_inline = self._resolve_render_helper_call(
                    call_val, None, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
                )
                if h_kb_name or h_inline:
                    return h_kb_name, h_inline
                kb_name = self.keyboard_parser.specialize_keyboard_call(
                    call_val, lookup_name, state.local_body_vars, filepath
                )
        elif c_func != "as_markup":
            _, h_kb_name, h_inline = self._resolve_render_helper_call(
                call_val, None, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
            )
            if h_kb_name or h_inline:
                return h_kb_name, h_inline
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
        *,
        _helper_depth: int = 0,
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        kb_name: Optional[str] = None
        inline_kb: Optional[Keyboard] = None
        if var_id in state.tuple_call_bindings and var_id not in state.local_body_nodes:
            call_val, idx = state.tuple_call_bindings[var_id]
            h_text, h_kb_name, h_inline = self._resolve_render_helper_call(
                call_val, idx, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
            )
            if h_text:
                state.helper_tuple_texts[var_id] = h_text
            if h_kb_name or h_inline:
                return h_kb_name, h_inline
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
                _helper_depth=_helper_depth,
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
        *,
        _helper_depth: int = 0,
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        return self._resolve_markup_call_node(
            call_val,
            "inline",
            lineno,
            filepath,
            state,
            active_constants,
            allow_fallback_alias=False,
            _helper_depth=_helper_depth,
        )

    def _resolve_reply_markup_kw(
        self,
        markup_node: ast.AST,
        lineno: int,
        filepath: Path,
        state: _DispatchBodyState,
        active_constants: dict[str, Any],
        *,
        _helper_depth: int = 0,
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        if isinstance(markup_node, ast.Await):
            markup_node = markup_node.value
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
            return self._resolve_name_markup(
                markup_node.id, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
            )
        if isinstance(markup_node, ast.Attribute):
            attr_name = markup_node.attr
            full_name = extract_receiver_name(markup_node) or attr_name
            if full_name in state.local_body_nodes:
                return self._resolve_name_markup(
                    full_name, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
                )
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
            return self._resolve_call_markup(
                markup_node, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
            )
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
        dispatches: list[tuple[str, Optional[str], Optional[Keyboard], bool, int]] = []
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
                call_markup_var: Optional[str] = None
                call_lineno = getattr(subnode, "lineno", 0)

                for kw in subnode.keywords:
                    if kw.arg in ("text", "caption") and not call_kw_text:
                        val = _ast_to_value(kw.value, state.local_body_vars, active_constants)
                        if isinstance(val, str) and val:
                            call_kw_text = val
                    elif kw.arg == "reply_markup":
                        if isinstance(kw.value, ast.Name):
                            call_markup_var = kw.value.id
                        lineno = getattr(kw.value, "lineno", call_lineno)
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
                        if isinstance(arg, ast.Name) and arg.id in state.tuple_call_bindings and not call_markup_var:
                            t_call, t_idx = state.tuple_call_bindings[arg.id]
                            if t_idx == 0:
                                h_text, _, _ = self._resolve_render_helper_call(
                                    t_call, 0, call_lineno, filepath, state, active_constants
                                )
                                if h_text:
                                    call_pos_text = h_text
                                    break

                call_text = call_kw_text or call_pos_text
                if not call_text and call_markup_var and call_markup_var in state.helper_tuple_texts:
                    call_text = state.helper_tuple_texts[call_markup_var]
                if is_toast and not (call_kb_name or call_inline_kb):
                    if call_text and not fallback_toast:
                        fallback_toast = call_text
                    continue
                dispatches.append((call_text, call_kb_name, call_inline_kb, is_markup_only, call_lineno))

        last_preceding_text = ""
        kb_branches: list[tuple[str, Optional[str], Optional[Keyboard], int]] = []
        for call_text, call_kb_name, call_inline_kb, is_markup_only, call_lineno in dispatches:
            if call_kb_name is not None or call_inline_kb is not None:
                chosen_text = call_text or (last_preceding_text if is_markup_only else "")
                kb_branches.append((chosen_text, call_kb_name, call_inline_kb, call_lineno))
            elif call_text and not last_preceding_text:
                last_preceding_text = call_text

        if kb_branches:
            return self._merge_keyboard_branches(kb_branches, filepath, default_text=last_preceding_text)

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
                    first_text = next((t for t, _, _, _, _ in dispatches if t), "")
                    return outer_text or first_text, outer_kb_name, outer_inline_kb
                sub_text, sub_kb_ref, sub_inline_kb = self.find_message_dispatch(
                    fn_node.body, fn_path, _depth=1
                )
                if sub_kb_ref is not None or sub_inline_kb is not None:
                    first_text = next((t for t, _, _, _, _ in dispatches if t), "")
                    return sub_text or outer_text or first_text, sub_kb_ref, sub_inline_kb

        for call_text, _kb_name, _inline_kb, _is_markup_only, _lineno in dispatches:
            if call_text:
                return call_text, None, None

        if _depth == 0:
            self.last_is_toast_only = bool(fallback_toast is not None and not dispatches)
        return (fallback_toast or ""), None, None
