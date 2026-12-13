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


def test_parser_distinct_commands_not_merged_by_shared_keyboard(tmp_path):
    """Ensures /help and /start are not merged into one screen when sharing a footer keyboard."""
    code = """
@dp.message_handler(commands=['start'])
async def start_cmd(message):
    await message.answer("Добро пожаловать в бот!", reply_markup=nav_markup)

@dp.message_handler(commands=['help'])
async def help_cmd(message):
    await message.answer("Справка по командам", reply_markup=nav_markup)
"""
    test_file = tmp_path / "bot.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    assert "cmd:/start" in parser.nodes
    assert "cmd:/help" in parser.nodes
    assert parser.nodes["cmd:/start"].title == "/start"
    assert parser.nodes["cmd:/help"].title == "/help"


def test_parser_match_or_pattern(tmp_path):
    """Verifies Python 3.10+ case 'a' | 'b': generates both callback nodes."""
    code = """
async def callback_handler(call):
    match call.data:
        case "menu" | "catalog":
            await call.message.answer("Раздел каталога")
"""
    test_file = tmp_path / "bot_match.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    assert "cb:menu" in parser.nodes
    assert "cb:catalog" in parser.nodes


def test_parser_message_answer_vs_call_answer(tmp_path):
    """Verifies that message.answer(...) extracts real screen text and is not degraded to toast."""
    code = """
@dp.message_handler(commands=['start'])
async def start_handler(message):
    await message.answer("Главное меню каталога", reply_markup=main_kb)
    await call.answer("Всплывающее уведомление", show_alert=True)
"""
    test_file = tmp_path / "bot_test.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)
    assert len(parser.nodes) > 0
    assert any("Главное меню" in (n.text_template or n.title) for n in parser.nodes.values())
    node = parser.nodes["cmd:/start"]
    assert "Главное меню" in node.text_template
    assert node.is_alert is False


def test_reply_keyboard_resolves_command_buttons():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    keyboard = Keyboard(name="reply_menu", rows=[[Button(text="/help")]], keyboard_type="reply")
    nodes = {
        "cmd:/start": MessageNode(id="cmd:/start", title="Start", keyboard=keyboard),
        "cmd:/help": MessageNode(id="cmd:/help", title="Help", text_template="Help text"),
    }
    bot_map = GraphAnalyzer(nodes=nodes, keyboards={}).build_map()

    assert [(edge.to_node_id, edge.status) for edge in bot_map.edges] == [("cmd:/help", "ok")]


def test_consolidate_preserves_source_keyboard():
    """Verify screen consolidation preserves the keyboard when merging into a callback node lacking one."""
    from tg_flowmap.core.models import Button, Keyboard, MessageNode

    parser = AstParser()
    kb = Keyboard(name="kb_settings", rows=[[Button(text="Opt", callback_data="opt")]])
    parser.nodes["cmd:/settings"] = MessageNode(id="cmd:/settings", title="Settings", text_template="Cfg", keyboard=kb)
    parser.nodes["cb:settings_menu"] = MessageNode(id="cb:settings_menu", title="Settings Menu", text_template="Cfg", keyboard=None)

    parser.consolidator.consolidate_duplicate_screens()

    assert "cb:settings_menu" in parser.nodes
    assert parser.nodes["cb:settings_menu"].keyboard is not None
    assert parser.nodes["cb:settings_menu"].keyboard.name == "kb_settings"
    assert "/settings" in parser.nodes["cb:settings_menu"].aliases
    assert "cmd:/settings" not in parser.nodes


def test_paired_dispatch_does_not_mix_greeting_text_with_second_keyboard(tmp_path: Path):
    code = '''
def nav_kb():
    return {"inline_keyboard": [[{"text": "Далее", "callback_data": "next"}]]}

@dp.message(Command("welcome"))
async def cmd_welcome(message):
    await message.answer("Добро пожаловать!")
    await message.answer("Выберите раздел:", reply_markup=nav_kb())
'''
    p = tmp_path / "paired.py"
    p.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(p)
    node = parser.nodes["cmd:/welcome"]
    assert node.text_template == "Выберите раздел:"
    assert node.keyboard is not None and node.keyboard.name == "nav_kb"


