"""Tests for SAST parser orchestration, route extraction, consolidation, and graph linting."""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path

from tg_flowmap.core.models import Button, Keyboard, MessageNode
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.linter import is_callback_in_project_keyboards
from tg_flowmap.sast.parser import AstParser


def test_ast_parser_circular_commands_recursion_guard():
    """Verify parse_commands_list handles circular assignments without RecursionError."""
    tree = ast.parse("COMMANDS = COMMANDS\n")
    parser = AstParser()
    assign_node = tree.body[0].value
    parser.command_parser.parse_commands_list(assign_node, tree)
    assert isinstance(parser.registered_menu_commands, set)


def test_ast_parser_callback_query_in_list():
    """Verify decorator parser recognizes F.data.in_([...]) routes."""
    source = """
@router.callback_query(F.data.in_(["profile_view", "profile_edit"]))
async def handle_profile(call):
    await call.message.answer("Profile")
"""
    tree = ast.parse(source)
    func_node = tree.body[0]
    parser = AstParser()
    parser.route_extractor.inspect_decorated_handler(func_node, Path("handlers.py"))

    assert "cb:profile_view" in parser.nodes
    assert "cb:profile_edit" in parser.nodes


def test_aiogram3_routes_with_dots_and_slashes(tmp_path: Path):
    f = tmp_path / "bot_router.py"
    f.write_text(
        """
from aiogram import Router, F
from aiogram.types import CallbackQuery

router = Router()

@router.callback_query(F.data == "user.profile.edit")
async def edit_profile(call: CallbackQuery):
    pass

@router.callback_query(F.data.startswith("item/buy:"))
async def buy_item(call: CallbackQuery):
    pass
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert "cb:user.profile.edit" in parser.nodes
    assert "cb:item/buy:*" in parser.nodes


def test_ast_parser_route_conditions_constant_list(tmp_path: Path):
    f = tmp_path / "bot_routes.py"
    f.write_text(
        """
ACTIONS = ["confirm_action", "cancel_action"]

async def handler(call):
    if call.data in ACTIONS:
        await call.message.answer("Handled")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(f)
    assert "cb:confirm_action" in parser.nodes
    assert "cancel_action" in parser.nodes["cb:confirm_action"].aliases


def test_parse_file_records_oserror_in_skipped_files(tmp_path: Path):
    parser = AstParser()
    non_existent = tmp_path / "does_not_exist.py"
    parser.parse_file(non_existent)
    assert len(parser.skipped_files) == 1
    assert parser.skipped_files[0][0] == non_existent


def test_route_extractor_ignores_unresolved_dollar_constants(tmp_path: Path):
    (tmp_path / "bot.py").write_text(
        """
@router.callback_query()
async def legacy_router(call):
    if call.data == UNKNOWN_CONST:
        await call.message.answer("A")
    if call.data.startswith(UNKNOWN_PREFIX):
        await call.message.answer("B")
    match call.data:
        case UNKNOWN_CASE:
            await call.message.answer("C")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert not any(nid.startswith("cb:$") for nid in parser.nodes)


def test_message_decorator_with_callback_text_not_classified_as_callback(tmp_path: Path):
    (tmp_path / "msg.py").write_text(
        """
@dp.message(F.text == "press_callback")
async def on_text(message):
    await message.answer("Handled message")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert not any(nid.startswith("cb:") for nid in parser.nodes)


def test_linter_dangling_handler_does_not_match_unrelated_prefix_or_segment():
    assert is_callback_in_project_keyboards("cb:menu_settings", {"menu_close"}) is False
    assert is_callback_in_project_keyboards("cb:settings_help", {"settings"}) is False
    assert is_callback_in_project_keyboards("cb:settings", {"settings_help"}) is False
    assert is_callback_in_project_keyboards("cb:order:*", {"order:view"}) is True
    assert is_callback_in_project_keyboards("cb:order:edit", {"order:$item_id"}) is True

    kb = Keyboard(name="menu_kb", rows=[[Button(text="Close", callback_data="menu_close")]])
    nodes = {"cb:menu_settings": MessageNode(id="cb:menu_settings", title="menu_settings")}
    bot_map = GraphAnalyzer(nodes, {"menu_kb": kb}).build_map()
    dangling = [i for i in bot_map.issues if i.issue_type == "dangling_handler" and i.node_id == "cb:menu_settings"]
    assert len(dangling) == 1


def test_icons_json_parity_between_parse_file_and_parse_dir_and_corrupt_warning(tmp_path: Path, caplog):
    res_dir = tmp_path / "resources"
    res_dir.mkdir()
    (res_dir / "icons.json").write_text(json.dumps({"ICON_FIRE": "🔥"}), encoding="utf-8")

    handlers_dir = tmp_path / "handlers"
    handlers_dir.mkdir()
    bot_file = handlers_dir / "main.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

@router.message(Command("start"))
async def cmd_start(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=ICONS.get("ICON_FIRE", "*"), callback_data="go")
    ]])
    await message.answer(f"{ICONS.get('ICON_FIRE')} Ready", reply_markup=kb)
""",
        encoding="utf-8",
    )

    dir_parser = AstParser()
    dir_parser.parse_dir(tmp_path)
    file_parser = AstParser()
    file_parser.parse_file(bot_file)

    assert dir_parser.nodes["cmd:/start"].text_template == "🔥 Ready"
    assert file_parser.nodes["cmd:/start"].text_template == "🔥 Ready"
    assert dir_parser.nodes["cmd:/start"].keyboard.all_buttons()[0].text == "🔥"
    assert file_parser.nodes["cmd:/start"].keyboard.all_buttons()[0].text == "🔥"

    (res_dir / "icons.json").write_text("{broken json", encoding="utf-8")
    broken_parser = AstParser()
    with caplog.at_level(logging.WARNING, logger="tg_flowmap.sast.parser"):
        broken_parser.parse_file(bot_file)
    assert broken_parser.nodes["cmd:/start"].text_template == "* Ready"
    assert any("Failed to load" in rec.message for rec in caplog.records)


def test_module_icons_assignment_does_not_clobber_icons_json_for_other_files(tmp_path: Path):
    (tmp_path / "icons.json").write_text(json.dumps({"ICON_WATER": "💧"}), encoding="utf-8")
    (tmp_path / "aaa.py").write_text("ICONS = load_icons()\n", encoding="utf-8")
    (tmp_path / "ccc.py").write_text('ICONS = {"LOCAL": "⚡"}\n', encoding="utf-8")
    (tmp_path / "bbb.py").write_text(
        """
