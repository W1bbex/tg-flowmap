"""Tests for set_my_commands lexical scoping, branch handling, and command parser guards."""

from __future__ import annotations

import ast
from pathlib import Path

from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.parser import AstParser


def test_ast_parser_circular_commands_recursion_guard():
    """Verify parse_commands_list handles circular assignments without RecursionError."""
    tree = ast.parse("COMMANDS = COMMANDS\n")
    parser = AstParser()
    assign_node = tree.body[0].value
    parser.command_parser.parse_commands_list(assign_node, tree)
    assert isinstance(parser.registered_menu_commands, set)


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

