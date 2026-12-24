from __future__ import annotations

import ast
from dataclasses import fields
from pathlib import Path

import pytest

from tg_flowmap.sast import keyboard_parser
from tg_flowmap.sast.dispatch_parser import DispatchResult
from tg_flowmap.sast.keyboard_store import KeyboardStore
from tg_flowmap.sast.parse_state import (
    AstParseState,
    get_callback_fields_for_file,
    get_callback_prefixes_for_file,
    get_constants_for_file,
)
from tg_flowmap.sast.parser import AstParser, build_bot_map


def test_ast_parse_state_resets_cleanly_without_mutating_prior_snapshot(tmp_path: Path):
    file_a = tmp_path / "alpha.py"
    file_a.write_text(
        """
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup

TITLE_A = "Alpha"

def alpha_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Go", callback_data="go")]])

router = Router()

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer('<tg-emoji emoji-id="111222333">*</tg-emoji> Hi', reply_markup=alpha_kb())

async def setup(bot):
    await bot.set_my_commands([BotCommand(command="start", description="Start")])
""",
        encoding="utf-8",
    )
    file_b = tmp_path / "beta.py"
    file_b.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def beta_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Beta", callback_data="beta")]])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    assert isinstance(parser.state, AstParseState)
    assert {"stem_to_files", "ambiguous_menu_commands", "global_callback_prefixes",
            "skipped_directories", "definite_menu_commands"}.issubset(
        {f.name for f in fields(AstParseState)}
    )

    parser.parse_file(file_a)
    old_store = parser.keyboards
    snapshot = parser.state
    assert "cmd:/start" in snapshot.nodes
    assert "alpha_kb" in parser.keyboards
    assert snapshot.global_constants["TITLE_A"] == "Alpha"
    assert snapshot.custom_emoji_ids == {"111222333"}
    assert snapshot.registered_menu_commands == {"start"}
    assert snapshot.has_set_my_commands is True
    assert snapshot.file_frameworks[str(file_a)] == "aiogram"
    assert file_a in snapshot.parsed_files

    parser.parse_file(file_b, reset=True)
    assert parser.state is not snapshot
    assert "alpha_kb" in old_store.keys()
    assert "beta_kb" not in list(old_store)
    assert "beta_kb" not in old_store
    with pytest.raises(KeyError):
        old_store["beta_kb"]
    assert "cmd:/start" in snapshot.nodes
    assert "cmd:/start" not in parser.nodes
    assert "alpha_kb" not in parser.keyboards
    assert "beta_kb" in parser.keyboards
    assert parser.skipped_directories == []
    assert parser.definite_menu_commands == set()
    assert parser.has_set_my_commands is False
    assert parser.ambiguous_menu_commands is False
    assert parser.registered_menu_commands == set()
    assert parser.custom_emoji_ids == set()
    assert file_a not in parser.parsed_files
    assert file_b in parser.parsed_files


def test_keyboard_store_extracted_and_resolves_module_collisions(tmp_path: Path):
    assert not hasattr(keyboard_parser, "KeyboardStore")

    mod_a = tmp_path / "admin" / "handlers.py"
    mod_b = tmp_path / "user" / "handlers.py"
    mod_a.parent.mkdir()
    mod_b.parent.mkdir()
    mod_a.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Admin", callback_data="adm")]])