@router.message(Command("water"))
async def cmd_water(message):
    await message.answer(f"{ICONS.get('ICON_WATER')} Water")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert parser.nodes["cmd:/water"].text_template == "💧 Water"


def test_parse_dir_missing_path_and_parse_file_phase_isolation(tmp_path: Path, monkeypatch, caplog):
    missing = tmp_path / "does_not_exist"
    parser = AstParser()
    with caplog.at_level("WARNING"):
        parser.parse_dir(missing)
    assert parser.nodes == {}
    assert any(p == missing and "DirectoryNotFound" in msg for p, msg in parser.skipped_directories)

    sample = tmp_path / "sample.py"
    sample.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(parser.route_extractor, "extract_handlers", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    parser.parse_file(sample)
    assert any(p == sample and "RuntimeError: boom" in msg for p, msg in parser.skipped_files)
    assert sample not in parser.parsed_files


def test_text_triggers_match_message_text_and_actionless_callbackdata(tmp_path: Path):
    (tmp_path / "routes_extra.py").write_text(
        """
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

class MyCb(CallbackData, prefix="MyCb"):
    pass

@router.message(F.text == "hello")
async def on_hello(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Trigger", callback_data=MyCb().pack())]
    ])
    await message.answer("Hello!", reply_markup=kb)

@router.message()
async def on_match(message):
    match message.text:
        case "/about":
            await message.answer("About")

@router.callback_query(MyCb.filter())
async def on_my_cb(call):
    await call.message.edit_text("Handled", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Back", callback_data="back")]]
    ))
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert "txt:hello" in parser.nodes
    assert parser.nodes["txt:hello"].trigger_type == "text"
    assert "cmd:/about" in parser.nodes

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert any(e.from_node_id == "txt:hello" and e.to_node_id == "cb:MyCb:*" for e in bot_map.edges)
    dangling = [i for i in bot_map.issues if i.issue_type == "dangling_handler"]
    assert not any("MyCb" in i.message or "txt:hello" in i.message for i in dangling)


def test_callback_decorator_custom_filter_literal_not_extracted(tmp_path: Path):
    """Custom filter string literals must not produce phantom cb: routes."""
    (tmp_path / "filters.py").write_text(
        """
from aiogram import F, Router

router = Router()

@router.callback_query(RoleFilter("manager"))
async def handle_role_only(call):
    await call.message.answer("Role only")

@router.callback_query(F.data == "settings")
async def handle_settings(call):
    await call.message.answer("Settings")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert "cb:settings" in parser.nodes
    assert "cb:manager" not in parser.nodes


def test_ast_parser_node_collision_preserves_both_handlers(tmp_path: Path):
    """Node ID collision across modules preserves both handlers via suffixing."""
    (tmp_path / "a_handlers.py").write_text(
        """
from aiogram import F, Router
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

router = Router()

@router.callback_query(F.data == "open_menu")
async def open_menu_a(call):
    await call.message.edit_text(
        "Menu A",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Go", callback_data="open_menu")]]
        ),
    )
""",
        encoding="utf-8",
    )
    (tmp_path / "b_handlers.py").write_text(
        """
from aiogram import F, Router

router = Router()

@router.callback_query(F.data == "open_menu")
async def open_menu_b(call):
    await call.message.edit_text("Menu B")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert "cb:open_menu" in parser.nodes and "cb:open_menu#2" in parser.nodes
    assert parser.nodes["cb:open_menu"].text_template == "Menu A"
    assert parser.nodes["cb:open_menu#2"].text_template == "Menu B"

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    dangling = [i for i in bot_map.issues if i.issue_type == "dangling_handler"]
    assert not any("open_menu" in i.node_id for i in dangling)


def test_catch_all_callback_does_not_mask_dead_ends():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(
                name="menu_kb",
                rows=[
                    [Button(text="Valid", callback_data="valid_act")],
                    [Button(text="Broken", callback_data="non_existent_action")],
                ],
            ),
        ),
        "cb:valid_act": MessageNode(id="cb:valid_act", title="Valid Action"),
        "cb:*": MessageNode(id="cb:*", title="Catch All Fallback"),
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    dead_ends = [i for i in bot_map.issues if i.issue_type == "dead_end"]
    assert len(dead_ends) == 1
    assert "non_existent_action" in dead_ends[0].message


def test_emoji_variable_does_not_trigger_null_emoji_error():
    nodes = {
        "cb:test": MessageNode(
            id="cb:test",
            title="Emoji Test",
            keyboard=Keyboard(
                name="emoji_kb",
                rows=[[Button(text="Rocket", callback_data="launch", icon_custom_emoji_id="$ROCKET_EMOJI_ID")]],
            ),
        )
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    assert [i for i in bot_map.issues if i.issue_type == "null_emoji"] == []


def test_reply_keyboard_text_routing():
    nodes = {
        "cmd:/start": MessageNode(
            id="cmd:/start",
            title="Start",
            keyboard=Keyboard(name="main_reply", keyboard_type="reply", rows=[[Button(text="/help")]]),
        ),
        "cmd:/help": MessageNode(id="cmd:/help", title="Help Screen"),
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    edges = [e for e in bot_map.edges if e.from_node_id == "cmd:/start" and e.to_node_id == "cmd:/help"]
    assert len(edges) == 1 and edges[0].button_text == "/help"


def test_reply_keyboard_back_button_detection():
    nodes = {
        "cb:settings": MessageNode(
            id="cb:settings",
            title="Settings",
            keyboard=Keyboard(name="settings_reply", keyboard_type="reply", rows=[[Button(text="« Назад")]]),
        ),
        "cmd:/start": MessageNode(id="cmd:/start", title="Start Screen", aliases=["« Назад"]),
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    assert [i for i in bot_map.issues if i.issue_type == "missing_back" and i.node_id == "cb:settings"] == []


def test_underscore_callback_prefix_resolution():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(name="menu_kb", rows=[[Button(text="Купить 42", callback_data="buy_42")]]),
        ),
        "cb:buy_*": MessageNode(id="cb:buy_*", title="Buy Handler"),
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    edge = next(e for e in bot_map.edges if e.button_text == "Купить 42")
    assert edge.to_node_id == "cb:buy_*" and edge.status == "dynamic"


def test_start_command_not_hijacked_by_startswith(tmp_path: Path):
    p = tmp_path / "start_collision.py"
    p.write_text(
        '''
@dp.message(F.text.startswith("start_query:"))
async def on_search(message):
    await message.answer("Результаты поиска")

@dp.message(Command("start"))
async def real_start(message):
    await message.answer("Главное меню")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    assert parser.nodes["cmd:/start"].text_template == "Главное меню"


def test_bool_op_or_route_conditions(tmp_path: Path):
    p = tmp_path / "or_routes.py"
    p.write_text(
        '''
async def handle_callback(call):
    if call.data == "first_route" or call.data == "second_route":
        await call.message.edit_text("Экран маршрутов")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    node = parser.nodes["cb:first_route"]
    assert "second_route" in node.aliases

    analyzer = GraphAnalyzer(parser.nodes, {})
    assert analyzer._resolve_target("first_route") == ("cb:first_route", "ok")
    assert analyzer._resolve_target("second_route") == ("cb:first_route", "ok")


def test_screen_consolidation_runs_without_cb_menu(tmp_path: Path):
    p = tmp_path / "consolidate.py"
    p.write_text(
        '''
def settings_kb():
    return {"inline_keyboard": [[{"text": "Опция", "callback_data": "opt"}]]}

@dp.message(Command("settings"))
async def cmd_settings(message):
    await message.answer("Настройки", reply_markup=settings_kb())

@dp.callback_query(F.data == "settings_menu")
async def cb_settings(call):
    await call.message.edit_text("Настройки", reply_markup=settings_kb())
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    assert "cb:settings_menu" in parser.nodes
    assert "/settings" in parser.nodes["cb:settings_menu"].aliases
    assert "cmd:/settings" not in parser.nodes


def test_parser_state_leak_prevented(tmp_path: Path):
    p1 = tmp_path / "alpha.py"
    p2 = tmp_path / "beta.py"
    p1.write_text('@dp.message(Command("alpha"))\nasync def cmd_alpha(message):\n    await message.answer("Alpha")\n', encoding="utf-8")
    p2.write_text('@dp.message(Command("beta"))\nasync def cmd_beta(message):\n    await message.answer("Beta")\n', encoding="utf-8")

    parser = AstParser()
    parser.parse_file(p1)
    assert "cmd:/alpha" in parser.nodes and "cmd:/beta" not in parser.nodes

    parser.parse_file(p2)
    assert "cmd:/beta" in parser.nodes and "cmd:/alpha" not in parser.nodes


def test_if_router_command_detection_variations(tmp_path: Path):
    p = tmp_path / "if_routes.py"
    p.write_text(
        '''
async def message_router(message):
    text = message.text
    if message.text == "/help":
        await message.answer("Помощь по боту")
    elif text.lower() == "/start":
        await message.answer("Добро пожаловать")
    elif message.text.strip() == "otvet":
        await message.answer("Ответ на вопрос")
    elif "/settings" == msg.text:
        await message.answer("Настройки бота")
    elif message.text in ("/menu", "меню"):
        await message.answer("Главное меню")
    elif text.startswith("/calc"):
        await message.answer("Калькулятор")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)

    assert parser.nodes["cmd:/help"].node_type == "command"
    assert parser.nodes["cmd:/help"].text_template == "Помощь по боту"
    assert parser.nodes["cmd:/start"].node_type == "command"
    assert parser.nodes["txt:otvet"].trigger_type == "text"
    assert "otvet" in parser.nodes["txt:otvet"].aliases
    assert parser.nodes["cmd:/settings"].node_type == "command"
    assert "меню" in parser.nodes["cmd:/menu"].aliases
    assert parser.nodes["cmd:/calc"].node_type == "command"


def test_set_my_commands_resolves_lexical_scope_without_cross_function_leak(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    bot_file = tmp_path / "scoped_commands.py"
    bot_file.write_text(
        '''
from aiogram.types import BotCommand

async def preview_menu():
    commands = [BotCommand(command="preview_only", description="Preview")]
    return commands

async def setup_menu(bot):
    commands = [BotCommand(command="start", description="Start")]
    await bot.set_my_commands(commands)

@dp.message(Command("start"))
async def cmd_start(message):
    await message.answer("Привет")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert parser.registered_menu_commands == {"start"}
    assert "preview_only" not in parser.registered_menu_commands
    assert run_analysis(bot_file, strict=True) == 0


def test_set_my_commands_resolves_list_concatenation_and_star_unpack(tmp_path: Path):
    bot_file = tmp_path / "concat_commands.py"
    bot_file.write_text(
        '''
from aiogram.types import BotCommand, BotCommandScopeChat

client_commands = [BotCommand(command="start", description="Start")]
admin_commands = client_commands + [BotCommand(command="admin", description="Admin")]
full_commands = [*admin_commands, BotCommand(command="stats", description="Stats")]

async def configure(bot):
    await bot.set_my_commands(full_commands, scope=BotCommandScopeChat(chat_id=1))

@dp.message(Command("start"))
async def h_start(m): await m.answer("S")

@dp.message(Command("admin"))
async def h_admin(m): await m.answer("A")

@dp.message(Command("stats"))
async def h_stats(m): await m.answer("St")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert parser.registered_menu_commands == {"start", "admin", "stats"}
    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
    ).build_map()
    assert [i for i in bmap.issues if i.issue_type in ("orphan_command", "ghost_command")] == []


def test_set_my_commands_ambiguous_branch_downgrades_to_warning(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    bot_file = tmp_path / "ambiguous_commands.py"
    bot_file.write_text(
        '''
from aiogram.types import BotCommand

async def setup_menu(bot, is_beta: bool):
    if is_beta:
        commands = [BotCommand(command="beta_only", description="Beta")]
    else:
        commands = [BotCommand(command="start", description="Start")]
    await bot.set_my_commands(commands)

@dp.message(Command("start"))
async def h_start(m):
    await m.answer("OK")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert parser.ambiguous_menu_commands is True
    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
    ).build_map()
    ghost_errs = [i for i in bmap.issues if i.issue_type in ("orphan_command", "ghost_command") and i.severity == "error"]
    assert ghost_errs == []
    ghost_warnings = [i for i in bmap.issues if i.issue_type == "ghost_command" and i.severity == "warning"]
    assert len(ghost_warnings) == 1
    assert run_analysis(bot_file, strict=True) == 0


def test_connect_hub_returns_does_not_duplicate_existing_menu_edge():
    kb = Keyboard(name="menu_kb", rows=[[Button(text="Назад", callback_data="menu")]])
    nodes = {
        "cb:menu": MessageNode(id="cb:menu", title="Menu", keyboard=kb),
        "cb:settings_close": MessageNode(id="cb:settings_close", title="Close", keyboard=kb),
    }
    bmap = GraphAnalyzer(nodes, {"menu_kb": kb}, hub_return_nodes={"cb:settings_close"}).build_map()
    edges_to_menu = [
        e for e in bmap.edges if e.from_node_id == "cb:settings_close" and e.to_node_id == "cb:menu"
    ]
    assert len(edges_to_menu) == 1


def test_parse_dir_sorts_walk_order_for_deterministic_collision_ids(tmp_path: Path, monkeypatch):
    import os

    (tmp_path / "a_handlers.py").write_text(
        '''
from aiogram import F, Router

router = Router()

@router.callback_query(F.data == "open_menu")
async def open_menu_a(call):
    await call.message.edit_text("Menu A")
''',
        encoding="utf-8",
    )
    (tmp_path / "b_handlers.py").write_text(
        '''
from aiogram import F, Router

router = Router()

@router.callback_query(F.data == "open_menu")
async def open_menu_b(call):
    await call.message.edit_text("Menu B")
''',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        os,
        "walk",
        lambda _root, **_kw: [(str(tmp_path), [], ["b_handlers.py", "a_handlers.py"])],
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert parser.nodes["cb:open_menu"].text_template == "Menu A"
    assert parser.nodes["cb:open_menu#2"].text_template == "Menu B"


def test_set_my_commands_branch_override_ignores_stale_parent_list(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    bot_file = tmp_path / "override_cmds.py"
    bot_file.write_text(
        '''
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BotCommand

router = Router()

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("Hi")

async def setup_menu(bot, use_prod: bool):
    commands = [BotCommand(command="stale_preview", description="Stale")]
    if use_prod:
        commands = [BotCommand(command="start", description="Start")]
        await bot.set_my_commands(commands)
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert parser.registered_menu_commands == {"start"}
    assert parser.ambiguous_menu_commands is False
    assert run_analysis(bot_file, strict=True) == 0


def test_set_my_commands_resolves_local_command_var_and_skips_dynamic_var(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    bot_file = tmp_path / "local_var_bot_cmd.py"
    bot_file.write_text(
        '''
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BotCommand

router = Router()

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("Hi")

async def setup_local(bot):
    cmd_name = "start"
    await bot.set_my_commands([BotCommand(command=cmd_name, description="Start")])

async def setup_dynamic(bot, dyn_cmd):
    await bot.set_my_commands([BotCommand(command=dyn_cmd, description="Dyn")])
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert parser.registered_menu_commands == {"start"}
    assert parser.ambiguous_menu_commands is True
    assert run_analysis(bot_file, strict=True) == 0


def test_set_my_commands_else_sees_successful_try(tmp_path):
    source = tmp_path / "bot.py"
    source.write_text("""
async def setup(bot):
    try:
        menu = [BotCommand(command="expected", description="Expected")]
    except RuntimeError:
        return
    else:
        await bot.set_my_commands(menu)
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    assert parser.registered_menu_commands == {"expected"}


def test_set_my_commands_reads_closure_and_respects_parameter_shadowing(tmp_path):
    source = tmp_path / "bot.py"
    source.write_text("""
name = "global"
async def setup(bot, name):
    await bot.set_my_commands([BotCommand(command=name, description="Unknown")])
    menu = [BotCommand(command="outer", description="Outer")]

    async def nested():
        await bot.set_my_commands(menu)

    await nested()
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    assert parser.registered_menu_commands == {"outer"}
    assert parser.ambiguous_menu_commands is True


def test_set_my_commands_retains_assignment_time_values_after_reassignment(tmp_path):
    source = tmp_path / "bot.py"
    source.write_text("""
async def setup(bot):
    name = "first"
    command = BotCommand(command=name, description="Description")
    menu = [command]
    name = "wrong"
    menu = menu + [BotCommand(command="second", description="Second")]
    await bot.set_my_commands(menu)
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    assert parser.registered_menu_commands == {"first", "second"}


def test_dynamic_menu_entry_does_not_hide_definite_ghost_command(tmp_path):
    from tg_flowmap.cli import run_analysis

    source = tmp_path / "bot.py"
    source.write_text("""
async def setup(bot):
    await bot.set_my_commands([BotCommand(command="missing", description="Missing"), make_command()])
""", encoding="utf-8")

    assert run_analysis(source, strict=True) == 1


def test_set_my_commands_tracks_augassign_clear_and_append(tmp_path):
    from tg_flowmap.cli import run_analysis

    aug_file = tmp_path / "aug.py"
    aug_file.write_text("""
async def setup(bot):
    menu = []
    menu += [BotCommand(command="missing", description="M")]
    await bot.set_my_commands(menu)
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(aug_file)
    assert parser.registered_menu_commands == {"missing"}
    assert run_analysis(aug_file, strict=True) == 1

    mut_file = tmp_path / "mut.py"
    mut_file.write_text("""
@dp.message(Command("start"))
async def start(m):
    await m.answer("Start")

async def setup(bot):
    menu = [BotCommand(command="old", description="O")]
    menu.clear()
    menu.append(BotCommand(command="start", description="S"))
    await bot.set_my_commands(menu)
""", encoding="utf-8")
    parser2 = AstParser()
    parser2.parse_file(mut_file)
    assert parser2.registered_menu_commands == {"start"}
    assert run_analysis(mut_file, strict=True) == 0


def test_incomplete_coverage_on_empty_bot_vs_plain_python_library(tmp_path: Path):
    from tg_flowmap.cli import run_analysis
    from tg_flowmap.sast.markdown_report import build_sast_markdown_report

    ptb_dir = tmp_path / "ptb_empty"
    ptb_dir.mkdir()
    (ptb_dir / "bot.py").write_text(
        '''
from telegram.ext import Application, MessageHandler, filters

async def dynamic_dispatch(update, context):
    await update.message.reply_text("Hi")

def main():
    app = Application.builder().token("X").build()
    app.add_handler(MessageHandler(filters.ALL, dynamic_dispatch))
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(ptb_dir)
    assert parser.has_bot_signals is True
    assert len(parser.unparsed_registrations) == 1
    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        has_bot_signals=parser.has_bot_signals,
        unparsed_registrations=parser.unparsed_registrations,
    ).build_map()
    assert any(i.issue_type == "incomplete_coverage" for i in bmap.issues)
    md = build_sast_markdown_report(bmap, ptb_dir)
    assert "Дефектов и тупиков в навигации не обнаружено" not in md
    assert "карта экранов неполная" in md
    assert run_analysis(ptb_dir, strict=True) == 1

    ptb_with_menu = tmp_path / "ptb_with_menu"
    ptb_with_menu.mkdir()
    (ptb_with_menu / "bot.py").write_text(
        '''
from telegram import BotCommand
from telegram.ext import Application

def build_dynamic_handlers():
    return []

async def setup(app):
    await app.bot.set_my_commands([BotCommand("start", "Start"), BotCommand("help", "Help")])
    app.add_handlers(build_dynamic_handlers())
''',
        encoding="utf-8",
    )
    parser_menu = AstParser()
    parser_menu.parse_dir(ptb_with_menu)
    bmap_menu = GraphAnalyzer(
        parser_menu.nodes,
        parser_menu.keyboards,
        registered_commands=parser_menu.registered_menu_commands,
        has_set_my_commands=parser_menu.has_set_my_commands,
        ambiguous_menu_commands=parser_menu.ambiguous_menu_commands,
        definite_menu_commands=parser_menu.definite_menu_commands,
        has_bot_signals=parser_menu.has_bot_signals,
        unparsed_registrations=parser_menu.unparsed_registrations,
    ).build_map()
    ghosts = [i for i in bmap_menu.issues if i.issue_type == "ghost_command"]
    assert len(ghosts) == 2
    assert all(g.severity == "warning" for g in ghosts)

    lib_dir = tmp_path / "plain_lib"
    lib_dir.mkdir()
    (lib_dir / "math_utils.py").write_text(
        '''
def add(a: int, b: int) -> int:
    return a + b
''',
        encoding="utf-8",
    )
    parser_lib = AstParser()
    parser_lib.parse_dir(lib_dir)
    assert parser_lib.has_bot_signals is False
    bmap_lib = GraphAnalyzer(
        parser_lib.nodes,
        parser_lib.keyboards,
        has_bot_signals=parser_lib.has_bot_signals,
        unparsed_registrations=parser_lib.unparsed_registrations,
    ).build_map()
    assert not any(i.issue_type == "incomplete_coverage" for i in bmap_lib.issues)
    assert run_analysis(lib_dir, strict=True) == 0


def test_transparent_graph_metrics_separate_buttons_edges_and_unverified(tmp_path: Path, capsys):
    from tg_flowmap.cli import _print_sast_summary
    from tg_flowmap.sast.markdown_report import build_sast_markdown_report

    bot_file = tmp_path / "metrics_bot.py"
    bot_file.write_text(
        '''
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from unknown_ui import mystery_button

router = Router()

@router.message(CommandStart())
async def cmd_start(msg, ctx):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Open", callback_data="item:1")],
        [mystery_button(ctx)],
    ])
    await msg.answer("Start", reply_markup=kb)

@router.callback_query(F.data.startswith("item:"))
async def h_item_one(call):
    await call.message.edit_text("One")

@router.callback_query(F.data == "item:1")
async def h_item_exact(call):
    await call.message.edit_text("Exact")
''',
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()

    assert bmap.stats["total_nodes"] == 3
    assert bmap.stats["total_buttons"] == 2
    assert bmap.stats["unverified_buttons"] == 1
    assert bmap.stats["total_edges"] >= 2

    md = build_sast_markdown_report(bmap, bot_file)
    assert "**Всего кнопок (действий):** 2" in md
    assert f"**Всего переходов / связей (возможных целей):** {bmap.stats['total_edges']}" in md
    assert "**Непроверенных кнопок:** 1" in md

    _print_sast_summary(parser, bmap, bot_file)
    out = capsys.readouterr().out
    assert "Всего кнопок:      2" in out
    assert f"Всего связей:      {bmap.stats['total_edges']}" in out
    assert "Непроверенных:     1" in out


def test_command_parser_avoids_branch_blowup_and_skips_env_dirs(tmp_path: Path):
    import time

    # 25 sequential branch appends would produce 2^25 AST trees without capping & structural dedup
    branch_lines = [f"    if flag_{i}:\n        lines.append('item_{i}')" for i in range(25)]
    (tmp_path / "heavy_branches.py").write_text(
        "async def format_report(bot, flags):\n"
        "    lines = []\n"
        + "\n".join(branch_lines)
        + "\n    await bot.set_my_commands([])\n    return lines\n",
        encoding="utf-8",
    )
    (tmp_path / "env" / "lib" / "site-packages").mkdir(parents=True)
    (tmp_path / "env" / "lib" / "site-packages" / "huge_dep.py").write_text(
        "@dp.message(Command('ignored_dep'))\nasync def dep_handler(m):\n    pass\n",
        encoding="utf-8",
    )
    (tmp_path / "custom_venv").mkdir()
    (tmp_path / "custom_venv" / "pyvenv.cfg").write_text("home = C:/Python\n", encoding="utf-8")
    (tmp_path / "custom_venv" / "site_bot.py").write_text(
        "@dp.message(Command('ignored_venv'))\nasync def v_handler(m):\n    pass\n",
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    parser = AstParser()
    parser.parse_dir(tmp_path)
    elapsed = time.perf_counter() - t0

    assert elapsed < 2.0
    assert "cmd:/ignored_dep" not in parser.nodes
    assert "cmd:/ignored_venv" not in parser.nodes


def test_unresolved_callback_helper_call_does_not_emit_literal_dead_end(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    (tmp_path / "helper_cb.py").write_text(
        """
from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

def item_fields_kb(idx: int):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Edit Name", callback_data=make_item_field_callback(idx, "name")),
    ]])

@router.message(CommandStart())
async def start(message):
    await message.answer("Item", reply_markup=item_fields_kb(0))
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert not any(i.issue_type == "dead_end" for i in bmap.issues)
    assert any(e.status == "dynamic" for e in bmap.edges)
    assert run_analysis(tmp_path, strict=True) == 0


def test_aiogram2_callback_text_enum_scalar_helper_and_dangling_suppression(tmp_path: Path):
    (tmp_path / "aiogram2_enum_bot.py").write_text(
        """
from enum import Enum
from aiogram import Bot, Dispatcher, types

class HeaderCb(str, Enum):
    SUPPLIER = "hed:supplier"

PREFIX = "itm"

def make_item_cb(idx: int) -> str:
    return f"{PREFIX}:{idx}"

async def send_card(bot, chat_id):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(text="Bg", callback_data="bg:ping"))
    await bot.send_message(chat_id, "Card", reply_markup=kb)

@dp.message_handler(commands=["start"])
async def cmd_start(msg):
    btns = [
        types.InlineKeyboardButton(text="Go", callback_data="go_next"),
        types.InlineKeyboardButton(text="Hdr", callback_data=HeaderCb.SUPPLIER.value),
        types.InlineKeyboardButton(text="Itm", callback_data=make_item_cb(1)),
    ]
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(*btns)
    await msg.answer("Start", reply_markup=kb)

@dp.callback_query_handler(text="go_next", state="*")
async def on_go(call):
    await call.answer("Next")

@dp.callback_query_handler(text=HeaderCb.SUPPLIER.value)
async def on_hdr(call):
    await call.answer("Hdr")

@dp.callback_query_handler(text_startswith="itm:")
async def on_itm(call):
    await call.answer("Itm")

@dp.callback_query_handler(text="bg:ping")
async def on_bg(call):
    await call.answer("Bg")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert {"cmd:/start", "cb:go_next", "cb:hed:supplier", "cb:itm:*", "cb:bg:ping"} <= set(parser.nodes)

    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        discovered_callbacks=parser.state.discovered_callbacks,
        unparsed_registrations=parser.unparsed_registrations,
    ).build_map()
    edges = {(e.from_node_id, e.to_node_id) for e in bmap.edges}
    assert ("cmd:/start", "cb:go_next") in edges
    assert ("cmd:/start", "cb:hed:supplier") in edges
    assert ("cmd:/start", "cb:itm:*") in edges
    assert [i for i in bmap.issues if i.issue_type == "dangling_handler"] == []

    # Incomplete coverage / unverified button suppresses false dangling_handler claims
    inc_dir = tmp_path / "incomplete_dir"
    inc_dir.mkdir()
    (inc_dir / "inc_bot.py").write_text(
        """
from aiogram import F, Router
from external_ui import mystery_btn
router = Router()

@router.message(CommandStart())
async def start_inc(msg):
    await msg.answer("Hi", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[mystery_btn()]]))

@router.callback_query(F.data == "hidden_cb")
async def on_hidden(call):
    await call.answer("Hidden")
""",
        encoding="utf-8",
    )
    inc_parser = AstParser()
    inc_parser.parse_dir(inc_dir)
    inc_map = GraphAnalyzer(
        inc_parser.nodes,
        inc_parser.keyboards,
        discovered_callbacks=inc_parser.state.discovered_callbacks,
        unparsed_registrations=inc_parser.unparsed_registrations,
    ).build_map()
    assert [i for i in inc_map.issues if i.issue_type == "dangling_handler"] == []


def test_callback_too_long_with_placeholders_is_warning_while_static_overflow_is_error(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    (tmp_path / "cb_len.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

class AcancelCb(CallbackData, prefix="acancel"):
    action: str
    appointment_id: int
    source: str
    mode: str = "cancel"
    reminder_kind: str = ""

@router.message(CommandStart())
async def start(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=i18n.get("skip"),
            callback_data=AcancelCb(
                action="skip_reason",
                appointment_id=appointment_id,
                source=source,
                mode="cancel",
                reminder_kind=reminder_kind,
            ).pack(),
        )
    ]])
    await message.answer("Cancel", reply_markup=kb)

@router.callback_query(AcancelCb.filter())
async def on_cancel(call):
    await call.answer("ok")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    cb_long = [i for i in bmap.issues if i.issue_type == "callback_too_long"]
    assert len(cb_long) == 1
    assert cb_long[0].severity == "warning"
    assert run_analysis(tmp_path, strict=True) == 0

    static_dir = tmp_path / "static_overflow"
    static_dir.mkdir()
    (static_dir / "bad.py").write_text(
        """
from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

@router.message(CommandStart())
async def start(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Too long", callback_data="x" * 70)
    ]])
    await message.answer("Hi", reply_markup=kb)
