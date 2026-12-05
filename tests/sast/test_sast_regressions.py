import ast
from pathlib import Path
import pytest
from tg_flowmap.launcher.actions import clean_input_path
from tg_flowmap.sast.parser import AstParser
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.core.models import Button, MessageNode


def test_clean_input_path_windows_illegal_characters():
    """Verify clean_input_path does not crash on Windows illegal path characters."""
    assert clean_input_path("C:\\invalid*dir?:name<>|") is None
    assert clean_input_path("") is None
    assert clean_input_path("   ") is None


def test_ast_parser_circular_commands_recursion_guard():
    """Verify _parse_commands_list handles circular assignments without RecursionError."""
    source = """
COMMANDS = COMMANDS
"""
    tree = ast.parse(source)
    parser = AstParser()
    assign_node = tree.body[0].value
    parser._parse_commands_list(assign_node, tree)
    assert isinstance(parser.registered_menu_commands, set)


def test_ast_parser_callback_query_in_list():
    """Verify decorator parser recognizes F.data.in_([...]) routes."""
    source = """
@router.callback_query(F.data.in_(["profile_view", "profile_edit"]))
async def handle_profile(call):
    await call.message.answer("Profile")
"""
    tree = ast.parse(source)
    func_node = tree.body[0]
    parser = AstParser()
    parser._inspect_decorated_handler(func_node, Path("handlers.py"))

    assert "cb:profile_view" in parser.nodes
    assert "cb:profile_edit" in parser.nodes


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
    parser._extract_keyboards(tree, Path("fake_bot.py"))

    assert "kb" in parser.keyboards
    buttons = parser.keyboards["kb"].all_buttons()
    assert len(buttons) == 3

    assert buttons[0].web_app is not None
    assert buttons[1].switch_inline_query == "query"
    assert buttons[2].pay is True

    node = MessageNode(id="cmd:/start", title="Start", keyboard=parser.keyboards["kb"])
    parser.nodes["cmd:/start"] = node
    analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
    bot_map = analyzer.build_map()
    invalid_issues = [i for i in bot_map.issues if i.issue_type == "invalid_button"]
    assert len(invalid_issues) == 0


def test_aiogram3_routes_with_dots_and_slashes(tmp_path: Path):
    bot_code = """
from aiogram import Router, F
from aiogram.types import CallbackQuery

router = Router()

@router.callback_query(F.data == "user.profile.edit")
async def edit_profile(call: CallbackQuery):
    pass

@router.callback_query(F.data.startswith("item/buy:"))
async def buy_item(call: CallbackQuery):
    pass
"""
    f = tmp_path / "bot_router.py"
    f.write_text(bot_code, encoding="utf-8")

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert "cb:user.profile.edit" in parser.nodes
    assert "cb:item/buy:*" in parser.nodes


def test_map_render_handles_null_confidence(tmp_path: Path):
    from tg_flowmap.dast.state import State
    from tg_flowmap.dast.map_render import generate_maps

    state = State(tmp_path / "test.db")
    bot = "@testbot"
    state.register_bot(bot)
    state.upsert_screen(bot, "s_1", "fp_1", 0, "Home", False)
    state.upsert_screen(bot, "s_2", "fp_2", 1, "Catalog", False)
    state.upsert_graph_edge(bot, {
        "source_screen_id": "s_1",
        "action_id": "act_null",
        "destination_screen_id": "s_2",
        "confidence": None,
        "is_stable": None,
        "observations_count": None,
    })

    maps = generate_maps(state, bot, tmp_path / "out")
    html_content = maps["html"].read_text(encoding="utf-8")
    assert "s_1" in html_content
    state.close()


