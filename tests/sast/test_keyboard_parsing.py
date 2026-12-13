from __future__ import annotations

from pathlib import Path

from tg_flowmap.core.models import Button
from tg_flowmap.sast.button_parser import deduplicate_rows
from tg_flowmap.sast.parser import AstParser


def test_keyboard_function_merges_multi_branch_expression_returns(tmp_path: Path):
    bot_file = tmp_path / "keyboards.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def role_menu(is_admin: bool):
    if is_admin:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Admin Panel", callback_data="admin_panel")]
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="User Profile", callback_data="user_profile")]
    ])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    kb = parser.get_keyboard("role_menu", bot_file)
    assert kb is not None
    assert kb.keyboard_type == "inline"
    assert kb.source_file == str(bot_file)
    callbacks = [btn.callback_data for btn in kb.all_buttons()]
    assert callbacks == ["admin_panel", "user_profile"]


def test_keyboard_function_merges_multi_branch_builder_returns_and_aliases(tmp_path: Path):
    bot_file = tmp_path / "builder_kbs.py"
    bot_file.write_text(
        """
from aiogram.utils.keyboard import ReplyKeyboardBuilder

def action_kb(mode: str):
    if mode == "fast":
        b1 = ReplyKeyboardBuilder()
        b1.button(text="Fast")
        return b1.as_markup()
    if mode == "delegate":
        return fallback_kb()
    b2 = ReplyKeyboardBuilder()
    b2.button(text="Slow")
    return b2.as_markup()
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    kb = parser.get_keyboard("action_kb", bot_file)
    assert kb is not None
    assert kb.keyboard_type == "reply"
    assert [btn.text for btn in kb.all_buttons()] == ["Fast", "Slow"]
    assert parser.keyboard_aliases.get("action_kb") == "fallback_kb"


def test_nested_row_parses_back_button_helper_calls(tmp_path: Path):
    bot_file = tmp_path / "nested_back.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def back_button(target: str = "menu"):
    return InlineKeyboardButton(text="Back", callback_data=target)

def detail_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Confirm", callback_data="confirm"), back_button("catalog")]
    ])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    kb = parser.get_keyboard("detail_kb", bot_file)
    assert kb is not None
    assert len(kb.rows) == 1
    assert len(kb.rows[0]) == 2
    assert kb.rows[0][0].callback_data == "confirm"
    assert kb.rows[0][1].callback_data == "catalog"


def test_deduplicate_rows_preserves_distinct_button_actions():
    row = [
        Button(text="Action", web_app="https://app.one"),
        Button(text="Action", web_app="https://app.two"),
        Button(text="Action", switch_inline_query="q1"),
        Button(text="Action", switch_inline_query_chosen_chat="chats"),
        Button(text="Action", copy_text="secret"),
        Button(text="Action", login_url="https://auth.example"),
        Button(text="Action", callback_game="game_slug"),
        Button(text="Action", pay=True),
        Button(text="Action", web_app="https://app.one"),
    ]

    deduped = deduplicate_rows([row])
    assert len(deduped) == 1
    assert len(deduped[0]) == 8


def test_list_comp_row_expansion_preserves_all_button_fields(tmp_path: Path):
    bot_file = tmp_path / "list_comp_kb.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

LABELS = ["One", "Two"]

def apps_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=label,
                web_app=WebAppInfo(url="https://mini.example"),
                switch_inline_query="share",
                copy_text="code",
                login_url="https://login.example",
                callback_game="arcade",
                pay=True,
                icon_custom_emoji_id="555000111",
                style="primary",
            )
            for label in LABELS
        ]
    ])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    kb = parser.get_keyboard("apps_kb", bot_file)
    assert kb is not None
    buttons = kb.all_buttons()
    assert [btn.text for btn in buttons] == ["One", "Two"]
    for btn in buttons:
        assert btn.web_app == "https://mini.example"
        assert btn.switch_inline_query == "share"
        assert btn.copy_text == "code"
        assert btn.login_url == "https://login.example"
        assert btn.callback_game == "arcade"
        assert btn.pay is True
        assert btn.icon_custom_emoji_id == "555000111"
        assert btn.style == "primary"
        assert btn.line_number is not None


def test_builder_adjust_multi_sizes_and_repeat_flag(tmp_path: Path):
    bot_file = tmp_path / "adjust_kb.py"
    bot_file.write_text(
        """
from aiogram.utils.keyboard import InlineKeyboardBuilder

def kb_repeat_true():
    b = InlineKeyboardBuilder()
    b.button(text="1", callback_data="c1")
    b.button(text="2", callback_data="c2")
    b.button(text="3", callback_data="c3")
    b.button(text="4", callback_data="c4")
    b.button(text="5", callback_data="c5")
    b.button(text="6", callback_data="c6")
    b.adjust(1, 2)
    return b.as_markup()

def kb_repeat_false():
    b = InlineKeyboardBuilder()
    b.button(text="1", callback_data="c1")
    b.button(text="2", callback_data="c2")
    b.button(text="3", callback_data="c3")
    b.button(text="4", callback_data="c4")
    b.button(text="5", callback_data="c5")
    b.button(text="6", callback_data="c6")
    b.adjust(1, 2, repeat=False)
    return b.as_markup()
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    kb_rep = parser.get_keyboard("kb_repeat_true", bot_file)
    assert kb_rep is not None
    assert [[btn.text for btn in row] for row in kb_rep.rows] == [
        ["1"],
        ["2", "3"],
        ["4", "5"],
        ["6"],
    ]

    kb_no_rep = parser.get_keyboard("kb_repeat_false", bot_file)
    assert kb_no_rep is not None
    assert [[btn.text for btn in row] for row in kb_no_rep.rows] == [
        ["1"],
        ["2", "3"],
        ["4", "5", "6"],
    ]


def test_specialize_keyboard_call_preserves_all_bot_api_action_fields(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    bot_file = tmp_path / "spec_fields.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def action_kb(prefix: str = "def"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Back", callback_data=f"{prefix}:back"),
        InlineKeyboardButton(text="Copy", copy_text="secret-code"),
        InlineKeyboardButton(text="Login", login_url="https://auth.example"),
        InlineKeyboardButton(text="Chosen", switch_inline_query_chosen_chat="group"),
        InlineKeyboardButton(text="Game", callback_game="arcade"),
    ]])

