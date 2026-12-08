from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple
import re

from tg_flowmap.sast.evaluator import _ast_to_value

_CALLBACK_VAR_NAMES = ("data", "call_data", "callback_data", "cb_data", "query_data")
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


def _classify_operand_source(node: ast.AST) -> Optional[str]:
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


def _extract_compare_routes(compare: ast.Compare, active_constants: dict[str, Any]) -> List[Tuple[str, str]]:
    routes: List[Tuple[str, str]] = []
    left_kind = _classify_operand_source(compare.left)
    left_val = _ast_to_value(compare.left, {}, active_constants)

    for op, comp in zip(compare.ops, compare.comparators):
        comp_kind = _classify_operand_source(comp)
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


def _extract_startswith_routes(call_node: ast.Call, active_constants: dict[str, Any]) -> List[Tuple[str, str]]:
    if not isinstance(call_node.func, ast.Attribute) or call_node.func.attr != "startswith" or not call_node.args:
        return []
    val_kind = _classify_operand_source(call_node.func.value)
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
        routes.append((f"{val_str}*" if val_kind == "callback" else val_str, val_kind))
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


@dataclass(frozen=True)
class _CallbackRouteSpec:
    pattern: str
    extra_aliases: tuple[str, ...] = ()


def _dedupe_callback_specs(specs: List[_CallbackRouteSpec]) -> List[_CallbackRouteSpec]:
    by_pat: dict[str, _CallbackRouteSpec] = {}
    order: List[str] = []
    for spec in specs:
        if spec.pattern not in by_pat:
            by_pat[spec.pattern] = spec
            order.append(spec.pattern)
        else:
            existing = by_pat[spec.pattern]
            if spec.extra_aliases:
                merged_aliases = tuple(dict.fromkeys([*existing.extra_aliases, *spec.extra_aliases]))
                by_pat[spec.pattern] = _CallbackRouteSpec(spec.pattern, merged_aliases)
    return [by_pat[p] for p in order]


def _intersect_callback_specs(
    left: List[_CallbackRouteSpec],
    right: List[_CallbackRouteSpec],
) -> List[_CallbackRouteSpec]:
    matched: List[_CallbackRouteSpec] = []
    for spec_a in left:
        for spec_b in right:
            cand: Optional[_CallbackRouteSpec] = None
            pat_a, pat_b = spec_a.pattern, spec_b.pattern
            if pat_a == pat_b:
                common_aliases = tuple(a for a in spec_a.extra_aliases if a in spec_b.extra_aliases)
                cand = _CallbackRouteSpec(pat_a, common_aliases)
            elif (
                pat_a.endswith("*")
                and len(pat_a) > 1
                and pat_b.endswith("*")
                and len(pat_b) > 1
            ):
                pa, pb = pat_a[:-1], pat_b[:-1]
                if pa.startswith(pb):
                    common_aliases = tuple(a for a in spec_a.extra_aliases if a.startswith(pb) or a in spec_b.extra_aliases)
                    cand = _CallbackRouteSpec(pat_a, common_aliases)
                elif pb.startswith(pa):
                    common_aliases = tuple(a for a in spec_b.extra_aliases if a.startswith(pa) or a in spec_a.extra_aliases)
                    cand = _CallbackRouteSpec(pat_b, common_aliases)
            elif pat_a.endswith("*") and len(pat_a) > 1:
                if pat_b.startswith(pat_a[:-1]) or pat_b in spec_a.extra_aliases:
                    cand = _CallbackRouteSpec(pat_b, ())
            elif pat_b.endswith("*") and len(pat_b) > 1:
                if pat_a.startswith(pat_b[:-1]) or pat_a in spec_b.extra_aliases:
                    cand = _CallbackRouteSpec(pat_a, ())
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


def _eval_callback_factory_filter(node: ast.Call, active_constants: dict[str, Any]) -> Optional[List[_CallbackRouteSpec]]:
    factory_name = getattr(node.func.value, "id", "") or getattr(node.func.value, "attr", "")
    if not factory_name:
        return None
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
        return [_CallbackRouteSpec(f"{factory_name}:*", (factory_name,))]
    return [_CallbackRouteSpec(f"{factory_name}:{act}") for act in actions]