def test_media_dispatch_ignores_positional_file_id_and_uses_caption(tmp_path: Path):
    code = '''
@dp.message(Command("card"))
async def cmd_card(message):
    await message.answer_photo("file_123", caption="Карточка товара")

@dp.message(Command("invoice"))
async def cmd_invoice(message):
    await message.reply_document("doc_456", caption="Счёт на оплату")

@dp.message(Command("rawphoto"))
async def cmd_rawphoto(message):
    await message.answer_photo("AgACAgIAAxkBA123")
'''
    p = tmp_path / "media_bot.py"
    p.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(p)
    assert parser.nodes["cmd:/card"].text_template == "Карточка товара"
    assert parser.nodes["cmd:/invoice"].text_template == "Счёт на оплату"
    assert parser.nodes["cmd:/rawphoto"].text_template == "Command /rawphoto"


def test_consolidation_preserves_distinct_screens_sharing_keyboard(tmp_path: Path):
    code = '''
def nav_kb():
    return {"inline_keyboard": [[{"text": "История", "callback_data": "profile_history"}]]}

@dp.message(Command("profile"))
async def cmd_profile(message):
    await message.answer("Ваш профиль и баланс", reply_markup=nav_kb())

@dp.callback_query(F.data == "profile_history")
async def cb_profile_history(call):
    await call.message.edit_text("История операций за месяц", reply_markup=nav_kb())
'''
    p = tmp_path / "shared_kb.py"
    p.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(p)
    assert "cmd:/profile" in parser.nodes
    assert "cb:profile_history" in parser.nodes
    assert parser.nodes["cmd:/profile"].text_template == "Ваш профиль и баланс"
    assert parser.nodes["cb:profile_history"].text_template == "История операций за месяц"


def test_consolidate_does_not_merge_command_screen_with_same_name_toast_callback():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode

    parser = AstParser()
    kb = Keyboard(name="status_kb", rows=[[Button(text="Обновить", callback_data="status")]])
    parser.nodes["cmd:/status"] = MessageNode(
        id="cmd:/status",
        title="/status",
        text_template="Текущее состояние системы",
        keyboard=kb,
        node_type="command",
    )
    parser.nodes["cb:status"] = MessageNode(
        id="cb:status",
        title="status",
        text_template="Обновлено",
        keyboard=None,
        node_type="callback",
    )

    parser.consolidator.consolidate_duplicate_screens()

    assert "cmd:/status" in parser.nodes
    assert parser.nodes["cmd:/status"].keyboard is kb
    assert "cb:status" in parser.nodes
    assert parser.nodes["cb:status"].keyboard is None


