"""Вычисление вызовов функций/конструкторов и comprehensions для AST-вычислителя."""

from __future__ import annotations

import ast
from collections.abc import Callable
from typing import Any

from tg_flowmap.sast.eval_types import (
    MAX_COMPREHENSION_ITERS,
    NON_STRUCT_CTORS,
    EvalFn,
    StaticRecord,
    is_unresolved,
    normalize_static_dict_key,
    safe_to_str,
)


def _eval_dict_get_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    assert isinstance(node.func, ast.Attribute)
    dict_obj = eval_fn(node.func.value, local_vars, global_vars, depth + 1, max_depth)
    if not isinstance(dict_obj, dict) or not node.args:
        return None
    key = eval_fn(node.args[0], local_vars, global_vars, depth + 1, max_depth)
    default = eval_fn(node.args[1], local_vars, global_vars, depth + 1, max_depth) if len(node.args) > 1 else None
    for kw in node.keywords:
        if kw.arg == "default":
            default = eval_fn(kw.value, local_vars, global_vars, depth + 1, max_depth)
    try:
        return dict_obj[key] if key in dict_obj else default
    except TypeError:
        return default


def _eval_dict_view_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    assert isinstance(node.func, ast.Attribute)
    if node.args or node.keywords:
        return None
    obj = eval_fn(node.func.value, local_vars, global_vars, depth + 1, max_depth)
    if not isinstance(obj, dict):
        return None
    if node.func.attr == "keys":
        return list(obj.keys())
    if node.func.attr == "values":
        return list(obj.values())
    return list(obj.items())


def _eval_dict_ctor_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if len(node.args) > 1:
        return None
    out: dict[Any, Any] = {}
    if node.args:
        arg_val = eval_fn(node.args[0], local_vars, global_vars, depth + 1, max_depth)
        if not isinstance(arg_val, dict):
            return None
        out.update(arg_val)
    for kw in node.keywords:
        val = eval_fn(kw.value, local_vars, global_vars, depth + 1, max_depth)
        if kw.arg is None:
            if not isinstance(val, dict):
                return None
            out.update(val)
        else:
            out[kw.arg] = val
    return out


def _eval_sequence_ctor_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    assert isinstance(node.func, ast.Name)
    if len(node.args) != 1 or node.keywords:
        return None
    seq_val = eval_fn(node.args[0], local_vars, global_vars, depth + 1, max_depth)
    if not isinstance(seq_val, (list, tuple, set, frozenset)):
        return None
    ctor = {"list": list, "tuple": tuple, "set": set, "frozenset": frozenset}[node.func.id]
    try:
        return ctor(seq_val)
    except TypeError:
        return None


def _eval_range_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if node.keywords or not (1 <= len(node.args) <= 3):
        return None
    range_args = [eval_fn(arg, local_vars, global_vars, depth + 1, max_depth) for arg in node.args]
    if not all(type(x) is int for x in range_args):
        return None
    try:
        rng = range(*range_args)
        return list(rng) if len(rng) <= 64 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _eval_map_str_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if node.keywords or len(node.args) != 2:
        return None
    fn_arg, iter_arg = node.args
    if not (isinstance(fn_arg, ast.Name) and fn_arg.id == "str"):
        return None
    seq_val = eval_fn(iter_arg, local_vars, global_vars, depth + 1, max_depth)
    if isinstance(seq_val, (list, tuple)) and len(seq_val) <= 64:
        return [safe_to_str(item, "str") for item in seq_val]
    return None


def _eval_len_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if len(node.args) != 1:
        return None
    arg_val = eval_fn(node.args[0], local_vars, global_vars, depth + 1, max_depth)
    if not is_unresolved(arg_val) and isinstance(arg_val, (str, list, tuple, dict, set)):
        return len(arg_val)
    return None


def _eval_scalar_cast_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    assert isinstance(node.func, ast.Name)
    if not node.args:
        return None
    arg_val = eval_fn(node.args[0], local_vars, global_vars, depth + 1, max_depth)
    if is_unresolved(arg_val):
        arg_id = getattr(node.args[0], "id", "") or getattr(node.args[0], "attr", "")
        return f"${arg_id}" if arg_id else "$expr"
    if node.func.id == "str":
        return safe_to_str(arg_val, "str")
    caster = int if node.func.id == "int" else float
    try:
        return caster(arg_val)
    except (ValueError, TypeError, OverflowError):
        return None


def _eval_record_ctor_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> StaticRecord | None:
    ctor_name = getattr(node.func, "attr", None) or getattr(node.func, "id", "") or ""
    if (
        not ctor_name[:1].isupper()
        or ctor_name in NON_STRUCT_CTORS
        or node.args
        or not node.keywords
        or any(kw.arg is None for kw in node.keywords)
    ):
        return None
    fields: dict[str, Any] = {}
    for kw in node.keywords:
        assert kw.arg is not None
        fields[kw.arg] = eval_fn(kw.value, local_vars, global_vars, depth + 1, max_depth)
    return StaticRecord(fields)


