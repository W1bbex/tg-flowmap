"""Извлечение команд меню (`set_my_commands` / `setMyCommands`) из AST бота."""

from __future__ import annotations

import ast
from functools import partial
from pathlib import Path
from typing import Any, Optional

from tg_flowmap.sast.ast_bindings import (
    MAX_STATIC_LOOP_ITERS,
    BindingsMap,
    append_binding_expr,
    bind_loop_target,
    clone_bindings,
    collect_module_bindings,
    first_exprs,
    freeze_expr,
    iter_branch_blocks,
    iter_direct_expr_calls,
    merge_bindings,
    record_assign,
    resolve_static_iterable,
)
from tg_flowmap.sast.command_list_parser import CommandListParser
from tg_flowmap.sast.evaluator import ast_to_value
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file


def _tree_has_set_my_commands(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
            if fn in ("set_my_commands", "setMyCommands"):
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


def _is_command_helper_fn(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(isinstance(n, ast.Return) and _binds_non_ui_return(n) for n in ast.walk(fn))


class CommandParser:
    """Извлекает команды меню бота, регистрируемые через `set_my_commands` / `setMyCommands`."""

    def __init__(self, state: AstParseState) -> None:
        self._state = state
        self._module_bindings_by_file: dict[str, BindingsMap] = {}
        self._global_module_bindings: BindingsMap = {}
        self._binding_owners: dict[str, set[str]] = {}
        self._current_filepath: Optional[Path] = None
        self._list_parser = CommandListParser(
            state,
            self._module_bindings_by_file,
            self._global_module_bindings,
            self._scan_block,
        )

    @property
    def state(self) -> AstParseState:
        return self._state

    @state.setter
    def state(self, value: AstParseState) -> None:
        self._state = value
        self._list_parser.state = value

    def clear_caches(self) -> None:
        """Сбрасывает кеши модульных привязок между прогонами парсера."""
        self._module_bindings_by_file.clear()
        self._global_module_bindings.clear()
        self._binding_owners.clear()
        self._current_filepath = None

    def _record_module_bindings(self, file_str: str, mod_bindings: BindingsMap) -> None:
        self._module_bindings_by_file[file_str] = mod_bindings
        for b_name, b_exprs in mod_bindings.items():
            owners = self._binding_owners.setdefault(b_name, set())
            owners.add(file_str)
            if len(owners) > 1:
                self._global_module_bindings.pop(b_name, None)
            elif len(b_exprs) == 1:
                self._global_module_bindings[b_name] = list(b_exprs)

    def _register_helper_symbol(self, symbol: str, entry: tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path], file_str: str) -> None:
        owners = self.state.command_helper_source_modules.setdefault(symbol, set())
        owners.add(file_str)
        if len(owners) > 1:
            self.state.global_command_helpers.pop(symbol, None)
        else:
            self.state.global_command_helpers[symbol] = entry

    def extract_command_helpers(self, tree: ast.AST, filepath: Path) -> None:
        """Собирает функции/методы, возвращающие списки команд, и кеширует привязки модуля."""
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        mod_helpers = self.state.module_command_helpers.setdefault(file_str, {})
        self._record_module_bindings(file_str, collect_module_bindings(tree))

        for node in getattr(tree, "body", ()):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_command_helper_fn(node):
                entry = (node, filepath)
                mod_helpers[node.name] = entry
                self._register_helper_symbol(node.name, entry, file_str)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_command_helper_fn(item):
                        entry = (item, filepath)
                        qualified = f"{node.name}.{item.name}"
                        mod_helpers[item.name] = entry
                        mod_helpers[qualified] = entry
                        self._register_helper_symbol(qualified, entry, file_str)
                        self._register_helper_symbol(item.name, entry, file_str)

    def extract_set_my_commands(self, tree: ast.AST, filepath: Path) -> None:
        """Извлекает команды меню из вызовов `set_my_commands` / `setMyCommands`."""
        if not _tree_has_set_my_commands(tree):
            return
        prev_file = self._current_filepath
        self._current_filepath = filepath
        try:
            active_constants = get_constants_for_file(self.state, filepath)
            file_str = str(filepath)
            module_bindings = self._module_bindings_by_file.get(file_str)
            if module_bindings is None:
                module_bindings = collect_module_bindings(tree)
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

    def _scan_nested_def(
        self,
        stmt: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
        tree: Optional[ast.AST],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
    ) -> None:
        if isinstance(stmt, ast.ClassDef):
            child_scope: BindingsMap = {}
        else:
            child_scope = clone_bindings(scope_bindings)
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

    def _scan_list_mutation_call(
        self,
        call: ast.Call,
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        definitely_assigned: set[str],
    ) -> bool:
        if not (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)):
            return False
        name = call.func.value.id
        method = call.func.attr
        if method == "clear" and not call.args and not call.keywords:
            scope_bindings[name] = [ast.List(elts=[], ctx=ast.Load())]
            definitely_assigned.add(name)
            return True
        if method in ("append", "extend") and len(call.args) == 1 and not call.keywords:
            arg = freeze_expr(call.args[0], scope_bindings)
            rhs_node: Optional[ast.expr] = (
                ast.List(elts=[arg], ctx=ast.Load())
                if method == "append" and isinstance(arg, ast.expr)
                else (arg if isinstance(arg, ast.expr) else None)
            )
            append_binding_expr(scope_bindings, module_bindings, name, rhs_node)
            definitely_assigned.add(name)
            return True
        if method in ("pop", "remove", "insert") and (name in scope_bindings or name in module_bindings):
            scope_bindings[name] = []
            definitely_assigned.add(name)
            return True
        return False

    def _scan_assign_or_mutation(
        self,
        stmt: ast.stmt,
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        definitely_assigned: set[str],
    ) -> bool:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            record_assign(stmt, scope_bindings, append=False)
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for tgt in targets:
                if isinstance(tgt, ast.Name):
                    definitely_assigned.add(tgt.id)
            return True
        if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) and isinstance(stmt.op, ast.Add):
            rhs = freeze_expr(stmt.value, scope_bindings)
            rhs_expr = rhs if isinstance(rhs, ast.expr) else None
            append_binding_expr(scope_bindings, module_bindings, stmt.target.id, rhs_expr)
            definitely_assigned.add(stmt.target.id)
            return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            return self._scan_list_mutation_call(stmt.value, scope_bindings, module_bindings, definitely_assigned)
        return False

    def _scan_try(
        self,
        stmt: ast.stmt,
        tree: Optional[ast.AST],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
        return_entries: Optional[list[tuple[ast.expr, BindingsMap]]],
    ) -> set[str]:
        success = clone_bindings(scope_bindings)
        scan = partial(
            self._scan_block,
            tree=tree,
            module_bindings=module_bindings,
            active_constants=active_constants,
            return_entries=return_entries,
        )
        scan(getattr(stmt, "body"), scope_bindings=success)
        scan(getattr(stmt, "orelse"), scope_bindings=success)
        merged = clone_bindings(success)
        for handler in getattr(stmt, "handlers"):
            recovered = clone_bindings(scope_bindings)
            merge_bindings(recovered, success)
            if handler.name:
                recovered[handler.name] = []
            scan(handler.body, scope_bindings=recovered)
            merge_bindings(merged, recovered)
        scope_bindings.update(merged)
        return scan(getattr(stmt, "finalbody"), scope_bindings=scope_bindings)

    @staticmethod
    def _is_guarded_loop_jump(stmt: ast.stmt, scope_bindings: BindingsMap, active_constants: dict[str, Any]) -> bool:
        return (
            isinstance(stmt, ast.If)
            and bool(stmt.body)
            and not stmt.orelse
            and isinstance(stmt.body[-1], (ast.Continue, ast.Break))
            and ast_to_value(stmt.test, first_exprs(scope_bindings), active_constants) is True
        )

    def _run_static_for_iteration(
        self,
        body: list[ast.stmt],
        tree: Optional[ast.AST],
        loop_scope: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
        return_entries: Optional[list[tuple[ast.expr, BindingsMap]]],
        definitely_assigned: set[str],
    ) -> bool:
        for sub_stmt in body:
            if isinstance(sub_stmt, ast.Break):
                return True
            if isinstance(sub_stmt, ast.Continue):
                return False
            if self._is_guarded_loop_jump(sub_stmt, loop_scope, active_constants):
                assert isinstance(sub_stmt, ast.If)
                if len(sub_stmt.body) > 1:
                    definitely_assigned.update(
                        self._scan_block(
                            list(sub_stmt.body[:-1]),
                            tree=tree, scope_bindings=loop_scope, module_bindings=module_bindings,
                            active_constants=active_constants, return_entries=return_entries,
                        )
                    )
                return isinstance(sub_stmt.body[-1], ast.Break)
            definitely_assigned.update(
                self._scan_block(
                    [sub_stmt],
                    tree=tree, scope_bindings=loop_scope, module_bindings=module_bindings,
                    active_constants=active_constants, return_entries=return_entries,
                )
            )
        return False

    def _scan_static_for(
        self,
        stmt: ast.For | ast.AsyncFor,
        tree: Optional[ast.AST],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
        return_entries: Optional[list[tuple[ast.expr, BindingsMap]]],
        definitely_assigned: set[str],
    ) -> bool:
        items = resolve_static_iterable(
            stmt.iter, scope_bindings, module_bindings, active_constants, global_bindings=self._global_module_bindings
        )
        if items is None or not (0 < len(items) <= MAX_STATIC_LOOP_ITERS):
            return False
        loop_scope = clone_bindings(scope_bindings)
        broke_out = False
        for item in items:
            if not bind_loop_target(stmt.target, item, loop_scope):
                return False
            if self._run_static_for_iteration(
                list(stmt.body), tree, loop_scope, module_bindings, active_constants, return_entries, definitely_assigned
            ):
                broke_out = True
                break
        if stmt.orelse and not broke_out:
            definitely_assigned.update(
                self._scan_block(
                    list(stmt.orelse),
                    tree=tree, scope_bindings=loop_scope, module_bindings=module_bindings,
                    active_constants=active_constants, return_entries=return_entries,
                )
            )
        scope_bindings.update(loop_scope)
        return True

    def _scan_branch_blocks(
        self,
        stmt: ast.stmt,
        branch_blocks: list[list[ast.stmt]],
        tree: Optional[ast.AST],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
        return_entries: Optional[list[tuple[ast.expr, BindingsMap]]],
    ) -> set[str]:
        before = clone_bindings(scope_bindings)
        merged_branches: BindingsMap = {}
        branch_assigned_sets: list[set[str]] = []
        for block in branch_blocks:
            branch_scope = clone_bindings(before)
            assigned = self._scan_block(
                block, tree=tree, scope_bindings=branch_scope, module_bindings=module_bindings,
                active_constants=active_constants, return_entries=return_entries,
            )
            branch_assigned_sets.append(assigned)
            merge_bindings(merged_branches, branch_scope)

        definite_overwrite: set[str] = set()
        if (isinstance(stmt, ast.If) and stmt.orelse and len(branch_assigned_sets) == 2) or isinstance(
            stmt, (ast.With, ast.AsyncWith)
        ):
            definite_overwrite = set.intersection(*branch_assigned_sets)
        for name in definite_overwrite:
            if name in merged_branches:
                scope_bindings[name] = list(merged_branches[name])
        remainder = {name: exprs for name, exprs in merged_branches.items() if name not in definite_overwrite}
        merge_bindings(scope_bindings, remainder)
        return definite_overwrite

    def _scan_control_stmt(
        self,
        stmt: ast.stmt,
        tree: Optional[ast.AST],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
        return_entries: Optional[list[tuple[ast.expr, BindingsMap]]],
        definitely_assigned: set[str],
    ) -> bool:
        if self._scan_assign_or_mutation(stmt, scope_bindings, module_bindings, definitely_assigned):
            return True
        if isinstance(stmt, ast.Try) or type(stmt).__name__ == "TryStar":
            definitely_assigned.update(
                self._scan_try(stmt, tree, scope_bindings, module_bindings, active_constants, return_entries)
            )
            return True
        if isinstance(stmt, (ast.For, ast.AsyncFor)) and self._scan_static_for(
            stmt, tree, scope_bindings, module_bindings, active_constants, return_entries, definitely_assigned
        ):
            return True
        branch_blocks = iter_branch_blocks(stmt)
        if branch_blocks:
            definitely_assigned.update(
                self._scan_branch_blocks(
                    stmt, branch_blocks, tree, scope_bindings, module_bindings, active_constants, return_entries
                )
            )
            return True
        return False

    def _scan_block(
        self,
        stmts: list[ast.stmt],
        *,
        tree: Optional[ast.AST],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
        return_entries: Optional[list[tuple[ast.expr, BindingsMap]]] = None,
    ) -> set[str]:
        definitely_assigned: set[str] = set()
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if return_entries is None:
                    self._scan_nested_def(stmt, tree, scope_bindings, module_bindings, active_constants)
                continue
            if return_entries is not None and isinstance(stmt, ast.Return) and stmt.value is not None:
                return_entries.append((stmt.value, clone_bindings(scope_bindings)))
                continue
            if return_entries is None:
                self._inspect_stmt_calls(stmt, tree, scope_bindings, module_bindings, active_constants)
            if isinstance(stmt, (ast.Continue, ast.Break)) or self._is_guarded_loop_jump(
                stmt, scope_bindings, active_constants
            ):
                return set(definitely_assigned)
            self._scan_control_stmt(
                stmt, tree, scope_bindings, module_bindings, active_constants, return_entries, definitely_assigned
            )
        return definitely_assigned

    def _inspect_stmt_calls(
        self,
        stmt: ast.stmt,
        tree: Optional[ast.AST],
        scope_bindings: BindingsMap,
        module_bindings: BindingsMap,
        active_constants: dict[str, Any],
    ) -> None:
        for subnode in iter_direct_expr_calls(stmt):
            func_name = getattr(subnode.func, "attr", None) or getattr(subnode.func, "id", "")
            if func_name not in ("set_my_commands", "setMyCommands"):
                continue
            self.state.has_set_my_commands = True
            commands_node = next(
                (kw.value for kw in subnode.keywords if kw.arg in ("commands", "custom_commands")),
                subnode.args[0] if subnode.args else None,
            )
            if commands_node is None:
                self.state.ambiguous_menu_commands = True
                continue
            self.parse_commands_list(
                commands_node,
                tree,
                active_constants=active_constants,
                scope_bindings=clone_bindings(scope_bindings),
                module_bindings=clone_bindings(module_bindings),
            )

    def parse_commands_list(
        self,
        node: ast.AST,
        tree: Optional[ast.AST] = None,
        visited_names: Optional[set[str]] = None,
        active_constants: Optional[dict[str, Any]] = None,
        scope_bindings: Optional[BindingsMap] = None,
        module_bindings: Optional[BindingsMap] = None,
        definite: bool = True,
        visited_helpers: Optional[set[str]] = None,
    ) -> None:
        """Разбирает списки, конкатенации, словари, генераторы и хелперы `BotCommand`."""
        self._list_parser.parse_commands_list(
            node,
            tree,
            visited_names=visited_names,
            active_constants=active_constants,
            scope_bindings=scope_bindings,
            module_bindings=module_bindings,
            definite=definite,
            visited_helpers=visited_helpers,
            current_filepath=self._current_filepath,
        )
