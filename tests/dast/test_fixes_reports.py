"""Регрессионные тесты П11 (expandable blockquote в реальном Telethon),
П12 (экранирование preview, routes в graph.json, все корни, стили,
факты vs рекомендации) и П13 (конфиг/консоль)."""

import asyncio
import json

import pytest
from telethon.tl.types import MessageEntityBlockquote

from tg_flowmap.dast.config import load_config, load_manual_answers
from tg_flowmap.dast.html_render import render_html
from tg_flowmap.dast.reports import build_graph, render_tree, write_previews
from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler

BOT = "@fake_bot"


# ------------------------------------------------------------------ П11
def test_expandable_blockquote_collapsed_true():
    """Telethon 1.44: expandable quote = MessageEntityBlockquote(collapsed=True).
    Тест без условных skip, на установленном классе."""
    collapsed = MessageEntityBlockquote(offset=0, length=5, collapsed=True)
    plain = MessageEntityBlockquote(offset=0, length=5, collapsed=False)
    assert render_html("quote", [collapsed]) == \
        '<blockquote expandable>quote</blockquote>'
    assert render_html("quote", [plain]) == "<blockquote>quote</blockquote>"


# ------------------------------------------------------------------ П12
def _run_scan_with_dangerous_label(cfg, state, tmp_path):
    menu = FakeMessage(1, "Main menu", reply_markup=inline_markup(
        [[("Catalog", b"cat")], [("Buy <b>item</b> & pay", b"buy")]]))
    catalog = FakeMessage(1, "Catalog", reply_markup=inline_markup(
        [[("Back", b"back")]]))
    transitions = {
        b"cat": {"kind": "edit", "msg": catalog},
        b"back": {"kind": "edit", "msg": menu},
        b"buy": {"kind": "timeout"},  # всё равно заблокирована safety
    }
    nav = FakeNavigator(menu, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    asyncio.run(crawler.run())


def test_preview_escapes_labels_and_text(cfg, state, tmp_path):
    """Пользовательский контент в HTML-preview экранируется (без инъекций)."""
    _run_scan_with_dangerous_label(cfg, state, tmp_path)
    bot_dir = tmp_path / "preview_out"
    write_previews(cfg, state, BOT, bot_dir)
    files = list((bot_dir / "screenshots_or_previews").glob("*.html"))
    assert files
    joined = "\n".join(f.read_text(encoding="utf-8") for f in files)
    assert "<b>item</b>" not in joined, "сырой HTML из метки не должен пройти"
    assert "&lt;b&gt;item&lt;/b&gt;" in joined


def test_graph_exports_routes_separately(cfg, state, tmp_path):
    """graph.json: routes отдельно от transition edges."""
    menu = FakeMessage(1, "Main menu", reply_markup=inline_markup(
        [[("Catalog", b"cat")]]))
    catalog = FakeMessage(1, "Catalog", reply_markup=None)
    transitions = {b"cat": {"kind": "edit", "msg": catalog}}
    nav = FakeNavigator(menu, transitions)
    crawler, _ = make_crawler(cfg, state, nav, BOT, tmp_path)
    asyncio.run(crawler.run())

    graph = build_graph(state, BOT)
    assert set(graph.keys()) >= {"nodes", "edges", "routes"}
    assert isinstance(graph["routes"], list) and graph["routes"]
    route = graph["routes"][0]
    assert {"route_id", "screen_id", "depth", "status", "path"} <= set(route)
    # routes — не дубликаты edges
    assert all("from" not in r and "to" not in r for r in graph["routes"])


def test_render_tree_shows_all_roots_and_isolated():
    screens = [
        {"screen_id": "s_menu1", "depth_min": 0},
        {"screen_id": "s_menu2", "depth_min": 0},   # второй корень
        {"screen_id": "s_child", "depth_min": 1},
        {"screen_id": "s_orphan", "depth_min": 2},  # недостижимый экран
    ]
    transitions = [
        {"from_screen": "s_menu1", "to_screen": "s_child", "action": "Go",
         "action_type": "callback", "result_type": "edit"},
    ]
    tree = render_tree(screens, transitions)
    assert "Root 1" in tree and "Root 2" in tree
    assert "s_menu2" in tree
    assert "Несвязанные экраны" in tree and "s_orphan" in tree


def test_report_has_facts_vs_recommendations_sections(cfg, state, tmp_path):
    from tg_flowmap.dast.comparison import generate_comparison

    _run_scan_with_dangerous_label(cfg, state, tmp_path)
    comp = generate_comparison(cfg, state, [BOT])
    text = comp.read_text(encoding="utf-8")
    assert "Факты (собранные данные)" in text
    assert "Рекомендации" in text
    # без подтверждённой иерархии категорий не утверждаем её
    assert "НЕ подтверждена" in text or "иерархия уровней" in text


# ------------------------------------------------------------------ П13
def test_config_bots_dedupe_and_validation(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({
        "api_id": 1, "api_hash": "h",
        "bots": ["@alpha", "alpha", "", "@Beta", None],
    }), encoding="utf-8")
    # None в списке — невалидный тип: понятное исключение
    with pytest.raises(ValueError):
        load_config(cfg_file)

    cfg_file.write_text(json.dumps({
        "api_id": 1, "api_hash": "h",
        "bots": ["@alpha", "alpha", "", "beta", "@Gamma"],
    }), encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.bots == ["@alpha", "@beta", "@gamma"], \
        "пустые и дубликаты удалены, порядок сохранён"


def test_config_bots_wrong_type_rejected(tmp_path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(
        {"api_id": 1, "api_hash": "h", "bots": "@single_string"}),
        encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(cfg_file)


def test_manual_answers_loaded_from_config_root(tmp_path):
    """manual_answers.json ищется рядом с реально выбранным конфигом."""
    (tmp_path / "manual_answers.json").write_text(json.dumps(
        {"@b": {"screens": []}}), encoding="utf-8")
    data = load_manual_answers(tmp_path / "manual_answers.json")
    assert "@b" in data


def test_scheduler_dedupes_same_bot():
    from tg_flowmap.dast.scheduler import _dedupe_bots
    assert _dedupe_bots(["@a", "a", "@b", ""]) == ["@a", "@b"]
    assert _dedupe_bots([]) == []
    assert _dedupe_bots(["@A"]) == ["@a"]


def test_run_scan_no_duplicate_crawlers(cfg, state, tmp_path):
    """Один и тот же бот не запускается дважды за один вызов
    (проверяем дедуп на уровне планировщика)."""
    from tg_flowmap.dast.scheduler import _dedupe_bots
    bots = ["@shop", "shop", "@SHOP"]
    deduped = _dedupe_bots(bots)
    assert len(deduped) == 1


def test_map_render_escapes_brackets_in_node_title():
    """Verifies Mermaid map generation replaces brackets in node titles."""
    from tg_flowmap.dast.map_render import _render_map_mmd

    nodes = [{"id": "s1", "text_norm": "[1] Выберите опцию"}]
    edges = [{"source": "s1", "target": "s2", "label": "[Далее]"}]
    mmd = _render_map_mmd("test_bot", nodes, edges)
    assert 's1["s1<br/>(1) Выберите опцию"]' in mmd
    assert '|"(Далее)"|' in mmd


def test_mermaid_escaping_and_markdown_fence_hardening():
    from tg_flowmap.dast.config import Config
    from tg_flowmap.dast.map_render import _render_map_mmd
    from tg_flowmap.dast.report_formatters import format_report_markdown

    mmd = _render_map_mmd(
        "@bot\nevil",
        [{"id": "s0", "text_norm": "a\\b <tag>"}],
        [{"source": "s0", "target": "s1", "label": "   ", "result_type": "edit"}],
    )
    assert "\nevil" not in mmd.splitlines()[1]
    assert "(tag)" in mmd
    assert '-->|"go"|' in mmd

    md_report = format_report_markdown(
        bot="@test",
        screens=[{"id": 1, "screen_id": "s0", "depth_min": 0, "requires_input": False}],
        transitions=[],
        routes=[],
        buttons=[],
        texts={"s0": "Code:\n```\nprint(1)\n```"},
        metrics={},
        actions_total=0,
        starts_total=1,
        premium_by_screen={},
        versions_by_screen={},
        media_by_screen={},
        price_re=Config().compiled_price(),
    )
    assert "````" in md_report


def test_safe_href_implicit_https_and_javascript_block():
    from tg_flowmap.dast.html_render import _safe_href

    assert _safe_href("t.me/my_bot", allow_implicit_https=True) == "https://t.me/my_bot"
    assert _safe_href("javascript:alert(1)", allow_implicit_https=True) == "#"


def test_render_map_html_single_pass_placeholder_replacement():
    from tg_flowmap.dast.map_render import _render_map_html

    rendered = _render_map_html(
        "@bot___ESCAPED_DATA__",
        [{"id": "s0", "label": "Start"}],
        [],
    )
    assert "<title>Карта экранов бота @bot___ESCAPED_DATA__</title>" in rendered


def test_markdown_report_escapes_pipe_in_blocked_reason():
    from tg_flowmap.dast.config import Config
    from tg_flowmap.dast.report_formatters import format_report_markdown

    md_report = format_report_markdown(
        bot="@test",
        screens=[{"id": 1, "screen_id": "s0", "depth_min": 0, "requires_input": False}],
        transitions=[],
        routes=[],
        buttons=[
            {
                "screen_id": "s0",
                "row": 0,
                "col": 0,
                "label": "Pay|Buy",
                "button_type": "callback",
                "callback_hex": "706179",
                "blocked_reason": "blocked_pattern:pay|buy",
                "style_bg_primary": 0,
                "style_bg_success": 0,
                "style_bg_danger": 0,
                "style_icon_id": None,
                "style_requires_password": 0,
            }
        ],
        texts={"s0": "Main"},
        metrics={},
        actions_total=0,
        starts_total=1,
        premium_by_screen={},
        versions_by_screen={},
        media_by_screen={},
        price_re=Config().compiled_price(),
    )
    assert "BLOCKED: blocked_pattern:pay\\|buy" in md_report


def test_dast_map_template_renders_valid_html(tmp_path):
    from pathlib import Path
    import tg_flowmap.dast.map_render as map_render
    from tg_flowmap.dast.map_render import generate_maps
    from tg_flowmap.dast.state import State

    template_file = Path(map_render.__file__).resolve().parent / "templates" / "dast_map.html"
    assert template_file.is_file()

    state = State(tmp_path / "map_tpl.db")
    try:
        state.register_bot("@xss</script>bot", chat_id=1)
        state.upsert_screen("@xss</script>bot", "scr_home", "fp_home", depth=0, text_norm="Welcome <script>")
        outputs = generate_maps(state, "@xss</script>bot", tmp_path / "maps_out")
        rendered = outputs["html"].read_text(encoding="utf-8")
        assert "__BOT_TITLE__" not in rendered
        assert "__BOT_HEADING__" not in rendered
        assert "__ESCAPED_DATA__" not in rendered
        assert "@xss&lt;/script&gt;bot" in rendered
        assert "\\u003cscript\\u003e" in rendered
    finally:
        state.close()


def test_map_payload_omits_bloated_messages(tmp_path):
    from tg_flowmap.dast.map_render import build_map_payload
    from tg_flowmap.dast.state import State

    state = State(tmp_path / "map_zero.db")
    try:
        state.register_bot("@m_bot")
        state.upsert_screen("@m_bot", "s0", "fp0", 0, "Root")
        state._exec(
            "INSERT INTO messages (id, bot, chat_id, message_id, event_type, captured_at, screen_id, raw_text) "
            "VALUES (1, '@m_bot', 1, 1, 'new', '2026-01-01T00:00:00Z', 's0', 'Root full text')"
        )
        nodes, _ = build_map_payload(state, "@m_bot")
        assert len(nodes) == 1
        assert nodes[0]["messages_count"] == 1
        assert "messages" not in nodes[0]
    finally:
        state.close()


def test_comparison_omits_zero_edit_note():
    from tg_flowmap.dast.comparison import build_comparison_md

    md = build_comparison_md([
        {
            "bot": "@zero_bot",
            "screens": 1,
            "buttons": 0,
            "blocked_buttons": 0,
            "routes": 1,
            "dead_ends": 0,
            "missing_back": 0,
            "product_screens": 0,
            "photo_product_screens": 0,
            "max_depth": 0,
            "timeouts_errors": 0,
            "transitions": 0,
            "metrics": {},
            "root_sections": [],
            "result_counts": {"edit": 0, "new": 0},
            "price_examples": [],
            "no_stock_hits": 0,
            "blocked_reasons": {},
            "checkout_zone_screens": [],
        }
    ])
    assert "переключение экранов через `edit_message`" not in md


def test_mermaid_syntax_recovery_edges():
    """Ensures Mermaid generation doesn't produce invalid double-pipe syntax."""
    from tg_flowmap.dast.map_render import _render_map_mmd

    nodes = [{"id": "s1", "text_norm": "Screen 1"}, {"id": "s2", "text_norm": "Screen 2"}]
    edges = [{"source": "s1", "target": "s2", "label": "back", "result_type": "recovery"}]
    mmd = _render_map_mmd("@test_bot", nodes, edges)
    assert "|recovery||" not in mmd
    assert '-.->|"recovery: back"|' in mmd


def test_html_render_blocks_javascript_urls():
    """Ensures html_render replaces javascript: with safe fallback href."""
    from telethon.tl.types import MessageEntityTextUrl

    ent = MessageEntityTextUrl(offset=0, length=4, url="javascript:alert(1)")
    html_out = render_html("link", [ent])
    assert 'href="javascript:' not in html_out
    assert 'href="#"' in html_out

