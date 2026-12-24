from __future__ import annotations

import ast
import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from tg_flowmap.core.models import Button, Keyboard
from tg_flowmap.sast.builder_utils import collect_stmt_builder_ops, iter_scope_nodes
from tg_flowmap.sast.button_parser import is_button_constructor_call
from tg_flowmap.sast.evaluator import ast_to_value
from tg_flowmap.sast.keyboard_helpers import is_button_dict_expr
from tg_flowmap.sast.parse_state import (
    AstParseState,
    find_module_files,
    get_constants_for_file,
)

if TYPE_CHECKING:
    from tg_flowmap.sast.keyboard_store import KeyboardStore

_REPARSE_PARAM_HINTS = ("prefix", "cb_prefix", "callback_prefix", "callback_data", "cb", "action")


def lookup_in_kb_dict(
    kb_dict: dict[str, Keyboard] | None,
    kb_ref: str,
    aliases: dict[str, str] | None = None,
) -> Keyboard | None:
    if not kb_dict:
        return None
    alias_name = aliases.get(kb_ref, "") if aliases else ""
    return (
        kb_dict.get(kb_ref)
        or (kb_dict.get(alias_name) if alias_name else None)
        or kb_dict.get(kb_ref.split(".")[-1])
        or kb_dict.get(kb_ref.lstrip("_"))
    )


def _lookup_in_files(
    state: AstParseState,
    file_strs: Sequence[str],
    kb_name: str,
) -> tuple[Keyboard | None, bool]:
    hits: list[Keyboard] = []
    for fstr in dict.fromkeys(file_strs):
        kb = lookup_in_kb_dict(
            state.module_keyboards.get(fstr),
            kb_name,
            state.module_keyboard_aliases.get(fstr),
        )
        if kb is not None:
            hits.append(kb)
    if len(hits) == 1:
        return hits[0], False
    return None, len(hits) > 1


def _lookup_imported_qualified(
    state: AstParseState,
    parts: list[str],
    imports: dict[str, str],
) -> tuple[Keyboard | None, bool]:
    head = parts[0]
    if head not in imports:
        return None, False
    imported_base = imports[head]
    for split_idx in range(len(parts) - 1, 0, -1):
        mod_dotted = f"{imported_base}.{'.'.join(parts[1:split_idx])}" if split_idx > 1 else imported_base
        attr_part = ".".join(parts[split_idx:])
        kb, amb = _lookup_in_files(state, find_module_files(state, mod_dotted), attr_part)
        if kb is not None or amb:
            return kb, amb
        if split_idx == 1 and "." in imported_base:
            parent_mod, sym_name = imported_base.rsplit(".", 1)
            kb, amb = _lookup_in_files(state, find_module_files(state, parent_mod), f"{sym_name}.{attr_part}")
            if kb is not None or amb:
                return kb, amb
    return None, False


def _lookup_qualified_ref(
    state: AstParseState,
    kb_ref: str,
    imports: dict[str, str],
) -> tuple[Keyboard | None, bool]:
    parts = kb_ref.split(".")
    for split_idx in range(len(parts) - 1, 1, -1):
        prefix_parts = tuple(parts[:split_idx])
        attr_part = ".".join(parts[split_idx:])
        matched_files = [
            fk for fk in state.module_keyboards if Path(fk).with_suffix("").parts[-len(prefix_parts):] == prefix_parts
        ]
        kb, amb = _lookup_in_files(state, matched_files, attr_part)
        if kb is not None or amb:
            return kb, amb

    if imports:
        kb, amb = _lookup_imported_qualified(state, parts, imports)
        if kb is not None or amb:
            return kb, amb

    mod_part, name_part = kb_ref.split(".", 1)
    stem_owners = sorted(state.stem_to_files.get(mod_part, set()))
    return _lookup_in_files(state, stem_owners, name_part)


def _lookup_local_ref(
    state: AstParseState,
    kb_ref: str,
    target: Path,
    imports: dict[str, str],
) -> tuple[Keyboard | None, bool]:
    file_str = str(target)
    file_aliases = state.module_keyboard_aliases.get(file_str, state.keyboard_aliases)
    kb = lookup_in_kb_dict(state.module_keyboards.get(file_str), kb_ref, file_aliases)
    if kb is not None:
        return kb, False
    if "." not in kb_ref and kb_ref in imports and "." in imports[kb_ref]:
        mod_part, sym_name = imports[kb_ref].rsplit(".", 1)
        kb, amb = _lookup_in_files(state, find_module_files(state, mod_part), sym_name)
        if kb is not None or amb:
            return kb, amb
    stem_owners = sorted(state.stem_to_files.get(target.stem, set()))
    return _lookup_in_files(state, stem_owners, kb_ref)


