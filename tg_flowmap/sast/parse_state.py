from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from tg_flowmap.core.models import Keyboard, MessageNode


@dataclass
class AstParseState:
    """Mutable traversal state collected across an `AstParser` run."""

    module_keyboards: Dict[str, Dict[str, Keyboard]] = field(default_factory=dict)
    stem_to_files: Dict[str, Set[str]] = field(default_factory=dict)
    keyboard_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    keyboard_param_defaults: Dict[str, List[Tuple[str, Optional[str]]]] = field(default_factory=dict)
    module_param_defaults: Dict[str, Dict[str, List[Tuple[str, Optional[str]]]]] = field(default_factory=dict)
    nodes: Dict[str, MessageNode] = field(default_factory=dict)
    keyboard_aliases: Dict[str, str] = field(default_factory=dict)
    module_keyboard_aliases: Dict[str, Dict[str, str]] = field(default_factory=dict)
    screen_aliases: Dict[str, str] = field(default_factory=dict)
    hub_return_nodes: Set[str] = field(default_factory=set)
    global_constants: Dict[str, Any] = field(default_factory=dict)
    module_constants: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    constant_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    global_callback_prefixes: Dict[str, str] = field(default_factory=dict)
    module_callback_prefixes: Dict[str, Dict[str, str]] = field(default_factory=dict)
    prefix_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    global_callback_fields: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    module_callback_fields: Dict[str, Dict[str, Tuple[str, ...]]] = field(default_factory=dict)
    fields_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    global_button_helpers: Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]] = field(default_factory=dict)
    module_button_helpers: Dict[str, Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]] = field(
        default_factory=dict
    )
    button_helper_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    global_row_helpers: Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]] = field(default_factory=dict)
    module_row_helpers: Dict[str, Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]] = field(
        default_factory=dict
    )
    row_helper_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    discovered_callbacks: Set[Tuple[str, bool]] = field(default_factory=set)
    global_command_helpers: Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]] = field(default_factory=dict)
    module_command_helpers: Dict[str, Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]] = field(
        default_factory=dict
    )
    command_helper_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    module_functions: Dict[str, Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]] = field(
        default_factory=dict
    )
    global_functions: Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]] = field(default_factory=dict)
    module_class_methods: Dict[str, Dict[tuple[str, str], Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]] = field(default_factory=dict)
    function_source_modules: Dict[str, Set[str]] = field(default_factory=dict)
    file_imports: Dict[str, Dict[str, str]] = field(default_factory=dict)
    module_cli_receivers: Dict[str, Set[str]] = field(default_factory=dict)
    parsed_registration_sites: Set[Tuple[Path, int, int]] = field(default_factory=set)
    debug_commands: Set[str] = field(default_factory=set)
    unparsed_registrations: List[Tuple[Path, int, str]] = field(default_factory=list)
    bootstrap_constant_keys: Set[str] = field(default_factory=set)
    current_filepath: Optional[Path] = None
    custom_emoji_ids: Set[str] = field(default_factory=set)
    definite_menu_commands: Set[str] = field(default_factory=set)
    registered_menu_commands: Set[str] = field(default_factory=set)
    has_set_my_commands: bool = False
    ambiguous_menu_commands: bool = False
    skipped_directories: List[Tuple[Path, str]] = field(default_factory=list)
    skipped_files: List[Tuple[Path, str]] = field(default_factory=list)
    parsed_files: Set[Path] = field(default_factory=set)
    file_frameworks: Dict[str, str] = field(default_factory=dict)


def get_constants_for_file(state: AstParseState, filepath: Optional[Path] = None) -> Dict[str, Any]:
    """Returns constant dictionary scoped to the given file, falling back to unambiguous constants."""
    target = filepath or state.current_filepath
    res = dict(state.global_constants)
    if target is not None:
        file_str = str(target)
        mod_consts = state.module_constants.get(file_str)
        if mod_consts is None:
            stem_owners = state.stem_to_files.get(target.stem, set())
            if len(stem_owners) == 1:
                mod_consts = state.module_constants.get(next(iter(stem_owners)))
        if mod_consts:
            for k, v in mod_consts.items():
                if k in state.bootstrap_constant_keys and v is None:
                    continue
                res[k] = v
    return res


def get_callback_prefixes_for_file(state: AstParseState, filepath: Optional[Path] = None) -> Dict[str, str]:
    """Returns CallbackData class -> prefix mapping scoped to the given file plus unambiguous globals."""
    target = filepath or state.current_filepath
    res = dict(state.global_callback_prefixes)
    if target is not None:
        file_str = str(target)
        mod_prefixes = state.module_callback_prefixes.get(file_str)
        if mod_prefixes is None:
            stem_owners = state.stem_to_files.get(target.stem, set())
            if len(stem_owners) == 1:
                mod_prefixes = state.module_callback_prefixes.get(next(iter(stem_owners)))
        if mod_prefixes:
            res.update(mod_prefixes)
    return res


def get_callback_fields_for_file(state: AstParseState, filepath: Optional[Path] = None) -> Dict[str, Tuple[str, ...]]:
    """Returns CallbackData class -> field names mapping scoped to the given file plus unambiguous globals."""
    target = filepath or state.current_filepath
    res = dict(state.global_callback_fields)
    if target is not None:
        file_str = str(target)
        mod_fields = state.module_callback_fields.get(file_str)
        if mod_fields is None:
            stem_owners = state.stem_to_files.get(target.stem, set())
            if len(stem_owners) == 1:
                mod_fields = state.module_callback_fields.get(next(iter(stem_owners)))
        if mod_fields:
            res.update(mod_fields)
    return res


