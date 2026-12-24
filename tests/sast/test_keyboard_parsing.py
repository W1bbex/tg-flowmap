from __future__ import annotations

from pathlib import Path

from tg_flowmap.core.models import Button
from tg_flowmap.sast.analyzer import GraphAnalyzer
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


def test_button_helpers_resolve_without_false_invalid_button(tmp_path: Path):
    from tg_flowmap.cli import run_analysis
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    proj_dir = tmp_path / "emoji_like"
    proj_dir.mkdir()
    (proj_dir / "callbacks.py").write_text(
        """
from aiogram.filters.callback_data import CallbackData

class LanguageCallback(CallbackData, prefix="lang"):
    code: str
""",
        encoding="utf-8",
    )
    (proj_dir / "helpers.py").write_text(
        """
from aiogram.types import InlineKeyboardButton
from callbacks import LanguageCallback

def language_button(i18n, code: str, current: str) -> InlineKeyboardButton:
    label = f"✓ {code}" if code == current else code
    return InlineKeyboardButton(
        text=label,
        callback_data=LanguageCallback(code=code).pack(),
    )
""",
        encoding="utf-8",
    )
    (proj_dir / "handlers.py").write_text(
        """
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup
from callbacks import LanguageCallback
from helpers import language_button

router = Router()

@router.message(Command("language"))
async def cmd_lang(msg, i18n, code, current):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        language_button(i18n, code, current),
    ]])
    await msg.answer("Choose", reply_markup=kb)

@router.callback_query(LanguageCallback.filter())
async def on_lang(call):
    await call.answer("OK")
""",
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_dir(proj_dir)
    btn = parser.nodes["cmd:/language"].keyboard.all_buttons()[0]
    assert btn.url is None
    assert btn.callback_data == "lang:$code"
    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert not any(i.issue_type == "invalid_button" for i in bot_map.issues)
    assert any(e.from_node_id == "cmd:/language" and e.to_node_id == "cb:lang:*" for e in bot_map.edges)
    assert run_analysis(proj_dir, strict=True) == 0

    unresolved_file = tmp_path / "opaque_helper.py"
    unresolved_file.write_text(
        """
from external_ui import external_btn

@dp.message(CommandStart())
async def start(msg, i18n, code, current):
    kb = InlineKeyboardMarkup(inline_keyboard=[[external_btn(i18n, code, current)]])
    await msg.answer("Hi", reply_markup=kb)
""",
        encoding="utf-8",
    )
    parser2 = AstParser()
    parser2.parse_file(unresolved_file)
    ext_btn = parser2.nodes["cmd:/start"].keyboard.all_buttons()[0]
    assert ext_btn.unverified is True
    assert ext_btn.url is None
    assert ext_btn.callback_data is None
    bot_map2 = GraphAnalyzer(parser2.nodes, parser2.keyboards).build_map()
    assert [i for i in bot_map2.issues if i.issue_type in ("invalid_button", "dead_end")] == []
    assert run_analysis(unresolved_file, strict=True) == 0

    explicit_bad = tmp_path / "explicit_two_actions.py"
    explicit_bad.write_text(
        """
@dp.message(CommandStart())
async def start(msg):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Bad", url="https://example.com", callback_data="x"),
    ]])
    await msg.answer("Bad", reply_markup=kb)
""",
        encoding="utf-8",
    )
    parser3 = AstParser()
    parser3.parse_file(explicit_bad)
    bot_map3 = GraphAnalyzer(parser3.nodes, parser3.keyboards).build_map()
    assert any(i.issue_type == "invalid_button" and i.severity == "error" for i in bot_map3.issues)
    assert run_analysis(explicit_bad, strict=True) == 1


def test_cross_module_keyboard_resolves_stem_collision_and_keeps_genuine_ambiguity(tmp_path: Path):
    pkg = tmp_path / "app"
    (pkg / "handlers").mkdir(parents=True)
    (pkg / "keyboards").mkdir(parents=True)

    (pkg / "keyboards" / "currency.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="USD", callback_data="cur:usd"),
        InlineKeyboardButton(text="Back", callback_data="menu"),
    ]])
""",
        encoding="utf-8",
    )
    (pkg / "handlers" / "currency.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from app.keyboards import currency

router = Router()

@router.message(CommandStart())
async def start_cmd(message):
    await message.answer("Pick", reply_markup=currency.keyboard())

@router.callback_query(F.data == "cur:usd")
async def pick_usd(call):
    await call.message.edit_text("USD chosen")

@router.callback_query(F.data == "menu")
async def back_menu(call):
    await call.message.edit_text("Menu")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)
    start_node = parser.nodes.get("cmd:/start")
    assert start_node is not None
    assert start_node.keyboard is not None
    assert [b.callback_data for b in start_node.keyboard.all_buttons()] == ["cur:usd", "menu"]

    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert {(e.from_node_id, e.to_node_id) for e in bmap.edges} >= {
        ("cmd:/start", "cb:cur:usd"),
        ("cmd:/start", "cb:menu"),
    }

    # Genuine ambiguity: two modules with the same stem BOTH define `keyboard()`
    # and the caller has no import pointing to either one.
    amb_dir = tmp_path / "ambiguous_case"
    (amb_dir / "mod_a").mkdir(parents=True)
    (amb_dir / "mod_b").mkdir(parents=True)
    (amb_dir / "mod_a" / "currency.py").write_text(
        """
def keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="A", callback_data="a")]])
""",
        encoding="utf-8",
    )
    (amb_dir / "mod_b" / "currency.py").write_text(
        """
def keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="B", callback_data="b")]])
""",
        encoding="utf-8",
    )
    (amb_dir / "handler.py").write_text(
        """
@router.message(CommandStart())
async def start_amb(message):
    await message.answer("Amb", reply_markup=currency.keyboard())
""",
        encoding="utf-8",
    )

    amb_parser = AstParser()
    amb_parser.parse_dir(amb_dir)
    assert amb_parser.nodes["cmd:/start"].keyboard is None


def test_stage2_restores_create_inheritance_builders_row_helpers_ifexp_chunking_and_if_elif(tmp_path: Path):
    (tmp_path / "callbacks.py").write_text(
        """
from aiogram.filters.callback_data import CallbackData

class BaseCallback(CallbackData, prefix="base"):
    level: int
    page: int = 0

class AnnCallback(BaseCallback, prefix="ann"):
    topic: str = "all"
""",
        encoding="utf-8",
    )
    (tmp_path / "helpers.py").write_text(
        """
from aiogram.types import InlineKeyboardButton

def _nav_row(with_back: bool = True) -> list[InlineKeyboardButton]:
    buttons: list[InlineKeyboardButton] = []
    if with_back:
        buttons.append(InlineKeyboardButton(text="Back", callback_data="nav:back"))
    return buttons
""",
        encoding="utf-8",
    )
    (tmp_path / "kbs.py").write_text(
        """
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from callbacks import AnnCallback
from helpers import _nav_row

MOD_TOPICS = InlineKeyboardMarkup(resize_keyboard=True).add(
    InlineKeyboardButton(text="T1", callback_data="topic:1")
)
MOD_TOPICS.add(InlineKeyboardButton(text="T2", callback_data="topic:2"))

def panel_kb(mode: str, items: list[dict], cond: bool):
    rows = []
    for item in items:
        if mode == "a":
            cb = f"rem:paused:{item['id']}"
        elif mode == "b":
            cb = f"rem:off:{item['id']}"
        else:
            cb = f"rem:on:{item['id']}"
        rows.append([InlineKeyboardButton(text="Row", callback_data=cb)])
    term_cb = "sea:try:1" if cond else "sea:noop"
    rows.append([InlineKeyboardButton(text="Cell", callback_data=term_cb)])
    rows.append(_nav_row(with_back=True))
    return InlineKeyboardMarkup(inline_keyboard=rows)

def chunk_kb(prefix: str):
    btns = [InlineKeyboardButton(text="X", callback_data=f"{prefix}:x")]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)

def builder_create_kb():
    buttons = []
    buttons.append(InlineKeyboardButton(text="Ann", callback_data=AnnCallback.create(level=0)))
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(*buttons)
    return kb
""",
        encoding="utf-8",
    )
    (tmp_path / "handlers.py").write_text(
        """
from aiogram import F, Router
from aiogram.filters import CommandStart
from kbs import panel_kb, chunk_kb, builder_create_kb, MOD_TOPICS

router = Router()

async def safe_edit(msg, text: str, reply_markup=None):
    await msg.edit_text(text, reply_markup=reply_markup)

@router.message(CommandStart())
async def start(m):
    await m.answer("Chunk", reply_markup=chunk_kb("lang"))

@router.callback_query(F.data == "lang:x")
async def on_lang(call):
    await safe_edit(call.message, "Panel", reply_markup=panel_kb("a", [], True))

@router.callback_query(F.data == "nav:back")
async def on_back(call):
    await call.message.edit_text("B", reply_markup=builder_create_kb())

@router.callback_query(F.data.startswith("rem:paused:"))
async def on_paused(call):
    await call.answer("P")

@router.callback_query(F.data.startswith("rem:off:"))
async def on_off(call):
    await call.answer("O")

@router.callback_query(F.data.startswith("rem:on:"))
async def on_on(call):
    await call.answer("N")

@router.callback_query(F.data == "sea:noop")
async def on_noop(call):
    await call.answer("Noop")

@router.callback_query(F.data.startswith("sea:try:"))
async def on_try(call):
    await call.answer("Try")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert [b.callback_data for b in parser.keyboards["MOD_TOPICS"].all_buttons()] == ["topic:1", "topic:2"]

    builder_cbs = [b.callback_data for b in parser.keyboards["builder_create_kb"].all_buttons()]
    assert builder_cbs == ["ann:0:*:*"]

    panel_cbs = [b.callback_data for b in parser.keyboards["panel_kb"].all_buttons()]
    assert {"rem:paused:*", "rem:off:*", "rem:on:*", "sea:try:1", "sea:noop", "nav:back"} <= set(panel_cbs)

    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        discovered_callbacks=parser.state.discovered_callbacks,
        unparsed_registrations=parser.unparsed_registrations,
    ).build_map()
    edges = {(e.from_node_id, e.to_node_id) for e in bmap.edges}
    assert ("cmd:/start", "cb:lang:x") in edges
    assert ("cb:lang:x", "cb:nav:back") in edges
    assert [i for i in bmap.issues if i.issue_type == "dangling_handler"] == []


