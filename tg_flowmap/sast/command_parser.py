from __future__ import annotations

import ast
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any, Optional

from tg_flowmap.sast.evaluator import _ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file

_BindingsMap = dict[str, list[ast.AST]]


def _merge_bindings(target: _BindingsMap, branch: _BindingsMap) -> None:
    for name, exprs in branch.items():
        bucket = target.setdefault(name, [])
        for expr in exprs:
            if expr not in bucket:
                bucket.append(expr)


class _FreezeBindings(ast.NodeTransformer):
    """Captures values used by an assignment before the name can be rebound."""

    def __init__(self, bindings: _BindingsMap):
        self.bindings = bindings

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if not isinstance(node.ctx, ast.Load) or node.id not in self.bindings:
            return node
        choices = self.bindings[node.id]
        return choices[0] if len(choices) == 1 else ast.Constant(None)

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
    value = _FreezeBindings(bindings).visit(deepcopy(stmt.value))
    for tgt in targets:
        if isinstance(tgt, ast.Name):
            if append:
                bucket = bindings.setdefault(tgt.id, [])
                if value not in bucket:
                    bucket.append(value)
            else:
                bindings[tgt.id] = [value]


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


class CommandParser:
    """Extracts bot command menus registered in set_my_commands / setMyCommands."""

    def __init__(self, state: AstParseState) -> None:
        self.state = state

    def extract_set_my_commands(self, tree: ast.AST, filepath: Path) -> None:
        """Extracts bot commands registered in set_my_commands / setMyCommands calls."""
        active_constants = get_constants_for_file(self.state, filepath)
        module_bindings = _collect_module_bindings(tree)
        self._scan_block(
            list(getattr(tree, "body", ())),
            tree=tree,
            scope_bindings={},
            module_bindings=module_bindings,
            active_constants=active_constants,
        )

    def _scan_block(
        self,
        stmts: list[ast.stmt],
        *,
        tree: ast.AST,
        scope_bindings: _BindingsMap,
        module_bindings: _BindingsMap,
        active_constants: dict[str, Any],
    ) -> set[str]:
        definitely_assigned: set[str] = set()
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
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
                self._scan_block(
                    list(stmt.body),
                    tree=tree,
                    scope_bindings={},
                    module_bindings=module_bindings,
                    active_constants=active_constants,
                )
                continue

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
                rhs = _FreezeBindings(scope_bindings).visit(deepcopy(stmt.value))
                prev_exprs = scope_bindings.get(name) or module_bindings.get(name)
                if prev_exprs and isinstance(rhs, ast.expr):
                    combined: list[ast.AST] = [
                        ast.BinOp(left=deepcopy(prev), op=ast.Add(), right=deepcopy(rhs))
                        for prev in prev_exprs
                        if isinstance(prev, ast.expr)
                    ]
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
                    arg = _FreezeBindings(scope_bindings).visit(deepcopy(call.args[0]))
                    rhs_node: Optional[ast.expr] = (
                        ast.List(elts=[arg], ctx=ast.Load())
                        if method == "append" and isinstance(arg, ast.expr)
                        else (arg if isinstance(arg, ast.expr) else None)
                    )
                    prev_exprs = scope_bindings.get(name) or module_bindings.get(name)
                    if prev_exprs and rhs_node is not None:
                        combined_mut: list[ast.AST] = [
                            ast.BinOp(left=deepcopy(prev), op=ast.Add(), right=deepcopy(rhs_node))
                            for prev in prev_exprs
                            if isinstance(prev, ast.expr)
                        ]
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
                scan = partial(self._scan_block, tree=tree, module_bindings=module_bindings, active_constants=active_constants)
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
        tree: ast.AST,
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

    def parse_commands_list(
        self,
        node: ast.AST,
        tree: Optional[ast.AST] = None,
        visited_names: Optional[set] = None,
        active_constants: Optional[dict] = None,
        scope_bindings: Optional[_BindingsMap] = None,
        module_bindings: Optional[_BindingsMap] = None,
        definite: bool = True,
    ) -> None:
        """Parses a list/tuple/concatenation of BotCommand objects or variable reference."""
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
            )
            self.parse_commands_list(
                node.right,
                tree,
                visited_names=set(base_visited),
                active_constants=consts,
                scope_bindings=scope_bindings,
                module_bindings=module_bindings,
                definite=definite,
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
