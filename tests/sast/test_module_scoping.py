import tempfile
from pathlib import Path

from tg_flowmap.sast.parser import AstParser


def test_constants_scoped_by_module_with_unambiguous_fallback():
    code_a = """
TITLE = "Module A Title"
SHARED_BRAND = "SuperBot"

def get_kb():
    return {
        "inline_keyboard": [
            [{"text": TITLE, "callback_data": "a_data"}]
        ]
    }
"""
    code_b = """
TITLE = "Module B Title"

def get_other_kb():
    return {
        "inline_keyboard": [
            [{"text": TITLE, "callback_data": "b_data"}, {"text": SHARED_BRAND, "callback_data": "brand"}]
        ]
    }
"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        file_a = tmp_path / "mod_a.py"
        file_b = tmp_path / "mod_b.py"
        file_a.write_text(code_a, encoding="utf-8")
        file_b.write_text(code_b, encoding="utf-8")

        parser = AstParser()
        parser.parse_dir(tmp_path)

        kb_a = parser.get_keyboard("get_kb", file_a)
        assert kb_a is not None
        assert kb_a.rows[0][0].text == "Module A Title"

        kb_b = parser.get_keyboard("get_other_kb", file_b)
        assert kb_b is not None
        assert kb_b.rows[0][0].text == "Module B Title"
        assert kb_b.rows[0][1].text == "SuperBot"


def test_keyboards_scoped_by_module_and_unambiguous_resolution():
    code_admin = """
def menu_kb():
    return {
        "inline_keyboard": [
            [{"text": "Admin Button", "callback_data": "admin:manage"}]
        ]
    }

@router.callback_query(F.data == "admin_entry")
async def handle_admin(call):
    await call.message.answer("Admin Area", reply_markup=menu_kb())
"""
    code_user = """
def menu_kb():
    return {
        "inline_keyboard": [
            [{"text": "User Button", "callback_data": "user:view"}]
        ]
    }

def unique_user_kb():
    return {
        "inline_keyboard": [
            [{"text": "Help Button", "callback_data": "user:help"}]
        ]
    }

@router.callback_query(F.data == "user_entry")
async def handle_user(call):
    await call.message.answer("User Area", reply_markup=menu_kb())
"""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        file_admin = tmp_path / "admin.py"
        file_user = tmp_path / "user.py"
        file_admin.write_text(code_admin, encoding="utf-8")
        file_user.write_text(code_user, encoding="utf-8")

        parser = AstParser()
        parser.parse_dir(tmp_path)

        # Both keyboards exist under qualified names
        assert "admin.menu_kb" in parser.keyboards
        assert "user.menu_kb" in parser.keyboards

        # File-scoped resolution resolves correctly
        admin_kb = parser.get_keyboard("menu_kb", file_admin)
        assert admin_kb is not None
        assert admin_kb.rows[0][0].callback_data == "admin:manage"

        user_kb = parser.get_keyboard("menu_kb", file_user)
        assert user_kb is not None
        assert user_kb.rows[0][0].callback_data == "user:view"

        # Unambiguous keyboard can be looked up bare or from any file
        unique_kb = parser.get_keyboard("unique_user_kb")
        assert unique_kb is not None
        assert unique_kb.rows[0][0].callback_data == "user:help"

        # Message nodes got the correct keyboards attached
        admin_node = next(n for n in parser.nodes.values() if Path(n.source_file).name == "admin.py")
        user_node = next(n for n in parser.nodes.values() if Path(n.source_file).name == "user.py")

        assert admin_node.keyboard is not None
        assert admin_node.keyboard.rows[0][0].callback_data == "admin:manage"

        assert user_node.keyboard is not None
        assert user_node.keyboard.rows[0][0].callback_data == "user:view"


def test_false_boolean_branch_does_not_create_admin_callback(tmp_path):
    path = tmp_path / "sample.py"
    path.write_text(
        '''
SHOW_ADMIN = False
def keyboard():
    return {"inline_keyboard": [[{
        "text": "Open",
        "callback_data": "admin" if SHOW_ADMIN and True else "user"
    }]]}
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(path)
    buttons = parser.keyboards["keyboard"].all_buttons()
    assert [button.callback_data for button in buttons] == ["user"]


def test_same_stem_subdirectories_do_not_collide_or_leak_constants(tmp_path: Path):
    admin_dir = tmp_path / "admin"
    user_dir = tmp_path / "user"
    admin_dir.mkdir()
    user_dir.mkdir()

    admin_file = admin_dir / "handlers.py"
    user_file = user_dir / "handlers.py"
    admin_file.write_text(
        """
TITLE = "Admin Panel"

def menu_kb():
    return {"inline_keyboard": [[{"text": TITLE, "callback_data": "admin:open"}]]}

@router.callback_query(F.data == "admin_open")
async def on_admin(call):
    await call.message.answer("Admin", reply_markup=menu_kb())
""",
        encoding="utf-8",
    )
    user_file.write_text(
        """
TITLE = "User Panel"

def menu_kb():
    return {"inline_keyboard": [[{"text": TITLE, "callback_data": "user:open"}]]}

