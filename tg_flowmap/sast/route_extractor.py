from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from tg_flowmap.core.routes import RoutePattern, intersect_routes, legacy_pattern
from tg_flowmap.sast.decorator_filters import (
    _iter_eval_strings,
    classify_operand_source,
    extract_callback_decorator_specs_ast,
    extract_command_decorator_patterns_ast,
    extract_comparison_patterns,
    extract_normalization,
    extract_prefix_patterns,
)
from tg_flowmap.sast.dispatch_parser import DispatchParser
from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.parse_state import (
    AstParseState,
    get_callback_fields_for_file,
    get_callback_prefixes_for_file,
    get_constants_for_file,
    resolve_handler_function,
)


def _is_debug_guard_if(test: ast.AST, active_constants: dict[str, Any]) -> bool:
    if isinstance(test, ast.Name):
        low = test.id.lower()
        if low in ("debug", "is_debug") or low.endswith("_debug"):
            return True
        return active_constants.get(test.id) is False
    if isinstance(test, ast.Attribute):
        low = test.attr.lower()
        return low in ("debug", "is_debug") or low.endswith("_debug")
    return False


def _attr_chain(node: ast.AST) -> list[str]:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr.lower())
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id.lower())
    parts.reverse()
    return parts


def _collect_block_bindings(stmts: list[ast.stmt]) -> dict[str, ast.AST]:
    bindings: dict[str, ast.AST] = {}

    def _visit_stmts(body: list[ast.stmt]) -> None:
        for stmt in body:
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
            elif isinstance(stmt, ast.If):
                _visit_stmts(stmt.body)
                _visit_stmts(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                _visit_stmts(stmt.body)
                for handler in stmt.handlers:
                    _visit_stmts(handler.body)
                _visit_stmts(stmt.orelse)
                _visit_stmts(stmt.finalbody)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _visit_stmts(stmt.body)

    _visit_stmts(stmts)
    return bindings


_PTB_NON_NAV_HANDLERS = {
    "TypeHandler",
    "InlineQueryHandler",
    "ChosenInlineResultHandler",
    "PreCheckoutQueryHandler",
    "ShippingQueryHandler",
    "PollHandler",
    "PollAnswerHandler",
    "ChatMemberHandler",
    "ChatJoinRequestHandler",
}

_PTB_NON_NAV_FILTER_PARTS = {
    "text",
    "command",
    "photo",
    "document",
    "video",
    "voice",
    "audio",
    "sticker",
    "location",
    "contact",
    "animation",
    "caption",
    "forwarded",
    "reply",
    "status_update",
    "entity",
    "chat_type",
    "user",
    "chat",
    "game",
    "invoice",
    "successful_payment",
    "video_note",
    "dice",
    "poll",
    "venue",
    "story",
}


def _expr_mentions_state(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value.lower() == "state":
            return True
        if isinstance(sub, ast.Name) and "state" in sub.id.lower():
            return True
        if isinstance(sub, ast.Attribute) and "state" in sub.attr.lower():
            return True
    return False


def _state_scope_from_eq(expr: ast.AST, target_op: type[ast.cmpop]) -> Optional[str]:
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


def _extract_fn_state_scope(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> Optional[str]:
    scopes: list[str] = []
    for dec in func_node.decorator_list:
        args = dec.args if isinstance(dec, ast.Call) else ()
        keywords = dec.keywords if isinstance(dec, ast.Call) else ()
        for arg in args:
            if isinstance(arg, ast.Call):
                cname = getattr(arg.func, "attr", None) or getattr(arg.func, "id", "") or ""
                if cname == "StateFilter" and arg.args:
                    vals = [
                        ast.unparse(a)
                        for a in arg.args
                        if not (isinstance(a, ast.Constant) and a.value in ("*", None))
                        and getattr(a, "id", "") != "any_state"
                    ]
                    if vals:
                        scopes.append("|".join(vals))
            if isinstance(arg, ast.Lambda):
                matched = _state_scope_from_eq(arg.body, ast.Eq)
                if matched:
                    scopes.append(matched)
        for kw in keywords:
            if kw.arg == "state":
                if not (isinstance(kw.value, ast.Constant) and kw.value.value in ("*", None)):
                    scopes.append(ast.unparse(kw.value))
            elif kw.arg == "func" and isinstance(kw.value, ast.Lambda):
                matched = _state_scope_from_eq(kw.value.body, ast.Eq)
                if matched:
                    scopes.append(matched)
    if scopes:
        return "|".join(dict.fromkeys(scopes))
    for stmt in func_node.body[:6]:
        if isinstance(stmt, ast.If) and stmt.body and all(isinstance(s, ast.Return) for s in stmt.body):
            matched = _state_scope_from_eq(stmt.test, ast.NotEq)
            if matched:
                return matched
    return None


_AI_MEDIA_FILTER_ATTRS = {
    "document",
    "photo",
    "video",
    "voice",
    "audio",
    "sticker",
    "location",
    "contact",
    "animation",
    "video_note",
    "dice",
    "poll",
    "venue",
    "story",
}


def _is_non_nav_aiogram_filter(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "as_":
        return _is_non_nav_aiogram_filter(expr.func.value)
    if isinstance(expr, (ast.BoolOp, ast.BinOp)):
        items = expr.values if isinstance(expr, ast.BoolOp) else [expr.left, expr.right]
        return any(_is_non_nav_aiogram_filter(item) for item in items)
    if isinstance(expr, ast.Attribute):
        chain = [p.lower() for p in _attr_chain(expr)]
        return len(chain) >= 2 and chain[0] == "f" and any(part in _AI_MEDIA_FILTER_ATTRS for part in chain[1:])
    return False


def _ptb_filter_has_all(expr: Optional[ast.AST]) -> bool:
    if expr is None:
        return False
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Attribute):
            chain = [p.lower() for p in _attr_chain(sub)]
            if len(chain) == 2 and chain[0] == "filters" and chain[1] == "all":
                return True
    return False


def _is_non_nav_ptb_filter(expr: Optional[ast.AST]) -> bool:
    if expr is None or _ptb_filter_has_all(expr):
        return False
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Invert):
        return _is_non_nav_ptb_filter(expr.operand)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        if isinstance(expr.op, ast.BitAnd):
            return _is_non_nav_ptb_filter(expr.left) or _is_non_nav_ptb_filter(expr.right)
        return _is_non_nav_ptb_filter(expr.left) and _is_non_nav_ptb_filter(expr.right)
    if isinstance(expr, ast.Attribute):
        chain = [p.lower() for p in _attr_chain(expr)]
        if not chain:
            return False
        if len(chain) == 2 and chain[0] == "filters" and chain[1] == "all":
            return False
        if chain[0] in ("filters",):
            return any(part in _PTB_NON_NAV_FILTER_PARTS for part in chain[1:])
        return False
    if isinstance(expr, ast.Call):
        cname = getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or ""
        if cname.endswith("Filter") or cname.startswith("Filter"):
            return True
        if isinstance(expr.func, ast.Attribute):
            chain = [p.lower() for p in _attr_chain(expr.func)]
            if chain and chain[0] == "filters" and chain[-1] in ("regex", "text"):
                return True
    return False


class RouteExtractor:
    """Inspects if-routes, match-routes, decorated handlers, `.register()`, and python-telegram-bot."""

    def __init__(
        self,
        state: AstParseState,
        dispatch_parser: DispatchParser,
        add_node_fn: Callable[..., None],
    ) -> None:
        self.state = state
        self.dispatch_parser = dispatch_parser
        self._add_node = add_node_fn

    def extract_handlers(self, tree: ast.AST, filepath: Path) -> None:
        """Finds procedural, decorated, and programmatic routes with their enclosing constraints."""
        self.state.current_filepath = filepath
        body_stmts = list(getattr(tree, "body", ()))
        assign_counts: dict[str, int] = {}
        for stmt in body_stmts:
            if isinstance(stmt, ast.Assign):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        assign_counts[tgt.id] = assign_counts.get(tgt.id, 0) + 1
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                assign_counts[stmt.target.id] = assign_counts.get(stmt.target.id, 0) + 1
        all_mod = _collect_block_bindings(body_stmts)
        mod_bindings = {k: v for k, v in all_mod.items() if assign_counts.get(k, 0) <= 1}
        self._walk_ast(
            tree,
            filepath,
            guards=[],
            scope_bindings=mod_bindings,
            in_debug_guard=False,
        )

    @staticmethod
    def _apply_stmt_binding(stmt: ast.stmt, bindings: dict[str, ast.AST]) -> None:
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

    def _walk_stmt_seq(
        self,
        stmts: list[ast.stmt],
        filepath: Path,
        guards: list[RoutePattern],
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
        owner_class: Optional[str] = None,
    ) -> dict[str, ast.AST]:
        cur_bindings = dict(scope_bindings)
        for stmt in stmts:
            self._apply_stmt_binding(stmt, cur_bindings)
            self._walk_ast(
                stmt,
                filepath,
                guards,
                cur_bindings,
                in_debug_guard,
                state_scope=state_scope,
                handler_id=handler_id,
                owner_class=owner_class,
            )
        return cur_bindings

    def _walk_ast(
        self,
        node: ast.AST,
        filepath: Path,
        guards: list[RoutePattern],
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
        owner_class: Optional[str] = None,
    ) -> None:
        active_constants = get_constants_for_file(self.state, filepath)

        if isinstance(node, ast.Module):
            self._walk_stmt_seq(
                list(node.body),
                filepath,
                guards,
                scope_bindings,
                in_debug_guard,
                state_scope=state_scope,
                handler_id=handler_id,
                owner_class=owner_class,
            )
            return

        if isinstance(node, ast.ClassDef):
            cls_bindings = dict(scope_bindings)
            self._walk_stmt_seq(
                list(node.body),
                filepath,
                guards,
                cls_bindings,
                in_debug_guard,
                state_scope=state_scope,
                handler_id=handler_id,
                owner_class=node.name,
            )
            return

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_state_scope = _extract_fn_state_scope(node) or state_scope
            fn_handler_id = f"{filepath}:{node.lineno}"
            self.inspect_decorated_handler(
                node,
                filepath,
                in_debug_guard=in_debug_guard,
                state_scope=fn_state_scope,
                handler_id=fn_handler_id,
            )
            decorators = [d for d in node.decorator_list if self._decorator_kind(d) == "callback"]
            next_guards: list[RoutePattern] = []
            if decorators:
                prefixes = get_callback_prefixes_for_file(self.state, filepath)
                fields = get_callback_fields_for_file(self.state, filepath)
                spec_groups = [
                    extract_callback_decorator_specs_ast(
                        d, active_constants, prefixes, callback_fields=fields, allow_fallback=False
                    )
                    for d in decorators
                ]
                if all(spec_groups):
                    next_guards = [spec.route for group in spec_groups for spec in group]
            fn_bindings = dict(scope_bindings)
            self._walk_stmt_seq(
                list(node.body),
                filepath,
                next_guards,
                fn_bindings,
                in_debug_guard,
                state_scope=fn_state_scope,
                handler_id=fn_handler_id,
                owner_class=owner_class,
            )
            return

        if isinstance(node, ast.If):
            self._inspect_if_route(node, filepath, guards, state_scope=state_scope, handler_id=handler_id)
            self._walk_ast(node.test, filepath, guards, scope_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            body_debug = in_debug_guard or _is_debug_guard_if(node.test, active_constants)
            outer_strict, _ = self._extract_patterns_strict(node.test, filepath)
            body_impossible = outer_strict is None
            cb_outer = [r for r in (outer_strict or []) if r.kind == "callback"]
            if body_impossible:
                body_guards = guards
            elif cb_outer:
                body_guards = (
                    list(dict.fromkeys(
                        n for o in cb_outer for g in guards
                        if (n := intersect_routes(o, g)) is not None
                    ))
                    if guards
                    else cb_outer
                )
                if guards and not body_guards:
                    body_impossible = True
            else:
                body_guards = guards

            before_bindings = dict(scope_bindings)
            b1: dict[str, ast.AST] = (
                dict(scope_bindings)
                if body_impossible
                else self._walk_stmt_seq(
                    node.body,
                    filepath,
                    body_guards,
                    scope_bindings,
                    body_debug,
                    state_scope=state_scope,
                    handler_id=handler_id,
                    owner_class=owner_class,
                )
            )
            b2 = self._walk_stmt_seq(
                node.orelse,
                filepath,
                guards,
                scope_bindings,
                in_debug_guard,
                state_scope=state_scope,
                handler_id=handler_id,
                owner_class=owner_class,
            )
            all_keys = set(b1.keys()) | set(b2.keys())
            for bk in all_keys:
                prev_b = before_bindings.get(bk)
                v1 = b1.get(bk)
                v2 = b2.get(bk)
                changed1 = v1 is not None and v1 is not prev_b
                changed2 = v2 is not None and v2 is not prev_b
                if changed1 and changed2:
                    merged_elts: list[ast.expr] = []
                    base_elts: list[ast.expr] = list(prev_b.elts) if isinstance(prev_b, (ast.List, ast.Tuple)) else []
                    for src_v in (v1, v2):
                        if isinstance(src_v, (ast.List, ast.Tuple)):
                            cand_elts = list(src_v.elts)
                            if base_elts and len(cand_elts) >= len(base_elts) and cand_elts[: len(base_elts)] == base_elts:
                                cand_elts = cand_elts[len(base_elts) :]
                            for elt in cand_elts:
                                if elt not in merged_elts:
                                    merged_elts.append(elt)
                        elif isinstance(src_v, ast.expr) and src_v not in merged_elts:
                            merged_elts.append(src_v)
                    combined_list = ast.List(elts=[*base_elts, *merged_elts], ctx=ast.Load())
                    setattr(combined_list, "_tg_conditional", True)
                    scope_bindings[bk] = combined_list
                elif changed1 and v1 is not None:
                    scope_bindings[bk] = v1
                elif changed2 and v2 is not None:
                    scope_bindings[bk] = v2
            return

        if isinstance(node, ast.Try):
            cur = self._walk_stmt_seq(node.body, filepath, guards, scope_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            for h in node.handlers:
                self._walk_stmt_seq(h.body, filepath, guards, cur, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            self._walk_stmt_seq(node.orelse, filepath, guards, cur, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            self._walk_stmt_seq(node.finalbody, filepath, guards, cur, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            scope_bindings.update(cur)
            return

        if isinstance(node, (ast.With, ast.AsyncWith)):
            w_b = self._walk_stmt_seq(list(node.body), filepath, guards, scope_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            scope_bindings.update(w_b)
            return

        if isinstance(node, (ast.For, ast.AsyncFor)):
            self._walk_ast(node.iter, filepath, guards, scope_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            iter_expr: ast.AST = node.iter
            if isinstance(iter_expr, ast.Name) and iter_expr.id in scope_bindings:
                iter_expr = scope_bindings[iter_expr.id]
            has_reg_call = any(
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in ("register", "register_message_handler", "register_callback_query_handler", "add_handler", "add_handlers")
                for stmt in node.body
                for sub in ast.walk(stmt)
            )
            elts = iter_expr.elts if isinstance(iter_expr, (ast.List, ast.Tuple, ast.Set)) else None
            if has_reg_call and elts is not None and 0 < len(elts) <= 64:
                for elt in elts:
                    step_bindings = dict(scope_bindings)
                    if isinstance(node.target, ast.Name):
                        step_bindings[node.target.id] = elt
                    elif (
                        isinstance(node.target, (ast.Tuple, ast.List))
                        and isinstance(elt, (ast.Tuple, ast.List))
                        and len(node.target.elts) == len(elt.elts)
                    ):
                        for t_elt, v_elt in zip(node.target.elts, elt.elts):
                            if isinstance(t_elt, ast.Name):
                                step_bindings[t_elt.id] = v_elt
                    for stmt in node.body:
                        self._walk_ast(stmt, filepath, guards, step_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            else:
                next_bindings = dict(scope_bindings)
                if isinstance(node.target, ast.Name):
                    next_bindings[node.target.id] = iter_expr
                for stmt in node.body:
                    self._walk_ast(stmt, filepath, guards, next_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            for stmt in node.orelse:
                self._walk_ast(stmt, filepath, guards, scope_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)
            return

        if isinstance(node, ast.Match):
            self._inspect_match_route(node, filepath, guards, state_scope=state_scope, handler_id=handler_id)
        elif isinstance(node, ast.Call):
            self._inspect_programmatic_call(node, filepath, scope_bindings, in_debug_guard, owner_class=owner_class)

        for child in ast.iter_child_nodes(node):
            self._walk_ast(child, filepath, guards, scope_bindings, in_debug_guard, state_scope=state_scope, handler_id=handler_id, owner_class=owner_class)

    def _inspect_match_route(
        self,
        match_node: Any,
        filepath: Path,
        guards: list[RoutePattern],
        *,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
    ) -> None:
        """Handles Python 3.10+ match ... case statements."""
        subject = getattr(match_node, "subject", None)
        kind = classify_operand_source(subject) if subject is not None else None
        if kind is None:
            sub_name = getattr(subject, "id", "") or getattr(subject, "attr", "")
            if sub_name in ("data", "call_data", "callback_data"):
                kind = "callback"
            else:
                return

        subject_norm = extract_normalization(subject) if subject is not None else ()
        active_constants = get_constants_for_file(self.state, filepath)
        for case in getattr(match_node, "cases", []):
            guard = getattr(case, "guard", None)
            if guard is not None:
                guard_val = _ast_to_value(guard, {}, active_constants)
                if guard_val is not None and not (isinstance(guard_val, str) and guard_val.startswith("$")) and not guard_val:
                    continue
            pattern = case.pattern
            patterns = pattern.patterns if hasattr(ast, "MatchOr") and isinstance(pattern, ast.MatchOr) else [pattern]
            route_pairs: list[tuple[str, bool]] = []
            for p in patterns:
                if hasattr(ast, "MatchValue") and isinstance(p, ast.MatchValue):
                    val = _ast_to_value(p.value, {}, active_constants)
                    is_lit = isinstance(p.value, ast.Constant) and isinstance(p.value.value, str)
                    if val and (not str(val).startswith("$") or is_lit):
                        route_pairs.append((str(val), is_lit))
            if not route_pairs:
                continue
            text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(case.body, filepath)
            for route_val, _is_lit in route_pairs:
                if kind == "callback":
                    cand_route = RoutePattern("callback", route_val, "exact", subject_norm)
                    effective_routes = [cand_route]
                    if guards:
                        narrowed = [
                            n for g in guards
                            if (n := intersect_routes(cand_route, g)) is not None
                        ]
                        if not narrowed:
                            continue
                        effective_routes = narrowed
                    primary = effective_routes[0]
                    eff_val = primary.label
                    node_id = f"cb:{eff_val}"
                    title = eff_val
                    trigger_type = "callback"
                    trigger_pattern = eff_val
                    aliases: List[str] = []
                elif route_val.startswith("/"):
                    c_clean = route_val.lstrip("/")
                    if not c_clean:
                        continue
                    effective_routes = [RoutePattern("command", f"/{c_clean}", "exact", subject_norm)]
                    node_id = f"cmd:/{c_clean}"
                    title = f"/{c_clean}"
                    trigger_type = "command"
                    trigger_pattern = f"/{c_clean}"
                    aliases = []
                else:
                    effective_routes = [RoutePattern("text", route_val, "exact", subject_norm)]
                    node_id = f"txt:{route_val}"
                    title = route_val
                    trigger_type = "text"
                    trigger_pattern = route_val
                    aliases = [route_val]
                self._add_node(
                    node_id=node_id,
                    title=title,
                    text_template=text_template or f"Экран {route_val}",
                    source_file=filepath,
                    lineno=getattr(case.pattern, "lineno", 0),
                    trigger_type=trigger_type,
                    trigger_pattern=trigger_pattern,
                    kb_ref=kb_ref,
                    inline_kb=inline_kb,
                    aliases=aliases,
                    routes=effective_routes,
                    state_scope=state_scope,
                    handler_id=handler_id,
                )

    def _inspect_if_route(
        self,
        if_node: ast.If,
        filepath: Path,
        guards: list[RoutePattern],
        *,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
    ) -> None:
        routes_strict, has_unknown_flags = self._extract_patterns_strict(if_node.test, filepath)
        if routes_strict is None:
            return
        routes = routes_strict
        if guards:
            routes = list(dict.fromkeys(
                narrowed
                for route in routes
                for narrowed in (
                    [intersect_routes(route, guard) for guard in guards]
                    if route.kind == "callback" else [route]
                )
                if narrowed is not None
            ))
        if not routes:
            return

        text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(if_node.body, filepath)
        primary = next(
            (route for route in routes if route.kind == "command"),
            next((route for route in routes if route.value in {"start", "menu", "exit", "quit"}), routes[0]),
        )
        if primary.kind == "command" and not primary.value.lstrip("/"):
            return
        canonical_key = (
            primary.label
            if (primary.kind != "command" or primary.match == "regex")
            else primary.value
        )
        if primary.kind == "command":
            if primary.match == "regex":
                node_id = f"cmd:{canonical_key}"
            else:
                node_id = f"cmd:/{primary.value.lstrip('/')}"
            trigger_type = "command"
        elif primary.kind == "text":
            node_id = f"txt:{canonical_key}"
            trigger_type = "text" if primary.match == "exact" else "text_pattern"
        else:
            node_id = f"cb:{canonical_key}"
            trigger_type = "callback"

        display_aliases = list(dict.fromkeys(
            (route.value if route.kind == "command" else route.label) for route in routes if route != primary
        ))
        display_aliases = [alias for alias in display_aliases if alias != canonical_key]
        aliases = display_aliases.copy()
        if trigger_type == "text":
            aliases.append(canonical_key)
        title = f"{canonical_key} ({', '.join(display_aliases[:2])})" if display_aliases else canonical_key

        self._add_node(
            node_id=node_id,
            title=title,
            text_template=text_template or f"Экран {canonical_key}",
            source_file=filepath,
            lineno=if_node.lineno,
            trigger_type=trigger_type,
            trigger_pattern=canonical_key,
            kb_ref=kb_ref,
            inline_kb=inline_kb,
            aliases=aliases,
            callback_aliases=[r.label for r in routes if r.kind == "callback" and r != primary],
            routes=routes,
            has_partial_filter=has_unknown_flags,
            state_scope=state_scope,
            handler_id=handler_id,
        )

    def _extract_route_conditions(
        self, test_node: ast.AST, filepath: Optional[Path] = None,
    ) -> List[Tuple[str, str]]:
        return [(route.value if route.kind == "command" else route.label, "callback" if route.kind == "callback" else "command")
                for route in self._extract_patterns(test_node, filepath)]

    def _extract_patterns_strict(self, node: ast.AST, filepath: Path | None) -> tuple[Optional[list[RoutePattern]], bool]:
        from tg_flowmap.sast.decorator_filters import _eval_re_flags

        if isinstance(node, ast.BoolOp):
            children = [self._extract_patterns_strict(value, filepath) for value in node.values]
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

        constants = get_constants_for_file(self.state, filepath)
        if isinstance(node, ast.Compare):
            return extract_comparison_patterns(node, constants), False
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "re"
                and node.func.attr in ("match", "fullmatch", "search")
                and len(node.args) >= 2
            ):
                re_source = classify_operand_source(node.args[1])
                if re_source is not None:
                    pat, pat_flags, pat_flags_ok = self._unwrap_regex_pattern_and_flags(node.args[0], constants)
                    call_flags_expr = node.args[2] if len(node.args) >= 3 else self._kw_arg(node, "flags")
                    call_flags, call_flags_ok = _eval_re_flags(call_flags_expr)
                    rflags = pat_flags | call_flags
                    flags_ok = pat_flags_ok and call_flags_ok
                    from_start = node.func.attr == "match"
                    full_match = node.func.attr == "fullmatch"
                    if pat:
                        if re_source != "callback" and (pat.startswith("^/") or pat.startswith("/")):
                            return [
                                RoutePattern("command", pat, "regex", regex_flags=rflags, match_from_start=from_start, match_full=full_match)
                            ], not flags_ok
                        if re_source == "callback":
                            return [
                                RoutePattern("callback", pat, "regex", regex_flags=rflags, match_from_start=from_start, match_full=full_match)
                            ], not flags_ok
                        return [
                            RoutePattern("text", pat, "regex", regex_flags=rflags, match_from_start=from_start, match_full=full_match)
                        ], not flags_ok
            return extract_prefix_patterns(node, constants), False
        return [], False

    def _extract_patterns(self, node: ast.AST, filepath: Path | None) -> list[RoutePattern]:
        routes, _ = self._extract_patterns_strict(node, filepath)
        return routes or []

    @staticmethod
    def _decorator_kind(dec: ast.AST) -> str:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = (getattr(target, "attr", None) or getattr(target, "id", "") or "").lower()
        if "callback" in name:
            return "callback"
        if "message" in name or "command" in name:
            return "message"
        return ""

    def _emit_message_spec(
        self,
        *,
        cmd_spec: Any,
        func_name: str,
        text_template: str,
        kb_ref: Optional[str],
        inline_kb: Any,
        source_file: Path,
        lineno: int,
        in_debug_guard: bool,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
    ) -> bool:
        pat, msg_kind, route_obj = cmd_spec.pattern, cmd_spec.kind, cmd_spec.route
        has_partial = bool(getattr(cmd_spec, "has_unknown_alternative", False))
        if msg_kind == "command":
            aliases: List[str] = []
            if pat.startswith("re:"):
                node_id = f"cmd:{pat}"
                title = pat
                trigger_type = "command"
                trigger_pattern = pat
                fallback_title = f"Command {pat}"
            else:
                c_clean = pat.lstrip("/")
                if not c_clean:
                    return False
                if in_debug_guard:
                    self.state.debug_commands.add(c_clean)
                    return True
                node_id = f"cmd:/{c_clean}"
                title = f"/{c_clean}"
                trigger_type = "command"
                trigger_pattern = f"/{c_clean}"
                fallback_title = f"Command /{c_clean}"
        elif msg_kind == "text_pattern":
            node_id = f"txt:{pat}"
            title = pat
            trigger_type = "text_pattern"
            trigger_pattern = pat
            aliases = []
            fallback_title = f"Handler {func_name}"
        else:
            node_id = f"txt:{pat}"
            title = pat
            trigger_type = "text"
            trigger_pattern = pat
            aliases = [pat]
            fallback_title = f"Handler {func_name}"
        self._add_node(
            node_id=node_id,
            title=title,
            text_template=text_template or fallback_title,
            source_file=source_file,
            lineno=lineno,
            trigger_type=trigger_type,
            trigger_pattern=trigger_pattern,
            kb_ref=kb_ref,
            inline_kb=inline_kb,
            aliases=aliases,
            routes=[route_obj],
            has_partial_filter=has_partial,
            state_scope=state_scope,
            handler_id=handler_id,
        )
        return True

    def _is_cli_decorator(
        self,
        dec: ast.AST,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
    ) -> bool:
        target = dec.func if isinstance(dec, ast.Call) else dec
        imports = self.state.file_imports.get(str(filepath), {})
        if isinstance(target, ast.Name):
            imported = imports.get(target.id, "")
            return imported.split(".", 1)[0] in ("typer", "click")
        if not isinstance(target, ast.Attribute):
            return False
        attr_low = target.attr.lower()
        if attr_low not in ("command", "group", "callback", "option", "argument"):
            return False

        chain = _attr_chain(target.value)
        recv_root = chain[0] if chain else ""
        if recv_root in ("typer", "click"):
            return True
        if recv_root in self.state.module_cli_receivers.get(str(filepath), set()):
            return True
        if imports.get(recv_root, "").split(".", 1)[0] in ("typer", "click"):
            return True
        for defaults in (func_node.args.defaults, func_node.args.kw_defaults):
            for d in defaults:
                if d is None:
                    continue
                for sub in ast.walk(d):
                    if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id in ("typer", "click"):
                        return True
        if attr_low in ("command", "group"):
            has_cli_import = any(v.split(".", 1)[0] in ("typer", "click") for v in imports.values())
            if has_cli_import and recv_root not in ("bot", "dp", "dispatcher", "router"):
                return True
        return False

    def inspect_decorated_handler(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
        *,
        in_debug_guard: bool = False,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
    ) -> None:
        """Handles aiogram / telebot decorators: `@dp.callback_query(...)` or `@dp.message(Command(...))`."""
        active_constants = get_constants_for_file(self.state, filepath)
        callback_prefixes = get_callback_prefixes_for_file(self.state, filepath)
        callback_fields = get_callback_fields_for_file(self.state, filepath)
        for dec in func_node.decorator_list:
            if self._is_cli_decorator(dec, func_node, filepath):
                continue
            dec_kind = self._decorator_kind(dec)

            if dec_kind == "callback":
                specs = extract_callback_decorator_specs_ast(
                    dec, active_constants, callback_prefixes=callback_prefixes, callback_fields=callback_fields
                )
                if not specs:
                    continue
                text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(func_node.body, filepath)
                for spec in specs:
                    self._add_node(
                        node_id=f"cb:{spec.pattern}",
                        title=spec.pattern,
                        text_template=text_template or f"Handler {func_node.name}",
                        source_file=filepath,
                        lineno=func_node.lineno,
                        trigger_type="callback",
                        trigger_pattern=spec.pattern,
                        kb_ref=kb_ref,
                        inline_kb=inline_kb,
                        callback_aliases=list(spec.extra_aliases),
                        routes=[spec.route, *(legacy_pattern("callback", alias) for alias in spec.extra_aliases)],
                        has_partial_filter=spec.has_unknown_alternative,
                        state_scope=state_scope,
                        handler_id=handler_id,
                    )
            elif dec_kind == "message":
                cmd_specs = extract_command_decorator_patterns_ast(dec, func_node.name, active_constants)
                if not cmd_specs:
                    continue
                text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(func_node.body, filepath)
                for cmd_spec in cmd_specs:
                    self._emit_message_spec(
                        cmd_spec=cmd_spec,
                        func_name=func_node.name,
                        text_template=text_template,
                        kb_ref=kb_ref,
                        inline_kb=inline_kb,
                        source_file=filepath,
                        lineno=func_node.lineno,
                        in_debug_guard=in_debug_guard,
                        state_scope=state_scope,
                        handler_id=handler_id,
                    )

    def _resolve_handler_dispatch(
        self,
        handler_expr: ast.AST,
        filepath: Path,
        default_name: str,
        owner_class: Optional[str] = None,
    ) -> tuple[str, Path, int, str, Optional[str], Any, bool]:
        resolved = resolve_handler_function(self.state, handler_expr, filepath, owner_class=owner_class)
        if resolved is not None:
            fn_node, fn_path = resolved
            text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(fn_node.body, fn_path)
            return fn_node.name, fn_path, fn_node.lineno, text_template, kb_ref, inline_kb, True
        fallback_name = getattr(handler_expr, "id", None) or getattr(handler_expr, "attr", None) or default_name
        return str(fallback_name), filepath, getattr(handler_expr, "lineno", 0), "", None, None, False

    def _inspect_programmatic_call(
        self,
        node: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        owner_class: Optional[str] = None,
    ) -> None:
        if not isinstance(node.func, ast.Attribute):
            return
        attr = node.func.attr
        site_key = (filepath, getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        if attr in ("register", "register_message_handler", "register_callback_query_handler"):
            if self._inspect_aiogram_register_call(node, filepath, in_debug_guard, owner_class=owner_class):
                self.state.parsed_registration_sites.add(site_key)
        elif attr in ("add_handler", "add_handlers"):
            if self._inspect_ptb_add_handler(node, filepath, scope_bindings, in_debug_guard, owner_class=owner_class):
                self.state.parsed_registration_sites.add(site_key)

    def _inspect_aiogram_register_call(
        self,
        node: ast.Call,
        filepath: Path,
        in_debug_guard: bool,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
        owner_class: Optional[str] = None,
    ) -> bool:
        assert isinstance(node.func, ast.Attribute)
        attr = node.func.attr
        recv_parts = _attr_chain(node.func.value)
        if attr == "register_callback_query_handler" or (
            attr == "register" and any("callback" in part for part in recv_parts)
        ):
            reg_kind = "callback"
        elif attr == "register_message_handler" or (
            attr == "register"
            and any(
                part in ("message", "command", "commands", "edited_message", "channel_post")
                for part in recv_parts
            )
        ):
            reg_kind = "message"
        else:
            return False

        handler_expr: Optional[ast.AST] = node.args[0] if node.args else None
        filter_args = list(node.args[1:]) if node.args else []
        filter_kws: list[ast.keyword] = []
        for kw in node.keywords:
            if kw.arg in ("callback", "handler") and handler_expr is None:
                handler_expr = kw.value
            else:
                filter_kws.append(kw)
        if handler_expr is None:
            return False

        fn_name, src_path, src_line, text_template, kb_ref, inline_kb, _ = self._resolve_handler_dispatch(
            handler_expr, filepath, "handler", owner_class=owner_class
        )
        lineno = src_line or getattr(node, "lineno", 0)
        syn_call = ast.Call(func=node.func, args=filter_args, keywords=filter_kws)
        active_constants = get_constants_for_file(self.state, filepath)

        if reg_kind == "callback":
            callback_prefixes = get_callback_prefixes_for_file(self.state, filepath)
            callback_fields = get_callback_fields_for_file(self.state, filepath)
            specs = extract_callback_decorator_specs_ast(
                syn_call,
                active_constants,
                callback_prefixes=callback_prefixes,
                callback_fields=callback_fields,
                allow_fallback=False,
            )
            if not specs:
                return False
            for spec in specs:
                self._add_node(
                    node_id=f"cb:{spec.pattern}",
                    title=spec.pattern,
                    text_template=text_template or f"Handler {fn_name}",
                    source_file=src_path,
                    lineno=lineno,
                    trigger_type="callback",
                    trigger_pattern=spec.pattern,
                    kb_ref=kb_ref,
                    inline_kb=inline_kb,
                    callback_aliases=list(spec.extra_aliases),
                    routes=[spec.route, *(legacy_pattern("callback", alias) for alias in spec.extra_aliases)],
                    has_partial_filter=spec.has_unknown_alternative,
                )
            return True

        cmd_specs = extract_command_decorator_patterns_ast(syn_call, fn_name, active_constants)
        if not cmd_specs:
            return bool(filter_args) and all(_is_non_nav_aiogram_filter(f) for f in filter_args)
        emitted = False
        for cmd_spec in cmd_specs:
            emitted = (
                self._emit_message_spec(
                    cmd_spec=cmd_spec,
                    func_name=fn_name,
                    text_template=text_template,
                    kb_ref=kb_ref,
                    inline_kb=inline_kb,
                    source_file=src_path,
                    lineno=lineno,
                    in_debug_guard=in_debug_guard,
                )
                or emitted
            )
        return emitted

    @staticmethod
    def _kw_arg(call: ast.Call, *names: str) -> Optional[ast.AST]:
        for kw in call.keywords:
            if kw.arg in names:
                return kw.value
        return None

    @staticmethod
    def _unwrap_regex_pattern(pat_expr: ast.AST, active_constants: dict[str, Any]) -> Optional[str]:
        pat, _, _ = RouteExtractor._unwrap_regex_pattern_and_flags(pat_expr, active_constants)
        return pat

    @staticmethod
    def _unwrap_regex_pattern_and_flags(pat_expr: ast.AST, active_constants: dict[str, Any]) -> tuple[Optional[str], int, bool]:
        from tg_flowmap.sast.decorator_filters import _eval_re_flags
        target = pat_expr
        flags_val = 0
        flags_ok = True
        if isinstance(target, ast.Call):
            fn_name = getattr(target.func, "attr", None) or getattr(target.func, "id", "") or ""
            if fn_name == "compile" and target.args:
                flags_expr = (
                    target.args[1]
                    if len(target.args) >= 2
                    else next((kw.value for kw in target.keywords if kw.arg == "flags"), None)
                )
                flags_val, flags_ok = _eval_re_flags(flags_expr)
                target = target.args[0]
        val = _ast_to_value(target, {}, active_constants)
        if isinstance(val, str) and val and not val.startswith("$"):
            return val, flags_val, flags_ok
        return None, 0, flags_ok

    def _expand_ptb_expr_detailed(
        self,
        expr: ast.AST,
        scope_bindings: dict[str, ast.AST],
        visited: Optional[set[str]] = None,
    ) -> tuple[list[ast.Call], bool, bool]:
        seen = set() if visited is None else set(visited)
        is_cond = bool(getattr(expr, "_tg_conditional", False))
        if isinstance(expr, ast.Name):
            if expr.id in seen or expr.id not in scope_bindings:
                return [], True, False
            seen.add(expr.id)
            calls, unresolved, sub_cond = self._expand_ptb_expr_detailed(scope_bindings[expr.id], scope_bindings, seen)
            return calls, unresolved, (is_cond or sub_cond)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            out: list[ast.Call] = []
            unresolved = False
            for elt in expr.elts:
                sub_calls, sub_unres, sub_cond = self._expand_ptb_expr_detailed(elt, scope_bindings, seen)
                out.extend(sub_calls)
                unresolved = unresolved or sub_unres
                is_cond = is_cond or sub_cond
            return out, unresolved, is_cond
        if isinstance(expr, ast.Dict):
            out = []
            unresolved = any(k is None for k in expr.keys)
            for val in expr.values:
                sub_calls, sub_unres, sub_cond = self._expand_ptb_expr_detailed(val, scope_bindings, seen)
                out.extend(sub_calls)
                unresolved = unresolved or sub_unres
                is_cond = is_cond or sub_cond
            return out, unresolved, is_cond
        if isinstance(expr, ast.Call):
            return [expr], False, is_cond
        return [], True, is_cond

    def _expand_ptb_expr(
        self,
        expr: ast.AST,
        scope_bindings: dict[str, ast.AST],
        visited: Optional[set[str]] = None,
    ) -> list[ast.Call]:
        calls, _, _ = self._expand_ptb_expr_detailed(expr, scope_bindings, visited)
        return calls

    @staticmethod
    def _resolve_scope_expr(
        expr: Optional[ast.AST],
        scope_bindings: dict[str, ast.AST],
    ) -> Optional[ast.AST]:
        cur = expr
        seen: set[str] = set()
        while isinstance(cur, ast.Name) and cur.id in scope_bindings and cur.id not in seen:
            seen.add(cur.id)
            cur = scope_bindings[cur.id]
        return cur

    def _parse_ptb_handler_call(
        self,
        call: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        owner_class: Optional[str] = None,
        is_conditional: bool = False,
    ) -> int:
        ctor = getattr(call.func, "attr", None) or getattr(call.func, "id", "") or ""
        active_constants = get_constants_for_file(self.state, filepath)

        if ctor in ("CommandHandler", "PrefixHandler"):
            prefixes: list[str] = ["/"]
            if ctor == "PrefixHandler":
                pref_expr = self._kw_arg(call, "prefix") or (call.args[0] if call.args else None)
                cmd_expr = self._kw_arg(call, "command") or (call.args[1] if len(call.args) >= 2 else None)
                cb_expr = self._kw_arg(call, "callback") or (call.args[2] if len(call.args) >= 3 else None)
                pref_expr = self._resolve_scope_expr(pref_expr, scope_bindings)
                prefixes = _iter_eval_strings(pref_expr, active_constants) if pref_expr is not None else []
                if not prefixes:
                    return 0
            else:
                cmd_expr = self._kw_arg(call, "command") or (call.args[0] if call.args else None)
                cb_expr = self._kw_arg(call, "callback") or (call.args[1] if len(call.args) >= 2 else None)
            cmd_expr = self._resolve_scope_expr(cmd_expr, scope_bindings)
            resolved_cb = self._resolve_scope_expr(cb_expr, scope_bindings)
            if resolved_cb is not None:
                cb_expr = resolved_cb
            if cmd_expr is None:
                return 0
            cmds = _iter_eval_strings(cmd_expr, active_constants)
            if not cmds:
                return 0
            if cb_expr is not None:
                fn_name, src_path, src_line, text_template, kb_ref, inline_kb, _ = self._resolve_handler_dispatch(
                    cb_expr, filepath, "command", owner_class=owner_class
                )
            else:
                fn_name, src_path, src_line, text_template, kb_ref, inline_kb = (
                    "command",
                    filepath,
                    getattr(call, "lineno", 0),
                    "",
                    None,
                    None,
                )
            lineno = src_line or getattr(call, "lineno", 0)
            count = 0
            for prefix in prefixes:
                for raw_cmd in cmds:
                    clean = raw_cmd.lstrip("/")
                    if not clean:
                        continue
                    if prefix == "/":
                        if in_debug_guard:
                            self.state.debug_commands.add(clean)
                            count += 1
                            continue
                        self._add_node(
                            node_id=f"cmd:/{clean}",
                            title=f"/{clean}",
                            text_template=text_template or f"Command /{clean}",
                            source_file=src_path,
                            lineno=lineno,
                            trigger_type="command",
                            trigger_pattern=f"/{clean}",
                            kb_ref=kb_ref,
                            inline_kb=inline_kb,
                            aliases=[],
                            routes=[RoutePattern("command", f"/{clean}")],
                            has_partial_filter=is_conditional,
                        )
                    else:
                        trig = f"{prefix}{clean}"
                        self._add_node(
                            node_id=f"txt:{trig}",
                            title=trig,
                            text_template=text_template or f"Command {trig}",
                            source_file=src_path,
                            lineno=lineno,
                            trigger_type="text",
                            trigger_pattern=trig,
                            kb_ref=kb_ref,
                            inline_kb=inline_kb,
                            aliases=[trig],
                            routes=[RoutePattern("text", trig)],
                            has_partial_filter=is_conditional,
                        )
                    count += 1
            return count

        if ctor == "CallbackQueryHandler":
            cb_expr = self._kw_arg(call, "callback") or (call.args[0] if call.args else None)
            pat_expr = self._kw_arg(call, "pattern") or (call.args[1] if len(call.args) >= 2 else None)
            if cb_expr is None:
                return 0
            fn_name, src_path, src_line, text_template, kb_ref, inline_kb, _ = self._resolve_handler_dispatch(
                cb_expr, filepath, "callback", owner_class=owner_class
            )
            lineno = src_line or getattr(call, "lineno", 0)
            if pat_expr is not None:
                pat, rflags, flags_ok = self._unwrap_regex_pattern_and_flags(pat_expr, active_constants)
                if not pat:
                    return 0
                self._add_node(
                    node_id=f"cb:re:{pat}",
                    title=f"re:{pat}",
                    text_template=text_template or f"Handler {fn_name}",
                    source_file=src_path,
                    lineno=lineno,
                    trigger_type="callback",
                    trigger_pattern=f"re:{pat}",
                    kb_ref=kb_ref,
                    inline_kb=inline_kb,
                    routes=[RoutePattern("callback", pat, "regex", regex_flags=rflags, match_from_start=True)],
                    has_partial_filter=is_conditional or (not flags_ok),
                )
                return 1
            self._add_node(
                node_id=f"cb:{fn_name}",
                title=fn_name,
                text_template=text_template or f"Handler {fn_name}",
                source_file=src_path,
                lineno=lineno,
                trigger_type="callback",
                trigger_pattern=fn_name,
                kb_ref=kb_ref,
                inline_kb=inline_kb,
                routes=[RoutePattern("callback", ".*", "regex")],
                has_partial_filter=True,
            )
            return 1

        if ctor == "ConversationHandler":
            total = 0
            entry_expr = self._kw_arg(call, "entry_points") or (call.args[0] if len(call.args) >= 1 else None)
            states_expr = self._kw_arg(call, "states") or (call.args[1] if len(call.args) >= 2 else None)
            fallback_expr = self._kw_arg(call, "fallbacks") or (call.args[2] if len(call.args) >= 3 else None)
            any_branch = False
            any_unresolved = False
            for branch_expr in (entry_expr, states_expr, fallback_expr):
                if branch_expr is None:
                    continue
                any_branch = True
                sub_calls, has_unresolved, branch_cond = self._expand_ptb_expr_detailed(branch_expr, scope_bindings)
                if has_unresolved:
                    any_unresolved = True
                    self.state.unparsed_registrations.append(
                        (filepath, getattr(branch_expr, "lineno", getattr(call, "lineno", 0)), "ConversationHandler")
                    )
                for sub_call in sub_calls:
                    sub_res = self._parse_ptb_handler_call(
                        sub_call, filepath, scope_bindings, in_debug_guard, owner_class=owner_class, is_conditional=(is_conditional or branch_cond)
                    )
                    if sub_res <= 0:
                        sub_ctor = getattr(sub_call.func, "attr", None) or getattr(sub_call.func, "id", "") or "handler"
                        self.state.unparsed_registrations.append((filepath, getattr(sub_call, "lineno", 0), sub_ctor))
                    total += sub_res
            return total if (total > 0 or any_unresolved or not any_branch) else 1

        if ctor in _PTB_NON_NAV_HANDLERS:
            return 1

        if ctor == "MessageHandler":
            filters_expr = self._kw_arg(call, "filters") or (call.args[0] if len(call.args) >= 1 else None)
            cb_expr = self._kw_arg(call, "callback") or (call.args[1] if len(call.args) >= 2 else None)
            if filters_expr is None or cb_expr is None:
                return 0
            filters_expr = self._resolve_scope_expr(filters_expr, scope_bindings)
            if filters_expr is None:
                return 0
            if not isinstance(filters_expr, ast.Call):
                return 1 if _is_non_nav_ptb_filter(filters_expr) else 0
            f_name = getattr(filters_expr.func, "attr", None) or getattr(filters_expr.func, "id", "") or ""
            if f_name.lower() not in ("regex", "text"):
                return 1 if _is_non_nav_ptb_filter(filters_expr) else 0
            arg0 = self._resolve_scope_expr(filters_expr.args[0], scope_bindings) if filters_expr.args else None
            if arg0 is None:
                return 0
            pat_flags = 0
            flags_ok = True
            if isinstance(arg0, ast.Call) and getattr(arg0.func, "attr", None) == "compile" and arg0.args:
                pat_val, pat_flags, flags_ok = self._unwrap_regex_pattern_and_flags(arg0, active_constants)
                if not pat_val:
                    return 0
                patterns = [pat_val]
            else:
                patterns = _iter_eval_strings(arg0, active_constants)
            if not patterns:
                return 0
            fn_name, src_path, src_line, text_template, kb_ref, inline_kb, _ = self._resolve_handler_dispatch(
                cb_expr, filepath, "message", owner_class=owner_class
            )
            lineno = src_line or getattr(call, "lineno", 0)
            for pat in patterns:
                if f_name.lower() == "regex":
                    route = RoutePattern("text", pat, "regex", regex_flags=pat_flags)
                    node_id, title, trig_type, trig_pat, aliases = (f"txt:re:{pat}", f"re:{pat}", "text_pattern", f"re:{pat}", [])
                else:
                    route = RoutePattern("text", pat, "exact")
                    node_id, title, trig_type, trig_pat, aliases = (f"txt:{pat}", pat, "text", pat, [pat])
                self._add_node(
                    node_id=node_id,
                    title=title,
                    text_template=text_template or f"Handler {fn_name}",
                    source_file=src_path,
                    lineno=lineno,
                    trigger_type=trig_type,
                    trigger_pattern=trig_pat,
                    kb_ref=kb_ref,
                    inline_kb=inline_kb,
                    aliases=aliases,
                    routes=[route],
                    has_partial_filter=is_conditional or (not flags_ok),
                )
            return len(patterns)

        return 0

    def _inspect_ptb_add_handler(
        self,
        node: ast.Call,
        filepath: Path,
        scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool,
        state_scope: Optional[str] = None,
        handler_id: Optional[str] = None,
        owner_class: Optional[str] = None,
    ) -> bool:
        assert isinstance(node.func, ast.Attribute)
        target_expr = (
            self._kw_arg(node, "handlers" if node.func.attr == "add_handlers" else "handler")
            or (node.args[0] if node.args else None)
        )
        if target_expr is None:
            return False
        calls, has_unresolved, is_cond = self._expand_ptb_expr_detailed(target_expr, scope_bindings)
        has_tg_framework = bool(self.state.file_frameworks.get(str(filepath)))
        if not calls:
            return has_tg_framework and not has_unresolved
        if has_unresolved and has_tg_framework:
            self.state.unparsed_registrations.append((filepath, getattr(node, "lineno", 0), node.func.attr))
        handled = 0
        for sub_call in calls:
            sub_res = self._parse_ptb_handler_call(
                sub_call, filepath, scope_bindings, in_debug_guard, owner_class=owner_class, is_conditional=is_cond
            )
            if sub_res <= 0 and has_tg_framework:
                sub_ctor = getattr(sub_call.func, "attr", None) or getattr(sub_call.func, "id", "") or node.func.attr
                self.state.unparsed_registrations.append((filepath, getattr(sub_call, "lineno", 0), sub_ctor))
            handled += sub_res
        return handled > 0 or (has_tg_framework and bool(calls))
