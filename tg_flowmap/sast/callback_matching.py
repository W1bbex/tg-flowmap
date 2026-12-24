"""Сопоставление callback/команд, нормализация операндов и разбор строковых предикатов."""

from __future__ import annotations

import ast
import re
from typing import Any

from tg_flowmap.core.routes import (
    MatchKind,
    Normalization,
    RouteKind,
    RoutePattern,
    has_unsafe_nested_quantifier,
)
from tg_flowmap.sast.evaluator import ast_to_value

_CALLBACK_VAR_NAMES = ("data", "call_data", "callback_data", "cb_data", "query_data")
_DYNAMIC_CB_PLACEHOLDER_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*|\*")
_TEXT_VAR_NAMES = (
    "text", "lower_text", "msg_text", "message_text", "cmd",
    "command", "user_msg", "user_text", "raw_text", "input_text",
)
_RE_FLAG_MAP = {
    "I": int(re.IGNORECASE),
    "IGNORECASE": int(re.IGNORECASE),
    "M": int(re.MULTILINE),
    "MULTILINE": int(re.MULTILINE),
    "S": int(re.DOTALL),
    "DOTALL": int(re.DOTALL),
    "A": int(re.ASCII),
    "ASCII": int(re.ASCII),
    "X": int(re.VERBOSE),
    "VERBOSE": int(re.VERBOSE),
    "U": int(re.UNICODE),
    "UNICODE": int(re.UNICODE),
}
_NORMALIZE_METHODS = ("lower", "upper", "strip", "lstrip", "rstrip", "casefold", "capitalize")


