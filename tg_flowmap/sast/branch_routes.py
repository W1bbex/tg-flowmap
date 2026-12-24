"""Разбор условных/match-маршрутов, scope-фильтров состояний и ветвления биндингов."""

from __future__ import annotations

import ast
from collections.abc import Callable
from copy import copy
from pathlib import Path
from typing import Any

from tg_flowmap.core.routes import RoutePattern, intersect_routes
from tg_flowmap.sast.decorator_filters import (
    classify_operand_source,
    eval_re_flags,
    extract_comparison_patterns,
    extract_normalization,
    extract_prefix_patterns,
)
from tg_flowmap.sast.dispatch_parser import DispatchParser
from tg_flowmap.sast.evaluator import ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file


def attr_chain(node: ast.AST) -> list[str]:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr.lower())
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id.lower())
    parts.reverse()
    return parts


def _binding_elements(value: ast.AST | None) -> list[ast.expr]:
    if isinstance(value, (ast.List, ast.Tuple)):
        return value.elts
    return [value] if isinstance(value, ast.expr) else []


def resolve_scope_expr(expr: ast.AST | None, scope_bindings: dict[str, ast.AST]) -> ast.AST | None:
    cur = expr
    seen: set[str] = set()
    while isinstance(cur, ast.Name) and cur.id in scope_bindings and cur.id not in seen:
        seen.add(cur.id)
        cur = scope_bindings[cur.id]
    return cur


def merge_branch_bindings(
    base: dict[str, ast.AST], b1: dict[str, ast.AST], b2: dict[str, ast.AST]
) -> dict[str, ast.AST]:
    """Возвращает обновления биндингов на взаимоисключающих ветках без мутации входных словарей."""
    merged: dict[str, ast.AST] = {}
    for name in b1.keys() | b2.keys():
        left, right = b1.get(name), b2.get(name)
        if left is right:
            continue
        previous = base.get(name)
        values = (resolve_scope_expr(left, b1), resolve_scope_expr(right, b2))
        has_sequence = any(isinstance(v, (ast.List, ast.Tuple)) for v in values)
        if not has_sequence and (left is previous or right is previous):
            changed = right if left is previous else left
            if changed is not None:
                if previous is None:
                    changed = copy(changed)
                    changed.__dict__["_tg_conditional"] = True
                merged[name] = changed
            continue
        first, second = (_binding_elements(value) for value in values)
        common = set(first).intersection(second)
        elements: list[ast.expr] = []
        for item in dict.fromkeys([*first, *second]):
            if item not in common:
                item = copy(item)
                item.__dict__["_tg_conditional"] = True
            elements.append(item)
        merged[name] = ast.List(elts=elements, ctx=ast.Load())
    return merged


def apply_stmt_binding(stmt: ast.stmt, bindings: dict[str, ast.AST]) -> None:
    if isinstance(stmt, ast.Assign):
        for tgt in stmt.targets:
            if isinstance(tgt, ast.Name):
                bindings[tgt.id] = stmt.value
    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
        bindings[stmt.target.id] = stmt.value
    elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Attribute):
        attr = stmt.value.func.attr
        if attr in ("append", "extend") and isinstance(stmt.value.func.value, ast.Name) and stmt.value.args:
            var_name = stmt.value.func.value.id
            existing = bindings.get(var_name)
            if isinstance(existing, (ast.List, ast.Tuple)):
                new_elts = list(existing.elts)
                arg0 = stmt.value.args[0]
                if attr == "append":
                    new_elts.append(arg0)
                elif isinstance(arg0, (ast.List, ast.Tuple, ast.Set)):
                    new_elts.extend(arg0.elts)
                bindings[var_name] = ast.List(elts=new_elts, ctx=ast.Load())


