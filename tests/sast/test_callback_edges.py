import json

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
