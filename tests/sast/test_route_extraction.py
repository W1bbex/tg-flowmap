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