@router.callback_query(F.data == "open_spec")
async def open_spec(call):
    await call.message.answer("Specialized", reply_markup=action_kb("shop"))
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    node = parser.nodes["cb:open_spec"]
    assert node.keyboard is not None
    btns = node.keyboard.all_buttons()
    assert btns[0].callback_data == "shop:back"
    assert btns[1].copy_text == "secret-code"
    assert btns[2].login_url == "https://auth.example"
    assert btns[3].switch_inline_query_chosen_chat == "group"
    assert btns[4].callback_game == "arcade"

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert not any(i.issue_type == "invalid_button" for i in bot_map.issues)



def test_deduplication_does_not_hide_invalid_emoji_on_second_button():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.button_parser import deduplicate_rows

    rows = deduplicate_rows([[
        Button(text="Item", callback_data="item", icon_custom_emoji_id="123"),
        Button(text="Item", callback_data="item", icon_custom_emoji_id="invalid"),
    ]])
    menu = MessageNode(id="cmd:/start", title="Start", keyboard=Keyboard(name="menu", rows=rows))
    bot_map = GraphAnalyzer({menu.id: menu}, {}).build_map()

    assert len(rows[0]) == 2
    assert any(issue.issue_type == "null_emoji" for issue in bot_map.issues)


def test_none_constant_optional_field_and_empty_callback_game(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    source = tmp_path / "bot.py"
    source.write_text("""
NOT_SET = None

@dp.message(CommandStart())
async def start(msg):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Go", callback_data="ok", url=NOT_SET),
        InlineKeyboardButton(text="Play", callback_game={}),
    ]])
    await msg.answer("Start", reply_markup=kb)

@dp.callback_query(F.data == "ok")
async def on_ok(call):
    await call.message.answer("OK")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()

    assert not any(i.issue_type == "invalid_button" for i in bot_map.issues)
    assert any(e.to_node_id == "cb:ok" and e.status == "ok" for e in bot_map.edges)
