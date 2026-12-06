from __future__ import annotations

from pathlib import Path

from tg_flowmap.sast.parser import AstParser


def test_route_conditions_distinguish_or_from_contradictory_and(tmp_path: Path):
    bot_file = tmp_path / "routes.py"
    bot_file.write_text(
        """
async def handle_callbacks(call, is_admin: bool):
    if call.data == "confirm" and call.data == "cancel":
        await call.message.answer("Impossible branch")
    if call.data == "allow" and is_admin:
        await call.message.answer("Admin only")
    if call.data == "opt_a" or call.data == "opt_b":
        await call.message.answer("Union branch")
    if call.data.startswith("item:") and call.data == "item:42":
        await call.message.answer("Specific item")
    if call.data.startswith("item:") and call.data == "other":
        await call.message.answer("Impossible prefix")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    assert "cb:confirm" not in parser.nodes
    assert "cb:cancel" not in parser.nodes
    assert "cb:other" not in parser.nodes

    assert "cb:allow" in parser.nodes
    assert parser.nodes["cb:allow"].aliases == []

    assert "cb:opt_a" in parser.nodes
    assert "opt_b" in parser.nodes["cb:opt_a"].aliases

    assert "cb:item:42" in parser.nodes
    assert "item:*" not in parser.nodes


def test_callback_decorator_preserves_and_or_boolean_semantics(tmp_path: Path):
    bot_file = tmp_path / "callback_decorators.py"
    bot_file.write_text(
        """
from aiogram.filters import StateFilter

@router.callback_query((F.data == "a") & (F.data == "b"))
async def impossible_bitand(call):
    await call.message.answer("Impossible bitand")

@router.callback_query(F.data == "a", F.data == "b")
async def impossible_multi_arg(call):
    await call.message.answer("Impossible multi arg")

@router.callback_query(F.data.startswith("item:") & (F.data == "item:42"))
async def narrowed_prefix(call):
    await call.message.answer("Item 42")

@router.callback_query((F.data == "union_x") | (F.data == "union_y"))
async def union_routes(call):
    await call.message.answer("Union")

@router.callback_query(F.data == "state_ok", StateFilter(Form.step))
async def state_and_data(call):
    await call.message.answer("State OK")

@bot.callback_query_handler(func=lambda c: c.data == "tb_1" and c.data == "tb_2")
def telebot_impossible(call):
    bot.send_message(call.message.chat.id, "No")

@bot.callback_query_handler(func=lambda c: c.data.startswith("tb:") and c.data == "tb:9")
def telebot_narrowed(call):
    bot.send_message(call.message.chat.id, "Yes")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    assert "cb:a" not in parser.nodes
    assert "cb:b" not in parser.nodes
    assert "cb:tb_1" not in parser.nodes
    assert "cb:tb_2" not in parser.nodes
    assert "cb:item:*" not in parser.nodes
    assert "cb:tb:*" not in parser.nodes

    assert "cb:item:42" in parser.nodes
    assert "cb:tb:9" in parser.nodes
    assert "cb:union_x" in parser.nodes
    assert "cb:union_y" in parser.nodes
    assert "cb:state_ok" in parser.nodes


def test_plain_text_if_route_creates_txt_node_not_orphan_command(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    bot_file = tmp_path / "plain_if.py"
    bot_file.write_text(
        """
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

def start_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Привет")]])

@router.message(CommandStart())
async def cmd_start(message):
    await message.answer("Start", reply_markup=start_kb())

async def on_message(message):
    if message.text == "Привет":
        await message.answer("И тебе привет!")

async def setup(bot):
    await bot.set_my_commands([BotCommand("start", "Start")])
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    assert "txt:Привет" in parser.nodes
    assert "cmd:/Привет" not in parser.nodes
    assert parser.nodes["txt:Привет"].trigger_type == "text"

    bot_map = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
    ).build_map()
    assert any(e.from_node_id == "cmd:/start" and e.to_node_id == "txt:Привет" for e in bot_map.edges)
    assert not any(i.issue_type == "orphan_command" for i in bot_map.issues)