""",
        encoding="utf-8",
    )
    mod_b.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="User", callback_data="usr")]])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert isinstance(parser.keyboards, KeyboardStore)
    assert "menu_kb" in parser.keyboards
    assert len(list(parser.keyboards.values())) >= 2
    assert set(parser.keyboards.keys()) == {k for k, _ in parser.keyboards.items()}
    assert parser.keyboards.get("missing_kb") is None
    with pytest.raises(KeyError):
        _ = parser.keyboards["missing_kb"]


def test_ast_parser_public_properties_delegate_to_state():
    parser = AstParser()

    assert parser.nodes is parser.state.nodes
    assert parser.module_keyboards is parser.state.module_keyboards
    assert parser.keyboard_param_defaults is parser.state.keyboard_param_defaults
    assert parser.module_param_defaults is parser.state.module_param_defaults
    assert parser.keyboard_aliases is parser.state.keyboard_aliases
    assert parser.module_keyboard_aliases is parser.state.module_keyboard_aliases
    assert parser.screen_aliases is parser.state.screen_aliases
    assert parser.hub_return_nodes is parser.state.hub_return_nodes
    assert parser.global_constants is parser.state.global_constants
    assert parser.module_constants is parser.state.module_constants
    assert parser.custom_emoji_ids is parser.state.custom_emoji_ids
    assert parser.registered_menu_commands is parser.state.registered_menu_commands
    assert parser.has_set_my_commands is parser.state.has_set_my_commands
    assert parser.skipped_files is parser.state.skipped_files
    assert parser.parsed_files is parser.state.parsed_files

    parser.has_set_my_commands = True
    assert parser.state.has_set_my_commands is True

    custom_aliases = {"cmd:/a": "cb:a"}
    parser.screen_aliases = custom_aliases
    assert parser.state.screen_aliases is custom_aliases


def test_reset_clears_keyboard_fn_defs_cache(tmp_path: Path):
    file_a = tmp_path / "kb_mod.py"
    file_a.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def item_kb(prefix: str = "old"):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Open", callback_data=f"{prefix}:1")]]
    )
""",
        encoding="utf-8",
    )
    file_b = tmp_path / "other.py"
    file_b.write_text(
        """
VALUE = 1
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(file_a)
    assert any(name == "item_kb" for _path, name in parser.keyboard_parser._keyboard_fn_defs)

    parser.parse_file(file_b, reset=True)
    assert parser.keyboard_parser._keyboard_fn_defs == {}

    # Overwriting the exact same path must not resurrect stale AST definitions either.
    parser.parse_file(file_a, reset=True)
    assert any(name == "item_kb" for _path, name in parser.keyboard_parser._keyboard_fn_defs)
    file_a.write_text("VALUE = 2\n", encoding="utf-8")
    parser.parse_file(file_a, reset=True)
    assert parser.keyboard_parser._keyboard_fn_defs == {}


def test_dispatch_result_toast_classification_does_not_leak_between_handlers(tmp_path: Path):
    bot_file = tmp_path / "bot.py"
    bot_file.write_text(
        """
from aiogram import F, Router

router = Router()

@router.callback_query(F.data == "notify")
async def on_notify(call):
    await call.answer("Saved!", show_alert=True)

@router.callback_query(F.data == "silent_work")
async def on_silent_work(call):
    await do_background_work(call.from_user.id)

@router.callback_query(F.data == "screen")
async def on_screen(call):
    await call.message.answer("Screen body")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    assert not hasattr(parser.dispatch_parser, "last_is_toast_only")
    assert parser.nodes["cb:notify"].node_type == "popup"
    assert parser.nodes["cb:notify"].is_alert is True
    assert parser.nodes["cb:silent_work"].node_type == "callback"
    assert parser.nodes["cb:silent_work"].is_alert is False
    assert parser.nodes["cb:screen"].node_type == "callback"
    assert parser.nodes["cb:screen"].is_alert is False

    tree = ast.parse(bot_file.read_text(encoding="utf-8"), filename=str(bot_file))
    notify_fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "on_notify")
    result = parser.dispatch_parser.find_message_dispatch(notify_fn.body, bot_file)
    assert isinstance(result, DispatchResult)
    assert result.is_toast_only is True
    assert result.text == "Saved!"


