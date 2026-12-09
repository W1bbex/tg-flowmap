from __future__ import annotations

import ast
import re
from typing import Any, Callable, Dict, Optional

MAX_EVAL_STRING_LENGTH = 4096


def _is_unresolved(val: Any) -> bool:
    return val is None or (isinstance(val, str) and val.startswith("$"))


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _safe_to_str(val: Any, conv: str = "str") -> Optional[str]:
    try:
        if conv == "repr":
            return repr(val)
        if conv == "ascii":
            return ascii(val)
        return str(val)
    except (ValueError, TypeError, OverflowError):
        return None


def _eval_constant(
    node: ast.Constant,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    return node.value


def _eval_unary_op(
    node: ast.UnaryOp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    val = evaluate_ast_node(node.operand, local_vars, global_vars, depth + 1, max_depth)
    if isinstance(node.op, ast.Not):
        if val is None or (isinstance(val, str) and val.startswith("$")):
            return None
        return not val
    if isinstance(node.op, ast.USub) and isinstance(val, (int, float)) and not isinstance(val, bool):
        return -val
    if isinstance(node.op, ast.UAdd) and isinstance(val, (int, float)) and not isinstance(val, bool):
        return +val
    if isinstance(node.op, ast.Invert) and type(val) is int:
        return ~val
    return val


def _eval_bin_op(
    node: ast.BinOp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    left = evaluate_ast_node(node.left, local_vars, global_vars, depth + 1, max_depth)
    right = evaluate_ast_node(node.right, local_vars, global_vars, depth + 1, max_depth)
    if isinstance(node.op, ast.Mult):
        if isinstance(left, str) and type(right) is int:
            if right <= 0:
                return ""
            if left and len(left) * right > MAX_EVAL_STRING_LENGTH:
                return None
            return left * right
        if type(left) is int and isinstance(right, str):
            if left <= 0:
                return ""
            if right and len(right) * left > MAX_EVAL_STRING_LENGTH:
                return None
            return left * right
        if _is_number(left) and _is_number(right):
            try:
                return left * right
            except (OverflowError, ValueError):
                return None
    elif isinstance(node.op, ast.Add):
        if isinstance(left, str) and isinstance(right, str):
            if len(left) + len(right) > MAX_EVAL_STRING_LENGTH:
                return None
            return left + right
        if _is_number(left) and _is_number(right):
            try:
                return left + right
            except (OverflowError, ValueError):
                return None
    elif isinstance(node.op, ast.Sub):
        if _is_number(left) and _is_number(right):
            try:
                return left - right
            except (OverflowError, ValueError):
                return None
    elif isinstance(node.op, ast.FloorDiv):
        if _is_number(left) and _is_number(right) and right != 0:
            try:
                return left // right
            except (OverflowError, ZeroDivisionError, ValueError):
                return None
    elif isinstance(node.op, ast.Div):
        if _is_number(left) and _is_number(right) and right != 0:
            try:
                return left / right
            except (OverflowError, ZeroDivisionError, ValueError):
                return None
    elif isinstance(node.op, ast.Mod):
        if _is_number(left) and _is_number(right) and right != 0:
            try:
                return left % right
            except (OverflowError, ZeroDivisionError, ValueError):
                return None
    return None


def _eval_format_spec(
    spec: Optional[ast.expr],
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Optional[str]:
    if spec is None:
        return None
    if isinstance(spec, ast.Constant):
        res = _safe_to_str(spec.value)
        return res if (res is not None and len(res) <= 128) else None
    if not isinstance(spec, ast.JoinedStr):
        return None
    spec_parts = []
    for item in spec.values:
        if isinstance(item, ast.Constant):
            part_str = _safe_to_str(item.value)
            if part_str is None:
                return None
            spec_parts.append(part_str)
        elif isinstance(item, ast.FormattedValue):
            item_val = evaluate_ast_node(item.value, local_vars, global_vars, depth + 1, max_depth)
            if _is_unresolved(item_val):
                return None
            item_str = _safe_to_str(item_val)
            if item_str is None:
                return None
            spec_parts.append(item_str)
        else:
            return None
    res = "".join(spec_parts)
    return res if len(res) <= 128 else None


def _format_spec_exceeds_limit(fmt_spec: str, max_len: int) -> bool:
    for match in re.findall(r"\d+", fmt_spec):
        if int(match) > max_len:
            return True
    return False


def _eval_joined_str(
    node: ast.JoinedStr,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    parts: list[str] = []
    total_len = 0

    def _append_piece(piece: str) -> bool:
        nonlocal total_len
        if total_len + len(piece) > MAX_EVAL_STRING_LENGTH:
            return False
        parts.append(piece)
        total_len += len(piece)
        return True

    for part in node.values:
        if isinstance(part, ast.Constant):
            part_str = _safe_to_str(part.value)
            if part_str is None or not _append_piece(part_str):
                return None
        elif isinstance(part, ast.FormattedValue):
            val = evaluate_ast_node(part.value, local_vars, global_vars, depth + 1, max_depth)
            if val is None or (isinstance(val, str) and val.startswith("$")):
                if not _append_piece("*"):
                    return None
                continue

            if part.conversion == 115:
                val = _safe_to_str(val, "str")
            elif part.conversion == 114:
                val = _safe_to_str(val, "repr")
            elif part.conversion == 97:
                val = _safe_to_str(val, "ascii")
            if val is None:
                return None

            if part.format_spec is not None:
                fmt_spec = _eval_format_spec(part.format_spec, local_vars, global_vars, depth, max_depth)
                if fmt_spec is None:
                    if not _append_piece("*"):
                        return None
                    continue
                if _format_spec_exceeds_limit(fmt_spec, MAX_EVAL_STRING_LENGTH):
                    return None
                try:
                    formatted = format(val, fmt_spec)
                except (ValueError, TypeError, OverflowError):
                    formatted = "*"
                if not _append_piece(formatted):
                    return None
            else:
                piece = _safe_to_str(val, "str")
                if piece is None or not _append_piece(piece):
                    return None
        else:
            if not _append_piece("*"):
                return None
    return "".join(parts)


def _eval_if_exp(
    node: ast.IfExp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    test_val = evaluate_ast_node(node.test, local_vars, global_vars, depth + 1, max_depth)
    body_val = evaluate_ast_node(node.body, local_vars, global_vars, depth + 1, max_depth)
    orelse_val = evaluate_ast_node(node.orelse, local_vars, global_vars, depth + 1, max_depth)
    if not _is_unresolved(test_val):
        return body_val if bool(test_val) else orelse_val
    if body_val == orelse_val and body_val is not None:
        return body_val
    return None


def _eval_compare(
    node: ast.Compare,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    left = evaluate_ast_node(node.left, local_vars, global_vars, depth + 1, max_depth)
    if len(node.ops) == 1 and len(node.comparators) == 1:
        op = node.ops[0]
        right = evaluate_ast_node(node.comparators[0], local_vars, global_vars, depth + 1, max_depth)
        if not _is_unresolved(left) and not _is_unresolved(right):
            if isinstance(op, ast.Eq):
                return left == right
            if isinstance(op, ast.NotEq):
                return left != right
            if isinstance(op, ast.In):
                try:
                    return left in right
                except TypeError:
                    pass
            if isinstance(op, ast.NotIn):
                try:
                    return left not in right
                except TypeError:
                    pass
    return None


def _eval_bool_op(
    node: ast.BoolOp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    if isinstance(node.op, ast.Or):
        last_known = None
        has_unresolved = False
        for val_node in node.values:
            v = evaluate_ast_node(val_node, local_vars, global_vars, depth + 1, max_depth)
            if _is_unresolved(v):
                has_unresolved = True
                continue
            last_known = v
            if bool(v):
                return v
        return None if has_unresolved else last_known
    if isinstance(node.op, ast.And):
        last_v = None
        for val_node in node.values:
            v = evaluate_ast_node(val_node, local_vars, global_vars, depth + 1, max_depth)
            if _is_unresolved(v):
                return None
            if not bool(v):
                return v
            last_v = v
        return last_v
    return None


def _eval_name(
    node: ast.Name,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    if local_vars and node.id in local_vars:
        val = local_vars[node.id]
        if isinstance(val, list) and val and all(isinstance(item, ast.AST) for item in val):
            resolved: Any = f"${node.id}"
            for idx, ast_node in enumerate(val):
                step_locals = dict(local_vars)
                if idx == 0:
                    step_locals.pop(node.id, None)
                else:
                    step_locals[node.id] = resolved
                resolved = evaluate_ast_node(ast_node, step_locals, global_vars, depth + 1, max_depth)
            return resolved
        if isinstance(val, ast.AST):
            return evaluate_ast_node(val, local_vars, global_vars, depth + 1, max_depth)
        return val
    if global_vars and node.id in global_vars:
        val = global_vars[node.id]
        if isinstance(val, list) and val and all(isinstance(item, ast.AST) for item in val):
            resolved = f"${node.id}"
            for idx, ast_node in enumerate(val):
                step_globals = dict(global_vars)
                if idx == 0:
                    step_globals.pop(node.id, None)
                else:
                    step_globals[node.id] = resolved
                resolved = evaluate_ast_node(ast_node, local_vars, step_globals, depth + 1, max_depth)
            return resolved
        if isinstance(val, ast.AST):
            return evaluate_ast_node(val, local_vars, global_vars, depth + 1, max_depth)
        return val
    return f"${node.id}"


def _eval_attribute(
    node: ast.Attribute,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    parent_val = evaluate_ast_node(node.value, local_vars, global_vars, depth + 1, max_depth)
    if parent_val and isinstance(parent_val, str) and parent_val.startswith("$"):
        return f"{parent_val}.{node.attr}"
    return f"${node.attr}"


def _eval_call(
    node: ast.Call,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    # Support dict.get(key, default) lookup (e.g. ICONS.get("sound"))
    if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        dict_obj = evaluate_ast_node(node.func.value, local_vars, global_vars, depth + 1, max_depth)
        if isinstance(dict_obj, dict) and node.args:
            key = evaluate_ast_node(node.args[0], local_vars, global_vars, depth + 1, max_depth)
            default = None
            if len(node.args) > 1:
                default = evaluate_ast_node(node.args[1], local_vars, global_vars, depth + 1, max_depth)
            for kw in node.keywords:
                if kw.arg == "default":
                    default = evaluate_ast_node(kw.value, local_vars, global_vars, depth + 1, max_depth)
            try:
                if key in dict_obj:
                    return dict_obj[key]
            except TypeError:
                return default
            if key is not None and not isinstance(key, (dict, list, set)):
                str_key = _safe_to_str(key, "str")
                if str_key is not None and str_key in dict_obj:
                    return dict_obj[str_key]
            return default

    # Support dict(other_dict)
    if isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:
        arg_val = evaluate_ast_node(node.args[0], local_vars, global_vars, depth + 1, max_depth)
        if isinstance(arg_val, dict):
            return dict(arg_val)

    # Support str(x), int(x), float(x), len(x)
    if isinstance(node.func, ast.Name) and node.func.id == "len" and len(node.args) == 1:
        arg_val = evaluate_ast_node(node.args[0], local_vars, global_vars, depth + 1, max_depth)
        if not _is_unresolved(arg_val) and isinstance(arg_val, (str, list, tuple, dict, set)):
            return len(arg_val)
        return None

    if isinstance(node.func, ast.Name) and node.func.id in ("str", "int", "float") and node.args:
        arg_val = evaluate_ast_node(node.args[0], local_vars, global_vars, depth + 1, max_depth)
        if not _is_unresolved(arg_val):
            if node.func.id == "int":
                try:
                    return int(arg_val)
                except (ValueError, TypeError, OverflowError):
                    return None
            elif node.func.id == "float":
                try:
                    return float(arg_val)
                except (ValueError, TypeError, OverflowError):
                    return None
            return _safe_to_str(arg_val, "str")
        arg_id = getattr(node.args[0], "id", "") or getattr(node.args[0], "attr", "")
        return f"${arg_id}" if arg_id else "$expr"

    return None


def _eval_dict(
    node: ast.Dict,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    d = {}
    for k, v in zip(node.keys, node.values):
        if k is None:
            unpacked = evaluate_ast_node(v, local_vars, global_vars, depth + 1, max_depth)
            if isinstance(unpacked, dict):
                d.update(unpacked)
        else:
            key_val = evaluate_ast_node(k, local_vars, global_vars, depth + 1, max_depth)
            key_str = _safe_to_str(key_val) if key_val is not None else None
            if key_str is not None:
                d[key_str] = evaluate_ast_node(v, local_vars, global_vars, depth + 1, max_depth)
    return d


def _eval_list(
    node: ast.List,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    return [evaluate_ast_node(elt, local_vars, global_vars, depth + 1, max_depth) for elt in node.elts]


def _eval_tuple(
    node: ast.Tuple,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    return tuple(evaluate_ast_node(elt, local_vars, global_vars, depth + 1, max_depth) for elt in node.elts)


def _eval_set(
    node: ast.Set,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    result: set[Any] = set()
    for elt in node.elts:
        val = evaluate_ast_node(elt, local_vars, global_vars, depth + 1, max_depth)
        try:
            result.add(val)
        except TypeError:
            pass
    return result


def _eval_subscript(
    node: ast.Subscript,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    val = evaluate_ast_node(node.value, local_vars, global_vars, depth + 1, max_depth)
    slice_node: ast.AST = node.slice
    if hasattr(ast, "Index") and isinstance(slice_node, ast.Index):
        slice_node = getattr(slice_node, "value", slice_node)
    key = evaluate_ast_node(slice_node, local_vars, global_vars, depth + 1, max_depth)

    if isinstance(val, dict):
        try:
            if key in val:
                return val[key]
            key_str = _safe_to_str(key)
            if key_str is not None and key_str in val:
                return val[key_str]
        except TypeError:
            return None
    elif isinstance(val, (list, tuple)) and isinstance(key, int):
        try:
            return val[key]
        except IndexError:
            return None
    elif isinstance(val, str) and val.startswith("$"):
        return f"{val}[{key}]"
    return None


NODE_EVALUATORS: Dict[type, Callable[..., Any]] = {
    ast.Constant: _eval_constant,
    ast.UnaryOp: _eval_unary_op,
    ast.BinOp: _eval_bin_op,
    ast.JoinedStr: _eval_joined_str,
    ast.IfExp: _eval_if_exp,
    ast.Compare: _eval_compare,
    ast.BoolOp: _eval_bool_op,
    ast.Name: _eval_name,
    ast.Attribute: _eval_attribute,
    ast.Call: _eval_call,
    ast.Dict: _eval_dict,
    ast.List: _eval_list,
    ast.Tuple: _eval_tuple,
    ast.Set: _eval_set,
    ast.Subscript: _eval_subscript,
}


def evaluate_ast_node(
    node: ast.AST,
    local_vars: Optional[Dict[str, Any]] = None,
    global_vars: Optional[Dict[str, Any]] = None,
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

    evaluator = NODE_EVALUATORS.get(type(node))
    if evaluator is not None:
        return evaluator(node, local_vars, global_vars, depth, max_depth)
    return None


def _ast_to_value(
    node: ast.AST,
    local_vars: Optional[Dict[str, Any]] = None,
    global_vars: Optional[Dict[str, Any]] = None,
) -> Any:
    """Helper alias for evaluate_ast_node."""
    return evaluate_ast_node(node, local_vars, global_vars)


def extract_module_constants(tree: ast.AST) -> Dict[str, Any]:
    """Extracts top-level constants (UPPERCASE or PascalCase) from module AST."""
    constants: Dict[str, Any] = {}
    if not isinstance(tree, ast.Module):
        return constants
    for node in tree.body:
        if isinstance(node, ast.Assign):
            val = evaluate_ast_node(node.value, global_vars=constants)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = val
        elif isinstance(node, ast.AnnAssign):
            if node.value and isinstance(node.target, ast.Name):
                val = evaluate_ast_node(node.value, global_vars=constants)
                constants[node.target.id] = val
    return constants
