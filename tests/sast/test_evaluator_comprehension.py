"""Регрессионные тесты парсера и вычислений AST:
- Унарный оператор 'not' в evaluate_ast_node
- Защита от TypeError (unhashable types) при обращении к dict.get и Subscript
- aiogram 3 CallbackData с методом .pack()
- Сохранение метаданных кнопок в list comprehension (url, style, emoji_id)
"""

import ast
from pathlib import Path

from tg_flowmap.sast.evaluator import evaluate_ast_node
from tg_flowmap.sast.parser import AstParser


def test_evaluator_unary_not():
    """Проверка корректности вычисления унарного 'not'."""
    node_not_true = ast.parse("not True", mode="eval").body
    assert evaluate_ast_node(node_not_true) is False

    node_not_false = ast.parse("not False", mode="eval").body
    assert evaluate_ast_node(node_not_false) is True

    node_not_zero = ast.parse("not 0", mode="eval").body
    assert evaluate_ast_node(node_not_zero) is True

    node_not_str = ast.parse("not 'hello'", mode="eval").body
    assert evaluate_ast_node(node_not_str) is False

    # Неразрешенные динамические переменные ($var) не должны сворачиваться в False
    node_not_var = ast.parse("not is_admin", mode="eval").body
    assert evaluate_ast_node(node_not_var) is None

    node_not_call = ast.parse("not check_access()", mode="eval").body
    assert evaluate_ast_node(node_not_call) is None


def test_evaluator_binop_arithmetic():
    """Проверка целочисленной и строковой арифметики в бинарных операциях."""
    assert evaluate_ast_node(ast.parse("5 * 2", mode="eval").body) == 10
    assert evaluate_ast_node(ast.parse("10 + 5", mode="eval").body) == 15
    assert evaluate_ast_node(ast.parse("20 - 7", mode="eval").body) == 13
    assert evaluate_ast_node(ast.parse("15 // 4", mode="eval").body) == 3
    assert evaluate_ast_node(ast.parse("10 / 2", mode="eval").body) == 5.0
    assert evaluate_ast_node(ast.parse("14 % 5", mode="eval").body) == 4
    assert evaluate_ast_node(ast.parse("3 * 'abc'", mode="eval").body) == "abcabcabc"
    assert evaluate_ast_node(ast.parse("'abc' * 2", mode="eval").body) == "abcabc"
    assert evaluate_ast_node(ast.parse("'foo' + 'bar'", mode="eval").body) == "foobar"
    assert evaluate_ast_node(ast.parse("10 // 0", mode="eval").body) is None


def test_evaluator_unhashable_types_graceful_handling():
    """Проверка, что нехэшируемые типы (list, dict) не роняют evaluate_ast_node с TypeError."""
    local_vars = {"my_dict": {"a": 1, "b": 2}, "my_list": [1, 2, 3]}

    # dict.get with list as key
    node_get = ast.parse("my_dict.get(my_list, 'default_val')", mode="eval").body
    assert evaluate_ast_node(node_get, local_vars) == "default_val"

    # Subscript with list as key: my_dict[my_list]
    node_sub = ast.parse("my_dict[my_list]", mode="eval").body
    assert evaluate_ast_node(node_sub, local_vars) is None


def test_aiogram3_callback_pack_parsing(tmp_path: Path):
    """Проверка извлечения имени фабрики при вызове MyCallback(action='pay').pack()."""
    code = (
        "from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup\n\n"
        "def get_kb():\n"
        "    buttons = [\n"
        "        [InlineKeyboardButton(\n"
        "            text='PayNow',\n"
        "            callback_data=OrderCallback(action='pay', order_id=42).pack(),\n"
        "        )]\n"
        "    ]\n"
        "    return InlineKeyboardMarkup(inline_keyboard=buttons)\n"
    )
    test_file = tmp_path / "bot_pack.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    found_btn = None
    for kb in parser.keyboards.values():
        for row in kb.rows:
            for b in row:
                if b.text == "PayNow":
                    found_btn = b
                    break
    assert found_btn is not None
    assert found_btn.callback_data == "OrderCallback:pay"


def test_button_comprehension_metadata_preserved(tmp_path: Path):
    """Проверка сохранения url, style, icon_custom_emoji_id при генерации из list comprehension."""
    code = (
        "CATEGORIES = ['Clothes', 'Shoes']\n\n"
        "def get_kb():\n"
        "    buttons = [\n"
        "        InlineKeyboardButton(\n"
        "            text=cat,\n"
        "            callback_data='cat_select',\n"
        "            url='https://example.com',\n"
        "            icon_custom_emoji_id='54321',\n"
        "        )\n"
        "        for cat in CATEGORIES\n"
        "    ]\n"
        "    return InlineKeyboardMarkup(inline_keyboard=[buttons])\n"
    )
    test_file = tmp_path / "bot_comp.py"
    test_file.write_text(code, encoding="utf-8")

    parser = AstParser()
    parser.parse_file(test_file)

    all_btns = []
    for kb in parser.keyboards.values():
        for row in kb.rows:
            all_btns.extend(row)

    assert len(all_btns) >= 2
    for b in all_btns:
        assert b.callback_data == "cat_select"
        assert b.url == "https://example.com"
        assert b.icon_custom_emoji_id == "54321"


