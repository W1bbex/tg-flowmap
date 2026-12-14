from __future__ import annotations

import ast
import re
from typing import Any, Callable, Dict, Optional

MAX_EVAL_STRING_LENGTH = 4096


_MAX_COMPREHENSION_ITERS = 128
_NON_STRUCT_CTORS = frozenset(
    {
        "InlineKeyboardButton",
        "KeyboardButton",
        "InlineKeyboardMarkup",
        "ReplyKeyboardMarkup",
        "BotCommand",
        "BotCommandScopeDefault",
        "BotCommandScopeAllPrivateChats",
        "BotCommandScopeAllGroupChats",
        "BotCommandScopeAllChatAdministrators",
        "BotCommandScopeChat",
        "Command",
        "CommandStart",
        "WebAppInfo",
        "CopyTextButton",
        "SwitchInlineQueryChosenChat",
        "LoginUrl",
        "CallbackGame",
    }
)


class _StaticRecord:
    """Internal representation of an evaluated keyword constructor (e.g. dataclass entry)."""

    __slots__ = ("fields",)

    def __init__(self, fields: Dict[str, Any]) -> None:
        self.fields = fields


class _StaticEnumMember:
    """Internal representation of an Enum member supporting `.name`, `.value`, and scalar conversion."""

    __slots__ = ("name", "value")

    def __init__(self, name: str, value: Any) -> None:
        self.name = name
        self.value = value

    def __str__(self) -> str:
        return str(self.value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _StaticEnumMember):
            return self.value == other.value
        return bool(self.value == other)

    def __hash__(self) -> int:
        return hash(self.value)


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
        last_v = None
        for val_node in node.values:
            v = evaluate_ast_node(val_node, local_vars, global_vars, depth + 1, max_depth)
            if _is_unresolved(v):
                return None
            if bool(v):
                return v
            last_v = v
        return last_v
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
    if isinstance(parent_val, _StaticRecord):
        return parent_val.fields.get(node.attr)
    if isinstance(parent_val, _StaticEnumMember):
        if node.attr == "value":
            return parent_val.value
        if node.attr == "name":
            return parent_val.name
        return None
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
            return default

    # Support dict(other_dict, **kwargs) and dict(**kwargs)
    if isinstance(node.func, ast.Name) and node.func.id == "dict":
        if len(node.args) > 1:
            return None
        out: Dict[Any, Any] = {}
        if node.args:
            arg_val = evaluate_ast_node(node.args[0], local_vars, global_vars, depth + 1, max_depth)
            if not isinstance(arg_val, dict):
                return None
            out.update(arg_val)
        for kw in node.keywords:
            if kw.arg is None:
                unpacked = evaluate_ast_node(kw.value, local_vars, global_vars, depth + 1, max_depth)
                if not isinstance(unpacked, dict):
                    return None
                out.update(unpacked)
            else:
                out[kw.arg] = evaluate_ast_node(kw.value, local_vars, global_vars, depth + 1, max_depth)
        return out

    # Support dict.keys(), dict.values(), dict.items()
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in ("keys", "values", "items")
        and not node.args
        and not node.keywords
    ):
        obj = evaluate_ast_node(node.func.value, local_vars, global_vars, depth + 1, max_depth)
        if isinstance(obj, dict):
            if node.func.attr == "keys":
                return list(obj.keys())
            if node.func.attr == "values":
                return list(obj.values())
            return list(obj.items())

    # Support list/tuple/set/frozenset conversion on bounded sequences
    if (
        isinstance(node.func, ast.Name)
        and node.func.id in ("list", "tuple", "set", "frozenset")
        and len(node.args) == 1
        and not node.keywords
    ):
        seq_val = evaluate_ast_node(node.args[0], local_vars, global_vars, depth + 1, max_depth)
        if isinstance(seq_val, (list, tuple, set, frozenset)):
            if node.func.id == "tuple":
                return tuple(seq_val)
            if node.func.id == "set":
                try:
                    return set(seq_val)
                except TypeError:
                    return None
            if node.func.id == "frozenset":
                try:
                    return frozenset(seq_val)
                except TypeError:
                    return None
            return list(seq_val)

    # Support str(x), int(x), float(x), len(x), range(...), map(str, ...)
    if isinstance(node.func, ast.Name) and node.func.id == "range" and not node.keywords and 1 <= len(node.args) <= 3:
        range_args = [evaluate_ast_node(a, local_vars, global_vars, depth + 1, max_depth) for a in node.args]
        if all(type(x) is int for x in range_args):
            try:
                rng = range(*range_args)
                if len(rng) <= 64:
                    return list(rng)
            except (ValueError, TypeError, OverflowError):
                return None
        return None

    if isinstance(node.func, ast.Name) and node.func.id == "map" and not node.keywords and len(node.args) == 2:
        fn_arg, iter_arg = node.args
        if isinstance(fn_arg, ast.Name) and fn_arg.id == "str":
            seq_val = evaluate_ast_node(iter_arg, local_vars, global_vars, depth + 1, max_depth)
            if isinstance(seq_val, (list, tuple)) and len(seq_val) <= 64:
                return [_safe_to_str(item, "str") for item in seq_val]
        return None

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

    # Support keyword dataclass / record constructors (e.g. GameConfig(code=..., cmds=[...]))
    ctor_name = getattr(node.func, "attr", None) or getattr(node.func, "id", "") or ""
    if (
        ctor_name[:1].isupper()
        and ctor_name not in _NON_STRUCT_CTORS
        and not node.args
        and node.keywords
        and all(kw.arg is not None for kw in node.keywords)
    ):
        fields: Dict[str, Any] = {}
        for kw in node.keywords:
            assert kw.arg is not None
            fields[kw.arg] = evaluate_ast_node(kw.value, local_vars, global_vars, depth + 1, max_depth)
        return _StaticRecord(fields)

    return None