def lookup_keyboard(
    state: AstParseState,
    keyboards: KeyboardStore,
    kb_ref: str,
    filepath: Path | None = None,
) -> Keyboard | None:
    """Resolves a keyboard by reference name, respecting imports, file/module scope, and ambiguity."""
    if not kb_ref:
        return None
    target = filepath or state.current_filepath
    imports = state.file_imports.get(str(target), {}) if target is not None else {}
    is_ambiguous = False

    if "." in kb_ref:
        kb, is_ambiguous = _lookup_qualified_ref(state, kb_ref, imports)
        if kb is not None:
            return kb
    if target is not None and not is_ambiguous:
        kb, is_ambiguous = _lookup_local_ref(state, kb_ref, target, imports)
        if kb is not None:
            return kb

    if is_ambiguous and not keyboards.has_direct(kb_ref):
        return None
    base_name = kb_ref.split(".")[-1]
    is_multi_owner = len(state.keyboard_source_modules.get(kb_ref, set())) > 1 or (
        not keyboards.has_direct(kb_ref) and len(state.keyboard_source_modules.get(base_name, set())) > 1
    )
    if is_multi_owner and (target is not None or is_ambiguous):
        return None
    return (
        keyboards.get_direct(kb_ref)
        or keyboards.get_direct(state.keyboard_aliases.get(kb_ref, ""))
        or keyboards.get_direct(base_name)
        or keyboards.get_direct(kb_ref.lstrip("_"))
    )


def collect_param_defaults(
    state: AstParseState,
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    active_constants: dict[str, Any],
    local_vars: dict[str, list[ast.AST]],
    filepath: Path | None = None,
    class_name: str | None = None,
) -> None:
    fn_args = getattr(func_node, "args", None)
    if not fn_args:
        return
    pos_args = [a.arg for a in getattr(fn_args, "args", [])]
    defaults = list(getattr(fn_args, "defaults", []))
    default_offset = len(pos_args) - len(defaults)
    param_info: list[tuple[str, str | None]] = []

    def _default_str(arg_name: str, def_node: ast.AST | None) -> str | None:
        if def_node is None:
            return None
        local_vars.setdefault(arg_name, []).append(def_node)
        val = ast_to_value(def_node, {}, active_constants)
        return val if isinstance(val, str) and val else None

    for idx, arg_name in enumerate(pos_args):
        def_node = defaults[idx - default_offset] if idx >= default_offset else None
        def_str = _default_str(arg_name, def_node)
        if arg_name not in ("self", "cls"):
            param_info.append((arg_name, def_str))
    for kw_arg, kw_def in zip(getattr(fn_args, "kwonlyargs", []), getattr(fn_args, "kw_defaults", []), strict=True):
        param_info.append((kw_arg.arg, _default_str(kw_arg.arg, kw_def)))

    if not param_info:
        return
    qualified_key = f"{class_name}.{func_node.name}" if class_name else func_node.name
    if filepath is not None:
        mod_defaults = state.module_param_defaults.setdefault(str(filepath), {})
        mod_defaults[qualified_key] = param_info
        if qualified_key == func_node.name or func_node.name not in mod_defaults:
            mod_defaults[func_node.name] = param_info
    state.keyboard_param_defaults.setdefault(qualified_key, param_info)
    state.keyboard_param_defaults.setdefault(func_node.name, param_info)


def resolve_keyboard_aliases(state: AstParseState, keyboards: KeyboardStore) -> None:
    """Resolves transitive keyboard alias chains (kb_a -> kb_b -> kb_c) to a fixed point."""
    for file_str, mod_aliases in state.module_keyboard_aliases.items():
        mod_dict = state.module_keyboards.setdefault(file_str, {})
        changed = True
        while changed:
            changed = False
            for alias, target in mod_aliases.items():
                if target in mod_dict and alias not in mod_dict:
                    mod_dict[alias] = mod_dict[target]
                    changed = True
    changed = True
    while changed:
        changed = False
        for alias, target in state.keyboard_aliases.items():
            if target in keyboards and alias not in keyboards:
                keyboards[alias] = keyboards[target]
                changed = True


def _find_param_info(
    state: AstParseState,
    kb_name: str,
    base_kb_name: str,
    target_file: Path | None,
) -> list[tuple[str, str | None]] | None:
    if target_file is not None:
        mod_defaults = state.module_param_defaults.get(str(target_file), {})
        found = mod_defaults.get(kb_name) or mod_defaults.get(base_kb_name)
        if found:
            return found
    return state.keyboard_param_defaults.get(kb_name) or state.keyboard_param_defaults.get(base_kb_name)


