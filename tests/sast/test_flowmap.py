from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from tg_flowmap.cli import run_analysis
from tg_flowmap.core.models import Button, Keyboard, MessageNode
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.parser import AstParser
from tg_flowmap.visualizer.html_builder import HtmlVisualizer

SAMPLE_BOT_CODE = '''
def main_menu():
    buttons = [
        [{"text": "Настройки", "callback_data": "settings"}],
        [{"text": "Помощь", "callback_data": "help"}],
        [{"text": "Сайт", "url": "https://example.com"}],
        [{"text": "Битая кнопка", "callback_data": "nowhere"}],
    ]
    return {"inline_keyboard": buttons}

def settings_menu():
    return {
        "inline_keyboard": [
            [{"text": "Звук", "callback_data": "volume:50"}],
            [{"text": "« Назад", "callback_data": "menu"}],
        ]
    }

def broken_emoji_menu():
    return {
        "inline_keyboard": [
            [{"text": "Ошибка", "callback_data": "settings", "icon_custom_emoji_id": "None"}],
            [{"text": "Длинный коллбек", "callback_data": "x" * 70}],
        ]
    }

def handle_update(data):
    if data == "menu":
        send_message("Главное меню", reply_markup=main_menu())
    elif data == "settings":
        send_message("Экран настроек", reply_markup=settings_menu())
    elif data.startswith("volume:"):
        send_message("Громкость изменена")
'''


def test_parser_extracts_keyboards_and_handlers():
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(SAMPLE_BOT_CODE)
        temp_path = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(temp_path)

        assert "main_menu" in parser.keyboards
        assert "settings_menu" in parser.keyboards
        assert "broken_emoji_menu" in parser.keyboards

        # Check main_menu has 4 buttons
        kb = parser.keyboards["main_menu"]
        assert len(kb.all_buttons()) == 4

        # Check nodes extracted
        assert "cb:menu" in parser.nodes
        assert "cb:settings" in parser.nodes
        assert "cb:volume:*" in parser.nodes
    finally:
        temp_path.unlink(missing_ok=True)


def test_analyzer_detects_dead_ends_and_broken_emojis():
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(SAMPLE_BOT_CODE)
        temp_path = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(temp_path)

        analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
        bot_map = analyzer.build_map()

        # Check dead end on "nowhere"
        dead_ends = [i for i in bot_map.issues if i.issue_type == "dead_end"]
        assert len(dead_ends) >= 1
        assert any("nowhere" in i.message for i in dead_ends)

        # Check dynamic route volume:* is resolved (not a dead end)
        assert not any("volume" in i.message for i in dead_ends)

        # Check broken emoji in broken_emoji_menu when assigned to a node
        node_with_broken = MessageNode(
            id="cb:broken_test",
            title="broken_test",
            keyboard=parser.keyboards["broken_emoji_menu"],
        )
        test_nodes = dict(parser.nodes)
        test_nodes["cb:broken_test"] = node_with_broken

        analyzer2 = GraphAnalyzer(test_nodes, parser.keyboards)
        bot_map2 = analyzer2.build_map()

        emoji_issues = [i for i in bot_map2.issues if i.issue_type == "null_emoji"]
        assert len(emoji_issues) >= 1
        assert "icon_custom_emoji_id" in emoji_issues[0].message

        len_issues = [i for i in bot_map2.issues if i.issue_type == "callback_too_long"]
        assert len(len_issues) >= 1
    finally:
        temp_path.unlink(missing_ok=True)


@pytest.mark.parametrize(
    ("keyboard_type", "callback", "target_id"),
    [("inline", "next", "cb:next"), ("reply", None, "txt:Next")],
)
def test_rebuild_map_recomputes_dead_ends(
    tmp_path: Path, keyboard_type: str, callback: str | None, target_id: str
) -> None:
    button = Button(text="Next", callback_data=callback)
    keyboard = Keyboard(name="menu", rows=[[button]], keyboard_type=keyboard_type)
    nodes = {"cmd:/start": MessageNode(id="cmd:/start", title="Start", keyboard=keyboard)}
    analyzer = GraphAnalyzer(nodes, {"menu": keyboard})
    first = analyzer.build_map()
    assert first.stats["dead_ends"] == 1

    nodes[target_id] = MessageNode(id=target_id, title="Next")
    rebuilt = analyzer.build_map()
    assert [(edge.to_node_id, edge.status) for edge in rebuilt.edges] == [(target_id, "ok")]
    assert rebuilt.stats["dead_ends"] == 0
    assert "dead_end" not in rebuilt.to_dict()["nodes"]["cmd:/start"]["keyboard"]["rows"][0][0]
    assert first.to_dict()["nodes"]["cmd:/start"]["keyboard"]["rows"][0][0]["dead_end"] is True
    assert button.dead_end is False

    html = tmp_path / "map.html"
    HtmlVisualizer(rebuilt).render(html)
    data, _ = json.JSONDecoder().raw_decode(html.read_text(encoding="utf-8").split("const rawData = ", 1)[1])
    assert "dead_end" not in data["nodes"]["cmd:/start"]["keyboard"]["rows"][0][0]


