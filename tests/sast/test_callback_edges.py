import json
from pathlib import Path

from tg_flowmap.cli import run_analysis


def test_strict_sast_distinguishes_callback_routes_from_commands(tmp_path):
    bot = tmp_path / "bot.py"
    bot.write_text(
        """
@router.message(CommandStart())
async def start(message):
    await message.answer("Home", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Command only", callback_data="help"),
        InlineKeyboardButton(text="Unknown value", callback_data="catalog:unknown"),
        InlineKeyboardButton(text="Menu without handler", callback_data="menu"),
        InlineKeyboardButton(text="Exact route", callback_data="catalog"),
        InlineKeyboardButton(text="Prefix route", callback_data="item:42"),
        InlineKeyboardButton(text="Alias", callback_data="catalog_alias"),
        InlineKeyboardButton(text="Callback alias for shared handler", callback_data="shared_alias"),
    ]]))

@router.message(Command("help"))
async def show_help(message):
    await message.answer("Help page")

def handle_callback(call):
    if call.data == "catalog" or call.data == "catalog_alias":
        send_message("Catalog")
    if call.data.startswith("item:"):
        send_message("Item selected")

def handle_update(message, call):
    if message.text == "/shared" or call.data == "shared_alias":
        send_message("Shared page")
""",
        encoding="utf-8",
    )
    output = tmp_path / "graph.json"

    assert run_analysis(bot, output_json=output, strict=True) == 1
    graph = json.loads(output.read_text(encoding="utf-8"))
    edges = {edge["callback_data"]: (edge["to_node_id"], edge["status"]) for edge in graph["edges"]}
    assert edges == {
        "help": ("unresolved:help", "dead_end"),
        "catalog:unknown": ("unresolved:catalog:unknown", "dead_end"),
        "menu": ("unresolved:menu", "dead_end"),
        "catalog": ("cb:catalog", "ok"),
        "catalog_alias": ("cb:catalog", "ok"),
        "item:42": ("cb:item:*", "dynamic"),
        "shared_alias": ("cmd:/shared", "ok"),
    }
    assert sum(issue["issue_type"] == "dead_end" for issue in graph["issues"]) == 3


def test_broken_back_button_still_emits_missing_back_warning():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    inline_broken_kb = Keyboard(
        name="sub_kb",
        rows=[[Button(text="Назад", callback_data="missing_menu")]],
        keyboard_type="inline",
    )
    reply_broken_kb = Keyboard(
        name="reply_kb",
        rows=[[Button(text="Назад", callback_data=None)]],
        keyboard_type="reply",
    )
    valid_kb = Keyboard(
        name="valid_kb",
        rows=[[Button(text="Назад", callback_data="menu")]],
        keyboard_type="inline",
    )

    nodes = {
        "cb:menu": MessageNode(id="cb:menu", title="Menu", text_template="Main"),
        "cb:broken_inline": MessageNode(
            id="cb:broken_inline",
            title="Broken Inline",
            text_template="Sub",
            keyboard=inline_broken_kb,
        ),
        "cb:broken_reply": MessageNode(
            id="cb:broken_reply",
            title="Broken Reply",
            text_template="Sub2",
            keyboard=reply_broken_kb,
        ),
        "cb:valid": MessageNode(
            id="cb:valid",
            title="Valid",
            text_template="Sub3",
            keyboard=valid_kb,
        ),
    }

    analyzer = GraphAnalyzer(
        nodes=nodes,
        keyboards={"sub_kb": inline_broken_kb, "reply_kb": reply_broken_kb, "valid_kb": valid_kb},
    )
    bot_map = analyzer.build_map()

    missing_back_nodes = {i.node_id for i in bot_map.issues if i.issue_type == "missing_back"}
    assert "cb:broken_inline" in missing_back_nodes
    assert "cb:broken_reply" in missing_back_nodes
    assert "cb:valid" not in missing_back_nodes


