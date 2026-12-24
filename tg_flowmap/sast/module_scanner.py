from __future__ import annotations

import ast
import json
import logging
import os
import tokenize
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

from tg_flowmap.sast.decorator_filters import extract_callback_factory_fields, extract_callback_prefixes
from tg_flowmap.sast.evaluator import extract_module_constants
from tg_flowmap.sast.parse_state import AstParseState

_IGNORED_DIRS = frozenset(
    {
        ".git", ".hg", ".svn", ".venv", "venv", "env", ".env", ".tox", ".nox",
        "site-packages", "dist-packages", "__pycache__", "__pypackages__",
        "node_modules", "tests", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        ".idea", ".vscode", "build", "dist",
    }
)
_INTERACTIVE_IMPORTS = frozenset(
    {
        "Dispatcher", "Router", "Application", "Updater",
        "CommandHandler", "CallbackQueryHandler", "MessageHandler", "ConversationHandler", "PrefixHandler",
    }
)
_HANDLER_ATTRS = frozenset(
    {
        "add_handler", "add_handlers", "register_message_handler", "register_callback_query_handler",
        "message_handler", "callback_query_handler", "edited_message_handler", "callback_query", "set_my_commands",
    }
)
_RUNNER_ATTRS = frozenset({"start_polling", "run_polling", "start_webhook", "run_webhook"})
_DISPATCHER_CALL_NAMES = frozenset({"Dispatcher", "Router", "Application", "Updater"})
_REGISTER_RECEIVERS = frozenset(
    {
        "message", "callback_query", "edited_message", "channel_post",
        "command", "commands", "router", "dp", "dispatcher", "bot", "application",
    }
)
_LIFECYCLE_OBSERVERS = frozenset({"startup", "shutdown", "error", "errors", "update"})
_DISPATCHER_ARG_NAMES = frozenset({"dp", "dispatcher", "router", "application", "updater", "bot"})


MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_ICONS_JSON_BYTES = 1024 * 1024


def read_python_source(filepath: Path) -> str:
    """Reads Python source respecting UTF-8 BOM and PEP 263 encoding cookies."""
    size = filepath.stat().st_size
    if size > MAX_SOURCE_BYTES:
        raise ValueError(f"Source file exceeds {MAX_SOURCE_BYTES} bytes limit ({size} bytes)")
    with tokenize.open(filepath) as fh:
        return fh.read()


def load_icons_json(
    state: AstParseState,
    base_dir: Path,
    log: logging.Logger,
    *,
    search_parent: bool = True,
) -> None:
    """Loads optional icons.json / resources/icons.json bootstrap constants once per parse."""
    resolved_dir = base_dir.resolve()
    candidates = [resolved_dir / "resources" / "icons.json", resolved_dir / "icons.json"]
    if search_parent and resolved_dir.parent != resolved_dir:
        candidates.extend([resolved_dir.parent / "resources" / "icons.json", resolved_dir.parent / "icons.json"])
    for candidate in candidates:
        if not (candidate.exists() and candidate.is_file()):
            continue
        try:
            if candidate.stat().st_size > MAX_ICONS_JSON_BYTES:
                log.warning("Skipping oversized %s (> %d bytes)", candidate, MAX_ICONS_JSON_BYTES)
                continue
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                state.global_constants["ICONS"] = data
                state.global_constants["CANONICAL_ICONS"] = data
                state.bootstrap_constant_keys.update(("ICONS", "CANONICAL_ICONS"))
                break
        except Exception as exc:
            log.warning("Failed to load %s: %s", candidate, exc)


def _is_virtualenv_dir(path: Path, on_error: Any) -> bool:
    try:
        return (path / "pyvenv.cfg").exists()
    except OSError as exc:
        on_error(exc)
        return True


def collect_py_files(
    dirpath: Path,
    recursive: bool,
    skipped_directories: list[tuple[Path, str]],
) -> list[Path]:
    """Walks `dirpath` ignoring tests, virtualenvs and hidden tool directories."""

    def _on_walk_error(exc: OSError) -> None:
        bad_path = Path(exc.filename) if exc.filename else dirpath
        skipped_directories.append((bad_path, f"{type(exc).__name__}: {exc}"))

    base_root = dirpath.resolve()
    py_files: list[Path] = []
    for root, dirs, files in os.walk(dirpath, onerror=_on_walk_error):
        root_path = Path(root)
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in _IGNORED_DIRS and not d.startswith(".") and not _is_virtualenv_dir(root_path / d, _on_walk_error)
        )
        if not recursive:
            dirs.clear()
        for file in sorted(files):
            low = file.lower()
            if not (low.endswith(".py") and not file.startswith("test_") and not low.endswith("_test.py")):
                continue
            candidate = root_path / file
            try:
                if candidate.is_symlink() and not candidate.resolve().is_relative_to(base_root):
                    continue
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            py_files.append(candidate)
    py_files.sort()
    return py_files


