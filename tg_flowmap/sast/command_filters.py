"""Извлечение командных и текстовых фильтров из декораторов обработчиков сообщений."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tg_flowmap.core.routes import RoutePattern, intersect_routes
from tg_flowmap.sast.callback_matching import (
    classify_operand_source,
    decorator_has_state_filter,
    eval_re_flags,
    expr_has_inversion,
    extract_comparison_patterns,
    extract_normalization,
    iter_eval_strings,
    regexp_mode_from_start,
    regexp_specs_from_node,
)


@dataclass(frozen=True)
class CommandRouteSpec:
    pattern: str
    kind: str
    route: RoutePattern
    has_unknown_alternative: bool = False


def _dedupe_command_specs(specs: Sequence[CommandRouteSpec]) -> list[CommandRouteSpec]:
    by_key: dict[tuple[str, str, RoutePattern], CommandRouteSpec] = {}
    for spec in specs:
        key = (spec.pattern, spec.kind, spec.route)
        if spec.pattern:
            existing = by_key.get(key)
            has_unknown = (existing.has_unknown_alternative if existing else False) or spec.has_unknown_alternative
            by_key[key] = CommandRouteSpec(spec.pattern, spec.kind, spec.route, has_unknown)
    return list(by_key.values())


def _intersect_command_specs(left: list[CommandRouteSpec], right: list[CommandRouteSpec]) -> list[CommandRouteSpec]:
    matched: list[CommandRouteSpec] = []
    for spec_a in left:
        for spec_b in right:
            has_unknown = spec_a.has_unknown_alternative or spec_b.has_unknown_alternative
            route = intersect_routes(spec_a.route, spec_b.route)
            if route is not None:
                if spec_a.kind == "command" or spec_b.kind == "command":
                    pat, kind = route.value.lstrip("/"), "command"
                else:
                    pat, kind = route.label, ("text" if route.match == "exact" else "text_pattern")
                matched.append(CommandRouteSpec(pat, kind, route, has_unknown))
            elif spec_a.kind == "text_pattern" and spec_b.kind == "text" and spec_a.route.matches(spec_b.pattern):
                matched.append(CommandRouteSpec(spec_b.pattern, spec_b.kind, spec_b.route, has_unknown))
            elif spec_b.kind == "text_pattern" and spec_a.kind == "text" and spec_b.route.matches(spec_a.pattern):
                matched.append(CommandRouteSpec(spec_a.pattern, spec_a.kind, spec_a.route, has_unknown))
    return _dedupe_command_specs(matched)


def _extract_commands_kw_specs(keywords: list[ast.keyword], active_constants: dict[str, Any]) -> list[CommandRouteSpec]:
    specs: list[CommandRouteSpec] = []
    for kw in keywords:
        if kw.arg != "commands":
            continue
        for cmd in iter_eval_strings(kw.value, active_constants):
            clean = cmd.lstrip("/")
            if clean:
                specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}")))
    return specs


def _extract_command_ctor_specs(node: ast.Call, active_constants: dict[str, Any]) -> list[CommandRouteSpec]:
    specs: list[CommandRouteSpec] = []
    for arg in node.args:
        eval_arg = arg.value if isinstance(arg, ast.Starred) else arg
        is_compile = (
            isinstance(eval_arg, ast.Call)
            and (getattr(eval_arg.func, "attr", None) or getattr(eval_arg.func, "id", "")) == "compile"
            and eval_arg.args
        )
        if is_compile:
            assert isinstance(eval_arg, ast.Call)
            flags_expr = eval_arg.args[1] if len(eval_arg.args) >= 2 else next((kw.value for kw in eval_arg.keywords if kw.arg == "flags"), None)
            rflags, flags_ok = eval_re_flags(flags_expr)
            for pat in iter_eval_strings(eval_arg.args[0], active_constants):
                stripped = pat.lstrip("^")
                clean_pat = stripped if stripped.startswith("/") else f"/{stripped}"
                specs.append(CommandRouteSpec(f"re:{pat}", "command", RoutePattern("command", clean_pat, "regex", regex_flags=rflags), has_unknown_alternative=not flags_ok))
            continue
        for cmd in iter_eval_strings(eval_arg, active_constants):
            clean = cmd.lstrip("/")
            if clean:
                specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}")))
    specs.extend(_extract_commands_kw_specs(node.keywords, active_constants))
    return specs


def _extract_command_in_specs(node: ast.Call, active_constants: dict[str, Any]) -> list[CommandRouteSpec]:
    assert isinstance(node.func, ast.Attribute)
    if classify_operand_source(node.func.value) != "command":
        return []
    norm = extract_normalization(node.func.value)
    specs: list[CommandRouteSpec] = []
    for item in iter_eval_strings(node.args[0], active_constants):
        if item.startswith("/"):
            clean = item.lstrip("/")
            if clean:
                specs.append(CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}", normalization=norm)))
        else:
            specs.append(CommandRouteSpec(item, "text", RoutePattern("text", item, normalization=norm)))
    return specs


def _extract_command_text_method_specs(
    node: ast.Call, call_name: str, active_constants: dict[str, Any]
) -> list[CommandRouteSpec] | None:
    assert isinstance(node.func, ast.Attribute)
    if call_name in ("startswith", "endswith") and (len(node.args) != 1 or node.keywords):
        return None
    norm = extract_normalization(node.func.value)
    pattern_nodes = list(node.args[:1])
    if not pattern_nodes and call_name == "regexp":
        pattern_nodes = [kw.value for kw in node.keywords if kw.arg == "pattern"]
    specs: list[CommandRouteSpec] = []
    for p_node in pattern_nodes:
        if call_name == "regexp":
            from_start = regexp_mode_from_start(node, active_constants)
            for item, rflags, flags_ok in regexp_specs_from_node(p_node, active_constants):
                route = RoutePattern("text", item, "regex", norm, regex_flags=rflags, match_from_start=from_start)
                specs.append(CommandRouteSpec(f"re:{item}", "text_pattern", route, has_unknown_alternative=not flags_ok))
            continue
        fmt = {"startswith": ("prefix", "{item}*"), "endswith": ("suffix", "*{item}"), "contains": ("contains", "*{item}*")}
        match_kind, label_tmpl = fmt[call_name]
        for item in iter_eval_strings(p_node, active_constants):
            specs.append(CommandRouteSpec(label_tmpl.format(item=item), "text_pattern", RoutePattern("text", item, match_kind, norm)))  # type: ignore[arg-type]
    return specs


def _eval_command_call_specs(node: ast.Call, active_constants: dict[str, Any]) -> list[CommandRouteSpec] | None:
    call_name = getattr(node.func, "attr", None) or getattr(node.func, "id", "") or ""
    call_low = call_name.lower()
    if call_low == "as_" and isinstance(node.func, ast.Attribute):
        return _eval_command_filter_specs(node.func.value, active_constants)
    if call_low in ("and_f", "all_", "or_f", "any_"):
        return _combine_command_specs(node.args, is_and=call_low in ("and_f", "all_"), active_constants=active_constants)
    if call_low == "invert_f":
        return None

    specs: list[CommandRouteSpec] | None
    if call_name == "CommandStart":
        specs = [CommandRouteSpec("start", "command", RoutePattern("command", "/start"))]
    elif call_name == "Command":
        specs = _extract_command_ctor_specs(node, active_constants)
    elif call_name == "in_" and isinstance(node.func, ast.Attribute) and node.args:
        specs = _extract_command_in_specs(node, active_constants)
    elif (
        call_name in ("startswith", "endswith", "contains", "regexp")
        and isinstance(node.func, ast.Attribute)
        and classify_operand_source(node.func.value) == "command"
    ):
        specs = _extract_command_text_method_specs(node, call_name, active_constants)
        if specs is None:
            return None
    else:
        specs = _extract_commands_kw_specs(node.keywords, active_constants)
    deduped = _dedupe_command_specs(specs)
    return deduped if deduped else None


def _eval_command_filter_specs(expr: ast.AST, active_constants: dict[str, Any]) -> list[CommandRouteSpec] | None:
    if isinstance(expr, ast.Lambda):
        return _eval_command_filter_specs(expr.body, active_constants)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.Invert, ast.Not)):
        return None
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return _combine_command_specs(expr.values, is_and=isinstance(expr.op, ast.And), active_constants=active_constants)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_command_specs([expr.left, expr.right], is_and=isinstance(expr.op, ast.BitAnd), active_constants=active_constants)
    if isinstance(expr, ast.Compare):
        specs = [
            CommandRouteSpec(r.value.lstrip("/") if r.kind == "command" else r.value, r.kind, r)
            for r in extract_comparison_patterns(expr, active_constants)
            if r.kind in ("command", "text")
        ]
        deduped = _dedupe_command_specs(specs)
        return deduped if deduped else None
    if isinstance(expr, ast.Call):
        return _eval_command_call_specs(expr, active_constants)
    return None


def _combine_command_specs(
    nodes: Sequence[ast.AST], is_and: bool, active_constants: dict[str, Any]
) -> list[CommandRouteSpec] | None:
    acc: list[CommandRouteSpec] | None = None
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
            if sub:
                acc = _dedupe_command_specs([*(acc or []), *sub])
    if not is_and and acc is not None and had_unknown:
        acc = [CommandRouteSpec(s.pattern, s.kind, s.route, has_unknown_alternative=True) for s in acc]
    return acc


def _decorator_has_command_or_text_filter(dec: ast.AST) -> bool:
    for node in ast.walk(dec):
        if isinstance(node, ast.Call) and (getattr(node.func, "attr", None) or getattr(node.func, "id", "") or "") in ("Command", "CommandStart"):
            return True
        if isinstance(node, ast.keyword) and node.arg in ("commands", "regexp", "text"):
            return True
    return False


def _extract_command_call_decorator(dec: ast.Call, active_constants: dict[str, Any]) -> list[CommandRouteSpec] | None:
    filter_nodes: list[ast.AST] = list(dec.args)
    kw_specs: list[CommandRouteSpec] = []
    for kw in dec.keywords:
        if kw.arg in ("func", "filter", "filters"):
            filter_nodes.append(kw.value)
        elif kw.arg == "commands":
            kw_specs.extend(_extract_commands_kw_specs([kw], active_constants))
        elif kw.arg == "regexp":
            if isinstance(kw.value, ast.Call) and getattr(kw.value.func, "attr", None) == "compile" and kw.value.args:
                for pat, rflags, flags_ok in regexp_specs_from_node(kw.value, active_constants):
                    kw_specs.append(
                        CommandRouteSpec(
                            f"re:{pat}",
                            "text_pattern",
                            RoutePattern("text", pat, "regex", regex_flags=rflags),
                            has_unknown_alternative=not flags_ok,
                        )
                    )
            else:
                for pat in iter_eval_strings(kw.value, active_constants):
                    kw_specs.append(CommandRouteSpec(f"re:{pat}", "text_pattern", RoutePattern("text", pat, "regex")))
    evaluated: list[CommandRouteSpec] | None = _dedupe_command_specs(kw_specs) if kw_specs else None
    if filter_nodes:
        arg_eval = _combine_command_specs(filter_nodes, is_and=True, active_constants=active_constants)
        if arg_eval is not None:
            evaluated = arg_eval if evaluated is None else _intersect_command_specs(evaluated, arg_eval)
    return evaluated


def _fallback_command_from_func_name(func_name: str) -> list[CommandRouteSpec]:
    if func_name.startswith(("cmd_", "command_")):
        clean = func_name.split("_", 1)[1]
        return _dedupe_command_specs([CommandRouteSpec(clean, "command", RoutePattern("command", f"/{clean}"))])
    if func_name in ("start", "start_handler", "start_command"):
        return [CommandRouteSpec("start", "command", RoutePattern("command", "/start"))]
    return []


def extract_command_decorator_patterns_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> list[CommandRouteSpec]:
    """Извлекает спецификации команд/текста с метаданными RoutePattern из AST декоратора."""
    evaluated = (
        _extract_command_call_decorator(dec, active_constants)
        if isinstance(dec, ast.Call)
        else _eval_command_filter_specs(dec, active_constants)
    )
    if evaluated is not None:
        return evaluated
    if decorator_has_state_filter(dec) or expr_has_inversion(dec) or _decorator_has_command_or_text_filter(dec):
        return []
    return _fallback_command_from_func_name(func_name)


def extract_command_decorator_routes_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> list[tuple[str, str]]:
    """Извлекает пары `(pattern, kind)` из AST декоратора обработчика сообщений."""
    return [
        (spec.pattern, spec.kind)
        for spec in extract_command_decorator_patterns_ast(dec, func_name, active_constants)
    ]
