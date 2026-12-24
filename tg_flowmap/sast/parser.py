from __future__ import annotations

import ast
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Generic, TypeVar, overload

from tg_flowmap.core.models import BotMap, Keyboard, MessageNode
from tg_flowmap.core.routes import RoutePattern
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.command_parser import CommandParser
from tg_flowmap.sast.dispatch_parser import DispatchParser
from tg_flowmap.sast.keyboard_parser import KeyboardParser
from tg_flowmap.sast.keyboard_store import KeyboardStore
from tg_flowmap.sast.module_scanner import (
    collect_py_files,
    collect_unparsed_registrations,
    detect_file_framework,
    detect_interactive_signals,
    extract_global_constants,
    extract_module_functions_and_imports,
    load_icons_json,
    read_python_source,
)
from tg_flowmap.sast.parse_state import AstParseState, get_constants_for_file
from tg_flowmap.sast.route_extractor import RouteExtractor
from tg_flowmap.sast.screen_consolidator import ScreenConsolidator

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


class _StateField(Generic[_T]):
    """Typed descriptor proxying attributes cleanly onto `self.state`."""

    def __init__(self, attr: str, *, readonly: bool = False) -> None:
        self.attr = attr
        self.readonly = readonly

    @overload
    def __get__(self, instance: None, owner: type[Any]) -> _StateField[_T]: ...
    @overload
    def __get__(self, instance: AstParser, owner: type[Any]) -> _T: ...
    def __get__(self, instance: AstParser | None, owner: type[Any]) -> Any:
        if instance is None:
            return self
        return getattr(instance.state, self.attr)

    def __set__(self, instance: AstParser, value: _T) -> None:
        if self.readonly:
            raise AttributeError(f"can't set attribute '{self.attr}'")
        setattr(instance.state, self.attr, value)


def _extend_unique(target: list[str], items: list[str]) -> None:
    for item in items:
        if item not in target:
            target.append(item)


def _merge_same_site_node(existing: MessageNode, node: MessageNode) -> None:
    if (existing.keyboard is None or not existing.keyboard.rows) and node.keyboard is not None and node.keyboard.rows:
        existing.keyboard = node.keyboard
        if existing.node_type in ("callback", "popup"):
            existing.node_type = "message"
            existing.is_alert = False
    _extend_unique(existing.aliases, node.aliases)
    if node.routes is not None:
        existing.routes = list(dict.fromkeys([*(existing.routes or []), *node.routes]))
    if node.callback_aliases:
        if existing.callback_aliases is None:
            existing.callback_aliases = []
        _extend_unique(existing.callback_aliases, node.callback_aliases)
    if node.has_partial_filter:
        existing.has_partial_filter = True
    if node.state_scope and not existing.state_scope:
        existing.state_scope = node.state_scope
    if node.handler_id and not existing.handler_id:
        existing.handler_id = node.handler_id


