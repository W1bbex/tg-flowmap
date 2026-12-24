from __future__ import annotations

from pathlib import Path
from textwrap import indent

import pytest

from tg_flowmap.cli import run_analysis
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.parser import AstParser


def test_anon_chat_mixed_or_filters_and_aiogram_register(tmp_path: Path):
    (tmp_path / "handlers.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import Command, CommandStart, invert_f, and_f, or_f

router = Router()

class FText:
    def __init__(self, key):
        self.key = key

class CustomCbFilter:
    pass

async def start_handler(message):
    await message.answer("Добро пожаловать")

@router.message(or_f(Command("search"), FText("search")))
async def search_handler(message):
    await message.answer("Ищем собеседника")

@router.message(or_f(Command("cancel"), FText("cancel")))
async def cancel_handler(message):
    await message.answer("Поиск отменён")

@router.message(or_f(Command("leave"), FText("leave")))
async def leave_handler(message):
    await message.answer("Диалог завершён")

@router.message(Command("next"))
async def next_handler(message):
    await message.answer("Следующий")

@router.callback_query(or_f(F.data == "go", CustomCbFilter()))
async def cb_go(call):
    await call.answer("Поехали")

@router.message(and_f(Command("a"), Command("b")))
async def impossible_and(message):
    await message.answer("Never")

@router.message(invert_f(Command("x") | CustomCbFilter()))
async def inverted_or(message):
    await message.answer("Inverted")
""",
        encoding="utf-8",
    )
    (tmp_path / "main.py").write_text(
        """
from aiogram import Dispatcher
from aiogram.filters import CommandStart
from handlers import router, start_handler

def setup(dp: Dispatcher):
    router.message.register(start_handler, CommandStart())
    dp.include_router(router)
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    for cmd in ("cmd:/start", "cmd:/search", "cmd:/cancel", "cmd:/leave", "cmd:/next"):
        assert cmd in parser.nodes
    assert parser.nodes["cmd:/start"].text_template == "Добро пожаловать"
    assert parser.nodes["cmd:/search"].has_partial_filter is True
    assert parser.nodes["cmd:/next"].has_partial_filter is False
    assert "cb:go" in parser.nodes
    assert parser.nodes["cb:go"].has_partial_filter is True
    assert "cmd:/a" not in parser.nodes
    assert "cmd:/b" not in parser.nodes
    assert "cmd:/x" not in parser.nodes
    assert parser.unparsed_registrations == []


def test_recipes_ptb_conversation_handler_with_callbacks_and_reply_text(tmp_path: Path):
    (tmp_path / "app.py").write_text(
        """
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ConversationHandler

CHOOSING, TYPING = range(2)
ONE, TWO = map(str, range(2))

async def start(update, context):
    keyboard = [
        [
            InlineKeyboardButton("Recipe 1", callback_data=ONE),
            InlineKeyboardButton("Recipe 2", callback_data=TWO),
        ]
    ]
    await update.message.reply_text("Choose recipe:", reply_markup=InlineKeyboardMarkup(keyboard))
    return CHOOSING

async def choose_one(update, context):
    await update.callback_query.edit_message_text("First recipe details")
    return ConversationHandler.END

async def choose_two(update, context):
    await update.callback_query.edit_message_text("Second recipe details")
    return ConversationHandler.END

async def done(update, context):
    await update.message.reply_text("Bye")
    return ConversationHandler.END

def main():
    app = Application.builder().token("X").build()
    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            CHOOSING: [
                CallbackQueryHandler(choose_one, pattern="^" + str(ONE) + "$"),
                CallbackQueryHandler(choose_two, pattern="^" + str(TWO) + "$"),
            ]
        },
        fallbacks=[CommandHandler("done", done)],
    )
    app.add_handler(conv)
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert "cmd:/start" in parser.nodes
    assert "cmd:/done" in parser.nodes
    assert parser.nodes["cmd:/start"].keyboard is not None
    assert "cb:re:^0$" in parser.nodes
    assert "cb:re:^1$" in parser.nodes
    assert parser.unparsed_registrations == []

    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        has_bot_signals=parser.has_bot_signals,
        unparsed_registrations=parser.unparsed_registrations,
    ).build_map()
    start_targets = {e.to_node_id for e in bmap.edges if e.from_node_id == "cmd:/start"}
    assert start_targets == {"cb:re:^0$", "cb:re:^1$"}
    assert not [i for i in bmap.issues if i.issue_type == "dead_end"]
    assert run_analysis(tmp_path, strict=True) == 0


def test_mau_mau_ptb_multi_module_commands_and_debug_separation(tmp_path: Path):
    (tmp_path / "config.py").write_text("DEBUG = False\n", encoding="utf-8")
    (tmp_path / "simple_commands.py").write_text(
        """
from telegram.ext import CommandHandler

async def start(u, c):
    await u.message.reply_text("Welcome")

async def help_cmd(u, c):
    await u.message.reply_text("Help")

async def source(u, c):
    await u.message.reply_text("Source")

async def news(u, c):
    await u.message.reply_text("News")

async def stats(u, c):
    await u.message.reply_text("Stats")

def register_simple(dp):
    for cmd, fn in [
        ("start", start),
        ("help", help_cmd),
        ("source", source),
        ("news", news),
        ("stats", stats),
    ]:
        dp.add_handler(CommandHandler(cmd, fn))
""",
        encoding="utf-8",
    )
    (tmp_path / "settings.py").write_text(
        """
from telegram.ext import CommandHandler

async def settings_cmd(u, c):
    await u.message.reply_text("Settings")

def register_settings(dp):
    dp.add_handler(CommandHandler("settings", settings_cmd))
""",
        encoding="utf-8",
    )
    (tmp_path / "bot.py").write_text(
        """
import config
from telegram import BotCommand
from telegram.ext import Application, CommandHandler

async def generic_cb(u, c):
    await u.message.reply_text("OK")

async def setup_menu(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Start"),
        BotCommand("help", "Help"),
        BotCommand("new", "New game"),
        BotCommand("join", "Join"),
        BotCommand("leave", "Leave"),
        BotCommand("kick", "Kick"),
        BotCommand("open", "Open"),
        BotCommand("close", "Close"),
        BotCommand("kill", "Kill"),
        BotCommand("skip", "Skip"),
        BotCommand("modes", "Modes"),
        BotCommand("notify_me", "Notify"),
        BotCommand("enable_translations", "Enable tr"),
        BotCommand("disable_translations", "Disable tr"),
        BotCommand("stats", "Stats"),
        BotCommand("settings", "Settings"),
    ])

def main():
    app = Application.builder().token("X").build()
    for name in (
        "new", "join", "leave", "kick", "open", "close",
        "kill", "skip", "modes", "notify_me",
        "enable_translations", "disable_translations",
    ):
        app.add_handler(CommandHandler(name, generic_cb))
    if config.DEBUG:
        app.add_handler(CommandHandler("debug_reset", generic_cb))
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    expected_cmds = {
        "cmd:/start", "cmd:/help", "cmd:/source", "cmd:/news", "cmd:/stats", "cmd:/settings",
        "cmd:/new", "cmd:/join", "cmd:/leave", "cmd:/kick", "cmd:/open", "cmd:/close",
        "cmd:/kill", "cmd:/skip", "cmd:/modes", "cmd:/notify_me",
        "cmd:/enable_translations", "cmd:/disable_translations",
    }
    found_cmds = {nid for nid in parser.nodes if nid.startswith("cmd:/")}
    assert found_cmds == expected_cmds
    assert parser.state.debug_commands == {"debug_reset"}
    assert "cmd:/debug_reset" not in parser.nodes
    assert parser.unparsed_registrations == []

    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
        definite_menu_commands=parser.definite_menu_commands,
        has_bot_signals=parser.has_bot_signals,
        unparsed_registrations=parser.unparsed_registrations,
    ).build_map()
    assert not [i for i in bmap.issues if i.issue_type == "ghost_command"]