def _record_param_arg(
    param_name: str,
    def_str: str | None,
    arg_expr: ast.AST,
    local_body_vars: dict[str, Any],
    active_constants: dict[str, Any],
    substitutions: dict[str, str],
    param_substitutions: dict[str, str],
    reparse_locals: dict[str, list[ast.AST]],
    reparse_suffix_parts: dict[str, str],
) -> None:
    passed = ast_to_value(arg_expr, local_body_vars, active_constants)
    if not (isinstance(passed, str) and passed) or passed.startswith("$"):
        return
    if param_name.lower() in _REPARSE_PARAM_HINTS:
        reparse_locals[param_name] = [ast.Constant(value=passed)]
        reparse_suffix_parts[param_name] = passed
    if def_str and passed != def_str:
        substitutions[def_str] = passed
        param_substitutions[param_name] = passed


def _store_specialized_kb(
    state: AstParseState,
    keyboards: KeyboardStore,
    target_file: Path | None,
    spec_name: str,
    spec_kb: Keyboard,
) -> str:
    if target_file is None or spec_name not in keyboards:
        keyboards[spec_name] = spec_kb
    if target_file is not None:
        file_str = str(target_file)
        state.stem_to_files.setdefault(target_file.stem, set()).add(file_str)
        state.module_keyboards.setdefault(file_str, {})[spec_name] = spec_kb
    return spec_name


def _rewrite_kb_callbacks(base_kb: Keyboard, spec_name: str, substitutions: dict[str, str]) -> Keyboard | None:
    pattern = re.compile("|".join(re.escape(k) for k in sorted(substitutions, key=len, reverse=True)))
    new_rows: list[list[Button]] = []
    changed = False
    for row in base_kb.rows:
        new_row: list[Button] = []
        for btn in row:
            new_cb = btn.callback_data
            if new_cb:
                replaced = pattern.sub(lambda m: substitutions[m.group(0)], new_cb)
                if replaced != new_cb:
                    new_cb = replaced
                    changed = True
            new_row.append(replace(btn, callback_data=new_cb))
        new_rows.append(new_row)
    if not changed:
        return None
    return Keyboard(
        name=spec_name,
        rows=new_rows,
        keyboard_type=base_kb.keyboard_type,
        source_file=base_kb.source_file,
        line_number=base_kb.line_number,
    )


def _reparse_specialized_kb(
    state: AstParseState,
    keyboards: KeyboardStore,
    keyboard_fn_defs: dict[tuple[str, str], tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path, str | None]],
    base_kb: Keyboard,
    target_file: Path | None,
    local_kbs: Any,
    reparse_locals: dict[str, list[ast.AST]],
    reparse_suffix_parts: dict[str, str],
    parse_kb_function_fn: Callable[..., Keyboard | None],
) -> str | None:
    fn_entry = keyboard_fn_defs.get((base_kb.source_file, base_kb.name)) or keyboard_fn_defs.get(
        (str(target_file or ""), base_kb.name)
    )
    if fn_entry is None:
        return None
    fn_node, fn_path, fn_cls = fn_entry
    suffix = "&".join(f"{k}={quote(v, safe='')}" for k, v in sorted(reparse_suffix_parts.items()))
    spec_name = f"{base_kb.name}:{suffix}"
    if spec_name in local_kbs:
        return spec_name
    spec_kb = parse_kb_function_fn(
        fn_node, fn_path, class_name=fn_cls, initial_locals=reparse_locals, kb_name_override=spec_name
    )
    if spec_kb and spec_kb.rows:
        return _store_specialized_kb(state, keyboards, target_file, spec_name, spec_kb)
    return None


def _gather_call_param_substitutions(
    call_node: ast.Call,
    param_info: list[tuple[str, str | None]],
    local_body_vars: dict[str, Any],
    active_constants: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str], dict[str, list[ast.AST]], dict[str, str]]:
    substitutions: dict[str, str] = {}
    param_substitutions: dict[str, str] = {}
    reparse_locals: dict[str, list[ast.AST]] = {}
    reparse_suffix_parts: dict[str, str] = {}
    for idx, arg_node in enumerate(call_node.args):
        if idx < len(param_info):
            p_name, def_str = param_info[idx]
            _record_param_arg(
                p_name, def_str, arg_node, local_body_vars, active_constants,
                substitutions, param_substitutions, reparse_locals, reparse_suffix_parts,
            )
    param_dict = dict(param_info)
    for kw in call_node.keywords:
        if kw.arg and kw.arg in param_dict:
            _record_param_arg(
                kw.arg, param_dict[kw.arg], kw.value, local_body_vars, active_constants,
                substitutions, param_substitutions, reparse_locals, reparse_suffix_parts,
            )
    return substitutions, param_substitutions, reparse_locals, reparse_suffix_parts


