from __future__ import annotations

import ast
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from tg_flowmap.core.models import Button, Keyboard, MessageNode
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.sast.evaluator import evaluate_ast_node
from tg_flowmap.sast.parser import AstParser
from tg_flowmap.visualizer.html_builder import HtmlVisualizer


def test_local_vars_button_text_not_raw_ast():
    code = '''
def checkout_markup():
    pay_title = "Оплатить заказ"
    pay_cb = "pay_order"
    return {
        "inline_keyboard": [
            [{"text": pay_title, "callback_data": pay_cb}]
        ]
    }
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "checkout_markup" in parser.keyboards
        kb = parser.keyboards["checkout_markup"]
        btn = kb.rows[0][0]
        assert btn.text == "Оплатить заказ"
        assert btn.callback_data == "pay_order"
        assert "ast.Constant" not in btn.text
    finally:
        p.unlink(missing_ok=True)


def test_ann_assign_global_constants():
    code = '''
ICONS: dict[str, str] = {"fire": "🔥", "bolt": "⚡"}
APP_TITLE: str = "My Telegram Bot"

def menu():
    return {
        "inline_keyboard": [
            [{"text": ICONS.get("fire", "X"), "callback_data": "fire_action"}]
        ]
    }
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "ICONS" in parser.global_constants
        assert parser.global_constants["ICONS"]["fire"] == "🔥"
        assert "APP_TITLE" in parser.global_constants
        assert parser.global_constants["APP_TITLE"] == "My Telegram Bot"

        kb = parser.keyboards["menu"]
        assert kb.rows[0][0].text == "🔥"
    finally:
        p.unlink(missing_ok=True)


def test_catch_all_callback_does_not_mask_dead_ends():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(
                name="menu_kb",
                rows=[
                    [Button(text="Valid", callback_data="valid_act")],
                    [Button(text="Broken", callback_data="non_existent_action")],
                ],
            ),
        ),
        "cb:valid_act": MessageNode(id="cb:valid_act", title="Valid Action"),
        "cb:*": MessageNode(id="cb:*", title="Catch All Fallback"),
    }
    analyzer = GraphAnalyzer(nodes, {})
    bot_map = analyzer.build_map()

    dead_ends = [i for i in bot_map.issues if i.issue_type == "dead_end"]
    # Broken button MUST still be detected as dead end even with cb:* present
    assert len(dead_ends) == 1
    assert "non_existent_action" in dead_ends[0].message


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
        kb = parser.keyboards["my_menu"]
        buttons = kb.all_buttons()
        # callback_button must NOT be converted to "« Назад"
        cb_btn = next((b for b in buttons if b.callback_data == "action"), None)
        assert cb_btn is not None
        assert cb_btn.text == "Действие"

        # back_button must correctly produce "« Назад" to "menu"
        back_btn = next((b for b in buttons if b.text == "« Назад"), None)
        assert back_btn is not None
        assert back_btn.callback_data == "menu"
    finally:
        p.unlink(missing_ok=True)


def test_html_script_tag_escaping():
    nodes = {
        "cb:test": MessageNode(
            id="cb:test",
            title="XSS Test </script><script>alert(1)</script>",
            text_template="Dangerous content: </script><!-- test -->",
        )
    }
    analyzer = GraphAnalyzer(nodes, {})
    bot_map = analyzer.build_map()

    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as f:
        out_html = Path(f.name)

    try:
        vis = HtmlVisualizer(bot_map)
        vis.render(out_html)
        content = out_html.read_text(encoding="utf-8")
        # Ensure raw </script> / <!-- are escaped inside rawData JSON block
        assert "\\u003c/script\\u003e" in content
        assert "Dangerous content: </script>" not in content
    finally:
        out_html.unlink(missing_ok=True)


def test_emoji_variable_does_not_trigger_null_emoji_error():
    nodes = {
        "cb:test": MessageNode(
            id="cb:test",
            title="Emoji Test",
            keyboard=Keyboard(
                name="emoji_kb",
                rows=[
                    [Button(text="Rocket", callback_data="launch", icon_custom_emoji_id="$ROCKET_EMOJI_ID")],
                ],
            ),
        )
    }
    analyzer = GraphAnalyzer(nodes, {})
    bot_map = analyzer.build_map()

    emoji_errors = [i for i in bot_map.issues if i.issue_type == "null_emoji"]
    assert len(emoji_errors) == 0


