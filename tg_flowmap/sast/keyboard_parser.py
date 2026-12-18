from __future__ import annotations

import ast
from collections.abc import MutableMapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.builder_utils import (
    BuilderAdjust,
    build_keyboard_from_builder,
    collect_stmt_builder_ops,
    iter_scope_nodes,
)
from tg_flowmap.sast.button_parser import (
    deduplicate_rows,
    is_button_constructor_call,
    parse_button_element,
)
from tg_flowmap.sast.keyboard_expr_parser import (
    collect_function_body_state,
    parse_button_elements_from_node,
    parse_single_keyboard_expr,
    resolve_as_markup_kb,
)
from tg_flowmap.sast.keyboard_helpers import (
    RegisteredHelper,
    is_button_helper_function,
    is_row_helper_function,
    lookup_registered_helper,
    resolve_button_helper_call,
    resolve_scalar_helper_call,
)
from tg_flowmap.sast.keyboard_specializer import (
    collect_file_callbacks,
    collect_param_defaults,
    lookup_keyboard,
    resolve_keyboard_aliases,
    specialize_keyboard_call,
)
from tg_flowmap.sast.parse_state import (
    AstParseState,
    get_button_helper_for_file,
    get_callback_fields_for_file,
    get_callback_prefixes_for_file,
    get_constants_for_file,
    get_row_helper_for_file,
)

if TYPE_CHECKING:
    from tg_flowmap.sast.keyboard_store import KeyboardStore

_KEYBOARD_VAR_HINTS = ("markup", "keyboard", "buttons", "menu", "kb")


def _is_keyboard_var_name(name: str) -> bool:
    name_lower = name.lower()
    return any(hint in name_lower for hint in _KEYBOARD_VAR_HINTS)


def _register_scoped_helper(
    filepath: Path,
    name: str,
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    module_helpers: MutableMapping[str, dict[str, RegisteredHelper]],
    source_modules: MutableMapping[str, set[str]],
    global_helpers: MutableMapping[str, RegisteredHelper],
    class_name: str | None = None,
) -> None:
    file_str = str(filepath)
    mod_helpers = module_helpers.setdefault(file_str, {})
    entry: RegisteredHelper = (func_node, filepath)
    mod_helpers[name] = entry
    keys = [name]
    if class_name:
        qualified = f"{class_name}.{name}"
        mod_helpers[qualified] = entry
        keys.insert(0, qualified)
    for key in keys:
        owners = source_modules.setdefault(key, set())
        owners.add(file_str)
        if len(owners) > 1:
            global_helpers.pop(key, None)
        else:
            global_helpers[key] = entry


def _merge_branch_keyboards(
    branch_kbs: list[Keyboard],
    kb_name: str,
    filepath: Path,
    fallback_lineno: int,
) -> Keyboard:
    if len(branch_kbs) == 1:
        return branch_kbs[0]
    merged_rows = [row for b_kb in branch_kbs for row in b_kb.rows]
    primary = branch_kbs[0]
    return Keyboard(
        name=kb_name,
        rows=deduplicate_rows(merged_rows),
        keyboard_type=primary.keyboard_type,
        source_file=primary.source_file or str(filepath),
        line_number=primary.line_number or fallback_lineno,
    )