def specialize_keyboard_call(
    state: AstParseState,
    keyboards: KeyboardStore,
    keyboard_fn_defs: dict[tuple[str, str], tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path, str | None]],
    call_node: ast.Call,
    kb_name: str,
    local_body_vars: dict[str, Any],
    filepath: Path | None,
    *,
    get_keyboard_fn: Callable[[str, Path | None], Keyboard | None],
    parse_kb_function_fn: Callable[..., Keyboard | None],
) -> str:
    """Clones a parameterized keyboard when called with custom callback_data prefix strings."""
    target_file = filepath or state.current_filepath
    active_constants = get_constants_for_file(state, target_file)
    base_kb = get_keyboard_fn(kb_name, target_file)
    if not base_kb:
        return kb_name
    owner_file = Path(base_kb.source_file) if base_kb.source_file else target_file
    param_info = _find_param_info(state, kb_name, base_kb.name, owner_file) or _find_param_info(
        state, kb_name, base_kb.name, target_file
    )
    if not param_info:
        return kb_name

    substitutions, param_substitutions, reparse_locals, reparse_suffix_parts = _gather_call_param_substitutions(
        call_node, param_info, local_body_vars, active_constants
    )
    local_kbs = state.module_keyboards.get(str(target_file), {}) if target_file is not None else keyboards
    if not substitutions and reparse_locals and reparse_suffix_parts:
        reparsed = _reparse_specialized_kb(
            state, keyboards, keyboard_fn_defs, base_kb, target_file, local_kbs,
            reparse_locals, reparse_suffix_parts, parse_kb_function_fn,
        )
        if reparsed is not None:
            return reparsed

    if not substitutions:
        return kb_name
    suffix = "&".join(f"{k}={quote(v, safe='')}" for k, v in sorted(param_substitutions.items()))
    spec_name = f"{base_kb.name}:{suffix}"
    if spec_name in local_kbs:
        return spec_name
    spec_kb = _rewrite_kb_callbacks(base_kb, spec_name, substitutions)
    if spec_kb is None:
        return kb_name
    return _store_specialized_kb(state, keyboards, target_file, spec_name, spec_kb)


def _scan_callback_scope(
    state: AstParseState,
    scope_node: ast.AST,
    scope_locals: dict[str, list[ast.AST]],
    active_constants: dict[str, Any],
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
    callback_is_dynamic_fn: Callable[[str, bool], bool],
) -> None:
    for node in iter_scope_nodes(scope_node):
        collect_stmt_builder_ops(
            node,
            builders={},
            builder_types={},
            builder_adjust={},
            parse_button_fn=parse_button_fn,
            local_vars=scope_locals,
            active_constants=active_constants,
            list_mutations={},
            evaluate_assigned=False,
        )
        btns: list[Button] = []
        if isinstance(node, ast.Call) and is_button_constructor_call(node):
            btns = parse_buttons_fn(node, scope_locals, allow_row_helper=False)
        elif isinstance(node, ast.Dict) and is_button_dict_expr(node):
            dict_btn = parse_button_fn(node, scope_locals)
            if dict_btn is not None:
                btns = [dict_btn]
        for btn in btns:
            if btn.callback_data and btn.callback_data not in ("$dynamic", "*"):
                state.discovered_callbacks.add(
                    (btn.callback_data, callback_is_dynamic_fn(btn.callback_data, bool(btn.callback_dynamic)))
                )


def collect_file_callbacks(
    state: AstParseState,
    tree: ast.AST,
    filepath: Path,
    *,
    parse_button_fn: Callable[..., Button | None],
    parse_buttons_fn: Callable[..., list[Button]],
) -> None:
    """Records static/dynamic callback values from button calls anywhere in `tree`."""
    from tg_flowmap.sast.decorator_filters import callback_is_dynamic

    prev_file = state.current_filepath
    state.current_filepath = filepath
    active_constants = get_constants_for_file(state, filepath)
    try:
        mod_locals: dict[str, list[ast.AST]] = {}
        _scan_callback_scope(
            state, tree, mod_locals, active_constants, parse_button_fn, parse_buttons_fn, callback_is_dynamic
        )
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_locals = {k: list(v) for k, v in mod_locals.items()}
                collect_param_defaults(state, node, active_constants, fn_locals, filepath=filepath)
                _scan_callback_scope(
                    state, node, fn_locals, active_constants, parse_button_fn, parse_buttons_fn, callback_is_dynamic
                )
    finally:
        state.current_filepath = prev_file