def _eval_callback_filter_expr(expr: ast.AST, active_constants: dict[str, Any]) -> Optional[List[_CallbackRouteSpec]]:
    """Evaluates boolean AND/OR semantics for callback decorator filter expressions.

    Returns:
        None when the expression places no callback_data constraint,
        [] when callback_data constraints contradict each other,
        or the list of matched callback route specs.
    """
    if isinstance(expr, ast.Lambda):
        return _eval_callback_filter_expr(expr.body, active_constants)

    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.Invert, ast.Not)):
        return None

    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return _combine_callback_exprs(expr.values, is_and=isinstance(expr.op, ast.And), active_constants=active_constants)

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr)):
        return _combine_callback_exprs(
            [expr.left, expr.right],
            is_and=isinstance(expr.op, ast.BitAnd),
            active_constants=active_constants,
        )

    if isinstance(expr, ast.Compare):
        specs = [
            _CallbackRouteSpec(val)
            for val, kind in _extract_compare_routes(expr, active_constants)
            if kind == "callback"
        ]
        return _dedupe_callback_specs(specs) if specs else None

    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute):
            attr = expr.func.attr
            if attr == "startswith":
                specs = [
                    _CallbackRouteSpec(val)
                    for val, kind in _extract_startswith_routes(expr, active_constants)
                    if kind == "callback"
                ]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "in_" and expr.args and _classify_operand_source(expr.func.value) == "callback":
                specs = [_CallbackRouteSpec(item) for item in _iter_eval_strings(expr.args[0], active_constants)]
                return _dedupe_callback_specs(specs) if specs else None
            if attr == "filter":
                return _eval_callback_factory_filter(expr, active_constants)

        call_name = (getattr(expr.func, "attr", None) or getattr(expr.func, "id", "") or "").lower()
        if call_name in ("and_f", "all_"):
            return _combine_callback_exprs(expr.args, is_and=True, active_constants=active_constants)
        if call_name in ("or_f", "any_"):
            return _combine_callback_exprs(expr.args, is_and=False, active_constants=active_constants)
        if call_name == "invert_f":
            return None

    return None


def _combine_callback_exprs(
    nodes: Sequence[ast.AST],
    is_and: bool,
    active_constants: dict[str, Any],
) -> Optional[List[_CallbackRouteSpec]]:
    acc: Optional[List[_CallbackRouteSpec]] = None
    for sub_node in nodes:
        sub = _eval_callback_filter_expr(sub_node, active_constants)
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


def _expr_has_inversion(expr: ast.AST) -> bool:
    for node in ast.walk(expr):
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Invert, ast.Not)):
            return True
        if isinstance(node, ast.Call):
            call_name = (getattr(node.func, "attr", None) or getattr(node.func, "id", "") or "").lower()
            if call_name == "invert_f":
                return True
    return False


def _extract_callback_decorator_specs_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[_CallbackRouteSpec]:
    if isinstance(dec, ast.Call):
        filter_nodes: List[ast.AST] = list(dec.args)
        for kw in dec.keywords:
            if kw.arg in ("func", "filter", "filters"):
                filter_nodes.append(kw.value)
        if filter_nodes:
            evaluated = _combine_callback_exprs(filter_nodes, is_and=True, active_constants=active_constants)
            if evaluated is not None:
                return evaluated
    else:
        evaluated = _eval_callback_filter_expr(dec, active_constants)
        if evaluated is not None:
            return evaluated

    if _decorator_has_state_filter(dec) or _expr_has_inversion(dec):
        return []

    dec_str = ast.unparse(dec) if hasattr(ast, "unparse") else ""
    fallback_routes = _extract_callback_decorator_routes(dec_str, func_name)
    specs: List[_CallbackRouteSpec] = []
    seen: set[str] = set()
    for route in fallback_routes:
        if route in seen:
            continue
        seen.add(route)
        aliases = (route[:-2],) if route.endswith(":*") and f"{route[:-2]}.filter(" in dec_str else ()
        specs.append(_CallbackRouteSpec(route, aliases))
    return specs