@router.callback_query(F.data == "user_open")
async def on_user(call):
    await call.message.answer("User", reply_markup=menu_kb())
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    admin_kb = parser.get_keyboard("menu_kb", admin_file)
    user_kb = parser.get_keyboard("menu_kb", user_file)
    assert admin_kb is not None and admin_kb.rows[0][0].text == "Admin Panel"
    assert admin_kb.rows[0][0].callback_data == "admin:open"
    assert user_kb is not None and user_kb.rows[0][0].text == "User Panel"
    assert user_kb.rows[0][0].callback_data == "user:open"

    assert parser.get_keyboard("handlers.menu_kb") is None
    assert parser.get_keyboard("handlers.menu_kb", admin_file) is None

    dotted_admin = parser.get_keyboard("admin.handlers.menu_kb")
    dotted_user = parser.get_keyboard("user.handlers.menu_kb")
    assert dotted_admin is admin_kb
    assert dotted_user is user_kb


def test_anonymous_inline_keyboards_same_line_across_modules_do_not_collide(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    mod_a = tmp_path / "hub.py"
    mod_b = tmp_path / "other.py"
    shared_template = """from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
@router.callback_query(F.data == "{cb}")
async def h(call):
    await call.message.answer("Body", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Go", callback_data="{next_cb}")]]))
"""
    mod_a.write_text(shared_template.format(cb="menu", next_cb="a_next"), encoding="utf-8")
    mod_b.write_text(shared_template.format(cb="item_close", next_cb="b_next"), encoding="utf-8")

    parser = AstParser()
    parser.parse_dir(tmp_path)

    assert parser.nodes["cb:menu"].keyboard is not None
    assert parser.nodes["cb:item_close"].keyboard is not None
    assert parser.nodes["cb:menu"].keyboard.name != parser.nodes["cb:item_close"].keyboard.name

    bot_map = GraphAnalyzer(parser.nodes, parser.keyboards).build_map()
    assert not any(i.issue_type == "duplicate_screen" for i in bot_map.issues)


def test_nested_attribute_reply_markup_resolves_class_keyboard(tmp_path: Path):
    bot_file = tmp_path / "nested_kb.py"
    bot_file.write_text(
        """
class kb:
    MENU = {"inline_keyboard": [[{"text": "Go", "callback_data": "go"}]]}

class View:
    def __init__(self):
        self.kb = kb

    @router.callback_query(F.data == "open")
    async def show(self, call):
        await call.message.answer("Hi", reply_markup=self.kb.MENU)
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_file(bot_file)

    node = parser.nodes["cb:open"]
    assert node.keyboard is not None
    assert node.keyboard.all_buttons()[0].callback_data == "go"


def test_same_keyboard_name_in_different_modules_does_not_strip_child_keyboard_or_hide_missing_back(
    tmp_path: Path,
):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    mod_a = tmp_path / "a_menu.py"
    mod_b = tmp_path / "b_orders.py"

    mod_a.write_text(
        """
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

def build_kb():
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Заказы", callback_data="order_cancel")]]
    )

@router.message(Command("start"))
async def cmd_start(msg):
    await msg.answer("Старт", reply_markup=build_kb())

@router.callback_query(F.data == "menu")
async def cb_menu(call):
    await call.message.answer("Меню", reply_markup=build_kb())

@router.callback_query(F.data == "hub_close")
async def cb_hub_close(call):
    await call.message.answer("Закрыть", reply_markup=build_kb())
""",
        encoding="utf-8",
    )

    mod_b.write_text(
        """
from aiogram import F, Router
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router()

def build_kb():
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Подтвердить", callback_data="confirm_step")]]
    )

@router.callback_query(F.data == "order_cancel")
async def cb_order_cancel(call):
    await call.message.answer("Отменить заказ?", reply_markup=build_kb())

@router.callback_query(F.data == "confirm_step")
async def cb_confirm_step(call):
    await call.message.answer("Готово")
""",
        encoding="utf-8",
    )

    parser = AstParser()
    parser.parse_dir(tmp_path)

    # Genuine same-module hub return still consolidates to cb:menu
    assert "cb:hub_close" in parser.hub_return_nodes
    assert parser.nodes["cb:hub_close"].keyboard is None

    # Different module keyboard named build_kb must keep its buttons and not turn into hub return
    order_cancel_node = parser.nodes["cb:order_cancel"]
    assert "cb:order_cancel" not in parser.hub_return_nodes
    assert order_cancel_node.keyboard is not None
    assert [btn.callback_data for btn in order_cancel_node.keyboard.all_buttons()] == ["confirm_step"]

    bmap = GraphAnalyzer(
        parser.nodes,
        parser.keyboards,
        screen_aliases=parser.screen_aliases,
        hub_return_nodes=parser.hub_return_nodes,
    ).build_map()
    assert any(e.from_node_id == "cb:order_cancel" and e.to_node_id == "cb:confirm_step" for e in bmap.edges)
    assert any(
        i.issue_type == "missing_back" and i.node_id == "cb:order_cancel"
        for i in bmap.issues
    )


