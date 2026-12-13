from __future__ import annotations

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
