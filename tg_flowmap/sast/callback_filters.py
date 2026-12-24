"""Извлечение маршрутов callback-фильтров из декораторов обработчиков."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tg_flowmap.core.routes import MatchKind, RoutePattern, intersect_routes, legacy_pattern
from tg_flowmap.sast.callback_matching import (
    classify_operand_source,
    decorator_has_state_filter,
    expr_has_inversion,
    extract_comparison_patterns,
    extract_normalization,
    extract_prefix_patterns,
    iter_eval_strings,
    regexp_mode_from_start,
    regexp_specs_from_node,
)

_ACTION_ATTRS = ("action", "act", "type")
_KW_TEXT_MATCH_KINDS: dict[str, MatchKind] = {
    "text_startswith": "prefix",
    "text_endswith": "suffix",
    "text_contains": "contains",
    "regexp": "regex",
    "text": "exact",
}


@dataclass(frozen=True)
class CallbackRouteSpec:
    route: RoutePattern
    extra_aliases: tuple[str, ...] = ()
    has_unknown_alternative: bool = False

    @property
    def pattern(self) -> str:
        return self.route.label


def _dedupe_callback_specs(specs: list[CallbackRouteSpec]) -> list[CallbackRouteSpec]:
    by_route: dict[RoutePattern, CallbackRouteSpec] = {}
    for spec in specs:
        existing = by_route.get(spec.route)
        aliases = (*existing.extra_aliases, *spec.extra_aliases) if existing else spec.extra_aliases
        has_unknown = (existing.has_unknown_alternative if existing else False) or spec.has_unknown_alternative
        by_route[spec.route] = CallbackRouteSpec(spec.route, tuple(dict.fromkeys(aliases)), has_unknown)
    return list(by_route.values())


def _intersect_callback_specs(
    left: list[CallbackRouteSpec], right: list[CallbackRouteSpec]
) -> list[CallbackRouteSpec]:
    matched: list[CallbackRouteSpec] = []
    for spec_a in left:
        for spec_b in right:
            route = intersect_routes(spec_a.route, spec_b.route)
            if route is not None:
                aliases = tuple(a for a in spec_a.extra_aliases if a in spec_b.extra_aliases)
                has_unknown = spec_a.has_unknown_alternative or spec_b.has_unknown_alternative
                matched.append(CallbackRouteSpec(route, aliases, has_unknown))
    return _dedupe_callback_specs(matched)


def _combine_action_lists(
    nodes: Sequence[ast.AST], is_and: bool, active_constants: dict[str, Any]
) -> list[str] | None:
    acc: list[str] | None = None
    for val_node in nodes:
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


def _eval_action_compare(expr: ast.Compare, active_constants: dict[str, Any]) -> list[str] | None:
    if len(expr.ops) != 1 or len(expr.comparators) != 1:
        return None
    op, comp = expr.ops[0], expr.comparators[0]
    if isinstance(op, (ast.Eq, ast.In)) and getattr(expr.left, "attr", "") in _ACTION_ATTRS:
        return iter_eval_strings(comp, active_constants) or None
    if isinstance(op, ast.Eq) and getattr(comp, "attr", "") in _ACTION_ATTRS:
        return iter_eval_strings(expr.left, active_constants) or None
    return None


def _eval_action_filter_expr(expr: ast.AST, active_constants: dict[str, Any]) -> list[str] | None:
    """Вычисляет булевы ограничения на action внутри `<Factory>.filter(...)`."""
    if isinstance(expr, ast.BoolOp):
        return _combine_action_lists(expr.values, isinstance(expr.op, ast.And), active_constants)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_action_lists([expr.left, expr.right], isinstance(expr.op, ast.BitAnd), active_constants)
    if isinstance(expr, ast.Compare):
        return _eval_action_compare(expr, active_constants)
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "in_"
        and expr.args
        and getattr(expr.func.value, "attr", "") in _ACTION_ATTRS
    ):
        return iter_eval_strings(expr.args[0], active_constants) or None
    return None


def _merge_field_actions(
    by_field: dict[str, list[str]], field_name: str, values: list[str]
) -> bool:
    cur = by_field.get(field_name)
    merged = list(dict.fromkeys(values)) if cur is None else [a for a in cur if a in values]
    by_field[field_name] = merged
    return bool(merged)


def _extract_factory_actions(
    node: ast.Call, active_constants: dict[str, Any]
) -> tuple[list[str] | None, str | None]:
    by_field: dict[str, list[str]] = {}
    first_field: str | None = None
    for kw in node.keywords:
        if kw.arg not in _ACTION_ATTRS:
            continue
        vals = iter_eval_strings(kw.value, active_constants)
        if not vals:
            continue
        first_field = first_field or kw.arg
        if not _merge_field_actions(by_field, kw.arg, vals):
            return [], kw.arg
    for arg in node.args:
        sub = _eval_action_filter_expr(arg, active_constants)
        if sub is None:
            continue
        field_name = next(
            (n.attr for n in ast.walk(arg) if isinstance(n, ast.Attribute) and n.attr in _ACTION_ATTRS),
            None,
        ) or first_field or "action"
        first_field = first_field or field_name
        if not _merge_field_actions(by_field, field_name, sub):
            return [], field_name
    if not by_field:
        return None, None
    assert first_field is not None
    return by_field[first_field], first_field


def _build_factory_specs(
    factory_name: str,
    prefix: str,
    fields: tuple[str, ...] | None,
    action_field_name: str | None,
    actions: list[str] | None,
) -> list[CallbackRouteSpec]:
    if actions is None:
        if prefix != factory_name:
            aliases = tuple(dict.fromkeys((prefix, f"{factory_name}:*", factory_name)))
            return [CallbackRouteSpec(RoutePattern("callback", f"{prefix}:", "prefix"), aliases)]
        return [CallbackRouteSpec(RoutePattern("callback", f"{factory_name}:", "prefix"), (factory_name,))]
    if fields and action_field_name and action_field_name in fields:
        action_idx = fields.index(action_field_name)
        if action_idx > 0:
            return [
                CallbackRouteSpec(
                    RoutePattern("callback", rf"^{re.escape(prefix)}:(?:[^:]*:){{{action_idx}}}{re.escape(act)}(?::|$)", "regex"),
                    (f"{factory_name}:{act}:*",) if prefix != factory_name else (),
                )
                for act in actions
            ]
    has_trailing_fields = bool(fields and len(fields) > 1 and fields[0] in _ACTION_ATTRS)
    suffix = ":" if has_trailing_fields else ""
    mode: MatchKind = "prefix" if has_trailing_fields else "exact"
    alias_suffix = ":*" if has_trailing_fields else ""
    if prefix != factory_name:
        return [CallbackRouteSpec(RoutePattern("callback", f"{prefix}:{act}{suffix}", mode), (f"{factory_name}:{act}{alias_suffix}",)) for act in actions]
    return [CallbackRouteSpec(RoutePattern("callback", f"{factory_name}:{act}{suffix}", mode)) for act in actions]


def _eval_callback_factory_filter(
    node: ast.Call,
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
) -> list[CallbackRouteSpec] | None:
    if not isinstance(node.func, ast.Attribute):
        return None
    factory_name = getattr(node.func.value, "id", "") or getattr(node.func.value, "attr", "")
    if not factory_name:
        return None
    is_known_factory = (
        factory_name in (callback_prefixes or {})
        or factory_name in (callback_fields or {})
        or factory_name.endswith(("Callback", "CallbackData", "Cb", "CB"))
    )
    if not is_known_factory:
        return None
    actions, action_field_name = _extract_factory_actions(node, active_constants)
    if actions == []:
        return []
    prefix = (callback_prefixes or {}).get(factory_name, factory_name)
    fields = (callback_fields or {}).get(factory_name)
    return _build_factory_specs(factory_name, prefix, fields, action_field_name, actions)


def _eval_callback_attr_call(
    expr: ast.Call,
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None,
    callback_fields: dict[str, tuple[str, ...]] | None,
) -> list[CallbackRouteSpec] | None:
    assert isinstance(expr.func, ast.Attribute)
    attr = expr.func.attr
    if attr == "startswith":
        specs = [CallbackRouteSpec(r) for r in extract_prefix_patterns(expr, active_constants) if r.kind == "callback"]
        return _dedupe_callback_specs(specs) if specs else None
    if attr == "in_" and expr.args and classify_operand_source(expr.func.value) == "callback":
        norm = extract_normalization(expr.func.value)
        specs = [CallbackRouteSpec(RoutePattern("callback", item, normalization=norm)) for item in iter_eval_strings(expr.args[0], active_constants)]
        return _dedupe_callback_specs(specs) if specs else None
    if attr == "regexp" and classify_operand_source(expr.func.value) == "callback":
        pattern_nodes = list(expr.args[:1]) or [kw.value for kw in expr.keywords if kw.arg == "pattern"]
        from_start = regexp_mode_from_start(expr, active_constants)
        norm = extract_normalization(expr.func.value)
        specs = [
            CallbackRouteSpec(
                RoutePattern("callback", item, "regex", norm, regex_flags=rflags, match_from_start=from_start),
                has_unknown_alternative=not flags_ok,
            )
            for p_node in pattern_nodes
            for item, rflags, flags_ok in regexp_specs_from_node(p_node, active_constants)
        ]
        return _dedupe_callback_specs(specs) if specs else None
    if attr == "filter":
        return _eval_callback_factory_filter(
            expr, active_constants, callback_prefixes=callback_prefixes, callback_fields=callback_fields
        )
    return None


def _eval_callback_call(
    expr: ast.Call,
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None,
    callback_fields: dict[str, tuple[str, ...]] | None,
) -> list[CallbackRouteSpec] | None:
    if isinstance(expr.func, ast.Attribute):
        attr_res = _eval_callback_attr_call(expr, active_constants, callback_prefixes, callback_fields)
        if attr_res is not None or expr.func.attr in ("startswith", "in_", "regexp", "filter"):
            return attr_res
    call_name = (getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or "").lower()
    if call_name in ("and_f", "all_", "or_f", "any_"):
        return _combine_callback_exprs(
            expr.args,
            is_and=call_name in ("and_f", "all_"),
            active_constants=active_constants,
            callback_prefixes=callback_prefixes,
            callback_fields=callback_fields,
        )
    return None


def _eval_callback_filter_expr(
    expr: ast.AST,
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
) -> list[CallbackRouteSpec] | None:
    if isinstance(expr, ast.Lambda):
        return _eval_callback_filter_expr(
            expr.body, active_constants, callback_prefixes=callback_prefixes, callback_fields=callback_fields
        )
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.Invert, ast.Not)):
        return None
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return _combine_callback_exprs(
            expr.values, is_and=isinstance(expr.op, ast.And), active_constants=active_constants,
            callback_prefixes=callback_prefixes, callback_fields=callback_fields,
        )
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_callback_exprs(
            [expr.left, expr.right], is_and=isinstance(expr.op, ast.BitAnd), active_constants=active_constants,
            callback_prefixes=callback_prefixes, callback_fields=callback_fields,
        )
    if isinstance(expr, ast.Compare):
        specs = [CallbackRouteSpec(r) for r in extract_comparison_patterns(expr, active_constants) if r.kind == "callback"]
        return _dedupe_callback_specs(specs) if specs else None
    if isinstance(expr, ast.Call):
        return _eval_callback_call(expr, active_constants, callback_prefixes, callback_fields)
    return None


def _combine_callback_exprs(
    nodes: Sequence[ast.AST],
    is_and: bool,
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None = None,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
) -> list[CallbackRouteSpec] | None:
    acc: list[CallbackRouteSpec] | None = None
    had_unknown = False
    for sub_node in nodes:
        sub = _eval_callback_filter_expr(
            sub_node, active_constants, callback_prefixes=callback_prefixes, callback_fields=callback_fields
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
            if sub:
                acc = _dedupe_callback_specs([*(acc or []), *sub])
    if not is_and and acc is not None and had_unknown:
        acc = [CallbackRouteSpec(spec.route, spec.extra_aliases, has_unknown_alternative=True) for spec in acc]
    return acc


def _extract_callback_decorator_routes(
    dec_str: str, callback_prefixes: dict[str, str] | None = None
) -> list[str]:
    routes: list[str] = []
    for m in re.finditer(r'F\.data\s*==\s*["\']([^"\']+)["\']', dec_str):
        routes.append(m.group(1))
    for m in re.finditer(r'F\.data\.startswith\(\s*["\']([^"\']+)["\']', dec_str):
        routes.append(f"{m.group(1)}*")
    for m in re.finditer(r'F\.data\.regexp\(\s*r?["\']([^"\']+)["\']', dec_str):
        routes.append(f"re:{m.group(1)}")
    for m in re.finditer(r'F\.data\.in_\(\s*[\[\(\{]([^\]\)\}]+)[\]\)\}]\s*\)', dec_str):
        routes.extend(item.group(1) for item in re.finditer(r'["\']([\w:-]+)["\']', m.group(1)))
    for m in re.finditer(r'(\w+Callback\w*)\.filter\(([^)]*)\)', dec_str):
        factory_name = m.group(1)
        prefix = (callback_prefixes or {}).get(factory_name, factory_name)
        act_m = re.search(r'action\s*==\s*["\']([\w:-]+)["\']', m.group(2))
        routes.append(f"{prefix}:{act_m.group(1)}" if act_m else f"{prefix}:*")
    return routes


def _extract_callback_call_decorator(
    dec: ast.Call,
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None,
    callback_fields: dict[str, tuple[str, ...]] | None,
) -> list[CallbackRouteSpec] | None:
    filter_nodes: list[ast.AST] = list(dec.args)
    kw_specs: list[CallbackRouteSpec] = []
    for kw in dec.keywords:
        if kw.arg in ("func", "filter", "filters"):
            filter_nodes.append(kw.value)
        elif kw.arg in _KW_TEXT_MATCH_KINDS:
            kind = _KW_TEXT_MATCH_KINDS[kw.arg]
            if kind == "regex":
                for pat, rflags, flags_ok in regexp_specs_from_node(kw.value, active_constants):
                    kw_specs.append(
                        CallbackRouteSpec(
                            RoutePattern("callback", pat, "regex", regex_flags=rflags),
                            has_unknown_alternative=not flags_ok,
                        )
                    )
            else:
                for pat in iter_eval_strings(kw.value, active_constants):
                    kw_specs.append(CallbackRouteSpec(RoutePattern("callback", pat, kind)))
    evaluated: list[CallbackRouteSpec] | None = _dedupe_callback_specs(kw_specs) if kw_specs else None
    if filter_nodes:
        arg_eval = _combine_callback_exprs(
            filter_nodes, is_and=True, active_constants=active_constants,
            callback_prefixes=callback_prefixes, callback_fields=callback_fields,
        )
        if arg_eval is not None:
            evaluated = arg_eval if evaluated is None else _intersect_callback_specs(evaluated, arg_eval)
    return evaluated


def _extract_fallback_callback_specs(
    dec: ast.AST, callback_prefixes: dict[str, str] | None
) -> list[CallbackRouteSpec]:
    dec_str = ast.unparse(dec) if hasattr(ast, "unparse") else ""
    specs: list[CallbackRouteSpec] = []
    seen: set[str] = set()
    for route in _extract_callback_decorator_routes(dec_str, callback_prefixes=callback_prefixes):
        if route in seen:
            continue
        seen.add(route)
        aliases = (route[:-2],) if route.endswith(":*") and f"{route[:-2]}.filter(" in dec_str else ()
        specs.append(CallbackRouteSpec(legacy_pattern("callback", route), aliases))
    return specs


def extract_callback_decorator_specs_ast(
    dec: ast.AST,
    active_constants: dict[str, Any],
    callback_prefixes: dict[str, str] | None = None,
    *,
    callback_fields: dict[str, tuple[str, ...]] | None = None,
    allow_fallback: bool = True,
) -> list[CallbackRouteSpec]:
    """Извлекает спецификации callback-маршрутов из AST-узла декоратора."""
    if isinstance(dec, ast.Call):
        evaluated = _extract_callback_call_decorator(dec, active_constants, callback_prefixes, callback_fields)
    else:
        evaluated = _eval_callback_filter_expr(
            dec, active_constants, callback_prefixes=callback_prefixes, callback_fields=callback_fields
        )
    if evaluated is not None:
        return evaluated
    if not allow_fallback or decorator_has_state_filter(dec) or expr_has_inversion(dec):
        return []
    return _extract_fallback_callback_specs(dec, callback_prefixes)
