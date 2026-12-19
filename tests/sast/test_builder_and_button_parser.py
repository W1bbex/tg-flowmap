from __future__ import annotations

import ast
from pathlib import Path

from tg_flowmap.sast.builder_utils import unwind_call_chain
from tg_flowmap.sast.parser import AstParser


def test_keyboard_parser_chained_builder_call():
    """Verifies unwind_call_chain extracts method calls from anonymous builder expressions."""
    code = ast.parse("InlineKeyboardBuilder().button(text='OK', callback_data='ok').as_markup()")
    call_node = code.body[0].value
    root_id, chain = unwind_call_chain(call_node.func.value)
    assert root_id is not None
    assert "InlineKeyboardBuilder" in root_id
    assert len(chain) == 1
    assert chain[0][0] == "button"


def test_keyboard_parser_falsy_zero_callback_data(tmp_path: Path):
    """Verifies that integer/string '0' callback_data is preserved and not converted to None."""
    bot_file = tmp_path / "zero_cb.py"
    bot_file.write_text("kb = [[{'text': '0', 'callback_data': 0}]]\n", encoding="utf-8")

    parser = AstParser()
    parser.parse_file(bot_file)

    kb = parser.get_keyboard("kb", bot_file)
    assert kb is not None
    buttons = kb.all_buttons()
    assert len(buttons) == 1
    assert buttons[0].callback_data == "0"
    assert buttons[0].text == "0"


def test_reply_keyboard_builder_inline_chain_preserves_reply_type(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    bot_file = tmp_path / "reply_chain.py"
    bot_file.write_text(
        """
from aiogram.utils.keyboard import ReplyKeyboardBuilder

@router.message(F.text == "/start")
async def start_cmd(message):
    await message.answer(
        "Choose:",
        reply_markup=ReplyKeyboardBuilder().button(text="Help").as_markup(),
    )

@router.message(F.text == "Help")
async def help_txt(message):
    await message.answer("Helping")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    start_node = parser.nodes["cmd:/start"]
    assert start_node.keyboard is not None
    assert start_node.keyboard.keyboard_type == "reply"
    assert [b.text for b in start_node.keyboard.all_buttons()] == ["Help"]

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert not any(i.issue_type == "invalid_button" for i in bot_map.issues)
    assert any(e.from_node_id == "cmd:/start" and e.to_node_id == "txt:Help" for e in bot_map.edges)


def test_assigned_chained_builders_in_keyboard_function_and_dispatch(tmp_path: Path):
    bot_file = tmp_path / "assigned_chains.py"
    bot_file.write_text(
        """
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

def build_inline():
    b = InlineKeyboardBuilder().button(text="A", callback_data="a").button(text="B", callback_data="b").adjust(1)
    return b.as_markup()

def build_reply():
    rb: ReplyKeyboardBuilder = ReplyKeyboardBuilder().button(text="Menu")
    return rb.as_markup()

@router.callback_query(F.data == "dispatch_chain")
async def dispatch_chain(call):
    kb = InlineKeyboardBuilder().button(text="Go", callback_data="go").adjust(1)
    await call.message.answer("Dispatch", reply_markup=kb.as_markup())
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    kb_inline = parser.get_keyboard("build_inline", bot_file)
    assert kb_inline is not None
    assert kb_inline.keyboard_type == "inline"
    assert [[b.callback_data for b in row] for row in kb_inline.rows] == [["a"], ["b"]]

    kb_reply = parser.get_keyboard("build_reply", bot_file)
    assert kb_reply is not None
    assert kb_reply.keyboard_type == "reply"
    assert [b.text for b in kb_reply.all_buttons()] == ["Menu"]

    node = parser.nodes["cb:dispatch_chain"]
    assert node.keyboard is not None
    assert [b.callback_data for b in node.keyboard.all_buttons()] == ["go"]


def test_reply_keyboard_button_ignores_non_string_positional_args_and_empty_cb(tmp_path: Path):
    bot_file = tmp_path / "btn_args.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

def reply_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton("Share", True)]])

def empty_cb_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Empty", callback_data="")]])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    r_btn = parser.get_keyboard("reply_kb", bot_file).all_buttons()[0]
    assert r_btn.text == "Share"
    assert r_btn.url is None
    assert r_btn.callback_data is None

    e_btn = parser.get_keyboard("empty_cb_kb", bot_file).all_buttons()[0]
    assert e_btn.callback_data is None


def test_callback_factory_preserves_falsy_zero_and_false_actions(tmp_path: Path):
    bot_file = tmp_path / "cb_falsy.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def factory_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Zero", callback_data=OrderCb(action=0).pack()),
        InlineKeyboardButton(text="Off", callback_data=ToggleCb(action=False).pack()),
    ]])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    btns = parser.get_keyboard("factory_kb", bot_file).all_buttons()
    assert [b.callback_data for b in btns] == ["OrderCb:0", "ToggleCb:False"]


def test_unwind_call_chain_directly():
    import ast

    from tg_flowmap.sast.builder_utils import unwind_call_chain

    call_expr = ast.parse("InlineKeyboardBuilder().button(text='Go', callback_data='go').adjust(2)").body[0].value
    root_id, chain = unwind_call_chain(call_expr)
    assert root_id is not None and "InlineKeyboardBuilder" in root_id
    assert [name for name, _ in chain] == ["button", "adjust"]


def test_lint_button_flags_null_emoji_and_invalid_button():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.linter import lint_button

    kb = Keyboard(name="test_kb", rows=[[Button(text="Broken", icon_custom_emoji_id="bad_id")]])
    node = MessageNode(id="cb:test", title="Test", keyboard=kb, source_file="bot.py", line_number=10)
    issues = lint_button(kb.rows[0][0], node)
    issue_types = {i.issue_type for i in issues}
    assert "null_emoji" in issue_types
    assert "invalid_button" in issue_types

