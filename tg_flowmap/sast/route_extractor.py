from __future__ import annotations

import ast
from collections import deque
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from tg_flowmap.core.routes import RoutePattern, intersect_routes, legacy_pattern
from tg_flowmap.sast.decorator_filters import (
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
)


class RouteExtractor:
    """Inspects if-routes, match-routes, and aiogram/telebot decorated handlers."""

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
        """Finds procedural and decorated routes with their enclosing callback constraints."""
        self.state.current_filepath = filepath
        pending: deque[tuple[ast.AST, list[RoutePattern]]] = deque([(tree, [])])
        while pending:
            node, guards = pending.popleft()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.inspect_decorated_handler(node, filepath)
                decorators = [d for d in node.decorator_list if self._decorator_kind(d) == "callback"]
                guards = []
                if decorators:
                    constants = get_constants_for_file(self.state, filepath)
                    prefixes = get_callback_prefixes_for_file(self.state, filepath)
                    fields = get_callback_fields_for_file(self.state, filepath)
                    spec_groups = [
                        extract_callback_decorator_specs_ast(
                            d, constants, prefixes, callback_fields=fields, allow_fallback=False
                        )
                        for d in decorators
                    ]
                    if all(spec_groups):
                        guards = [spec.route for group in spec_groups for spec in group]
            elif isinstance(node, ast.If):
                self._inspect_if_route(node, filepath, guards)
            elif isinstance(node, ast.Match):
                self._inspect_match_route(node, filepath, guards)
            pending.extend((child, guards) for child in ast.iter_child_nodes(node))

    def _inspect_match_route(self, match_node: Any, filepath: Path, guards: list[RoutePattern]) -> None:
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
            route_vals = [
                str(val)
                for p in patterns
                if hasattr(ast, "MatchValue") and isinstance(p, ast.MatchValue)
                for val in [_ast_to_value(p.value, {}, active_constants)]
                if val and not str(val).startswith("$")
            ]
            if not route_vals:
                continue
            text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(case.body, filepath)
            for route_val in route_vals:
                if kind == "callback":
                    cand_route = RoutePattern("callback", route_val, "exact", subject_norm)
                    if guards and not any(intersect_routes(cand_route, g) is not None for g in guards):
                        continue
                    node_id = f"cb:{route_val}"
                    title = route_val
                    trigger_type = "callback"
                    trigger_pattern = route_val
                    aliases: List[str] = []
                elif route_val.startswith("/"):
                    c_clean = route_val.lstrip("/")
                    cand_route = RoutePattern("command", f"/{c_clean}", "exact", subject_norm)
                    node_id = f"cmd:/{c_clean}"
                    title = f"/{c_clean}"
                    trigger_type = "command"
                    trigger_pattern = f"/{c_clean}"
                    aliases = []
                else:
                    cand_route = RoutePattern("text", route_val, "exact", subject_norm)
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
                    routes=[cand_route],
                )

    def _inspect_if_route(self, if_node: ast.If, filepath: Path, guards: list[RoutePattern]) -> None:
        routes = self._extract_patterns(if_node.test, filepath)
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
        canonical_key = primary.value if primary.kind == "command" else primary.label
        if primary.kind == "command":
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
        )

    def _extract_route_conditions(
        self, test_node: ast.AST, filepath: Optional[Path] = None,
    ) -> List[Tuple[str, str]]:
        return [(route.value if route.kind == "command" else route.label, "callback" if route.kind == "callback" else "command")
                for route in self._extract_patterns(test_node, filepath)]

    def _extract_patterns(self, node: ast.AST, filepath: Path | None) -> list[RoutePattern]:
        if isinstance(node, ast.BoolOp):
            children = [self._extract_patterns(value, filepath) for value in node.values]
            if isinstance(node.op, ast.Or):
                return list(dict.fromkeys(route for child in children for route in child))
            by_source: dict[str, list[RoutePattern]] = {}
            for child in children:
                for source in ("callback", "message"):
                    incoming = [r for r in child if (r.kind == "callback") == (source == "callback")]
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
                        return []
                    by_source[source] = matched
            return list(dict.fromkeys(r for routes in by_source.values() for r in routes))

        constants = get_constants_for_file(self.state, filepath)
        if isinstance(node, ast.Compare):
            return extract_comparison_patterns(node, constants)
        if isinstance(node, ast.Call):
            return extract_prefix_patterns(node, constants)
        return []

    @staticmethod
    def _decorator_kind(dec: ast.AST) -> str:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = (getattr(target, "attr", None) or getattr(target, "id", "") or "").lower()
        if "callback" in name:
            return "callback"
        if "message" in name or "command" in name:
            return "message"
        return ""

    def inspect_decorated_handler(self, func_node: ast.FunctionDef | ast.AsyncFunctionDef, filepath: Path) -> None:
        """Handles aiogram / telebot decorators: `@dp.callback_query(...)` or `@dp.message(Command(...))`."""
        active_constants = get_constants_for_file(self.state, filepath)
        callback_prefixes = get_callback_prefixes_for_file(self.state, filepath)
        callback_fields = get_callback_fields_for_file(self.state, filepath)
        for dec in func_node.decorator_list:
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
                    )
            elif dec_kind == "message":
                cmd_specs = extract_command_decorator_patterns_ast(dec, func_node.name, active_constants)
                if not cmd_specs:
                    continue
                text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(func_node.body, filepath)
                for cmd_spec in cmd_specs:
                    pat, msg_kind, route_obj = cmd_spec.pattern, cmd_spec.kind, cmd_spec.route
                    if msg_kind == "command":
                        c_clean = pat.lstrip("/")
                        node_id = f"cmd:/{c_clean}"
                        title = f"/{c_clean}"
                        trigger_type = "command"
                        trigger_pattern = f"/{c_clean}"
                        aliases: List[str] = []
                        fallback_title = f"Command /{c_clean}"
                    elif msg_kind == "text_pattern":
                        node_id = f"txt:{pat}"
                        title = pat
                        trigger_type = "text_pattern"
                        trigger_pattern = pat
                        aliases = []
                        fallback_title = f"Handler {func_node.name}"
                    else:
                        node_id = f"txt:{pat}"
                        title = pat
                        trigger_type = "text"
                        trigger_pattern = pat
                        aliases = [pat]
                        fallback_title = f"Handler {func_node.name}"
                    self._add_node(
                        node_id=node_id,
                        title=title,
                        text_template=text_template or fallback_title,
                        source_file=filepath,
                        lineno=func_node.lineno,
                        trigger_type=trigger_type,
                        trigger_pattern=trigger_pattern,
                        kb_ref=kb_ref,
                        inline_kb=inline_kb,
                        aliases=aliases,
                        routes=[route_obj],
                    )