def extract_callback_prefixes(tree: ast.AST, active_constants: dict[str, Any] | None = None) -> dict[str, str]:
    """Собирает отображения `class Name(CallbackData, prefix=...)` из AST."""
    prefixes: dict[str, str] = {}
    consts = active_constants or {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        base_names = {(getattr(base, "id", None) or getattr(base, "attr", None) or "") for base in node.bases}
        if "CallbackData" not in base_names and not any(b in prefixes for b in base_names):
            continue
        for kw in node.keywords:
            if kw.arg == "prefix":
                val = ast_to_value(kw.value, {}, consts)
                if isinstance(val, str) and val and not val.startswith("$"):
                    prefixes[node.name] = val
                break
    return prefixes


def _is_classvar_annotation(annotation: ast.AST) -> bool:
    cur = annotation.value if isinstance(annotation, ast.Subscript) else annotation
    name = getattr(cur, "id", None) or getattr(cur, "attr", None) or ""
    return name == "ClassVar"


def _collect_own_factory_fields(node: ast.ClassDef) -> list[str]:
    return [
        stmt.target.id
        for stmt in node.body
        if (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and not stmt.target.id.startswith("_")
            and not _is_classvar_annotation(stmt.annotation)
        )
    ]


def _merge_inherited_fields(
    base_names: list[str], own_fields: list[str], fields_map: dict[str, tuple[str, ...]]
) -> tuple[str, ...]:
    inherited: list[str] = []
    for b_name in base_names:
        for bf in fields_map.get(b_name, ()):
            if bf not in inherited and bf not in own_fields:
                inherited.append(bf)
    return tuple([*inherited, *own_fields])


def extract_callback_factory_fields(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    """Собирает собственные и унаследованные поля для фабрик `CallbackData`."""
    fields_map: dict[str, tuple[str, ...]] = {}
    class_nodes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    for _ in range(max(1, len(class_nodes))):
        changed = False
        for node in class_nodes:
            base_names = [(getattr(base, "id", None) or getattr(base, "attr", None) or "") for base in node.bases]
            if "CallbackData" not in base_names and not any(b in fields_map for b in base_names):
                continue
            combined = _merge_inherited_fields(base_names, _collect_own_factory_fields(node), fields_map)
            if combined and fields_map.get(node.name) != combined:
                fields_map[node.name] = combined
                changed = True
        if not changed:
            break
    return fields_map


def callback_is_dynamic(value: str, known: bool | None) -> bool:
    if known is not None:
        return known
    return re.search(r"\$[A-Za-z_][A-Za-z0-9_]*", value) is not None


def regexp_mode_from_start(call: ast.Call, active_constants: dict[str, Any]) -> bool:
    for kw in call.keywords:
        if kw.arg == "mode":
            modes = iter_eval_strings(kw.value, active_constants)
            if modes:
                return modes[0].lower() != "search"
    return True


def regexp_specs_from_node(expr: ast.AST, active_constants: dict[str, Any]) -> list[tuple[str, int, bool]]:
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "compile" and expr.args:
        flags_expr = expr.args[1] if len(expr.args) >= 2 else next((kw.value for kw in expr.keywords if kw.arg == "flags"), None)
        flags_val, flags_ok = eval_re_flags(flags_expr)
        return [(pat, flags_val, flags_ok) for pat in iter_eval_strings(expr.args[0], active_constants)]
    return [(pat, 0, True) for pat in iter_eval_strings(expr, active_constants)]


def eval_re_flags(expr: ast.AST | None) -> tuple[int, bool]:
    if expr is None:
        return 0, True
    if isinstance(expr, ast.Constant) and type(expr.value) is int:
        return int(expr.value), True
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        lf, lok = eval_re_flags(expr.left)
        rf, rok = eval_re_flags(expr.right)
        return lf | rf, lok and rok
    name = ""
    if isinstance(expr, ast.Attribute) and getattr(expr.value, "id", None) == "re":
        name = expr.attr
    elif isinstance(expr, ast.Name):
        name = expr.id
    return ( _RE_FLAG_MAP[name], True ) if name in _RE_FLAG_MAP else (0, False)


def callback_matches_route(value: str, route: RoutePattern, dynamic: bool) -> bool:
    if route.matches(value):
        return True
    if not dynamic:
        return False
    if route.match == "regex" and not route.normalization:
        if not match_callback_regex(
            value, route.value, regex_flags=route.regex_flags,
            match_from_start=route.match_from_start, match_full=route.match_full,
        ):
            return False
        return all(callback_matches_route(value, c, dynamic) for c in route.constraints)
    return any(route.matches(_DYNAMIC_CB_PLACEHOLDER_RE.sub(ex, value)) for ex in ("1", "abc", "2026-01-01"))


def _regex_test(compiled: re.Pattern[str], text: str, *, match_full: bool, match_from_start: bool) -> bool:
    if match_full:
        return compiled.fullmatch(text) is not None
    return (compiled.match(text) if match_from_start else compiled.search(text)) is not None


def _match_dynamic_callback_regex(
    compiled: re.Pattern[str], cb: str, *, match_full: bool, match_from_start: bool
) -> bool:
    if not _DYNAMIC_CB_PLACEHOLDER_RE.sub("", cb).strip(":_-"):
        return False
    matches = list(_DYNAMIC_CB_PLACEHOLDER_RE.finditer(cb))
    if len(matches) == 2:
        m1, m2 = matches
        samples = ("1", "abc", "2026-01-01", "r", "s", "p", "y", "n")
        return any(
            _regex_test(
                compiled, cb[:m1.start()] + v1 + cb[m1.end():m2.start()] + v2 + cb[m2.end():],
                match_full=match_full, match_from_start=match_from_start,
            )
            for v1 in samples for v2 in samples
        )
    samples_single = ("1", "123", "abc", "2026-01-01", "x_1", "r", "s", "p", "y", "n")
    return any(
        _regex_test(
            compiled, _DYNAMIC_CB_PLACEHOLDER_RE.sub(sample, cb),
            match_full=match_full, match_from_start=match_from_start,
        )
        for sample in samples_single
    )


def match_callback_regex(
    cb: str,
    raw_regex: str,
    *,
    regex_flags: int = 0,
    match_from_start: bool = False,
    match_full: bool = False,
) -> bool:
    """Проверяет точный или шаблонный (`$var`/`*`) callback на соответствие regex маршрута."""
    if not cb or not raw_regex or len(raw_regex) > 256 or has_unsafe_nested_quantifier(raw_regex):
        return False
    try:
        compiled = re.compile(raw_regex, regex_flags)
    except re.error:
        return False
    if "$" not in cb and "*" not in cb:
        return _regex_test(compiled, cb, match_full=match_full, match_from_start=match_from_start)
    return _match_dynamic_callback_regex(compiled, cb, match_full=match_full, match_from_start=match_from_start)


def _unwrap_operand(node: ast.AST) -> ast.AST:
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in _NORMALIZE_METHODS:
            node = node.func.value
        else:
            break
    return node


def classify_operand_source(node: ast.AST) -> str | None:
    """Классифицирует AST-операнд как callback (`'callback'`) или текст/команду (`'command'`)."""
    node = _unwrap_operand(node)
    if isinstance(node, ast.Name):
        name = node.id.lower()
        if name in _CALLBACK_VAR_NAMES:
            return "callback"
        if name in _TEXT_VAR_NAMES:
            return "command"
    elif isinstance(node, ast.Attribute):
        attr = node.attr.lower()
        if attr in ("data", "callback_data"):
            return "callback"
        if attr in ("text", "caption"):
            return "command"
    return None


def extract_normalization(node: ast.AST) -> Normalization:
    steps: list[tuple[str, str | None]] = []
    operand = node
    while isinstance(operand, ast.Call) and isinstance(operand.func, ast.Attribute):
        method = operand.func.attr
        argument = None
        if method in ("strip", "lstrip", "rstrip") and len(operand.args) == 1:
            raw = operand.args[0]
            if not isinstance(raw, ast.Constant) or not isinstance(raw.value, str):
                break
            argument = raw.value
        elif operand.args or method not in _NORMALIZE_METHODS:
            break
        if operand.keywords:
            break
        steps.append((method, argument))
        operand = operand.func.value
    return tuple(reversed(steps))


def _operand_pattern(operand: ast.AST, value: str, mode: MatchKind) -> RoutePattern | None:
    source = classify_operand_source(operand)
    if source is None:
        return None
    if source != "callback" and value.startswith("/"):
        return RoutePattern("command", value, mode, extract_normalization(operand)) if value.lstrip("/") else None
    kind: RouteKind = "callback" if source == "callback" else "text"
    return RoutePattern(kind, value, mode, extract_normalization(operand))


def extract_comparison_patterns(compare: ast.Compare, constants: dict[str, Any]) -> list[RoutePattern]:
    if len(compare.ops) != 1:
        return []
    op = compare.ops[0]
    left, right = compare.left, compare.comparators[0]
    if isinstance(op, ast.Eq) and not classify_operand_source(left):
        left, right = right, left
    if not isinstance(op, (ast.Eq, ast.In)) or not classify_operand_source(left):
        return []
    value = ast_to_value(right, {}, constants)
    values = (value if isinstance(value, (list, tuple, set)) else ()) if isinstance(op, ast.In) else (value,)
    routes: list[RoutePattern] = []
    for item in values:
        if not isinstance(item, str) or not item or (item.startswith("$") and not isinstance(right, (ast.Constant, ast.List, ast.Tuple, ast.Set))):
            continue
        route = _operand_pattern(left, item, "exact")
        if route is not None:
            routes.append(route)
    return routes


def extract_compare_routes(compare: ast.Compare, active_constants: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (route.value, "callback" if route.kind == "callback" else "command")
        for route in extract_comparison_patterns(compare, active_constants)
    ]


def extract_prefix_patterns(call_node: ast.Call, constants: dict[str, Any]) -> list[RoutePattern]:
    if not isinstance(call_node.func, ast.Attribute) or call_node.func.attr != "startswith" or len(call_node.args) != 1 or call_node.keywords:
        return []
    value = ast_to_value(call_node.args[0], {}, constants)
    values = value if isinstance(value, (list, tuple, set)) else (value,)
    routes: list[RoutePattern] = []
    for item in values:
        if isinstance(item, str) and item and (not item.startswith("$") or isinstance(call_node.args[0], (ast.Constant, ast.Tuple))):
            route = _operand_pattern(call_node.func.value, item, "prefix")
            if route is not None:
                routes.append(route)
    return routes


def iter_eval_strings(node: ast.AST, active_constants: dict[str, Any]) -> list[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        vals = [ast_to_value(elt, {}, active_constants) for elt in node.elts]
        return [v for v in vals if isinstance(v, str) and v and not v.startswith("$")]
    val = ast_to_value(node, {}, active_constants)
    if isinstance(val, str) and val and not val.startswith("$"):
        return [val]
    if isinstance(val, (list, tuple, set)):
        return [str(v) for v in val if v is not None and not str(v).startswith("$")]
    return []


def decorator_has_state_filter(dec: ast.AST) -> bool:
    for node in ast.walk(dec):
        if isinstance(node, ast.Name) and "state" in node.id.lower():
            return True
        if isinstance(node, ast.Attribute) and "state" in node.attr.lower():
            return True
    return False


def expr_has_inversion(expr: ast.AST) -> bool:
    for node in ast.walk(expr):
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Invert, ast.Not)):
            return True
        if isinstance(node, ast.Call):
            call_name = (getattr(node.func, "attr", None) or getattr(node.func, "id", "") or "").lower()
            if call_name == "invert_f":
                return True
    return False
