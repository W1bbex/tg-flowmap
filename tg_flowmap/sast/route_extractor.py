"""Координатор извлечения маршрутов: декораторы, условные ветки, `.register()` и PTB."""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tg_flowmap.core.routes import RoutePattern, intersect_routes, legacy_pattern
from tg_flowmap.sast.branch_routes import (
    apply_stmt_binding,
    attr_chain,
    collect_block_bindings,
    extract_fn_state_scope,
    extract_patterns_strict,
    inspect_if_route,
    inspect_match_route,
)
from tg_flowmap.sast.branch_routes import (
    merge_branch_bindings as _merge_branch_bindings,
)
from tg_flowmap.sast.decorator_filters import (
    extract_callback_decorator_specs_ast,
    extract_command_decorator_patterns_ast,
)
from tg_flowmap.sast.dispatch_parser import DispatchParser, DispatchResult
from tg_flowmap.sast.parse_state import (
    AstParseState,
    get_callback_fields_for_file,
    get_callback_prefixes_for_file,
    get_constants_for_file,
    resolve_handler_function,
)
from tg_flowmap.sast.ptb_routes import PtbRouteParser

__all__ = ["RouteExtractor", "_merge_branch_bindings"]

_AI_MEDIA_FILTER_ATTRS = frozenset({
    "document", "photo", "video", "voice", "audio", "sticker",
    "location", "contact", "animation", "video_note", "dice",
    "poll", "venue", "story",
})
_REG_CALL_NAMES = frozenset({
    "register", "register_message_handler", "register_callback_query_handler",
    "add_handler", "add_handlers",
})


def _is_debug_guard_if(test: ast.AST, active_constants: dict[str, Any]) -> bool:
    if isinstance(test, ast.Name):
        low = test.id.lower()
        return low in ("debug", "is_debug") or low.endswith("_debug") or active_constants.get(test.id) is False
    if isinstance(test, ast.Attribute):
        low = test.attr.lower()
        return low in ("debug", "is_debug") or low.endswith("_debug")
    return False


def _is_non_nav_aiogram_filter(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "as_":
        return _is_non_nav_aiogram_filter(expr.func.value)
    if isinstance(expr, (ast.BoolOp, ast.BinOp)):
        items = expr.values if isinstance(expr, ast.BoolOp) else [expr.left, expr.right]
        return any(_is_non_nav_aiogram_filter(item) for item in items)
    if isinstance(expr, ast.Attribute):
        chain = [p.lower() for p in attr_chain(expr)]
        return len(chain) >= 2 and chain[0] == "f" and any(part in _AI_MEDIA_FILTER_ATTRS for part in chain[1:])
    return False


def _bind_for_target(target: ast.AST, value: ast.AST, step_bindings: dict[str, ast.AST]) -> None:
    if isinstance(target, ast.Name):
        step_bindings[target.id] = value
    elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts):
        for t_elt, v_elt in zip(target.elts, value.elts, strict=True):
            if isinstance(t_elt, ast.Name):
                step_bindings[t_elt.id] = v_elt


def _has_reg_call(body: list[ast.stmt]) -> bool:
    return any(
        isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr in _REG_CALL_NAMES
        for stmt in body for sub in ast.walk(stmt)
    )


@dataclass(frozen=True)
class _WalkScope:
    filepath: Path
    guards: list[RoutePattern]
    in_debug_guard: bool
    state_scope: str | None = None
    handler_id: str | None = None
    owner_class: str | None = None


