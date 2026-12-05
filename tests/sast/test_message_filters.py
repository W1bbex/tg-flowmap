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
