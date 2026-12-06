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
