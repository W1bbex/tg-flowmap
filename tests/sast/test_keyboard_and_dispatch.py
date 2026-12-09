"""Tests for SAST keyboard, button, builder, specialization, and dispatch extraction."""

from __future__ import annotations

import ast
import tempfile
from pathlib import Path

from tg_flowmap.core.models import Button, Keyboard, MessageNode
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.button_parser import deduplicate_rows
from tg_flowmap.sast.parser import AstParser


def test_button_supports_web_app_and_switch_inline():
    code = """
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo

kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="App", web_app=WebAppInfo(url="https://app.com"))],
    [InlineKeyboardButton(text="Share", switch_inline_query="query")],
    [InlineKeyboardButton(text="Pay", pay=True)]
])
"""
    tree = ast.parse(code)
    parser = AstParser()
    parser.parse_file(Path("fake_bot.py"))
    parser.keyboard_parser.extract_keyboards(tree, Path("fake_bot.py"))

    assert "kb" in parser.keyboards
    buttons = parser.keyboards["kb"].all_buttons()
    assert len(buttons) == 3
    assert buttons[0].web_app is not None
    assert buttons[1].switch_inline_query == "query"
    assert buttons[2].pay is True

    node = MessageNode(id="cmd:/start", title="Start", keyboard=parser.keyboards["kb"])
    parser.nodes["cmd:/start"] = node
    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert [i for i in bot_map.issues if i.issue_type == "invalid_button"] == []


def test_button_text_falsy_zero(tmp_path: Path):
    """Verify integer zero '0' is preserved as button label instead of defaulting to 'Button'."""
    f = tmp_path / "bot_zero.py"
    f.write_text(
        """
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text=0, callback_data="zero_call")],
    [{"text": 0, "callback_data": "dict_zero"}]
])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(f)
    buttons = parser.keyboards["kb"].all_buttons()
    assert [b.text for b in buttons] == ["0", "0"]


def test_aiogram3_builder_fluent_chaining(tmp_path: Path):
    """Verify InlineKeyboardBuilder fluent method chaining (.button().button().adjust())."""
    f = tmp_path / "bot_builder.py"
    f.write_text(
        """
from aiogram.utils.keyboard import InlineKeyboardBuilder

def build_menu():
    builder = InlineKeyboardBuilder()
    builder.button(text="One", callback_data="btn_1").button(text="Two", callback_data="btn_2").adjust(2)
    return builder.as_markup()
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(f)
    kb = parser.keyboards["build_menu"]
    assert len(kb.rows) == 1
    assert [(b.text, b.callback_data) for b in kb.rows[0]] == [("One", "btn_1"), ("Two", "btn_2")]


def test_keyboard_deduplicate_rows_preserves_cross_row_buttons():
    """Verify deduplicate_rows preserves duplicate buttons across different rows."""
    rows = [
        [Button(text="Back", callback_data="back")],
        [Button(text="Item", callback_data="item")],
        [Button(text="Back", callback_data="back")],
    ]
    deduped = deduplicate_rows(rows)
    assert [r[0].text for r in deduped] == ["Back", "Item", "Back"]


def test_sast_dynamic_calls_inline_empty_switch_and_chained_reassignment(tmp_path: Path):
    f = tmp_path / "bot.py"
    f.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

@router.message(Command("start", "help"))
async def cmd_entry(msg):
    prefix = "item"
    prefix = prefix + ":view"
    b = InlineKeyboardBuilder()
    b.button(text="Dynamic", callback_data=str(uid))
    b.button(text="Share", switch_inline_query="")
    b.button(text="Em", callback_data=prefix, icon_custom_emoji_id=str(emoji_id))
    await msg.answer("Hi", reply_markup=b.as_markup())

@router.callback_query(StateFilter(Form.waiting_name))
async def state_only_handler(call):
    await call.answer("ok")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(f)
    bot_map = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        skipped_files=parser.skipped_files,
    ).build_map()

    assert "cmd:/start" in parser.nodes
    assert "cmd:/help" in parser.nodes
    assert "cb:state_only_handler" not in parser.nodes
    issue_types = {i.issue_type for i in bot_map.issues}
    assert "null_emoji" not in issue_types
    assert "invalid_button" not in issue_types
    start_btns = bot_map.nodes["cmd:/start"].keyboard.all_buttons()
    assert start_btns[2].callback_data == "item:view"
    assert start_btns[1].switch_inline_query == ""