def test_analyzer_ignores_dead_end_marker_from_an_earlier_map() -> None:
    button = Button(text="Next", callback_data="next", dead_end=True)
    keyboard = Keyboard(name="menu", rows=[[button]])
    nodes = {
        "cmd:/start": MessageNode(id="cmd:/start", title="Start", keyboard=keyboard),
        "cb:next": MessageNode(id="cb:next", title="Next"),
    }
    result = GraphAnalyzer(nodes, {}).build_map()
    assert result.edges[0].status == "ok"
    assert "dead_end" not in result.to_dict()["nodes"]["cmd:/start"]["keyboard"]["rows"][0][0]
    assert button.dead_end is True


def test_visualizer_renders_valid_html():
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(SAMPLE_BOT_CODE)
        temp_path = Path(f.name)

    out_html = temp_path.parent / "test_out.html"
    try:
        parser = AstParser()
        parser.parse_file(temp_path)
        analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
        bot_map = analyzer.build_map()

        vis = HtmlVisualizer(bot_map)
        vis.render(out_html)

        assert out_html.exists()
        content = out_html.read_text(encoding="utf-8")
        assert "canvas-world" in content
        assert "tg-card" in content
        assert "tg-flowmap" in content
        assert "cb:menu" in content
    finally:
        temp_path.unlink(missing_ok=True)
        out_html.unlink(missing_ok=True)


def test_cli_execution():
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(SAMPLE_BOT_CODE)
        temp_path = Path(f.name)

    out_html = temp_path.parent / "cli_test_out.html"
    out_json = temp_path.parent / "cli_test_out.json"
    try:
        code = run_analysis(temp_path, output_html=out_html, output_json=out_json, strict=False)
        assert code == 0
        assert out_html.exists()
        assert out_json.exists()
    finally:
        temp_path.unlink(missing_ok=True)
        out_html.unlink(missing_ok=True)
        out_json.unlink(missing_ok=True)


def test_dir_parsing_with_cross_file_references():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        ui_file = tmp_path / "ui.py"
        bot_file = tmp_path / "bot.py"

        ui_file.write_text(
            '''
class BotUI:
    def back_button(self, target="menu"):
        return [{"text": "« Назад", "callback_data": target}]

    def dashboard_markup(self):
        return {
            "inline_keyboard": [
                [{"text": "Профиль", "callback_data": "profile"}],
                self.back_button("menu"),
            ]
        }
''',
            encoding="utf-8",
        )

        bot_file.write_text(
            '''
from ui import BotUI

ui = BotUI()

def handle_update(data):
    if data == "menu":
        send_message("Главное меню", reply_markup=ui.dashboard_markup())
    elif data == "profile":
        send_message("Ваш профиль")
''',
            encoding="utf-8",
        )

        parser = AstParser()
        parser.parse_dir(tmp_path)

        assert "dashboard_markup" in parser.keyboards
        assert "cb:menu" in parser.nodes
        assert "cb:profile" in parser.nodes

        analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
        bot_map = analyzer.build_map()

        assert len(bot_map.nodes) == 2
        # Edges from cb:menu -> cb:profile and back to cb:menu
        profile_edge = next((e for e in bot_map.edges if e.callback_data == "profile"), None)
        assert profile_edge is not None
        assert profile_edge.to_node_id == "cb:profile"
        assert profile_edge.status == "ok"


def test_match_case_routing():
    code = '''
def handle(data):
    match data:
        case "tab_one":
            send_message("Первая вкладка")
        case "tab_two":
            send_message("Вторая вкладка")
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "cb:tab_one" in parser.nodes
        assert "cb:tab_two" in parser.nodes
    finally:
        p.unlink(missing_ok=True)


def test_builder_and_reply_markup_support():
    code = '''
from aiogram import Router, types
from aiogram.utils.keyboard import ReplyKeyboardBuilder, InlineKeyboardBuilder
from aiogram.filters import Command

router = Router()