def test_button_text_falsy_zero(tmp_path: Path):
    """Verify that integer zero '0' is preserved as button label and not replaced by 'Button'."""
    bot_code = """
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

kb = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text=0, callback_data="zero_call")],
    [{"text": 0, "callback_data": "dict_zero"}]
])
"""
    f = tmp_path / "bot_zero.py"
    f.write_text(bot_code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(f)

    assert "kb" in parser.keyboards
    buttons = parser.keyboards["kb"].all_buttons()
    assert len(buttons) == 2
    assert buttons[0].text == "0"
    assert buttons[1].text == "0"


def test_aiogram3_builder_fluent_chaining(tmp_path: Path):
    """Verify InlineKeyboardBuilder fluent method chaining (.button(...).button(...).adjust(...))."""
    bot_code = """
from aiogram.utils.keyboard import InlineKeyboardBuilder

def build_menu():
    builder = InlineKeyboardBuilder()
    builder.button(text="One", callback_data="btn_1").button(text="Two", callback_data="btn_2").adjust(2)
    return builder.as_markup()
"""
    f = tmp_path / "bot_builder.py"
    f.write_text(bot_code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(f)

    assert "build_menu" in parser.keyboards
    kb = parser.keyboards["build_menu"]
    assert len(kb.rows) == 1
    assert len(kb.rows[0]) == 2
    assert kb.rows[0][0].text == "One"
    assert kb.rows[0][0].callback_data == "btn_1"
    assert kb.rows[0][1].text == "Two"
    assert kb.rows[0][1].callback_data == "btn_2"


def test_ast_parser_route_conditions_constant_list(tmp_path: Path):
    """Verify routes are extracted when checking membership in a constant collection."""
    bot_code = """
ACTIONS = ["confirm_action", "cancel_action"]

async def handler(call):
    if call.data in ACTIONS:
        await call.message.answer("Handled")
"""
    f = tmp_path / "bot_routes.py"
    f.write_text(bot_code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(f)

    assert "cb:confirm_action" in parser.nodes
    assert "cancel_action" in parser.nodes["cb:confirm_action"].aliases


def test_keyboard_deduplicate_rows_preserves_cross_row_buttons():
    """Verify _deduplicate_rows preserves duplicate buttons across different rows (e.g. Back button)."""
    btn_back1 = Button(text="Back", callback_data="back")
    btn_back2 = Button(text="Back", callback_data="back")
    btn_item = Button(text="Item", callback_data="item")

    rows = [
        [btn_back1],
        [btn_item],
        [btn_back2],
    ]
    deduped = AstParser._deduplicate_rows(rows)
    assert len(deduped) == 3
    assert deduped[0][0].text == "Back"
    assert deduped[1][0].text == "Item"
    assert deduped[2][0].text == "Back"


def test_parse_file_records_oserror_in_skipped_files(tmp_path: Path):
    """Verify parse_file records OSError/missing files into skipped_files rather than silent return."""
    parser = AstParser()
    non_existent = tmp_path / "does_not_exist.py"
    parser.parse_file(non_existent)
    assert len(parser.skipped_files) == 1
    assert parser.skipped_files[0][0] == non_existent


def test_sast_dynamic_calls_inline_empty_switch_and_chained_reassignment(tmp_path: Path):
    bot_code = """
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
"""
    f = tmp_path / "bot.py"
    f.write_text(bot_code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(f)
    analyzer = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
        registered_commands=parser.registered_menu_commands,
        has_set_my_commands=parser.has_set_my_commands,
        skipped_files=parser.skipped_files,
    )
    bot_map = analyzer.build_map()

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
    usr_btns = parser.nodes["cb:usr_go"].keyboard.all_buttons()
    assert usr_btns[0].callback_data == "user_home"
    assert len(list(parser.keyboards.values())) >= 3


def test_html_visualizer_escapes_html_script_breakout(tmp_path: Path):
    from tg_flowmap.core.models import BotMap
    from tg_flowmap.visualizer.html_builder import HtmlVisualizer

    node = MessageNode(id="cmd:/start", title="<!-- <script>alert(1)</script> & test")
    bmap = BotMap(nodes={"cmd:/start": node})
    out = tmp_path / "map.html"
    HtmlVisualizer(bmap).render(out)
    html_text = out.read_text(encoding="utf-8")
    assert "\\u003cscript\\u003e" in html_text
    assert "\\u0026" in html_text


def test_route_extractor_ignores_unresolved_dollar_constants(tmp_path: Path):
    (tmp_path / "bot.py").write_text(
        """
@router.callback_query()
async def legacy_router(call):
    if call.data == UNKNOWN_CONST:
        await call.message.answer("A")
    if call.data.startswith(UNKNOWN_PREFIX):
        await call.message.answer("B")
    match call.data:
        case UNKNOWN_CASE:
            await call.message.answer("C")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert not any(nid.startswith("cb:$") for nid in parser.nodes)


def test_message_decorator_with_callback_text_not_classified_as_callback(tmp_path: Path):
    (tmp_path / "msg.py").write_text(
        """
@dp.message(F.text == "press_callback")
async def on_text(message):
    await message.answer("Handled message")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert not any(nid.startswith("cb:") for nid in parser.nodes)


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


def test_evaluator_int_and_float_return_none_on_invalid_literal():
    from tg_flowmap.sast.evaluator import evaluate_ast_node

    assert evaluate_ast_node(ast.parse('int("abc")').body[0].value, {}, {}) is None
    assert evaluate_ast_node(ast.parse('float("xyz")').body[0].value, {}, {}) is None


def test_linter_dangling_handler_does_not_match_unrelated_prefix_or_segment():
    from tg_flowmap.core.models import Keyboard
    from tg_flowmap.sast.linter import is_callback_in_project_keyboards

    assert is_callback_in_project_keyboards("cb:menu_settings", {"menu_close"}) is False
    assert is_callback_in_project_keyboards("cb:settings_help", {"settings"}) is False
    assert is_callback_in_project_keyboards("cb:settings", {"settings_help"}) is False
    assert is_callback_in_project_keyboards("cb:order:*", {"order:view"}) is True
    assert is_callback_in_project_keyboards("cb:order:edit", {"order:$item_id"}) is True

    kb = Keyboard(name="menu_kb", rows=[[Button(text="Close", callback_data="menu_close")]])
    nodes = {"cb:menu_settings": MessageNode(id="cb:menu_settings", title="menu_settings")}
    bot_map = GraphAnalyzer(nodes, {"menu_kb": kb}).build_map()
    dangling = [i for i in bot_map.issues if i.issue_type == "dangling_handler" and i.node_id == "cb:menu_settings"]
    assert len(dangling) == 1


def test_icons_json_parity_between_parse_file_and_parse_dir_and_corrupt_warning(tmp_path: Path, caplog):
    import json
    import logging

    res_dir = tmp_path / "resources"
    res_dir.mkdir()
    (res_dir / "icons.json").write_text(json.dumps({"ICON_FIRE": "🔥"}), encoding="utf-8")

    handlers_dir = tmp_path / "handlers"
    handlers_dir.mkdir()
    bot_file = handlers_dir / "main.py"
    bot_file.write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

@router.message(Command("start"))
async def cmd_start(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=ICONS.get("ICON_FIRE", "*"), callback_data="go")
    ]])
    await message.answer(f"{ICONS.get('ICON_FIRE')} Ready", reply_markup=kb)
""",
        encoding="utf-8",
    )

    dir_parser = AstParser()
    dir_parser.parse_dir(tmp_path)
    file_parser = AstParser()
    file_parser.parse_file(bot_file)

    assert dir_parser.nodes["cmd:/start"].text_template == "🔥 Ready"
    assert file_parser.nodes["cmd:/start"].text_template == "🔥 Ready"
    assert dir_parser.nodes["cmd:/start"].keyboard.all_buttons()[0].text == "🔥"
    assert file_parser.nodes["cmd:/start"].keyboard.all_buttons()[0].text == "🔥"

    (res_dir / "icons.json").write_text("{broken json", encoding="utf-8")
    broken_parser = AstParser()
    with caplog.at_level(logging.WARNING, logger="tg_flowmap.sast.parser"):
        broken_parser.parse_file(bot_file)
    assert broken_parser.nodes["cmd:/start"].text_template == "* Ready"
    assert any("Failed to load" in rec.message for rec in caplog.records)


def test_module_icons_assignment_does_not_clobber_icons_json_for_other_files(tmp_path: Path):
    import json

    (tmp_path / "icons.json").write_text(json.dumps({"ICON_WATER": "💧"}), encoding="utf-8")
    (tmp_path / "aaa.py").write_text("ICONS = load_icons()\n", encoding="utf-8")
    (tmp_path / "ccc.py").write_text('ICONS = {"LOCAL": "⚡"}\n', encoding="utf-8")
    (tmp_path / "bbb.py").write_text(
        """
@router.message(Command("water"))
async def cmd_water(message):
    await message.answer(f"{ICONS.get('ICON_WATER')} Water")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    assert parser.nodes["cmd:/water"].text_template == "💧 Water"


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

    kb_btns = [b.text for b in parser.keyboards["outer_kb"].all_buttons()]
    assert kb_btns == ["GOOD"]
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


def test_parse_dir_missing_path_and_parse_file_phase_isolation(tmp_path: Path, monkeypatch, caplog):
    missing = tmp_path / "does_not_exist"
    parser = AstParser()
    with caplog.at_level("WARNING"):
        parser.parse_dir(missing)
    assert parser.nodes == {}
    assert any(p == missing and "DirectoryNotFound" in msg for p, msg in parser.skipped_files)

    sample = tmp_path / "sample.py"
    sample.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(parser, "_extract_handlers", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    parser.parse_file(sample)
    assert any(p == sample and "RuntimeError: boom" in msg for p, msg in parser.skipped_files)
    assert sample not in parser.parsed_files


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
    assert [b.callback_data for b in parser.keyboards["ViewBuilder.build_dict"].all_buttons()] == [
        "ItemCb",
        "ItemCb",
    ]


def test_text_triggers_match_message_text_and_actionless_callbackdata(tmp_path: Path):
    (tmp_path / "routes_extra.py").write_text(
        """
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

class MyCb(CallbackData, prefix="MyCb"):
    pass

@router.message(F.text == "hello")
async def on_hello(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Trigger", callback_data=MyCb().pack())]
    ])
    await message.answer("Hello!", reply_markup=kb)

@router.message()
async def on_match(message):
    match message.text:
        case "/about":
            await message.answer("About")

@router.callback_query(MyCb.filter())
async def on_my_cb(call):
    await call.message.edit_text("Handled", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Back", callback_data="back")]]
    ))
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert "txt:hello" in parser.nodes
    assert parser.nodes["txt:hello"].trigger_type == "text"
    assert "cmd:/about" in parser.nodes

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert any(e.from_node_id == "txt:hello" and e.to_node_id == "cb:MyCb:*" for e in bot_map.edges)
    dangling = [i for i in bot_map.issues if i.issue_type == "dangling_handler"]
    assert not any("MyCb" in i.message or "txt:hello" in i.message for i in dangling)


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


def test_html_visualizer_emits_tree_refinement_and_exact_edge_lookup(tmp_path: Path):
    from tg_flowmap.core.models import BotMap, Edge, Keyboard, Button, MessageNode
    from tg_flowmap.visualizer.html_builder import HtmlVisualizer

    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(
                id="cmd:/start",
                title="Start",
                text_template="Start\n" * 10,
                keyboard=Keyboard(name="k", rows=[[Button(text="Настройки")], [Button(text="Настройки звука")]]),
            ),
            "cb:settings": MessageNode(id="cb:settings", title="Settings"),
            "cb:sound": MessageNode(id="cb:sound", title="Sound"),
        },
        edges=[
            Edge(from_node_id="cmd:/start", to_node_id="cb:settings", button_text="Настройки", callback_data="settings"),
            Edge(from_node_id="cmd:/start", to_node_id="cb:sound", button_text="Настройки звука", callback_data="sound"),
        ],
    )
    out = tmp_path / "map.html"
    HtmlVisualizer(bmap).render(out)
    html = out.read_text(encoding="utf-8")

    assert "refineTreeWithDomHeights(rootId);" in html
    assert "scheduleConnectors();" in html
    assert "matchingEdges.find(e => e.button_text === btnText)" in html


def test_callback_decorator_custom_filter_literal_not_extracted(tmp_path: Path):
    """Строковый аргумент кастомного фильтра не должен превращаться в фантомный cb:-маршрут."""
    (tmp_path / "filters.py").write_text(
        """
from aiogram import F, Router

router = Router()

@router.callback_query(RoleFilter("manager"))
async def handle_role_only(call):
    await call.message.answer("Role only")

@router.callback_query(F.data == "settings")
async def handle_settings(call):
    await call.message.answer("Settings")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert "cb:settings" in parser.nodes
    assert "cb:manager" not in parser.nodes


def test_ast_parser_node_collision_preserves_both_handlers(tmp_path: Path):
    """Коллизия node_id между модулями сохраняет оба обработчика вместо затирания."""
    (tmp_path / "a_handlers.py").write_text(
        """
from aiogram import F, Router
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

router = Router()

@router.callback_query(F.data == "open_menu")
async def open_menu_a(call):
    await call.message.edit_text(
        "Menu A",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Go", callback_data="open_menu")]]
        ),
    )
""",
        encoding="utf-8",
    )
    (tmp_path / "b_handlers.py").write_text(
        """
from aiogram import F, Router

router = Router()

@router.callback_query(F.data == "open_menu")
async def open_menu_b(call):
    await call.message.edit_text("Menu B")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert "cb:open_menu" in parser.nodes
    assert "cb:open_menu#2" in parser.nodes
    assert parser.nodes["cb:open_menu"].text_template == "Menu A"
    assert parser.nodes["cb:open_menu#2"].text_template == "Menu B"

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    dangling = [i for i in bot_map.issues if i.issue_type == "dangling_handler"]
    assert not any("open_menu" in i.node_id for i in dangling)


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
    assert buttons[0].url == "https://example.com"
    assert buttons[0].callback_data is None
    assert buttons[1].url is None
    assert buttons[1].callback_data == "next"
    assert buttons[2].url is None
    assert buttons[2].callback_data == "next"

    plain_btn = parser.keyboards["plain_url_kb"].all_buttons()[0]
    assert plain_btn.url == "https://example.org"
    assert plain_btn.callback_data is None

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    dead_ends = [i for i in bot_map.issues if i.issue_type == "dead_end"]
    assert dead_ends == []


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
    invalid_issues = [i for i in bot_map.issues if i.issue_type == "invalid_button"]
    dead_ends = [i for i in bot_map.issues if i.issue_type == "dead_end"]
    assert invalid_issues == []
    assert dead_ends == []
    assert [e for e in bot_map.edges if e.from_node_id == "cmd:/start"] == []