def _normalize_static_dict_key(key_val: Any) -> Any:
    if key_val is None or (isinstance(key_val, str) and key_val.startswith("$")):
        return None
    if isinstance(key_val, int) and not isinstance(key_val, bool) and _safe_to_str(key_val) is None:
        return None
    try:
        hash(key_val)
    except TypeError:
        return None
    return key_val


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
            key_val = _normalize_static_dict_key(
                evaluate_ast_node(k, local_vars, global_vars, depth + 1, max_depth)
            )
            if key_val is not None:
                d[key_val] = evaluate_ast_node(v, local_vars, global_vars, depth + 1, max_depth)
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


def _bind_comp_target(target: ast.AST, value: Any, scope: Dict[str, Any]) -> bool:
    if isinstance(target, ast.Name):
        scope[target.id] = value
        return True
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (list, tuple))
        and len(target.elts) == len(value)
    ):
        for elt, item in zip(target.elts, value):
            if not _bind_comp_target(elt, item, scope):
                return False
        return True
    return False


def _iter_comp_bindings(
    generators: list[ast.comprehension],
    idx: int,
    cur_locals: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
    budget: list[int],
) -> list[Dict[str, Any]]:
    if idx >= len(generators):
        return [cur_locals]
    gen = generators[idx]
    if getattr(gen, "is_async", 0):
        return []
    seq = evaluate_ast_node(gen.iter, cur_locals, global_vars, depth + 1, max_depth)
    if not isinstance(seq, (list, tuple, set, frozenset, dict)):
        return []
    items = list(seq.keys()) if isinstance(seq, dict) else list(seq)
    if len(items) > _MAX_COMPREHENSION_ITERS:
        return []
    results: list[Dict[str, Any]] = []
    for item in items:
        budget[0] -= 1
        if budget[0] < 0:
            return []
        next_locals = dict(cur_locals)
        if not _bind_comp_target(gen.target, item, next_locals):
            return []
        cond_ok = True
        for cond in gen.ifs:
            cv = evaluate_ast_node(cond, next_locals, global_vars, depth + 1, max_depth)
            if _is_unresolved(cv) or not bool(cv):
                cond_ok = False
                break
        if cond_ok:
            sub = _iter_comp_bindings(generators, idx + 1, next_locals, global_vars, depth, max_depth, budget)
            results.extend(sub)
            if len(results) > _MAX_COMPREHENSION_ITERS:
                return []
    return results


