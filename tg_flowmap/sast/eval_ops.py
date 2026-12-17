"""Операции над литералами, бинарными/унарными выражениями и f-string для AST-вычислителя."""

from __future__ import annotations

import ast
import operator
import re
from typing import Any, Callable, Dict, Optional

from tg_flowmap.sast.eval_types import (
    MAX_EVAL_STRING_LENGTH,
    EvalFn,
    is_number,
    is_unresolved,
    safe_to_str,
)

_BINARY_NUMERIC_OPS: Dict[type, Callable[[Any, Any], Any]] = {
    ast.Mult: operator.mul,
    ast.Add: operator.add,
    ast.Sub: operator.sub,
}
_ZERO_GUARDED_NUMERIC_OPS: Dict[type, Callable[[Any, Any], Any]] = {
    ast.FloorDiv: operator.floordiv,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
}
_CONVERSION_MAP: Dict[int, str] = {115: "str", 114: "repr", 97: "ascii"}


def eval_constant(
    node: ast.Constant,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    return node.value


def eval_unary_op(
    node: ast.UnaryOp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    val = eval_fn(node.operand, local_vars, global_vars, depth + 1, max_depth)
    if isinstance(node.op, ast.Not):
        return None if is_unresolved(val) else (not val)
    if isinstance(node.op, ast.USub) and is_number(val):
        return -val
    if isinstance(node.op, ast.UAdd) and is_number(val):
        return +val
    if isinstance(node.op, ast.Invert) and type(val) is int:
        return ~val
    return val


def _eval_str_mult(text: str, count: int) -> Optional[str]:
    if count <= 0:
        return ""
    if text and len(text) * count > MAX_EVAL_STRING_LENGTH:
        return None
    return text * count


def _eval_numeric_bin_op(op: ast.operator, left: Any, right: Any) -> Any:
    if not (is_number(left) and is_number(right)):
        return None
    op_type = type(op)
    direct_fn = _BINARY_NUMERIC_OPS.get(op_type)
    if direct_fn is not None:
        try:
            return direct_fn(left, right)
        except (OverflowError, ValueError):
            return None
    guarded_fn = _ZERO_GUARDED_NUMERIC_OPS.get(op_type)
    if guarded_fn is not None and right != 0:
        try:
            return guarded_fn(left, right)
        except (OverflowError, ZeroDivisionError, ValueError):
            return None
    return None


def eval_bin_op(
    node: ast.BinOp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    left = eval_fn(node.left, local_vars, global_vars, depth + 1, max_depth)
    right = eval_fn(node.right, local_vars, global_vars, depth + 1, max_depth)
    if isinstance(node.op, ast.Mult):
        if isinstance(left, str) and type(right) is int:
            return _eval_str_mult(left, right)
        if type(left) is int and isinstance(right, str):
            return _eval_str_mult(right, left)
    elif isinstance(node.op, ast.Add) and isinstance(left, str) and isinstance(right, str):
        if len(left) + len(right) > MAX_EVAL_STRING_LENGTH:
            return None
        return left + right
    return _eval_numeric_bin_op(node.op, left, right)


def eval_format_spec(
    spec: Optional[ast.expr],
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Optional[str]:
    if spec is None:
        return None
    if isinstance(spec, ast.Constant):
        res = safe_to_str(spec.value)
        return res if (res is not None and len(res) <= 128) else None
    if not isinstance(spec, ast.JoinedStr):
        return None
    spec_parts: list[str] = []
    for item in spec.values:
        if isinstance(item, ast.Constant):
            part_str = safe_to_str(item.value)
        elif isinstance(item, ast.FormattedValue):
            item_val = eval_fn(item.value, local_vars, global_vars, depth + 1, max_depth)
            part_str = None if is_unresolved(item_val) else safe_to_str(item_val)
        else:
            part_str = None
        if part_str is None:
            return None
        spec_parts.append(part_str)
    res = "".join(spec_parts)
    return res if len(res) <= 128 else None


def _format_spec_exceeds_limit(fmt_spec: str, max_len: int) -> bool:
    return any(int(match) > max_len for match in re.findall(r"\d+", fmt_spec))


def _format_joined_value(
    part: ast.FormattedValue,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Optional[str]:
    val = eval_fn(part.value, local_vars, global_vars, depth + 1, max_depth)
    if is_unresolved(val):
        return "*"
    conv = _CONVERSION_MAP.get(part.conversion)
    if conv is not None:
        val = safe_to_str(val, conv)
        if val is None:
            return None
    if part.format_spec is None:
        return safe_to_str(val, "str")
    fmt_spec = eval_format_spec(part.format_spec, local_vars, global_vars, depth, max_depth, eval_fn)
    if fmt_spec is None:
        return "*"
    if _format_spec_exceeds_limit(fmt_spec, MAX_EVAL_STRING_LENGTH):
        return None
    try:
        return format(val, fmt_spec)
    except (ValueError, TypeError, OverflowError):
        return "*"


def eval_joined_str(
    node: ast.JoinedStr,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    parts: list[str] = []
    total_len = 0
    for part in node.values:
        if isinstance(part, ast.Constant):
            piece = safe_to_str(part.value)
        elif isinstance(part, ast.FormattedValue):
            piece = _format_joined_value(part, local_vars, global_vars, depth, max_depth, eval_fn)
        else:
            piece = "*"
        if piece is None or total_len + len(piece) > MAX_EVAL_STRING_LENGTH:
            return None
        parts.append(piece)
        total_len += len(piece)
    return "".join(parts)


def eval_if_exp(
    node: ast.IfExp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    test_val = eval_fn(node.test, local_vars, global_vars, depth + 1, max_depth)
    body_val = eval_fn(node.body, local_vars, global_vars, depth + 1, max_depth)
    orelse_val = eval_fn(node.orelse, local_vars, global_vars, depth + 1, max_depth)
    if not is_unresolved(test_val):
        return body_val if bool(test_val) else orelse_val
    if body_val == orelse_val and body_val is not None:
        return body_val
    return None


def eval_compare(
    node: ast.Compare,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    left = eval_fn(node.left, local_vars, global_vars, depth + 1, max_depth)
    if len(node.ops) != 1 or len(node.comparators) != 1:
        return None
    op = node.ops[0]
    right = eval_fn(node.comparators[0], local_vars, global_vars, depth + 1, max_depth)
    if is_unresolved(left) or is_unresolved(right):
        return None
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if isinstance(op, (ast.In, ast.NotIn)):
        try:
            return (left in right) if isinstance(op, ast.In) else (left not in right)
        except TypeError:
            return None
    return None


def eval_bool_op(
    node: ast.BoolOp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if not isinstance(node.op, (ast.Or, ast.And)):
        return None
    stop_on_truthy = isinstance(node.op, ast.Or)
    last_v = None
    for val_node in node.values:
        val = eval_fn(val_node, local_vars, global_vars, depth + 1, max_depth)
        if is_unresolved(val):
            return None
        if bool(val) is stop_on_truthy:
            return val
        last_v = val
    return last_v