def test_build_map_returns_isolated_collections():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    kb = Keyboard(name="sub_kb", rows=[[Button(text="Dead", callback_data="no_handler")]])
    nodes = {
        "cmd:/start": MessageNode(id="cmd:/start", title="Start", text_template="Hi", keyboard=kb),
    }
    analyzer = GraphAnalyzer(nodes=nodes, keyboards={"sub_kb": kb})

    first_map = analyzer.build_map()
    first_edges_len = len(first_map.edges)
    first_issues_len = len(first_map.issues)
    first_nodes_keys = set(first_map.nodes.keys())

    assert first_edges_len > 0
    assert first_issues_len > 0

    # Mutate analyzer state and rebuild; first_map must remain unchanged
    analyzer.nodes["cb:extra"] = MessageNode(id="cb:extra", title="Extra", text_template="Extra")
    second_map = analyzer.build_map()

    assert len(first_map.edges) == first_edges_len
    assert len(first_map.issues) == first_issues_len
    assert set(first_map.nodes.keys()) == first_nodes_keys
    assert "cb:extra" in second_map.nodes
    assert "cb:extra" not in first_map.nodes


def test_analyzer_dynamic_callback_placeholder() -> None:
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    kb = Keyboard(name="dyn_kb", rows=[[Button(text="User", callback_data="$user_id")]])
    nodes = {"cmd:/start": MessageNode(id="cmd:/start", title="Start", keyboard=kb)}
    bot_map = GraphAnalyzer(nodes, {"dyn_kb": kb}).build_map()

    assert len(bot_map.edges) == 1
    assert bot_map.edges[0].status == "dynamic"
    assert bot_map.edges[0].to_node_id == "dynamic:$user_id"


def test_startswith_prefix_does_not_match_bare_callback_without_suffix(tmp_path) -> None:
    from tg_flowmap.sast.linter import is_callback_in_project_keyboards

    bot = tmp_path / "prefix_vs_bare.py"
    bot.write_text(
        """
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

class MyCb(CallbackData, prefix="MyCb"):
    pass

@router.message(CommandStart())
async def start(message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Bare", callback_data="item"),
        InlineKeyboardButton(text="Prefixed", callback_data="item:42"),
        InlineKeyboardButton(text="Actionless", callback_data=MyCb().pack()),
        InlineKeyboardButton(text="EmbeddedDyn", callback_data=f"delete_{item_id}"),
    ]])
    await message.answer("Home", reply_markup=kb)

@router.callback_query(F.data.startswith("item:"))
async def on_item_prefix(call):
    await call.message.answer("Item", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Back", callback_data="back")]]
    ))

@router.callback_query(MyCb.filter())
async def on_my_cb(call):
    await call.message.answer("MyCb")
""",
        encoding="utf-8",
    )
    output = tmp_path / "graph.json"
    run_analysis(bot, output_json=output, strict=False)
    graph = json.loads(output.read_text(encoding="utf-8"))

    edges = {e["callback_data"]: (e["to_node_id"], e["status"]) for e in graph["edges"]}
    assert edges["item"] == ("unresolved:item", "dead_end")
    assert edges["item:42"] == ("cb:item:*", "dynamic")
    assert edges["MyCb"][0] == "cb:MyCb:*"
    assert edges["delete_*"] == ("dynamic:delete_*", "dynamic")
    assert is_callback_in_project_keyboards("cb:item:*", {"item"}) is False
    assert is_callback_in_project_keyboards("cb:MyCb:*", {"MyCb"}, callback_aliases=["MyCb"]) is True


def test_duplicate_root_node_does_not_emit_missing_back() -> None:
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    kb = Keyboard(name="main_kb", rows=[[Button(text="Next", callback_data="next")]])
    nodes = {
        "cmd:/start": MessageNode(id="cmd:/start", title="/start", keyboard=kb),
        "cmd:/start#2": MessageNode(id="cmd:/start#2", title="/start", keyboard=kb),
        "cb:next": MessageNode(id="cb:next", title="Next"),
    }
    bot_map = GraphAnalyzer(nodes, {"main_kb": kb}).build_map()
    missing_back_ids = {i.node_id for i in bot_map.issues if i.issue_type == "missing_back"}
    assert "cmd:/start#2" not in missing_back_ids