def test_sast_specialize_preserves_button_capabilities_and_module_isolation(tmp_path: Path):
    (tmp_path / "admin").mkdir()
    (tmp_path / "user").mkdir()
    (tmp_path / "admin" / "handlers.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

TAG = "admin_tag"

def build_kb(prefix="def_admin"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="App", callback_data=f"{prefix}:ok", web_app="https://app.example"),
        InlineKeyboardButton(text="Pay", callback_data=f"{prefix}:pay", pay=True),
    ]])

@router.callback_query(F.data.in_(("adm_go", "adm_alt")))
async def admin_cb(call):
    kb: InlineKeyboardMarkup = build_kb("shop")
    await call.message.answer(TAG, reply_markup=kb)
""",
        encoding="utf-8",
    )
    (tmp_path / "user" / "handlers.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

TAG = "user_tag"

def build_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Home", callback_data="user_home"),
    ]])

@router.callback_query(F.data == "usr_go")
async def user_cb(call):
    await call.message.answer(TAG, reply_markup=build_kb())
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert parser.nodes["cb:adm_go"].text_template == "admin_tag"
    assert parser.nodes["cb:adm_alt"].keyboard is not None
    assert parser.nodes["cb:usr_go"].text_template == "user_tag"
    adm_btns = parser.nodes["cb:adm_go"].keyboard.all_buttons()
    assert adm_btns[0].callback_data == "shop:ok"
    assert adm_btns[0].web_app == "https://app.example"
    assert adm_btns[1].pay is True
    assert parser.nodes["cb:usr_go"].keyboard.all_buttons()[0].callback_data == "user_home"
    assert len(list(parser.keyboards.values())) >= 3


def test_keyboard_specialization_disambiguates_parameter_names_and_modules(tmp_path: Path):
    (tmp_path / "mod_a.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def prof_kb(left="def_l", right="def_r"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="L", callback_data=f"l:{left}"),
        InlineKeyboardButton(text="R", callback_data=f"r:{right}"),
    ]])

def build_kb(prefix="def_p"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="ModA", callback_data=f"{prefix}:a"),
    ]])

@router.callback_query(F.data == "s1")
async def h1(call):
    await call.message.answer("S1", reply_markup=prof_kb("x", "def_r"))

@router.callback_query(F.data == "s2")
async def h2(call):
    await call.message.answer("S2", reply_markup=prof_kb("def_l", "x"))

@router.callback_query(F.data == "s3")
async def h3(call):
    await call.message.answer("S3", reply_markup=prof_kb("a_b", "c"))

@router.callback_query(F.data == "s4")
async def h4(call):
    await call.message.answer("S4", reply_markup=prof_kb("a", "b_c"))

@router.callback_query(F.data == "ma")
async def ha(call):
    await call.message.answer("MA", reply_markup=build_kb("shop"))
""",
        encoding="utf-8",
    )
    (tmp_path / "mod_b.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def build_kb(prefix="def_p"):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="ModB", callback_data=f"{prefix}:b"),
    ]])