_BUILTIN_CALL_EVALUATORS: dict[str, Callable[..., Any]] = {
    "dict": _eval_dict_ctor_call,
    "list": _eval_sequence_ctor_call,
    "tuple": _eval_sequence_ctor_call,
    "set": _eval_sequence_ctor_call,
    "frozenset": _eval_sequence_ctor_call,
    "range": _eval_range_call,
    "map": _eval_map_str_call,
    "len": _eval_len_call,
    "str": _eval_scalar_cast_call,
    "int": _eval_scalar_cast_call,
    "float": _eval_scalar_cast_call,
}


def eval_call(
    node: ast.Call,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    if isinstance(node.func, ast.Attribute):
        if node.func.attr == "get":
            return _eval_dict_get_call(node, local_vars, global_vars, depth, max_depth, eval_fn)
        if node.func.attr in ("keys", "values", "items"):
            return _eval_dict_view_call(node, local_vars, global_vars, depth, max_depth, eval_fn)
    elif isinstance(node.func, ast.Name):
        builtin_eval = _BUILTIN_CALL_EVALUATORS.get(node.func.id)
        if builtin_eval is not None:
            return builtin_eval(node, local_vars, global_vars, depth, max_depth, eval_fn)
    return _eval_record_ctor_call(node, local_vars, global_vars, depth, max_depth, eval_fn)


def _bind_comp_target(target: ast.AST, value: Any, scope: dict[str, Any]) -> bool:
    if isinstance(target, ast.Name):
        scope[target.id] = value
        return True
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and isinstance(value, (list, tuple))
        and len(target.elts) == len(value)
    ):
        return all(_bind_comp_target(elt, item, scope) for elt, item in zip(target.elts, value, strict=True))
    return False


def _eval_comp_conditions(
    ifs: list[ast.expr],
    next_locals: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> bool:
    for cond in ifs:
        cv = eval_fn(cond, next_locals, global_vars, depth + 1, max_depth)
        if is_unresolved(cv) or not bool(cv):
            return False
    return True


def _iter_comp_bindings(
    generators: list[ast.comprehension],
    idx: int,
    cur_locals: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    budget: list[int],
    eval_fn: EvalFn,
) -> list[dict[str, Any]]:
    if idx >= len(generators):
        return [cur_locals]
    gen = generators[idx]
    if getattr(gen, "is_async", 0):
        return []
    seq = eval_fn(gen.iter, cur_locals, global_vars, depth + 1, max_depth)
    if not isinstance(seq, (list, tuple, set, frozenset, dict)):
        return []
    items = list(seq.keys()) if isinstance(seq, dict) else list(seq)
    if len(items) > MAX_COMPREHENSION_ITERS:
        return []
    results: list[dict[str, Any]] = []
    for item in items:
        budget[0] -= 1
        if budget[0] < 0:
            return []
        next_locals = dict(cur_locals)
        if not _bind_comp_target(gen.target, item, next_locals):
            return []
        if _eval_comp_conditions(gen.ifs, next_locals, global_vars, depth, max_depth, eval_fn):
            sub = _iter_comp_bindings(generators, idx + 1, next_locals, global_vars, depth, max_depth, budget, eval_fn)
            results.extend(sub)
            if len(results) > MAX_COMPREHENSION_ITERS:
                return []
    return results


def _collect_comp_envs(
    generators: list[ast.comprehension],
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> list[dict[str, Any]] | None:
    if not generators or len(generators) > 3:
        return None
    budget = [MAX_COMPREHENSION_ITERS]
    envs = _iter_comp_bindings(generators, 0, dict(local_vars), global_vars, depth, max_depth, budget, eval_fn)
    return None if (not envs and budget[0] < 0) else envs


def eval_list_comp(
    node: ast.ListComp,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    envs = _collect_comp_envs(node.generators, local_vars, global_vars, depth, max_depth, eval_fn)
    if envs is None:
        return None
    return [eval_fn(node.elt, env, global_vars, depth + 1, max_depth) for env in envs]


def eval_set_comp(
    node: ast.SetComp,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    envs = _collect_comp_envs(node.generators, local_vars, global_vars, depth, max_depth, eval_fn)
    if envs is None:
        return None
    res: set[Any] = set()
    for env in envs:
        val = eval_fn(node.elt, env, global_vars, depth + 1, max_depth)
        try:
            res.add(val)
        except TypeError:
            pass
    return res


def eval_dict_comp(
    node: ast.DictComp,
    local_vars: dict[str, Any],
    global_vars: dict[str, Any],
    depth: int,
    max_depth: int,
    eval_fn: EvalFn,
) -> Any:
    envs = _collect_comp_envs(node.generators, local_vars, global_vars, depth, max_depth, eval_fn)
    if envs is None:
        return None
    out: dict[Any, Any] = {}
    for env in envs:
        k = normalize_static_dict_key(eval_fn(node.key, env, global_vars, depth + 1, max_depth))
        v = eval_fn(node.value, env, global_vars, depth + 1, max_depth)
        if k is not None:
            out[k] = v
    return out