def test_f_data_regexp_matches_fstring_callbacks_without_dead_end(tmp_path: Path) -> None:
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    bot_file = tmp_path / "regexp_bot.py"
    bot_file.write_text(
        '''
from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

router = Router()

def bookings_kb(bid: int, menu_target: str):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отменить запись", callback_data=f"client_cancel:{bid}")],
        [InlineKeyboardButton(text="Отменить сегодня", callback_data=f"admin_cancel:{bid}:today")],
    ])

@router.message(Command("start"))
async def start_cmd(message):
    await message.answer("Записи", reply_markup=bookings_kb(1, "start"))

@router.callback_query(F.data.regexp(r"^client_cancel:\\d+$"))
async def on_client_cancel(call):
    await call.answer("Отменено")

@router.callback_query(F.data.regexp(r"^admin_cancel:\\d+:today$"))
async def on_admin_cancel(call):
    await call.answer("Удалено")
''',
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()

    dead_ends = [i for i in bmap.issues if i.issue_type == "dead_end"]
    dangling = [i for i in bmap.issues if i.issue_type == "dangling_handler"]
    assert dead_ends == []
    assert dangling == []
    edges_from_start = [(e.to_node_id, e.status) for e in bmap.edges if e.from_node_id == "cmd:/start"]
    assert ("cb:re:^client_cancel:\\d+$", "dynamic") in edges_from_start
    assert ("cb:re:^admin_cancel:\\d+:today$", "dynamic") in edges_from_start


def test_callback_data_declared_prefix_resolves_factory_filter_without_dead_end(tmp_path: Path) -> None:
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    bot_file = tmp_path / "prefix_factory_bot.py"
    bot_file.write_text(
        '''
from aiogram import Router
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

router = Router()

class Item(CallbackData, prefix="item"):
    id: int

def catalog_kb(item_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Литерал", callback_data="item:42")],
        [InlineKeyboardButton(text="Шаблон", callback_data=f"item:{item_id}")],
    ])

@router.message(Command("start"))
async def start_cmd(message):
    await message.answer("Каталог", reply_markup=catalog_kb(7))

@router.callback_query(Item.filter())
async def on_item(call):
    await call.answer("Карточка товара")
''',
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)
    assert "cb:item:*" in parser.nodes
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert [i for i in bmap.issues if i.issue_type == "dead_end"] == []
    assert [i for i in bmap.issues if i.issue_type == "dangling_handler"] == []
    assert run_analysis(bot_file, strict=True) == 0


def test_duplicate_wildcard_and_regex_handlers_all_receive_edges(tmp_path: Path) -> None:
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    bot_file = tmp_path / "dup_patterns.py"
    bot_file.write_text(
        '''
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

def menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Заказ 42", callback_data="order:42")],
        [InlineKeyboardButton(text="Удалить 7", callback_data="del:7")],
    ])

@router.message(Command("start"))
async def cmd_start(message):
    await message.answer("Меню", reply_markup=menu_kb())

@router.callback_query(F.data.startswith("order:"))
async def on_order_a(call):
    await call.answer("Order state A")

@router.callback_query(F.data.startswith("order:"))
async def on_order_b(call):
    await call.answer("Order state B")

@router.callback_query(F.data.regexp(r"^del:\\d+$"))
async def on_del_a(call):
    await call.answer("Delete state A")

@router.callback_query(F.data.regexp(r"^del:\\d+$"))
async def on_del_b(call):
    await call.answer("Delete state B")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    assert "cb:order:*" in parser.nodes and "cb:order:*#2" in parser.nodes
    assert r"cb:re:^del:\d+$" in parser.nodes and r"cb:re:^del:\d+$#2" in parser.nodes

    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    order_targets = {(e.to_node_id, e.status) for e in bmap.edges if e.callback_data == "order:42"}
    del_targets = {(e.to_node_id, e.status) for e in bmap.edges if e.callback_data == "del:7"}
    assert order_targets == {("cb:order:*", "dynamic"), ("cb:order:*#2", "dynamic")}
    assert del_targets == {(r"cb:re:^del:\d+$", "dynamic"), (r"cb:re:^del:\d+$#2", "dynamic")}
    assert [i for i in bmap.issues if i.issue_type == "dead_end"] == []



def test_callback_matching_preserves_literal_symbols_and_normalization(tmp_path):
    source = tmp_path / "bot.py"
    source.write_text("""
@dp.message(CommandStart())
async def start(m):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Hash", callback_data="item#2"),
        InlineKeyboardButton(text="Star", callback_data="wild-other"),
        InlineKeyboardButton(text="Dollar", callback_data="cost$label"),
        InlineKeyboardButton(text="Help", callback_data="HELP"),
        InlineKeyboardButton(text="Regex", callback_data="foo"),
    ]])
    await m.answer("Start", reply_markup=kb)
@dp.callback_query(F.data == "item")
async def one(c): await c.message.answer("One")
@dp.callback_query(F.data == "item")
async def two(c): await c.message.answer("Two")
@dp.callback_query(F.data == "wild*")
async def star(c): await c.message.answer("Star")
@dp.callback_query(lambda c: c.data.lower() == "help")
async def normalized(c): await c.message.answer("Help")
@dp.callback_query(F.data.regexp(r"^foo#2"))
async def suffixed_regex(c): await c.message.answer("With suffix")
""", encoding="utf-8")
    output = tmp_path / "map.json"
    assert run_analysis(source, output_json=output, strict=True) == 1
    graph = json.loads(output.read_text(encoding="utf-8"))
    by_label = {e["button_text"]: e["status"] for e in graph["edges"]}
    assert by_label == {"Hash": "dead_end", "Star": "dead_end", "Dollar": "dead_end", "Help": "ok", "Regex": "dead_end"}


def test_callback_keeps_matching_exact_prefix_and_regex_handlers(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    source = tmp_path / "bot.py"
    source.write_text("""
@dp.callback_query(F.data == "item:42")
async def exact(c): await c.message.answer("Exact")
@dp.callback_query(F.data.startswith("item:"))
async def prefix(c): await c.message.answer("Prefix")
@dp.callback_query(F.data.regexp(r"^item:\\d+$"))
async def regex(c): await c.message.answer("Regex")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    result = GraphAnalyzer(parser.nodes, parser.keyboards)._resolve_targets("item:42")
    assert set(result) == {
        ("cb:item:42", "dynamic"),
        ("cb:item:*", "dynamic"),
        (r"cb:re:^item:\d+$", "dynamic"),
    }


def test_forward_feedback_action_does_not_count_as_return():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    profile = MessageNode(id="cb:profile", title="Profile", keyboard=Keyboard(
        name="profile", rows=[[Button(text="Feedback", callback_data="review")]],
    ))
    review = MessageNode(id="cb:review", title="Review")
    graph = GraphAnalyzer({profile.id: profile, review.id: review}, {}).build_map()

    assert any(edge.to_node_id == review.id and not edge.is_back for edge in graph.edges)
    assert any(issue.node_id == profile.id and issue.issue_type == "missing_back" for issue in graph.issues)

    nav_back = MessageNode(id="cb:step", title="Step", keyboard=Keyboard(
        name="step", rows=[[Button(text="Назад", callback_data="home")]],
    ))
    home = MessageNode(id="cb:home", title="Home")
    nav_graph = GraphAnalyzer({nav_back.id: nav_back, home.id: home}, {}).build_map()
    assert any(edge.to_node_id == home.id and edge.is_back for edge in nav_graph.edges)
    assert not any(issue.node_id == nav_back.id and issue.issue_type == "missing_back" for issue in nav_graph.issues)


def test_analyzer_rejects_multiple_actions_for_inline_button():
    from tg_flowmap.core.models import Button, Keyboard, MessageNode
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    invalid = Button(text="Invalid", callback_data="show", url="https://example.com")
    start = MessageNode(id="cmd:/start", title="Start", keyboard=Keyboard(name="start", rows=[[invalid]]))
    graph = GraphAnalyzer({start.id: start}, {}).build_map()

    assert any(issue.issue_type == "invalid_button" and issue.severity == "error" for issue in graph.issues)
    assert graph.edges == []


def test_message_reply_extracts_text_and_keyboard(tmp_path):
    from tg_flowmap.sast.parser import AstParser

    source = tmp_path / "bot.py"
    source.write_text("""
@dp.message(CommandStart())
async def start(msg):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Go", callback_data="missing_cb"),
    ]])
    await msg.reply("Hi from reply", reply_markup=kb)
""", encoding="utf-8")
    assert run_analysis(source, strict=True) == 1
    parser = AstParser()
    parser.parse_file(source)
    assert "cmd:/start" in parser.nodes
    assert parser.nodes["cmd:/start"].text_template == "Hi from reply"
    assert parser.nodes["cmd:/start"].keyboard is not None


def test_startswith_with_offset_is_ignored(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    source = tmp_path / "bot.py"
    source.write_text("""
async def on_cb(c):
    if c.data.startswith("HE", 1):
        await c.message.answer("Offset")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    assert GraphAnalyzer(parser.nodes, parser.keyboards)._resolve_targets("HELP") == [("unresolved:HELP", "dead_end")]


def test_callback_data_with_trailing_fields_requires_full_segment(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    source = tmp_path / "bot.py"
    source.write_text("""
class Item(CallbackData, prefix="item"):
    action: str
    item_id: int

@dp.callback_query(Item.filter(F.action == "show"))
async def show_item(c):
    await c.message.answer("Item")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
    assert analyzer._resolve_targets("item:show:42") == [("cb:item:show:*", "dynamic")]
    assert analyzer._resolve_targets("item:show") == [("unresolved:item:show", "dead_end")]


def test_intersect_compatible_prefix_and_regex_and_match_normalization(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    source = tmp_path / "bot.py"
    source.write_text("""
@dp.callback_query(F.data.startswith("HE") & F.data.regexp(r"^HELP$"))
async def exact_help(c):
    await c.message.answer("Help")

async def on_match(c):
    match c.data.lower():
        case "norm_cmd":
            await c.message.answer("Normalized")
""", encoding="utf-8")
    parser = AstParser()
    parser.parse_file(source)
    analyzer = GraphAnalyzer(parser.nodes, parser.keyboards)
    assert analyzer._resolve_targets("HELP") == [("cb:HE*", "dynamic")]
    assert analyzer._resolve_targets("HELLO") == [("unresolved:HELLO", "dead_end")]
    assert analyzer._resolve_targets("NORM_CMD") == [("cb:norm_cmd", "ok")]


def test_callback_data_pack_matches_filter_and_detects_missing_handler(tmp_path: Path) -> None:
    from tg_flowmap.sast.analyzer import GraphAnalyzer
    from tg_flowmap.sast.parser import AstParser

    bot_file = tmp_path / "booking_callbacks.py"
    bot_file.write_text(
        '''
from aiogram import F, Router
from aiogram.filters import CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

class HubCallback(CallbackData, prefix="hub"):
    action: str

class AppointmentCancelCallback(CallbackData, prefix="acancel"):
    action: str
    appointment_id: int

class MasterRescheduleCallback(CallbackData, prefix="mrsc"):
    action: str
    booking_id: int
    minutes: int = 0

class MasterServiceNavCallback(CallbackData, prefix="msvcnav"):
    action: str
    service_id: int

def _btn(text: str, cb: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=cb)

@router.message(CommandStart())
async def start(message, appt_id: int, bid: int, sid: int):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [_btn("Dismiss", HubCallback(action="dismiss").pack())],
        [InlineKeyboardButton(text="Skip", callback_data=AppointmentCancelCallback(action="skip_reason", appointment_id=appt_id).pack())],
        [
            InlineKeyboardButton(text="+15m", callback_data=MasterRescheduleCallback(action="shift", booking_id=bid, minutes=15).pack()),
            InlineKeyboardButton(text="+30m", callback_data=MasterRescheduleCallback(action="shift", booking_id=bid, minutes=30).pack()),
        ],
        [InlineKeyboardButton(text="Back", callback_data=MasterRescheduleCallback(action="late_back", booking_id=bid).pack())],
        [InlineKeyboardButton(text="Clear", callback_data=MasterServiceNavCallback(action="clear_photo", service_id=sid).pack())],
        [InlineKeyboardButton(text="Cancel", callback_data=MasterServiceNavCallback(action="cancel", service_id=sid).pack())],
    ])
    await message.answer("Hub", reply_markup=kb)