def test_evaluator_joined_str_conversions_format_specs_and_empty_string():
    local_vars = {"num": 7, "hex_val": 255, "word": "hi", "empty": ""}

    assert evaluate_ast_node(ast.parse("f'id_{num:04d}'", mode="eval").body, local_vars) == "id_0007"
    assert evaluate_ast_node(ast.parse("f'hex_{hex_val:04x}'", mode="eval").body, local_vars) == "hex_00ff"
    assert evaluate_ast_node(ast.parse("f'{word!r}'", mode="eval").body, local_vars) == "'hi'"
    assert evaluate_ast_node(ast.parse("f'{word!s:>4}'", mode="eval").body, local_vars) == "  hi"
    assert evaluate_ast_node(ast.parse("f'{\"п\"!a}'", mode="eval").body, local_vars) == "'\\u043f'"
    assert evaluate_ast_node(ast.parse("f'prefix_{empty}_suffix'", mode="eval").body, local_vars) == "prefix__suffix"
    assert evaluate_ast_node(ast.parse("f'{unknown:04d}'", mode="eval").body, local_vars) == "*"


def test_evaluator_dict_unpacking():
    tree = ast.parse("{'a': 1, **{'b': 2}}").body[0].value
    res = evaluate_ast_node(tree)
    assert res == {"a": 1, "b": 2}


def test_evaluator_guards_overflow_and_large_int_conversions():
    big_float_int = ast.Constant(10**400)
    div_node = ast.BinOp(left=big_float_int, op=ast.Div(), right=ast.Constant(2.0))
    assert evaluate_ast_node(div_node) is None

    sub_bool_node = ast.BinOp(left=ast.Constant(5), op=ast.Sub(), right=ast.Constant(True))
    assert evaluate_ast_node(sub_bool_node) is None

    huge_int = 10**5000
    fstring_node = ast.parse("f'{huge}'", mode="eval").body
    fstring_repr_node = ast.parse("f'{huge!r}'", mode="eval").body
    str_call_node = ast.parse("str(huge)", mode="eval").body

    assert evaluate_ast_node(fstring_node, {"huge": huge_int}) is None
    assert evaluate_ast_node(fstring_repr_node, {"huge": huge_int}) is None
    assert evaluate_ast_node(str_call_node, {"huge": huge_int}) is None


def test_evaluator_dict_get_supports_int_key_fallback():
    node = ast.parse("{1: 'one'}.get(1)", mode="eval").body
    assert evaluate_ast_node(node) == "one"

    missing = ast.parse("{1: 'one'}.get(2, 'fallback')", mode="eval").body
    assert evaluate_ast_node(missing) == "fallback"


def test_evaluator_if_exp_condition_handling():
    node_true = ast.parse('"admin" if True else "user"').body[0].value
    assert evaluate_ast_node(node_true, {}, {}) == "admin"

    node_false = ast.parse('"admin" if False else "user"').body[0].value
    assert evaluate_ast_node(node_false, {}, {}) == "user"

    node_unresolved = ast.parse('"admin" if is_admin else "user"').body[0].value
    assert evaluate_ast_node(node_unresolved, {}, {}) is None

    node_same = ast.parse('"same" if is_admin else "same"').body[0].value
    assert evaluate_ast_node(node_same, {}, {}) == "same"


def test_evaluator_recursion_guard_and_tuples_sets_unary():
    """Tests max recursion depth protection and handling of UnaryOp, Tuple, Set."""
    tree = ast.parse("-42")
    assert evaluate_ast_node(tree.body[0].value) == -42

    tree_tuple = ast.parse("('/start', '/help')")
    assert evaluate_ast_node(tree_tuple.body[0].value) == ("/start", "/help")

    tree_set = ast.parse("{'a', 'b'}")
    assert evaluate_ast_node(tree_set.body[0].value) == {"a", "b"}

    local_vars = {"a": ast.Name(id="b"), "b": ast.Name(id="a")}
    res = evaluate_ast_node(ast.Name(id="a"), local_vars=local_vars, max_depth=5)
    assert res is None


def test_evaluator_subscript_dict_and_list():
    """Verifies that evaluate_ast_node evaluates dict and list subscripting."""
    tree = ast.parse("ROUTES['catalog']")
    local_vars = {"ROUTES": {"catalog": "screens.catalog", "help": "screens.help"}}
    result = evaluate_ast_node(tree.body[0].value, local_vars=local_vars)
    assert result == "screens.catalog"

    tree_list = ast.parse("BUTTONS[1]")
    local_vars_list = {"BUTTONS": ["back", "forward", "cancel"]}
    result_list = evaluate_ast_node(tree_list.body[0].value, local_vars=local_vars_list)
    assert result_list == "forward"


def test_evaluator_int_and_float_return_none_on_invalid_literal():
    assert evaluate_ast_node(ast.parse('int("abc")').body[0].value, {}, {}) is None
    assert evaluate_ast_node(ast.parse('float("xyz")').body[0].value, {}, {}) is None