class RouteExtractor:
    """Извлекает обработчики с декораторами, if/match-маршрутами, `.register()` и PTB."""

    def __init__(
        self,
        state: AstParseState,
        dispatch_parser: DispatchParser,
        add_node_fn: Callable[..., None],
    ) -> None:
        self._state = state
        self.dispatch_parser = dispatch_parser
        self._add_node = add_node_fn
        self._ptb_parser = PtbRouteParser(state, self._resolve_handler_dispatch, add_node_fn)

    @property
    def state(self) -> AstParseState:
        return self._state

    @state.setter
    def state(self, value: AstParseState) -> None:
        self._state = value
        self._ptb_parser.state = value

    def extract_handlers(self, tree: ast.AST, filepath: Path) -> None:
        """Находит процедурные, декорированные и программные маршруты с учётом ограничений контекста."""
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
        all_mod = collect_block_bindings(body_stmts)
        mod_bindings = {k: v for k, v in all_mod.items() if assign_counts.get(k, 0) <= 1}
        self._walk_ast(tree, _WalkScope(filepath=filepath, guards=[], in_debug_guard=False), mod_bindings)

    def _walk_stmt_seq(
        self, stmts: list[ast.stmt], scope: _WalkScope, scope_bindings: dict[str, ast.AST]
    ) -> dict[str, ast.AST]:
        cur_bindings = dict(scope_bindings)
        for stmt in stmts:
            apply_stmt_binding(stmt, cur_bindings)
            self._walk_ast(stmt, scope, cur_bindings)
        return cur_bindings

    def _extract_callback_guards(
        self, func_node: ast.FunctionDef | ast.AsyncFunctionDef, filepath: Path, active_constants: dict[str, Any]
    ) -> list[RoutePattern]:
        decorators = [d for d in func_node.decorator_list if self._decorator_kind(d) == "callback"]
        if not decorators:
            return []
        prefixes = get_callback_prefixes_for_file(self.state, filepath)
        fields = get_callback_fields_for_file(self.state, filepath)
        spec_groups = [
            extract_callback_decorator_specs_ast(d, active_constants, prefixes, callback_fields=fields, allow_fallback=False)
            for d in decorators
        ]
        return [spec.route for group in spec_groups for spec in group] if all(spec_groups) else []

    def _walk_if(
        self, node: ast.If, scope: _WalkScope, scope_bindings: dict[str, ast.AST], active_constants: dict[str, Any]
    ) -> None:
        inspect_if_route(
            self.state, self.dispatch_parser, self._add_node, node, scope.filepath, scope.guards,
            state_scope=scope.state_scope, handler_id=scope.handler_id,
        )
        self._walk_ast(node.test, scope, scope_bindings)
        body_debug = scope.in_debug_guard or _is_debug_guard_if(node.test, active_constants)
        outer_strict, _ = extract_patterns_strict(self.state, node.test, scope.filepath)
        body_impossible = outer_strict is None
        cb_outer = [r for r in (outer_strict or []) if r.kind == "callback"]
        if body_impossible or not cb_outer:
            body_guards = scope.guards
        else:
            body_guards = (
                list(dict.fromkeys(n for o in cb_outer for g in scope.guards if (n := intersect_routes(o, g)) is not None))
                if scope.guards
                else cb_outer
            )
            if scope.guards and not body_guards:
                body_impossible = True

        body_scope = replace(scope, guards=body_guards, in_debug_guard=body_debug)
        b1 = dict(scope_bindings) if body_impossible else self._walk_stmt_seq(node.body, body_scope, scope_bindings)
        b2 = self._walk_stmt_seq(node.orelse, scope, scope_bindings)
        scope_bindings.update(b2 if body_impossible else _merge_branch_bindings(scope_bindings, b1, b2))

    def _walk_for(self, node: ast.For | ast.AsyncFor, scope: _WalkScope, scope_bindings: dict[str, ast.AST]) -> None:
        self._walk_ast(node.iter, scope, scope_bindings)
        iter_expr: ast.AST = scope_bindings[node.iter.id] if (isinstance(node.iter, ast.Name) and node.iter.id in scope_bindings) else node.iter
        elts = iter_expr.elts if isinstance(iter_expr, (ast.List, ast.Tuple, ast.Set)) else None
        if elts is not None and 0 < len(elts) <= 64 and _has_reg_call(list(node.body)):
            for elt in elts:
                step_bindings = dict(scope_bindings)
                _bind_for_target(node.target, elt, step_bindings)
                self._walk_stmt_seq(list(node.body), scope, step_bindings)
        else:
            next_bindings = dict(scope_bindings)
            _bind_for_target(node.target, iter_expr, next_bindings)
            self._walk_stmt_seq(list(node.body), scope, next_bindings)
        self._walk_stmt_seq(list(node.orelse), scope, scope_bindings)

    def _walk_stmt_container(
        self, node: ast.AST, scope: _WalkScope, scope_bindings: dict[str, ast.AST], active_constants: dict[str, Any]
    ) -> bool:
        if isinstance(node, ast.Module):
            self._walk_stmt_seq(list(node.body), scope, scope_bindings)
            return True
        if isinstance(node, ast.ClassDef):
            self._walk_stmt_seq(list(node.body), replace(scope, owner_class=node.name), dict(scope_bindings))
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_state_scope = extract_fn_state_scope(node) or scope.state_scope
            fn_handler_id = f"{scope.filepath}:{node.lineno}"
            self.inspect_decorated_handler(
                node, scope.filepath, in_debug_guard=scope.in_debug_guard, state_scope=fn_state_scope, handler_id=fn_handler_id
            )
            next_guards = self._extract_callback_guards(node, scope.filepath, active_constants)
            fn_scope = replace(scope, guards=next_guards, state_scope=fn_state_scope, handler_id=fn_handler_id)
            self._walk_stmt_seq(list(node.body), fn_scope, dict(scope_bindings))
            return True
        if isinstance(node, ast.Try):
            pre_try = dict(scope_bindings)
            try_end = self._walk_stmt_seq(node.body, scope, dict(pre_try))
            merged = dict(try_end)
            for handler in node.handlers:
                handler_end = self._walk_stmt_seq(handler.body, scope, dict(pre_try))
                merged.update(_merge_branch_bindings(pre_try, merged, handler_end))
            if node.orelse:
                merged = self._walk_stmt_seq(node.orelse, scope, dict(try_end))
            if node.finalbody:
                merged = self._walk_stmt_seq(node.finalbody, scope, merged)
            scope_bindings.update(merged)
            return True
        if isinstance(node, (ast.With, ast.AsyncWith)):
            scope_bindings.update(self._walk_stmt_seq(list(node.body), scope, scope_bindings))
            return True
        return False

    def _walk_ast(self, node: ast.AST, scope: _WalkScope, scope_bindings: dict[str, ast.AST]) -> None:
        active_constants = get_constants_for_file(self.state, scope.filepath)
        if self._walk_stmt_container(node, scope, scope_bindings, active_constants):
            return
        if isinstance(node, ast.If):
            self._walk_if(node, scope, scope_bindings, active_constants)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            self._walk_for(node, scope, scope_bindings)
            return
        if isinstance(node, ast.Match):
            inspect_match_route(
                self.state, self.dispatch_parser, self._add_node, node, scope.filepath,
                scope.guards, state_scope=scope.state_scope, handler_id=scope.handler_id,
            )
            base_bindings = dict(scope_bindings)
            merged_cases = dict(base_bindings)
            for case in node.cases:
                case_end = self._walk_stmt_seq(list(case.body), scope, dict(base_bindings))
                merged_cases.update(_merge_branch_bindings(base_bindings, merged_cases, case_end))
            scope_bindings.update(merged_cases)
            return
        elif isinstance(node, ast.Call):
            self._inspect_programmatic_call(
                node, scope.filepath, scope_bindings, scope.in_debug_guard, owner_class=scope.owner_class
            )
        for child in ast.iter_child_nodes(node):
            self._walk_ast(child, scope, scope_bindings)

    def _extract_route_conditions(self, test_node: ast.AST, filepath: Path | None = None) -> list[tuple[str, str]]:
        routes, _ = extract_patterns_strict(self.state, test_node, filepath)
        return [
            (r.value if r.kind == "command" else r.label, "callback" if r.kind == "callback" else "command")
            for r in (routes or [])
        ]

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
        self, *, cmd_spec: Any, func_name: str, dispatch: DispatchResult, source_file: Path,
        lineno: int, in_debug_guard: bool, state_scope: str | None = None, handler_id: str | None = None,
    ) -> bool:
        pat, msg_kind, route_obj = cmd_spec.pattern, cmd_spec.kind, cmd_spec.route
        has_partial = bool(getattr(cmd_spec, "has_unknown_alternative", False))
        aliases: list[str] = []
        if msg_kind == "command":
            if pat.startswith("re:"):
                node_id, title, trigger_type, trigger_pattern, fallback_title = f"cmd:{pat}", pat, "command", pat, f"Command {pat}"
            else:
                c_clean = pat.lstrip("/")
                if not c_clean:
                    return False
                if in_debug_guard:
                    self.state.debug_commands.add(c_clean)
                    return True
                node_id, title, trigger_type, trigger_pattern, fallback_title = f"cmd:/{c_clean}", f"/{c_clean}", "command", f"/{c_clean}", f"Command /{c_clean}"
        elif msg_kind == "text_pattern":
            node_id, title, trigger_type, trigger_pattern, fallback_title = f"txt:{pat}", pat, "text_pattern", pat, f"Handler {func_name}"
        else:
            node_id, title, trigger_type, trigger_pattern, aliases, fallback_title = f"txt:{pat}", pat, "text", pat, [pat], f"Handler {func_name}"
        self._add_node(
            node_id=node_id, title=title, text_template=dispatch.text or fallback_title,
            source_file=source_file, lineno=lineno, trigger_type=trigger_type, trigger_pattern=trigger_pattern,
            kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb, aliases=aliases, routes=[route_obj],
            has_partial_filter=has_partial, state_scope=state_scope, handler_id=handler_id,
            is_toast_only=dispatch.is_toast_only,
        )
        return True

    def _is_cli_decorator(
        self, dec: ast.AST, func_node: ast.FunctionDef | ast.AsyncFunctionDef, filepath: Path
    ) -> bool:
        target = dec.func if isinstance(dec, ast.Call) else dec
        imports = self.state.file_imports.get(str(filepath), {})
        if isinstance(target, ast.Name):
            return imports.get(target.id, "").split(".", 1)[0] in ("typer", "click")
        if not isinstance(target, ast.Attribute):
            return False
        attr_low = target.attr.lower()
        if attr_low not in ("command", "group", "callback", "option", "argument"):
            return False
        chain = attr_chain(target.value)
        recv_root = chain[0] if chain else ""
        if recv_root in ("typer", "click") or recv_root in self.state.module_cli_receivers.get(str(filepath), set()):
            return True
        if imports.get(recv_root, "").split(".", 1)[0] in ("typer", "click"):
            return True
        has_cli_default = any(
            isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id in ("typer", "click")
            for defaults in (func_node.args.defaults, func_node.args.kw_defaults)
            for d in defaults if d is not None for sub in ast.walk(d)
        )
        if has_cli_default:
            return True
        if attr_low in ("command", "group"):
            return any(v.split(".", 1)[0] in ("typer", "click") for v in imports.values()) and recv_root not in ("bot", "dp", "dispatcher", "router")
        return False

    def _emit_callback_specs(
        self, *, specs: list[Any], func_name: str, dispatch: DispatchResult,
        source_file: Path, lineno: int, state_scope: str | None = None, handler_id: str | None = None,
    ) -> None:
        for spec in specs:
            self._add_node(
                node_id=f"cb:{spec.pattern}", title=spec.pattern, text_template=dispatch.text or f"Handler {func_name}",
                source_file=source_file, lineno=lineno, trigger_type="callback", trigger_pattern=spec.pattern,
                kb_ref=dispatch.kb_ref, inline_kb=dispatch.inline_kb, callback_aliases=list(spec.extra_aliases),
                routes=[spec.route, *(legacy_pattern("callback", alias) for alias in spec.extra_aliases)],
                has_partial_filter=spec.has_unknown_alternative, state_scope=state_scope, handler_id=handler_id,
                is_toast_only=dispatch.is_toast_only,
            )

    def inspect_decorated_handler(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
        *,
        in_debug_guard: bool = False,
        state_scope: str | None = None,
        handler_id: str | None = None,
    ) -> None:
        """Разбирает aiogram/telebot декораторы `@dp.callback_query(...)` и `@dp.message(...)`."""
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
                dispatch = self.dispatch_parser.find_message_dispatch(func_node.body, filepath)
                self._emit_callback_specs(
                    specs=specs, func_name=func_node.name, dispatch=dispatch,
                    source_file=filepath, lineno=func_node.lineno, state_scope=state_scope, handler_id=handler_id,
                )
            elif dec_kind == "message":
                cmd_specs = extract_command_decorator_patterns_ast(dec, func_node.name, active_constants)
                if not cmd_specs:
                    continue
                dispatch = self.dispatch_parser.find_message_dispatch(func_node.body, filepath)
                for cmd_spec in cmd_specs:
                    self._emit_message_spec(
                        cmd_spec=cmd_spec, func_name=func_node.name, dispatch=dispatch,
                        source_file=filepath, lineno=func_node.lineno, in_debug_guard=in_debug_guard,
                        state_scope=state_scope, handler_id=handler_id,
                    )

    def _resolve_handler_dispatch(
        self, handler_expr: ast.AST, filepath: Path, default_name: str, owner_class: str | None = None
    ) -> tuple[str, Path, int, DispatchResult, bool]:
        resolved = resolve_handler_function(self.state, handler_expr, filepath, owner_class=owner_class)
        if resolved is not None:
            fn_node, fn_path = resolved
            return fn_node.name, fn_path, fn_node.lineno, self.dispatch_parser.find_message_dispatch(fn_node.body, fn_path), True
        fallback_name = getattr(handler_expr, "id", None) or getattr(handler_expr, "attr", None) or default_name
        return str(fallback_name), filepath, getattr(handler_expr, "lineno", 0), DispatchResult(), False

    def _inspect_programmatic_call(
        self, node: ast.Call, filepath: Path, scope_bindings: dict[str, ast.AST],
        in_debug_guard: bool, owner_class: str | None = None,
    ) -> None:
        if not isinstance(node.func, ast.Attribute):
            return
        attr = node.func.attr
        site_key = (filepath, getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        if attr in ("register", "register_message_handler", "register_callback_query_handler"):
            if self._inspect_aiogram_register_call(node, filepath, in_debug_guard, owner_class=owner_class):
                self.state.parsed_registration_sites.add(site_key)
        elif attr in ("add_handler", "add_handlers"):
            if self._ptb_parser.inspect_add_handler(node, filepath, scope_bindings, in_debug_guard, owner_class=owner_class):
                self.state.parsed_registration_sites.add(site_key)

    @staticmethod
    def _classify_aiogram_register(node: ast.Call) -> str:
        assert isinstance(node.func, ast.Attribute)
        attr = node.func.attr
        recv_parts = attr_chain(node.func.value)
        if attr == "register_callback_query_handler" or (attr == "register" and any("callback" in part for part in recv_parts)):
            return "callback"
        if attr == "register_message_handler" or (
            attr == "register" and any(p in ("message", "command", "commands", "edited_message", "channel_post") for p in recv_parts)
        ):
            return "message"
        return ""

    def _inspect_aiogram_register_call(
        self, node: ast.Call, filepath: Path, in_debug_guard: bool, owner_class: str | None = None
    ) -> bool:
        reg_kind = self._classify_aiogram_register(node)
        if not reg_kind:
            return False
        handler_expr: ast.AST | None = node.args[0] if node.args else None
        filter_args = list(node.args[1:]) if node.args else []
        filter_kws: list[ast.keyword] = []
        for kw in node.keywords:
            if kw.arg in ("callback", "handler") and handler_expr is None:
                handler_expr = kw.value
            else:
                filter_kws.append(kw)
        if handler_expr is None:
            return False

        fn_name, src_path, src_line, dispatch, _ = self._resolve_handler_dispatch(
            handler_expr, filepath, "handler", owner_class=owner_class
        )
        lineno = src_line or getattr(node, "lineno", 0)
        syn_call = ast.Call(func=node.func, args=filter_args, keywords=filter_kws)
        active_constants = get_constants_for_file(self.state, filepath)

        if reg_kind == "callback":
            specs = extract_callback_decorator_specs_ast(
                syn_call, active_constants,
                callback_prefixes=get_callback_prefixes_for_file(self.state, filepath),
                callback_fields=get_callback_fields_for_file(self.state, filepath),
                allow_fallback=False,
            )
            self._emit_callback_specs(
                specs=specs, func_name=fn_name, dispatch=dispatch, source_file=src_path, lineno=lineno,
            )
            return bool(specs)

        cmd_specs = extract_command_decorator_patterns_ast(syn_call, fn_name, active_constants)
        if not cmd_specs:
            return bool(filter_args) and all(_is_non_nav_aiogram_filter(f) for f in filter_args)
        emitted = False
        for cmd_spec in cmd_specs:
            if self._emit_message_spec(
                cmd_spec=cmd_spec, func_name=fn_name, dispatch=dispatch,
                source_file=src_path, lineno=lineno, in_debug_guard=in_debug_guard,
            ):
                emitted = True
        return emitted