def test_build_bot_map_exposes_discovered_callbacks_and_no_sources(tmp_path: Path):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_parser = AstParser()
    empty_parser.parse_dir(empty_dir)
    empty_map = build_bot_map(empty_parser, empty_dir)
    assert any(issue.issue_type == "no_sources" for issue in empty_map.issues)

    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    (bot_dir / "main.py").write_text(
        """
from aiogram import F, Router
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Missing", callback_data="ghost")]])

@router.callback_query(F.data == "home")
async def home(call):
    await call.message.answer("Home", reply_markup=menu_kb())
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(bot_dir)
    assert parser.discovered_callbacks is parser.state.discovered_callbacks
    with pytest.raises(AttributeError):
        parser.discovered_callbacks = set()  # type: ignore[misc]
    bot_map = build_bot_map(parser, bot_dir)
    assert any(issue.issue_type == "dead_end" and "ghost" in issue.message for issue in bot_map.issues)


def test_scoped_mapping_helpers_handle_stem_collision_and_bootstrap_none(tmp_path: Path):
    state = AstParseState()
    state.bootstrap_constant_keys.add("ICON")
    state.global_constants["ICON"] = "global-icon"
    state.global_callback_prefixes["SharedCB"] = "global"
    state.global_callback_fields["SharedCB"] = ("id",)

    unique_real = tmp_path / "pkg" / "unique.py"
    unique_alias = tmp_path / "other" / "unique.py"
    state.stem_to_files["unique"] = {str(unique_real)}
    state.module_constants[str(unique_real)] = {"ICON": None, "TITLE": "Unique"}
    state.module_callback_prefixes[str(unique_real)] = {"UniqueCB": "uniq"}
    state.module_callback_fields[str(unique_real)] = {"UniqueCB": ("item",)}

    assert get_constants_for_file(state, unique_alias) == {"ICON": "global-icon", "TITLE": "Unique"}
    assert get_callback_prefixes_for_file(state, unique_alias) == {"SharedCB": "global", "UniqueCB": "uniq"}
    assert get_callback_fields_for_file(state, unique_alias) == {"SharedCB": ("id",), "UniqueCB": ("item",)}

    dup_a = tmp_path / "a" / "shared.py"
    dup_b = tmp_path / "b" / "shared.py"
    dup_missing = tmp_path / "c" / "shared.py"
    state.stem_to_files["shared"] = {str(dup_a), str(dup_b)}
    state.module_constants[str(dup_a)] = {"TITLE": "A"}
    state.module_constants[str(dup_b)] = {"TITLE": "B"}
    state.module_callback_prefixes[str(dup_a)] = {"DupCB": "a"}
    state.module_callback_fields[str(dup_a)] = {"DupCB": ("x",)}

    assert get_constants_for_file(state, dup_a) == {"ICON": "global-icon", "TITLE": "A"}
    assert get_constants_for_file(state, dup_missing) == {"ICON": "global-icon"}
    assert get_callback_prefixes_for_file(state, dup_missing) == {"SharedCB": "global"}
    assert get_callback_fields_for_file(state, dup_missing) == {"SharedCB": ("id",)}


def test_find_module_files_and_handlers_do_not_leak_across_packages(tmp_path: Path):
    from tg_flowmap.sast.parse_state import find_module_files, resolve_handler_function

    state = AstParseState()
    bot_utils = tmp_path / "bot" / "utils.py"
    caller = tmp_path / "bot" / "main.py"
    fn = ast.parse("def start(): pass").body[0]
    state.stem_to_files["utils"] = {str(bot_utils)}
    state.global_functions["start"] = (fn, bot_utils)
    state.file_imports[str(caller)] = {"start": "external_lib.utils.start", "ext": "external_lib.utils"}

    assert find_module_files(state, "external_lib.utils") == []
    assert find_module_files(state, "bot.utils") == [str(bot_utils)]
    assert resolve_handler_function(state, ast.parse("start", mode="eval").body, caller) is None
    assert resolve_handler_function(state, ast.parse("ext.start", mode="eval").body, caller) is None


def test_ast_bindings_invalidated_sentinel_and_depth_limit():
    from tg_flowmap.sast.ast_bindings import (
        MAX_BINDING_AST_DEPTH,
        ast_within_limit,
        merge_bindings,
        record_assign,
    )

    bindings: dict[str, list[ast.AST]] = {}
    for i in range(6):
        record_assign(ast.parse(f"x = {i}").body[0], bindings, append=True)
    assert len(bindings["x"]) == 0
    merge_bindings(bindings, {"x": [ast.Constant(999)]})
    assert len(bindings["x"]) == 0

    record_assign(ast.parse("a = 1").body[0], bindings, append=False)
    record_assign(ast.parse("a, b = 2, 3").body[0], bindings, append=False)
    assert len(bindings["a"]) == 0
    assert len(bindings["b"]) == 0

    deep = ast.parse("a" + ".a" * (MAX_BINDING_AST_DEPTH + 5), mode="eval").body
    assert ast_within_limit(deep) is False
