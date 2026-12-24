"""Tests for DAST Markdown/HTML/Mermaid reports, graphs, previews, and comparison builders."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler
from telethon.tl.types import MessageEntityTextUrl

from tg_flowmap.dast.comparison import build_comparison_md, generate_comparison
from tg_flowmap.dast.config import Config
from tg_flowmap.dast.html_render import _safe_href, render_html
from tg_flowmap.dast.map_render import (
    _render_map_html,
    _render_map_mmd,
    build_map_payload,
    generate_maps,
)
from tg_flowmap.dast.report_formatters import format_report_markdown
from tg_flowmap.dast.reports import build_graph, generate_reports, render_tree, write_previews
from tg_flowmap.dast.state import State

BOT = "@fake_bot"


def _run_scan_with_dangerous_label(cfg, state, tmp_path):
    menu = FakeMessage(
        1,
        "Main menu",
        reply_markup=inline_markup([[("Catalog", b"cat")], [("Buy <b>item</b> & pay", b"buy")]]),
    )
    catalog = FakeMessage(1, "Catalog", reply_markup=inline_markup([[("Back", b"back")]]))
    transitions = {
        b"cat": {"kind": "edit", "msg": catalog},
        b"back": {"kind": "edit", "msg": menu},
        b"buy": {"kind": "timeout"},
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
    assert "<b>item</b>" not in joined
    assert "&lt;b&gt;item&lt;/b&gt;" in joined


def test_graph_exports_routes_separately(cfg, state, tmp_path):
    """graph.json: routes отдельно от transition edges."""
    menu = FakeMessage(1, "Main menu", reply_markup=inline_markup([[("Catalog", b"cat")]]))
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
    assert all("from" not in r and "to" not in r for r in graph["routes"])


def test_render_tree_shows_all_roots_and_isolated():
    screens = [
        {"screen_id": "s_menu1", "depth_min": 0},
        {"screen_id": "s_menu2", "depth_min": 0},
        {"screen_id": "s_child", "depth_min": 1},
        {"screen_id": "s_orphan", "depth_min": 2},
    ]
    transitions = [
        {"from_screen": "s_menu1", "to_screen": "s_child", "action": "Go", "action_type": "callback", "result_type": "edit"},
    ]
    tree = render_tree(screens, transitions)
    assert "Root 1" in tree and "Root 2" in tree
    assert "s_menu2" in tree
    assert "Несвязанные экраны" in tree and "s_orphan" in tree


def test_report_has_facts_vs_recommendations_sections(cfg, state, tmp_path):
    _run_scan_with_dangerous_label(cfg, state, tmp_path)
    comp = generate_comparison(cfg, state, [BOT])
    text = comp.read_text(encoding="utf-8")
    assert "Факты (собранные данные)" in text
    assert "Рекомендации" in text
    assert "НЕ подтверждена" in text or "иерархия уровней" in text


def test_map_render_escapes_brackets_in_node_title():
    """Verifies Mermaid map generation replaces brackets in node titles."""
    nodes = [{"id": "s1", "text_norm": "[1] Выберите опцию"}]
    edges = [{"source": "s1", "target": "s2", "label": "[Далее]"}]
    mmd = _render_map_mmd("test_bot", nodes, edges)
    assert 's1["s1<br/>(1) Выберите опцию"]' in mmd
    assert '|"(Далее)"|' in mmd


def test_mermaid_escaping_and_markdown_fence_hardening():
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
    assert _safe_href("t.me/my_bot", allow_implicit_https=True) == "https://t.me/my_bot"
    assert _safe_href("javascript:alert(1)", allow_implicit_https=True) == "#"


def test_render_map_html_single_pass_placeholder_replacement():
    rendered = _render_map_html(
        "@bot___ESCAPED_DATA__",
        [{"id": "s0", "label": "Start"}],
        [],
    )
    assert "<title>Карта экранов бота @bot___ESCAPED_DATA__</title>" in rendered


def test_markdown_report_escapes_pipe_in_blocked_reason():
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
    import tg_flowmap.dast.map_render as map_render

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
    nodes = [{"id": "s1", "text_norm": "Screen 1"}, {"id": "s2", "text_norm": "Screen 2"}]
    edges = [{"source": "s1", "target": "s2", "label": "back", "result_type": "recovery"}]
    mmd = _render_map_mmd("@test_bot", nodes, edges)
    assert "|recovery||" not in mmd
    assert '-.->|"recovery: back"|' in mmd


def test_mermaid_escapes_unsafe_node_ids_in_labels_and_edges():
    """Ensures non-alphanumeric screen IDs are sanitized for node identifiers and escaped in labels."""
    from tg_flowmap.dast.map_render import _safe_mmd_node_id

    unsafe_a = 'scr"a[1]\nevil'
    unsafe_b = "scr:b|2<tag>"
    id_a = _safe_mmd_node_id(unsafe_a)
    id_b = _safe_mmd_node_id(unsafe_b)
    assert id_a != id_b
    assert _safe_mmd_node_id("s_home_1") == "s_home_1"

    mmd = _render_map_mmd(
        "@test_bot",
        [{"id": unsafe_a, "text_norm": "A"}, {"id": unsafe_b, "text_norm": "B"}],
        [{"source": unsafe_a, "target": unsafe_b, "label": "next"}],
    )
    assert f'{id_a}["scr\'a(1) evil<br/>A"]' in mmd
    assert f'{id_b}["scr:b/2(tag)<br/>B"]' in mmd
    assert f'  {id_a} -->|\"next\"| {id_b}' in mmd
    assert "\nevil" not in mmd


def test_html_render_blocks_javascript_urls():
    """Ensures html_render replaces javascript: with safe fallback href."""
    ent = MessageEntityTextUrl(offset=0, length=4, url="javascript:alert(1)")
    html_out = render_html("link", [ent])
    assert 'href="javascript:' not in html_out
    assert 'href="#"' in html_out


def test_error_log_preserves_single_line_fields(cfg, state):
    state.register_bot("@fake_bot")
    state.errors_add("@fake_bot", "capture", "first\nsecond\tfield", "context\r\nnext")
    generate_reports(cfg, state, "@fake_bot")
    lines = (cfg.output_dir / "fake_bot" / "errors.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    fields = lines[0].split("\t")
    assert len(fields) == 4
    assert fields[2] == "first\\nsecond field"
    assert fields[3] == "context \\nnext"


def test_button_style_roundtrip_telethon_to_report():
    import inspect

    import pytest

    try:
        from telethon.tl.types import (
            KeyboardButtonCallback,
            KeyboardButtonRow,
            KeyboardButtonStyle,
            ReplyInlineMarkup,
        )
        has_style = "style" in inspect.signature(KeyboardButtonCallback.__init__).parameters
    except ImportError:
        has_style = False

    if not has_style:
        pytest.skip("Requires Telethon >= 1.44 with KeyboardButtonStyle support")

    from tg_flowmap.dast.capture import extract_buttons

    markup = ReplyInlineMarkup(rows=[
        KeyboardButtonRow(buttons=[
            KeyboardButtonCallback(
                text="Pay safely",
                data=b"\x01\x02",
                style=KeyboardButtonStyle(bg_primary=True, bg_success=True, bg_danger=False, icon=987654321),
            ),
            KeyboardButtonCallback(text="Confirm", data=b"\x03", requires_password=True),
        ]),
    ])
    buttons = extract_buttons(markup, message_id=10)
    b1, b2 = buttons
    assert b1.style_bg_primary and b1.style_bg_success and not b1.style_bg_danger
    assert b1.style_icon_id == "987654321"
    assert not b1.requires_password
    assert b2.requires_password


def test_button_style_sqlite_and_graph_roundtrip(cfg, state, tmp_path):
    import inspect

    import pytest

    try:
        from telethon.tl.types import (
            KeyboardButtonCallback,
            KeyboardButtonRow,
            KeyboardButtonStyle,
            ReplyInlineMarkup,
        )
        has_style = "style" in inspect.signature(KeyboardButtonCallback.__init__).parameters
    except ImportError:
        has_style = False

    if not has_style:
        pytest.skip("Requires Telethon >= 1.44 with KeyboardButtonStyle support")

    from tg_flowmap.dast.capture import extract_buttons
    from tg_flowmap.dast.safety import SafetyFilter

    markup = ReplyInlineMarkup(rows=[
        KeyboardButtonRow(buttons=[
            KeyboardButtonCallback(
                text="Pay safely",
                data=b"\x01\x02",
                style=KeyboardButtonStyle(bg_primary=True, bg_success=True, icon=555),
            ),
        ]),
    ])
    buttons = extract_buttons(markup, message_id=10)
    SafetyFilter(cfg).classify_buttons(buttons, "Каталог")
    state.upsert_screen("@style_bot", "s_style", "fp_style", 0, "каталог")
    state.insert_buttons("@style_bot", "s_style", 1, buttons, ["fpbtn1" for _ in buttons])

    restored = state.buttons_for_screen("@style_bot", "s_style")
    b = restored[0]
    assert b.style_bg_primary and b.style_bg_success and not b.style_bg_danger
    assert b.style_icon_id == "555"
    assert b.button_fp == "fpbtn1"

    graph = build_graph(state, "@style_bot")
    btn_json = graph["nodes"][0]["buttons"][0]
    assert btn_json["style"]["bg_primary"] is True
    assert btn_json["style"]["bg_success"] is True
    assert btn_json["style"]["icon_document_id"] == "555"


def test_manual_answer_masked_in_reports(cfg, state, tmp_path):
    """Secret manual answer values are masked in Markdown reports and exported graph."""
    from tg_flowmap.dast.crawler import BotCrawler
    from tg_flowmap.dast.crawler_helpers import mask_secret
    from tg_flowmap.dast.reports import build_report_md
    from tg_flowmap.dast.safety import SafetyFilter
    from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter

    menu = FakeMessage(1, "Main menu", reply_markup=inline_markup([[("Ask", b"ask")]]))
    input_screen = FakeMessage(1, "Введите код:", reply_markup=None)
    result_screen = FakeMessage(2, "Result", reply_markup=inline_markup([[("Back", b"back")]]))
    transitions = {
        b"ask": {"kind": "edit", "msg": input_screen},
        b"back": {"kind": "edit", "msg": menu},
    }
    nav = FakeNavigator(menu, transitions)
    nav.text_msg = result_screen
    secret = "SUPER-SECRET-ANSWER-42"
    manual = {BOT: {"screens": [{"match": "Введите код:", "match_type": "exact", "answer": secret}]}}
    cfg.allow_manual_answers = True
    writer = TimelineWriter(tmp_path / "m2.jsonl")
    try:
        logger = ActionLogger(state, writer)
        crawler = BotCrawler(cfg, state, logger, SafetyFilter(cfg), nav, manual, BOT, media_dir=tmp_path / "media")
        asyncio.run(crawler.run())
    finally:
        writer.close()

    report = build_report_md(cfg, state, BOT)
    assert secret not in report
    assert "[скрыто]" in report
    assert mask_secret(secret) not in report
    graph = build_graph(state, BOT)
    graph_str = str(graph)
    assert secret not in graph_str
    assert "[hidden]" in graph_str


def test_comparison_deduplicates_root_sections_per_bot():
    stats = [
        {
            "bot": "@shop",
            "screens": 3,
            "buttons": 5,
            "blocked_buttons": 0,
            "product_screens": 1,
            "photo_product_screens": 0,
            "max_depth": 2,
            "timeouts_errors": 0,
            "transitions": 2,
            "metrics": {},
            "root_sections": ["Каталог 1", "Каталог 2"],
            "result_counts": {"edit": 1, "new": 1},
            "price_examples": [],
            "no_stock_hits": 0,
            "blocked_reasons": {},
            "checkout_zone_screens": [],
        }
    ]
    md = build_comparison_md(stats)
    assert "**Каталог/товары** — у 1 из 1 ботов" in md
    assert "у 2 из 1 ботов" not in md


def test_format_bot_report_escapes_triple_backticks_in_tree():
    md = format_report_markdown(
        bot="@tree",
        screens=[
            {"id": 1, "screen_id": "s0", "depth_min": 0, "requires_input": False},
            {"id": 2, "screen_id": "s1", "depth_min": 1, "requires_input": False},
        ],
        transitions=[
            {
                "from_screen": "s0",
                "to_screen": "s1",
                "action": "code ```block```",
                "action_type": "callback",
                "result_type": "edit",
            }
        ],
        routes=[],
        buttons=[],
        texts={"s0": "Root", "s1": "Next"},
        metrics={},
        actions_total=1,
        starts_total=1,
        premium_by_screen={},
        versions_by_screen={},
        media_by_screen={},
        price_re=Config().compiled_price(),
    )
    assert "````" in md


def test_maps_generated_offline_valid(cfg, state, tmp_path):
    """Generates map.html, map.svg, map.mmd offline with escaping."""
    state.register_bot(BOT)
    state.upsert_screen(BOT, "s_1", "fp_1", 0, "Screen <script>alert(1)</script>", False)
    state.upsert_screen(BOT, "s_2", "fp_2", 1, "Category Screen", True)
    state.upsert_graph_edge(
        BOT,
        {"source_screen_id": "s_1", "action_id": "act_cat", "destination_screen_id": "s_2", "confidence": 1.0, "is_stable": 1},
    )

    maps = generate_maps(state, BOT, tmp_path)
    html_content = maps["html"].read_text(encoding="utf-8")
    svg_content = maps["svg"].read_text(encoding="utf-8")
    mmd_content = maps["mmd"].read_text(encoding="utf-8")

    assert "<script>alert(1)</script>" not in html_content
    assert "s_1" in html_content and "s_2" in html_content
    assert "<svg" in svg_content
    assert "graph TD" in mmd_content


def test_map_html_xss_escaping_for_injected_labels(cfg, state, tmp_path):
    """Escapes dangerous HTML fragments in screen texts and button labels inside map.html."""
    import json
    import shutil
    import subprocess

    from conftest import make_message_capture

    from tg_flowmap.dast.models import ButtonRef

    state.register_bot(BOT)
    xss_text = "Screen with <img src=x onerror=alert(1)>"
    xss_label = "<svg/onload=alert(2)>"
    state.upsert_screen(BOT, "s_xss", "fp_xss", 0, xss_text, False)

    rowid = state.insert_message(make_message_capture(BOT, raw_text=xss_text), "s_xss")
    btn = ButtonRef(0, 0, xss_label, "callback", callback_data=b"xss")
    state.insert_button_instances(BOT, "s_xss", rowid, [btn])
    state.insert_buttons(BOT, "s_xss", rowid, [btn], ["fp_btn_xss"])

    maps = generate_maps(state, BOT, tmp_path)
    html_content = maps["html"].read_text(encoding="utf-8")
    assert "<img src=x onerror=alert(1)>" not in html_content
    assert "<svg/onload=alert(2)>" not in html_content

    node_bin = shutil.which("node")
    if node_bin is None:
        if os.environ.get("REQUIRE_NODE") == "1":
            raise AssertionError("Node.js is required when REQUIRE_NODE=1")
        pytest.skip("Node.js is required for DAST XSS render probe")
    harness = Path(__file__).resolve().parents[1] / "visualizer" / "viewer_harness.cjs"
    harness_cfg = tmp_path / "dast_xss_cfg.json"
    harness_cfg.write_text(
        json.dumps({"dast": True, "probe": 'return { inspectorHtml: document.getElementById("inspector").innerHTML };'}),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node_bin, str(harness), str(maps["html"]), str(harness_cfg)],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    inspector_html = json.loads(proc.stdout)["inspectorHtml"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in inspector_html
    assert "&lt;svg/onload=alert(2)&gt;" in inspector_html
    assert "<img src=x" not in inspector_html
    assert "<svg/onload" not in inspector_html


def test_map_render_handles_null_confidence(tmp_path: Path):
    state = State(tmp_path / "test.db")
    try:
        bot = "@testbot"
        state.register_bot(bot)
        state.upsert_screen(bot, "s_1", "fp_1", 0, "Home", False)
        state.upsert_screen(bot, "s_2", "fp_2", 1, "Catalog", False)
        state.upsert_graph_edge(
            bot,
            {
                "source_screen_id": "s_1",
                "action_id": "act_null",
                "destination_screen_id": "s_2",
                "confidence": None,
                "is_stable": None,
                "observations_count": None,
            },
        )
        nodes, edges = build_map_payload(state, bot)
        assert len(nodes) == 2
        assert edges[0]["confidence"] == 1.0
        assert edges[0]["is_stable"] is True
        maps = generate_maps(state, bot, tmp_path / "out")
        html_content = maps["html"].read_text(encoding="utf-8")
        assert "s_1" in html_content
    finally:
        state.close()


def test_mermaid_escapes_reserved_ids_and_control_tokens():
    mmd = _render_map_mmd(
        "@bot %%{init:evil}%%",
        [
            {"id": "end", "text_norm": "Menu #1; `x` {y} %% z"},
            {"id": "node_end_deadbeef", "text_norm": "Collision"},
        ],
        [{"source": "end", "target": "node_end_deadbeef", "label": 0, "result_type": "edit"}],
    )
    assert '  end["' not in mmd
    assert "&#35;" in mmd and "&#59;" in mmd
    assert '-->|"0"|' in mmd
    assert "%%{init" not in mmd


def test_html_render_guards_control_chars_and_negative_offsets():
    from types import SimpleNamespace

    assert _safe_href("java\x00script:alert(1)") == "#"
    assert _safe_href("https://example.com/\x0afoo") == "https://example.com/foo"
    out = render_html("Hello", [SimpleNamespace(offset=-2, length=4), SimpleNamespace(offset=None, length=2)])
    assert out == "Hello"


def test_callbacks_json_links_each_press_transition_by_action_id(tmp_path: Path):
    from tg_flowmap.dast.models import ButtonRef, CallbackResult
    from tg_flowmap.dast.reports import build_callbacks_json

    state = State(tmp_path / "cb_action_links.db")
    try:
        state.register_bot(BOT)
        state.upsert_screen(BOT, "s0", "fp0", 0, "Root")
        state.upsert_screen(BOT, "s_first", "fp1", 1, "First")
        state.upsert_screen(BOT, "s_second", "fp2", 1, "Second")
        btn = ButtonRef(row=0, col=0, label="Toggle", button_type="callback", callback_data=b"tog", message_id=1)
        btn_id = state.insert_buttons(BOT, "s0", 1, [btn], ["fp_tog"])[0]

        state.add_callback(BOT, btn_id, "press_1", CallbackResult(message="One", duration_ms=10))
        state.add_transition(BOT, "s0", "s_first", "Toggle", "callback", "edit", btn_id, None, 1, 2, action_id="press_1")

        state.add_callback(BOT, btn_id, "press_2", CallbackResult(message="Two", duration_ms=12))
        state.add_transition(BOT, "s0", "s_second", "Toggle", "callback", "new", btn_id, None, 1, 3, action_id="press_2")

        exported = build_callbacks_json(state, BOT)
        by_aid = {row["action_id"]: row for row in exported}
        assert by_aid["press_1"]["next_screen"] == "s_first"
        assert by_aid["press_1"]["result"] == "edit"
        assert by_aid["press_2"]["next_screen"] == "s_second"
        assert by_aid["press_2"]["result"] == "new"
    finally:
        state.close()


def test_premium_emojis_json_isolates_documents_per_bot(cfg, state, tmp_path):
    import json

    from conftest import make_message_capture

    from tg_flowmap.dast.models import EntityInfo

    bot_a = "@bot_alpha"
    bot_b = "@bot_beta"
    state.register_bot(bot_a)
    state.register_bot(bot_b)
    state.upsert_screen(bot_a, "sa", "fpa", 0, "🔥 Alpha", False)
    state.upsert_screen(bot_b, "sb", "fpb", 0, "💎 Beta", False)
    state.insert_message(
        make_message_capture(
            bot_a,
            raw_text="🔥 Alpha",
            entities=[EntityInfo(type="MessageEntityCustomEmoji", offset=0, length=2, document_id=1001, is_premium=True, symbol="🔥")],
        ),
        "sa",
    )
    state.insert_message(
        make_message_capture(
            bot_b,
            raw_text="💎 Beta",
            entities=[EntityInfo(type="MessageEntityCustomEmoji", offset=0, length=2, document_id=2002, is_premium=True, symbol="💎")],
        ),
        "sb",
    )

    reports = generate_reports(cfg, state, bot_a)
    payload = json.loads(reports["premium_emojis"].read_text(encoding="utf-8"))
    assert [doc["document_id"] for doc in payload["documents"]] == ["1001"]
    assert [occ["document_id"] for occ in payload["occurrences"]] == ["1001"]


def test_build_graph_clips_entities_to_truncated_text(state):
    from conftest import make_message_capture

    from tg_flowmap.dast.models import EntityInfo
    from tg_flowmap.dast.reports import build_graph
    from tg_flowmap.dast.utf16 import utf16_length

    state.register_bot(BOT)
    prefix = "🔥" + ("x" * 1995)
    tail = "yyyyTAIL" + ("z" * 100)
    full_text = prefix + tail
    assert len(full_text) > 2000

    # Astral "🔥" uses 2 UTF-16 code units at index 0..2
    u16_cap = utf16_length(full_text[:2000])
    state.upsert_screen(BOT, "s_long", "fp_long", 0, full_text, False)
    state.insert_message(
        make_message_capture(
            BOT,
            raw_text=full_text,
            entities=[
                EntityInfo(type="bold", offset=0, length=2, symbol="🔥"),
                EntityInfo(type="text_url", offset=u16_cap - 5, length=12, url="https://example.com", symbol="yyyyyyyyTAIL"),
                EntityInfo(type="code", offset=u16_cap + 1, length=4, symbol="zzzz"),
            ],
        ),
        "s_long",
    )

    graph = build_graph(state, BOT)
    node = graph["nodes"][0]
    assert len(node["text"]) == 2000
    assert len(node["entities"]) == 2
    assert (node["entities"][0]["type"], node["entities"][0]["offset"], node["entities"][0]["length"]) == ("bold", 0, 2)
    assert (
        node["entities"][1]["type"],
        node["entities"][1]["offset"],
        node["entities"][1]["length"],
        node["entities"][1]["url"],
    ) == ("text_url", u16_cap - 5, 5, "https://example.com")


def test_markdown_report_prefers_active_route_and_marks_stale_only_route():
    import re

    from tg_flowmap.dast.report_formatters import format_report_markdown

    screens = [
        {"id": 1, "screen_id": "s_a", "depth_min": 1, "requires_input": 0},
        {"id": 2, "screen_id": "s_b", "depth_min": 2, "requires_input": 0},
    ]
    routes = [
        {"id": 1, "screen_id": "s_a", "depth": 1, "status": "stale", "path": [{"action": "old_btn"}]},
        {"id": 2, "screen_id": "s_a", "depth": 2, "status": "active", "path": [{"action": "new_btn"}]},
        {"id": 3, "screen_id": "s_b", "depth": 2, "status": "stale", "path": [{"action": "legacy_btn"}]},
    ]
    md = format_report_markdown(
        bot=BOT,
        screens=screens,
        transitions=[],
        routes=routes,
        buttons=[],
        texts={"s_a": "A", "s_b": "B"},
        metrics={},
        actions_total=0,
        starts_total=1,
        premium_by_screen={},
        versions_by_screen={},
        media_by_screen={},
        price_re=re.compile(r"\d+"),
    )

    sec_a = md.split("## Экран `s_a`", 1)[1].split("## Экран `s_b`", 1)[0]
    sec_b = md.split("## Экран `s_b`", 1)[1]
    assert "**Полный путь:** /start → new_btn" in sec_a
    assert "stale" not in sec_a
    assert "old_btn" not in sec_a
    assert "**Полный путь:** /start → legacy_btn *(устаревший маршрут: stale)*" in sec_b


def test_dast_map_separates_parallel_edges_between_same_nodes(state, tmp_path):
    import json
    import shutil
    import subprocess

    state.register_bot(BOT)
    state.upsert_screen(BOT, "s_1", "fp_1", 0, "Root", False)
    state.upsert_screen(BOT, "s_2", "fp_2", 1, "Next", False)
    state.upsert_graph_edge(
        BOT,
        {"source_screen_id": "s_1", "action_id": "act_first", "destination_screen_id": "s_2"},
    )
    state.upsert_graph_edge(
        BOT,
        {"source_screen_id": "s_1", "action_id": "act_second", "destination_screen_id": "s_2"},
    )

    maps = generate_maps(state, BOT, tmp_path / "map_out")
    html_text = maps["html"].read_text(encoding="utf-8")
    assert "edgeGroups" in html_text

    node_bin = shutil.which("node")
    if node_bin is None:
        if os.environ.get("REQUIRE_NODE") == "1":
            raise AssertionError("Node.js is required when REQUIRE_NODE=1")
        pytest.skip("Node.js is required for DAST parallel edges probe")
    harness = Path(__file__).resolve().parents[1] / "visualizer" / "viewer_harness.cjs"
    harness_cfg = tmp_path / "parallel_edges_cfg.json"
    harness_cfg.write_text(
        json.dumps(
            {
                "dast": True,
                "probe": """
                const paths = document.getElementById("edges-group").children;
                const inspector = document.getElementById("inspector");
                paths[0].dispatchEvent("click");
                const firstInspector = inspector.innerHTML;
                paths[1].dispatchEvent("click");
                const secondInspector = inspector.innerHTML;
                return {
                  count: paths.length,
                  d0: paths[0].getAttribute("d"),
                  d1: paths[1].getAttribute("d"),
                  a0: paths[0].dataset.actionId,
                  a1: paths[1].dataset.actionId,
                  firstInspector,
                  secondInspector,
                };
                """,
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node_bin, str(harness), str(maps["html"]), str(harness_cfg)],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["count"] == 2
    assert data["d0"] != data["d1"]
    assert {data["a0"], data["a1"]} == {"act_first", "act_second"}
    assert "act_first" in data["firstInspector"]
    assert "act_second" in data["secondInspector"]


def test_static_svg_preserves_parallel_edges_and_visible_loop(state, tmp_path):
    import xml.etree.ElementTree as ET

    state.register_bot(BOT)
    state.upsert_screen(BOT, "s1", "f1", 0, "Start", False)
    state.upsert_screen(BOT, "s2", "f2", 1, "Next", False)
    for action, target in (("first", "s2"), ("second", "s2"), ("loop", "s1")):
        state.upsert_graph_edge(BOT, {
            "source_screen_id": "s1", "destination_screen_id": target, "action_id": action,
        })
    maps = generate_maps(state, BOT, tmp_path / "maps")
    root = ET.parse(maps["svg"]).getroot()
    paths = root.findall(".//{*}g[@id='edges']/{*}path")
    assert len({path.attrib["d"] for path in paths}) == 3
    assert sum(" C " in path.attrib["d"] for path in paths) == 1


def test_graph_retains_same_label_for_distinct_actions(state):
    state.register_bot(BOT)
    state.upsert_screen(BOT, "s1", "f1", 0, "Start", False)
    state.upsert_screen(BOT, "s2", "f2", 1, "Next", False)
    for action_id in ("first", "second", "first"):
        state.add_transition(BOT, "s1", "s2", "Same", "callback", "edit", None, None, None, None, action_id=action_id)

    assert [edge["action_id"] for edge in build_graph(state, BOT)["edges"]] == ["first", "second"]


def test_partial_dast_export_shows_depth_limit_in_markdown_and_html(cfg, state):
    state.register_bot(BOT)
    state.set_bot_status(BOT, "done")
    state.progress_set(BOT, "limit_reason", "max_depth")
    outputs = generate_reports(cfg, state, BOT)
    for output in (outputs["report"], outputs["map_html"]):
        assert "достигнут предел глубины" in output.read_text(encoding="utf-8")


def test_dast_export_marks_non_root_screen_without_route(cfg, state):
    state.register_bot(BOT)
    state.upsert_screen(BOT, "root", "f0", 0, "Root", False)
    state.upsert_screen(BOT, "orphan", "f1", 2, "Unlinked", False)
    outputs = generate_reports(cfg, state, BOT)
    report = outputs["report"].read_text(encoding="utf-8")

    assert "**Полный путь:** /start" in report.split("## Экран "+chr(96)+"root")[1].split("## Экран")[0]
    assert "**Полный путь:** маршрут не найден" in report.split("## Экран "+chr(96)+"orphan")[1]


def test_dast_reexport_removes_stale_previews(cfg, state, tmp_path):
    from contextlib import closing

    state.register_bot(BOT)
    state.upsert_screen(BOT, "old", "old_fp", 0, "Old", False)
    outputs = generate_reports(cfg, state, BOT)
    preview_dir = outputs["graph"].parent / "screenshots_or_previews"
    assert (preview_dir / "old.html").exists()
    (preview_dir / "personal.html").write_text("Personal file", encoding="utf-8")

    with closing(State(tmp_path / "replacement.db")) as replacement:
        replacement.register_bot(BOT)
        replacement.upsert_screen(BOT, "new", "new_fp", 0, "New", False)
        generate_reports(cfg, replacement, BOT)

    assert not (preview_dir / "old.html").exists()
    assert (preview_dir / "new.html").exists()
    assert (preview_dir / "personal.html").exists()


def test_dast_reexport_removes_timeline_when_disabled(cfg, state):
    state.register_bot(BOT)
    outputs = generate_reports(cfg, state, BOT)
    timeline = outputs["graph"].parent / "timeline.json"
    assert timeline.exists()
    cfg.export_timeline_json = False

    generate_reports(cfg, state, BOT)

    assert not timeline.exists()


def _make_capture(msg_id: int, raw_text: str, *, version: int = 1, event_type: str = "new"):
    from tg_flowmap.dast.models import MessageCapture

    return MessageCapture(
        bot=BOT,
        chat_id=1,
        message_id=msg_id,
        version=version,
        event_type=event_type,
        captured_at="2026-12-12T10:00:00Z",
        raw_text=raw_text,
        html=raw_text,
        date="2026-12-12T10:00:00Z",
        edit_date=None,
        reply_to_msg_id=None,
    )


def test_markdown_captures_full_currency_prefixed_price(cfg, state):
    state.register_bot(BOT)
    state.upsert_screen(BOT, "s0", "fp0", 0, "Price $123.45 and 500 ₽", False)
    state.insert_message(_make_capture(10, "Price $123.45 and 500 ₽"), "s0")
    outputs = generate_reports(cfg, state, BOT)
    report = outputs["report"].read_text(encoding="utf-8")

    assert "**Цена:** $123.45, 500 ₽" in report


def test_crawl_meta_captures_error_column_and_svg_mmd_show_depth_notice(cfg, state):
    state.register_bot(BOT)
    state.set_bot_status(BOT, "error", "test-local-error")
    state.progress_set(BOT, "limit_reason", "max_depth")
    assert build_graph(state, BOT)["crawl_meta"]["error"] == "test-local-error"

    outputs = generate_reports(cfg, state, BOT)
    for key in ("report", "map_html", "map_svg", "map_mmd"):
        assert "достигнут предел глубины" in outputs[key].read_text(encoding="utf-8")


def test_render_tree_and_report_mark_unlinked_and_truncated_text(cfg, state):
    long_text = "A" * 4040 + "TAIL_MARKER"
    state.register_bot(BOT)
    state.upsert_screen(BOT, "only_new", "fp1", 2, "Unlinked", False)
    state.insert_message(_make_capture(20, long_text), "only_new")
    report = generate_reports(cfg, state, BOT)["report"].read_text(encoding="utf-8")

    assert "only_new (/start)" not in report
    assert "Несвязанные экраны" in report and "only_new" in report
    assert "маршрут не найден" in report
    assert "4051" in report and "messages.json" in report and "… [усечено]" in report


def test_report_separates_distinct_messages_from_same_message_edits(cfg, state):
    state.register_bot(BOT)
    state.upsert_screen(BOT, "multi", "fp_multi", 0, "Multi", False)
    state.insert_message(_make_capture(100, "Msg A"), "multi")
    state.insert_message(_make_capture(101, "Msg B"), "multi")
    report_distinct = generate_reports(cfg, state, BOT)["report"].read_text(encoding="utf-8")
    assert "**Наблюдений экрана (разные сообщения):** 2" in report_distinct
    assert "До/после последнего изменения:" not in report_distinct

    state.insert_message(_make_capture(100, "Msg A v2", version=2, event_type="edit"), "multi")
    report_edited = generate_reports(cfg, state, BOT)["report"].read_text(encoding="utf-8")
    assert "**Версии сообщения** (2): v1 (new), v2 (edit)" in report_edited
    assert "До/после последнего изменения:" in report_edited
    assert "- Msg A\n+ Msg A v2" in report_edited


def test_markdown_report_renders_initial_and_recovery_start_counts_without_subtraction():
    price_re = Config().compiled_price()
    for starts, rec_starts in ((1, 0), (1, 1), (1, 2), (2, 1)):
        md = format_report_markdown(
            bot=BOT,
            screens=[{"id": 1, "screen_id": "s0", "depth_min": 0, "requires_input": False}],
            transitions=[],
            routes=[],
            buttons=[],
            texts={"s0": "Root"},
            metrics={
                "recovery_start_count": rec_starts,
                "callbacks_pressed": 7,
                "reply_buttons_pressed": 2,
                "failed_button_sends": 1 if rec_starts else 0,
            },
            actions_total=10,
            starts_total=starts,
            premium_by_screen={},
            versions_by_screen={},
            media_by_screen={},
            price_re=price_re,
        )
        assert f"- **Первоначальных /start:** {starts}" in md
        assert f"- **Восстановительных /start (Recovery):** {rec_starts}" in md
        if rec_starts:
            assert "- **Нажатий кнопок (callback / reply):** 7 / 2 (не отправлено: 1)" in md
        else:
            assert "- **Нажатий кнопок (callback / reply):** 7 / 2\n" in md