""",
        encoding="utf-8",
    )
    p2 = AstParser()
    p2.parse_dir(static_dir)
    bm2 = GraphAnalyzer(p2.nodes, p2.keyboards).build_map()
    assert [i.severity for i in bm2.issues if i.issue_type == "callback_too_long"] == ["error"]


def test_dynamic_back_callbacks_fsm_reply_disambiguation_and_duplicate_filtering(tmp_path: Path):
    (tmp_path / "bot.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

router = Router()

class EditFlow(StatesGroup):
    name = State()
    time = State()

def main_reply():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Edit")], [KeyboardButton(text="❌ Cancel")]])

def cancel_reply():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Cancel")]])

def compress_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("yes"), callback_data="schcfm:1:yes")],
        [InlineKeyboardButton(text=t("no"), callback_data="schcfm:1:no")],
    ])

def dismiss_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t("ok"), callback_data="hub:dismiss")]])

@router.message(CommandStart())
async def start(message):
    await message.answer("Main", reply_markup=main_reply())

@router.message(Command("compress"))
@router.message(F.text == "Compress")
async def compress(message):
    await message.answer("Compress", reply_markup=compress_kb())

@router.callback_query(F.data == "hub:dismiss")
async def on_dismiss(call):
    await call.answer("Closed")

@router.callback_query(F.data.startswith("schcfm:"))
async def on_confirm(call):
    await call.answer("Saved", reply_markup=dismiss_kb())

@router.message(F.text == "❌ Cancel")
async def global_cancel(message):
    await message.answer("Cancelled", reply_markup=main_reply())

@router.message(StateFilter(EditFlow.name), F.text)
async def edit_name(message):
    if message.text == "❌ Cancel":
        await message.answer("Back", reply_markup=main_reply())

@router.message(StateFilter(EditFlow.time), F.text)
async def edit_time(message):
    if message.text == "❌ Cancel":
        await message.answer("Back", reply_markup=main_reply())

@router.message(F.text == "Edit")
async def on_edit(message):
    await message.answer("Enter", reply_markup=cancel_reply())
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()

    assert not [i for i in bmap.issues if i.issue_type == "ambiguous_reply_route"]
    assert not [i for i in bmap.issues if i.issue_type == "duplicate_screen"]
    assert not [i for i in bmap.issues if i.issue_type == "missing_back"]


def test_incomplete_coverage_ignores_lifecycle_non_nav_ptb_and_one_way_senders(tmp_path: Path):
    # 1. aiogram lifecycle + helper + PTB non-navigation handlers
    app_dir = tmp_path / "real_app"
    app_dir.mkdir()
    (app_dir / "bot.py").write_text(
        """
