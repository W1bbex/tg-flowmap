"""Точка входа статического AST-вычислителя и извлечение констант модуля."""

from __future__ import annotations

import ast
from collections.abc import Callable
from typing import Any

from tg_flowmap.sast.eval_calls import eval_call, eval_dict_comp, eval_list_comp, eval_set_comp
from tg_flowmap.sast.eval_ops import (
    eval_bin_op,
    eval_bool_op,
    eval_compare,
    eval_constant,
    eval_if_exp,
    eval_joined_str,
    eval_unary_op,
)
from tg_flowmap.sast.eval_types import (
    MAX_EVAL_STRING_LENGTH,
    UNRESOLVED,
    EvalFn,
    StaticEnumMember,
    StaticRecord,
    is_unresolved,
    make_placeholder,
    normalize_static_dict_key,
)

__all__ = [
    "MAX_EVAL_STRING_LENGTH",
    "NODE_EVALUATORS",
    "StaticEnumMember",
    "StaticRecord",
    "UNRESOLVED",
    "ast_to_value",
    "evaluate_ast_node",
    "extract_module_constants",
    "is_unresolved",
]


def _resolve_scoped_binding(
    name_id: str,
    val: Any,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    *,
    in_local: bool,
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if isinstance(val, list) and val and all(isinstance(item, ast.AST) for item in val):
        resolved: Any = make_placeholder(f"${name_id}")
        target_scope = local_vars if in_local else global_vars
        for idx, ast_node in enumerate(val):
            step_scope = dict(target_scope)
            if idx == 0:
                step_scope.pop(name_id, None)
            else:
                step_scope[name_id] = resolved
            resolved = eval_fn(
                ast_node,
                step_scope if in_local else local_vars,
                global_vars if in_local else step_scope,
                depth + 1,
                max_depth,
            )
        return resolved
    if isinstance(val, ast.AST):
        return eval_fn(val, local_vars, global_vars, depth + 1, max_depth)
    return val


def _eval_name(
    node: ast.Name,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if local_vars and node.id in local_vars:
        return _resolve_scoped_binding(
            node.id,
            local_vars[node.id],
            local_vars,
            global_vars,
            in_local=True,
            depth=depth,
            max_depth=max_depth,
            eval_fn=eval_fn,
        )
    if global_vars and node.id in global_vars:
        return _resolve_scoped_binding(
            node.id,
            global_vars[node.id],
            local_vars,
            global_vars,
            in_local=False,
            depth=depth,
            max_depth=max_depth,
            eval_fn=eval_fn,
        )
    return make_placeholder(f"${node.id}")


def _eval_attribute(
    node: ast.Attribute,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    parent_val = eval_fn(node.value, local_vars, global_vars, depth + 1, max_depth)
    if isinstance(parent_val, StaticRecord):
        return parent_val.fields.get(node.attr, UNRESOLVED)
    if isinstance(parent_val, StaticEnumMember):
        if node.attr == "value":
            return parent_val.value
        if node.attr == "name":
            return parent_val.name
        return UNRESOLVED
    if isinstance(parent_val, str) and is_unresolved(parent_val):
        return make_placeholder(f"{parent_val}.{node.attr}")
    return make_placeholder(f"${node.attr}")


def _eval_dict(
    node: ast.Dict,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    out: dict[Any, Any] = {}
    for k, v in zip(node.keys, node.values, strict=True):
        if k is None:
            unpacked = eval_fn(v, local_vars, global_vars, depth + 1, max_depth)
            if not isinstance(unpacked, dict):
                return UNRESOLVED
            out.update(unpacked)
        else:
            key_val = normalize_static_dict_key(eval_fn(k, local_vars, global_vars, depth + 1, max_depth))
            if key_val is not UNRESOLVED:
                out[key_val] = eval_fn(v, local_vars, global_vars, depth + 1, max_depth)
    return out


def _eval_list(
    node: ast.List,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    return [eval_fn(elt, local_vars, global_vars, depth + 1, max_depth) for elt in node.elts]


def _eval_tuple(
    node: ast.Tuple,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    return tuple(eval_fn(elt, local_vars, global_vars, depth + 1, max_depth) for elt in node.elts)


def _eval_set(
    node: ast.Set,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    result: set[Any] = set()
    for elt in node.elts:
        val = eval_fn(elt, local_vars, global_vars, depth + 1, max_depth)
        if val is UNRESOLVED:
            return UNRESOLVED
        try:
            result.add(val)
        except TypeError:
            return UNRESOLVED
    return result


def _eval_subscript(
    node: ast.Subscript,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    val = eval_fn(node.value, local_vars, global_vars, depth + 1, max_depth)
    key = eval_fn(node.slice, local_vars, global_vars, depth + 1, max_depth)

    if isinstance(val, dict):
        if key is UNRESOLVED:
            return UNRESOLVED
        try:
            return val[key] if key in val else UNRESOLVED
        except TypeError:
            return UNRESOLVED
    if isinstance(val, (list, tuple)) and type(key) is int:
        try:
            return val[key]
        except IndexError:
            return UNRESOLVED
    if isinstance(val, str) and is_unresolved(val):
        return make_placeholder(f"{val}[{key}]")
    return UNRESOLVED


NODE_EVALUATORS: dict[type, Callable[..., Any]] = {
    ast.Constant: eval_constant,
    ast.UnaryOp: eval_unary_op,
    ast.BinOp: eval_bin_op,
    ast.JoinedStr: eval_joined_str,
    ast.IfExp: eval_if_exp,
    ast.Compare: eval_compare,
    ast.BoolOp: eval_bool_op,
    ast.Name: _eval_name,
    ast.Attribute: _eval_attribute,
    ast.Call: eval_call,
    ast.Dict: _eval_dict,
    ast.List: _eval_list,
    ast.Tuple: _eval_tuple,
    ast.Set: _eval_set,
    ast.ListComp: eval_list_comp,
    ast.SetComp: eval_set_comp,
    ast.DictComp: eval_dict_comp,
    ast.Subscript: _eval_subscript,
}


def _strip_unresolved(val: Any) -> Any:
    if val is UNRESOLVED:
        return None
    if isinstance(val, list):
        return [_strip_unresolved(x) for x in val]
    if isinstance(val, tuple):
        return tuple(_strip_unresolved(x) for x in val)
    if isinstance(val, dict):
        return {_strip_unresolved(k): _strip_unresolved(v) for k, v in val.items()}
    if isinstance(val, set):
        return {_strip_unresolved(x) for x in val}
    return val


def _eval_ast_node(
    node: ast.AST,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    if depth > max_depth or node is None:
        return UNRESOLVED
    evaluator = NODE_EVALUATORS.get(type(node))
    if evaluator is not None:
        return evaluator(node, local_vars, global_vars, depth, max_depth, _eval_ast_node)
    return UNRESOLVED


def evaluate_ast_node(
    node: ast.AST,
    local_vars: dict[str, Any] | None = None,
    global_vars: dict[str, Any] | None = None,
    depth: int = 0,
    max_depth: int = 20,
) -> Any:
    """Best-effort extraction of literal values or string representations from AST nodes."""
    if depth > max_depth or node is None:
        return None
    if local_vars is None:
        local_vars = {}
    if global_vars is None:
        global_vars = {}
    raw = _eval_ast_node(node, local_vars, global_vars, depth, max_depth)
    return _strip_unresolved(raw)


def ast_to_value(
    node: ast.AST,
    local_vars: dict[str, Any] | None = None,
    global_vars: dict[str, Any] | None = None,
) -> Any:
    """Публичный хелпер для вычисления AST-узла в статическое значение."""
    return evaluate_ast_node(node, local_vars, global_vars)


def _extract_assign_constant(node: ast.Assign, constants: dict[str, Any]) -> None:
    val = evaluate_ast_node(node.value, global_vars=constants)
    for target in node.targets:
        if isinstance(target, ast.Name):
            constants[target.id] = val
            continue
        if (
            isinstance(target, (ast.Tuple, ast.List))
            and target.elts
            and all(isinstance(elt, ast.Name) for elt in target.elts)
            and isinstance(val, (list, tuple))
            and len(target.elts) == len(val)
        ):
            for elt, item in zip(target.elts, val, strict=True):
                assert isinstance(elt, ast.Name)
                constants[elt.id] = item


def _is_enum_class(node: ast.ClassDef) -> bool:
    return any(
        (getattr(b, "id", None) or getattr(b, "attr", None) or "") in ("Enum", "IntEnum", "StrEnum")
        for b in node.bases
    )


def _extract_enum_member_value(
    stmt: ast.Assign,
    enum_fields: dict[str, Any],
    constants: dict[str, Any],
) -> tuple[bool, Any]:
    raw_val = evaluate_ast_node(stmt.value, local_vars=enum_fields, global_vars=constants)
    is_alias_or_member = isinstance(raw_val, StaticEnumMember)
    member_val = raw_val.value if is_alias_or_member else raw_val
    is_static = isinstance(stmt.value, ast.Constant) or is_alias_or_member or (
        isinstance(member_val, (str, int, float, bool)) and not is_unresolved(member_val)
    )
    return is_static, member_val


def _extract_enum_class_constants(node: ast.ClassDef, constants: dict[str, Any]) -> None:
    enum_fields: dict[str, Any] = {}
    canonical_by_val: dict[tuple[type, Any], StaticEnumMember] = {}
    for stmt in node.body:
        if not isinstance(stmt, ast.Assign):
            continue
        is_static, member_val = _extract_enum_member_value(stmt, enum_fields, constants)
        if not is_static:
            continue
        for target in stmt.targets:
            if not isinstance(target, ast.Name):
                continue
            cache_key = (type(member_val), member_val)
            member = canonical_by_val.get(cache_key)
            if member is None:
                member = StaticEnumMember(target.id, member_val)
                canonical_by_val[cache_key] = member
            enum_fields[target.id] = member
    if enum_fields:
        constants[node.name] = StaticRecord(enum_fields)


def extract_module_constants(tree: ast.AST) -> dict[str, Any]:
    """Extracts top-level constants (UPPERCASE or PascalCase) from module AST."""
    constants: dict[str, Any] = {}
    if not isinstance(tree, ast.Module):
        return constants
    for node in tree.body:
        if isinstance(node, ast.Assign):
            _extract_assign_constant(node, constants)
        elif isinstance(node, ast.AnnAssign):
            if node.value and isinstance(node.target, ast.Name):
                constants[node.target.id] = evaluate_ast_node(node.value, global_vars=constants)
        elif isinstance(node, ast.ClassDef) and _is_enum_class(node):
            _extract_enum_class_constants(node, constants)
    return constants