@router.callback_query(F.data == "mb")
async def hb(call):
    await call.message.answer("MB", reply_markup=build_kb("shop"))
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert [b.callback_data for b in parser.nodes["cb:s1"].keyboard.all_buttons()] == ["l:x", "r:def_r"]
    assert [b.callback_data for b in parser.nodes["cb:s2"].keyboard.all_buttons()] == ["l:def_l", "r:x"]
    assert [b.callback_data for b in parser.nodes["cb:s3"].keyboard.all_buttons()] == ["l:a_b", "r:c"]
    assert [b.callback_data for b in parser.nodes["cb:s4"].keyboard.all_buttons()] == ["l:a", "r:b_c"]
    assert [(b.text, b.callback_data) for b in parser.nodes["cb:ma"].keyboard.all_buttons()] == [("ModA", "shop:a")]
    assert [(b.text, b.callback_data) for b in parser.nodes["cb:mb"].keyboard.all_buttons()] == [("ModB", "shop:b")]


def test_nested_def_and_class_do_not_leak_into_enclosing_keyboard_or_handler(tmp_path: Path):
    (tmp_path / "scoped.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def outer_kb():
    def fix_rows():
        rows = [[InlineKeyboardButton(text="EVIL", callback_data="evil")]]
        return {"inline_keyboard": rows}
    class Inner:
        rows = [[InlineKeyboardButton(text="CLASS_EVIL", callback_data="class_evil")]]
    rows = [[InlineKeyboardButton(text="GOOD", callback_data="good")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)

@router.callback_query(F.data == "safe")
async def safe_handler(call):
    def helper():
        rows = [[InlineKeyboardButton(text="LEAK_BTN", callback_data="leak")]]
        call.message.answer("Leaked text", reply_markup={"inline_keyboard": rows})
    await call.message.answer("Safe screen", reply_markup=outer_kb())
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert [b.text for b in parser.keyboards["outer_kb"].all_buttons()] == ["GOOD"]
    assert parser.nodes["cb:safe"].text_template == "Safe screen"
    assert [b.text for b in parser.nodes["cb:safe"].keyboard.all_buttons()] == ["GOOD"]


def test_dispatch_parser_extracts_handler_local_list_append_keyboards(tmp_path: Path):
    (tmp_path / "appends.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

@router.message(Command("start"))
async def cmd_start(message):
    rows = []
    rows.append([InlineKeyboardButton(text="Next", callback_data="next_step")])
    await message.answer("Start", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

@router.callback_query(F.data == "next_step")
async def on_next(call):
    rows = []
    rows.append([InlineKeyboardButton(text="Back", callback_data="back_start")])
    await call.message.edit_text("Next", reply_markup={"inline_keyboard": rows})
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert [b.callback_data for b in parser.nodes["cmd:/start"].keyboard.all_buttons()] == ["next_step"]
    assert [b.callback_data for b in parser.nodes["cb:next_step"].keyboard.all_buttons()] == ["back_start"]
    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert any(e.from_node_id == "cmd:/start" and e.to_node_id == "cb:next_step" for e in bot_map.edges)


def test_transitive_keyboard_aliases_and_class_qualified_param_defaults(tmp_path: Path):
    (tmp_path / "transitive_kbs.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def kb_c():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Go", callback_data="go")]])

def kb_b():
    return kb_c()

def kb_a():
    return kb_b()

class AdminKbs:
    @staticmethod
    def build(role="admin"):
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Admin", callback_data=f"role:{role}")]])

class UserKbs:
    @staticmethod
    def build(role="user"):
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="User", callback_data=f"role:{role}")]])

@router.callback_query(F.data == "entry")
async def entry(call):
    await call.message.answer("Entry", reply_markup=kb_a())

@router.callback_query(F.data == "adm")
async def adm(call):
    await call.message.answer("Admin view", reply_markup=AdminKbs.build())

@router.callback_query(F.data == "usr")
async def usr(call):
    await call.message.answer("User view", reply_markup=UserKbs.build())
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert [b.callback_data for b in parser.nodes["cb:entry"].keyboard.all_buttons()] == ["go"]
    assert [b.callback_data for b in parser.nodes["cb:adm"].keyboard.all_buttons()] == ["role:admin"]
    assert [b.callback_data for b in parser.nodes["cb:usr"].keyboard.all_buttons()] == ["role:user"]


