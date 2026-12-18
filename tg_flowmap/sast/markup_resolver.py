"""Разрешение reply_markup, builders и render-хелперов для DispatchParser."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
from typing import Any, Optional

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
from tg_flowmap.sast.evaluator import ast_to_value
from tg_flowmap.sast.keyboard_parser import KeyboardParser
from tg_flowmap.sast.keyboard_store import KeyboardStore
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file, resolve_handler_function


@dataclass
class DispatchBodyState:
    local_body_vars: dict[str, Any] = field(default_factory=dict)
    local_body_nodes: dict[str, list[ast.AST]] = field(default_factory=dict)
    list_mutations: dict[str, list[ast.AST]] = field(default_factory=dict)
    builders: dict[str, list[Button]] = field(default_factory=dict)
    builder_types: dict[str, str] = field(default_factory=dict)
    builder_adjust: dict[str, BuilderAdjust] = field(default_factory=dict)
    tuple_call_bindings: dict[str, tuple[ast.Call, int]] = field(default_factory=dict)
    helper_tuple_texts: dict[str, str] = field(default_factory=dict)


def scoped_inline_kb_name(prefix: str, filepath: Path, lineno: int) -> str:
    file_hash = hashlib.sha1(str(filepath).encode("utf-8")).hexdigest()[:6]
    return f"{prefix}_{filepath.stem}_{file_hash}_{lineno}"


def collect_dispatch_body_state(
    keyboard_parser: KeyboardParser,
    body: list[ast.stmt],
    active_constants: dict[str, Any],
    initial_vars: dict[str, Any] | None = None,
) -> DispatchBodyState:
    state = DispatchBodyState()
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
                parse_button_fn=keyboard_parser.parse_button_element,
                local_vars=state.local_body_vars,
                active_constants=active_constants,
                list_mutations=state.list_mutations,
                local_body_nodes=state.local_body_nodes,
                evaluate_assigned=True,
                parse_buttons_fn=keyboard_parser.parse_button_elements,
                tuple_call_bindings=state.tuple_call_bindings,
            )
    return state


def bind_call_arguments(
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
        val = ast_to_value(arg_expr, outer_vars, outer_consts)
        if val is not None:
            bound[pos_args[idx]] = val
    for kw in call_val.keywords:
        if kw.arg:
            val = ast_to_value(kw.value, outer_vars, outer_consts)
            if val is not None:
                bound[kw.arg] = val
    return bound


def _iter_child_stmt_lists(stmt: ast.stmt) -> list[list[ast.stmt]]:
    blocks: list[list[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        child_list = getattr(stmt, attr, None)
        if isinstance(child_list, list):
            blocks.append(child_list)
    for container in (getattr(stmt, "handlers", None), getattr(stmt, "cases", None)):
        for item in container or ():
            sub_body = getattr(item, "body", None)
            if isinstance(sub_body, list):
                blocks.append(sub_body)
    return blocks


def iter_return_nodes(body: list[ast.stmt]) -> list[ast.Return]:
    returns: list[ast.Return] = []

    def _walk(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Return):
                returns.append(stmt)
                continue
            for block in _iter_child_stmt_lists(stmt):
                _walk(block)

    _walk(body)
    return returns


def _build_merged_branch_kb(
    compatible: list[tuple[str, Optional[str], Optional[Keyboard], Optional[Keyboard], int]],
    resolved_pairs: list[tuple[str, Optional[str], Optional[Keyboard], Optional[Keyboard], int]],
    filepath: Path,
    primary_type: str,
    default_text: str,
) -> tuple[str, Optional[str], Optional[Keyboard]]:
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
    anchor_lineno = compatible[0][4] or 0
    merged_kb = Keyboard(
        name=scoped_inline_kb_name("merged", filepath, anchor_lineno),
        rows=deduplicate_rows(merged_rows_raw),
        keyboard_type=primary_type,
        source_file=str(filepath),
        line_number=anchor_lineno or None,
    )
    return best_text, None, merged_kb


def merge_keyboard_branches(
    keyboard_parser: KeyboardParser,
    branches: list[tuple[str, Optional[str], Optional[Keyboard], int]],
    filepath: Path,
    default_text: str = "",
) -> tuple[str, Optional[str], Optional[Keyboard]]:
    if not branches:
        return default_text, None, None
    resolved_pairs = [
        (
            text,
            kb_name,
            inline_kb,
            inline_kb if (inline_kb is not None or not kb_name) else keyboard_parser.get_keyboard(kb_name, filepath),
            lineno,
        )
        for text, kb_name, inline_kb, lineno in branches
    ]
    if len(resolved_pairs) == 1:
        t, kbn, ikb, _, _ = resolved_pairs[0]
        return t or default_text, kbn, ikb

    ref_names = [kbn for _, kbn, ikb, _, _ in resolved_pairs if kbn and ikb is None]
    if len(ref_names) == len(resolved_pairs) and len(set(ref_names)) == 1:
        return next((t for t, _, _, _, _ in resolved_pairs if t), default_text), ref_names[0], None

    non_empty = [p for p in resolved_pairs if p[3] is not None and p[3].rows]
    if not non_empty:
        return next(((t or default_text, kbn, ikb) for t, kbn, ikb, _, _ in resolved_pairs if kbn or ikb), (default_text, None, None))
    if len(non_empty) == 1:
        t, kbn, ikb, _, _ = non_empty[0]
        return t or default_text, kbn, ikb

    primary_type = getattr(non_empty[0][3], "keyboard_type", "inline") or "inline"
    compatible = [p for p in non_empty if (getattr(p[3], "keyboard_type", "inline") or "inline") == primary_type]
    if len(compatible) == 1:
        t, kbn, ikb, _, _ = compatible[0]
        return t or default_text, kbn, ikb
    return _build_merged_branch_kb(compatible, resolved_pairs, filepath, primary_type, default_text)


class MarkupResolver:
    """Разрешает `reply_markup` выражения: builders, специализированные вызовы и хелперы."""

    def __init__(self, state: AstParseState, keyboard_parser: KeyboardParser, keyboards: KeyboardStore) -> None:
        self.state = state
        self.keyboard_parser = keyboard_parser
        self.keyboards = keyboards

    def _is_known_keyboard(self, name: str, filepath: Path) -> bool:
        return (
            self.keyboard_parser.get_keyboard(name, filepath) is not None
            or any(k.endswith(f".{name}") for k in self.keyboards)
            or name.lstrip("_") in self.keyboards
        )

    def _extract_return_target(
        self,
        ret: ast.Return,
        tuple_idx: Optional[int],
        fn_state: DispatchBodyState,
        fn_consts: dict[str, Any],
    ) -> tuple[Optional[ast.expr], str, Optional[str]]:
        if ret.value is None:
            return None, "", None
        ret_val = ret.value.value if isinstance(ret.value, ast.Await) else ret.value
        if tuple_idx is None:
            return (None if (isinstance(ret_val, ast.Constant) and ret_val.value is None) else ret_val), "", None
        if not isinstance(ret_val, (ast.Tuple, ast.List)) or len(ret_val.elts) <= tuple_idx:
            return None, "", None
        target_expr = ret_val.elts[tuple_idx]
        if isinstance(target_expr, ast.Constant) and target_expr.value is None:
            return None, "", None
        text_str = ""
        if tuple_idx != 0 and ret_val.elts:
            tv = ast_to_value(ret_val.elts[0], fn_state.local_body_vars, fn_consts)
            if isinstance(tv, str) and tv:
                text_str = tv
        return target_expr, text_str, text_str or None

    def resolve_render_helper_call(
        self,
        call_val: ast.Call,
        tuple_idx: Optional[int],
        lineno: int,
        filepath: Path,
        outer_state: DispatchBodyState,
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
        bound_vars = bind_call_arguments(fn_node, call_val, outer_state.local_body_vars, outer_consts)
        fn_state = collect_dispatch_body_state(self.keyboard_parser, fn_node.body, fn_consts, initial_vars=bound_vars)

        branches: list[tuple[str, Optional[str], Optional[Keyboard], int]] = []
        fallback_text: Optional[str] = None
        for ret in iter_return_nodes(fn_node.body):
            target_expr, text_str, ret_fallback = self._extract_return_target(ret, tuple_idx, fn_state, fn_consts)
            if fallback_text is None and ret_fallback is not None:
                fallback_text = ret_fallback
            if target_expr is None:
                continue
            ret_line = getattr(ret, "lineno", lineno)
            kb_name, inline_kb = self.resolve_reply_markup_kw(
                target_expr, ret_line, fn_path, fn_state, fn_consts, _helper_depth=_helper_depth + 1
            )
            if kb_name is not None or inline_kb is not None:
                branches.append((text_str, kb_name, inline_kb, ret_line))

        if not branches:
            return fallback_text, None, None
        merged_text, merged_kb_name, merged_inline = merge_keyboard_branches(
            self.keyboard_parser, branches, fn_path, default_text=fallback_text or ""
        )
        return (merged_text or fallback_text), merged_kb_name, merged_inline

    def _resolve_unknown_call_markup(
        self,
        call_val: ast.Call,
        c_func: str,
        lookup_name: str,
        inline_prefix: str,
        lineno: int,
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
        _helper_depth: int,
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        if any(k in c_func.lower() for k in ("markup", "keyboard")):
            parsed_inline = self.keyboard_parser.parse_keyboard_expr(
                call_val, scoped_inline_kb_name(inline_prefix, filepath, lineno), filepath, lineno,
                state.local_body_nodes, state.list_mutations,
            )
            if parsed_inline:
                return None, parsed_inline
        if c_func != "as_markup":
            _, h_kb_name, h_inline = self.resolve_render_helper_call(
                call_val, None, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
            )
            if h_kb_name or h_inline:
                return h_kb_name, h_inline
            return self.keyboard_parser.specialize_keyboard_call(
                call_val, lookup_name, state.local_body_vars, filepath
            ), None
        return None, None

    def resolve_markup_call_node(
        self,
        call_val: ast.Call,
        inline_prefix: str,
        lineno: int,
        filepath: Path,
        state: DispatchBodyState,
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
        if c_func == "as_markup":
            inline_kb = resolve_as_markup_call(
                call_node=call_val, builders=state.builders, builder_adjust=state.builder_adjust,
                builder_types=state.builder_types, parse_button_fn=self.keyboard_parser.parse_button_element,
                local_vars=state.local_body_vars, active_constants=active_constants,
                kb_name=scoped_inline_kb_name("inline", filepath, lineno), filepath=filepath,
                lineno=lineno, parse_buttons_fn=self.keyboard_parser.parse_button_elements,
            )
            if not allow_fallback_alias:
                return None, inline_kb

        is_known = (
            self._is_known_keyboard(lookup_name, filepath)
            if allow_fallback_alias
            else (self.keyboard_parser.get_keyboard(lookup_name, filepath) is not None or c_func.lstrip("_") in self.keyboards)
        )
        if is_known:
            kb_name = self.keyboard_parser.specialize_keyboard_call(call_val, lookup_name, state.local_body_vars, filepath)
            return (kb_name, None) if not allow_fallback_alias else (kb_name, inline_kb)

        cand_kb, cand_inline = self._resolve_unknown_call_markup(
            call_val, c_func, lookup_name, inline_prefix, lineno, filepath, state, active_constants, _helper_depth
        )
        return cand_kb, cand_inline or inline_kb

    def _build_from_builder_state(self, var_id: str, lineno: int, filepath: Path, state: DispatchBodyState) -> Optional[Keyboard]:
        if var_id not in state.builders or not state.builders[var_id]:
            return None
        built = build_keyboard_from_builder(
            b_name=var_id, builders=state.builders, builder_adjust=state.builder_adjust,
            builder_types=state.builder_types, kb_name=scoped_inline_kb_name(var_id, filepath, lineno),
            filepath=filepath, lineno=lineno,
        )
        return built if (built and built.rows) else None

    def resolve_name_markup(
        self,
        var_id: str,
        lineno: int,
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
        *,
        _helper_depth: int = 0,
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        if var_id in state.tuple_call_bindings and var_id not in state.local_body_nodes:
            call_val, idx = state.tuple_call_bindings[var_id]
            h_text, h_kb_name, h_inline = self.resolve_render_helper_call(
                call_val, idx, lineno, filepath, state, active_constants, _helper_depth=_helper_depth
            )
            if h_text:
                state.helper_tuple_texts[var_id] = h_text
            if h_kb_name or h_inline:
                return h_kb_name, h_inline
        built = self._build_from_builder_state(var_id, lineno, filepath, state)
        if built is not None:
            return None, built
        if var_id not in state.local_body_nodes:
            return var_id, None

        kb_name: Optional[str] = None
        inline_kb: Optional[Keyboard] = None
        for node_val in state.local_body_nodes[var_id]:
            if isinstance(node_val, ast.Call):
                cand_kb, cand_inline = self.resolve_markup_call_node(
                    node_val, var_id, lineno, filepath, state, active_constants,
                    allow_fallback_alias=True, _helper_depth=_helper_depth,
                )
            else:
                cand_kb, cand_inline = None, self.keyboard_parser.parse_keyboard_expr(
                    node_val, scoped_inline_kb_name(var_id, filepath, lineno), filepath, lineno,
                    state.local_body_nodes, state.list_mutations,
                )
            inline_kb = inline_kb or cand_inline
            kb_name = kb_name or cand_kb
        return kb_name, inline_kb

    def resolve_reply_markup_kw(
        self,
        markup_node: ast.AST,
        lineno: int,
        filepath: Path,
        state: DispatchBodyState,
        active_constants: dict[str, Any],
        *,
        _helper_depth: int = 0,
    ) -> tuple[Optional[str], Optional[Keyboard]]:
        if isinstance(markup_node, ast.Await):
            markup_node = markup_node.value
        if isinstance(markup_node, ast.Dict):
            parsed = self.keyboard_parser.parse_keyboard_expr(
                markup_node, scoped_inline_kb_name("inline", filepath, lineno), filepath, lineno,
                state.local_body_nodes, state.list_mutations,
            )
            return None, parsed
        if isinstance(markup_node, ast.Name):
            return self.resolve_name_markup(markup_node.id, lineno, filepath, state, active_constants, _helper_depth=_helper_depth)
        if isinstance(markup_node, ast.Attribute):
            attr_name = markup_node.attr
            full_name = extract_receiver_name(markup_node) or attr_name
            if full_name in state.local_body_nodes:
                return self.resolve_name_markup(full_name, lineno, filepath, state, active_constants, _helper_depth=_helper_depth)
            parts = full_name.split(".")
            candidates = [full_name, *( [".".join(parts[-2:])] if len(parts) > 2 else [] ), attr_name]
            for cand in candidates:
                if self.keyboard_parser.get_keyboard(cand, filepath) is not None:
                    return cand, None
            return attr_name, None
        if isinstance(markup_node, ast.Call):
            return self.resolve_markup_call_node(
                markup_node, "inline", lineno, filepath, state, active_constants,
                allow_fallback_alias=False, _helper_depth=_helper_depth,
            )
        return None, None