from aiogram import Dispatcher
from telegram import Update
from telegram.ext import Application, CommandHandler, InlineQueryHandler, MessageHandler, TypeHandler, filters

async def on_startup(): pass
async def on_shutdown(): pass
async def track_user(update, context): pass
async def on_photo(update, context): pass
async def on_text(update, context): pass
async def on_inline(update, context): pass
async def cmd_start(update, context):
    await update.message.reply_text("Hi")

def wire(dp: Dispatcher, app: Application):
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    helpers.commands.register(dp)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(TypeHandler(Update, track_user))
    app.add_handler(InlineQueryHandler(on_inline))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
""",
        encoding="utf-8",
    )
    p1 = AstParser()
    p1.parse_dir(app_dir)
    assert p1.unparsed_registrations == []
    bm1 = GraphAnalyzer(
        p1.nodes,
        p1.keyboards,
        has_bot_signals=p1.has_bot_signals,
        unparsed_registrations=p1.unparsed_registrations,
    ).build_map()
    assert not [i for i in bm1.issues if i.issue_type == "incomplete_coverage"]

    # 2. Pure UI helper library without handlers/routers/dispatchers
    lib_dir = tmp_path / "ui_helper_lib"
    lib_dir.mkdir()
    (lib_dir / "board.py").write_text(
        """
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