@router.callback_query(HubCallback.filter(F.action == "dismiss"))
async def on_dismiss(c):
    await c.answer("Dismissed")

@router.callback_query(AppointmentCancelCallback.filter(F.action == "skip_reason"))
async def on_skip(c):
    await c.answer("Skipped")

@router.callback_query(MasterRescheduleCallback.filter(F.action == "shift"))
async def on_shift(c):
    await c.answer("Shifted")

@router.callback_query(MasterRescheduleCallback.filter(F.action == "late_back"))
async def on_late_back(c):
    await c.answer("Back")

@router.callback_query(MasterServiceNavCallback.filter(F.action == "clear_photo"))
async def on_clear_photo(c):
    await c.answer("Cleared")

@router.callback_query(MasterServiceNavCallback.filter(F.action == "cancel"))
async def on_cancel_state_a(c):
    await c.answer("Cancel A")

@router.callback_query(MasterServiceNavCallback.filter(F.action == "cancel"))
async def on_cancel_state_b(c):
    await c.answer("Cancel B")
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    bmap = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()

    assert not any(i.issue_type == "dead_end" for i in bmap.issues)
    edges_by_text = [(e.button_text, e.callback_data, e.to_node_id, e.status) for e in bmap.edges]
    assert ("Dismiss", "hub:dismiss", "cb:hub:dismiss", "ok") in edges_by_text
    assert ("Skip", "acancel:skip_reason:$appt_id", "cb:acancel:skip_reason:*", "dynamic") in edges_by_text
    assert ("+15m", "mrsc:shift:$bid:15", "cb:mrsc:shift:*", "dynamic") in edges_by_text
    assert ("+30m", "mrsc:shift:$bid:30", "cb:mrsc:shift:*", "dynamic") in edges_by_text
    assert ("Back", "mrsc:late_back:$bid:*", "cb:mrsc:late_back:*", "dynamic") in edges_by_text
    assert ("Clear", "msvcnav:clear_photo:$sid", "cb:msvcnav:clear_photo:*", "dynamic") in edges_by_text
    cancel_edges = [e for e in bmap.edges if e.button_text == "Cancel"]
    assert len(cancel_edges) == 2
    assert all(e.status == "dynamic" for e in cancel_edges)
    assert run_analysis(bot_file, strict=True) == 0

    missing_handler_bot = tmp_path / "missing_cb_handler.py"
    missing_handler_bot.write_text(
        bot_file.read_text(encoding="utf-8").replace(
            '@router.callback_query(AppointmentCancelCallback.filter(F.action == "skip_reason"))\nasync def on_skip(c):\n    await c.answer("Skipped")',
            "",
        ),
        encoding="utf-8",
    )
    parser2 = AstParser()
    parser2.parse_file(missing_handler_bot)
    bmap2 = GraphAnalyzer(parser2.nodes, parser2.keyboards).build_map()
    assert any(i.issue_type == "dead_end" and "skip_reason" in i.message for i in bmap2.issues)
    assert run_analysis(missing_handler_bot, strict=True) == 1