class AstParser:
    """Facade orchestrating static AST analysis across keyboards, routes, dispatches and command menus."""

    nodes: _StateField[dict[str, MessageNode]] = _StateField("nodes")
    module_keyboards: _StateField[dict[str, dict[str, Keyboard]]] = _StateField("module_keyboards")
    keyboard_param_defaults: _StateField[dict[str, list[tuple[str, str | None]]]] = _StateField(
        "keyboard_param_defaults"
    )
    module_param_defaults: _StateField[dict[str, dict[str, list[tuple[str, str | None]]]]] = _StateField(
        "module_param_defaults"
    )
    keyboard_aliases: _StateField[dict[str, str]] = _StateField("keyboard_aliases")
    module_keyboard_aliases: _StateField[dict[str, dict[str, str]]] = _StateField("module_keyboard_aliases")
    screen_aliases: _StateField[dict[str, str]] = _StateField("screen_aliases")
    hub_return_nodes: _StateField[set[str]] = _StateField("hub_return_nodes")
    global_constants: _StateField[dict[str, Any]] = _StateField("global_constants")
    module_constants: _StateField[dict[str, dict[str, Any]]] = _StateField("module_constants")
    custom_emoji_ids: _StateField[set[str]] = _StateField("custom_emoji_ids")
    discovered_callbacks: _StateField[set[tuple[str, bool]]] = _StateField("discovered_callbacks", readonly=True)
    definite_menu_commands: _StateField[set[str]] = _StateField("definite_menu_commands", readonly=True)
    registered_menu_commands: _StateField[set[str]] = _StateField("registered_menu_commands")
    has_set_my_commands: _StateField[bool] = _StateField("has_set_my_commands")
    ambiguous_menu_commands: _StateField[bool] = _StateField("ambiguous_menu_commands")
    skipped_files: _StateField[list[tuple[Path, str]]] = _StateField("skipped_files")
    skipped_directories: _StateField[list[tuple[Path, str]]] = _StateField("skipped_directories", readonly=True)
    parsed_files: _StateField[set[Path]] = _StateField("parsed_files")
    unparsed_registrations: _StateField[list[tuple[Path, int, str]]] = _StateField(
        "unparsed_registrations", readonly=True
    )

    def __init__(self) -> None:
        self._start_analysis()

    def reset(self) -> None:
        """Keep earlier keyboard resolvers bound to their original analysis."""
        self._start_analysis()

    def _start_analysis(self) -> None:
        self.state = AstParseState()
        self.keyboards: KeyboardStore = KeyboardStore(self.state)
        self.keyboard_parser = KeyboardParser(self.state, self.keyboards)
        self.keyboards.set_resolver(self.keyboard_parser.get_keyboard)
        self.consolidator = ScreenConsolidator(self.state)
        self.command_parser = CommandParser(self.state)
        self.dispatch_parser = DispatchParser(self.state, self.keyboard_parser, self.keyboards)
        self.route_extractor = RouteExtractor(self.state, self.dispatch_parser, self._add_node)
        self._has_interactive_bot_signals = False

    @property
    def has_bot_signals(self) -> bool:
        return bool(
            self._has_interactive_bot_signals
            or self.state.nodes
            or self.state.unparsed_registrations
            or self.state.parsed_registration_sites
            or self.state.has_set_my_commands
        )

    def _extract_module_functions_and_imports(self, tree: ast.AST, filepath: Path) -> None:
        extract_module_functions_and_imports(self.state, tree, filepath)

    @staticmethod
    def _detect_interactive_signals(tree: ast.AST, framework: str = "") -> bool:
        return detect_interactive_signals(tree, framework=framework)

    def _collect_unparsed_registrations(self, tree: ast.AST, filepath: Path) -> None:
        if collect_unparsed_registrations(self.state, tree, filepath):
            self._has_interactive_bot_signals = True

    def get_keyboard(self, kb_ref: str, filepath: Path | None = None) -> Keyboard | None:
        """Resolves a keyboard by reference name, respecting file/module scope."""
        return self.keyboard_parser.get_keyboard(kb_ref, filepath)

    @staticmethod
    def _detect_file_framework(tree: ast.AST) -> str:
        return detect_file_framework(tree)

    def _load_icons_json(self, base_dir: Path, *, search_parent: bool = True) -> None:
        load_icons_json(self.state, base_dir, logger, search_parent=search_parent)

    def _parse_initial_trees(self, py_files: list[Path]) -> list[tuple[Path, ast.AST]]:
        parsed_trees: list[tuple[Path, ast.AST]] = []
        for filepath in py_files:
            try:
                content = read_python_source(filepath)
                tree = ast.parse(content, filename=str(filepath))
                parsed_trees.append((filepath, tree))
                self.state.file_frameworks[str(filepath)] = detect_file_framework(tree)
                self._extract_global_constants(tree, filepath)
                self._extract_module_functions_and_imports(tree, filepath)
            except (SyntaxError, UnicodeDecodeError, LookupError, ValueError, RecursionError, OSError) as exc:
                self.state.skipped_files.append((filepath, f"{type(exc).__name__}: {exc}"))
        return parsed_trees

    def _purge_file_state(self, filepath: Path) -> None:
        file_str = str(filepath)
        for attr in (
            "module_keyboards", "module_param_defaults", "module_keyboard_aliases",
            "module_constants", "module_callback_prefixes", "module_callback_fields",
            "module_button_helpers", "module_row_helpers", "module_command_helpers",
            "module_functions", "module_class_methods", "file_imports",
            "module_cli_receivers", "file_frameworks",
        ):
            mapping = getattr(self.state, attr, None)
            if isinstance(mapping, dict):
                mapping.pop(file_str, None)
        for key in list(self.state.nodes):
            if self.state.nodes[key].source_file == file_str:
                del self.state.nodes[key]
        self.state.parsed_files.discard(filepath)
        self.state.unparsed_registrations[:] = [
            item for item in self.state.unparsed_registrations if item[0] != filepath
        ]
        self.state.parsed_registration_sites = {
            site for site in self.state.parsed_registration_sites if site[0] != filepath
        }
        stem_owners = self.state.stem_to_files.get(filepath.stem)
        if stem_owners is not None:
            stem_owners.discard(file_str)
            if not stem_owners:
                self.state.stem_to_files.pop(filepath.stem, None)

    def _run_tree_pass(
        self,
        parsed_trees: list[tuple[Path, ast.AST]],
        failed_files: set[Path],
        *steps: Callable[[ast.AST, Path], None],
    ) -> None:
        for filepath, tree in parsed_trees:
            if filepath in failed_files:
                continue
            try:
                for step in steps:
                    step(tree, filepath)
            except Exception as exc:
                failed_files.add(filepath)
                self._purge_file_state(filepath)
                self.state.skipped_files.append((filepath, f"{type(exc).__name__}: {exc}"))

    def parse_dir(self, dirpath: Path, recursive: bool = True) -> None:
        """Parses all python files in a directory, ignoring heavy/system and test folders."""
        self.reset()
        if not dirpath.exists() or not dirpath.is_dir():
            logger.warning("Target directory does not exist: %s", dirpath)
            self.state.skipped_directories.append((dirpath, "DirectoryNotFound: path does not exist"))
            return
        self._load_icons_json(dirpath, search_parent=False)
        py_files = collect_py_files(dirpath, recursive, self.state.skipped_directories)
        parsed_trees = self._parse_initial_trees(py_files)
        failed_pass1b: set[Path] = set()
        self._run_tree_pass(
            parsed_trees, failed_pass1b,
            self.keyboard_parser.extract_button_helpers, self.command_parser.extract_command_helpers,
        )
        self._run_tree_pass(
            parsed_trees, failed_pass1b,
            self.keyboard_parser.extract_keyboards, self.command_parser.extract_set_my_commands,
        )
        try:
            self.keyboard_parser.resolve_keyboard_aliases()
        except Exception as exc:
            logger.warning("Failed to resolve keyboard aliases: %s", exc)
        self._run_tree_pass(
            parsed_trees, failed_pass1b,
            self.route_extractor.extract_handlers,
            self.keyboard_parser.collect_file_callbacks,
            self._collect_unparsed_registrations,
        )
        skipped_paths = {filepath for filepath, _ in self.state.skipped_files}
        self.state.parsed_files.update(filepath for filepath, _ in parsed_trees if filepath not in skipped_paths)
        try:
            self.consolidator.consolidate_duplicate_screens()
        except Exception as exc:
            logger.warning("Failed to consolidate duplicate screens: %s", exc)

    def parse_file(self, filepath: Path, reset: bool = True) -> None:
        """Parses a single Python file (resetting accumulated state unless `reset=False`)."""
        if reset:
            self.reset()
        if reset or not self.state.bootstrap_constant_keys:
            self._load_icons_json(filepath.parent)
        self.state.parsed_files.discard(filepath)
        try:
            content = read_python_source(filepath)
            tree = ast.parse(content, filename=str(filepath))
        except (OSError, UnicodeDecodeError, LookupError, SyntaxError, ValueError, RecursionError) as exc:
            self.state.skipped_files.append((filepath, f"{type(exc).__name__}: {exc}"))
            return

        try:
            self.state.file_frameworks[str(filepath)] = detect_file_framework(tree)
            self._extract_global_constants(tree, filepath)
            self._extract_module_functions_and_imports(tree, filepath)
            self.keyboard_parser.extract_button_helpers(tree, filepath)
            self.command_parser.extract_command_helpers(tree, filepath)
            self.keyboard_parser.extract_keyboards(tree, filepath)
            self.command_parser.extract_set_my_commands(tree, filepath)
            self.keyboard_parser.resolve_keyboard_aliases()
            self.route_extractor.extract_handlers(tree, filepath)
            self.keyboard_parser.collect_file_callbacks(tree, filepath)
            self._collect_unparsed_registrations(tree, filepath)
            self.consolidator.consolidate_duplicate_screens()
        except Exception as exc:
            self._purge_file_state(filepath)
            self.state.skipped_files.append((filepath, f"{type(exc).__name__}: {exc}"))
            return
        self.state.skipped_files[:] = [item for item in self.state.skipped_files if item[0] != filepath]
        self.state.parsed_files.add(filepath)

    def _extract_global_constants(self, tree: ast.AST, filepath: Path | None = None) -> None:
        """Collects top-level module constants like CANONICAL_ICONS, EMOJI_BTN_*, etc."""
        extract_global_constants(self.state, tree, filepath)

    def _get_constants_for_file(self, filepath: Path | None = None) -> dict[str, Any]:
        return get_constants_for_file(self.state, filepath)

    def _classify_node(
        self,
        node: MessageNode,
        node_id: str,
        trigger_type: str,
        text_template: str,
        kb_ref: str | None,
        source_file: Path,
        inline_kb: Keyboard | None,
        is_toast_only: bool = False,
    ) -> None:
        if text_template:
            for match in re.finditer(r'<tg-emoji\b[^>]*?(?<![\w-])emoji-id=(["\'])(\d+)\1', text_template):
                self.state.custom_emoji_ids.add(match.group(2))
        resolved_kb = self.get_keyboard(kb_ref, source_file) if kb_ref else None
        if resolved_kb:
            node.keyboard = resolved_kb
        elif inline_kb and inline_kb.rows:
            node.keyboard = inline_kb

        if node_id.startswith("cmd:") or trigger_type == "command":
            node.node_type = "command"
        elif node.keyboard and node.keyboard.rows:
            node.node_type = "message"
        elif is_toast_only or (
            not text_template and re.search(r"\b(?:cancel|retry|noop|close)\b", node_id.lower())
        ):
            node.node_type = "popup"
            node.is_alert = True
        else:
            node.node_type = "callback"

    def _add_node(
        self,
        node_id: str,
        title: str,
        text_template: str,
        source_file: Path,
        lineno: int,
        trigger_type: str,
        trigger_pattern: str,
        kb_ref: str | None,
        inline_kb: Keyboard | None = None,
        aliases: list[str] | None = None,
        callback_aliases: list[str] | None = None,
        routes: list[RoutePattern] | None = None,
        has_partial_filter: bool = False,
        state_scope: str | None = None,
        handler_id: str | None = None,
        is_toast_only: bool = False,
    ) -> None:
        node = MessageNode(
            id=node_id, title=title, text_template=text_template, source_file=str(source_file),
            line_number=lineno, trigger_type=trigger_type, trigger_pattern=trigger_pattern,
            aliases=aliases or [],
            callback_aliases=callback_aliases if callback_aliases is not None else [],
            routes=routes, has_partial_filter=has_partial_filter, state_scope=state_scope, handler_id=handler_id,
        )
        self._classify_node(
            node, node_id, trigger_type, text_template, kb_ref, source_file, inline_kb,
            is_toast_only=is_toast_only,
        )

        if node_id not in self.state.nodes:
            self.state.nodes[node_id] = node
            return
        existing = self.state.nodes[node_id]
        if existing.source_file == node.source_file and existing.line_number == node.line_number:
            _merge_same_site_node(existing, node)
            return

        suffix = 2
        while f"{node_id}#{suffix}" in self.state.nodes:
            suffix += 1
        alt_id = f"{node_id}#{suffix}"
        logger.warning(
            "Duplicate node_id %s at %s:%s (keeping existing %s:%s); storing collision as %s",
            node_id, node.source_file, node.line_number, existing.source_file, existing.line_number, alt_id,
        )
        node.id = alt_id
        self.state.nodes[alt_id] = node


def build_bot_map(
    parser: AstParser,
    target_path: Path | None = None,
    *,
    no_python_sources: bool | None = None,
) -> BotMap:
    """Builds an analyzed BotMap from a populated AstParser using a single shared wiring path."""
    if no_python_sources is None:
        no_python_sources = not (
            parser.parsed_files or parser.skipped_files or parser.skipped_directories or parser.nodes
        )
    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        skipped_files=parser.skipped_files,
        skipped_directories=parser.skipped_directories,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
        definite_menu_commands=parser.definite_menu_commands,
        no_python_sources=no_python_sources,
        target_path=target_path,
        has_bot_signals=parser.has_bot_signals,
        unparsed_registrations=parser.unparsed_registrations,
        discovered_callbacks=parser.discovered_callbacks,
    )
    return analyzer.build_map()