def build_board():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="A1", callback_data="cell:a1")]])
""",
        encoding="utf-8",
    )
    p2 = AstParser()
    p2.parse_dir(lib_dir)
    assert p2.has_bot_signals is False
    bm2 = GraphAnalyzer(
        p2.nodes,
        p2.keyboards,
        has_bot_signals=p2.has_bot_signals,
        unparsed_registrations=p2.unparsed_registrations,
    ).build_map()
    assert not [i for i in bm2.issues if i.issue_type == "incomplete_coverage"]

    # 3. One-way notifier sending messages via Bot without any incoming handlers
    notifier_dir = tmp_path / "notifier"
    notifier_dir.mkdir()
    (notifier_dir / "rss.py").write_text(
        """
from telegram import Bot

async def push_feed():
    bot = Bot("TOKEN")
    await bot.send_message(chat_id=1, text="News")
""",
        encoding="utf-8",
    )
    p3 = AstParser()
    p3.parse_dir(notifier_dir)
    assert p3.has_bot_signals is False
    bm3 = GraphAnalyzer(
        p3.nodes,
        p3.keyboards,
        has_bot_signals=p3.has_bot_signals,
        unparsed_registrations=p3.unparsed_registrations,
    ).build_map()
    assert not [i for i in bm3.issues if i.issue_type == "incomplete_coverage"]


def test_literal_65b_callbacks_with_stars_or_dollars_fail_strict(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    bot_file = tmp_path / "lit_65.py"
    bot_file.write_text(
        """