def test_callback_filter_and_intersection_regexp_and_factory_guards():
    import ast
    import re

    from tg_flowmap.sast.callback_filters import extract_callback_decorator_specs_ast

    dec_contradict = ast.parse('callback_query_handler(F.data == "a", F.data == "b", text="x")', mode="eval").body
    assert extract_callback_decorator_specs_ast(dec_contradict, {}, allow_fallback=False) == []

    dec_both = ast.parse('callback_query_handler(F.data.startswith("order:"), text_endswith=":ok")', mode="eval").body
    specs_both = extract_callback_decorator_specs_ast(dec_both, {}, allow_fallback=False)
    assert len(specs_both) == 1
    assert specs_both[0].route.matches("order:42:ok") is True
    assert specs_both[0].route.matches("order:42:no") is False

    dec_re = ast.parse('callback_query_handler(regexp=re.compile(r"^item:", re.I))', mode="eval").body
    specs_re = extract_callback_decorator_specs_ast(dec_re, {}, allow_fallback=False)
    assert len(specs_re) == 1
    assert specs_re[0].route.regex_flags & re.IGNORECASE

    dec_unknown_filter = ast.parse("callback_query(UserFilter.filter())", mode="eval").body
    assert extract_callback_decorator_specs_ast(dec_unknown_filter, {}, allow_fallback=False) == []

    dec_multi_field = ast.parse('callback_query(MyCb.filter(F.action == "buy", F.type == "vip"))', mode="eval").body
    specs_mf = extract_callback_decorator_specs_ast(
        dec_multi_field,
        {},
        callback_prefixes={"MyCb": "my"},
        callback_fields={"MyCb": ("action", "type")},
        allow_fallback=False,
    )
    assert len(specs_mf) == 1
    assert specs_mf[0].route.value == "my:buy:"