def _extract_callback_decorator_routes_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[str]:
    return [spec.pattern for spec in _extract_callback_decorator_specs_ast(dec, func_name, active_constants)]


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
        if _classify_operand_source(node.func.value) == "command":
            for item in _iter_eval_strings(node.args[0], active_constants):
                if item.startswith("/"):
                    routes.append((item.lstrip("/"), "command"))
                else:
                    routes.append((item, "text"))
    elif (
        call_name in ("startswith", "endswith", "contains", "regexp")
        and isinstance(node.func, ast.Attribute)
        and _classify_operand_source(node.func.value) == "command"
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
        for val, kind in _extract_compare_routes(expr, active_constants):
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


def _extract_command_decorator_routes_ast(
    dec: ast.AST, func_name: str, active_constants: dict[str, Any]
) -> List[Tuple[str, str]]:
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


def _extract_callback_decorator_routes(dec_str: str, func_name: str) -> List[str]:
    routes: List[str] = []
    for m in re.finditer(r'F\.data\s*==\s*["\']([^"\']+)["\']', dec_str):
        routes.append(m.group(1))
    for m in re.finditer(r'F\.data\.startswith\(\s*["\']([^"\']+)["\']', dec_str):
        routes.append(f"{m.group(1)}*")
    for m in re.finditer(r'F\.data\.in_\(\s*[\[\(\{]([^\]\)\}]+)[\]\)\}]\s*\)', dec_str):
        for item in re.finditer(r'["\']([\w:-]+)["\']', m.group(1)):
            routes.append(item.group(1))
    for m in re.finditer(r'(\w+Callback\w*)\.filter\(([^)]*)\)', dec_str):
        factory_name = m.group(1)
        act_m = re.search(r'action\s*==\s*["\']([\w:-]+)["\']', m.group(2))
        routes.append(f"{factory_name}:{act_m.group(1)}" if act_m else f"{factory_name}:*")
    return routes


class RouteExtractorMixin:
    """Mixin inspecting if-routes, match-routes, and aiogram/telebot decorated handlers."""

    def _extract_handlers(self, tree: ast.AST, filepath: Path) -> None:
        """Finds if-else blocks, match-case, or decorators handling callback_data or commands."""
        self.state.current_filepath = filepath
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                self._inspect_if_route(node, filepath)
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                self._inspect_match_route(node, filepath)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._inspect_decorated_handler(node, filepath)

    def _inspect_match_route(self, match_node: Any, filepath: Path) -> None:
        """Handles Python 3.10+ match ... case statements."""
        subject = getattr(match_node, "subject", None)
        kind = _classify_operand_source(subject) if subject is not None else None
        if kind is None:
            sub_name = getattr(subject, "id", "") or getattr(subject, "attr", "")
            if sub_name in ("data", "call_data", "callback_data"):
                kind = "callback"
            else:
                return

        active_constants = self._get_constants_for_file(filepath)
        for case in getattr(match_node, "cases", []):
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
            text_template, kb_ref, inline_kb = self._find_message_dispatch(case.body, filepath)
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
        route_keys = self._extract_route_conditions(if_node.test)
        if not route_keys:
            return

        text_template, kb_ref, inline_kb = self._find_message_dispatch(if_node.body, filepath)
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
                out.extend(RouteExtractorMixin._flatten_and_operands(sub))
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

    def _extract_route_conditions(self, test_node: ast.AST) -> List[Tuple[str, str]]:
        if isinstance(test_node, ast.BoolOp):
            if isinstance(test_node.op, ast.Or):
                routes: List[Tuple[str, str]] = []
                seen: set[Tuple[str, str]] = set()
                for val_sub in test_node.values:
                    for item in self._extract_route_conditions(val_sub):
                        if item not in seen:
                            seen.add(item)
                            routes.append(item)
                return routes

            if isinstance(test_node.op, ast.And):
                merged_by_kind: dict[str, List[str]] = {}
                for operand in self._flatten_and_operands(test_node):
                    sub_routes = self._extract_route_conditions(operand)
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

        active_constants = self._get_constants_for_file()
        if isinstance(test_node, ast.Compare):
            return _extract_compare_routes(test_node, active_constants)
        if isinstance(test_node, ast.Call):
            return _extract_startswith_routes(test_node, active_constants)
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

    def _inspect_decorated_handler(self, func_node: ast.FunctionDef | ast.AsyncFunctionDef, filepath: Path) -> None:
        """Handles aiogram / telebot decorators: `@dp.callback_query(...)` or `@dp.message(Command(...))`."""
        active_constants = self._get_constants_for_file(filepath)
        for dec in func_node.decorator_list:
            dec_kind = self._decorator_kind(dec)

            if dec_kind == "callback":
                specs = _extract_callback_decorator_specs_ast(dec, func_node.name, active_constants)
                if not specs:
                    continue
                text_template, kb_ref, inline_kb = self._find_message_dispatch(func_node.body, filepath)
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
                commands = _extract_command_decorator_routes_ast(dec, func_node.name, active_constants)
                if not commands:
                    continue
                text_template, kb_ref, inline_kb = self._find_message_dispatch(func_node.body, filepath)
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