def test_reply_keyboard_text_routing():
    nodes = {
        "cmd:/start": MessageNode(
            id="cmd:/start",
            title="Start",
            keyboard=Keyboard(
                name="main_reply",
                keyboard_type="reply",
                rows=[
                    [Button(text="/help")],
                ],
            ),
        ),
        "cmd:/help": MessageNode(id="cmd:/help", title="Help Screen"),
    }
    analyzer = GraphAnalyzer(nodes, {})
    bot_map = analyzer.build_map()

    edges = [e for e in bot_map.edges if e.from_node_id == "cmd:/start" and e.to_node_id == "cmd:/help"]
    assert len(edges) == 1
    assert edges[0].button_text == "/help"


def test_reply_keyboard_back_button_detection():
    nodes = {
        "cb:settings": MessageNode(
            id="cb:settings",
            title="Settings",
            keyboard=Keyboard(
                name="settings_reply",
                keyboard_type="reply",
                rows=[
                    [Button(text="« Назад")],
                ],
            ),
        ),
        "cmd:/start": MessageNode(id="cmd:/start", title="Start Screen", aliases=["« Назад"]),
    }
    analyzer = GraphAnalyzer(nodes, {})
    bot_map = analyzer.build_map()

    missing_backs = [i for i in bot_map.issues if i.issue_type == "missing_back" and i.node_id == "cb:settings"]
    assert len(missing_backs) == 0


def test_underscore_callback_prefix_resolution():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(
                name="menu_kb",
                rows=[
                    [Button(text="Купить 42", callback_data="buy_42")],
                ],
            ),
        ),
        "cb:buy_*": MessageNode(id="cb:buy_*", title="Buy Handler"),
    }
    analyzer = GraphAnalyzer(nodes, {})
    bot_map = analyzer.build_map()

    edge = next(e for e in bot_map.edges if e.button_text == "Купить 42")
    assert edge.to_node_id == "cb:buy_*"
    assert edge.status == "dynamic"


def test_ast_evaluator_preserves_regular_lists_and_numbers():
    import ast
    # 1. Regular list
    list_expr = ast.parse("[1, 2, 3]", mode="eval").body
    res = evaluate_ast_node(list_expr, {})
    assert res == [1, 2, 3]

    # 2. Number cast
    int_expr = ast.parse("int('42')", mode="eval").body
    num_res = evaluate_ast_node(int_expr, {})
    assert num_res == 42
    assert isinstance(num_res, int)


def test_parser_finds_edit_text_dispatch():
    code = '''
def main_kb():
    return {"inline_keyboard": [[{"text": "OK", "callback_data": "ok"}]]}

@dp.callback_query(F.data == "refresh_data")
async def on_refresh(call: CallbackQuery):
    await call.message.edit_text("Обновлённый текст", reply_markup=main_kb())
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "cb:refresh_data" in parser.nodes
        node = parser.nodes["cb:refresh_data"]
        assert node.text_template == "Обновлённый текст"
        assert node.keyboard is not None
        assert node.keyboard.name == "main_kb"
    finally:
        p.unlink(missing_ok=True)


def test_strict_mode_fails_on_any_error_severity():
    from tg_flowmap.cli import run_analysis
    code = '''
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

def bad_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        # 70 bytes exceeds Telegram 64 bytes callback_data limit
        [InlineKeyboardButton(text="Too Long", callback_data="a" * 70)]
    ])

@dp.message(Command("start"))
async def start_cmd(message):
    await message.answer("Hello", reply_markup=bad_kb())
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        exit_code = run_analysis(p, strict=True)
        assert exit_code == 1
    finally:
        p.unlink(missing_ok=True)


def test_start_command_not_hijacked_by_startswith():
    code = '''
@dp.message(F.text.startswith("start_query:"))
async def on_search(message):
    await message.answer("Результаты поиска")

@dp.message(Command("start"))
async def real_start(message):
    await message.answer("Главное меню")
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "cmd:/start" in parser.nodes
        start_node = parser.nodes["cmd:/start"]
        assert start_node.text_template == "Главное меню"
    finally:
        p.unlink(missing_ok=True)


def test_bool_op_or_route_conditions():
    code = '''
async def handle_callback(call):
    if call.data == "first_route" or call.data == "second_route":
        await call.message.edit_text("Экран маршрутов")
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "cb:first_route" in parser.nodes
        node = parser.nodes["cb:first_route"]
        assert "second_route" in node.aliases

        # Verify that GraphAnalyzer resolves both first_route and second_route to this screen
        analyzer = GraphAnalyzer(parser.nodes, {})
        target1, status1 = analyzer._resolve_target("first_route")
        target2, status2 = analyzer._resolve_target("second_route")
        assert target1 == "cb:first_route" and status1 == "ok"
        assert target2 == "cb:first_route" and status2 == "ok"
    finally:
        p.unlink(missing_ok=True)


