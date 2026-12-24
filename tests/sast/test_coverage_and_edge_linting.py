"""Tests for SAST coverage reporting, callback length checks, and edge linting."""

from __future__ import annotations

from pathlib import Path

from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.parser import AstParser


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


def test_request_button_does_not_disable_dangling_handler_lint(tmp_path: Path):
    (tmp_path / "bot.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

router = Router()

@router.message(CommandStart())
async def start(message):
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Контакт", request_contact=True)]],
        resize_keyboard=True,
    )
    await message.answer("Share", reply_markup=kb)

@router.callback_query(F.data == "orphan_cb")
async def orphan(call):
    await call.answer("Never reached")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    dangling = [i for i in bmap.issues if i.issue_type == "dangling_handler" and i.node_id == "cb:orphan_cb"]
    assert len(dangling) == 1
    assert bmap.stats["unverified_buttons"] == 1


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

