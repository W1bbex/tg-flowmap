"""Регрессионные тесты задачи #89 (Orphan Command Linting):
Детект незарегистрированных в set_my_commands slash-команд и команд меню без обработчиков.
"""

from pathlib import Path

from tg_flowmap.sast.parser import AstParser
from tg_flowmap.sast.analyzer import GraphAnalyzer


def test_orphan_command_detected_when_missing_from_set_my_commands(tmp_path: Path):
    """Команда /secret_admin есть в хэндлерах, но отсутствует в set_my_commands -> Issue warning."""
    code = """
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BotCommand

router = Router()

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("Start")

@router.message(Command("secret_admin"))
async def cmd_admin(msg):
    await msg.answer("Admin")

async def setup(bot):
    await bot.set_my_commands([
        BotCommand(command="start", description="Запуск бота"),
    ])
"""
    test_file = tmp_path / "bot_orphan.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    assert parser.has_set_my_commands is True
    assert "start" in parser.registered_menu_commands

    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    )
    bot_map = analyzer.build_map()

    orphan_issues = [i for i in bot_map.issues if i.issue_type == "orphan_command"]
    assert len(orphan_issues) == 1
    issue = orphan_issues[0]
    assert issue.severity == "warning"
    assert "/secret_admin" in issue.message
    assert "cmd:/secret_admin" in issue.node_id


def test_ghost_menu_command_without_handler_detected(tmp_path: Path):
    """Команда /ghost зарегистрирована в set_my_commands, но обработчика нет -> Issue error."""
    code = """
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BotCommand

router = Router()

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("Start")

async def setup(bot):
    await bot.set_my_commands([
        BotCommand(command="start", description="Запуск бота"),
        BotCommand(command="ghost", description="Мертвая ссылка в меню"),
    ])
"""
    test_file = tmp_path / "bot_ghost.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    )
    bot_map = analyzer.build_map()

    orphan_issues = [i for i in bot_map.issues if i.issue_type == "orphan_command"]
    ghost_issues = [i for i in bot_map.issues if i.issue_type == "ghost_command"]
    assert orphan_issues == []
    assert len(ghost_issues) == 1
    issue = ghost_issues[0]
    assert issue.severity == "error"
    assert "/ghost" in issue.message
    assert bot_map.stats["ghost_commands"] == 1
    assert bot_map.stats["orphan_commands"] == 0


def test_set_my_commands_with_variable_and_dicts(tmp_path: Path):
    """Корректный парсинг set_my_commands при передаче словарей или кортежей."""
    code = """
import telebot

bot = telebot.TeleBot("TOKEN")

@bot.message_handler(commands=['start', 'help'])
def start_help(message):
    bot.send_message(message.chat.id, "Hi")

COMMANDS = [
    {"command": "start", "description": "Start"},
    {"command": "help", "description": "Help"},
]
bot.set_my_commands(COMMANDS)
"""
    test_file = tmp_path / "bot_telebot.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    assert parser.has_set_my_commands is True
    assert "start" in parser.registered_menu_commands
    assert "help" in parser.registered_menu_commands

    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    )
    bot_map = analyzer.build_map()

    cmd_issues = [i for i in bot_map.issues if i.issue_type in ("orphan_command", "ghost_command")]
    assert len(cmd_issues) == 0


def test_no_false_positives_when_set_my_commands_absent(tmp_path: Path):
    """Если set_my_commands не вызывается, дефолтные тесты не ломаются."""
    code = """
from aiogram import Router
from aiogram.filters import Command

router = Router()

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("Start")
"""
    test_file = tmp_path / "bot_simple.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    assert parser.has_set_my_commands is False

    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    )
    bot_map = analyzer.build_map()

    cmd_issues = [i for i in bot_map.issues if i.issue_type in ("orphan_command", "ghost_command")]
    assert len(cmd_issues) == 0


def test_ast_parser_bot_command_list_variable(tmp_path: Path):
    """Verifies set_my_commands correctly extracts commands from variable lists."""
    bot_code = """
COMMANDS = [
    BotCommand("start", "Запуск бота"),
    BotCommand("help", "Помощь"),
]

async def on_startup(bot):
    await bot.set_my_commands(COMMANDS)
"""
    file_path = tmp_path / "bot_cmds.py"
    file_path.write_text(bot_code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(file_path)
    assert parser.has_set_my_commands is True
    assert "start" in parser.registered_menu_commands
    assert "help" in parser.registered_menu_commands


def test_duplicate_registered_command_handler_does_not_emit_orphan_warning(tmp_path: Path):
    code = """
from aiogram.filters import Command
from aiogram.types import BotCommand

@router.message(Command("start"))
async def cmd_start_a(msg):
    await msg.answer("Start A")

@router.message(Command("start"))
async def cmd_start_b(msg):
    await msg.answer("Start B")

async def setup(bot):
    await bot.set_my_commands([BotCommand(command="start", description="Start")])
"""
    file_path = tmp_path / "dup_cmd.py"
    file_path.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(file_path)
    assert "cmd:/start#2" in parser.nodes

    bot_map = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    ).build_map()
    assert not any(i.issue_type in ("orphan_command", "ghost_command") for i in bot_map.issues)


def test_mixed_commands_list_extracts_both_dict_and_bot_command(tmp_path: Path):
    code = """
from aiogram.types import BotCommand

COMMANDS = [
    {"command": "start", "description": "Start"},
    BotCommand(command="help", description="Help"),
]

async def setup(bot):
    await bot.set_my_commands(COMMANDS)
"""
    file_path = tmp_path / "mixed_cmds.py"
    file_path.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(file_path)

    assert "start" in parser.registered_menu_commands
    assert "help" in parser.registered_menu_commands


def test_ghost_command_rendered_in_markdown_and_cli_reports(tmp_path: Path, capsys):
    from tg_flowmap.cli import _print_sast_summary
    from tg_flowmap.sast.markdown_report import build_sast_markdown_report

    bot_file = tmp_path / "ghost_report.py"
    bot_file.write_text(
        '''
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import BotCommand

router = Router()

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("Start")

async def setup(bot):
    await bot.set_my_commands([
        BotCommand(command="start", description="Start"),
        BotCommand(command="ghost", description="Missing handler"),
    ])
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    bot_map = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    ).build_map()

    report = build_sast_markdown_report(bot_map, tmp_path)
    assert "**Команд без обработчика (Ghost Commands):** 1" in report
    assert "**[GHOST_COMMAND]**" in report

    _print_sast_summary(parser, bot_map, tmp_path)
    captured = capsys.readouterr()
    assert "Призрачных команд: 1" in captured.out
    assert "[GHOST_COMMAND]" in captured.out


def test_prefix_command_handler_satisfies_set_my_commands_and_strict(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    bot_file = tmp_path / "prefix_cmd.py"
    bot_file.write_text(
        '''
from aiogram import F, Router
from aiogram.types import BotCommand

router = Router()

@router.message(F.text.startswith("/he"))
async def help_prefix(msg):
    await msg.answer("Help")

async def setup(bot):
    await bot.set_my_commands([BotCommand(command="help", description="Help")])
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    bot_map = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
        definite_menu_commands=parser.definite_menu_commands,
    ).build_map()

    assert [i for i in bot_map.issues if i.issue_type in ("ghost_command", "orphan_command")] == []
    assert run_analysis(bot_file, strict=True) == 0


