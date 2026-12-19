from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.button_parser import (
    deduplicate_rows,
    is_button_constructor_call,
    parse_helper_call,
)
from tg_flowmap.sast.keyboard_helpers import (
    RegisteredHelper,
    extract_callback_expr_variants,
    lookup_registered_helper,
    resolve_button_helper_call,
    resolve_row_helper_call,
)
from tg_flowmap.sast.parse_state import (
    AstParseState,
    get_button_helper_for_file,
    get_constants_for_file,
    get_row_helper_for_file,
)


def expand_list_comp_row(
    state: AstParseState,
    candidate: ast.ListComp,
    local_vars: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
) -> list[Button]:
    elt_btn = parse_button_fn(candidate.elt, local_vars)
    if not elt_btn:
        return []
    if candidate.generators:
        iter_obj = getattr(candidate.generators[0], "iter", None)
        if isinstance(iter_obj, ast.Name):
            items_val = get_constants_for_file(state).get(iter_obj.id)
            if isinstance(items_val, list):
                return [replace(elt_btn, text=str(item_str)) for item_str in items_val]
    return [elt_btn]


def extract_buttons_from_nodes(
    state: AstParseState,
    nodes: Sequence[ast.AST],
    local_vars: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> list[Button]:
    buttons: list[Button] = []
    for elt in nodes:
        candidate_elts: list[Any] = [elt]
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
                    buttons.extend(expand_list_comp_row(state, s_elt, local_vars, parse_button_fn))
                else:
                    buttons.extend(parse_buttons_fn(s_elt, local_vars))
    return buttons


def parse_button_row(
    state: AstParseState,
    row_node: ast.AST,
    local_vars: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
    list_mutations: dict[str, list[ast.AST]] | None = None,
) -> list[Button]:
    row: list[Button] = []
    muts = list_mutations or {}
    row_var_id = row_node.id if isinstance(row_node, ast.Name) else None
    candidate_rows = local_vars[row_var_id] if row_var_id and row_var_id in local_vars else [row_node]
    for candidate in candidate_rows:
        if isinstance(candidate, ast.ListComp):
            row.extend(expand_list_comp_row(state, candidate, local_vars, parse_button_fn))
        elif isinstance(candidate, ast.List):
            row.extend(extract_buttons_from_nodes(state, candidate.elts, local_vars, parse_button_fn, parse_buttons_fn))
        elif isinstance(candidate, ast.Call):
            row.extend(parse_buttons_fn(candidate, local_vars))
        elif isinstance(candidate, ast.Dict):
            if btn := parse_button_fn(candidate, local_vars):
                row.append(btn)
    if row_var_id and row_var_id in muts:
        row.extend(extract_buttons_from_nodes(state, muts[row_var_id], local_vars, parse_button_fn, parse_buttons_fn))
    return row


def _rows_from_subscript_listcomp(
    state: AstParseState,
    list_comp: ast.ListComp,
    local_vars: dict[str, list[ast.AST]],
    list_mutations: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> list[list[Button]]:
    elt = list_comp.elt
    if not (isinstance(elt, ast.Subscript) and isinstance(elt.value, ast.Name)):
        return []
    src_nodes: list[ast.AST] = []
    for item in local_vars.get(elt.value.id, []):
        src_nodes.extend(item.elts if isinstance(item, (ast.List, ast.Tuple)) else [item])
    src_nodes.extend(list_mutations.get(elt.value.id, []))
    flat_buttons = extract_buttons_from_nodes(state, src_nodes, local_vars, parse_button_fn, parse_buttons_fn)
    return [[btn] for btn in flat_buttons]


def rows_from_list_candidates(
    state: AstParseState,
    candidate_vals: list[ast.AST],
    local_vars: dict[str, list[ast.AST]],
    list_mutations: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> list[list[Button]]:
    rows: list[list[Button]] = []
    for val_node in candidate_vals:
        if isinstance(val_node, ast.List):
            for row_node in val_node.elts:
                if row := parse_button_row(state, row_node, local_vars, parse_button_fn, parse_buttons_fn, list_mutations):
                    rows.append(row)
        elif isinstance(val_node, ast.ListComp):
            flat_rows = _rows_from_subscript_listcomp(
                state, val_node, local_vars, list_mutations, parse_button_fn, parse_buttons_fn
            )
            if flat_rows:
                rows.extend(flat_rows)
                continue
            if row := parse_button_row(state, val_node.elt, local_vars, parse_button_fn, parse_buttons_fn, list_mutations):
                rows.append(row)
            elif comp_btns := expand_list_comp_row(state, val_node, local_vars, parse_button_fn):
                rows.append(comp_btns)
    return rows


def collect_rows_from_value_node(
    state: AstParseState,
    val_node: ast.AST,
    local_vars: dict[str, list[ast.AST]],
    list_mutations: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> list[list[Button]]:
    var_id = val_node.id if isinstance(val_node, ast.Name) else None
    candidate_vals = local_vars[var_id] if var_id and var_id in local_vars else [val_node]
    rows = rows_from_list_candidates(state, candidate_vals, local_vars, list_mutations, parse_button_fn, parse_buttons_fn)
    if var_id and var_id in list_mutations:
        for mutated in list_mutations[var_id]:
            if row := parse_button_row(state, mutated, local_vars, parse_button_fn, parse_buttons_fn, list_mutations):
                rows.append(row)
    return rows


def parse_single_keyboard_expr(
    state: AstParseState,
    expr: ast.AST,
    name: str,
    filepath: Path,
    lineno: int,
    local_vars: dict[str, list[ast.AST]],
    list_mutations: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> Keyboard | None:
    rows: list[list[Button]] = []
    kb_type = "inline"
    if isinstance(expr, ast.Dict):
        for k, v in zip(expr.keys, expr.values, strict=True):
            if isinstance(k, ast.Constant) and k.value in ("inline_keyboard", "keyboard"):
                if k.value == "keyboard":
                    kb_type = "reply"
                rows.extend(collect_rows_from_value_node(state, v, local_vars, list_mutations, parse_button_fn, parse_buttons_fn))
    elif isinstance(expr, ast.List):
        rows = rows_from_list_candidates(state, [expr], local_vars, list_mutations, parse_button_fn, parse_buttons_fn)
    elif isinstance(expr, ast.Call):
        func_name = getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or ""
        if not any(hint in func_name.lower() for hint in ("markup", "keyboard")):
            return None
        kb_type = "reply" if "reply" in func_name.lower() else "inline"
        candidate_kw = next(
            (kw.value for kw in expr.keywords if kw.arg in ("inline_keyboard", "keyboard")),
            expr.args[0] if expr.args else None,
        )
        if not candidate_kw:
            return None
        rows = collect_rows_from_value_node(state, candidate_kw, local_vars, list_mutations, parse_button_fn, parse_buttons_fn)
    else:
        return None

    deduped = deduplicate_rows(rows)
    if not deduped:
        return None
    return Keyboard(name=name, rows=deduped, keyboard_type=kb_type, source_file=str(filepath), line_number=lineno)


def _expand_callback_variant_buttons(
    call_node: ast.Call,
    var_name: str,
    branch_exprs: list[ast.expr],
    local_vars: dict[str, Any] | None,
    parse_button_fn: Callable[..., Button | None],
) -> list[Button]:
    out: list[Button] = []
    seen_cbs: set[str | None] = set()
    for b_expr in branch_exprs:
        if var_name == "__ifexp__" and isinstance(b_expr, ast.expr):
            cloned = ast.Call(
                func=call_node.func,
                args=[
                    b_expr if idx == 2 or (len(call_node.args) == 2 and idx == 1) else a
                    for idx, a in enumerate(call_node.args)
                ],
                keywords=[
                    ast.keyword(arg=kw.arg, value=b_expr if kw.arg == "callback_data" else kw.value)
                    for kw in call_node.keywords
                ],
            )
            ast.copy_location(cloned, call_node)
            btn = parse_button_fn(cloned, local_vars)
        else:
            branch_locals = dict(local_vars or {})
            branch_locals[var_name] = [b_expr]
            btn = parse_button_fn(call_node, branch_locals)
        if btn is not None and btn.callback_data not in seen_cbs:
            seen_cbs.add(btn.callback_data)
            out.append(btn)
    return out


def _try_helper_call_buttons(
    state: AstParseState,
    call_node: ast.Call,
    local_vars: dict[str, Any] | None,
    target: Path | None,
    allow_row_helper: bool,
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> list[Button]:
    if allow_row_helper:
        found_row: RegisteredHelper | None = lookup_registered_helper(
            state, call_node, target, get_row_helper_for_file, state.module_row_helpers
        )
        if found_row is not None:
            row_btns = resolve_row_helper_call(
                state,
                call_node,
                found_row,
                local_vars,
                target,
                parse_button_fn=parse_button_fn,
                parse_buttons_fn=parse_buttons_fn,
                expand_list_comp_fn=lambda comp, lvars: expand_list_comp_row(state, comp, lvars, parse_button_fn),
            )
            if row_btns:
                return row_btns
    found_btn = lookup_registered_helper(
        state, call_node, target, get_button_helper_for_file, state.module_button_helpers
    )
    if found_btn is not None:
        resolved = resolve_button_helper_call(state, call_node, found_btn, local_vars, target)
        if resolved is not None:
            return [resolved]
    helper_btn = parse_helper_call(call_node, get_constants_for_file(state))
    return [helper_btn] if helper_btn is not None else []


def parse_button_elements_from_node(
    state: AstParseState,
    elt_node: ast.AST,
    local_vars: dict[str, Any] | None,
    *,
    allow_row_helper: bool,
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> list[Button]:
    """Parses an AST node into one or more `Button`s (row helpers, button helpers, multi-branch `cb`)."""
    target = state.current_filepath
    if isinstance(elt_node, ast.Call) and not is_button_constructor_call(elt_node):
        helper_btns = _try_helper_call_buttons(
            state, elt_node, local_vars, target, allow_row_helper, parse_button_fn, parse_buttons_fn
        )
        if helper_btns:
            return helper_btns

    if isinstance(elt_node, ast.Call):
        variants = extract_callback_expr_variants(elt_node, local_vars)
        if variants is not None:
            var_name, branch_exprs = variants
            out = _expand_callback_variant_buttons(elt_node, var_name, branch_exprs, local_vars, parse_button_fn)
            if out:
                return out

    btn = parse_button_fn(elt_node, local_vars)
    return [btn] if btn is not None else []


def collect_function_body_state(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    active_constants: dict[str, Any],
    local_vars: dict[str, list[ast.AST]],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> tuple[dict[str, list[ast.AST]], dict[str, list[Button]], dict[str, str], dict[str, Any]]:
    from tg_flowmap.sast.builder_utils import BuilderAdjust, collect_stmt_builder_ops, iter_scope_nodes

    list_mutations: dict[str, list[ast.AST]] = {}
    builders: dict[str, list[Button]] = {}
    builder_types: dict[str, str] = {}
    builder_adjust: dict[str, BuilderAdjust] = {}
    for stmt in iter_scope_nodes(func_node):
        collect_stmt_builder_ops(
            stmt, builders=builders, builder_types=builder_types, builder_adjust=builder_adjust,
            parse_button_fn=parse_button_fn, local_vars=local_vars,
            active_constants=active_constants, list_mutations=list_mutations,
            evaluate_assigned=False, parse_buttons_fn=parse_buttons_fn,
        )
    return list_mutations, builders, builder_types, builder_adjust


def resolve_as_markup_kb(
    ret_expr: ast.AST,
    kb_name: str,
    filepath: Path,
    lineno: int,
    local_vars: dict[str, list[ast.AST]],
    active_constants: dict[str, Any],
    builders: dict[str, list[Button]],
    builder_types: dict[str, str],
    builder_adjust: dict[str, Any],
    seen_builder_returns: set[str],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> tuple[bool, Keyboard | None]:
    from tg_flowmap.sast.builder_utils import extract_receiver_name, resolve_as_markup_call

    as_markup_call = (
        ret_expr
        if isinstance(ret_expr, ast.Call) and getattr(ret_expr.func, "attr", "") == "as_markup"
        else None
    )
    if as_markup_call is None and isinstance(ret_expr, ast.Name) and ret_expr.id in local_vars:
        as_markup_call = next(
            (
                cand
                for cand in reversed(local_vars[ret_expr.id])
                if isinstance(cand, ast.Call) and getattr(cand.func, "attr", "") == "as_markup"
            ),
            None,
        )
    if as_markup_call is None:
        return False, None
    b_rec = extract_receiver_name(getattr(as_markup_call.func, "value", None))
    if b_rec and b_rec in seen_builder_returns:
        return True, None
    built_kb = resolve_as_markup_call(
        call_node=as_markup_call, builders=builders, builder_adjust=builder_adjust,
        builder_types=builder_types, parse_button_fn=parse_button_fn,
        local_vars=local_vars, active_constants=active_constants, kb_name=kb_name,
        filepath=filepath, lineno=lineno, parse_buttons_fn=parse_buttons_fn,
    )
    if built_kb and built_kb.rows:
        if b_rec:
            seen_builder_returns.add(b_rec)
        return True, built_kb
    return False, None
