from __future__ import annotations

import ast
import json
import logging
import os
import re
import tokenize
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from tg_flowmap.core.models import Keyboard, MessageNode

logger = logging.getLogger(__name__)
from tg_flowmap.sast.command_parser import CommandParserMixin
from tg_flowmap.sast.dispatch_parser import DispatchParserMixin
from tg_flowmap.sast.evaluator import extract_module_constants
from tg_flowmap.sast.keyboard_parser import KeyboardParserMixin
from tg_flowmap.sast.keyboard_store import KeyboardStore
from tg_flowmap.sast.parse_state import AstParseState
from tg_flowmap.sast.route_extractor import RouteExtractorMixin
from tg_flowmap.sast.screen_consolidator import ScreenConsolidatorMixin

__all__ = [
    "AstParser",
    "KeyboardStore",
]


def _read_python_source(filepath: Path) -> str:
    """Reads Python source respecting UTF-8 BOM and PEP 263 encoding cookies."""
    with tokenize.open(filepath) as fh:
        return fh.read()


class AstParser(
    KeyboardParserMixin,
    ScreenConsolidatorMixin,
    CommandParserMixin,
    DispatchParserMixin,
    RouteExtractorMixin,
):
    """Facade orchestrating static AST analysis across keyboards, routes, dispatches and command menus."""

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        """Resets all parsed state containers before analysis."""
        self.state = AstParseState()
        self.keyboards: Dict[str, Keyboard] = KeyboardStore(self)

    @property
    def nodes(self) -> Dict[str, MessageNode]:
        return self.state.nodes

    @nodes.setter
    def nodes(self, value: Dict[str, MessageNode]) -> None:
        self.state.nodes = value

    @property
    def module_keyboards(self) -> Dict[str, Dict[str, Keyboard]]:
        return self.state.module_keyboards

    @module_keyboards.setter
    def module_keyboards(self, value: Dict[str, Dict[str, Keyboard]]) -> None:
        self.state.module_keyboards = value

    @property
    def keyboard_param_defaults(self) -> Dict[str, List[Tuple[str, Optional[str]]]]:
        return self.state.keyboard_param_defaults

    @keyboard_param_defaults.setter
    def keyboard_param_defaults(self, value: Dict[str, List[Tuple[str, Optional[str]]]]) -> None:
        self.state.keyboard_param_defaults = value

    @property
    def module_param_defaults(self) -> Dict[str, Dict[str, List[Tuple[str, Optional[str]]]]]:
        return self.state.module_param_defaults

    @module_param_defaults.setter
    def module_param_defaults(self, value: Dict[str, Dict[str, List[Tuple[str, Optional[str]]]]]) -> None:
        self.state.module_param_defaults = value

    @property
    def keyboard_aliases(self) -> Dict[str, str]:
        return self.state.keyboard_aliases

    @keyboard_aliases.setter
    def keyboard_aliases(self, value: Dict[str, str]) -> None:
        self.state.keyboard_aliases = value

    @property
    def module_keyboard_aliases(self) -> Dict[str, Dict[str, str]]:
        return self.state.module_keyboard_aliases

    @module_keyboard_aliases.setter
    def module_keyboard_aliases(self, value: Dict[str, Dict[str, str]]) -> None:
        self.state.module_keyboard_aliases = value

    @property
    def screen_aliases(self) -> Dict[str, str]:
        return self.state.screen_aliases

    @screen_aliases.setter
    def screen_aliases(self, value: Dict[str, str]) -> None:
        self.state.screen_aliases = value

    @property
    def hub_return_nodes(self) -> Set[str]:
        return self.state.hub_return_nodes

    @hub_return_nodes.setter
    def hub_return_nodes(self, value: Set[str]) -> None:
        self.state.hub_return_nodes = value

    @property
    def global_constants(self) -> Dict[str, Any]:
        return self.state.global_constants

    @global_constants.setter
    def global_constants(self, value: Dict[str, Any]) -> None:
        self.state.global_constants = value

    @property
    def module_constants(self) -> Dict[str, Dict[str, Any]]:
        return self.state.module_constants

    @module_constants.setter
    def module_constants(self, value: Dict[str, Dict[str, Any]]) -> None:
        self.state.module_constants = value

    @property
    def custom_emoji_ids(self) -> Set[str]:
        return self.state.custom_emoji_ids

    @custom_emoji_ids.setter
    def custom_emoji_ids(self, value: Set[str]) -> None:
        self.state.custom_emoji_ids = value

    @property
    def registered_menu_commands(self) -> Set[str]:
        return self.state.registered_menu_commands

    @registered_menu_commands.setter
    def registered_menu_commands(self, value: Set[str]) -> None:
        self.state.registered_menu_commands = value

    @property
    def has_set_my_commands(self) -> bool:
        return self.state.has_set_my_commands

    @has_set_my_commands.setter
    def has_set_my_commands(self, value: bool) -> None:
        self.state.has_set_my_commands = value

    @property
    def skipped_files(self) -> List[Tuple[Path, str]]:
        return self.state.skipped_files

    @skipped_files.setter
    def skipped_files(self, value: List[Tuple[Path, str]]) -> None:
        self.state.skipped_files = value

    @property
    def parsed_files(self) -> Set[Path]:
        return self.state.parsed_files

    @parsed_files.setter
    def parsed_files(self, value: Set[Path]) -> None:
        self.state.parsed_files = value

    @staticmethod
    def _detect_file_framework(tree: ast.AST) -> str:
        has_telebot = False
        has_ptb = False
        has_aiogram = False
        for node in getattr(tree, "body", []):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root == "telebot":
                        has_telebot = True
                    elif root == "telegram":
                        has_ptb = True
                    elif root == "aiogram":
                        has_aiogram = True
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".", 1)[0]
                if root == "telebot":
                    has_telebot = True
                elif root == "telegram":
                    has_ptb = True
                elif root == "aiogram":
                    has_aiogram = True
        if has_telebot:
            return "telebot"
        if has_ptb:
            return "ptb"
        if has_aiogram:
            return "aiogram"
        return ""

    def _load_icons_json(self, base_dir: Path) -> None:
        """Loads optional icons.json / resources/icons.json bootstrap constants once per parse."""
        resolved_dir = base_dir.resolve()
        candidates = [
            resolved_dir / "resources" / "icons.json",
            resolved_dir / "icons.json",
        ]
        if resolved_dir.parent != resolved_dir:
            candidates.extend([
                resolved_dir.parent / "resources" / "icons.json",
                resolved_dir.parent / "icons.json",
            ])
        for candidate in candidates:
            if candidate.exists() and candidate.is_file():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        self.state.global_constants["ICONS"] = data
                        self.state.global_constants["CANONICAL_ICONS"] = data
                        self.state.bootstrap_constant_keys.update(("ICONS", "CANONICAL_ICONS"))
                        break
                except Exception as exc:
                    logger.warning("Failed to load %s: %s", candidate, exc)

    def _resolve_keyboard_aliases(self) -> None:
        """Resolves transitive keyboard alias chains (kb_a -> kb_b -> kb_c) to a fixed point."""
        for file_str, mod_aliases in self.state.module_keyboard_aliases.items():
            mod_dict = self.state.module_keyboards.setdefault(file_str, {})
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
            for alias, target in self.state.keyboard_aliases.items():
                if target in self.keyboards and alias not in self.keyboards:
                    self.keyboards[alias] = self.keyboards[target]
                    changed = True

    def parse_dir(self, dirpath: Path, recursive: bool = True) -> None:
        """Parses all python files in a directory, ignoring heavy/system and test folders."""
        self.reset()
        if not dirpath.exists() or not dirpath.is_dir():
            logger.warning("Target directory does not exist: %s", dirpath)
            self.state.skipped_files.append((dirpath, "DirectoryNotFound: path does not exist"))
            return
        ignored_dirs = {
            ".git",
            ".venv",
            "venv",
            "__pycache__",
            "node_modules",
            "tests",
            ".pytest_cache",
            ".idea",
            ".vscode",
        }

        self._load_icons_json(dirpath)

        py_files: List[Path] = []
        for root, dirs, files in os.walk(dirpath):
            dirs[:] = [d for d in dirs if d not in ignored_dirs and not d.startswith(".")]
            if not recursive:
                dirs.clear()
            for file in files:
                # Exclude tests and mocks from production bot mapping
                if file.endswith(".py") and not file.startswith("test_") and not file.endswith("_test.py"):
                    py_files.append(Path(root) / file)

        # Pass 1: Parse AST and collect module-level constants and keyboards
        parsed_trees: List[Tuple[Path, ast.AST]] = []
        for filepath in py_files:
            try:
                content = _read_python_source(filepath)
                tree: ast.AST = ast.parse(content, filename=str(filepath))
                parsed_trees.append((filepath, tree))
                self.state.file_frameworks[str(filepath)] = self._detect_file_framework(tree)
                self._extract_global_constants(tree, filepath)
            except (SyntaxError, UnicodeDecodeError, LookupError, ValueError, RecursionError, OSError) as e:
                self.state.skipped_files.append((filepath, f"{type(e).__name__}: {e}"))
                continue

        failed_pass1b: Set[Path] = set()
        for filepath, tree in parsed_trees:
            try:
                self._extract_keyboards(tree, filepath)
                self._extract_set_my_commands(tree, filepath)
            except Exception as e:
                failed_pass1b.add(filepath)
                self.state.skipped_files.append((filepath, f"{type(e).__name__}: {e}"))

        # Resolve keyboard aliases transitively (preferring file-local aliases before global fallbacks)
        self._resolve_keyboard_aliases()

        # Pass 2: Extract message nodes and routes across all parsed files
        for filepath, tree in parsed_trees:
            if filepath in failed_pass1b:
                continue
            try:
                self._extract_handlers(tree, filepath)
            except Exception as e:
                self.state.skipped_files.append((filepath, f"{type(e).__name__}: {e}"))

        skipped_paths = {filepath for filepath, _ in self.state.skipped_files}
        self.state.parsed_files.update(filepath for filepath, _ in parsed_trees if filepath not in skipped_paths)
        self._consolidate_duplicate_screens()

    def parse_file(self, filepath: Path, reset: bool = True) -> None:
        if reset:
            self.reset()
        if reset or not self.state.bootstrap_constant_keys:
            self._load_icons_json(filepath.parent)
        self.state.parsed_files.discard(filepath)
        try:
            content = _read_python_source(filepath)
        except (OSError, UnicodeDecodeError, LookupError, SyntaxError, ValueError) as e:
            self.state.skipped_files.append((filepath, f"{type(e).__name__}: {e}"))
            return

        try:
            tree = ast.parse(content, filename=str(filepath))
        except (SyntaxError, UnicodeDecodeError, LookupError, ValueError, RecursionError, OSError) as e:
            self.state.skipped_files.append((filepath, f"{type(e).__name__}: {e}"))
            return

        try:
            self.state.file_frameworks[str(filepath)] = self._detect_file_framework(tree)
            self._extract_global_constants(tree, filepath)
            self._extract_keyboards(tree, filepath)
            self._extract_set_my_commands(tree, filepath)
            self._resolve_keyboard_aliases()
            self._extract_handlers(tree, filepath)
            self._consolidate_duplicate_screens()
        except Exception as e:
            self.state.skipped_files.append((filepath, f"{type(e).__name__}: {e}"))
            return
        self.state.parsed_files.add(filepath)

    def _extract_global_constants(self, tree: ast.AST, filepath: Optional[Path] = None) -> None:
        """Collects top-level module constants like CANONICAL_ICONS, EMOJI_BTN_*, etc."""
        constants = extract_module_constants(tree)
        if filepath is not None:
            self.state.current_filepath = filepath
            file_str = str(filepath)
            self.state.stem_to_files.setdefault(filepath.stem, set()).add(file_str)
            self.state.module_constants.setdefault(file_str, {}).update(constants)
            for k in constants:
                self.state.constant_source_modules.setdefault(k, set()).add(file_str)

        for k, v in constants.items():
            if k in self.state.bootstrap_constant_keys:
                continue
            owners = self.state.constant_source_modules.get(k, set())
            if len(owners) > 1:
                self.state.global_constants.pop(k, None)
            elif k not in self.state.global_constants or (filepath is not None and owners == {str(filepath)}):
                self.state.global_constants[k] = v

    def _get_constants_for_file(self, filepath: Optional[Path] = None) -> Dict[str, Any]:
        """Returns constant dictionary scoped to the given file, falling back to unambiguous constants."""
        target = filepath or self.state.current_filepath
        res = dict(self.state.global_constants)
        if target is not None:
            file_str = str(target)
            mod_consts = self.state.module_constants.get(file_str)
            if mod_consts is None:
                stem_owners = self.state.stem_to_files.get(target.stem, set())
                if len(stem_owners) == 1:
                    mod_consts = self.state.module_constants.get(next(iter(stem_owners)))
            if mod_consts:
                for k, v in mod_consts.items():
                    if k in self.state.bootstrap_constant_keys and v is None:
                        continue
                    res[k] = v
        return res

    def _lookup_in_kb_dict(
        self,
        kb_dict: Dict[str, Keyboard] | None,
        kb_ref: str,
        aliases: Optional[Dict[str, str]] = None,
    ) -> Optional[Keyboard]:
        if not kb_dict:
            return None
        alias_name = aliases.get(kb_ref, "") if aliases else ""
        return (
            kb_dict.get(kb_ref)
            or (kb_dict.get(alias_name) if alias_name else None)
            or kb_dict.get(kb_ref.split(".")[-1])
            or kb_dict.get(kb_ref.lstrip("_"))
        )

    def get_keyboard(self, kb_ref: str, filepath: Optional[Path] = None) -> Optional[Keyboard]:
        """Resolves a keyboard by reference name, respecting file/module scope and unambiguous fallbacks."""
        if not kb_ref:
            return None

        is_ambiguous_mod_ref = False

        # 1. Qualified module lookup: e.g. "admin.menu_kb" or "admin.handlers.menu_kb"
        if "." in kb_ref:
            parts = kb_ref.split(".")
            for split_idx in range(len(parts) - 1, 1, -1):
                prefix_parts = tuple(parts[:split_idx])
                attr_part = ".".join(parts[split_idx:])
                matched_files = [
                    fk for fk in self.state.module_keyboards
                    if Path(fk).with_suffix("").parts[-len(prefix_parts):] == prefix_parts
                ]
                if len(matched_files) == 1:
                    kb = self._lookup_in_kb_dict(self.state.module_keyboards.get(matched_files[0]), attr_part)
                    if kb:
                        return kb
                elif len(matched_files) > 1:
                    is_ambiguous_mod_ref = True

            mod_part, name_part = kb_ref.split(".", 1)
            stem_owners = self.state.stem_to_files.get(mod_part, set())
            if len(stem_owners) == 1:
                owner_file = next(iter(stem_owners))
                kb = self._lookup_in_kb_dict(
                    self.state.module_keyboards.get(owner_file),
                    name_part,
                    self.state.module_keyboard_aliases.get(owner_file),
                )
                if kb:
                    return kb
            elif len(stem_owners) > 1:
                is_ambiguous_mod_ref = True

        # 2. Local file/module lookup (exact file path prioritized over unambiguous stem)
        target = filepath or self.state.current_filepath
        if target is not None and not is_ambiguous_mod_ref:
            file_str = str(target)
            file_aliases = self.state.module_keyboard_aliases.get(file_str, self.state.keyboard_aliases)
            local_dict = self.state.module_keyboards.get(file_str)
            kb = self._lookup_in_kb_dict(local_dict, kb_ref, file_aliases)
            if kb:
                return kb
            stem_owners = self.state.stem_to_files.get(target.stem, set())
            if len(stem_owners) == 1:
                owner_file = next(iter(stem_owners))
                kb = self._lookup_in_kb_dict(
                    self.state.module_keyboards.get(owner_file),
                    kb_ref,
                    self.state.module_keyboard_aliases.get(owner_file, file_aliases),
                )
                if kb:
                    return kb

        # 3. Direct/unambiguous fallback in dict storage
        if is_ambiguous_mod_ref and not dict.__contains__(self.keyboards, kb_ref):
            return None
        base_name = kb_ref.split(".")[-1]
        is_multi_owner = (
            len(self.state.keyboard_source_modules.get(kb_ref, set())) > 1
            or (
                not dict.__contains__(self.keyboards, kb_ref)
                and len(self.state.keyboard_source_modules.get(base_name, set())) > 1
            )
        )
        if is_multi_owner and (target is not None or is_ambiguous_mod_ref):
            return None
        kb = (
            dict.get(self.keyboards, kb_ref)
            or dict.get(self.keyboards, self.state.keyboard_aliases.get(kb_ref, ""))
            or dict.get(self.keyboards, base_name)
            or dict.get(self.keyboards, kb_ref.lstrip("_"))
        )
        return kb

    def _add_node(
        self,
        node_id: str,
        title: str,
        text_template: str,
        source_file: Path,
        lineno: int,
        trigger_type: str,
        trigger_pattern: str,
        kb_ref: Optional[str],
        inline_kb: Optional[Keyboard] = None,
        aliases: Optional[List[str]] = None,
        callback_aliases: Optional[List[str]] = None,
    ) -> None:
        node = MessageNode(
            id=node_id,
            title=title,
            text_template=text_template,
            source_file=str(source_file),
            line_number=lineno,
            trigger_type=trigger_type,
            trigger_pattern=trigger_pattern,
            aliases=aliases or [],
            callback_aliases=callback_aliases if callback_aliases is not None else [],
        )

        if text_template:
            for match in re.finditer(r'<tg-emoji[^>]*emoji-id=[\'"](\d+)[\'"]', text_template):
                self.state.custom_emoji_ids.add(match.group(1))

        # Attach resolved keyboard reference first, falling back to local inline keyboard
        resolved_kb = None
        if kb_ref:
            resolved_kb = self.get_keyboard(kb_ref, source_file)
        if resolved_kb:
            node.keyboard = resolved_kb
        elif inline_kb and inline_kb.rows:
            node.keyboard = inline_kb

        # Classify node_type
        if node_id.startswith("cmd:") or trigger_type == "command":
            node.node_type = "command"
        elif node.keyboard and node.keyboard.rows and len(node.keyboard.rows) > 0:
            node.node_type = "message"
        elif any(k in node_id.lower() for k in ("cancel", "retry", "noop", "close")):
            node.node_type = "popup"
            node.is_alert = True
        else:
            node.node_type = "callback"

        if node_id in self.state.nodes:
            existing = self.state.nodes[node_id]
            if existing.source_file == node.source_file and existing.line_number == node.line_number:
                if existing.keyboard is None and node.keyboard is not None and node.keyboard.rows:
                    existing.keyboard = node.keyboard
                    if existing.node_type in ("callback", "popup"):
                        existing.node_type = "message"
                        existing.is_alert = False
                for alias in node.aliases:
                    if alias not in existing.aliases:
                        existing.aliases.append(alias)
                for cb_alias in node.callback_aliases or []:
                    if existing.callback_aliases is None:
                        existing.callback_aliases = []
                    if cb_alias not in existing.callback_aliases:
                        existing.callback_aliases.append(cb_alias)
                return

            suffix = 2
            while f"{node_id}#{suffix}" in self.state.nodes:
                suffix += 1
            alt_id = f"{node_id}#{suffix}"
            logger.warning(
                "Duplicate node_id %s at %s:%s (keeping existing %s:%s); storing collision as %s",
                node_id,
                node.source_file,
                node.line_number,
                existing.source_file,
                existing.line_number,
                alt_id,
            )
            node.id = alt_id
            self.state.nodes[alt_id] = node
            return

        self.state.nodes[node_id] = node