def _record_fn_and_cli(
    state: AstParseState,
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    filepath: Path,
    file_str: str,
    mod_fns: dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]],
    imports: dict[str, str],
    cli_receivers: set[str],
) -> None:
    mod_fns[node.name] = (node, filepath)
    owners = state.function_source_modules.setdefault(node.name, set())
    owners.add(file_str)
    if len(owners) > 1:
        state.global_functions.pop(node.name, None)
    else:
        state.global_functions[node.name] = (node, filepath)
    has_cli_import = any(v.split(".", 1)[0] in ("click", "typer") for v in imports.values())
    for dec in node.decorator_list:
        dec_target = dec.func if isinstance(dec, ast.Call) else dec
        dec_name = getattr(dec_target, "attr", None) or getattr(dec_target, "id", "") or ""
        dec_root = getattr(getattr(dec_target, "value", None), "id", "")
        if dec_name.lower() == "group" and (dec_root in ("click", "typer") or has_cli_import):
            cli_receivers.add(node.name)


def _record_cli_assign(
    node: ast.Assign | ast.AnnAssign,
    imports: dict[str, str],
    cli_receivers: set[str],
) -> None:
    val = node.value
    if not isinstance(val, ast.Call):
        return
    ctor = getattr(val.func, "attr", None) or getattr(val.func, "id", "") or ""
    ctor_root = getattr(getattr(val.func, "value", None), "id", "")
    imported_ctor = imports.get(ctor, "")
    is_cli = (
        ctor in ("Typer", "Group")
        or ctor_root in ("typer", "click")
        or imported_ctor.split(".", 1)[0] in ("typer", "click")
    )
    if not is_cli:
        return
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    for tgt in targets:
        if isinstance(tgt, ast.Name):
            cli_receivers.add(tgt.id)


def _record_import_from(node: ast.ImportFrom, filepath: Path, imports: dict[str, str]) -> None:
    mod_name = node.module or ""
    level = getattr(node, "level", 0)
    if level > 0:
        resolved = filepath.resolve()
        pkg_dir = resolved.parent
        for _ in range(level - 1):
            if pkg_dir.parent != pkg_dir:
                pkg_dir = pkg_dir.parent
        rel_parts = [p for p in pkg_dir.parts[-2:] if p and p not in ("/", "\\") and p != resolved.anchor]
        mod_name = ".".join([*rel_parts, mod_name]) if mod_name else ".".join(rel_parts)
    if not mod_name:
        return
    for alias in node.names:
        if alias.name != "*":
            imports[alias.asname or alias.name] = f"{mod_name}.{alias.name}"


def _collect_imports(body: list[ast.stmt], filepath: Path, imports: dict[str, str]) -> None:
    for node in body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".", 1)[0]] = alias.name
        elif isinstance(node, ast.ImportFrom):
            _record_import_from(node, filepath, imports)


def extract_module_functions_and_imports(state: AstParseState, tree: ast.AST, filepath: Path) -> None:
    """Indexes top-level functions, class methods, CLI groups and imports for `filepath`."""
    file_str = str(filepath)
    mod_fns = state.module_functions.setdefault(file_str, {})
    mod_cls_methods = state.module_class_methods.setdefault(file_str, {})
    imports = state.file_imports.setdefault(file_str, {})
    cli_receivers = state.module_cli_receivers.setdefault(file_str, set())

    body = list(getattr(tree, "body", ()))
    _collect_imports(body, filepath, imports)

    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _record_fn_and_cli(state, node, filepath, file_str, mod_fns, imports, cli_receivers)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and getattr(node, "value", None) is not None:
            _record_cli_assign(node, imports, cli_receivers)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    mod_cls_methods[(node.name, item.name)] = (item, filepath)


def detect_file_framework(tree: ast.AST) -> str:
    """Detects primary Telegram bot library imported by `tree` (`telebot`, `ptb`, `aiogram`, or `''`)."""
    roots: set[str] = set()
    for node in getattr(tree, "body", []):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    for root, name in (("telebot", "telebot"), ("telegram", "ptb"), ("aiogram", "aiogram")):
        if root in roots:
            return name
    return ""