from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()
STATIC_STAR = "a" * 64 + "*"
STATIC_DOLLAR = "b" * 60 + "$fake"

@router.message(CommandStart())
async def start(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="ConstStar", callback_data="x" * 64 + "*")],
        [InlineKeyboardButton(text="ConstDollar", callback_data="y" * 61 + "$var")],
        [InlineKeyboardButton(text="VarStar", callback_data=STATIC_STAR)],
        [InlineKeyboardButton(text="VarDollar", callback_data=STATIC_DOLLAR)],
        [InlineKeyboardButton(text="FstrDollar", callback_data=f"{'z' * 61}$lit")],
    ])
    await message.answer("Hi", reply_markup=kb)
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    len_issues = [i for i in bmap.issues if i.issue_type == "callback_too_long"]
    assert len(len_issues) == 5
    assert all(i.severity == "error" for i in len_issues)
    assert run_analysis(tmp_path, strict=True) == 1


def test_request_buttons_are_unverified_not_dead_end(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    (tmp_path / "req.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, KeyboardButtonPollType, KeyboardButtonRequestUsers, ReplyKeyboardMarkup

router = Router()

@router.message(CommandStart())
async def start(message):
    kb = ReplyKeyboardMarkup(keyboard=[[
        KeyboardButton(text="Локация", request_location=True),
        KeyboardButton(text="Контакт", request_contact=True),
        KeyboardButton(text="Опрос", request_poll=KeyboardButtonPollType(type="quiz")),
        KeyboardButton(text="Выбор", request_user=KeyboardButtonRequestUsers(request_id=1)),
    ]], resize_keyboard=True)
    await message.answer("Share", reply_markup=kb)

@router.message(F.text == "Локация")
async def decoy_text(message):
    await message.answer("Must not link request button by text")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    btns = parser.nodes["cmd:/start"].keyboard.all_buttons()
    assert [b.request_kind for b in btns] == ["location", "contact", "poll", "user"]
    assert all(b.unverified is True for b in btns)

    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert not [i for i in bmap.issues if i.issue_type == "dead_end"]
    assert not [e for e in bmap.edges if e.from_node_id == "cmd:/start" and e.to_node_id == "txt:Локация"]
    assert bmap.stats["unverified_buttons"] == 4
    assert run_analysis(tmp_path, strict=True) == 0


def test_exact_text_route_and_duplicate_screen_text_awareness(tmp_path: Path):
    (tmp_path / "bot.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, MessageHandler, filters

router = Router()

def shared_admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Раздел", callback_data="sec")]])

async def setup(bot, app: Application):
    await bot.set_my_commands([BotCommand("help", "Help"), BotCommand("missing", "Missing")])
    app.add_handler(MessageHandler(filters.Text("/help"), on_help))

async def on_help(update, context):
    await update.message.reply_text("Help text")

@router.message(F.text == "/admin")
async def admin_home(message):
    await message.answer("Панель администратора", reply_markup=shared_admin_kb())

@router.message(F.text == "/block")
async def admin_block(message):
    await message.answer("Выберите пользователя для блокировки", reply_markup=shared_admin_kb())

@router.message(Command("dup_a"))
async def dup_a(message):
    await message.answer("Одинаковый экран", reply_markup=shared_admin_kb())

@router.message(Command("dup_b"))
async def dup_b(message):
    await message.answer("Одинаковый экран", reply_markup=shared_admin_kb())

@router.callback_query(lambda c: c.data == "sec")
async def on_sec(call):
    await call.answer("ok")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    ).build_map()
    ghost_ids = {i.node_id for i in bmap.issues if i.issue_type == "ghost_command"}
    assert "cmd:/help" not in ghost_ids
    assert "cmd:/missing" in ghost_ids
    dups = [i for i in bmap.issues if i.issue_type == "duplicate_screen"]
    assert len(dups) == 1
    assert "Одинаковый экран" not in dups[0].message or ("/dup_a" in dups[0].message and "/admin" not in dups[0].message)
    assert "/admin" not in dups[0].message and "/block" not in dups[0].message


def test_topological_missing_back_multi_branch_dispatch_and_render_tuple_unpacking(tmp_path: Path):
    (tmp_path / "nail_patterns.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

router = Router()

def back_to_admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Панель администратора", callback_data="admin:menu")]])

async def _render_schedule_view(day: str):
    kb = InlineKeyboardBuilder()
    kb.button(text="Слот 10:00", callback_data="slot:10")
    kb.button(text="Панель администратора", callback_data="admin:menu")
    return f"Расписание на {day}", kb.as_markup()

@router.message(CommandStart())
async def start(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Админ", callback_data="admin:menu"),
        InlineKeyboardButton(text="Тупик-экран", callback_data="leaf:dead"),
    ]])
    await message.answer("Start", reply_markup=kb)

@router.callback_query(F.data == "admin:menu")
async def admin_menu(call):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Услуги", callback_data="admin:services")],
        [InlineKeyboardButton(text="Расписание", callback_data="admin:schedule_today")],
        [InlineKeyboardButton(text="Запись вручную", callback_data="admin:manual_book")],
    ])
    await call.message.edit_text("Админ", reply_markup=kb)

