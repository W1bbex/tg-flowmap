from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from tg_flowmap.sast.decorator_filters import (
    classify_operand_source,
    extract_callback_decorator_specs_ast,
    extract_command_decorator_routes_ast,
    extract_compare_routes,
    extract_startswith_routes,
)
from tg_flowmap.sast.dispatch_parser import DispatchParser
from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_callback_prefixes_for_file, get_constants_for_file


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
        """Finds if-else blocks, match-case, or decorators handling callback_data or commands."""
        self.state.current_filepath = filepath
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                self._inspect_if_route(node, filepath)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                self._inspect_match_route(node, filepath)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.inspect_decorated_handler(node, filepath)

    def _inspect_match_route(self, match_node: Any, filepath: Path) -> None:
        """Handles Python 3.10+ match ... case statements."""
        subject = getattr(match_node, "subject", None)
        kind = classify_operand_source(subject) if subject is not None else None
        if kind is None:
            sub_name = getattr(subject, "id", "") or getattr(subject, "attr", "")
            if sub_name in ("data", "call_data", "callback_data"):
                kind = "callback"
            else:
                return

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
                    node_id = f"cb:{route_val}"
                    title = route_val
                    trigger_type = "callback"
                    trigger_pattern = route_val
                    aliases: List[str] = []
                elif route_val.startswith("/"):
                    c_clean = route_val.lstrip("/")
                    node_id = f"cmd:/{c_clean}"
                    title = f"/{c_clean}"
                    trigger_type = "command"
                    trigger_pattern = f"/{c_clean}"
                    aliases = []
                else:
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
                )

    def _inspect_if_route(self, if_node: ast.If, filepath: Path) -> None:
        route_keys = self._extract_route_conditions(if_node.test, filepath=filepath)
        if not route_keys:
            return

        text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(if_node.body, filepath)
        canonical_key, trigger_type = route_keys[0]
        for k, t in route_keys:
            if k.startswith("/"):
                canonical_key, trigger_type = k, t
                break
        if not canonical_key.startswith("/"):
            for k, t in route_keys:
                if k in ("start", "menu", "exit", "quit"):
                    canonical_key, trigger_type = k, t
                    break

        aliases = [k for k, _ in route_keys if k != canonical_key]
        if trigger_type == "command":
            if canonical_key.startswith("/"):
                c_clean = canonical_key.lstrip("/")
                node_id = f"cmd:/{c_clean}"
                title_str = f"/{c_clean}"
                trigger_pattern = f"/{c_clean}"
            elif canonical_key.endswith("*") and len(canonical_key) > 1:
                node_id = f"txt:{canonical_key}"
                title_str = canonical_key
                trigger_type = "text_pattern"
                trigger_pattern = canonical_key
            else:
                node_id = f"txt:{canonical_key}"
                title_str = canonical_key
                trigger_type = "text"
                trigger_pattern = canonical_key
                if canonical_key not in aliases:
                    aliases.append(canonical_key)
        else:
            node_id = f"cb:{canonical_key}"
            title_str = canonical_key
            trigger_pattern = canonical_key

        display_aliases = [a for a in aliases if a != canonical_key]
        if display_aliases:
            title_str = f"{title_str} ({', '.join(display_aliases[:2])})"

        self._add_node(
            node_id=node_id,
            title=title_str,
            text_template=text_template or f"Экран {canonical_key}",
            source_file=filepath,
            lineno=if_node.lineno,
            trigger_type=trigger_type,
            trigger_pattern=trigger_pattern,
            kb_ref=kb_ref,
            inline_kb=inline_kb,
            aliases=aliases,
            callback_aliases=[
                key for key, kind in route_keys
                if kind == "callback" and (key, kind) != (canonical_key, trigger_type)
            ],
        )

    @staticmethod
    def _flatten_and_operands(node: ast.AST) -> List[ast.AST]:
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            out: List[ast.AST] = []
            for sub in node.values:
                out.extend(RouteExtractor._flatten_and_operands(sub))
            return out
        return [node]

    @staticmethod
    def _intersect_kind_values(existing: List[str], incoming: List[str]) -> List[str]:
        matched: List[str] = []
        for val_a in existing:
            for val_b in incoming:
                cand: Optional[str] = None
                if val_a == val_b:
                    cand = val_a
                elif val_a.endswith("*") and len(val_a) > 1 and val_b.endswith("*") and len(val_b) > 1:
                    pa, pb = val_a[:-1], val_b[:-1]
                    if pa.startswith(pb):
                        cand = val_a
                    elif pb.startswith(pa):
                        cand = val_b
                elif val_a.endswith("*") and len(val_a) > 1:
                    if val_b.startswith(val_a[:-1]):
                        cand = val_b
                elif val_b.endswith("*") and len(val_b) > 1:
                    if val_a.startswith(val_b[:-1]):
                        cand = val_a
                if cand is not None and cand not in matched:
                    matched.append(cand)
        return matched

    def _extract_route_conditions(
        self,
        test_node: ast.AST,
        filepath: Optional[Path] = None,
    ) -> List[Tuple[str, str]]:
        if isinstance(test_node, ast.BoolOp):
            if isinstance(test_node.op, ast.Or):
                routes: List[Tuple[str, str]] = []
                seen: set[Tuple[str, str]] = set()
                for val_sub in test_node.values:
                    for item in self._extract_route_conditions(val_sub, filepath=filepath):
                        if item not in seen:
                            seen.add(item)
                            routes.append(item)
                return routes

            if isinstance(test_node.op, ast.And):
                merged_by_kind: dict[str, List[str]] = {}
                for operand in self._flatten_and_operands(test_node):
                    sub_routes = self._extract_route_conditions(operand, filepath=filepath)
                    if not sub_routes:
                        continue
                    op_by_kind: dict[str, List[str]] = {}
                    for val, kind in sub_routes:
                        vals = op_by_kind.setdefault(kind, [])
                        if val not in vals:
                            vals.append(val)
                    for kind, vals in op_by_kind.items():
                        if kind not in merged_by_kind:
                            merged_by_kind[kind] = vals
                        else:
                            narrowed = self._intersect_kind_values(merged_by_kind[kind], vals)
                            if not narrowed:
                                return []
                            merged_by_kind[kind] = narrowed
                return [(val, kind) for kind, vals in merged_by_kind.items() for val in vals]

        active_constants = get_constants_for_file(self.state, filepath)
        if isinstance(test_node, ast.Compare):
            return extract_compare_routes(test_node, active_constants)
        if isinstance(test_node, ast.Call):
            return extract_startswith_routes(test_node, active_constants)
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
        for dec in func_node.decorator_list:
            dec_kind = self._decorator_kind(dec)

            if dec_kind == "callback":
                specs = extract_callback_decorator_specs_ast(
                    dec, active_constants, callback_prefixes=callback_prefixes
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
                    )
            elif dec_kind == "message":
                commands = extract_command_decorator_routes_ast(dec, func_node.name, active_constants)
                if not commands:
                    continue
                text_template, kb_ref, inline_kb = self.dispatch_parser.find_message_dispatch(func_node.body, filepath)
                for pat, msg_kind in commands:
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
                    )
