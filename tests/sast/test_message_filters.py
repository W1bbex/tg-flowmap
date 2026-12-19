from __future__ import annotations

from pathlib import Path

from tg_flowmap.sast.parser import AstParser


def test_aiogram_text_magic_filters_extract_pattern_message_handlers(tmp_path: Path):
    (tmp_path / "text_filters.py").write_text(
        """
from aiogram import F, Router

router = Router()

@router.message(F.text.startswith("order:"))
async def on_order_prefix(message):
    await message.answer("Заказ по префиксу")

@router.message(F.text.endswith(".pdf"))
async def on_pdf(message):
    await message.answer("PDF документ")

@router.message(F.text.contains("promo"))
async def on_promo(message):
    await message.answer("Промокод")

@router.message(F.text.regexp(r"^id_\\d+$"))
async def on_regex(message):
    await message.answer("ID шаблон")

@router.message(F.text == "order:")
async def on_exact(message):
    await message.answer("Точный заказ")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert "txt:order:*" in parser.nodes
    assert parser.nodes["txt:order:*"].trigger_type == "text_pattern"
    assert parser.nodes["txt:order:*"].trigger_pattern == "order:*"

    assert "txt:*.pdf" in parser.nodes
    assert parser.nodes["txt:*.pdf"].trigger_type == "text_pattern"

    assert "txt:*promo*" in parser.nodes
    assert parser.nodes["txt:*promo*"].trigger_type == "text_pattern"

    assert r"txt:re:^id_\d+$" in parser.nodes
    assert parser.nodes[r"txt:re:^id_\d+$"].trigger_type == "text_pattern"

    assert "txt:order:" in parser.nodes
    assert parser.nodes["txt:order:"].trigger_type == "text"


def test_reply_buttons_resolve_text_pattern_filters_and_warn_ambiguity(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    (tmp_path / "reply_patterns.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

router = Router()

main_reply_kb = ReplyKeyboardMarkup(
    keyboard=[[
        KeyboardButton(text="Заказ: 123"),
        KeyboardButton(text="manual.pdf"),
        KeyboardButton(text="VIP promo"),
        KeyboardButton(text="id_42"),
    ]],
    resize_keyboard=True,
)

@router.message(CommandStart())
async def cmd_start(message):
    await message.answer("Старт", reply_markup=main_reply_kb)

@router.message(F.text.startswith("Заказ:"))
async def on_order(message):
    await message.answer("Карточка заказа")

@router.message(F.text.endswith(".pdf"))
async def on_pdf(message):
    await message.answer("Файл")

@router.message(F.text.contains("promo"))
async def on_promo(message):
    await message.answer("Акция")

@router.message(F.text.regexp(r"^id_\\d+$"))
async def on_id_regex(message):
    await message.answer("По ID")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    bot_map = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
    ).build_map()

    resolved = {(e.button_text, e.to_node_id, e.status) for e in bot_map.edges}
    assert ("Заказ: 123", "txt:Заказ:*", "dynamic") in resolved
    assert ("manual.pdf", "txt:*.pdf", "dynamic") in resolved
    assert ("VIP promo", "txt:*promo*", "dynamic") in resolved
    assert ("id_42", r"txt:re:^id_\d+$", "dynamic") in resolved
    assert not [i for i in bot_map.issues if i.issue_type == "ambiguous_reply_route"]


def test_reply_button_matching_multiple_text_patterns_emits_warning(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    (tmp_path / "ambig_patterns.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

router = Router()
kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Заказ: promo")]])

@router.message(CommandStart())
async def cmd_start(message):
    await message.answer("Старт", reply_markup=kb)

@router.message(F.text.startswith("Заказ:"))
async def on_prefix(message):
    await message.answer("Префикс")

@router.message(F.text.contains("promo"))
async def on_promo(message):
    await message.answer("Промо")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()

    ambig_issues = [i for i in bot_map.issues if i.issue_type == "ambiguous_reply_route"]
    assert len(ambig_issues) == 1
    assert "Заказ: promo" in ambig_issues[0].message
    targets = {e.to_node_id for e in bot_map.edges if e.button_text == "Заказ: promo"}
    assert targets == {"txt:Заказ:*", "txt:*promo*"}


def test_decorator_negation_and_boolean_and_do_not_extract_inverted_routes(tmp_path: Path):
    from tg_flowmap.core.models import Button, MessageNode
    from tg_flowmap.sast.linter import lint_button

    (tmp_path / "negated_routes.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import Command, invert_f

router = Router()

@router.message(~Command("blocked_cmd"))
async def cmd_blocked_cmd(message):
    await message.answer("Negated command")

@router.message(Command("keep") & ~Command("drop"))
async def handle_keep(message):
    await message.answer("Keep only")

@router.message(Command("left") & Command("right"))
async def handle_impossible(message):
    await message.answer("Impossible")

@router.callback_query(~(F.data == "neg_cb"))
async def on_not_cb(call):
    await call.answer("Negated cb")

@router.callback_query(~F.data.startswith("adm_"))
async def on_not_prefix(call):
    await call.answer("Negated prefix")

@router.callback_query(invert_f(F.data == "inv_cb"))
async def on_inv_fn(call):
    await call.answer("Inverted fn")

@router.callback_query(F.data.startswith("ok:") & ~(F.data == "ok:skip"))
async def on_ok_prefix(call):
    await call.message.answer("Allowed prefix")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert "cmd:/blocked_cmd" not in parser.nodes
    assert "cmd:/keep" in parser.nodes
    assert "cmd:/drop" not in parser.nodes
    assert "cmd:/left" not in parser.nodes
    assert "cmd:/right" not in parser.nodes
    assert "cb:neg_cb" not in parser.nodes
    assert "cb:adm_*" not in parser.nodes
    assert "cb:inv_cb" not in parser.nodes
    assert "cb:ok:*" in parser.nodes

    node = MessageNode(id="cmd:/start", title="Start")
    non_ascii_btn = Button(text="Emoji", callback_data="ok", icon_custom_emoji_id="²²")
    issues = lint_button(non_ascii_btn, node)
    assert any(i.issue_type == "null_emoji" for i in issues)




def test_reply_label_matches_secondary_procedural_prefix(tmp_path):
    import json

    from tg_flowmap.cli import run_analysis

    source = tmp_path / "bot.py"
    source.write_text("""
@dp.message(CommandStart())
async def start(m):
    menu = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Order: 42")]])
    await m.answer("Start", reply_markup=menu)
async def dispatch(m):
    text = m.text
    if text == "All" or text.startswith("Order:"):
        await m.answer("Orders")
""", encoding="utf-8")
    graph = tmp_path / "graph.json"
    assert run_analysis(source, output_json=graph) == 0
    edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]

    assert [(e["to_node_id"], e["status"]) for e in edges if e["button_text"] == "Order: 42"] == [("txt:All", "dynamic")]


def test_slash_reply_matches_text_filter_and_lambda_preserves_normalization(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    source = tmp_path / "bot.py"
    source.write_text("""
@dp.message(CommandStart())
async def start(m):
    menu = ReplyKeyboardMarkup(keyboard=[[
        KeyboardButton(text="/help"),
        KeyboardButton(text="LOWER_BTN"),
    ]])
    await m.answer("Start", reply_markup=menu)

@dp.message(F.text.startswith("/help"))
async def on_slash_text(m):
    await m.answer("Slash text")

@dp.message(lambda m: m.text.lower() == "lower_btn")
async def on_lower(m):
    await m.answer("Lower")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    edge_map = {e.button_text: (e.to_node_id, e.status) for e in bot_map.edges}

    assert edge_map["/help"] == ("txt:/help*", "dynamic")
    assert edge_map["LOWER_BTN"] == ("txt:lower_btn", "ok")