def test_match_case_skips_statically_false_guard_and_links_runtime_guard_branches(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    false_guard_file = tmp_path / "match_false_guard.py"
    false_guard_file.write_text(
        '''
def card_kb():
    return {"inline_keyboard": [[{"text": "Подробнее", "callback_data": "details"}]]}

@dp.message(Command("start"))
async def start_cmd(msg):
    await msg.answer("Меню", reply_markup=card_kb())

@dp.callback_query()
async def on_details(call):
    match call.data:
        case "details" if False:
            await call.message.edit_text("Отключённый экран")
        case "details":
            await call.message.edit_text("Краткий экран")
''',
        encoding="utf-8",
    )
    p1 = AstParser()
    p1.parse_file(false_guard_file)
    assert "cb:details" in p1.nodes
    assert "cb:details#2" not in p1.nodes
    assert p1.nodes["cb:details"].text_template == "Краткий экран"
    bmap1 = GraphAnalyzer(p1.nodes, p1.keyboards).build_map()
    assert any(e.from_node_id == "cmd:/start" and e.to_node_id == "cb:details" and e.status == "ok" for e in bmap1.edges)

    runtime_guard_file = tmp_path / "match_runtime_guard.py"
    runtime_guard_file.write_text(
        '''
def card_kb():
    return {"inline_keyboard": [[{"text": "Подробнее", "callback_data": "details"}]]}

@dp.message(Command("start"))
async def start_cmd(msg):
    await msg.answer("Меню", reply_markup=card_kb())

@dp.callback_query()
async def on_details(call, expanded: bool):
    match call.data:
        case "details" if expanded:
            await call.message.edit_text("Расширенный экран")
        case "details":
            await call.message.edit_text("Краткий экран")
''',
        encoding="utf-8",
    )
    p2 = AstParser()
    p2.parse_file(runtime_guard_file)
    assert "cb:details" in p2.nodes and "cb:details#2" in p2.nodes
    bmap2 = GraphAnalyzer(p2.nodes, p2.keyboards).build_map()
    detail_edges = [e for e in bmap2.edges if e.from_node_id == "cmd:/start" and e.callback_data == "details"]
    assert {(e.to_node_id, e.status) for e in detail_edges} == {
        ("cb:details", "dynamic"),
        ("cb:details#2", "dynamic"),
    }


def test_extract_route_conditions_uses_explicit_filepath_constants(tmp_path: Path):
    import ast

    file_a = tmp_path / "mod_a.py"
    file_b = tmp_path / "mod_b.py"
    parser = AstParser()
    parser.state.module_constants[str(file_a)] = {"TARGET_CB": "from_a"}
    parser.state.module_constants[str(file_b)] = {"TARGET_CB": "from_b"}
    parser.state.current_filepath = file_b

    if_stmt = ast.parse('if call.data == TARGET_CB:\n    pass\n').body[0]
    assert isinstance(if_stmt, ast.If)
    assert parser.route_extractor._extract_route_conditions(if_stmt.test, filepath=file_a) == [("from_a", "callback")]


def test_reply_text_button_does_not_route_to_slash_command():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    kb = Keyboard(name="reply_menu", rows=[[Button(text="help")]], keyboard_type="reply")

    # 1. Both cmd:/help and exact txt:help exist -> "help" must route to txt:help
    nodes_both = {
        "cmd:/start": MessageNode(id="cmd:/start", title="/start", keyboard=kb),
        "cmd:/help": MessageNode(id="cmd:/help", title="/help", text_template="Command help"),
        "txt:help": MessageNode(id="txt:help", title="help", text_template="Text help", aliases=["help"]),
    }
    bmap_both = GraphAnalyzer(nodes=nodes_both, keyboards={}).build_map()
    assert [(e.to_node_id, e.status) for e in bmap_both.edges] == [("txt:help", "ok")]

    # 2. cmd:/help and text_pattern handler exist -> "help" must route to text_pattern, not cmd:/help
    nodes_pat = {
        "cmd:/start": MessageNode(id="cmd:/start", title="/start", keyboard=kb),
        "cmd:/help": MessageNode(id="cmd:/help", title="/help", text_template="Command help"),
        "txt:he*": MessageNode(
            id="txt:he*",
            title="he*",
            text_template="Pattern help",
            trigger_type="text_pattern",
            trigger_pattern="he*",
        ),
    }
    bmap_pat = GraphAnalyzer(nodes=nodes_pat, keyboards={}).build_map()
    assert [(e.to_node_id, e.status) for e in bmap_pat.edges] == [("txt:he*", "dynamic")]

    # 3. Only cmd:/help exists -> plain text button "help" must not link to cmd:/help
    nodes_cmd_only = {
        "cmd:/start": MessageNode(id="cmd:/start", title="/start", keyboard=kb),
        "cmd:/help": MessageNode(id="cmd:/help", title="/help", text_template="Command help"),
    }
    bmap_cmd_only = GraphAnalyzer(nodes=nodes_cmd_only, keyboards={}).build_map()
    assert bmap_cmd_only.edges == []


def test_consolidate_preserves_command_aliases_for_menu_lint(tmp_path: Path):
    from tg_flowmap.cli import run_analysis
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    bot_file = tmp_path / "consolidate_aliases.py"
    bot_file.write_text(
        '''
from aiogram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup

def settings_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Назад", callback_data="back")]])

def on_msg(msg):
    if msg.text == "/settings" or msg.text == "/prefs":
        msg.answer("Настройки", reply_markup=settings_kb())

def on_cb(call):
    if call.data == "settings_menu":
        call.message.edit_text("Настройки", reply_markup=settings_kb())
    elif call.data == "back":
        call.message.edit_text("Назад")

async def setup(bot):
    await bot.set_my_commands([
        BotCommand(command="settings", description="Settings"),
        BotCommand(command="prefs", description="Prefs"),
    ])
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert "cb:settings_menu" in parser.nodes
    assert "/settings" in parser.nodes["cb:settings_menu"].aliases
    assert "/prefs" in parser.nodes["cb:settings_menu"].aliases
    assert parser.screen_aliases.get("cmd:/prefs") == "cb:settings_menu"

    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        ambiguous_menu_commands=parser.ambiguous_menu_commands,
    ).build_map()
    assert [i for i in bmap.issues if i.issue_type in ("orphan_command", "ghost_command")] == []
    assert run_analysis(bot_file, strict=True) == 0


def test_procedural_text_startswith_preserves_prefix_matching(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    bot_file = tmp_path / "proc_startswith.py"
    bot_file.write_text(
        '''
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

def main_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Заказ: #42")]])

def handle_message(message):
    if message.text == "/start":
        message.answer("Меню", reply_markup=main_kb())
    elif message.text.startswith("Заказ:"):
        message.answer("Карточка заказа")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert "txt:Заказ:*" in parser.nodes
    assert parser.nodes["txt:Заказ:*"].trigger_type == "text_pattern"

    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    edges = [(e.from_node_id, e.to_node_id, e.status) for e in bmap.edges]
    assert ("cmd:/start", "txt:Заказ:*", "dynamic") in edges




def test_nested_routes_respect_enclosing_callback_filter(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    source = tmp_path / "bot.py"
    source.write_text("""
@dp.callback_query(F.data.startswith("order:"))
async def open_order(c):
    if c.data == "other":
        await c.message.answer("Unreachable")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)

    analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
    assert analyzer._resolve_targets("other") == [("unresolved:other", "dead_end")]
    assert analyzer._resolve_targets("order:12") == [("cb:order:*", "dynamic")]


def test_distinct_settings_response_keeps_its_own_keyboard(tmp_path):
    source = tmp_path / "bot.py"
    source.write_text("""
def settings_kb():
    return {"inline_keyboard": [[{"text": "Back", "callback_data": "back"}]]}
@dp.message(Command("settings"))
async def settings(m):
    await m.answer("Settings", reply_markup=settings_kb())
@dp.callback_query(F.data == "settings_menu")
async def denied(c):
    await c.message.answer("Access denied")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)

    assert parser.nodes["cmd:/settings"].keyboard is not None
    assert parser.nodes["cb:settings_menu"].keyboard is None


def test_command_filter_intersection_with_endswith_and_exact_text(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    source = tmp_path / "bot.py"
    source.write_text("""
@dp.message(CommandStart())
async def start(m):
    menu = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Main menu")]])
    await m.answer("Start", reply_markup=menu)

@dp.message(F.text.endswith("menu") & (F.text == "Main menu"))
async def open_menu(m):
    await m.answer("Menu")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert any(
        e.from_node_id == "cmd:/start" and e.button_text == "Main menu" and e.to_node_id == "txt:Main menu"
        for e in bot_map.edges
    )


def test_text_startswith_slash_does_not_create_empty_command_node(tmp_path: Path):
    source = tmp_path / "weather_like.py"
    source.write_text(
        '''
async def on_message(message):
    text = message.text
    if text.startswith("/"):
        if text == "/start":
            await message.answer("Start")
        elif text == "/weather":
            await message.answer("Weather")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(source)
    assert "cmd:/" not in parser.nodes
    assert "cmd:/start" in parser.nodes
    assert "cmd:/weather" in parser.nodes