def _get_scoped_fn_helper(
    state: AstParseState,
    module_map: Dict[str, Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]],
    global_map: Dict[str, Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]],
    name: str,
    filepath: Optional[Path] = None,
) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    target = filepath or state.current_filepath
    if target is not None:
        file_str = str(target)
        imports = state.file_imports.get(file_str, {})
        if "." not in name and name in imports and "." in imports[name]:
            mod_part, sym_name = imports[name].rsplit(".", 1)
            for mod_file in find_module_files(state, mod_part):
                hit = module_map.get(mod_file, {}).get(sym_name)
                if hit is not None:
                    return hit
        mod_helpers = module_map.get(file_str)
        if mod_helpers is None:
            stem_owners = state.stem_to_files.get(target.stem, set())
            if len(stem_owners) == 1:
                mod_helpers = module_map.get(next(iter(stem_owners)))
        if mod_helpers and name in mod_helpers:
            return mod_helpers[name]
    return global_map.get(name)


def get_button_helper_for_file(
    state: AstParseState,
    name: str,
    filepath: Optional[Path] = None,
) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    """Returns a registered button helper `(fn_node, owner_path)` visible from `filepath`."""
    return _get_scoped_fn_helper(
        state, state.module_button_helpers, state.global_button_helpers, name, filepath
    )


def get_row_helper_for_file(
    state: AstParseState,
    name: str,
    filepath: Optional[Path] = None,
) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    """Returns a registered row/button-list helper `(fn_node, owner_path)` visible from `filepath`."""
    return _get_scoped_fn_helper(
        state, state.module_row_helpers, state.global_row_helpers, name, filepath
    )


def get_command_helper_for_file(
    state: AstParseState,
    name: str,
    filepath: Optional[Path] = None,
) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    """Returns a registered command helper `(fn_node, owner_path)` visible from `filepath`."""
    return _get_scoped_fn_helper(
        state, state.module_command_helpers, state.global_command_helpers, name, filepath
    )


def find_module_files(state: AstParseState, module_dotted: str) -> List[str]:
    parts = [p for p in module_dotted.split(".") if p]
    if not parts:
        return []
    stem = parts[-1]
    candidates = sorted(state.stem_to_files.get(stem, set()))
    if not candidates:
        return []
    if len(parts) > 1:
        suffix_parts = parts[:-1]
        filtered = [
            f for f in candidates
            if Path(f).parts[-(len(parts)):-1] == tuple(suffix_parts)
        ]
        if filtered:
            return filtered
    return candidates


def _resolve_named_handler(
    state: AstParseState,
    fn_name: str,
    file_str: str,
    imports: dict[str, str],
) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    local_fn = state.module_functions.get(file_str, {}).get(fn_name)
    if local_fn is not None:
        return local_fn
    imported = imports.get(fn_name)
    if imported and "." in imported:
        mod_part, sym_name = imported.rsplit(".", 1)
        for mod_file in find_module_files(state, mod_part):
            if (hit := state.module_functions.get(mod_file, {}).get(sym_name)) is not None:
                return hit
        if sym_name in state.global_functions:
            return state.global_functions[sym_name]
    return state.global_functions.get(fn_name)


def _resolve_self_cls_method(
    state: AstParseState,
    file_str: str,
    attr: str,
    owner_class: Optional[str],
) -> tuple[bool, Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]]:
    cls_methods = state.module_class_methods.get(file_str, {})
    if owner_class:
        return True, cls_methods.get((owner_class, attr))
    attr_hits = [fn_pair for (_cls_n, m_name), fn_pair in cls_methods.items() if m_name == attr]
    if len(attr_hits) == 1:
        return True, attr_hits[0]
    if len(attr_hits) > 1:
        return True, None
    if (local_fn := state.module_functions.get(file_str, {}).get(attr)) is not None:
        return True, local_fn
    return False, None


def _resolve_attribute_handler(
    state: AstParseState,
    handler_expr: ast.Attribute,
    file_str: str,
    imports: dict[str, str],
    owner_class: Optional[str],
) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    attr = handler_expr.attr
    if isinstance(handler_expr.value, ast.Name):
        recv = handler_expr.value.id
        if recv in ("self", "cls"):
            handled, hit = _resolve_self_cls_method(state, file_str, attr, owner_class)
            if handled:
                return hit
        if imported_mod := imports.get(recv):
            for mod_file in find_module_files(state, imported_mod):
                if (hit := state.module_functions.get(mod_file, {}).get(attr)) is not None:
                    return hit
    else:
        chain: list[str] = []
        cur: ast.AST = handler_expr.value
        while isinstance(cur, ast.Attribute):
            chain.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            mod_dotted = ".".join(reversed([*chain, cur.id]))
            for mod_file in find_module_files(state, mod_dotted):
                if (hit := state.module_functions.get(mod_file, {}).get(attr)) is not None:
                    return hit
    return state.global_functions.get(attr)


def resolve_handler_function(
    state: AstParseState,
    handler_expr: ast.AST,
    filepath: Path,
    owner_class: Optional[str] = None,
) -> Optional[Tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    """Resolves a handler reference expression (`fn`, `alias`, `mod.fn`) to `(FunctionDef, owner_path)`."""
    file_str = str(filepath)
    imports = state.file_imports.get(file_str, {})
    if isinstance(handler_expr, ast.Name):
        return _resolve_named_handler(state, handler_expr.id, file_str, imports)
    if isinstance(handler_expr, ast.Attribute):
        return _resolve_attribute_handler(state, handler_expr, file_str, imports, owner_class)
    return None


_find_module_files = find_module_files