def test_self_builder_dict_positional_callback_data_and_case_insensitive_markup(tmp_path: Path):
    (tmp_path / "oop_builder.py").write_text(
        """
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

class ItemCb(CallbackData, prefix="item"):
    item_id: str

def custommarkup(prefix="nav"):
    return {"inline_keyboard": [[InlineKeyboardButton(text="Lowercase", callback_data=f"{prefix}:go")]]}

class ViewBuilder:
    def __init__(self):
        self.builder = InlineKeyboardBuilder()

    def build_dict(self):
        return {"inline_keyboard": [
            {"text": "DictBtn", "callback_data": ItemCb(item_id="7").pack()},
            InlineKeyboardButton("PosBtn", ItemCb(item_id="8").pack()),
        ]}

    def build_attr(self):
        self.builder.button(text="SelfBtn", callback_data="self_go")
        return self.builder.as_markup()

@router.callback_query(F.data == "oop")
async def on_oop(call):
    await call.message.answer("OOP", reply_markup=ViewBuilder().build_attr())

@router.callback_query(F.data == "cm")
async def on_cm(call):
    await call.message.answer("CM", reply_markup=custommarkup("shop"))
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert [b.callback_data for b in parser.nodes["cb:oop"].keyboard.all_buttons()] == ["self_go"]
    assert [b.callback_data for b in parser.nodes["cb:cm"].keyboard.all_buttons()] == ["shop:go"]
    assert [b.callback_data for b in parser.keyboards["ViewBuilder.build_dict"].all_buttons()] == ["ItemCb", "ItemCb"]


def test_dispatch_parser_skips_chat_id_and_channel_in_send_message(tmp_path: Path):
    (tmp_path / "notify.py").write_text(
        """
@router.message(Command("notify"))
async def cmd_notify(message, bot):
    await bot.send_message("@mychannel", "Реальный текст")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert parser.nodes["cmd:/notify"].text_template == "Реальный текст"


def test_dispatch_short_text_caption_and_toast_only_fallback(tmp_path: Path):
    (tmp_path / "dispatch_slots.py").write_text(
        """
@router.callback_query(F.data == "short")
async def on_short(call):
    await call.message.edit_text("ok")

@router.callback_query(F.data == "photo")
async def on_photo(call):
    await call.message.answer_photo(photo="file_123", caption="Product photo")

@router.callback_query(F.data == "toast")
async def on_toast(call):
    await call.answer("Saved!", show_alert=True)
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert parser.nodes["cb:short"].text_template == "ok"
    assert parser.nodes["cb:photo"].text_template == "Product photo"
    assert "Saved!" in parser.nodes["cb:toast"].text_template


def test_positional_inline_keyboard_button_respects_telebot_and_url_signature(tmp_path: Path):
    (tmp_path / "telebot_buttons.py").write_text(
        """
import telebot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

bot = telebot.TeleBot("token")

def menu_markup():
    kb = InlineKeyboardMarkup()
    kb.add(
        InlineKeyboardButton("Открыть", "https://example.com"),
        InlineKeyboardButton("Далее", None, "next"),
        InlineKeyboardButton(text="Назад", callback_data="next"),
    )
    return kb

@bot.message_handler(commands=["start"])
def start_cmd(msg):
    bot.send_message(msg.chat.id, "Привет", reply_markup=menu_markup())

@bot.callback_query_handler(func=lambda c: c.data == "next")
def next_cb(call):
    bot.answer_callback_query(call.id, "Ок")
""",
        encoding="utf-8",
    )
    (tmp_path / "plain_url.py").write_text(
        """
def plain_url_kb():
    return {"inline_keyboard": [[InlineKeyboardButton("Сайт", "https://example.org")]]}
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    buttons = parser.keyboards["menu_markup"].all_buttons()
    assert buttons[0].url == "https://example.com" and buttons[0].callback_data is None
    assert buttons[1].url is None and buttons[1].callback_data == "next"
    assert buttons[2].url is None and buttons[2].callback_data == "next"

    plain_btn = parser.keyboards["plain_url_kb"].all_buttons()[0]
    assert plain_btn.url == "https://example.org" and plain_btn.callback_data is None

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert [i for i in bot_map.issues if i.issue_type == "dead_end"] == []


def test_modern_telegram_button_actions_are_parsed_and_linted_as_valid(tmp_path: Path):
    (tmp_path / "modern_buttons.py").write_text(
        """
from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackGame,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LoginUrl,
    SwitchInlineQueryChosenChat,
)

router = Router()

def modern_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Скопировать ID", copy_text=CopyTextButton(text="123456"))],
        [InlineKeyboardButton(text="Выбрать чат", switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(query="abc"))],
        [InlineKeyboardButton(text="Войти", login_url=LoginUrl(url="https://auth.example.com"))],
        [InlineKeyboardButton(text="Играть", callback_game=CallbackGame())],
    ])

@router.message(CommandStart())
async def cmd_start(message):
    await message.answer("Готово", reply_markup=modern_kb())
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    btns = parser.keyboards["modern_kb"].all_buttons()
    assert btns[0].copy_text == "123456"
    assert btns[1].switch_inline_query_chosen_chat == "abc"
    assert btns[2].login_url == "https://auth.example.com"
    assert btns[3].callback_game == "CallbackGame"
    assert btns[0].to_dict()["copy_text"] == "123456"

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert [i for i in bot_map.issues if i.issue_type == "invalid_button"] == []
    assert [i for i in bot_map.issues if i.issue_type == "dead_end"] == []
    assert [e for e in bot_map.edges if e.from_node_id == "cmd:/start"] == []


def test_local_vars_button_text_not_raw_ast(tmp_path: Path):
    p = tmp_path / "local_vars.py"
    p.write_text(
        '''
def checkout_markup():
    pay_title = "Оплатить заказ"
    pay_cb = "pay_order"
    return {"inline_keyboard": [[{"text": pay_title, "callback_data": pay_cb}]]}
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    btn = parser.keyboards["checkout_markup"].rows[0][0]
    assert btn.text == "Оплатить заказ"
    assert btn.callback_data == "pay_order"
    assert "ast.Constant" not in btn.text


def test_ann_assign_global_constants(tmp_path: Path):
    p = tmp_path / "ann_consts.py"
    p.write_text(
        '''
ICONS: dict[str, str] = {"fire": "🔥", "bolt": "⚡"}
APP_TITLE: str = "My Telegram Bot"

def menu():
    return {"inline_keyboard": [[{"text": ICONS.get("fire", "X"), "callback_data": "fire_action"}]]}
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    assert parser.global_constants["ICONS"]["fire"] == "🔥"
    assert parser.global_constants["APP_TITLE"] == "My Telegram Bot"
    assert parser.keyboards["menu"].rows[0][0].text == "🔥"


def test_back_button_heuristic_does_not_match_other_helpers():
    code = '''
def callback_button(label, target):
    return {"text": label, "callback_data": target}

def feedback_button():
    return {"text": "Оставить отзыв", "callback_data": "feedback"}

def back_button(target="menu"):
    return {"text": "« Назад", "callback_data": target}

def my_menu():
    return {
        "inline_keyboard": [
            [callback_button("Действие", "action")],
            [feedback_button()],
            back_button("menu"),
        ]
    }
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)
    try:
        parser = AstParser()
        parser.parse_file(p)
        buttons = parser.keyboards["my_menu"].all_buttons()
        cb_btn = next((b for b in buttons if b.callback_data == "action"), None)
        assert cb_btn is not None and cb_btn.text == "Действие"
        back_btn = next((b for b in buttons if b.text == "« Назад"), None)
        assert back_btn is not None and back_btn.callback_data == "menu"
    finally:
        p.unlink(missing_ok=True)


def test_parser_finds_edit_text_dispatch(tmp_path: Path):
    p = tmp_path / "edit_text.py"
    p.write_text(
        '''
def main_kb():
    return {"inline_keyboard": [[{"text": "OK", "callback_data": "ok"}]]}

@dp.callback_query(F.data == "refresh_data")
async def on_refresh(call: CallbackQuery):
    await call.message.edit_text("Обновлённый текст", reply_markup=main_kb())
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    node = parser.nodes["cb:refresh_data"]
    assert node.text_template == "Обновлённый текст"
    assert node.keyboard is not None and node.keyboard.name == "main_kb"


def test_reply_markup_attribute_resolution(tmp_path: Path):
    p = tmp_path / "attr_kb.py"
    p.write_text(
        '''
class Keyboards:
    MAIN_MENU = {"inline_keyboard": [[{"text": "Кнопка", "callback_data": "act"}]]}

@dp.message(Command("menu"))
async def show_menu(message):
    await message.answer("Меню", reply_markup=Keyboards.MAIN_MENU)
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    menu_node = parser.nodes["cmd:/menu"]
    assert menu_node.keyboard is not None
    assert menu_node.keyboard.name in ("MAIN_MENU", "Keyboards.MAIN_MENU")


def test_button_none_text_no_crash():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(name="menu_kb", rows=[[Button(text=None, callback_data="test_action")]]),
        ),
        "cb:test_action": MessageNode(id="cb:test_action", title="Action"),
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    assert len(bot_map.edges) == 1


def test_webapp_button_no_invalid_button_error():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(name="menu_kb", rows=[[Button(text="Open Mini App", web_app="https://webapp.telegram.org")]]),
        ),
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    assert [i for i in bot_map.issues if i.issue_type == "invalid_button"] == []


def test_toast_answer_does_not_override_screen_text(tmp_path: Path):
    p = tmp_path / "toast.py"
    p.write_text(
        '''
@dp.callback_query(F.data == "order_confirm")
async def on_order_confirm(call):
    await call.answer("Уведомление: заказ оформлен!")
    await call.message.edit_text("Основной экран заказа", reply_markup=None)
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    assert parser.nodes["cb:order_confirm"].text_template == "Основной экран заказа"


def test_custom_non_telegram_helper_not_treated_as_dispatch(tmp_path: Path):
    p = tmp_path / "custom_helper.py"
    p.write_text(
        '''
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Action", callback_data="do_action")],
    ])

@dp.message(Command("card"))
async def on_card(message):
    await send_player_card(message.chat.id, "Card", reply_markup=menu_kb())
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    node = parser.nodes["cmd:/card"]
    assert node.keyboard is None


def test_dynamic_ternary_callback_data_does_not_raise_invalid_button(tmp_path: Path):
    p = tmp_path / "dynamic_btn.py"
    p.write_text(
        '''
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

def calendar_kb(back_target: str, explicit_none: bool = False):
    back_cb = f"cal:{back_target}" if len(back_target) == 10 else back_target
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Назад", callback_data=back_cb)],
        [InlineKeyboardButton(text="Сломанная", callback_data=None)],
    ])

@dp.message(Command("start"))
async def cmd_start(m):
    await m.answer("Календарь", reply_markup=calendar_kb("menu"))
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(p)
    btns = parser.keyboards["calendar_kb"].all_buttons()
    assert btns[0].callback_data == "$back_cb"
    assert btns[1].callback_data is None

    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    invalid_msgs = [i.message for i in bmap.issues if i.issue_type == "invalid_button"]
    assert len(invalid_msgs) == 1
    assert "Сломанная" in invalid_msgs[0]
    assert not any("Назад" in msg for msg in invalid_msgs)
    assert [i for i in bmap.issues if i.issue_type == "dead_end"] == []
