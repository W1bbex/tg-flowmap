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