def test_registered_keyboard_helper_qualification(tmp_path: Path):
    import ast

    from tg_flowmap.sast.keyboard_parser import KeyboardParser
    from tg_flowmap.sast.keyboard_store import KeyboardStore
    from tg_flowmap.sast.parse_state import AstParseState

    def parse_call(source: str) -> ast.Call:
        node = ast.parse(source, mode="eval").body
        assert isinstance(node, ast.Call)
        return node

    caller = tmp_path / "handlers.py"
    first = tmp_path / "main" / "helpers.py"
    second = tmp_path / "other" / "helpers.py"
    first_definition = ast.parse("def cell(): return 'first'").body[0]
    second_definition = ast.parse("def cell(): return 'second'").body[0]
    assert isinstance(first_definition, ast.FunctionDef)
    assert isinstance(second_definition, ast.FunctionDef)
    state = AstParseState()
    state.current_filepath = caller
    state.file_imports[str(caller)] = {"chosen": "main.helpers", "cell_alias": "main.helpers.cell"}
    state.stem_to_files["helpers"] = {str(first), str(second)}
    first_helper = (first_definition, first)
    for helper_map in (state.module_row_helpers, state.module_button_helpers):
        helper_map[str(first)] = {"cell": first_helper}
        helper_map[str(second)] = {"cell": (second_definition, second)}
        helper_map[str(caller)] = {"cell": (second_definition, caller)}

    parser = KeyboardParser(state, KeyboardStore(state))
    for lookup in (parser._lookup_row_helper, parser._lookup_button_helper):
        assert lookup(parse_call("chosen.cell()"), None) == first_helper
        assert lookup(parse_call("cell_alias()"), caller) == first_helper
        # A qualified ambiguous reference must not fall back to the local "cell".
        assert lookup(parse_call("helpers.cell()"), caller) is None


def test_button_parser_back_prefix_and_none_request_flag():
    import ast

    from tg_flowmap.sast.button_parser import parse_button_call, parse_helper_call

    assert parse_helper_call(ast.parse("backup_status()", mode="eval").body, {}) is None
    assert parse_helper_call(ast.parse("backend_url()", mode="eval").body, {}) is None
    btn_back = parse_helper_call(ast.parse("back_button('menu')", mode="eval").body, {})
    assert btn_back is not None and btn_back.callback_data == "menu"

    btn_req = parse_button_call(
        ast.parse("KeyboardButton(text='Phone', request_contact=flag)", mode="eval").body,
        {"flag": None},
        {},
        set(),
    )
    assert btn_req.request_kind is None


def test_keyboard_specializer_simultaneous_substitution():
    from tg_flowmap.core.models import Button, Keyboard
    from tg_flowmap.sast.keyboard_specializer import _rewrite_kb_callbacks

    kb = Keyboard(
        name="confirm_kb",
        rows=[[Button(text="Yes", callback_data="yes_confirm"), Button(text="No", callback_data="no_confirm")]],
    )
    rewritten = _rewrite_kb_callbacks(kb, "confirm_kb:spec", {"yes": "no_step", "no": "back"})
    assert rewritten is not None
    cbs = [b.callback_data for b in rewritten.all_buttons()]
    assert cbs == ["no_step_confirm", "back_confirm"]


def test_redos_guard_and_bool_flag_rejection():
    import ast

    from tg_flowmap.core.routes import RoutePattern
    from tg_flowmap.sast.callback_matching import eval_re_flags, match_callback_regex

    assert match_callback_regex("a" * 40 + "!", r"^(a+)+$") is False
    assert RoutePattern("callback", r"^(a+)+$", "regex").matches("a" * 40 + "!") is False
    assert eval_re_flags(ast.parse("True", mode="eval").body) == (0, False)


def test_command_list_parser_empty_comp_and_invalid_const():
    import ast

    from tg_flowmap.sast.command_list_parser import CommandListParser
    from tg_flowmap.sast.parse_state import AstParseState

    state = AstParseState()
    parser = CommandListParser(state, {}, {}, lambda *a, **k: set())
    comp = ast.parse("[BotCommand(c, d) for c, d in []]", mode="eval").body
    assert parser._parse_comprehension(comp, {}, None, None, True) is True
    assert state.ambiguous_menu_commands is False

    found, has_unresolved = parser._parse_const_command_list(
        [{"command": None}, {"command": ""}, {"command": "$dyn"}, {"command": "help"}], True
    )
    assert found is True
    assert has_unresolved is True
    assert state.registered_menu_commands == {"help"}