def test_reply_markup_attribute_resolution():
    code = '''
class Keyboards:
    MAIN_MENU = {"inline_keyboard": [[{"text": "Кнопка", "callback_data": "act"}]]}

@dp.message(Command("menu"))
async def show_menu(message):
    await message.answer("Меню", reply_markup=Keyboards.MAIN_MENU)
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "cmd:/menu" in parser.nodes
        menu_node = parser.nodes["cmd:/menu"]
        assert menu_node.keyboard is not None
        assert menu_node.keyboard.name in ("MAIN_MENU", "Keyboards.MAIN_MENU")
    finally:
        p.unlink(missing_ok=True)


def test_button_none_text_no_crash():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(
                name="menu_kb",
                rows=[[Button(text=None, callback_data="test_action")]],
            ),
        ),
        "cb:test_action": MessageNode(id="cb:test_action", title="Action"),
    }
    analyzer = GraphAnalyzer(nodes, {})
    # Must not raise AttributeError: 'NoneType' object has no attribute 'lower'
    bot_map = analyzer.build_map()
    assert len(bot_map.edges) == 1


def test_webapp_button_no_invalid_button_error():
    nodes = {
        "cb:menu": MessageNode(
            id="cb:menu",
            title="Menu",
            keyboard=Keyboard(
                name="menu_kb",
                rows=[[Button(text="Open Mini App", web_app="https://webapp.telegram.org")]],
            ),
        ),
    }
    analyzer = GraphAnalyzer(nodes, {})
    bot_map = analyzer.build_map()
    invalid_issues = [i for i in bot_map.issues if i.issue_type == "invalid_button"]
    assert len(invalid_issues) == 0


def test_screen_consolidation_runs_without_cb_menu():
    code = '''
def settings_kb():
    return {"inline_keyboard": [[{"text": "Опция", "callback_data": "opt"}]]}

@dp.message(Command("settings"))
async def cmd_settings(message):
    await message.answer("Настройки", reply_markup=settings_kb())

@dp.callback_query(F.data == "settings_menu")
async def cb_settings(call):
    await call.message.edit_text("Настройки", reply_markup=settings_kb())
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        # Note: cb:menu is NOT present in this file
        # Pass A must still consolidate cmd:/settings into cb:settings_menu
        assert "cb:settings_menu" in parser.nodes
        settings_node = parser.nodes["cb:settings_menu"]
        assert "/settings" in settings_node.aliases
        assert "cmd:/settings" not in parser.nodes
    finally:
        p.unlink(missing_ok=True)


def test_parser_state_leak_prevented():
    file1_code = '''
@dp.message(Command("alpha"))
async def cmd_alpha(message):
    await message.answer("Alpha")
'''
    file2_code = '''
@dp.message(Command("beta"))
async def cmd_beta(message):
    await message.answer("Beta")
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f1, \
         tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f2:
        f1.write(file1_code)
        f2.write(file2_code)
        p1 = Path(f1.name)
        p2 = Path(f2.name)

    try:
        parser = AstParser()
        parser.parse_file(p1)
        assert "cmd:/alpha" in parser.nodes
        assert "cmd:/beta" not in parser.nodes

        parser.parse_file(p2)
        assert "cmd:/beta" in parser.nodes
        assert "cmd:/alpha" not in parser.nodes  # Must be reset, no leakage
    finally:
        p1.unlink(missing_ok=True)
        p2.unlink(missing_ok=True)


def test_toast_answer_does_not_override_screen_text():
    code = '''
@dp.callback_query(F.data == "order_confirm")
async def on_order_confirm(call):
    await call.answer("Уведомление: заказ оформлен!")
    await call.message.edit_text("Основной экран заказа", reply_markup=None)
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)
        assert "cb:order_confirm" in parser.nodes
        node = parser.nodes["cb:order_confirm"]
        assert node.text_template == "Основной экран заказа"
    finally:
        p.unlink(missing_ok=True)