class KeyboardParser:
    """Extracts, resolves, and specializes Telegram keyboards from AST."""

    def __init__(self, state: AstParseState, keyboards: KeyboardStore) -> None:
        self.state = state
        self.keyboards = keyboards
        self._keyboard_fn_defs: dict[
            tuple[str, str], tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path, str | None]
        ] = {}

    def clear_caches(self) -> None:
        """Clears cached keyboard function AST definitions between parser runs."""
        self._keyboard_fn_defs.clear()

    def _register_keyboard(
        self,
        filepath: Path,
        name: str,
        kb: Keyboard,
        class_name: str | None = None,
    ) -> None:
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        file_dict = self.state.module_keyboards.setdefault(file_str, {})
        file_dict[name] = kb
        if class_name:
            qualified = f"{class_name}.{name}"
            file_dict[qualified] = kb
            self.keyboards.set_direct(qualified, kb)
        self.state.keyboard_source_modules.setdefault(name, set()).add(file_str)
        if not self.keyboards.has_direct(name):
            self.keyboards.set_direct(name, kb)

    def _extract_assign_keyboard(
        self,
        stmt: ast.AST,
        filepath: Path,
        class_name: str | None = None,
    ) -> None:
        lineno = getattr(stmt, "lineno", 0)
        targets: Sequence[ast.AST] = ()
        value: ast.AST | None = None
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            targets, value = ([stmt.target] if stmt.value is not None else ()), stmt.value
        if value is None:
            return
        for target in targets:
            if isinstance(target, ast.Name) and _is_keyboard_var_name(target.id):
                kb = self.parse_keyboard_expr(value, target.id, filepath, lineno, {})
                if kb and kb.rows:
                    self._register_keyboard(filepath, target.id, kb, class_name=class_name)

    def _lookup_row_helper(self, call_node: ast.Call, filepath: Path | None) -> RegisteredHelper | None:
        return lookup_registered_helper(
            self.state, call_node, filepath, get_row_helper_for_file, self.state.module_row_helpers
        )

    def _lookup_button_helper(self, call_node: ast.Call, filepath: Path | None) -> RegisteredHelper | None:
        return lookup_registered_helper(
            self.state, call_node, filepath, get_button_helper_for_file, self.state.module_button_helpers
        )

    def extract_button_helpers(self, tree: ast.AST, filepath: Path) -> None:
        """Collects single-button and row helper functions returning Telegram buttons."""
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(str(filepath))
        self.state.module_button_helpers.setdefault(str(filepath), {})
        self.state.module_row_helpers.setdefault(str(filepath), {})

        def _classify(fn: ast.FunctionDef | ast.AsyncFunctionDef, cls_name: str | None = None) -> None:
            if is_button_helper_function(fn):
                _register_scoped_helper(
                    filepath, fn.name, fn,
                    self.state.module_button_helpers, self.state.button_helper_source_modules,
                    self.state.global_button_helpers, class_name=cls_name,
                )
            elif is_row_helper_function(fn):
                _register_scoped_helper(
                    filepath, fn.name, fn,
                    self.state.module_row_helpers, self.state.row_helper_source_modules,
                    self.state.global_row_helpers, class_name=cls_name,
                )

        for node in getattr(tree, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _classify(node)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _classify(item, cls_name=node.name)

    def _extract_fn_keyboard(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
        class_name: str | None = None,
    ) -> None:
        kb = self._parse_keyboard_function(func_node, filepath, class_name=class_name)
        if not (kb and kb.rows):
            return
        self._register_keyboard(filepath, func_node.name, kb, class_name=class_name)
        key = (str(filepath), f"{class_name}.{func_node.name}" if class_name else func_node.name)
        self._keyboard_fn_defs[key] = (func_node, filepath, class_name)
        self._keyboard_fn_defs.setdefault((str(filepath), func_node.name), (func_node, filepath, class_name))

    def extract_keyboards(self, tree: ast.AST, filepath: Path) -> None:
        """Finds functions, class methods, or module assignments constructing Telegram keyboards."""
        self.state.current_filepath = filepath
        file_str = str(filepath)
        self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
        self.state.module_keyboards.setdefault(file_str, {})
        active_constants = get_constants_for_file(self.state, filepath)

        mod_local_vars: dict[str, list[ast.AST]] = {}
        mod_list_mutations: dict[str, list[ast.AST]] = {}
        mod_builders: dict[str, list[Button]] = {}
        mod_builder_types: dict[str, str] = {}
        mod_builder_adjust: dict[str, BuilderAdjust] = {}

        for node in getattr(tree, "body", []):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._extract_fn_keyboard(node, filepath)
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self._extract_fn_keyboard(item, filepath, class_name=node.name)
                    else:
                        self._extract_assign_keyboard(item, filepath, class_name=node.name)
            else:
                collect_stmt_builder_ops(
                    node, builders=mod_builders, builder_types=mod_builder_types, builder_adjust=mod_builder_adjust,
                    parse_button_fn=self.parse_button_element, local_vars=mod_local_vars,
                    active_constants=active_constants, list_mutations=mod_list_mutations,
                    evaluate_assigned=False, parse_buttons_fn=self.parse_button_elements,
                )
                self._extract_assign_keyboard(node, filepath)

        for b_name, b_btns in mod_builders.items():
            if not b_btns or b_name.startswith("__"):
                continue
            built_kb = build_keyboard_from_builder(
                b_name=b_name, builders=mod_builders, builder_adjust=mod_builder_adjust,
                builder_types=mod_builder_types, kb_name=b_name, filepath=filepath,
                lineno=getattr(mod_local_vars.get(b_name, [None])[0], "lineno", 0) or 0,
            )
            if built_kb and built_kb.rows:
                self._register_keyboard(filepath, b_name, built_kb)

    def _resolve_return_expr_kb(
        self,
        ret_expr: ast.AST,
        kb_name: str,
        filepath: Path,
        lineno: int,
        local_vars: dict[str, list[ast.AST]],
        active_constants: dict[str, Any],
        list_mutations: dict[str, list[ast.AST]],
        builders: dict[str, list[Button]],
        builder_types: dict[str, str],
        builder_adjust: dict[str, BuilderAdjust],
        seen_builder_returns: set[str],
    ) -> Keyboard | None:
        if isinstance(ret_expr, ast.Constant) and ret_expr.value is None:
            return None
        if isinstance(ret_expr, ast.Call):
            delegated = getattr(ret_expr.func, "attr", None) or getattr(ret_expr.func, "id", None)
            if delegated and delegated not in (kb_name, "as_markup"):
                self.state.module_keyboard_aliases.setdefault(str(filepath), {})[kb_name] = delegated
                self.state.keyboard_aliases.setdefault(kb_name, delegated)

        handled, markup_kb = resolve_as_markup_kb(
            ret_expr, kb_name, filepath, lineno, local_vars, active_constants,
            builders, builder_types, builder_adjust, seen_builder_returns,
            self.parse_button_element, self.parse_button_elements,
        )
        if handled:
            return markup_kb

        if isinstance(ret_expr, ast.Name) and ret_expr.id in builders and builders[ret_expr.id]:
            if ret_expr.id in seen_builder_returns:
                return None
            built_kb = build_keyboard_from_builder(
                b_name=ret_expr.id, builders=builders, builder_adjust=builder_adjust,
                builder_types=builder_types, kb_name=kb_name, filepath=filepath, lineno=lineno,
            )
            if built_kb and built_kb.rows:
                seen_builder_returns.add(ret_expr.id)
                return built_kb

        kb = self.parse_keyboard_expr(ret_expr, kb_name, filepath, lineno, local_vars, list_mutations)
        return kb if (kb and kb.rows) else None

    def _parse_keyboard_function(
        self,
        func_node: ast.FunctionDef | ast.AsyncFunctionDef,
        filepath: Path,
        class_name: str | None = None,
        initial_locals: dict[str, list[ast.AST]] | None = None,
        kb_name_override: str | None = None,
    ) -> Keyboard | None:
        self.state.current_filepath = filepath
        active_constants = get_constants_for_file(self.state, filepath)
        kb_name = kb_name_override or func_node.name
        local_vars: dict[str, list[ast.AST]] = {}
        collect_param_defaults(
            self.state, func_node, active_constants, local_vars, filepath=filepath, class_name=class_name
        )
        if initial_locals:
            local_vars.update({k: list(v) for k, v in initial_locals.items()})
        list_mutations, builders, builder_types, builder_adjust = collect_function_body_state(
            func_node, active_constants, local_vars, self.parse_button_element, self.parse_button_elements
        )

        branch_kbs: list[Keyboard] = []
        seen_builder_returns: set[str] = set()
        for stmt in iter_scope_nodes(func_node):
            if not (isinstance(stmt, ast.Return) and stmt.value):
                continue
            return_exprs = [stmt.value.body, stmt.value.orelse] if isinstance(stmt.value, ast.IfExp) else [stmt.value]
            for ret_expr in return_exprs:
                kb = self._resolve_return_expr_kb(
                    ret_expr, kb_name, filepath, stmt.lineno, local_vars, active_constants,
                    list_mutations, builders, builder_types, builder_adjust, seen_builder_returns,
                )
                if kb is not None:
                    branch_kbs.append(kb)

        if branch_kbs:
            return _merge_branch_keyboards(branch_kbs, kb_name, filepath, func_node.lineno)
        for b_name in builders:
            fallback_kb = build_keyboard_from_builder(
                b_name=b_name, builders=builders, builder_adjust=builder_adjust,
                builder_types=builder_types, kb_name=kb_name, filepath=filepath, lineno=func_node.lineno,
            )
            if fallback_kb:
                return fallback_kb
        return None

    def parse_keyboard_expr(
        self,
        expr_node: ast.AST,
        name: str,
        filepath: Path,
        lineno: int,
        local_vars: dict[str, list[ast.AST]],
        list_mutations: dict[str, list[ast.AST]] | None = None,
    ) -> Keyboard | None:
        """Parses a keyboard expression from AST (dict, list, or markup constructor call)."""
        muts = list_mutations or {}
        candidate_exprs = (
            local_vars[expr_node.id]
            if isinstance(expr_node, ast.Name) and expr_node.id in local_vars
            else [expr_node]
        )
        for expr in candidate_exprs:
            kb = parse_single_keyboard_expr(
                self.state, expr, name, filepath, lineno, local_vars, muts,
                self.parse_button_element, self.parse_button_elements,
            )
            if kb:
                return kb
        return None

    def parse_button_elements(
        self,
        elt_node: ast.AST,
        local_vars: dict[str, Any] | None = None,
        *,
        allow_row_helper: bool = True,
    ) -> list[Button]:
        """Parses an AST node into one or more `Button`s (row helpers, button helpers, multi-branch `cb`)."""
        return parse_button_elements_from_node(
            self.state,
            elt_node,
            local_vars,
            allow_row_helper=allow_row_helper,
            parse_button_fn=self.parse_button_element,
            parse_buttons_fn=self.parse_button_elements,
        )

    def _resolve_scalar_helper_call(
        self,
        call_node: ast.Call,
        caller_locals: dict[str, Any] | None = None,
    ) -> str | None:
        return resolve_scalar_helper_call(self.state, call_node, caller_locals)

    def parse_button_element(
        self,
        elt_node: ast.AST,
        local_vars: dict[str, Any] | None = None,
    ) -> Button | None:
        """Parses a button AST node using current file framework hints and constants."""
        target = self.state.current_filepath
        framework = self.state.file_frameworks.get(str(target), "") if target is not None else ""
        if isinstance(elt_node, ast.Call) and not is_button_constructor_call(elt_node):
            found = self._lookup_button_helper(elt_node, target)
            if found is not None:
                resolved = resolve_button_helper_call(self.state, elt_node, found, local_vars, target)
                if resolved is not None:
                    return resolved
        return parse_button_element(
            elt_node=elt_node,
            local_vars=local_vars,
            active_constants=get_constants_for_file(self.state),
            custom_emoji_ids=self.state.custom_emoji_ids,
            framework=framework,
            callback_prefixes=get_callback_prefixes_for_file(self.state, target),
            callback_fields=get_callback_fields_for_file(self.state, target),
            scalar_helper_resolver=self._resolve_scalar_helper_call,
        )

    def get_keyboard(self, kb_ref: str, filepath: Path | None = None) -> Keyboard | None:
        """Resolves a keyboard by reference name, respecting imports, file/module scope, and ambiguity."""
        return lookup_keyboard(self.state, self.keyboards, kb_ref, filepath)

    def resolve_keyboard_aliases(self) -> None:
        """Resolves transitive keyboard alias chains (kb_a -> kb_b -> kb_c) to a fixed point."""
        resolve_keyboard_aliases(self.state, self.keyboards)

    def specialize_keyboard_call(
        self,
        call_node: ast.Call,
        kb_name: str,
        local_body_vars: dict[str, Any],
        filepath: Path | None = None,
    ) -> str:
        """Clones a parameterized keyboard when called with custom callback_data prefix strings."""
        return specialize_keyboard_call(
            self.state,
            self.keyboards,
            self._keyboard_fn_defs,
            call_node,
            kb_name,
            local_body_vars,
            filepath,
            get_keyboard_fn=self.get_keyboard,
            parse_kb_function_fn=self._parse_keyboard_function,
        )

    def collect_file_callbacks(self, tree: ast.AST, filepath: Path) -> None:
        """Records static/dynamic callback values from button calls anywhere in `tree`."""
        collect_file_callbacks(
            self.state,
            tree,
            filepath,
            parse_button_fn=self.parse_button_element,
            parse_buttons_fn=self.parse_button_elements,
        )