@router.message(Command("start"))
async def start_handler(msg: types.Message):
    builder = ReplyKeyboardBuilder()
    builder.button(text="Локация", request_location=True)
    builder.button(text="Контакт", request_contact=True)
    await msg.answer("Привет", reply_markup=builder.as_markup(resize_keyboard=True))

@router.callback_query(lambda c: c.data == "help")
async def help_handler(cb: types.CallbackQuery):
    builder = InlineKeyboardBuilder()
    builder.button(text="Назад", callback_data="start")
    await cb.message.edit_text("Помощь", reply_markup=builder.as_markup())
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "cmd:/start" in parser.nodes
        assert "cb:help" in parser.nodes

        start_node = parser.nodes["cmd:/start"]
        assert start_node.keyboard is not None
        assert start_node.keyboard.keyboard_type == "reply"

        analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
        bot_map = analyzer.build_map()

        # Reply buttons should not trigger invalid_button errors
        invalid_btn_issues = [i for i in bot_map.issues if i.issue_type == "invalid_button"]
        assert len(invalid_btn_issues) == 0
    finally:
        p.unlink(missing_ok=True)


def test_screen_deduplication_and_aliases():
    code = '''
def main_menu():
    return {"inline_keyboard": [[{"text": "LED", "callback_data": "led_menu"}]]}

def led_markup():
    return {"inline_keyboard": [[{"text": "Вкл", "callback_data": "led_on"}]]}

def handle(data, text):
    if text == "/start":
        send_message("Старт", reply_markup=main_menu())
    elif data == "menu":
        send_message("Меню", reply_markup=main_menu())
    elif text == "/led":
        send_message("LED Меню", reply_markup=led_markup())
    elif data == "led_menu":
        send_message("LED Меню", reply_markup=led_markup())
    elif data == "console_close":
        send_message("Возврат", reply_markup=main_menu())
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)

        # /led should be merged into cb:led_menu
        assert "cmd:/led" not in parser.nodes
        assert "cb:led_menu" in parser.nodes
        assert "/led" in parser.nodes["cb:led_menu"].aliases

        # console_close should be converted to callback returning to hub
        assert "cb:console_close" in parser.nodes
        assert parser.nodes["cb:console_close"].node_type == "callback"
        assert "cb:console_close" in parser.hub_return_nodes

        analyzer = GraphAnalyzer(
            parser.nodes,
            parser.keyboards,
            screen_aliases=parser.screen_aliases,
            hub_return_nodes=parser.hub_return_nodes,
        )
        bot_map = analyzer.build_map()

        # Check return edge from console_close to cb:menu exists
        return_edges = [e for e in bot_map.edges if e.from_node_id == "cb:console_close" and e.to_node_id == "cb:menu"]
        assert len(return_edges) == 1
        assert return_edges[0].is_back is True

        # Check duplicate screens are reported for menu vs /start sharing main_menu
        dup_issues = [i for i in bot_map.issues if i.issue_type == "duplicate_screen"]
        assert len(dup_issues) >= 1
    finally:
        p.unlink(missing_ok=True)


def test_build_sast_markdown_report_renders_buttons_and_issues(tmp_path: Path):
    from tg_flowmap.core.models import BotMap, Issue, MessageNode
    from tg_flowmap.sast.markdown_report import build_sast_markdown_report

    bot_file = tmp_path / "bot.py"
    bot_file.write_text("# bot", encoding="utf-8")
    kb = Keyboard(name="main_kb", rows=[[Button(text="Catalog", callback_data="cat")]])
    bmap = BotMap(
        nodes={"start": MessageNode(id="start", title="Start", keyboard=kb)},
        issues=[Issue(issue_type="dead_end", severity="warning", message="Dead end", source_file=str(bot_file), line_number=1)],
        stats={"total_nodes": 1, "dead_ends": 1},
    )
    md = build_sast_markdown_report(bmap, bot_file)
    assert "TG-FLOWMAP SAST Report: bot.py" in md
    assert "`Catalog`" in md
    assert "[DEAD_END]" in md


def test_sast_output_stem_prevents_silent_cross_project_overwrite(tmp_path: Path):
    import sys
    from unittest.mock import patch

    import pytest

    from tg_flowmap.cli import main as cli_main

    proj_a = tmp_path / "project_a"
    proj_b = tmp_path / "project_b"
    proj_a.mkdir()
    proj_b.mkdir()
    bot_a = proj_a / "bot.py"
    bot_b = proj_b / "bot.py"
    bot_a.write_text('@dp.message(Command("start"))\nasync def a(m): await m.answer("AlphaBot")\n', encoding="utf-8")
    bot_b.write_text('@dp.message(Command("start"))\nasync def b(m): await m.answer("BetaBot")\n', encoding="utf-8")

    out_dir = tmp_path / "reports"
    with patch.object(sys, "argv", ["tg-flowmap", "sast", str(bot_a), "-o", str(out_dir)]):
        with pytest.raises(SystemExit) as exc_a:
            cli_main()
        assert exc_a.value.code == 0

    with patch.object(sys, "argv", ["tg-flowmap", "sast", str(bot_b), "-o", str(out_dir)]):
        with pytest.raises(SystemExit) as exc_b:
            cli_main()
        assert exc_b.value.code == 0

    assert (out_dir / "bot_report.md").is_file()
    assert (out_dir / "project_b_bot_report.md").is_file()
    assert "AlphaBot" in (out_dir / "bot_data.json").read_text(encoding="utf-8")
    assert "BetaBot" in (out_dir / "project_b_bot_data.json").read_text(encoding="utf-8")

    bot_a.write_text('@dp.message(Command("start"))\nasync def a(m): await m.answer("AlphaUpdated")\n', encoding="utf-8")
    with patch.object(sys, "argv", ["tg-flowmap", "sast", str(bot_a), "-o", str(out_dir)]):
        with pytest.raises(SystemExit) as exc_a2:
            cli_main()
        assert exc_a2.value.code == 0

    assert "AlphaUpdated" in (out_dir / "bot_data.json").read_text(encoding="utf-8")
    assert len(list(out_dir.glob("*_report.md"))) == 2


def test_strict_mode_fails_on_any_error_severity(tmp_path: Path):
    from tg_flowmap.cli import run_analysis

    bot_file = tmp_path / "strict_bad_bot.py"
    bot_file.write_text(
        '''
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