def _eval_list_comp(
    node: ast.ListComp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    if not node.generators or len(node.generators) > 3:
        return None
    budget = [_MAX_COMPREHENSION_ITERS]
    envs = _iter_comp_bindings(node.generators, 0, dict(local_vars), global_vars, depth, max_depth, budget)
    if not envs and budget[0] < 0:
        return None
    return [evaluate_ast_node(node.elt, env, global_vars, depth + 1, max_depth) for env in envs]


def _eval_set_comp(
    node: ast.SetComp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    if not node.generators or len(node.generators) > 3:
        return None
    budget = [_MAX_COMPREHENSION_ITERS]
    envs = _iter_comp_bindings(node.generators, 0, dict(local_vars), global_vars, depth, max_depth, budget)
    if not envs and budget[0] < 0:
        return None
    res: set[Any] = set()
    for env in envs:
        val = evaluate_ast_node(node.elt, env, global_vars, depth + 1, max_depth)
        try:
            res.add(val)
        except TypeError:
            pass
    return res


def _eval_dict_comp(
    node: ast.DictComp,
    local_vars: Dict[str, Any],
    global_vars: Dict[str, Any],
    depth: int,
    max_depth: int,
) -> Any:
    if not node.generators or len(node.generators) > 3:
        return None
    budget = [_MAX_COMPREHENSION_ITERS]
    envs = _iter_comp_bindings(node.generators, 0, dict(local_vars), global_vars, depth, max_depth, budget)
    if not envs and budget[0] < 0:
        return None
    out: dict[Any, Any] = {}
    for env in envs:
        k = _normalize_static_dict_key(
            evaluate_ast_node(node.key, env, global_vars, depth + 1, max_depth)
        )
        v = evaluate_ast_node(node.value, env, global_vars, depth + 1, max_depth)
        if k is not None:
            out[k] = v
    return out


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
    ast.ListComp: _eval_list_comp,
    ast.SetComp: _eval_set_comp,
    ast.DictComp: _eval_dict_comp,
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
                elif (
                    isinstance(target, (ast.Tuple, ast.List))
                    and target.elts
                    and all(isinstance(elt, ast.Name) for elt in target.elts)
                    and isinstance(val, (list, tuple))
                    and len(target.elts) == len(val)
                ):
                    for elt, item in zip(target.elts, val):
                        assert isinstance(elt, ast.Name)
                        constants[elt.id] = item
        elif isinstance(node, ast.AnnAssign):
            if node.value and isinstance(node.target, ast.Name):
                val = evaluate_ast_node(node.value, global_vars=constants)
                constants[node.target.id] = val
        elif isinstance(node, ast.ClassDef) and any(
            (getattr(b, "id", None) or getattr(b, "attr", None) or "") in ("Enum", "IntEnum", "StrEnum")
            for b in node.bases
        ):
            enum_fields: Dict[str, Any] = {}
            canonical_by_val: Dict[tuple[type, Any], _StaticEnumMember] = {}
            for stmt in node.body:
                if isinstance(stmt, ast.Assign):
                    raw_val = evaluate_ast_node(stmt.value, local_vars=enum_fields, global_vars=constants)
                    is_alias_or_member = isinstance(raw_val, _StaticEnumMember)
                    member_val = raw_val.value if is_alias_or_member else raw_val
                    if isinstance(stmt.value, ast.Constant) or is_alias_or_member or (
                        isinstance(member_val, (str, int, float, bool))
                        and not (isinstance(member_val, str) and member_val.startswith("$"))
                    ):
                        for target in stmt.targets:
                            if isinstance(target, ast.Name):
                                cache_key = (type(member_val), member_val)
                                member = canonical_by_val.get(cache_key)
                                if member is None:
                                    member = _StaticEnumMember(target.id, member_val)
                                    canonical_by_val[cache_key] = member
                                enum_fields[target.id] = member
            if enum_fields:
                constants[node.name] = _StaticRecord(enum_fields)
    return constants
