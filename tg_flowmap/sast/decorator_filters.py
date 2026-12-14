from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from tg_flowmap.core.routes import MatchKind, Normalization, RouteKind, RoutePattern, intersect_routes, legacy_pattern
from tg_flowmap.sast.evaluator import _ast_to_value

_CALLBACK_VAR_NAMES = ("data", "call_data", "callback_data", "cb_data", "query_data")
_DYNAMIC_CB_PLACEHOLDER_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*|\*")


def extract_callback_prefixes(tree: ast.AST, active_constants: Optional[dict[str, Any]] = None) -> dict[str, str]:
    """Collects `class Name(CallbackData, prefix=...)` mappings from AST."""
    prefixes: dict[str, str] = {}
    consts = active_constants or {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        base_names = {
            (getattr(base, "id", None) or getattr(base, "attr", None) or "")
            for base in node.bases
        }
        if "CallbackData" not in base_names and not any(b in prefixes for b in base_names):
            continue
        for kw in node.keywords:
            if kw.arg == "prefix":
                val = _ast_to_value(kw.value, {}, consts)
                if isinstance(val, str) and val and not val.startswith("$"):
                    prefixes[node.name] = val
                break
    return prefixes


def _is_classvar_annotation(annotation: ast.AST) -> bool:
    cur = annotation
    if isinstance(cur, ast.Subscript):
        cur = cur.value
    name = getattr(cur, "id", None) or getattr(cur, "attr", None) or ""
    return name == "ClassVar"


def extract_callback_factory_fields(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    """Collects declared and inherited field names for `class Name(CallbackData, ...)` factories."""
    fields_map: dict[str, tuple[str, ...]] = {}
    class_nodes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    for _ in range(max(1, len(class_nodes))):
        changed = False
        for node in class_nodes:
            base_names = [
                (getattr(base, "id", None) or getattr(base, "attr", None) or "")
                for base in node.bases
            ]
            if "CallbackData" not in base_names and not any(b in fields_map for b in base_names):
                continue
            own_fields: list[str] = [
                stmt.target.id
                for stmt in node.body
                if (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and not stmt.target.id.startswith("_")
                    and not _is_classvar_annotation(stmt.annotation)
                )
            ]
            inherited: list[str] = []
            for b_name in base_names:
                for bf in fields_map.get(b_name, ()):
                    if bf not in inherited and bf not in own_fields:
                        inherited.append(bf)
            combined = tuple([*inherited, *own_fields])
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


def _regexp_mode_from_start(call: ast.Call, active_constants: dict[str, Any]) -> bool:
    for kw in call.keywords:
        if kw.arg == "mode":
            modes = _iter_eval_strings(kw.value, active_constants)
            if modes:
                return modes[0].lower() != "search"
    return True


def _regexp_specs_from_node(expr: ast.AST, active_constants: dict[str, Any]) -> list[tuple[str, int, bool]]:
    out: list[tuple[str, int, bool]] = []
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "compile" and expr.args:
        flags_expr = expr.args[1] if len(expr.args) >= 2 else next((kw.value for kw in expr.keywords if kw.arg == "flags"), None)
        flags_val, flags_ok = _eval_re_flags(flags_expr)
        for pat in _iter_eval_strings(expr.args[0], active_constants):
            out.append((pat, flags_val, flags_ok))
        return out
    for pat in _iter_eval_strings(expr, active_constants):
        out.append((pat, 0, True))
    return out


def _eval_re_flags(expr: Optional[ast.AST]) -> tuple[int, bool]:
    if expr is None:
        return 0, True
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
        return int(expr.value), True
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        lf, lok = _eval_re_flags(expr.left)
        rf, rok = _eval_re_flags(expr.right)
        return lf | rf, lok and rok
    name = ""
    if isinstance(expr, ast.Attribute) and getattr(expr.func if hasattr(expr, "func") else expr.value, "id", None) == "re":
        name = expr.attr
    elif isinstance(expr, ast.Name):
        name = expr.id
    flag_map = {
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
    if name in flag_map:
        return flag_map[name], True
    return 0, False


def callback_matches_route(value: str, route: RoutePattern, dynamic: bool) -> bool:
    if route.matches(value):
        return True
    if not dynamic:
        return False
    if route.match == "regex" and not route.normalization:
        if not match_callback_regex(
            value,
            route.value,
            regex_flags=route.regex_flags,
            match_from_start=route.match_from_start,
            match_full=route.match_full,
        ):
            return False
        return all(callback_matches_route(value, c, dynamic) for c in route.constraints)
    for example in ("1", "abc", "2026-01-01"):
        if route.matches(_DYNAMIC_CB_PLACEHOLDER_RE.sub(example, value)):
            return True
    return False


def match_callback_regex(
    cb: str,
    raw_regex: str,
    *,
    regex_flags: int = 0,
    match_from_start: bool = False,
    match_full: bool = False,
) -> bool:
    """Matches concrete or dynamic `$var`/`*` callback patterns against a callback regex."""
    if not cb or not raw_regex or len(raw_regex) > 256:
        return False
    try:
        compiled = re.compile(raw_regex, regex_flags)
    except re.error:
        return False
    def _matches(text: str) -> bool:
        if match_full:
            return compiled.fullmatch(text) is not None
        return (compiled.match(text) if match_from_start else compiled.search(text)) is not None
    if "$" not in cb and "*" not in cb:
        return _matches(cb)
    if not _DYNAMIC_CB_PLACEHOLDER_RE.sub("", cb).strip(":_-"):
        return False
    matches = list(_DYNAMIC_CB_PLACEHOLDER_RE.finditer(cb))
    samples = ("1", "abc", "2026-01-01", "r", "s", "p", "y", "n")
    if len(matches) == 2:
        m1, m2 = matches
        for v1 in samples:
            for v2 in samples:
                candidate = cb[:m1.start()] + v1 + cb[m1.end():m2.start()] + v2 + cb[m2.end():]
                if _matches(candidate):
                    return True
        return False
    for sample in ("1", "123", "abc", "2026-01-01", "x_1", "r", "s", "p", "y", "n"):
        candidate = _DYNAMIC_CB_PLACEHOLDER_RE.sub(sample, cb)
        if _matches(candidate):
            return True
    return False
_TEXT_VAR_NAMES = (
    "text",
    "lower_text",
    "msg_text",
    "message_text",
    "cmd",
    "command",
    "user_msg",
    "user_text",
    "raw_text",
    "input_text",
)


def _unwrap_operand(node: ast.AST) -> ast.AST:
    """Unwraps string normalization calls (.lower(), .upper(), .strip(), .casefold(), etc.)."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in ("lower", "upper", "strip", "lstrip", "rstrip", "casefold", "capitalize"):
            node = node.func.value
        else:
            break
    return node


def classify_operand_source(node: ast.AST) -> Optional[str]:
    """Classifies AST operand as data/callback ('callback') or message text/command ('command')."""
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


def _normalization(node: ast.AST) -> Normalization:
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
        elif operand.args or method not in ("lower", "upper", "casefold", "capitalize", "strip", "lstrip", "rstrip"):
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
        if not value.lstrip("/"):
            return None
        return RoutePattern("command", value, mode, _normalization(operand))
    kind: RouteKind = "callback" if source == "callback" else "text"
    return RoutePattern(kind, value, mode, _normalization(operand))


def extract_comparison_patterns(compare: ast.Compare, constants: dict[str, Any]) -> list[RoutePattern]:
    if len(compare.ops) != 1:
        return []
    op = compare.ops[0]
    left, right = compare.left, compare.comparators[0]
    if isinstance(op, ast.Eq) and not classify_operand_source(left):
        left, right = right, left
    if not isinstance(op, (ast.Eq, ast.In)) or not classify_operand_source(left):
        return []
    value = _ast_to_value(right, {}, constants)
    if isinstance(op, ast.In):
        values = value if isinstance(value, (list, tuple, set)) else ()
    else:
        values = (value,)
    routes = []
    for item in values:
        if not isinstance(item, str) or not item or (item.startswith("$") and not isinstance(right, (ast.Constant, ast.List, ast.Tuple, ast.Set))):
            continue
        route = _operand_pattern(left, item, "exact")
        if route is not None:
            routes.append(route)
    return routes


def extract_compare_routes(compare: ast.Compare, active_constants: dict[str, Any]) -> List[Tuple[str, str]]:
    return [(route.value, "callback" if route.kind == "callback" else "command")
            for route in extract_comparison_patterns(compare, active_constants)]


def extract_prefix_patterns(call_node: ast.Call, constants: dict[str, Any]) -> list[RoutePattern]:
    if (
        not isinstance(call_node.func, ast.Attribute)
        or call_node.func.attr != "startswith"
        or len(call_node.args) != 1
        or call_node.keywords
    ):
        return []
    value = _ast_to_value(call_node.args[0], {}, constants)
    values = value if isinstance(value, (list, tuple, set)) else (value,)
    routes = []
    for item in values:
        if isinstance(item, str) and item and (not item.startswith("$") or isinstance(call_node.args[0], (ast.Constant, ast.Tuple))):
            route = _operand_pattern(call_node.func.value, item, "prefix")
            if route is not None:
                routes.append(route)
    return routes


extract_normalization = _normalization


def _iter_eval_strings(node: ast.AST, active_constants: dict[str, Any]) -> List[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out: List[str] = []
        for elt in node.elts:
            val = _ast_to_value(elt, {}, active_constants)
            if isinstance(val, str) and val and not val.startswith("$"):
                out.append(val)
        return out
    val = _ast_to_value(node, {}, active_constants)
    if isinstance(val, str) and val and not val.startswith("$"):
        return [val]
    if isinstance(val, (list, tuple, set)):
        return [str(v) for v in val if v is not None and not str(v).startswith("$")]
    return []


def _decorator_has_state_filter(dec: ast.AST) -> bool:
    for node in ast.walk(dec):
        if isinstance(node, ast.Name) and "state" in node.id.lower():
            return True
        if isinstance(node, ast.Attribute) and "state" in node.attr.lower():
            return True
    return False


def _expr_has_inversion(expr: ast.AST) -> bool:
    for node in ast.walk(expr):
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Invert, ast.Not)):
            return True
        if isinstance(node, ast.Call):
            call_name = (getattr(node.func, "attr", None) or getattr(node.func, "id", "") or "").lower()
            if call_name == "invert_f":
                return True
    return False


@dataclass(frozen=True)
class CallbackRouteSpec:
    route: RoutePattern
    extra_aliases: tuple[str, ...] = ()
    has_unknown_alternative: bool = False

    @property
    def pattern(self) -> str:
        return self.route.label


def _dedupe_callback_specs(specs: List[CallbackRouteSpec]) -> List[CallbackRouteSpec]:
    by_route: dict[RoutePattern, CallbackRouteSpec] = {}
    for spec in specs:
        existing = by_route.get(spec.route)
        aliases = (*existing.extra_aliases, *spec.extra_aliases) if existing else spec.extra_aliases
        has_unknown = (existing.has_unknown_alternative if existing else False) or spec.has_unknown_alternative
        by_route[spec.route] = CallbackRouteSpec(spec.route, tuple(dict.fromkeys(aliases)), has_unknown)
    return list(by_route.values())


def _intersect_callback_specs(
    left: List[CallbackRouteSpec],
    right: List[CallbackRouteSpec],
) -> List[CallbackRouteSpec]:
    matched = []
    for spec_a in left:
        for spec_b in right:
            route = intersect_routes(spec_a.route, spec_b.route)
            if route is not None:
                aliases = tuple(a for a in spec_a.extra_aliases if a in spec_b.extra_aliases)
                has_unknown = spec_a.has_unknown_alternative or spec_b.has_unknown_alternative
                matched.append(CallbackRouteSpec(route, aliases, has_unknown))
    return _dedupe_callback_specs(matched)


def _eval_action_filter_expr(expr: ast.AST, active_constants: dict[str, Any]) -> Optional[List[str]]:
    """Evaluates boolean action filter constraints inside `<Factory>.filter(...)`."""
    if isinstance(expr, ast.BoolOp):
        is_and = isinstance(expr.op, ast.And)
        acc: Optional[List[str]] = None
        for val_node in expr.values:
            sub = _eval_action_filter_expr(val_node, active_constants)
            if is_and:
                if sub is None:
                    continue
                acc = list(dict.fromkeys(sub)) if acc is None else [a for a in acc if a in sub]
                if not acc:
                    return []
            else:
                if sub is None:
                    return None
                acc = list(dict.fromkeys([*(acc or []), *sub]))
        return acc

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        left = _eval_action_filter_expr(expr.left, active_constants)
        right = _eval_action_filter_expr(expr.right, active_constants)
        if isinstance(expr.op, ast.BitAnd):
            if left is None:
                return right
            if right is None:
                return left
            return [a for a in left if a in right]
        if left is None or right is None:
            return None
        return list(dict.fromkeys([*left, *right]))

    if isinstance(expr, ast.Compare):
        if len(expr.ops) == 1 and len(expr.comparators) == 1:
            op = expr.ops[0]
            comp = expr.comparators[0]
            if isinstance(op, ast.Eq) and getattr(expr.left, "attr", "") in ("action", "act", "type"):
                return _iter_eval_strings(comp, active_constants) or None
            if isinstance(op, ast.Eq) and getattr(comp, "attr", "") in ("action", "act", "type"):
                return _iter_eval_strings(expr.left, active_constants) or None
            if isinstance(op, ast.In) and getattr(expr.left, "attr", "") in ("action", "act", "type"):
                return _iter_eval_strings(comp, active_constants) or None
        return None

    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "in_" and expr.args:
        if getattr(expr.func.value, "attr", "") in ("action", "act", "type"):
            return _iter_eval_strings(expr.args[0], active_constants) or None
    return None


def _eval_callback_factory_filter(
    node: ast.Call,
    active_constants: dict[str, Any],
    callback_prefixes: Optional[dict[str, str]] = None,
    callback_fields: Optional[dict[str, tuple[str, ...]]] = None,
) -> Optional[List[CallbackRouteSpec]]:
    if not isinstance(node.func, ast.Attribute):
        return None
    factory_name = getattr(node.func.value, "id", "") or getattr(node.func.value, "attr", "")
    if not factory_name:
        return None
    prefix = (callback_prefixes or {}).get(factory_name, factory_name)
    fields = (callback_fields or {}).get(factory_name)
    actions: Optional[List[str]] = None
    action_field_name: Optional[str] = None
    for kw in node.keywords:
        if kw.arg in ("action", "act", "type"):
            vals = _iter_eval_strings(kw.value, active_constants)
            if vals:
                action_field_name = kw.arg
                actions = list(dict.fromkeys(vals)) if actions is None else [a for a in actions if a in vals]
                if not actions:
                    return []
    for arg in node.args:
        sub = _eval_action_filter_expr(arg, active_constants)
        if sub is None:
            continue
        if action_field_name is None:
            # Determine which action-like field is compared in arg
            for cand_node in ast.walk(arg):
                if isinstance(cand_node, ast.Attribute) and cand_node.attr in ("action", "act", "type"):
                    action_field_name = cand_node.attr
                    break
        actions = list(dict.fromkeys(sub)) if actions is None else [a for a in actions if a in sub]
        if not actions:
            return []
    if actions is None:
        if prefix != factory_name:
            aliases = tuple(dict.fromkeys((prefix, f"{factory_name}:*", factory_name)))
            return [CallbackRouteSpec(RoutePattern("callback", f"{prefix}:", "prefix"), aliases)]
        return [CallbackRouteSpec(RoutePattern("callback", f"{factory_name}:", "prefix"), (factory_name,))]
    if fields and action_field_name and action_field_name in fields:
        action_idx = fields.index(action_field_name)
        if action_idx > 0:
            specs: List[CallbackRouteSpec] = []
            for act in actions:
                regex = rf"^{re.escape(prefix)}:(?:[^:]*:){{{action_idx}}}{re.escape(act)}(?::|$)"
                aliases = (f"{factory_name}:{act}:*",) if prefix != factory_name else ()
                specs.append(CallbackRouteSpec(RoutePattern("callback", regex, "regex"), aliases))
            return specs
    has_trailing_fields = bool(fields and len(fields) > 1 and fields[0] in ("action", "act", "type"))
    if has_trailing_fields:
        if prefix != factory_name:
            return [
                CallbackRouteSpec(
                    RoutePattern("callback", f"{prefix}:{act}:", "prefix"),
                    (f"{factory_name}:{act}:*",),
                )
                for act in actions
            ]
        return [CallbackRouteSpec(RoutePattern("callback", f"{factory_name}:{act}:", "prefix")) for act in actions]
    if prefix != factory_name:
        return [CallbackRouteSpec(RoutePattern("callback", f"{prefix}:{act}"), (f"{factory_name}:{act}",)) for act in actions]
    return [CallbackRouteSpec(RoutePattern("callback", f"{factory_name}:{act}")) for act in actions]


def _eval_callback_filter_expr(
    expr: ast.AST,
    active_constants: dict[str, Any],
    callback_prefixes: Optional[dict[str, str]] = None,
    callback_fields: Optional[dict[str, tuple[str, ...]]] = None,
) -> Optional[List[CallbackRouteSpec]]:
    """Evaluates boolean AND/OR semantics for callback decorator filter expressions.

    Returns:
        None when the expression places no callback_data constraint,
        [] when callback_data constraints contradict each other,
        or the list of matched callback route specs.
    """
    if isinstance(expr, ast.Lambda):
        return _eval_callback_filter_expr(
            expr.body,
            active_constants,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
        )

    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.Invert, ast.Not)):
        return None

    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return _combine_callback_exprs(
            expr.values,
            is_and=isinstance(expr.op, ast.And),
            active_constants=active_constants,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
        )

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_callback_exprs(
            [expr.left, expr.right],
            is_and=isinstance(expr.op, ast.BitAnd),
            active_constants=active_constants,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
        )

    if isinstance(expr, ast.Compare):
        specs = [
            CallbackRouteSpec(route)
            for route in extract_comparison_patterns(expr, active_constants)
            if route.kind == "callback"
        ]
        return _dedupe_callback_specs(specs) if specs else None

    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute):
            attr = expr.func.attr
            if attr == "startswith":
                specs = [
                    CallbackRouteSpec(route)
                    for route in extract_prefix_patterns(expr, active_constants)
                    if route.kind == "callback"
                ]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "in_" and expr.args and classify_operand_source(expr.func.value) == "callback":
                specs = [CallbackRouteSpec(RoutePattern("callback", item, normalization=_normalization(expr.func.value)))
                         for item in _iter_eval_strings(expr.args[0], active_constants)]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "regexp" and classify_operand_source(expr.func.value) == "callback":
                pattern_nodes = list(expr.args[:1])
                if not pattern_nodes:
                    pattern_nodes = [kw.value for kw in expr.keywords if kw.arg == "pattern"]
                from_start = _regexp_mode_from_start(expr, active_constants)
                specs = [
                    CallbackRouteSpec(
                        RoutePattern(
                            "callback",
                            item,
                            "regex",
                            _normalization(expr.func.value),
                            regex_flags=rflags,
                            match_from_start=from_start,
                        ),
                        has_unknown_alternative=not flags_ok,
                    )
                    for p_node in pattern_nodes
                    for item, rflags, flags_ok in _regexp_specs_from_node(p_node, active_constants)
                ]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "filter":
                return _eval_callback_factory_filter(
                    expr,
                    active_constants,
                    callback_prefixes=callback_prefixes,
                    callback_fields=callback_fields,
                )

        call_name = (getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or "").lower()
        if call_name in ("and_f", "all_"):
            return _combine_callback_exprs(
                expr.args,
                is_and=True,
                active_constants=active_constants,
                callback_prefixes=callback_prefixes,
                callback_fields=callback_fields,
            )
        if call_name in ("or_f", "any_"):
            return _combine_callback_exprs(
                expr.args,
                is_and=False,
                active_constants=active_constants,
                callback_prefixes=callback_prefixes,
                callback_fields=callback_fields,
            )
        if call_name == "invert_f":
            return None

    return None


def _combine_callback_exprs(
    nodes: Sequence[ast.AST],
    is_and: bool,
    active_constants: dict[str, Any],
    callback_prefixes: Optional[dict[str, str]] = None,
    callback_fields: Optional[dict[str, tuple[str, ...]]] = None,
) -> Optional[List[CallbackRouteSpec]]:
    acc: Optional[List[CallbackRouteSpec]] = None
    had_unknown = False
    for sub_node in nodes:
        sub = _eval_callback_filter_expr(
            sub_node,
            active_constants,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
        )
        if is_and:
            if sub is None:
                continue
            if not sub:
                return []
            acc = _dedupe_callback_specs(sub) if acc is None else _intersect_callback_specs(acc, sub)
            if not acc:
                return []
        else:
            if sub is None:
                had_unknown = True
                continue
            if not sub:
                continue
            acc = _dedupe_callback_specs([*(acc or []), *sub])
    if not is_and and acc is not None and had_unknown:
        acc = [
            CallbackRouteSpec(spec.route, spec.extra_aliases, has_unknown_alternative=True)
            for spec in acc
        ]
    return acc


def _extract_callback_decorator_routes(
    dec_str: str,
    callback_prefixes: Optional[dict[str, str]] = None,
) -> List[str]:
    routes: List[str] = []
    for m in re.finditer(r'F\.data\s*==\s*["\']([^"\']+)["\']', dec_str):
        routes.append(m.group(1))
    for m in re.finditer(r'F\.data\.startswith\(\s*["\']([^"\']+)["\']', dec_str):
        routes.append(f"{m.group(1)}*")
    for m in re.finditer(r'F\.data\.regexp\(\s*r?["\']([^"\']+)["\']', dec_str):
        routes.append(f"re:{m.group(1)}")
    for m in re.finditer(r'F\.data\.in_\(\s*[\[\(\{]([^\]\)\}]+)[\]\)\}]\s*\)', dec_str):
        for item in re.finditer(r'["\']([\w:-]+)["\']', m.group(1)):
            routes.append(item.group(1))
    for m in re.finditer(r'(\w+Callback\w*)\.filter\(([^)]*)\)', dec_str):
        factory_name = m.group(1)
        prefix = (callback_prefixes or {}).get(factory_name, factory_name)
        act_m = re.search(r'action\s*==\s*["\']([\w:-]+)["\']', m.group(2))
        routes.append(f"{prefix}:{act_m.group(1)}" if act_m else f"{prefix}:*")
    return routes


def extract_callback_decorator_specs_ast(
    dec: ast.AST,
    active_constants: dict[str, Any],
    callback_prefixes: Optional[dict[str, str]] = None,
    *,
    callback_fields: Optional[dict[str, tuple[str, ...]]] = None,
    allow_fallback: bool = True,
) -> List[CallbackRouteSpec]:
    """Extracts callback route specs from a decorator AST node."""
    if isinstance(dec, ast.Call):
        filter_nodes: List[ast.AST] = list(dec.args)
        kw_specs: List[CallbackRouteSpec] = []
        for kw in dec.keywords:
            if kw.arg in ("func", "filter", "filters"):
                filter_nodes.append(kw.value)
            elif kw.arg in ("text", "text_startswith", "text_endswith", "text_contains", "regexp"):
                match_kind: MatchKind = (
                    "prefix"
                    if kw.arg == "text_startswith"
                    else "suffix"
                    if kw.arg == "text_endswith"
                    else "contains"
                    if kw.arg == "text_contains"
                    else "regex"
                    if kw.arg == "regexp"
                    else "exact"
                )
                for pat in _iter_eval_strings(kw.value, active_constants):
                    kw_specs.append(CallbackRouteSpec(RoutePattern("callback", pat, match_kind)))
        if filter_nodes:
            evaluated = _combine_callback_exprs(
                filter_nodes,
                is_and=True,
                active_constants=active_constants,
                callback_prefixes=callback_prefixes,
                callback_fields=callback_fields,
            )
            if evaluated is not None:
                if kw_specs:
                    return _dedupe_callback_specs([*evaluated, *kw_specs])
                return evaluated
        if kw_specs:
            return _dedupe_callback_specs(kw_specs)
    else:
        evaluated = _eval_callback_filter_expr(
            dec,
            active_constants,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
        )
        if evaluated is not None:
            return evaluated

    if not allow_fallback or _decorator_has_state_filter(dec) or _expr_has_inversion(dec):
        return []

    dec_str = ast.unparse(dec) if hasattr(ast, "unparse") else ""
    fallback_routes = _extract_callback_decorator_routes(dec_str, callback_prefixes=callback_prefixes)
    specs: List[CallbackRouteSpec] = []
    seen: set[str] = set()
    for route in fallback_routes:
        if route in seen:
            continue
        seen.add(route)
        aliases = (route[:-2],) if route.endswith(":*") and f"{route[:-2]}.filter(" in dec_str else ()
        specs.append(CallbackRouteSpec(legacy_pattern("callback", route), aliases))
    return specs


@dataclass(frozen=True)
class CommandRouteSpec:
    pattern: str
    kind: str
    route: RoutePattern
    has_unknown_alternative: bool = False


def _dedupe_command_specs(specs: Sequence[CommandRouteSpec]) -> List[CommandRouteSpec]:
    by_key: dict[Tuple[str, str, RoutePattern], CommandRouteSpec] = {}
    for spec in specs:
        key = (spec.pattern, spec.kind, spec.route)
        if spec.pattern:
            existing = by_key.get(key)
            has_unknown = (existing.has_unknown_alternative if existing else False) or spec.has_unknown_alternative
            by_key[key] = CommandRouteSpec(spec.pattern, spec.kind, spec.route, has_unknown)
    return list(by_key.values())


def _intersect_command_specs(
    left: List[CommandRouteSpec],
    right: List[CommandRouteSpec],
) -> List[CommandRouteSpec]:
    matched: List[CommandRouteSpec] = []
    for spec_a in left:
        for spec_b in right:
            has_unknown = spec_a.has_unknown_alternative or spec_b.has_unknown_alternative
            route = intersect_routes(spec_a.route, spec_b.route)
            if route is not None:
                if spec_a.kind == "command" or spec_b.kind == "command":
                    pat = route.value.lstrip("/")
                    kind = "command"
                else:
                    pat = route.label
                    kind = "text" if route.match == "exact" else "text_pattern"
                matched.append(CommandRouteSpec(pat, kind, route, has_unknown))
                continue
            if spec_a.kind == "text_pattern" and spec_b.kind == "text" and spec_a.route.matches(spec_b.pattern):
                matched.append(CommandRouteSpec(spec_b.pattern, spec_b.kind, spec_b.route, has_unknown))
            elif spec_b.kind == "text_pattern" and spec_a.kind == "text" and spec_b.route.matches(spec_a.pattern):
                matched.append(CommandRouteSpec(spec_a.pattern, spec_a.kind, spec_a.route, has_unknown))
    return _dedupe_command_specs(matched)


def _eval_command_call_specs(
    node: ast.Call, active_constants: dict[str, Any]
) -> Optional[List[CommandRouteSpec]]:
    call_name = getattr(node.func, "attr", None) or getattr(node.func, "id", "") or ""
    call_low = call_name.lower()
    if call_low == "as_" and isinstance(node.func, ast.Attribute):
        return _eval_command_filter_specs(node.func.value, active_constants)
    if call_low in ("and_f", "all_"):
        return _combine_command_specs(node.args, is_and=True, active_constants=active_constants)
    if call_low in ("or_f", "any_"):
        return _combine_command_specs(node.args, is_and=False, active_constants=active_constants)
    if call_low == "invert_f":
        return None

    specs: List[CommandRouteSpec] = []
    if call_name == "CommandStart":
        specs.append(CommandRouteSpec("start", "command", RoutePattern("command", "/start")))
    elif call_name == "Command":
        for arg in node.args:
            eval_arg = arg.value if isinstance(arg, ast.Starred) else arg
            if isinstance(eval_arg, ast.Call) and (getattr(eval_arg.func, "attr", None) or getattr(eval_arg.func, "id", "")) == "compile" and eval_arg.args:
                flags_expr = eval_arg.args[1] if len(eval_arg.args) >= 2 else next((kw.value for kw in eval_arg.keywords if kw.arg == "flags"), None)
                rflags, flags_ok = _eval_re_flags(flags_expr)
                for pat in _iter_eval_strings(eval_arg.args[0], active_constants):
                    clean_pat = pat if pat.startswith("/") else f"/{pat.lstrip('^')}"
                    specs.append(
                        CommandRouteSpec(
                            f"re:{pat}",
                            "command",
                            RoutePattern("command", clean_pat, "regex", regex_flags=rflags),
                            has_unknown_alternative=not flags_ok,
                        )
                    )
                continue
            for cmd in _iter_eval_strings(eval_arg, active_constants):
                clean = cmd.lstrip("/")
                if clean:
                    specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}")))
        for kw in node.keywords:
            if kw.arg == "commands":
                for cmd in _iter_eval_strings(kw.value, active_constants):
                    clean = cmd.lstrip("/")
                    if clean:
                        specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}")))
    elif call_name == "in_" and isinstance(node.func, ast.Attribute) and node.args:
        if classify_operand_source(node.func.value) == "command":
            norm = _normalization(node.func.value)
            for item in _iter_eval_strings(node.args[0], active_constants):
                if item.startswith("/"):
                    clean = item.lstrip("/")
                    if clean:
                        specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}", normalization=norm)))
                else:
                    specs.append(CommandRouteSpec(item, "text", RoutePattern("text", item, normalization=norm)))
    elif (
        call_name in ("startswith", "endswith", "contains", "regexp")
        and isinstance(node.func, ast.Attribute)
        and classify_operand_source(node.func.value) == "command"
    ):
        if call_name in ("startswith", "endswith") and (len(node.args) != 1 or node.keywords):
            return None
        norm = _normalization(node.func.value)
        pattern_nodes = list(node.args[:1])
        if not pattern_nodes and call_name == "regexp":
            pattern_nodes = [kw.value for kw in node.keywords if kw.arg == "pattern"]
        for p_node in pattern_nodes:
            if call_name == "regexp":
                from_start = _regexp_mode_from_start(node, active_constants)
                for item, rflags, flags_ok in _regexp_specs_from_node(p_node, active_constants):
                    route = RoutePattern("text", item, "regex", norm, regex_flags=rflags, match_from_start=from_start)
                    specs.append(CommandRouteSpec(f"re:{item}", "text_pattern", route, has_unknown_alternative=not flags_ok))
                continue
            for item in _iter_eval_strings(p_node, active_constants):
                if call_name == "startswith":
                    route = RoutePattern("text", item, "prefix", norm)
                    specs.append(CommandRouteSpec(f"{item}*", "text_pattern", route))
                elif call_name == "endswith":
                    route = RoutePattern("text", item, "suffix", norm)
                    specs.append(CommandRouteSpec(f"*{item}", "text_pattern", route))
                elif call_name == "contains":
                    route = RoutePattern("text", item, "contains", norm)
                    specs.append(CommandRouteSpec(f"*{item}*", "text_pattern", route))
    else:
        for kw in node.keywords:
            if kw.arg == "commands":
                for cmd in _iter_eval_strings(kw.value, active_constants):
                    clean = cmd.lstrip("/")
                    if clean:
                        specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}")))
    deduped = _dedupe_command_specs(specs)
    return deduped if deduped else None


def _eval_command_filter_specs(
    expr: ast.AST, active_constants: dict[str, Any]
) -> Optional[List[CommandRouteSpec]]:
    if isinstance(expr, ast.Lambda):
        return _eval_command_filter_specs(expr.body, active_constants)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.Invert, ast.Not)):
        return None
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return _combine_command_specs(
            expr.values, is_and=isinstance(expr.op, ast.And), active_constants=active_constants
        )
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_command_specs(
            [expr.left, expr.right],
            is_and=isinstance(expr.op, ast.BitAnd),
            active_constants=active_constants,
        )
    if isinstance(expr, ast.Compare):
        specs: List[CommandRouteSpec] = []
        for route in extract_comparison_patterns(expr, active_constants):
            if route.kind == "command":
                specs.append(CommandRouteSpec(route.value.lstrip("/"), "command", route))
            elif route.kind == "text":
                specs.append(CommandRouteSpec(route.value, "text", route))
        deduped = _dedupe_command_specs(specs)
        return deduped if deduped else None
    if isinstance(expr, ast.Call):
        return _eval_command_call_specs(expr, active_constants)
    return None


def _combine_command_specs(
    nodes: Sequence[ast.AST],
    is_and: bool,
    active_constants: dict[str, Any],
) -> Optional[List[CommandRouteSpec]]:
    acc: Optional[List[CommandRouteSpec]] = None
    had_unknown = False
    for sub_node in nodes:
        sub = _eval_command_filter_specs(sub_node, active_constants)
        if is_and:
            if sub is None:
                continue
            if not sub:
                return []
            acc = _dedupe_command_specs(sub) if acc is None else _intersect_command_specs(acc, sub)
            if not acc:
                return []
        else:
            if sub is None:
                had_unknown = True
                continue
            if not sub:
                continue
            acc = _dedupe_command_specs([*(acc or []), *sub])
    if not is_and and acc is not None and had_unknown:
        acc = [
            CommandRouteSpec(spec.pattern, spec.kind, spec.route, has_unknown_alternative=True)
            for spec in acc
        ]
    return acc


def _decorator_has_command_or_text_filter(dec: ast.AST) -> bool:
    for node in ast.walk(dec):
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "attr", None) or getattr(node.func, "id", "") or ""
            if fn in ("Command", "CommandStart"):
                return True
        if isinstance(node, ast.keyword) and node.arg in ("commands", "regexp", "text"):
            return True
    return False


def extract_command_decorator_patterns_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[CommandRouteSpec]:
    """Extracts command/text specs with full RoutePattern metadata from a message decorator AST node."""
    evaluated: Optional[List[CommandRouteSpec]] = None
    if isinstance(dec, ast.Call):
        filter_nodes: List[ast.AST] = list(dec.args)
        kw_specs: List[CommandRouteSpec] = []
        for kw in dec.keywords:
            if kw.arg in ("func", "filter", "filters"):
                filter_nodes.append(kw.value)
            elif kw.arg == "commands":
                for cmd in _iter_eval_strings(kw.value, active_constants):
                    clean = cmd.lstrip("/")
                    kw_specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}")))
            elif kw.arg == "regexp":
                pat_node = kw.value.args[0] if isinstance(kw.value, ast.Call) and getattr(kw.value.func, "attr", None) == "compile" and kw.value.args else kw.value
                for pat in _iter_eval_strings(pat_node, active_constants):
                    kw_specs.append(CommandRouteSpec(f"re:{pat}", "text_pattern", RoutePattern("text", pat, "regex")))
        if kw_specs:
            evaluated = _dedupe_command_specs(kw_specs)
        if filter_nodes:
            arg_eval = _combine_command_specs(filter_nodes, is_and=True, active_constants=active_constants)
            if arg_eval is not None:
                evaluated = (
                    arg_eval
                    if evaluated is None
                    else _intersect_command_specs(evaluated, arg_eval)
                )
    else:
        evaluated = _eval_command_filter_specs(dec, active_constants)

    if evaluated is not None:
        return evaluated

    if _decorator_has_state_filter(dec) or _expr_has_inversion(dec) or _decorator_has_command_or_text_filter(dec):
        return []

    if func_name.startswith("cmd_") or func_name.startswith("command_"):
        clean = func_name.split("_", 1)[1]
        return _dedupe_command_specs([CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}"))])
    if func_name in ("start", "start_handler", "start_command"):
        return [CommandRouteSpec("start", "command", RoutePattern("command", "/start"))]
    return []


def extract_command_decorator_routes_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[Tuple[str, str]]:
    """Extracts command/text route tuples from a message decorator AST node."""
    return [
        (spec.pattern, spec.kind)
        for spec in extract_command_decorator_patterns_ast(dec, func_name, active_constants)
    ]
