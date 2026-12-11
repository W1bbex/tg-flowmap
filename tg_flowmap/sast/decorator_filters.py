from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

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


def match_callback_regex(cb: str, raw_regex: str) -> bool:
    """Matches concrete or dynamic `$var`/`*` callback patterns against a callback regex."""
    if not cb or not raw_regex or len(raw_regex) > 256:
        return False
    try:
        compiled = re.compile(raw_regex)
    except re.error:
        return False
    if "$" not in cb and "*" not in cb:
        return compiled.search(cb) is not None
    if not _DYNAMIC_CB_PLACEHOLDER_RE.sub("", cb).strip(":_-"):
        return False
    matches = list(_DYNAMIC_CB_PLACEHOLDER_RE.finditer(cb))
    samples = ("1", "abc", "2026-01-01")
    if len(matches) == 2:
        m1, m2 = matches
        for v1 in samples:
            for v2 in samples:
                candidate = cb[:m1.start()] + v1 + cb[m1.end():m2.start()] + v2 + cb[m2.end():]
                if compiled.search(candidate) is not None:
                    return True
        return False
    for sample in ("1", "123", "abc", "2026-01-01", "x_1"):
        candidate = _DYNAMIC_CB_PLACEHOLDER_RE.sub(sample, cb)
        if compiled.search(candidate) is not None:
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
    """Unwraps string normalization calls (.lower(), .strip(), .casefold(), etc.)."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in ("lower", "strip", "lstrip", "rstrip", "casefold", "capitalize"):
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


def extract_compare_routes(compare: ast.Compare, active_constants: dict[str, Any]) -> List[Tuple[str, str]]:
    """Extracts `(pattern, kind)` route pairs from Python comparison expressions."""
    routes: List[Tuple[str, str]] = []
    left_kind = classify_operand_source(compare.left)
    left_val = _ast_to_value(compare.left, {}, active_constants)

    for op, comp in zip(compare.ops, compare.comparators):
        comp_kind = classify_operand_source(comp)
        comp_val = _ast_to_value(comp, {}, active_constants)

        if isinstance(op, ast.Eq):
            if left_kind and comp_val is not None:
                val_str = str(comp_val).strip("'\"")
                if val_str and not val_str.startswith("$"):
                    routes.append((val_str, left_kind))
            elif comp_kind and left_val is not None:
                val_str = str(left_val).strip("'\"")
                if val_str and not val_str.startswith("$"):
                    routes.append((val_str, comp_kind))
        elif isinstance(op, ast.In):
            if left_kind:
                if isinstance(comp, (ast.Set, ast.List, ast.Tuple)):
                    for elt in comp.elts:
                        val = _ast_to_value(elt, {}, active_constants)
                        if val is not None:
                            val_str = str(val).strip("'\"")
                            if val_str and not val_str.startswith("$"):
                                routes.append((val_str, left_kind))
                elif isinstance(comp_val, (set, list, tuple)):
                    for item in comp_val:
                        if item is not None:
                            val_str = str(item).strip("'\"")
                            if val_str and not val_str.startswith("$"):
                                routes.append((val_str, left_kind))
            elif comp_kind and left_val is not None:
                val_str = str(left_val).strip("'\"")
                if val_str and not val_str.startswith("$"):
                    routes.append((val_str, comp_kind))
    return routes


def extract_startswith_routes(call_node: ast.Call, active_constants: dict[str, Any]) -> List[Tuple[str, str]]:
    """Extracts prefix route patterns from `.startswith(...)` calls."""
    if not isinstance(call_node.func, ast.Attribute) or call_node.func.attr != "startswith" or not call_node.args:
        return []
    val_kind = classify_operand_source(call_node.func.value)
    if not val_kind:
        return []
    val = _ast_to_value(call_node.args[0], {}, active_constants)
    if val is None:
        return []
    val_items = list(val) if isinstance(val, (tuple, list, set)) else [val]
    routes: List[Tuple[str, str]] = []
    for item in val_items:
        if item is None:
            continue
        val_str = str(item).strip("'\"")
        if not val_str or val_str.startswith("$"):
            continue
        if val_kind == "callback" or not val_str.startswith("/"):
            route_val = val_str if val_str.endswith("*") else f"{val_str}*"
        else:
            route_val = val_str
        routes.append((route_val, val_kind))
    return routes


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
    """Callback decorator pattern and any secondary aliases from factory filters."""

    pattern: str
    extra_aliases: tuple[str, ...] = ()


def _dedupe_callback_specs(specs: List[CallbackRouteSpec]) -> List[CallbackRouteSpec]:
    by_pat: dict[str, CallbackRouteSpec] = {}
    order: List[str] = []
    for spec in specs:
        if spec.pattern not in by_pat:
            by_pat[spec.pattern] = spec
            order.append(spec.pattern)
        else:
            existing = by_pat[spec.pattern]
            if spec.extra_aliases:
                merged_aliases = tuple(dict.fromkeys([*existing.extra_aliases, *spec.extra_aliases]))
                by_pat[spec.pattern] = CallbackRouteSpec(spec.pattern, merged_aliases)
    return [by_pat[p] for p in order]


def _intersect_callback_specs(
    left: List[CallbackRouteSpec],
    right: List[CallbackRouteSpec],
) -> List[CallbackRouteSpec]:
    matched: List[CallbackRouteSpec] = []
    for spec_a in left:
        for spec_b in right:
            cand: Optional[CallbackRouteSpec] = None
            pat_a, pat_b = spec_a.pattern, spec_b.pattern
            if pat_a == pat_b:
                common_aliases = tuple(a for a in spec_a.extra_aliases if a in spec_b.extra_aliases)
                cand = CallbackRouteSpec(pat_a, common_aliases)
            elif (
                pat_a.endswith("*")
                and len(pat_a) > 1
                and pat_b.endswith("*")
                and len(pat_b) > 1
            ):
                pa, pb = pat_a[:-1], pat_b[:-1]
                if pa.startswith(pb):
                    common_aliases = tuple(a for a in spec_a.extra_aliases if a.startswith(pb) or a in spec_b.extra_aliases)
                    cand = CallbackRouteSpec(pat_a, common_aliases)
                elif pb.startswith(pa):
                    common_aliases = tuple(a for a in spec_b.extra_aliases if a.startswith(pa) or a in spec_a.extra_aliases)
                    cand = CallbackRouteSpec(pat_b, common_aliases)
            elif pat_a.startswith("re:") and not pat_b.startswith("re:"):
                if match_callback_regex(pat_b, pat_a[3:]):
                    cand = CallbackRouteSpec(pat_b, spec_b.extra_aliases)
            elif pat_b.startswith("re:") and not pat_a.startswith("re:"):
                if match_callback_regex(pat_a, pat_b[3:]):
                    cand = CallbackRouteSpec(pat_a, spec_a.extra_aliases)
            elif pat_a.endswith("*") and len(pat_a) > 1:
                if pat_b.startswith(pat_a[:-1]) or pat_b in spec_a.extra_aliases:
                    cand = CallbackRouteSpec(pat_b, ())
            elif pat_b.endswith("*") and len(pat_b) > 1:
                if pat_a.startswith(pat_b[:-1]) or pat_a in spec_b.extra_aliases:
                    cand = CallbackRouteSpec(pat_a, ())
            if cand is not None:
                matched.append(cand)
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
) -> Optional[List[CallbackRouteSpec]]:
    if not isinstance(node.func, ast.Attribute):
        return None
    factory_name = getattr(node.func.value, "id", "") or getattr(node.func.value, "attr", "")
    if not factory_name:
        return None
    prefix = (callback_prefixes or {}).get(factory_name, factory_name)
    actions: Optional[List[str]] = None
    for kw in node.keywords:
        if kw.arg in ("action", "act", "type"):
            vals = _iter_eval_strings(kw.value, active_constants)
            if vals:
                actions = list(dict.fromkeys(vals)) if actions is None else [a for a in actions if a in vals]
                if not actions:
                    return []
    for arg in node.args:
        sub = _eval_action_filter_expr(arg, active_constants)
        if sub is None:
            continue
        actions = list(dict.fromkeys(sub)) if actions is None else [a for a in actions if a in sub]
        if not actions:
            return []
    if actions is None:
        if prefix != factory_name:
            aliases = tuple(dict.fromkeys((prefix, f"{factory_name}:*", factory_name)))
            return [CallbackRouteSpec(f"{prefix}:*", aliases)]
        return [CallbackRouteSpec(f"{factory_name}:*", (factory_name,))]
    if prefix != factory_name:
        return [CallbackRouteSpec(f"{prefix}:{act}", (f"{factory_name}:{act}",)) for act in actions]
    return [CallbackRouteSpec(f"{factory_name}:{act}") for act in actions]


def _eval_callback_filter_expr(
    expr: ast.AST,
    active_constants: dict[str, Any],
    callback_prefixes: Optional[dict[str, str]] = None,
) -> Optional[List[CallbackRouteSpec]]:
    """Evaluates boolean AND/OR semantics for callback decorator filter expressions.

    Returns:
        None when the expression places no callback_data constraint,
        [] when callback_data constraints contradict each other,
        or the list of matched callback route specs.
    """
    if isinstance(expr, ast.Lambda):
        return _eval_callback_filter_expr(expr.body, active_constants, callback_prefixes=callback_prefixes)

    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.Invert, ast.Not)):
        return None

    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return _combine_callback_exprs(
            expr.values,
            is_and=isinstance(expr.op, ast.And),
            active_constants=active_constants,
            callback_prefixes=callback_prefixes,
        )

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_callback_exprs(
            [expr.left, expr.right],
            is_and=isinstance(expr.op, ast.BitAnd),
            active_constants=active_constants,
            callback_prefixes=callback_prefixes,
        )

    if isinstance(expr, ast.Compare):
        specs = [
            CallbackRouteSpec(val)
            for val, kind in extract_compare_routes(expr, active_constants)
            if kind == "callback"
        ]
        return _dedupe_callback_specs(specs) if specs else None

    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute):
            attr = expr.func.attr
            if attr == "startswith":
                specs = [
                    CallbackRouteSpec(val)
                    for val, kind in extract_startswith_routes(expr, active_constants)
                    if kind == "callback"
                ]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "in_" and expr.args and classify_operand_source(expr.func.value) == "callback":
                specs = [CallbackRouteSpec(item) for item in _iter_eval_strings(expr.args[0], active_constants)]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "regexp" and classify_operand_source(expr.func.value) == "callback":
                pattern_nodes = list(expr.args[:1])
                if not pattern_nodes:
                    pattern_nodes = [kw.value for kw in expr.keywords if kw.arg == "pattern"]
                specs = [
                    CallbackRouteSpec(f"re:{item}")
                    for p_node in pattern_nodes
                    for item in _iter_eval_strings(p_node, active_constants)
                ]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "filter":
                return _eval_callback_factory_filter(expr, active_constants, callback_prefixes=callback_prefixes)

        call_name = (getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or "").lower()
        if call_name in ("and_f", "all_"):
            return _combine_callback_exprs(
                expr.args, is_and=True, active_constants=active_constants, callback_prefixes=callback_prefixes
            )
        if call_name in ("or_f", "any_"):
            return _combine_callback_exprs(
                expr.args, is_and=False, active_constants=active_constants, callback_prefixes=callback_prefixes
            )
        if call_name == "invert_f":
            return None

    return None


def _combine_callback_exprs(
    nodes: Sequence[ast.AST],
    is_and: bool,
    active_constants: dict[str, Any],
    callback_prefixes: Optional[dict[str, str]] = None,
) -> Optional[List[CallbackRouteSpec]]:
    acc: Optional[List[CallbackRouteSpec]] = None
    for sub_node in nodes:
        sub = _eval_callback_filter_expr(sub_node, active_constants, callback_prefixes=callback_prefixes)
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
                return None
            acc = _dedupe_callback_specs([*(acc or []), *sub])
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
) -> List[CallbackRouteSpec]:
    """Extracts callback route specs from a decorator AST node."""
    if isinstance(dec, ast.Call):
        filter_nodes: List[ast.AST] = list(dec.args)
        for kw in dec.keywords:
            if kw.arg in ("func", "filter", "filters"):
                filter_nodes.append(kw.value)
        if filter_nodes:
            evaluated = _combine_callback_exprs(
                filter_nodes,
                is_and=True,
                active_constants=active_constants,
                callback_prefixes=callback_prefixes,
            )
            if evaluated is not None:
                return evaluated
    else:
        evaluated = _eval_callback_filter_expr(
            dec,
            active_constants,
            callback_prefixes=callback_prefixes,
        )
        if evaluated is not None:
            return evaluated

    if _decorator_has_state_filter(dec) or _expr_has_inversion(dec):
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
        specs.append(CallbackRouteSpec(route, aliases))
    return specs


def _dedupe_command_routes(routes: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    seen: set[Tuple[str, str]] = set()
    for pat, kind in routes:
        key = (pat, kind)
        if pat and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _intersect_command_routes(
    left: List[Tuple[str, str]],
    right: List[Tuple[str, str]],
) -> List[Tuple[str, str]]:
    matched: List[Tuple[str, str]] = []
    for pat_a, kind_a in left:
        for pat_b, kind_b in right:
            if pat_a == pat_b and kind_a == kind_b:
                matched.append((pat_a, kind_a))
            elif (
                kind_a == "text_pattern"
                and kind_b == "text_pattern"
                and pat_a.endswith("*")
                and not pat_a.startswith("*")
                and pat_b.endswith("*")
                and not pat_b.startswith("*")
            ):
                pa, pb = pat_a[:-1], pat_b[:-1]
                if pa.startswith(pb):
                    matched.append((pat_a, "text_pattern"))
                elif pb.startswith(pa):
                    matched.append((pat_b, "text_pattern"))
            elif kind_a == "text_pattern" and kind_b == "text" and pat_a.endswith("*") and not pat_a.startswith("*"):
                if pat_b.startswith(pat_a[:-1]):
                    matched.append((pat_b, "text"))
            elif kind_b == "text_pattern" and kind_a == "text" and pat_b.endswith("*") and not pat_b.startswith("*"):
                if pat_a.startswith(pat_b[:-1]):
                    matched.append((pat_a, "text"))
    return _dedupe_command_routes(matched)


def _eval_command_call_routes(
    node: ast.Call, active_constants: dict[str, Any]
) -> Optional[List[Tuple[str, str]]]:
    call_name = getattr(node.func, "attr", None) or getattr(node.func, "id", "") or ""
    call_low = call_name.lower()
    if call_low in ("and_f", "all_"):
        return _combine_command_exprs(node.args, is_and=True, active_constants=active_constants)
    if call_low in ("or_f", "any_"):
        return _combine_command_exprs(node.args, is_and=False, active_constants=active_constants)
    if call_low == "invert_f":
        return None

    routes: List[Tuple[str, str]] = []
    if call_name == "CommandStart":
        routes.append(("start", "command"))
    elif call_name == "Command":
        for arg in node.args:
            for cmd in _iter_eval_strings(arg, active_constants):
                routes.append((cmd.lstrip("/"), "command"))
        for kw in node.keywords:
            if kw.arg == "commands":
                for cmd in _iter_eval_strings(kw.value, active_constants):
                    routes.append((cmd.lstrip("/"), "command"))
    elif call_name == "in_" and isinstance(node.func, ast.Attribute) and node.args:
        if classify_operand_source(node.func.value) == "command":
            for item in _iter_eval_strings(node.args[0], active_constants):
                if item.startswith("/"):
                    routes.append((item.lstrip("/"), "command"))
                else:
                    routes.append((item, "text"))
    elif (
        call_name in ("startswith", "endswith", "contains", "regexp")
        and isinstance(node.func, ast.Attribute)
        and classify_operand_source(node.func.value) == "command"
    ):
        pattern_nodes = list(node.args[:1])
        if not pattern_nodes and call_name == "regexp":
            pattern_nodes = [kw.value for kw in node.keywords if kw.arg == "pattern"]
        for p_node in pattern_nodes:
            for item in _iter_eval_strings(p_node, active_constants):
                if call_name == "startswith":
                    routes.append((f"{item}*", "text_pattern"))
                elif call_name == "endswith":
                    routes.append((f"*{item}", "text_pattern"))
                elif call_name == "contains":
                    routes.append((f"*{item}*", "text_pattern"))
                elif call_name == "regexp":
                    routes.append((f"re:{item}", "text_pattern"))
    else:
        for kw in node.keywords:
            if kw.arg == "commands":
                for cmd in _iter_eval_strings(kw.value, active_constants):
                    routes.append((cmd.lstrip("/"), "command"))
    deduped = _dedupe_command_routes(routes)
    return deduped if deduped else None


def _eval_command_filter_expr(
    expr: ast.AST, active_constants: dict[str, Any]
) -> Optional[List[Tuple[str, str]]]:
    if isinstance(expr, ast.Lambda):
        return _eval_command_filter_expr(expr.body, active_constants)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.Invert, ast.Not)):
        return None
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return _combine_command_exprs(
            expr.values, is_and=isinstance(expr.op, ast.And), active_constants=active_constants
        )
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_command_exprs(
            [expr.left, expr.right],
            is_and=isinstance(expr.op, ast.BitAnd),
            active_constants=active_constants,
        )
    if isinstance(expr, ast.Compare):
        routes: List[Tuple[str, str]] = []
        for val, kind in extract_compare_routes(expr, active_constants):
            if kind == "command":
                if val.startswith("/"):
                    routes.append((val.lstrip("/"), "command"))
                else:
                    routes.append((val, "text"))
        deduped = _dedupe_command_routes(routes)
        return deduped if deduped else None
    if isinstance(expr, ast.Call):
        return _eval_command_call_routes(expr, active_constants)
    return None


def _combine_command_exprs(
    nodes: Sequence[ast.AST],
    is_and: bool,
    active_constants: dict[str, Any],
) -> Optional[List[Tuple[str, str]]]:
    acc: Optional[List[Tuple[str, str]]] = None
    for sub_node in nodes:
        sub = _eval_command_filter_expr(sub_node, active_constants)
        if is_and:
            if sub is None:
                continue
            if not sub:
                return []
            acc = _dedupe_command_routes(sub) if acc is None else _intersect_command_routes(acc, sub)
            if not acc:
                return []
        else:
            if sub is None:
                return None
            acc = _dedupe_command_routes([*(acc or []), *sub])
    return acc


def extract_command_decorator_routes_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[Tuple[str, str]]:
    """Extracts command/text route tuples from a message decorator AST node."""
    evaluated: Optional[List[Tuple[str, str]]] = None
    if isinstance(dec, ast.Call):
        filter_nodes: List[ast.AST] = list(dec.args)
        kw_commands: List[Tuple[str, str]] = []
        for kw in dec.keywords:
            if kw.arg in ("func", "filter", "filters"):
                filter_nodes.append(kw.value)
            elif kw.arg == "commands":
                for cmd in _iter_eval_strings(kw.value, active_constants):
                    kw_commands.append((cmd.lstrip("/"), "command"))
        if kw_commands:
            evaluated = _dedupe_command_routes(kw_commands)
        if filter_nodes:
            arg_eval = _combine_command_exprs(filter_nodes, is_and=True, active_constants=active_constants)
            if arg_eval is not None:
                evaluated = (
                    arg_eval
                    if evaluated is None
                    else _intersect_command_routes(evaluated, arg_eval)
                )
    else:
        evaluated = _eval_command_filter_expr(dec, active_constants)

    if evaluated is not None:
        return evaluated

    if _decorator_has_state_filter(dec) or _expr_has_inversion(dec):
        return []

    if func_name.startswith("cmd_") or func_name.startswith("command_"):
        return _dedupe_command_routes([(func_name.split("_", 1)[1], "command")])
    if func_name in ("start", "start_handler", "start_command"):
        return [("start", "command")]
    return []