def test_ast_evaluator_preserves_regular_lists_and_numbers():
    list_expr = ast.parse("[1, 2, 3]", mode="eval").body
    assert evaluate_ast_node(list_expr, {}) == [1, 2, 3]

    int_expr = ast.parse("int('42')", mode="eval").body
    num_res = evaluate_ast_node(int_expr, {})
    assert num_res == 42
    assert isinstance(num_res, int)


def test_evaluator_bounds_string_multiplication_and_concatenation():
    from tg_flowmap.sast.evaluator import MAX_EVAL_STRING_LENGTH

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
    assert evaluate_ast_node(ast.parse('f"{42:04d}"', mode="eval").body, {}, {}) == "0042"
    assert evaluate_ast_node(ast.parse('f"{1:1000000}"', mode="eval").body, {}, {}) is None

    combined_fstr = ast.parse('f"{\'a\' * 3000}{\'b\' * 3000}"', mode="eval").body
    assert evaluate_ast_node(combined_fstr, {}, {}) is None


def test_evaluator_handles_oversized_int_str_conversion_safely():
    import sys

    huge = 10**5000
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


def test_evaluator_bool_op_or_preserves_uncertainty(tmp_path: Path):
    assert evaluate_ast_node(ast.parse('unknown or "fallback"', mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse('"" or unknown or "fallback"', mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse('"primary" or unknown', mode="eval").body, {}, {}) == "primary"
    assert evaluate_ast_node(ast.parse('"" or "fallback"', mode="eval").body, {}, {}) == "fallback"
    assert evaluate_ast_node(ast.parse('"" or 0 or False', mode="eval").body, {}, {}) is False

    bot_file = tmp_path / "dynamic_or_cb.py"
    bot_file.write_text(
        '''
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

def item_kb(dynamic_cb):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Go", callback_data=dynamic_cb or "fallback")]]
    )
''',
        encoding="utf-8",
    )
    parser = AstParser()
    parser.parse_file(bot_file)
    buttons = parser.keyboards["item_kb"].all_buttons()
    assert len(buttons) == 1
    assert buttons[0].callback_data is not None
    assert buttons[0].callback_data != "fallback"
    assert "$" in buttons[0].callback_data


def test_extract_module_constants_bounds_chained_int_multiplication():
    from tg_flowmap.sast.evaluator import extract_module_constants

    lines = [f"x0 = {10**200}"]
    for i in range(1, 11):
        lines.append(f"x{i} = x{i - 1} * x{i - 1}")
    tree = ast.parse("\n".join(lines))
    constants = extract_module_constants(tree)
    assert constants["x10"] is None


def test_evaluator_distinguishes_dollar_and_none_literals_from_unresolved():
    from tg_flowmap.sast.evaluator import extract_module_constants

    consts = {"PRICE": "$100", "EMPTY": None}
    assert evaluate_ast_node(ast.parse('f"Cost: {PRICE}"', mode="eval").body, {}, consts) == "Cost: $100"
    assert evaluate_ast_node(ast.parse('EMPTY == None', mode="eval").body, {}, consts) is True
    assert evaluate_ast_node(ast.parse('EMPTY or "default"', mode="eval").body, {}, consts) == "default"
    assert evaluate_ast_node(ast.parse('PRICE or "free"', mode="eval").body, {}, consts) == "$100"
    assert evaluate_ast_node(ast.parse('not EMPTY', mode="eval").body, {}, consts) is True
    assert evaluate_ast_node(ast.parse('not PRICE', mode="eval").body, {}, consts) is False
    assert evaluate_ast_node(ast.parse('len(PRICE)', mode="eval").body, {}, consts) == 4
    assert evaluate_ast_node(ast.parse('{PRICE: 1}', mode="eval").body, {}, consts) == {"$100": 1}
    assert evaluate_ast_node(ast.parse('{None: 1}', mode="eval").body, {}, consts) == {None: 1}

    enum_tree = ast.parse("from enum import Enum\nclass Cur(Enum):\n    USD = '$' + 'USD'\n")
    extracted = extract_module_constants(enum_tree)
    assert extracted["Cur"].fields["USD"].value == "$USD"


def test_evaluator_unresolved_comprehensions_and_strict_ops():
    assert evaluate_ast_node(ast.parse("[x for x in UNKNOWN]", mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse("{x for x in UNKNOWN}", mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse("{x: x for x in UNKNOWN}", mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse('int("10", 16)', mode="eval").body, {}, {}) == 16
    assert evaluate_ast_node(ast.parse("int(UNKNOWN)", mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse("float(UNKNOWN)", mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse('-"abc"', mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse("~True", mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse('{"a": 1, **UNKNOWN}', mode="eval").body, {}, {}) is None
    assert evaluate_ast_node(ast.parse("d.get('k', default='x')", mode="eval").body, {"d": {}}, {}) is None
    assert evaluate_ast_node(ast.parse('len(b"abc")', mode="eval").body, {}, {}) == 3