def test_xss_payload_escaped_in_html_output(tmp_path: Path):
    from tg_flowmap.core.models import BotMap
    from tg_flowmap.visualizer.html_builder import HtmlVisualizer

    nodes = {
        "cmd:/xss": MessageNode(
            id="cmd:/xss",
            title="<script>alert(1)</script>",
            text_template='<img src=x onerror=alert("XSS")> <a href="javascript:alert(2)">bad</a> <a href="https://example.com">ok</a>',
        )
    }
    bot_map = BotMap(nodes=nodes, edges=[], issues=[], stats={})
    p = tmp_path / "map.html"
    HtmlVisualizer(bot_map).render(p)
    content = p.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in content
    assert '<img src=x onerror=alert("XSS")>' not in content

    node_bin = shutil.which("node")
    if node_bin is not None:
        harness = Path(__file__).resolve().parents[1] / "visualizer" / "viewer_harness.cjs"
        cfg = tmp_path / "cfg.json"
        cfg.write_text(
            json.dumps(
                {
                    "probe": 'return { bodyHtml: nodeElements.get("cmd:/xss").innerHTML };',
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node_bin, str(harness), str(p), str(cfg)],
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        )
        assert proc.returncode == 0, proc.stderr
        body_html = json.loads(proc.stdout)["bodyHtml"]
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body_html
        assert "&lt;img src=x onerror=alert(&quot;XSS&quot;)&gt;" in body_html
        assert 'href="javascript:' not in body_html
        assert '<a href="https://example.com" target="_blank" rel="noopener">ok</a>' in body_html


def test_if_router_command_detection_variations():
    code = '''
async def message_router(message):
    text = message.text
    if message.text == "/help":
        await message.answer("Помощь по боту")
    elif text.lower() == "/start":
        await message.answer("Добро пожаловать")
    elif message.text.strip() == "otvet":
        await message.answer("Ответ на вопрос")
    elif "/settings" == msg.text:
        await message.answer("Настройки бота")
    elif message.text in ("/menu", "меню"):
        await message.answer("Главное меню")
    elif text.startswith("/calc"):
        await message.answer("Калькулятор")
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        p = Path(f.name)

    try:
        parser = AstParser()
        parser.parse_file(p)

        assert "cmd:/help" in parser.nodes
        assert parser.nodes["cmd:/help"].node_type == "command"
        assert parser.nodes["cmd:/help"].text_template == "Помощь по боту"

        assert "cmd:/start" in parser.nodes
        assert parser.nodes["cmd:/start"].node_type == "command"

        assert "txt:otvet" in parser.nodes
        assert parser.nodes["txt:otvet"].trigger_type == "text"
        assert parser.nodes["txt:otvet"].node_type != "command"
        assert "otvet" in parser.nodes["txt:otvet"].aliases

        assert "cmd:/settings" in parser.nodes
        assert parser.nodes["cmd:/settings"].node_type == "command"

        assert "cmd:/menu" in parser.nodes
        assert "меню" in parser.nodes["cmd:/menu"].aliases

        assert "cmd:/calc" in parser.nodes
        assert parser.nodes["cmd:/calc"].node_type == "command"
    finally:
        p.unlink(missing_ok=True)


def test_evaluator_bounds_string_multiplication_and_concatenation():
    from tg_flowmap.sast.evaluator import MAX_EVAL_STRING_LENGTH, evaluate_ast_node

    assert evaluate_ast_node(ast.parse('"ab" * 3', mode="eval").body, {}, {}) == "ababab"
    assert evaluate_ast_node(ast.parse('3 * "ab"', mode="eval").body, {}, {}) == "ababab"
    assert evaluate_ast_node(ast.parse('"ab" * 0', mode="eval").body, {}, {}) == ""
    assert evaluate_ast_node(ast.parse('"a" * 10**9', mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse('10**9 * "a"', mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse('"x" * True', mode="eval").body, {}, {}) is None

    big_literal = ast.Constant("x" * (MAX_EVAL_STRING_LENGTH // 2 + 1))
    add_node = ast.BinOp(left=big_literal, op=ast.Add(), right=big_literal)
    assert evaluate_ast_node(add_node, {}, {}) is None


def test_evaluator_bounds_fstring_format_spec_and_total_length():
    from tg_flowmap.sast.evaluator import evaluate_ast_node

    assert evaluate_ast_node(ast.parse('f"{42:04d}"', mode="eval").body, {}, {}) == "0042"
    assert evaluate_ast_node(ast.parse('f"{1:1000000}"', mode="eval").body, {}, {}) is None

    combined_fstr = ast.parse('f"{\'a\' * 3000}{\'b\' * 3000}"', mode="eval").body
    assert evaluate_ast_node(combined_fstr, {}, {}) is None


def test_evaluator_handles_oversized_int_str_conversion_safely():
    import sys
    from tg_flowmap.sast.evaluator import evaluate_ast_node

    huge = 10 ** 5000
    dict_node = ast.Dict(keys=[ast.Constant(huge)], values=[ast.Constant("v")])
    res_dict = evaluate_ast_node(dict_node, {}, {})
    if hasattr(sys, "set_int_max_str_digits"):
        assert res_dict == {}
    else:
        assert isinstance(res_dict, dict)

    sub_node = ast.Subscript(value=ast.Dict(keys=[ast.Constant("k")], values=[ast.Constant("v")]), slice=ast.Constant(huge))
    assert evaluate_ast_node(sub_node, {}, {}) is None

    fstr_node = ast.JoinedStr(values=[ast.Constant(huge)])
    assert evaluate_ast_node(fstr_node, {}, {}) is None