@router.callback_query(F.data == "admin:services")
async def admin_services(call):
    await call.message.edit_text("Список услуг", reply_markup=back_to_admin_kb())

@router.callback_query(F.data == "admin:schedule_today")
async def cb_schedule_today(call):
    text, kb = await _render_schedule_view("today")
    await call.message.edit_text(text, reply_markup=kb)

@router.callback_query(F.data == "admin:manual_book")
async def admin_manual_book(call, slots=True):
    if not slots:
        retry_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Выбрать другую дату", callback_data="admin:menu")]])
        await call.message.edit_text("Нет слотов", reply_markup=retry_kb)
        return
    main_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="12:00", callback_data="slot:12")],
        [InlineKeyboardButton(text="Назад к датам", callback_data="admin:services")],
    ])
    await call.message.edit_text("Выберите время", reply_markup=main_kb)

@router.callback_query(F.data == "leaf:dead")
async def leaf_dead(call):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Глубже", callback_data="slot:10")]])
    await call.message.edit_text("Leaf", reply_markup=kb)

@router.callback_query(F.data.startswith("slot:"))
async def on_slot(call):
    await call.answer("chosen")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    sched = parser.nodes["cb:admin:schedule_today"]
    assert sched.keyboard is not None
    assert [b.callback_data for b in sched.keyboard.all_buttons()] == ["slot:10", "admin:menu"]
    assert "Расписание на" in sched.text_template

    manual = parser.nodes["cb:admin:manual_book"]
    assert manual.keyboard is not None
    manual_cbs = {b.callback_data for b in manual.keyboard.all_buttons()}
    assert {"admin:menu", "slot:12", "admin:services"} <= manual_cbs

    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    missing_backs = {i.node_id for i in bmap.issues if i.issue_type == "missing_back"}
    assert "cb:admin:services" not in missing_backs
    assert "cb:admin:schedule_today" not in missing_backs
    assert "cb:admin:manual_book" not in missing_backs
    assert "cb:leaf:dead" in missing_backs