def test_typer_and_click_cli_decorators_are_excluded_from_bot_commands(tmp_path: Path):
    (tmp_path / "cli_main.py").write_text(
        """
import typer

app = typer.Typer(name="tool")
config_app = typer.Typer()

@app.command("process")
def cmd_process(path: str = typer.Argument(...)):
    print(path)

@app.command()
def cmd_clear():
    print("cleared")

@config_app.command("lang")
def cmd_config_lang(locale: str | None = typer.Option(None, "--locale")):
    print(locale)
""",
        encoding="utf-8",
    )
    (tmp_path / "bot.py").write_text(
        """
from aiogram import Router
from aiogram.filters import CommandStart

router = Router()

@router.message(CommandStart())
async def cmd_start(message):
    await message.answer("Hi")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    cmds = {nid for nid in parser.nodes if nid.startswith("cmd:")}
    assert cmds == {"cmd:/start"}


def test_command_starred_dict_keys_comprehension_and_no_cmd_name_phantom(tmp_path: Path):
    (tmp_path / "games.py").write_text(
        """
from dataclasses import dataclass
from aiogram import Router
from aiogram.filters import Command

@dataclass
class GameConfig:
    code: str
    cmds: list[str]

GAMES = [
    GameConfig(code="rps", cmds=["rps", "kmn"]),
    GameConfig(code="coin", cmds=["coin"]),
]
GAME_COMMAND_MAP = {cmd: g.code for g in GAMES for cmd in g.cmds}
router = Router()

@router.message(Command(*GAME_COMMAND_MAP.keys()))
async def cmd_game(message):
    await message.answer("Play")

@router.message(Command(*UNKNOWN_MAP.keys()))
async def cmd_mystery(message):
    await message.answer("Mystery")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    cmds = {nid for nid in parser.nodes if nid.startswith("cmd:")}
    assert cmds == {"cmd:/rps", "cmd:/kmn", "cmd:/coin"}
    assert "cmd:/game" not in parser.nodes
    assert "cmd:/mystery" not in parser.nodes


def test_conversation_handler_in_try_with_filters_regex_and_branch_list_append(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    (tmp_path / "conv_try.py").write_text(
        """
from aiogram import F, Router
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    Filters,
    MessageHandler,
    filters,
)

TAG = 1
router = Router()

async def on_doc(msg):
    await msg.answer("Doc")

router.message.register(on_doc, F.document)

async def on_start(update, context):
    await update.message.reply_text("Start")

async def on_get(update, context):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Pick", callback_data="item:1")]])
    await update.message.reply_text("Pick", reply_markup=kb)

async def on_cb(update, context):
    await update.callback_query.answer("OK")

async def on_cancel(update, context):
    return ConversationHandler.END

async def on_dump(update, context):
    await update.message.reply_text("Dump")

async def on_import(update, context):
    await update.message.reply_text("Imported")

def main(admin_mode: bool):
    app = Application.builder().token("X").build()
    try:
        conv = ConversationHandler(
            entry_points=[CommandHandler("start", on_start)],
            states={
                TAG: [
                    MessageHandler(Filters.regex(r"^Get$"), on_get),
                    CallbackQueryHandler(on_cb),
                ]
            },
            fallbacks=[CommandHandler("cancel", on_cancel)],
        )
        app.add_handler(conv)
    except Exception:
        pass

    handlers = [MessageHandler(filters.Document.ALL, on_import)]
    if not admin_mode:
        pass
    else:
        handlers.append(CommandHandler("dump", on_dump))
    for h in handlers:
        app.add_handler(h)
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert parser.unparsed_registrations == []
    assert {"cmd:/start", "cmd:/cancel", "cmd:/dump", "txt:re:^Get$", "cb:on_cb"} <= set(parser.nodes)

    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        has_bot_signals=parser.has_bot_signals,
        unparsed_registrations=parser.unparsed_registrations,
        discovered_callbacks=parser.state.discovered_callbacks,
    ).build_map()
    assert not [i for i in bmap.issues if i.issue_type == "incomplete_coverage"]
    assert not [i for i in bmap.issues if i.issue_type == "dangling_handler"]


def test_prefix_and_regex_slash_commands_and_as_wrapper(tmp_path: Path):
    (tmp_path / "slash_cmds.py").write_text(
        """
import re
from aiogram import F, Router
from aiogram.filters import Command

router = Router()

@router.message(Command(re.compile(r"^item_\\d+$")))
async def cmd_item(message):
    await message.answer("Item")

@router.message(F.text.startswith("/sub_").as_("sub"))
async def on_sub(message):
    await message.answer("Sub")

@bot.message_handler(regexp=r"^/legacy_\\d+$")
def legacy_handler(message):
    bot.send_message(message.chat.id, "Legacy")

def proc_dispatch(text):
    if re.match(r"^/admin_\\w+$", text):
        send_message("Admin")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert "cmd:re:^item_\\d+$" in parser.nodes
    assert "txt:/sub_*" in parser.nodes
    assert "txt:re:^/legacy_\\d+$" in parser.nodes
    assert "cmd:re:^/admin_\\w+$" in parser.nodes


def test_command_regex_with_leading_slash_has_no_double_slash():
    import ast

    from tg_flowmap.sast.command_filters import extract_command_decorator_patterns_ast

    dec = ast.parse('router.message(Command(re.compile(r"^/admin_\\w+$")))', mode="eval").body
    specs = extract_command_decorator_patterns_ast(dec, "admin_cmd", {})
    assert len(specs) == 1
    assert specs[0].route.value == r"/admin_\w+$"
    assert not specs[0].route.value.startswith("//")


def test_critique_sast_edge_cases_closed(tmp_path: Path):
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    # 1. Plain non-Telegram file must NOT trigger has_bot_signals
    plain_dir = tmp_path / "plain_mod"
    plain_dir.mkdir()
    (plain_dir / "bus.py").write_text(
        "class Router: pass\nrouter = Router()\nbus.add_handler('ev', lambda: None)\n",
        encoding="utf-8",
    )
    p_plain = AstParser()
    p_plain.parse_dir(plain_dir)
    assert p_plain.has_bot_signals is False
    assert p_plain.unparsed_registrations == []

    # 2. Sequential rebinding, PrefixHandler, re.I flags, class-scoped self.run, match literal $, .upper(), literal * in f-string
    bot_dir = tmp_path / "edge_bot"
    bot_dir.mkdir()
    (bot_dir / "bot.py").write_text(
        """
import re
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, PrefixHandler

router = Router()
VAL = "4"

class FirstFlow:
    async def run(self, msg):
        await msg.answer("FirstBody")

    def wire(self, app: Application):
        h = CommandHandler("first", self.run)
        app.add_handler(h)

class SecondFlow:
    async def run(self, msg):
        await msg.answer("SecondBody")

    def wire(self, app: Application):
        h = CommandHandler("second", self.run)
        app.add_handler(h)

def wire(app: Application):
    h = CommandHandler("first_seq", FirstFlow().run)
    app.add_handler(h)
    h = CommandHandler("second_seq", SecondFlow().run)
    app.add_handler(h)
    app.add_handler(PrefixHandler("!", "bang", lambda u, c: None))
    app.add_handler(CallbackQueryHandler(lambda u, c: None, pattern=re.compile(r"^ping$", re.I)))

@router.message(lambda m: m.text.upper() == "GO")
async def on_go(msg):
    await msg.answer("Went")

@router.callback_query(F.data.regexp(r"usr_\\d+") & F.data.regexp(r"\\d+_ok$", mode="search"))
async def on_compound(call):
    await call.answer("Compound")

@router.callback_query(F.data.startswith("A"))
async def on_match_outer(call):
    match call.data:
        case "A_sub":
            await call.message.answer("Narrowed")
        case "B_sub":
            await call.message.answer("Impossible")

@router.callback_query(F.data == "$lit")
async def on_dollar_match(call):
    match call.data:
        case "$lit":
            await call.message.answer("DollarLit")

@router.message(Command("star"))
async def on_star(msg):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Mul", callback_data=f"2*2={VAL}")],
        [InlineKeyboardButton(text="Ping", callback_data="PING")],
        [InlineKeyboardButton(text="Comp", callback_data="usr_12_ok")],
        [InlineKeyboardButton(text="NoStart", callback_data="x_usr_12_ok")],
        [InlineKeyboardButton(text="DynBad", callback_data=f"usr_{uid}_bad")],
        [InlineKeyboardButton(text="Dollar", callback_data="$lit")],
    ])
    await msg.answer("Star", reply_markup=kb)

async def setup(bot):
    ROLES = {"user": [BotCommand(command="star", description="Star")], "admin": [BotCommand(command="secret_admin", description="Admin")]}
    cmds = []
    for role in ("skip", "user"):
        if role == "skip":
            continue
        cmds = ROLES[role]
    await bot.set_my_commands(cmds)
""",
        encoding="utf-8",
    )
    p = AstParser()
    p.parse_dir(bot_dir)
    assert {"cmd:/first", "cmd:/second", "cmd:/first_seq", "cmd:/second_seq", "txt:!bang", "txt:GO", "cb:$lit", "cb:A_sub"} <= set(p.nodes)
    assert p.nodes["cmd:/first"].text_template == "FirstBody"
    assert p.nodes["cmd:/second"].text_template == "SecondBody"
    assert "cb:B_sub" not in p.nodes
    assert "cmd:/bang" not in p.nodes
    assert p.registered_menu_commands == {"star"}
    assert "secret_admin" not in p.registered_menu_commands
    star_btn = p.nodes["cmd:/star"].keyboard.all_buttons()[0]
    assert star_btn.callback_data == "2*2=4"
    assert star_btn.callback_dynamic is False

    bm = GraphAnalyzer(
        p.nodes,
        p.keyboards,
        registered_commands=p.registered_menu_commands,
        has_set_my_commands=p.has_set_my_commands,
        ambiguous_menu_commands=p.ambiguous_menu_commands,
        definite_menu_commands=p.definite_menu_commands,
    ).build_map()
    dead_cbs = {e.callback_data for e in bm.edges if e.status == "dead_end"}
    assert "PING" not in dead_cbs
    assert "usr_12_ok" not in dead_cbs
    assert "x_usr_12_ok" in dead_cbs
    assert "$lit" not in dead_cbs
    assert not any(e.to_node_id == "cb:re:usr_\\d+" and e.callback_data == "usr_$uid_bad" for e in bm.edges)
    assert bm.nodes["cmd:/star"].node_type == "command"
    assert bm.nodes["cmd:/star"].is_alert is False

    # 3. Self-loop back button must NOT hide missing_back; reply whitespace preserved
    self_back_kb = Keyboard(name="sb", rows=[[Button(text="Back", callback_data="self_scr")]])
    self_node = MessageNode(id="cb:self_scr", title="Self", keyboard=self_back_kb)
    bm_self = GraphAnalyzer({"cb:self_scr": self_node}, {"sb": self_back_kb}).build_map()
    assert any(i.issue_type == "missing_back" and i.node_id == "cb:self_scr" for i in bm_self.issues)

    sp_kb = Keyboard(name="r", rows=[[Button(text="Go "), Button(text="Nope")]], keyboard_type="reply")
    bm_sp = GraphAnalyzer(
        {
            "cmd:/start": MessageNode(id="cmd:/start", title="/start", keyboard=sp_kb),
            "txt:Go ": MessageNode(id="txt:Go ", title="Go ", trigger_type="text", trigger_pattern="Go "),
        },
        {},
    ).build_map()
    assert any(e.to_node_id == "txt:Go " for e in bm_sp.edges)
    assert any(i.issue_type == "dead_end" and i.severity == "warning" and "Nope" in i.message for i in bm_sp.issues)

    # 4. Partial filter on a handler downgrades ghost_command to warning instead of error
    bm_ghost = GraphAnalyzer(
        nodes={"cb:dyn": MessageNode(id="cb:dyn", title="Dyn", has_partial_filter=True)},
        keyboards={},
        registered_commands={"menu_cmd"},
        has_set_my_commands=True,
    ).build_map()
    ghosts = [i for i in bm_ghost.issues if i.issue_type == "ghost_command"]
    assert len(ghosts) == 1 and ghosts[0].severity == "warning"


def test_evaluator_enum_dict_types_and_loop_break_handling(tmp_path: Path):
    import ast

    from tg_flowmap.sast.command_parser import CommandParser
    from tg_flowmap.sast.evaluator import evaluate_ast_node, extract_module_constants
    from tg_flowmap.sast.parse_state import AstParseState

    # 1. Evaluator: Enum.name vs Enum.value, dict(base, go='new'), int 1 vs str '1'
    ev_src = """
from enum import Enum
class Page(Enum):
    STORE = "shop"
    ALIAS = STORE
BASE = {"go": "old"}
MAPPED = {1: "int_val", "1": "str_val"}
"""
    ev_tree = ast.parse(ev_src)
    consts = extract_module_constants(ev_tree)
    assert evaluate_ast_node(ast.parse("Page.STORE.name", mode="eval").body, {}, consts) == "STORE"
    assert evaluate_ast_node(ast.parse("Page.STORE.value", mode="eval").body, {}, consts) == "shop"
    assert evaluate_ast_node(ast.parse("Page.ALIAS.name", mode="eval").body, {}, consts) == "STORE"
    d_override = evaluate_ast_node(ast.parse("dict(BASE, go='new')", mode="eval").body, {}, consts)
    assert d_override == {"go": "new"}
    assert evaluate_ast_node(ast.parse("MAPPED[1]", mode="eval").body, {}, consts) == "int_val"
    assert evaluate_ast_node(ast.parse("MAPPED['1']", mode="eval").body, {}, consts) == "str_val"
    assert evaluate_ast_node(ast.parse("dict(MAPPED).get(1)", mode="eval").body, {}, consts) == "int_val"
    assert evaluate_ast_node(ast.parse("{1: 'a', '1': 'b'}", mode="eval").body, {}, consts) == {1: "a", "1": "b"}

    # 2. CommandParser: for/break/else executes prefix before break and skips else on break
    cmd_tree = ast.parse(
        """
from aiogram.types import BotCommand
async def setup(bot):
    cmds = []
    for x in ("start", "stop"):
        if x == "start":
            cmds.append(BotCommand(command="start", description="Go"))
            break
    else:
        cmds.append(BotCommand(command="fallback", description="Else"))
    await bot.set_my_commands(cmds)
"""
    )
    cp_state = AstParseState()
    cp = CommandParser(cp_state)
    cp.extract_set_my_commands(cmd_tree, tmp_path / "cmds.py")
    assert cp_state.registered_menu_commands == {"start"}


@pytest.mark.parametrize(
    ("branches", "registration", "partial", "definite"),
    [
        (
            'if flag:\n    handlers = [CommandHandler("a", show)]\nelse:\n    handlers = [CommandHandler("b", show)]',
            "app.add_handlers(handlers)", {"a", "b"}, set(),
        ),
        (
            'if flag:\n    handlers = [CommandHandler("a", show)]',
            "app.add_handlers(handlers)", {"base", "a"}, set(),
        ),
        (
            'if flag:\n    pass\nelse:\n    handlers = (CommandHandler("b", show),)',
            "app.add_handlers(handlers)", {"base", "b"}, set(),
        ),
        (
            'if flag:\n    handlers.append(CommandHandler("a", show))\nelse:\n    handlers.extend([CommandHandler("b", show)])',
            "app.add_handlers(handlers)", {"a", "b"}, {"base"},
        ),
        (
            'if flag:\n    handlers = [CommandHandler("a", show)]',
            'handlers.append(CommandHandler("extra", show))\napp.add_handlers(handlers)', {"base", "a"}, {"extra"},
        ),
        (
            'if flag:\n    handlers = [CommandHandler("a", show)]',
            'handlers.extend([CommandHandler("extra", show)])\napp.add_handlers(handlers)', {"base", "a"}, {"extra"},
        ),
        (
            'if flag:\n    handlers = [CommandHandler("a", show)]',
            "for handler in handlers:\n    app.add_handler(handler)", {"base", "a"}, set(),
        ),
        (
            'if flag:\n    handlers = [CommandHandler("a", show)]\nelse:\n    handlers = [CommandHandler("b", show)]',
            'handlers.append(CommandHandler("extra", show))\napp.add_handlers(handlers)', {"a", "b"}, {"extra"},
        ),
    ],
    ids=["replace-both", "replace-if", "replace-else", "extend-both", "append", "extend", "loop", "replace-both-then-append"],
)
def test_ptb_handler_list_branch_values(
    tmp_path: Path, branches: str, registration: str, partial: set[str], definite: set[str]
) -> None:
    bot = tmp_path / "bot.py"
    bot.write_text(
        "from telegram.ext import CommandHandler\n"
        "def setup(app, flag):\n"
        '    handlers = [CommandHandler("base", show)]\n'
        f"{indent(branches, '    ')}\n"
        f"{indent(registration, '    ')}\n",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot)
    assert set(parser.nodes) == {f"cmd:/{name}" for name in partial | definite}
    assert {key for key, node in parser.nodes.items() if node.has_partial_filter} == {
        f"cmd:/{name}" for name in partial
    }
    assert parser.unparsed_registrations == []


def test_ptb_regex_flags_anchors_loop_owner_class_and_conditional_handlers(tmp_path: Path):
    import re

    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.core.routes import RoutePattern
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    # For-loop owner_class, PTB CallbackQueryHandler start anchor, re.VERBOSE, re.fullmatch,
    # conditional handlers, contradictory guards, unknown regex filter & empty ConversationHandler fallbacks
    ptb_dir = tmp_path / "ptb_edge"
    ptb_dir.mkdir()
    (ptb_dir / "bot.py").write_text(
        """
import re
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler, filters

DYN_PAT = build_regex()

class ClassA:
    async def run(self, u, c):
        await u.message.reply_text("ScreenA")

class ClassB:
    async def run(self, u, c):
        await u.message.reply_text("ScreenB")

    def wire(self, app: Application, flag: bool):
        for cmd in ["run_b"]:
            app.add_handler(CommandHandler(cmd, self.run))

        if flag:
            branch_hs = [CommandHandler("if_a", self.run)]
        else:
            branch_hs = [CommandHandler("if_b", self.run)]
        app.add_handlers(branch_hs)

async def on_cb_verbose(u, c):
    await u.callback_query.message.reply_text("Verbose")

async def on_unknown(u, c):
    await u.message.reply_text("UnknownRegex")

async def on_conv(u, c):
    await u.message.reply_text("Conv")

def wire_more(app: Application):
    app.add_handler(CallbackQueryHandler(on_cb_verbose, pattern=re.compile(r\"\"\"
        item_   # prefix
        \\d+     # digits
    \"\"\", re.VERBOSE)))
    app.add_handler(MessageHandler(filters.regex(re.compile(DYN_PAT)), on_unknown))
    app.add_handler(ConversationHandler(
        entry_points=[CommandHandler("conv", on_conv)],
        states={},
        fallbacks=[],
    ))

def handle_re(call):
    if call.data.startswith("pay_"):
        if call.data.startswith("admin_"):
            if call.data == "admin_secret":
                call.message.answer("Impossible")
    if re.fullmatch(r"exact_\\d+", call.data, flags=re.IGNORECASE):
        call.message.answer("ExactRe")
""",
        encoding="utf-8",
    )
    p = AstParser()
    p.parse_dir(ptb_dir)
    assert p.nodes["cmd:/run_b"].text_template == "ScreenB"
    assert "cmd:/if_a" in p.nodes and "cmd:/if_b" in p.nodes
    assert p.nodes["cmd:/if_a"].has_partial_filter is True
    assert p.nodes["cmd:/if_b"].has_partial_filter is True
    assert "cb:admin_secret" not in p.nodes
    # ConversationHandler with empty fallbacks=[], but unknown DYN_PAT MessageHandler triggers unparsed!
    assert len(p.unparsed_registrations) == 1
    assert any(r.match_full and r.regex_flags == re.IGNORECASE for r in p.nodes[r"cb:re:exact_\d+"].routes or [])

    kb_test = Keyboard(
        name="k",
        rows=[[
            Button(text="GoodVerb", callback_data="item_42"),
            Button(text="MidNoMatch", callback_data="x_item_42"),
            Button(text="FullBad", callback_data="pre_exact_7"),
            Button(text="FullGood", callback_data="EXACT_7"),
        ]],
    )
    start_node = MessageNode(id="cmd:/start", title="/start", keyboard=kb_test)
    p.nodes["cmd:/start"] = start_node
    bm = GraphAnalyzer(p.nodes, p.keyboards).build_map()
    dead_cbs = {e.callback_data for e in bm.edges if e.status == "dead_end"}
    assert "item_42" not in dead_cbs
    assert "x_item_42" in dead_cbs
    assert "pre_exact_7" in dead_cbs
    assert "EXACT_7" not in dead_cbs

    # Mixed [known, unknown] vs empty fallbacks=[]
    mixed_dir = tmp_path / "mixed_ptb"
    mixed_dir.mkdir()
    (mixed_dir / "m.py").write_text(
        """
from telegram.ext import Application, CommandHandler
async def ok(u, c): await u.message.reply_text("OK")
def setup(app: Application):
    app.add_handlers([CommandHandler("ok", ok), mystery_handler])
""",
        encoding="utf-8",
    )
    p_mix = AstParser()
    p_mix.parse_dir(mixed_dir)
    assert "cmd:/ok" in p_mix.nodes
    assert len(p_mix.unparsed_registrations) == 1

    # Pure empty fallbacks=[] triggers zero unparsed_registrations
    clean_conv = tmp_path / "clean_conv"
    clean_conv.mkdir()
    (clean_conv / "c.py").write_text(
        """
from telegram.ext import Application, CommandHandler, ConversationHandler
async def entry(u, c): await u.message.reply_text("E")
def setup(app: Application):
    app.add_handler(ConversationHandler(entry_points=[CommandHandler("e", entry)], states={}, fallbacks=[]))
""",
        encoding="utf-8",
    )
    p_clean = AstParser()
    p_clean.parse_dir(clean_conv)
    assert "cmd:/e" in p_clean.nodes
    assert p_clean.unparsed_registrations == []
    assert RoutePattern("callback", "abc", "regex", match_full=True).matches("abc_extra") is False


def test_merge_branch_bindings_preserves_inputs_and_marks_conditional_items() -> None:
    import ast

    from tg_flowmap.sast.route_extractor import _merge_branch_bindings

    kept = ast.Constant(value="kept")
    old_scalar = ast.Constant(value="old")
    new_scalar = ast.Constant(value="new")
    shared = ast.Constant(value="shared")
    only_left = ast.Constant(value="left")
    only_right = ast.Constant(value="right")

    base = {"kept": kept, "scalar": old_scalar}
    b1 = {"kept": kept, "scalar": old_scalar, "items": ast.List(elts=[shared, only_left], ctx=ast.Load())}
    b2 = {"kept": kept, "scalar": new_scalar, "items": ast.List(elts=[shared, only_right], ctx=ast.Load())}
    snapshot = (dict(base), dict(b1), dict(b2))

    merged = _merge_branch_bindings(base, b1, b2)

    assert "kept" not in merged
    assert merged["scalar"] is new_scalar
    assert isinstance(merged["items"], ast.List)
    assert [elt.value for elt in merged["items"].elts] == ["shared", "left", "right"]  # type: ignore[attr-defined]
    assert [getattr(elt, "_tg_conditional", False) for elt in merged["items"].elts] == [False, True, True]
    assert (base, b1, b2) == snapshot
    assert not hasattr(only_left, "_tg_conditional")
    assert not hasattr(only_right, "_tg_conditional")


def test_ptb_combined_regex_filter_and_callback_pattern_scope(tmp_path: Path):
    import ast
    import re

    from tg_flowmap.sast.command_filters import extract_command_decorator_patterns_ast

    bot = tmp_path / "ptb_combined.py"
    bot.write_text(
        """
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

async def on_settings(update, context):
    await update.message.reply_text("Settings")

async def on_item(update, context):
    await update.callback_query.answer("Item")

def main():
    app = Application.builder().token("X").build()
    pat = r"^item:"
    app.add_handler(MessageHandler(filters.Regex(r"^Settings$") & filters.ChatType.PRIVATE, on_settings))
    app.add_handler(CallbackQueryHandler(on_item, pattern=pat))
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot)
    assert "txt:re:^Settings$" in parser.nodes
    assert "cb:re:^item:" in parser.nodes
    assert parser.unparsed_registrations == []

    dec_re = ast.parse('message_handler(regexp=re.compile(r"^help", re.IGNORECASE))', mode="eval").body
    specs = extract_command_decorator_patterns_ast(dec_re, "on_help", {})
    assert len(specs) == 1
    assert specs[0].route.regex_flags & re.IGNORECASE


def test_branch_routes_single_if_scalar_marked_conditional():
    import ast

    from tg_flowmap.sast.branch_routes import merge_branch_bindings

    handler = ast.parse('CommandHandler("debug", fn)', mode="eval").body
    merged = merge_branch_bindings({}, {"h": handler}, {})
    assert getattr(merged["h"], "_tg_conditional", False) is True
    assert not hasattr(handler, "_tg_conditional")
