from __future__ import annotations

import ast
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any, Optional

from tg_flowmap.sast.builder_utils import extract_receiver_name
from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_command_helper_for_file, get_constants_for_file

_BindingsMap = dict[str, list[ast.AST]]
_MAX_BINDING_VARIANTS = 4
_MAX_BINDING_AST_NODES = 600


def _first_exprs(bindings: _BindingsMap) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, exprs in bindings.items():
        if exprs:
            val = _ast_to_value(exprs[0], {}, {})
            out[k] = val if val is not None else exprs[0]
    return out


def _ast_within_limit(node: ast.AST, limit: int = _MAX_BINDING_AST_NODES) -> bool:
    stack: list[ast.AST] = [node]
    count = 0
    while stack:
        cur = stack.pop()
        count += 1
        if count > limit:
            return False
        stack.extend(ast.iter_child_nodes(cur))
    return True


def _ast_struct_key(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def _tree_has_set_my_commands(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
            if fn in ("set_my_commands", "setMyCommands"):
                return True
    return False


def _merge_bindings(target: _BindingsMap, branch: _BindingsMap) -> None:
    for name, exprs in branch.items():
        bucket = target.setdefault(name, [])
        existing_keys = {_ast_struct_key(b) for b in bucket}
        for expr in exprs:
            if not _ast_within_limit(expr):
                bucket.clear()
                break
            key = _ast_struct_key(expr)
            if key not in existing_keys:
                if len(bucket) >= _MAX_BINDING_VARIANTS:
                    bucket.clear()
                    break
                existing_keys.add(key)
                bucket.append(expr)


class _FreezeBindings(ast.NodeTransformer):
    """Captures values used by an assignment before the name can be rebound."""

    def __init__(self, bindings: _BindingsMap):
        self.bindings = bindings

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if not isinstance(node.ctx, ast.Load) or node.id not in self.bindings:
            return node
        choices = self.bindings[node.id]
        if len(choices) == 1 and _ast_within_limit(choices[0]):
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


def _record_assign(stmt: ast.Assign | ast.AnnAssign, bindings: _BindingsMap, *, append: bool) -> None:
    if stmt.value is None:
        return
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    frozen: Optional[ast.AST] = None
    if _ast_within_limit(stmt.value):
        candidate = _FreezeBindings(bindings).visit(deepcopy(stmt.value))
        if _ast_within_limit(candidate):
            frozen = candidate
    for tgt in targets:
        if isinstance(tgt, ast.Name):
            if frozen is None:
                bindings[tgt.id] = []
            elif append:
                bucket = bindings.setdefault(tgt.id, [])
                key = _ast_struct_key(frozen)
                if not any(_ast_struct_key(b) == key for b in bucket):
                    if len(bucket) >= _MAX_BINDING_VARIANTS:
                        bucket.clear()
                    else:
                        bucket.append(frozen)
            else:
                bindings[tgt.id] = [frozen]


def _iter_branch_blocks(stmt: ast.stmt) -> list[list[ast.stmt]]:
    blocks: list[list[ast.stmt]] = []
    if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
        if stmt.body:
            blocks.append(stmt.body)
        if stmt.orelse:
            blocks.append(stmt.orelse)
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        if stmt.body:
            blocks.append(stmt.body)
    elif isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
        for attr in ("body", "orelse", "finalbody"):
            sub = getattr(stmt, attr, None)
            if sub:
                blocks.append(sub)
        for handler in getattr(stmt, "handlers", ()):
            if getattr(handler, "body", None):
                blocks.append(handler.body)
    elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
        for case in stmt.cases:
            if case.body:
                blocks.append(case.body)
    return blocks


def _collect_module_bindings(tree: ast.AST) -> _BindingsMap:
    bindings: _BindingsMap = {}

    def _walk_module_stmts(stmts: list[ast.stmt], *, in_branch: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                _record_assign(stmt, bindings, append=in_branch)
                continue
            for block in _iter_branch_blocks(stmt):
                _walk_module_stmts(block, in_branch=True)

    _walk_module_stmts(list(getattr(tree, "body", ())), in_branch=False)
    return bindings


def _iter_direct_expr_calls(stmt: ast.stmt) -> list[ast.Call]:
    calls: list[ast.Call] = []

    def _visit(node: ast.AST, *, is_root: bool = False) -> None:
        if not is_root and isinstance(
            node,
            (
                ast.stmt,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
                ast.Lambda,
                ast.ExceptHandler,
            ),
        ):
            return
        if not is_root and hasattr(ast, "MatchCase") and isinstance(node, ast.MatchCase):
            return
        if isinstance(node, ast.Call):
            calls.append(node)
        for child in ast.iter_child_nodes(node):
            _visit(child)

    _visit(stmt, is_root=True)
    return calls


def _clean_command_value(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    cleaned = val.strip()
    if not cleaned or "$" in cleaned or "*" in cleaned:
        return None
    return cleaned


def _build_eval_locals(
    scope_bindings: Optional[_BindingsMap],
    module_bindings: Optional[_BindingsMap],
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


def _clone_bindings(bindings: _BindingsMap) -> _BindingsMap:
    return {k: list(v) for k, v in bindings.items()}


_MAX_STATIC_LOOP_ITERS = 64


def _py_val_to_ast(val: Any) -> Optional[ast.expr]:
    if val is None or isinstance(val, (str, int, float, bool)):
        return ast.Constant(value=val)
    if isinstance(val, (list, tuple)):
        elts: list[ast.expr] = []
        for item in val:
            item_node = _py_val_to_ast(item)
            if item_node is None:
                return None
            elts.append(item_node)
        if isinstance(val, tuple):
            return ast.Tuple(elts=elts, ctx=ast.Load())
        return ast.List(elts=elts, ctx=ast.Load())
    if isinstance(val, dict):
        keys: list[Optional[ast.expr]] = []
        vals: list[ast.expr] = []
        for k, v in val.items():
            k_node = _py_val_to_ast(k)
            v_node = _py_val_to_ast(v)
            if k_node is None or v_node is None:
                return None
            keys.append(k_node)
            vals.append(v_node)
        return ast.Dict(keys=keys, values=vals)
    return None


def _lookup_binding_expr(
    name: str,
    scope_bindings: Optional[_BindingsMap],
    module_bindings: Optional[_BindingsMap],
    active_constants: dict[str, Any],
    global_bindings: Optional[_BindingsMap] = None,
) -> Optional[ast.expr]:
    for bmap in (scope_bindings, module_bindings, global_bindings):
        if bmap and name in bmap:
            exprs = bmap[name]
            if len(exprs) == 1 and isinstance(exprs[0], ast.expr):
                return exprs[0]
            return None
    if name in active_constants:
        return _py_val_to_ast(active_constants[name])
    return None


def _resolve_dict_node(
    node: ast.AST,
    scope_bindings: Optional[_BindingsMap],
    module_bindings: Optional[_BindingsMap],
    active_constants: dict[str, Any],
    visited: Optional[set[str]] = None,
    global_bindings: Optional[_BindingsMap] = None,
) -> Optional[ast.Dict]:
    if isinstance(node, ast.Dict):
        return node
    if isinstance(node, ast.Name):
        seen = set(visited or ())
        if node.id in seen:
            return None
        seen.add(node.id)
        bound = _lookup_binding_expr(node.id, scope_bindings, module_bindings, active_constants, global_bindings)
        if bound is not None:
            return _resolve_dict_node(bound, scope_bindings, module_bindings, active_constants, seen, global_bindings)
    return None


def _resolve_static_iterable(
    iter_expr: ast.AST,
    scope_bindings: Optional[_BindingsMap],
    module_bindings: Optional[_BindingsMap],
    active_constants: dict[str, Any],
    visited: Optional[set[str]] = None,
    global_bindings: Optional[_BindingsMap] = None,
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
        bound = _lookup_binding_expr(
            iter_expr.id, scope_bindings, module_bindings, active_constants, global_bindings
        )
        if bound is None:
            return None
        return _resolve_static_iterable(
            bound, scope_bindings, module_bindings, active_constants, seen, global_bindings
        )
    if (
        isinstance(iter_expr, ast.Call)
        and isinstance(iter_expr.func, ast.Attribute)
        and iter_expr.func.attr in ("items", "keys", "values")
        and not iter_expr.args
        and not iter_expr.keywords
    ):
        dict_node = _resolve_dict_node(
            iter_expr.func.value, scope_bindings, module_bindings, active_constants, visited, global_bindings
        )
        if dict_node is None:
            return None
        method = iter_expr.func.attr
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
    return None


def _bind_loop_target(target: ast.AST, item: ast.expr, bindings: _BindingsMap) -> bool:
    if isinstance(target, ast.Name):
        bindings[target.id] = [deepcopy(item)]
        return True
    if isinstance(target, (ast.Tuple, ast.List)):
        elts: Optional[list[ast.expr]] = None
        if isinstance(item, (ast.Tuple, ast.List)):
            elts = list(item.elts)
        if elts is None or len(elts) != len(target.elts):
            return False
        for sub_tgt, sub_val in zip(target.elts, elts):
            if not _bind_loop_target(sub_tgt, sub_val, bindings):
                return False
        return True
    return False


def _binds_non_ui_return(stmt: ast.Return) -> bool:
    if stmt.value is None:
        return False
    for node in ast.walk(stmt.value):
        if isinstance(node, ast.Call):
            name = (getattr(node.func, "attr", None) or getattr(node.func, "id", "") or "").lower()
            if "markup" in name or "keyboard" in name or "builder" in name or "button" in name:
                return False
        elif isinstance(node, ast.Dict):
            keys = {str(k.value) for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
            if keys & {"inline_keyboard", "keyboard"}:
                return False
    return True


class CommandParser:
    """Extracts bot command menus registered in set_my_commands / setMyCommands."""

    def __init__(self, state: AstParseState) -> None:
        self.state = state
        self._module_bindings_by_file: dict[str, _BindingsMap] = {}
        self._global_module_bindings: _BindingsMap = {}
        self._binding_owners: dict[str, set[str]] = {}
        self._current_filepath: Optional[Path] = None

    def clear_caches(self) -> None:
        """Clears cached module bindings across parse runs."""
        self._module_bindings_by_file.clear()
        self._global_module_bindings.clear()
        self._binding_owners.clear()
        self._current_filepath = None

    def extract_command_helpers(self, tree: ast.AST, filepath: Path) -> None:
        """Collects functions/methods returning command lists and caches module bindings."""
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        mod_helpers = self.state.module_command_helpers.setdefault(file_str, {})
        mod_bindings = _collect_module_bindings(tree)
        self._module_bindings_by_file[file_str] = mod_bindings
        for b_name, b_exprs in mod_bindings.items():
            owners = self._binding_owners.setdefault(b_name, set())
            owners.add(file_str)
            if len(owners) > 1:
                self._global_module_bindings.pop(b_name, None)
            elif len(b_exprs) == 1:
                self._global_module_bindings[b_name] = list(b_exprs)

        def _is_cmd_helper(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
            return any(
                isinstance(n, ast.Return) and _binds_non_ui_return(n)
                for n in ast.walk(fn)
            )

        def _reg(name: str, fn: ast.FunctionDef | ast.AsyncFunctionDef, class_name: Optional[str] = None) -> None:
            entry = (fn, filepath)
            mod_helpers[name] = entry
            if class_name:
                qualified = f"{class_name}.{name}"
                mod_helpers[qualified] = entry
                self.state.command_helper_source_modules.setdefault(qualified, set()).add(file_str)
                if len(self.state.command_helper_source_modules[qualified]) > 1:
                    self.state.global_command_helpers.pop(qualified, None)
                else:
                    self.state.global_command_helpers[qualified] = entry
            self.state.command_helper_source_modules.setdefault(name, set()).add(file_str)
            if len(self.state.command_helper_source_modules[name]) > 1:
                self.state.global_command_helpers.pop(name, None)
            else:
                self.state.global_command_helpers[name] = entry

        for node in getattr(tree, "body", ()):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_cmd_helper(node):
                _reg(node.name, node)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_cmd_helper(item):
                        _reg(item.name, item, class_name=node.name)

    def extract_set_my_commands(self, tree: ast.AST, filepath: Path) -> None:
        """Extracts bot commands registered in set_my_commands / setMyCommands calls."""
        if not _tree_has_set_my_commands(tree):
            return
        prev_file = self._current_filepath
        self._current_filepath = filepath
        try:
            active_constants = get_constants_for_file(self.state, filepath)
            file_str = str(filepath)
            module_bindings = self._module_bindings_by_file.get(file_str)
            if module_bindings is None:
                module_bindings = _collect_module_bindings(tree)
                self._module_bindings_by_file[file_str] = module_bindings
            self._scan_block(
                list(getattr(tree, "body", ())),
                tree=tree,
                scope_bindings={},
                module_bindings=module_bindings,
                active_constants=active_constants,
            )
        finally:
            self._current_filepath = prev_file

    def _scan_block(
        self,
        stmts: list[ast.stmt],
        *,
        tree: Optional[ast.AST],
        scope_bindings: _BindingsMap,
        module_bindings: _BindingsMap,
        active_constants: dict[str, Any],
        return_entries: Optional[list[tuple[ast.expr, _BindingsMap]]] = None,
    ) -> set[str]:
        definitely_assigned: set[str] = set()
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if return_entries is not None:
                    continue
                child_scope = _clone_bindings(scope_bindings)
                args = stmt.args
                params = [*args.posonlyargs, *args.args, *args.kwonlyargs]
                params.extend(p for p in (args.vararg, args.kwarg) if p is not None)
                for param in params:
                    child_scope[param.arg] = []
                self._scan_block(
                    list(stmt.body),
                    tree=tree,
                    scope_bindings=child_scope,
                    module_bindings=module_bindings,
                    active_constants=active_constants,
                )
                continue
            if isinstance(stmt, ast.ClassDef):
                if return_entries is not None:
                    continue
                self._scan_block(
                    list(stmt.body),
                    tree=tree,
                    scope_bindings={},
                    module_bindings=module_bindings,
                    active_constants=active_constants,
                )
                continue

            if return_entries is not None and isinstance(stmt, ast.Return) and stmt.value is not None:
                return_entries.append((stmt.value, _clone_bindings(scope_bindings)))
                continue

            if return_entries is None:
                self._inspect_stmt_calls(stmt, tree, scope_bindings, module_bindings, active_constants)
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                _record_assign(stmt, scope_bindings, append=False)
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for tgt in targets:
                    if isinstance(tgt, ast.Name):
                        definitely_assigned.add(tgt.id)
                continue

            if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) and isinstance(stmt.op, ast.Add):
                name = stmt.target.id
                rhs: Optional[ast.AST] = None
                if _ast_within_limit(stmt.value):
                    cand_rhs = _FreezeBindings(scope_bindings).visit(deepcopy(stmt.value))
                    if _ast_within_limit(cand_rhs):
                        rhs = cand_rhs
                prev_exprs = scope_bindings[name] if name in scope_bindings else module_bindings.get(name)
                if (
                    prev_exprs
                    and len(prev_exprs) <= _MAX_BINDING_VARIANTS
                    and isinstance(rhs, ast.expr)
                ):
                    combined: list[ast.AST] = []
                    for prev in prev_exprs:
                        if not isinstance(prev, ast.expr) or not _ast_within_limit(prev):
                            combined = []
                            break
                        node_sum = ast.BinOp(left=deepcopy(prev), op=ast.Add(), right=deepcopy(rhs))
                        if not _ast_within_limit(node_sum):
                            combined = []
                            break
                        combined.append(node_sum)
                    scope_bindings[name] = combined if len(combined) == len(prev_exprs) else []
                else:
                    scope_bindings[name] = []
                definitely_assigned.add(name)
                continue

            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Attribute)
                and isinstance(stmt.value.func.value, ast.Name)
            ):
                call = stmt.value
                name = stmt.value.func.value.id
                method = stmt.value.func.attr
                if method == "clear" and not call.args and not call.keywords:
                    scope_bindings[name] = [ast.List(elts=[], ctx=ast.Load())]
                    definitely_assigned.add(name)
                    continue
                if method in ("append", "extend") and len(call.args) == 1 and not call.keywords:
                    arg: Optional[ast.AST] = None
                    if _ast_within_limit(call.args[0]):
                        cand_arg = _FreezeBindings(scope_bindings).visit(deepcopy(call.args[0]))
                        if _ast_within_limit(cand_arg):
                            arg = cand_arg
                    rhs_node: Optional[ast.expr] = (
                        ast.List(elts=[arg], ctx=ast.Load())
                        if method == "append" and isinstance(arg, ast.expr)
                        else (arg if isinstance(arg, ast.expr) else None)
                    )
                    prev_exprs = scope_bindings[name] if name in scope_bindings else module_bindings.get(name)
                    if (
                        prev_exprs
                        and len(prev_exprs) <= _MAX_BINDING_VARIANTS
                        and rhs_node is not None
                    ):
                        combined_mut: list[ast.AST] = []
                        for prev in prev_exprs:
                            if not isinstance(prev, ast.expr) or not _ast_within_limit(prev):
                                combined_mut = []
                                break
                            node_sum = ast.BinOp(left=deepcopy(prev), op=ast.Add(), right=deepcopy(rhs_node))
                            if not _ast_within_limit(node_sum):
                                combined_mut = []
                                break
                            combined_mut.append(node_sum)
                        scope_bindings[name] = combined_mut if len(combined_mut) == len(prev_exprs) else []
                    else:
                        scope_bindings[name] = []
                    definitely_assigned.add(name)
                    continue
                if method in ("pop", "remove", "insert") and (name in scope_bindings or name in module_bindings):
                    scope_bindings[name] = []
                    definitely_assigned.add(name)
                    continue

            if isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
                try_node = getattr(stmt, "body")
                success = _clone_bindings(scope_bindings)
                scan = partial(
                    self._scan_block,
                    tree=tree,
                    module_bindings=module_bindings,
                    active_constants=active_constants,
                    return_entries=return_entries,
                )
                scan(try_node, scope_bindings=success)
                scan(getattr(stmt, "orelse"), scope_bindings=success)
                merged = _clone_bindings(success)
                for handler in getattr(stmt, "handlers"):
                    recovered = _clone_bindings(scope_bindings)
                    _merge_bindings(recovered, success)
                    if handler.name:
                        recovered[handler.name] = []
                    scan(handler.body, scope_bindings=recovered)
                    _merge_bindings(merged, recovered)
                scope_bindings.update(merged)
                definitely_assigned.update(scan(getattr(stmt, "finalbody"), scope_bindings=scope_bindings))
                continue

            if isinstance(stmt, (ast.Continue, ast.Break)):
                return set(definitely_assigned)

            if isinstance(stmt, ast.If) and stmt.body and isinstance(stmt.body[-1], (ast.Continue, ast.Break)) and not stmt.orelse:
                cond_val = _ast_to_value(
                    stmt.test,
                    _first_exprs(scope_bindings),
                    active_constants,
                )
                if cond_val is True:
                    return set(definitely_assigned)

            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                items = _resolve_static_iterable(
                    stmt.iter,
                    scope_bindings,
                    module_bindings,
                    active_constants,
                    global_bindings=self._global_module_bindings,
                )
                if items is not None and 0 < len(items) <= _MAX_STATIC_LOOP_ITERS:
                    loop_scope = _clone_bindings(scope_bindings)
                    all_ok = True
                    broke_out = False
                    for item in items:
                        if not _bind_loop_target(stmt.target, item, loop_scope):
                            all_ok = False
                            break
                        hit_break = False
                        for sub_stmt in stmt.body:
                            if isinstance(sub_stmt, ast.Break):
                                hit_break = True
                                broke_out = True
                                break
                            if isinstance(sub_stmt, ast.Continue):
                                break
                            if (
                                isinstance(sub_stmt, ast.If)
                                and sub_stmt.body
                                and not sub_stmt.orelse
                                and isinstance(sub_stmt.body[-1], (ast.Continue, ast.Break))
                            ):
                                cond_val = _ast_to_value(
                                    sub_stmt.test,
                                    _first_exprs(loop_scope),
                                    active_constants,
                                )
                                if cond_val is True:
                                    if len(sub_stmt.body) > 1:
                                        definitely_assigned.update(
                                            self._scan_block(
                                                list(sub_stmt.body[:-1]),
                                                tree=tree,
                                                scope_bindings=loop_scope,
                                                module_bindings=module_bindings,
                                                active_constants=active_constants,
                                                return_entries=return_entries,
                                            )
                                        )
                                    if isinstance(sub_stmt.body[-1], ast.Break):
                                        hit_break = True
                                        broke_out = True
                                    break
                            definitely_assigned.update(
                                self._scan_block(
                                    [sub_stmt],
                                    tree=tree,
                                    scope_bindings=loop_scope,
                                    module_bindings=module_bindings,
                                    active_constants=active_constants,
                                    return_entries=return_entries,
                                )
                            )
                        if hit_break:
                            break
                    if all_ok:
                        if stmt.orelse and not broke_out:
                            definitely_assigned.update(
                                self._scan_block(
                                    list(stmt.orelse),
                                    tree=tree,
                                    scope_bindings=loop_scope,
                                    module_bindings=module_bindings,
                                    active_constants=active_constants,
                                    return_entries=return_entries,
                                )
                            )
                        scope_bindings.update(loop_scope)
                        continue

            branch_blocks = _iter_branch_blocks(stmt)
            if branch_blocks:
                before = _clone_bindings(scope_bindings)
                merged_branches: _BindingsMap = {}
                branch_assigned_sets: list[set[str]] = []
                for block in branch_blocks:
                    branch_scope = _clone_bindings(before)
                    assigned = self._scan_block(
                        block,
                        tree=tree,
                        scope_bindings=branch_scope,
                        module_bindings=module_bindings,
                        active_constants=active_constants,
                        return_entries=return_entries,
                    )
                    branch_assigned_sets.append(assigned)
                    _merge_bindings(merged_branches, branch_scope)

                definite_overwrite: set[str] = set()
                if (
                    (isinstance(stmt, ast.If) and stmt.orelse and len(branch_assigned_sets) == 2)
                    or isinstance(stmt, (ast.With, ast.AsyncWith))
                ):
                    definite_overwrite = set.intersection(*branch_assigned_sets)
                for name in definite_overwrite:
                    if name in merged_branches:
                        scope_bindings[name] = list(merged_branches[name])
                definite_remainder = {
                    name: exprs for name, exprs in merged_branches.items() if name not in definite_overwrite
                }
                _merge_bindings(scope_bindings, definite_remainder)
                definitely_assigned.update(definite_overwrite)
        return definitely_assigned

    def _inspect_stmt_calls(
        self,
        stmt: ast.stmt,
        tree: Optional[ast.AST],
        scope_bindings: _BindingsMap,
        module_bindings: _BindingsMap,
        active_constants: dict[str, Any],
    ) -> None:
        for subnode in _iter_direct_expr_calls(stmt):

            func_name = getattr(subnode.func, "attr", None) or getattr(subnode.func, "id", "")
            if func_name not in ("set_my_commands", "setMyCommands"):
                continue

            self.state.has_set_my_commands = True
            commands_node = None
            for kw in subnode.keywords:
                if kw.arg in ("commands", "custom_commands"):
                    commands_node = kw.value
                    break
            if commands_node is None and subnode.args:
                commands_node = subnode.args[0]
            if commands_node is None:
                self.state.ambiguous_menu_commands = True
                continue

            self.parse_commands_list(
                commands_node,
                tree,
                active_constants=active_constants,
                scope_bindings=_clone_bindings(scope_bindings),
                module_bindings=_clone_bindings(module_bindings),
            )

    def _resolve_bound_exprs(
        self,
        name: str,
        exprs: list[ast.AST],
        tree: Optional[ast.AST],
        visited_names: set[str],
        active_constants: dict[str, Any],
        scope_bindings: _BindingsMap,
        module_bindings: _BindingsMap,
        definite: bool,
    ) -> None:
        if not exprs or len(exprs) > 1:
            self.state.ambiguous_menu_commands = True
        for expr in exprs:
            self.parse_commands_list(
                expr,
                tree,
                visited_names=set(visited_names),
                active_constants=active_constants,
                scope_bindings=scope_bindings,
                module_bindings=module_bindings,
                definite=definite and len(exprs) == 1,
            )

    def _record_command(self, command: str, definite: bool) -> None:
        name = command.strip().lstrip("/")
        self.state.registered_menu_commands.add(name)
        if definite:
            self.state.definite_menu_commands.add(name)

    def _lookup_command_helper(
        self,
        call_node: ast.Call,
    ) -> Optional[tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
        filepath = self._current_filepath or self.state.current_filepath
        qual_name = extract_receiver_name(call_node.func)
        bare_name = getattr(call_node.func, "attr", None) or getattr(call_node.func, "id", "") or ""
        if qual_name:
            found = get_command_helper_for_file(self.state, qual_name, filepath)
            if found is not None:
                return found
            if "." in qual_name:
                mod_part, fn_part = qual_name.rsplit(".", 1)
                stem_owners = self.state.stem_to_files.get(mod_part, set())
                if len(stem_owners) == 1:
                    owner_file = next(iter(stem_owners))
                    found = self.state.module_command_helpers.get(owner_file, {}).get(fn_part)
                    if found is not None:
                        return found
        if bare_name:
            return get_command_helper_for_file(self.state, bare_name, filepath)
        return None

    def parse_commands_list(
        self,
        node: ast.AST,
        tree: Optional[ast.AST] = None,
        visited_names: Optional[set[str]] = None,
        active_constants: Optional[dict[str, Any]] = None,
        scope_bindings: Optional[_BindingsMap] = None,
        module_bindings: Optional[_BindingsMap] = None,
        definite: bool = True,
        visited_helpers: Optional[set[str]] = None,
    ) -> None:
        """Parses a list/tuple/concatenation/comprehension/helper of BotCommand entries."""
        consts = active_constants if active_constants is not None else get_constants_for_file(self.state)
        if isinstance(node, (ast.List, ast.Tuple)):
            for elt in node.elts:
                if isinstance(elt, ast.Starred):
                    self.parse_commands_list(
                        elt.value,
                        tree,
                        visited_names=set(visited_names or ()),
                        active_constants=consts,
                        scope_bindings=scope_bindings,
                        module_bindings=module_bindings,
                        definite=definite,
                        visited_helpers=visited_helpers,
                    )
                    continue
                cmd_name = self._extract_single_bot_command(
                    elt,
                    active_constants=consts,
                    scope_bindings=scope_bindings,
                    module_bindings=module_bindings,
                )
                if cmd_name:
                    self._record_command(cmd_name, definite)
                else:
                    self.state.ambiguous_menu_commands = True
            return

        if isinstance(node, ast.ListComp) and len(node.generators) == 1:
            comp = node.generators[0]
            items = _resolve_static_iterable(
                comp.iter,
                scope_bindings,
                module_bindings,
                consts,
                global_bindings=self._global_module_bindings,
            )
            if items is not None and 0 < len(items) <= _MAX_STATIC_LOOP_ITERS:
                has_ifs = bool(comp.ifs)
                for item in items:
                    comp_scope = _clone_bindings(scope_bindings or {})
                    if not _bind_loop_target(comp.target, item, comp_scope):
                        self.state.ambiguous_menu_commands = True
                        continue
                    cmd_name = self._extract_single_bot_command(
                        node.elt,
                        active_constants=consts,
                        scope_bindings=comp_scope,
                        module_bindings=module_bindings,
                    )
                    if cmd_name:
                        self._record_command(cmd_name, definite and not has_ifs)
                    else:
                        self.state.ambiguous_menu_commands = True
                if has_ifs:
                    self.state.ambiguous_menu_commands = True
                return

        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            base_visited = set(visited_names or ())
            self.parse_commands_list(
                node.left,
                tree,
                visited_names=set(base_visited),
                active_constants=consts,
                scope_bindings=scope_bindings,
                module_bindings=module_bindings,
                definite=definite,
                visited_helpers=visited_helpers,
            )
            self.parse_commands_list(
                node.right,
                tree,
                visited_names=set(base_visited),
                active_constants=consts,
                scope_bindings=scope_bindings,
                module_bindings=module_bindings,
                definite=definite,
                visited_helpers=visited_helpers,
            )
            return

        if isinstance(node, ast.Subscript):
            dict_node = _resolve_dict_node(
                node.value, scope_bindings, module_bindings, consts, global_bindings=self._global_module_bindings
            )
            if dict_node is not None and dict_node.values:
                lookup_key = _ast_to_value(node.slice, _first_exprs(scope_bindings or {}), consts)
                if isinstance(lookup_key, (str, int, bool)) and not (isinstance(lookup_key, str) and lookup_key.startswith("$")):
                    matched_vals = [
                        val_expr
                        for k_expr, val_expr in zip(dict_node.keys, dict_node.values)
                        if k_expr is not None
                        and _ast_to_value(k_expr, _first_exprs(scope_bindings or {}), consts) == lookup_key
                    ]
                    if matched_vals:
                        for val_expr in matched_vals:
                            self.parse_commands_list(
                                val_expr,
                                tree,
                                visited_names=set(visited_names or ()),
                                active_constants=consts,
                                scope_bindings=scope_bindings,
                                module_bindings=module_bindings,
                                definite=definite and len(matched_vals) == 1,
                                visited_helpers=visited_helpers,
                            )
                        return
                for val_expr in dict_node.values:
                    self.parse_commands_list(
                        val_expr,
                        tree,
                        visited_names=set(visited_names or ()),
                        active_constants=consts,
                        scope_bindings=scope_bindings,
                        module_bindings=module_bindings,
                        definite=definite and len(dict_node.values) == 1,
                        visited_helpers=visited_helpers,
                    )
                if len(dict_node.values) > 1:
                    self.state.ambiguous_menu_commands = True
                return

        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and node.args
            ):
                dict_node = _resolve_dict_node(
                    node.func.value,
                    scope_bindings,
                    module_bindings,
                    consts,
                    global_bindings=self._global_module_bindings,
                )
                if dict_node is not None and dict_node.values:
                    default_expr = (
                        node.args[1]
                        if len(node.args) >= 2
                        else next((kw.value for kw in node.keywords if kw.arg == "default"), None)
                    )
                    lookup_key = _ast_to_value(node.args[0], _first_exprs(scope_bindings or {}), consts)
                    if isinstance(lookup_key, (str, int, bool)) and not (isinstance(lookup_key, str) and lookup_key.startswith("$")):
                        matched_vals = [
                            val_expr
                            for k_expr, val_expr in zip(dict_node.keys, dict_node.values)
                            if k_expr is not None
                            and _ast_to_value(k_expr, _first_exprs(scope_bindings or {}), consts) == lookup_key
                        ]
                        target_vals = matched_vals if matched_vals else ([default_expr] if default_expr is not None else [])
                        if target_vals:
                            for val_expr in target_vals:
                                self.parse_commands_list(
                                    val_expr,
                                    tree,
                                    visited_names=set(visited_names or ()),
                                    active_constants=consts,
                                    scope_bindings=scope_bindings,
                                    module_bindings=module_bindings,
                                    definite=definite and len(target_vals) == 1,
                                    visited_helpers=visited_helpers,
                                )
                            return
                    candidates = list(dict_node.values)
                    if default_expr is not None:
                        candidates.append(default_expr)
                    for cand_expr in candidates:
                        self.parse_commands_list(
                            cand_expr,
                            tree,
                            visited_names=set(visited_names or ()),
                            active_constants=consts,
                            scope_bindings=scope_bindings,
                            module_bindings=module_bindings,
                            definite=definite and len(candidates) == 1,
                            visited_helpers=visited_helpers,
                        )
                    if len(candidates) > 1:
                        self.state.ambiguous_menu_commands = True
                    return

            found_helper = self._lookup_command_helper(node)
            if found_helper is not None:
                helper_fn, helper_file = found_helper
                helper_key = f"{helper_file}:{helper_fn.name}"
                seen_helpers = set(visited_helpers or ())
                if helper_key not in seen_helpers:
                    seen_helpers.add(helper_key)
                    helper_consts = get_constants_for_file(self.state, helper_file)
                    helper_mod_bindings = self._module_bindings_by_file.get(str(helper_file), {})
                    helper_scope: _BindingsMap = {}
                    for param in [
                        *getattr(helper_fn.args, "posonlyargs", []),
                        *getattr(helper_fn.args, "args", []),
                        *getattr(helper_fn.args, "kwonlyargs", []),
                    ]:
                        helper_scope[param.arg] = []
                    return_entries: list[tuple[ast.expr, _BindingsMap]] = []
                    self._scan_block(
                        list(helper_fn.body),
                        tree=None,
                        scope_bindings=helper_scope,
                        module_bindings=helper_mod_bindings,
                        active_constants=helper_consts,
                        return_entries=return_entries,
                    )
                    if return_entries:
                        is_multi_ret = len(return_entries) > 1
                        if is_multi_ret:
                            self.state.ambiguous_menu_commands = True
                        for ret_expr, ret_bindings in return_entries:
                            self.parse_commands_list(
                                ret_expr,
                                tree=None,
                                visited_names=set(),
                                active_constants=helper_consts,
                                scope_bindings=ret_bindings,
                                module_bindings=helper_mod_bindings,
                                definite=definite and not is_multi_ret,
                                visited_helpers=seen_helpers,
                            )
                        return

        if isinstance(node, ast.Name):
            visited = set(visited_names or ())
            if node.id in visited:
                return
            visited.add(node.id)

            if scope_bindings is not None or module_bindings is not None:
                s_map = scope_bindings or {}
                m_map = module_bindings or {}
                if node.id in s_map:
                    self._resolve_bound_exprs(node.id, s_map[node.id], tree, visited, consts, s_map, m_map, definite)
                    return
                if node.id in m_map:
                    self._resolve_bound_exprs(node.id, m_map[node.id], tree, visited, consts, s_map, m_map, definite)
                    return
                if node.id in self._global_module_bindings:
                    self._resolve_bound_exprs(
                        node.id, self._global_module_bindings[node.id], tree, visited, consts, s_map, m_map, definite
                    )
                    return

            var_val = consts.get(node.id)
            found_any = False
            has_unresolved = False
            if isinstance(var_val, list):
                for item in var_val:
                    if isinstance(item, str):
                        self._record_command(item, definite)
                        found_any = True
                    elif isinstance(item, dict) and "command" in item:
                        self._record_command(str(item["command"]), definite)
                        found_any = True
                    else:
                        has_unresolved = True
                if found_any and not has_unresolved:
                    return

            if scope_bindings is not None or module_bindings is not None:
                self.state.ambiguous_menu_commands = True
                return

            if (not found_any or has_unresolved) and tree is not None:
                for n in ast.walk(tree):
                    if isinstance(n, (ast.Assign, ast.AnnAssign)):
                        targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                        for t in targets:
                            if isinstance(t, ast.Name) and t.id == node.id and n.value:
                                self.parse_commands_list(
                                    n.value, tree, visited_names=visited, active_constants=consts
                                )
                                return
            return

        self.state.ambiguous_menu_commands = True

    def _extract_single_bot_command(
        self,
        elt: ast.AST,
        active_constants: Optional[dict] = None,
        scope_bindings: Optional[_BindingsMap] = None,
        module_bindings: Optional[_BindingsMap] = None,
        visited_names: Optional[set[str]] = None,
    ) -> Optional[str]:
        """Extracts command name from BotCommand call, dict, tuple, variable or constant."""
        consts = active_constants if active_constants is not None else get_constants_for_file(self.state)
        local_vars, eval_consts = _build_eval_locals(scope_bindings, module_bindings, consts)

        if isinstance(elt, ast.Name):
            visited = set(visited_names or ())
            if elt.id not in visited:
                visited.add(elt.id)
                for bindings in (scope_bindings, module_bindings):
                    if bindings and elt.id in bindings:
                        exprs = bindings[elt.id]
                        if len(exprs) == 1:
                            return self._extract_single_bot_command(
                                exprs[0],
                                active_constants=consts,
                                scope_bindings=scope_bindings,
                                module_bindings=module_bindings,
                                visited_names=visited,
                            )
                        return None
            return _clean_command_value(_ast_to_value(elt, local_vars, eval_consts))

        if isinstance(elt, ast.Call):
            for kw in elt.keywords:
                if kw.arg in ("command", "cmd"):
                    return _clean_command_value(_ast_to_value(kw.value, local_vars, eval_consts))
            if elt.args:
                return _clean_command_value(_ast_to_value(elt.args[0], local_vars, eval_consts))
        elif isinstance(elt, ast.Dict):
            for k, v in zip(elt.keys, elt.values):
                if isinstance(k, ast.Constant) and k.value in ("command", "cmd"):
                    return _clean_command_value(_ast_to_value(v, local_vars, eval_consts))
        elif isinstance(elt, (ast.Tuple, ast.List)) and elt.elts:
            return _clean_command_value(_ast_to_value(elt.elts[0], local_vars, eval_consts))
        elif isinstance(elt, ast.Constant):
            return _clean_command_value(elt.value)
        return None