def collect_block_bindings(stmts: list[ast.stmt]) -> dict[str, ast.AST]:
    bindings: dict[str, ast.AST] = {}

    def _visit_stmts(body: list[ast.stmt]) -> None:
        for stmt in body:
            apply_stmt_binding(stmt, bindings)
            if isinstance(stmt, ast.If):
                _visit_stmts(stmt.body)
                _visit_stmts(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                for block in (stmt.body, *(h.body for h in stmt.handlers), stmt.orelse, stmt.finalbody):
                    _visit_stmts(block)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _visit_stmts(stmt.body)

    _visit_stmts(stmts)
    return bindings


def _expr_mentions_state(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value.lower() == "state":
            return True
        if isinstance(sub, ast.Name) and "state" in sub.id.lower():
            return True
        if isinstance(sub, ast.Attribute) and "state" in sub.attr.lower():
            return True
    return False


def _state_scope_from_eq(expr: ast.AST, target_op: type[ast.cmpop]) -> str | None:
    for sub in ast.walk(expr):
        if not isinstance(sub, ast.Compare) or len(sub.ops) != 1 or len(sub.comparators) != 1:
            continue
        if not isinstance(sub.ops[0], target_op):
            continue
        lhs, rhs = sub.left, sub.comparators[0]
        if _expr_mentions_state(lhs):
            return ast.unparse(rhs)
        if _expr_mentions_state(rhs):
            return ast.unparse(lhs)
    return None


def _scopes_from_dec_arg(arg: ast.AST) -> str | None:
    if isinstance(arg, ast.Call) and (getattr(arg.func, "attr", None) or getattr(arg.func, "id", "") or "") == "StateFilter" and arg.args:
        vals = [
            ast.unparse(a) for a in arg.args
            if not (isinstance(a, ast.Constant) and a.value in ("*", None)) and getattr(a, "id", "") != "any_state"
        ]
        return "|".join(vals) if vals else None
    if isinstance(arg, ast.Lambda):
        return _state_scope_from_eq(arg.body, ast.Eq)
    return None


def _scopes_from_decorator(dec: ast.AST) -> list[str]:
    scopes: list[str] = []
    if not isinstance(dec, ast.Call):
        return scopes
    for arg in dec.args:
        matched = _scopes_from_dec_arg(arg)
        if matched:
            scopes.append(matched)
    for kw in dec.keywords:
        if kw.arg == "state" and not (isinstance(kw.value, ast.Constant) and kw.value.value in ("*", None)):
            scopes.append(ast.unparse(kw.value))
        elif kw.arg == "func" and isinstance(kw.value, ast.Lambda):
            matched = _state_scope_from_eq(kw.value.body, ast.Eq)
            if matched:
                scopes.append(matched)
    return scopes


def extract_fn_state_scope(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    scopes = [s for dec in func_node.decorator_list for s in _scopes_from_decorator(dec)]
    if scopes:
        return "|".join(dict.fromkeys(scopes))
    for stmt in func_node.body[:6]:
        if isinstance(stmt, ast.If) and stmt.body and all(isinstance(s, ast.Return) for s in stmt.body):
            matched = _state_scope_from_eq(stmt.test, ast.NotEq)
            if matched:
                return matched
    return None


def unwrap_regex_pattern_and_flags(
    pat_expr: ast.AST, active_constants: dict[str, Any]
) -> tuple[str | None, int, bool]:
    target = pat_expr
    flags_val = 0
    flags_ok = True
    if isinstance(target, ast.Call):
        fn_name = getattr(target.func, "attr", None) or getattr(target.func, "id", "") or ""
        if fn_name == "compile" and target.args:
            flags_expr = (
                target.args[1] if len(target.args) >= 2
                else next((kw.value for kw in target.keywords if kw.arg == "flags"), None)
            )
            flags_val, flags_ok = eval_re_flags(flags_expr)
            target = target.args[0]
    val = ast_to_value(target, {}, active_constants)
    if isinstance(val, str) and val and not val.startswith("$"):
        return val, flags_val, flags_ok
    return None, 0, flags_ok


def _extract_bool_patterns_strict(
    node: ast.BoolOp, state: AstParseState, filepath: Path | None
) -> tuple[list[RoutePattern] | None, bool]:
    children = [extract_patterns_strict(state, value, filepath) for value in node.values]
    any_unknown_flags = any(u for _, u in children)
    if isinstance(node.op, ast.Or):
        valid_lists = [r for r, _ in children if r is not None]
        if not valid_lists and children:
            return None, any_unknown_flags
        return list(dict.fromkeys(route for child in valid_lists for route in child)), any_unknown_flags
    by_source: dict[str, list[RoutePattern]] = {}
    for child_routes, _ in children:
        if child_routes is None:
            return None, any_unknown_flags
        for source in ("callback", "message"):
            incoming = [r for r in child_routes if (r.kind == "callback") == (source == "callback")]
            if not incoming:
                continue
            if source not in by_source:
                by_source[source] = incoming
                continue
            matched = [
                route for left in by_source[source] for right in incoming
                if (route := intersect_routes(left, right)) is not None
            ]
            if not matched:
                return None, any_unknown_flags
            by_source[source] = matched
    return list(dict.fromkeys(r for routes in by_source.values() for r in routes)), any_unknown_flags


def _extract_re_call_patterns(
    node: ast.Call, constants: dict[str, Any]
) -> tuple[list[RoutePattern], bool] | None:
    if not (
        isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "re"
        and node.func.attr in ("match", "fullmatch", "search")
        and len(node.args) >= 2
    ):
        return None
    re_source = classify_operand_source(node.args[1])
    if re_source is None:
        return [], False
    pat, pat_flags, pat_flags_ok = unwrap_regex_pattern_and_flags(node.args[0], constants)
    call_flags_expr = node.args[2] if len(node.args) >= 3 else next((kw.value for kw in node.keywords if kw.arg == "flags"), None)
    call_flags, call_flags_ok = eval_re_flags(call_flags_expr)
    rflags = pat_flags | call_flags
    flags_ok = pat_flags_ok and call_flags_ok
    from_start, full_match = node.func.attr == "match", node.func.attr == "fullmatch"
    if not pat:
        return [], False
    if re_source != "callback" and pat.startswith(("^/", "/")):
        kind = "command"
    elif re_source == "callback":
        kind = "callback"
    else:
        kind = "text"
    return [RoutePattern(kind, pat, "regex", regex_flags=rflags, match_from_start=from_start, match_full=full_match)], not flags_ok  # type: ignore[arg-type]


def extract_patterns_strict(
    state: AstParseState, node: ast.AST, filepath: Path | None
) -> tuple[list[RoutePattern] | None, bool]:
    if isinstance(node, ast.BoolOp):
        return _extract_bool_patterns_strict(node, state, filepath)
    constants = get_constants_for_file(state, filepath)
    if isinstance(node, ast.Compare):
        return extract_comparison_patterns(node, constants), False
    if isinstance(node, ast.Call):
        re_res = _extract_re_call_patterns(node, constants)
        if re_res is not None:
            return re_res
        return extract_prefix_patterns(node, constants), False
    return [], False


def _extract_match_case_pairs(case: Any, active_constants: dict[str, Any]) -> list[tuple[str, bool]]:
    guard = getattr(case, "guard", None)
    if guard is not None:
        guard_val = ast_to_value(guard, {}, active_constants)
        if guard_val is not None and not (isinstance(guard_val, str) and guard_val.startswith("$")) and not guard_val:
            return []
    pattern = case.pattern
    patterns = pattern.patterns if hasattr(ast, "MatchOr") and isinstance(pattern, ast.MatchOr) else [pattern]
    route_pairs: list[tuple[str, bool]] = []
    for p in patterns:
        if hasattr(ast, "MatchValue") and isinstance(p, ast.MatchValue):
            val = ast_to_value(p.value, {}, active_constants)
            is_lit = isinstance(p.value, ast.Constant) and isinstance(p.value.value, str)
            if val and (not str(val).startswith("$") or is_lit):
                route_pairs.append((str(val), is_lit))
    return route_pairs


def _build_match_node_spec(
    kind: str, route_val: str, subject_norm: Any, guards: list[RoutePattern]
) -> tuple[str, str, str, str, list[str], list[RoutePattern]] | None:
    if kind == "callback":
        cand_route = RoutePattern("callback", route_val, "exact", subject_norm)
        effective_routes = [n for g in guards if (n := intersect_routes(cand_route, g)) is not None] if guards else [cand_route]
        if not effective_routes:
            return None
        eff_val = effective_routes[0].label
        return f"cb:{eff_val}", eff_val, "callback", eff_val, [], effective_routes
    if route_val.startswith("/"):
        c_clean = route_val.lstrip("/")
        if not c_clean:
            return None
        return f"cmd:/{c_clean}", f"/{c_clean}", "command", f"/{c_clean}", [], [RoutePattern("command", f"/{c_clean}", "exact", subject_norm)]
    return f"txt:{route_val}", route_val, "text", route_val, [route_val], [RoutePattern("text", route_val, "exact", subject_norm)]


def inspect_match_route(
    state: AstParseState,
    dispatch_parser: DispatchParser,
    add_node_fn: Callable[..., None],
    match_node: Any,
    filepath: Path,
    guards: list[RoutePattern],
    *,
    state_scope: str | None = None,
    handler_id: str | None = None,
) -> None:
    """Извлекает переходы из Python 3.10+ `match ... case`."""
    subject = getattr(match_node, "subject", None)
    kind = classify_operand_source(subject) if subject is not None else None
    if kind is None:
        sub_name = getattr(subject, "id", "") or getattr(subject, "attr", "")
        if sub_name not in ("data", "call_data", "callback_data"):
            return
        kind = "callback"

    subject_norm = extract_normalization(subject) if subject is not None else ()
    active_constants = get_constants_for_file(state, filepath)
    for case in getattr(match_node, "cases", []):
        route_pairs = _extract_match_case_pairs(case, active_constants)
        if not route_pairs:
            continue
        dispatch = dispatch_parser.find_message_dispatch(case.body, filepath)
        for route_val, _is_lit in route_pairs:
            spec = _build_match_node_spec(kind, route_val, subject_norm, guards)
            if spec is None:
                continue
            node_id, title, trigger_type, trigger_pattern, aliases, effective_routes = spec
            add_node_fn(
                node_id=node_id, title=title, text_template=dispatch.text or f"Экран {route_val}",
                source_file=filepath, lineno=getattr(case.pattern, "lineno", 0),
                trigger_type=trigger_type, trigger_pattern=trigger_pattern,
                kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb, aliases=aliases,
                routes=effective_routes, state_scope=state_scope, handler_id=handler_id,
                is_toast_only=dispatch.is_toast_only,
            )


def _node_identity_from_primary(primary: RoutePattern) -> tuple[str, str, str]:
    canonical_key = primary.label if (primary.kind != "command" or primary.match == "regex") else primary.value
    if primary.kind == "command":
        node_id = f"cmd:{canonical_key}" if primary.match == "regex" else f"cmd:/{primary.value.lstrip('/')}"
        return canonical_key, node_id, "command"
    if primary.kind == "text":
        return canonical_key, f"txt:{canonical_key}", ("text" if primary.match == "exact" else "text_pattern")
    return canonical_key, f"cb:{canonical_key}", "callback"


def inspect_if_route(
    state: AstParseState,
    dispatch_parser: DispatchParser,
    add_node_fn: Callable[..., None],
    if_node: ast.If,
    filepath: Path,
    guards: list[RoutePattern],
    *,
    state_scope: str | None = None,
    handler_id: str | None = None,
) -> None:
    """Извлекает переходы из условных веток `if call.data == ...` / `if msg.text == ...`."""
    routes_strict, has_unknown_flags = extract_patterns_strict(state, if_node.test, filepath)
    if routes_strict is None:
        return
    routes = routes_strict
    if guards:
        routes = list(dict.fromkeys(
            narrowed
            for route in routes
            for narrowed in ([intersect_routes(route, guard) for guard in guards] if route.kind == "callback" else [route])
            if narrowed is not None
        ))
    if not routes:
        return

    dispatch = dispatch_parser.find_message_dispatch(if_node.body, filepath)
    primary = next(
        (r for r in routes if r.kind == "command"),
        next((r for r in routes if r.value in {"start", "menu", "exit", "quit"}), routes[0]),
    )
    if primary.kind == "command" and not primary.value.lstrip("/"):
        return
    canonical_key, node_id, trigger_type = _node_identity_from_primary(primary)
    display_aliases = list(dict.fromkeys((r.value if r.kind == "command" else r.label) for r in routes if r != primary))
    display_aliases = [alias for alias in display_aliases if alias != canonical_key]
    aliases = [*display_aliases, canonical_key] if trigger_type == "text" else list(display_aliases)
    title = f"{canonical_key} ({', '.join(display_aliases[:2])})" if display_aliases else canonical_key

    add_node_fn(
        node_id=node_id, title=title, text_template=dispatch.text or f"Экран {canonical_key}",
        source_file=filepath, lineno=if_node.lineno, trigger_type=trigger_type,
        trigger_pattern=canonical_key, kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb, aliases=aliases,
        callback_aliases=[r.label for r in routes if r.kind == "callback" and r != primary],
        routes=routes, has_partial_filter=has_unknown_flags, state_scope=state_scope, handler_id=handler_id,
        is_toast_only=dispatch.is_toast_only,
    )