def detect_interactive_signals(tree: ast.AST, framework: str = "") -> bool:
    """Returns True if `tree` constructs or registers interactive Telegram dispatchers/handlers."""
    if not framework:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            mod_root = node.module.split(".", 1)[0]
            if mod_root == "telegram" and ".ext" in node.module:
                return True
            if mod_root in ("aiogram", "telebot", "telegram") and any(
                a.name in _INTERACTIVE_IMPORTS for a in node.names
            ):
                return True
        elif isinstance(node, ast.Call):
            fn = node.func
            fn_name = getattr(fn, "attr", None) or getattr(fn, "id", "") or ""
            if fn_name in _DISPATCHER_CALL_NAMES or fn_name in _HANDLER_ATTRS or fn_name in _RUNNER_ATTRS:
                return True
            if fn_name in ("message", "command") and isinstance(fn, ast.Attribute):
                recv = getattr(fn.value, "id", None) or getattr(fn.value, "attr", "") or ""
                if recv.lower() in ("dp", "dispatcher", "router", "bot"):
                    return True
    return False


def _record_unparsed_register_call(
    state: AstParseState,
    node: ast.Call,
    func_attr: ast.Attribute,
    filepath: Path,
) -> None:
    parts: list[str] = []
    cur: ast.AST = func_attr.value
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr.lower())
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id.lower())
    if any(part in _LIFECYCLE_OBSERVERS for part in parts):
        return
    # Skip helper module setups like `components.commands.register(dp)`
    if node.args and isinstance(node.args[0], ast.Name) and node.args[0].id.lower() in _DISPATCHER_ARG_NAMES:
        if not (parts and parts[-1] in ("dp", "dispatcher", "router", "bot", "application")):
            return
    if any(part in _REGISTER_RECEIVERS for part in parts):
        recv = ".".join(reversed(parts)) if parts else "router"
        state.unparsed_registrations.append((filepath, getattr(node, "lineno", 0), f"{recv}.register"))


def collect_unparsed_registrations(state: AstParseState, tree: ast.AST, filepath: Path) -> bool:
    """Records unrecognized handler registrations and returns whether interactive bot signals exist."""
    framework = state.file_frameworks.get(str(filepath), "")
    if not framework:
        framework = detect_file_framework(tree)
        state.file_frameworks[str(filepath)] = framework
    if not framework:
        return False
    has_interactive = detect_interactive_signals(tree, framework=framework)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        site_key = (filepath, getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        if site_key in state.parsed_registration_sites:
            continue
        attr = node.func.attr
        if attr in ("add_handler", "add_handlers", "register_message_handler", "register_callback_query_handler"):
            state.unparsed_registrations.append((filepath, getattr(node, "lineno", 0), attr))
        elif attr == "register":
            _record_unparsed_register_call(state, node, node.func, filepath)
    return has_interactive


def _merge_scoped_entries(
    entries: dict[str, Any],
    filepath: Path | None,
    module_map: MutableMapping[str, dict[str, Any]],
    source_modules: MutableMapping[str, set[str]],
    global_map: MutableMapping[str, Any],
    *,
    skip_keys: frozenset[str] | set[str] = frozenset(),
) -> None:
    if filepath is not None:
        file_str = str(filepath)
        module_map.setdefault(file_str, {}).update(entries)
        for key in entries:
            source_modules.setdefault(key, set()).add(file_str)
    for key, val in entries.items():
        if key in skip_keys:
            continue
        owners = source_modules.get(key, set())
        if len(owners) > 1:
            global_map.pop(key, None)
        elif key not in global_map or (filepath is not None and owners == {str(filepath)}):
            global_map[key] = val


def extract_global_constants(state: AstParseState, tree: ast.AST, filepath: Path | None = None) -> None:
    """Collects top-level module constants, CallbackData prefixes, and factory fields."""
    constants = extract_module_constants(tree)
    if filepath is not None:
        state.current_filepath = filepath
        state.stem_to_files.setdefault(filepath.stem, set()).add(str(filepath))
    _merge_scoped_entries(
        constants, filepath, state.module_constants, state.constant_source_modules, state.global_constants,
        skip_keys=state.bootstrap_constant_keys,
    )
    _merge_scoped_entries(
        extract_callback_prefixes(tree, constants),
        filepath, state.module_callback_prefixes, state.prefix_source_modules, state.global_callback_prefixes,
    )
    _merge_scoped_entries(
        extract_callback_factory_fields(tree),
        filepath, state.module_callback_fields, state.fields_source_modules, state.global_callback_fields,
    )
