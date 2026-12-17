"""Общие примитивы отслеживания локальных/модульных AST-привязок и статической итерации."""

from __future__ import annotations

import ast
from copy import deepcopy
from typing import Any, Optional

from tg_flowmap.sast.evaluator import ast_to_value

BindingsMap = dict[str, list[ast.AST]]
MAX_BINDING_VARIANTS = 4
MAX_BINDING_AST_NODES = 600
MAX_STATIC_LOOP_ITERS = 64


def first_exprs(bindings: BindingsMap) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, exprs in bindings.items():
        if exprs:
            val = ast_to_value(exprs[0], {}, {})
            out[k] = val if val is not None else exprs[0]
    return out


def ast_within_limit(node: ast.AST, limit: int = MAX_BINDING_AST_NODES) -> bool:
    stack: list[ast.AST] = [node]
    count = 0
    while stack:
        cur = stack.pop()
        count += 1
        if count > limit:
            return False
        stack.extend(ast.iter_child_nodes(cur))
    return True


def ast_struct_key(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def clone_bindings(bindings: BindingsMap) -> BindingsMap:
    return {k: list(v) for k, v in bindings.items()}


def merge_bindings(target: BindingsMap, branch: BindingsMap) -> None:
    for name, exprs in branch.items():
        bucket = target.setdefault(name, [])
        existing_keys = {ast_struct_key(b) for b in bucket}
        for expr in exprs:
            if not ast_within_limit(expr) or len(bucket) >= MAX_BINDING_VARIANTS:
                bucket.clear()
                break
            key = ast_struct_key(expr)
            if key not in existing_keys:
                existing_keys.add(key)
                bucket.append(expr)


class FreezeBindings(ast.NodeTransformer):
    """Фиксирует текущие значения переменных в выражении до их переприсваивания."""

    def __init__(self, bindings: BindingsMap):
        self.bindings = bindings

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if not isinstance(node.ctx, ast.Load) or node.id not in self.bindings:
            return node
        choices = self.bindings[node.id]
        if len(choices) == 1 and ast_within_limit(choices[0]):
            return deepcopy(choices[0])
        return ast.Constant(None)

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        return node

    def visit_ListComp(self, node: ast.ListComp) -> ast.AST:
        return node

    def visit_SetComp(self, node: ast.SetComp) -> ast.AST:
        return node

    def visit_DictComp(self, node: ast.DictComp) -> ast.AST:
        return node

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> ast.AST:
        return node


def freeze_expr(expr: ast.AST, bindings: BindingsMap) -> Optional[ast.AST]:
    if not ast_within_limit(expr):
        return None
    candidate = FreezeBindings(bindings).visit(deepcopy(expr))
    return candidate if ast_within_limit(candidate) else None


def append_binding_expr(
    scope_bindings: BindingsMap,
    module_bindings: BindingsMap,
    name: str,
    rhs: Optional[ast.expr],
) -> None:
    prev_exprs = scope_bindings[name] if name in scope_bindings else module_bindings.get(name)
    if not prev_exprs or len(prev_exprs) > MAX_BINDING_VARIANTS or rhs is None:
        scope_bindings[name] = []
        return
    combined: list[ast.AST] = []
    for prev in prev_exprs:
        if not isinstance(prev, ast.expr) or not ast_within_limit(prev):
            scope_bindings[name] = []
            return
        node_sum = ast.BinOp(left=deepcopy(prev), op=ast.Add(), right=deepcopy(rhs))
        if not ast_within_limit(node_sum):
            scope_bindings[name] = []
            return
        combined.append(node_sum)
    scope_bindings[name] = combined


def _append_binding_variant(bindings: BindingsMap, name: str, frozen: ast.AST) -> None:
    bucket = bindings.setdefault(name, [])
    key = ast_struct_key(frozen)
    if any(ast_struct_key(b) == key for b in bucket):
        return
    if len(bucket) >= MAX_BINDING_VARIANTS:
        bucket.clear()
    else:
        bucket.append(frozen)


def record_assign(stmt: ast.Assign | ast.AnnAssign, bindings: BindingsMap, *, append: bool) -> None:
    if stmt.value is None:
        return
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    frozen = freeze_expr(stmt.value, bindings)
    for tgt in targets:
        if not isinstance(tgt, ast.Name):
            continue
        if frozen is None:
            bindings[tgt.id] = []
        elif append:
            _append_binding_variant(bindings, tgt.id, frozen)
        else:
            bindings[tgt.id] = [frozen]


def _try_branch_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    blocks: list[list[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        sub = getattr(stmt, attr, None)
        if sub:
            blocks.append(sub)
    for handler in getattr(stmt, "handlers", ()):
        if getattr(handler, "body", None):
            blocks.append(handler.body)
    return blocks


def iter_branch_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
        return [b for b in (stmt.body, stmt.orelse) if b]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return [stmt.body] if stmt.body else []
    if isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
        return _try_branch_blocks(stmt)
    if hasattr(ast, "Match") and isinstance(stmt, ast.Match):
        return [case.body for case in stmt.cases if case.body]
    return []


def collect_module_bindings(tree: ast.AST) -> BindingsMap:
    bindings: BindingsMap = {}

    def _walk_module_stmts(stmts: list[ast.stmt], *, in_branch: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                record_assign(stmt, bindings, append=in_branch)
                continue
            for block in iter_branch_blocks(stmt):
                _walk_module_stmts(block, in_branch=True)

    _walk_module_stmts(list(getattr(tree, "body", ())), in_branch=False)
    return bindings


def iter_direct_expr_calls(stmt: ast.stmt) -> list[ast.Call]:
    calls: list[ast.Call] = []
    skip_types = (
        ast.stmt,
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.Lambda,
        ast.ExceptHandler,
    )

    def _visit(node: ast.AST, *, is_root: bool = False) -> None:
        if not is_root and isinstance(node, skip_types):
            return
        if not is_root and hasattr(ast, "MatchCase") and isinstance(node, ast.MatchCase):
            return
        if isinstance(node, ast.Call):
            calls.append(node)
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(stmt, is_root=True)
    return calls


def build_eval_locals(
    scope_bindings: Optional[BindingsMap],
    module_bindings: Optional[BindingsMap],
    active_constants: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    local_vars: dict[str, Any] = {}
    eval_consts = dict(active_constants)
    for bindings in (module_bindings, scope_bindings):
        if not bindings:
            continue
        for name, exprs in bindings.items():
            if len(exprs) == 1:
                local_vars[name] = exprs[0]
            else:
                local_vars.pop(name, None)
                eval_consts.pop(name, None)
    return local_vars, eval_consts


def py_val_to_ast(val: Any) -> Optional[ast.expr]:
    if val is None or isinstance(val, (str, int, float, bool)):
        return ast.Constant(value=val)
    if isinstance(val, (list, tuple)):
        elts: list[ast.expr] = []
        for item in val:
            item_node = py_val_to_ast(item)
            if item_node is None:
                return None
            elts.append(item_node)
        return ast.Tuple(elts=elts, ctx=ast.Load()) if isinstance(val, tuple) else ast.List(elts=elts, ctx=ast.Load())
    if isinstance(val, dict):
        keys: list[Optional[ast.expr]] = []
        vals: list[ast.expr] = []
        for k, v in val.items():
            k_node = py_val_to_ast(k)
            v_node = py_val_to_ast(v)
            if k_node is None or v_node is None:
                return None
            keys.append(k_node)
            vals.append(v_node)
        return ast.Dict(keys=keys, values=vals)
    return None


def lookup_binding_expr(
    name: str,
    scope_bindings: Optional[BindingsMap],
    module_bindings: Optional[BindingsMap],
    active_constants: dict[str, Any],
    global_bindings: Optional[BindingsMap] = None,
) -> Optional[ast.expr]:
    for bmap in (scope_bindings, module_bindings, global_bindings):
        if bmap and name in bmap:
            exprs = bmap[name]
            return exprs[0] if (len(exprs) == 1 and isinstance(exprs[0], ast.expr)) else None
    if name in active_constants:
        return py_val_to_ast(active_constants[name])
    return None


def resolve_dict_node(
    node: ast.AST,
    scope_bindings: Optional[BindingsMap],
    module_bindings: Optional[BindingsMap],
    active_constants: dict[str, Any],
    visited: Optional[set[str]] = None,
    global_bindings: Optional[BindingsMap] = None,
) -> Optional[ast.Dict]:
    if isinstance(node, ast.Dict):
        return node
    if isinstance(node, ast.Name):
        seen = set(visited or ())
        if node.id in seen:
            return None
        seen.add(node.id)
        bound = lookup_binding_expr(node.id, scope_bindings, module_bindings, active_constants, global_bindings)
        if bound is not None:
            return resolve_dict_node(bound, scope_bindings, module_bindings, active_constants, seen, global_bindings)
    return None


def _resolve_dict_view_iterable(dict_node: ast.Dict, method: str) -> Optional[list[ast.expr]]:
    if method == "keys":
        return [k for k in dict_node.keys if k is not None]
    if method == "values":
        return [v for k, v in zip(dict_node.keys, dict_node.values) if k is not None]
    pairs: list[ast.expr] = []
    for k, v in zip(dict_node.keys, dict_node.values):
        if k is None:
            return None
        pairs.append(ast.Tuple(elts=[k, v], ctx=ast.Load()))
    return pairs


def resolve_static_iterable(
    iter_expr: ast.AST,
    scope_bindings: Optional[BindingsMap],
    module_bindings: Optional[BindingsMap],
    active_constants: dict[str, Any],
    visited: Optional[set[str]] = None,
    global_bindings: Optional[BindingsMap] = None,
) -> Optional[list[ast.expr]]:
    if isinstance(iter_expr, (ast.List, ast.Tuple, ast.Set)):
        return list(iter_expr.elts)
    if isinstance(iter_expr, ast.Dict):
        return [k for k in iter_expr.keys if k is not None]
    if isinstance(iter_expr, ast.Name):
        seen = set(visited or ())
        if iter_expr.id in seen:
            return None
        seen.add(iter_expr.id)
        bound = lookup_binding_expr(
            iter_expr.id, scope_bindings, module_bindings, active_constants, global_bindings
        )
        return (
            resolve_static_iterable(bound, scope_bindings, module_bindings, active_constants, seen, global_bindings)
            if bound is not None
            else None
        )
    if (
        isinstance(iter_expr, ast.Call)
        and isinstance(iter_expr.func, ast.Attribute)
        and iter_expr.func.attr in ("items", "keys", "values")
        and not iter_expr.args
        and not iter_expr.keywords
    ):
        dict_node = resolve_dict_node(
            iter_expr.func.value, scope_bindings, module_bindings, active_constants, visited, global_bindings
        )
        return _resolve_dict_view_iterable(dict_node, iter_expr.func.attr) if dict_node is not None else None
    return None


def bind_loop_target(target: ast.AST, item: ast.expr, bindings: BindingsMap) -> bool:
    if isinstance(target, ast.Name):
        bindings[target.id] = [deepcopy(item)]
        return True
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(item, (ast.Tuple, ast.List)):
        if len(item.elts) != len(target.elts):
            return False
        return all(bind_loop_target(sub_tgt, sub_val, bindings) for sub_tgt, sub_val in zip(target.elts, item.elts))
    return False