def bad_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Too Long", callback_data="a" * 70)]
    ])

@dp.message(Command("start"))
async def start_cmd(message):
    await message.answer("Hello", reply_markup=bad_kb())
''',
        encoding="utf-8",
    )
    assert run_analysis(bot_file, strict=True) == 1


def test_empty_directory_reports_no_sources_in_markdown_json_and_stdout(tmp_path: Path, capsys):
    import json

    from tg_flowmap.cli import run_analysis

    empty_dir = tmp_path / "reports_only"
    empty_dir.mkdir()
    (empty_dir / "notes.txt").write_text("not python", encoding="utf-8")
    out_md = tmp_path / "empty_report.md"
    out_json = tmp_path / "empty_data.json"

    rc = run_analysis(empty_dir, output_md=out_md, output_json=out_json, strict=False)
    captured = capsys.readouterr()

    assert rc == 0
    assert "Дефектов и тупиков не обнаружено" not in captured.out
    assert "[NO_SOURCES]" in captured.out

    md_text = out_md.read_text(encoding="utf-8")
    assert "Дефектов и тупиков в навигации не обнаружено" not in md_text
    assert "[NO_SOURCES]" in md_text
    assert "Python-файлы для анализа не найдены" in md_text

    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["stats"]["no_sources"] == 1
    assert any(i["issue_type"] == "no_sources" for i in data["issues"])


def test_sast_and_compare_reject_non_python_single_file(tmp_path: Path, capsys):
    from tg_flowmap.cli import run_analysis
    from tg_flowmap.compare_loader import load_target_data

    notes = tmp_path / "notes.txt"
    notes.write_text("", encoding="utf-8")

    rc = run_analysis(notes, strict=True)
    captured = capsys.readouterr()
    assert rc == 1
    assert "Неподдерживаемый тип файла" in captured.err
    assert load_target_data(str(notes), tmp_path / "out") is None




def test_sast_reports_without_owner_metadata_are_preserved(tmp_path: Path):
    from tg_flowmap.cli import resolve_sast_output_stem, run_analysis

    source = tmp_path / "bot.py"
    source.write_text('@dp.message(Command("start"))\nasync def start(m): await m.answer("New")\n', encoding="utf-8")
    reports = tmp_path / "reports"
    reports.mkdir()
    original = reports / "bot_report.md"
    original.write_text("Old project", encoding="utf-8")
    (reports / "bot_data.json").write_text("{", encoding="utf-8")

    stem, renamed = resolve_sast_output_stem(source, reports)
    assert renamed
    exported = reports / f"{stem}_report.md"
    assert run_analysis(source, output_md=exported) == 0
    assert exported.is_file()
    assert original.read_text(encoding="utf-8") == "Old project"
