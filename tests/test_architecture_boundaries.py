from __future__ import annotations

import ast
from pathlib import Path

from tg_flowmap.core.models import Button, Keyboard, MessageNode
from tg_flowmap.dast.map_render import generate_maps
from tg_flowmap.dast.models import EntityInfo, MediaInfo, MessageCapture
from tg_flowmap.dast.state import State
from tg_flowmap.sast.builder_utils import unwind_call_chain
from tg_flowmap.sast.linter import lint_button

PKG_DIR = Path(__file__).resolve().parent.parent / "tg_flowmap"


def test_legacy_root_shims_removed():
    removed = [
        PKG_DIR / "models.py",
        PKG_DIR / "parser.py",
        PKG_DIR / "analyzer.py",
        PKG_DIR / "ast_evaluator.py",
        PKG_DIR / "emoji_fetcher.py",
        PKG_DIR / "visualizer.py",
        PKG_DIR / "visualizer" / "generator.py",
    ]
    present = [str(p.relative_to(PKG_DIR)) for p in removed if p.exists()]
    assert not present, f"Legacy root shims still exist: {present}"


def test_core_sast_dast_never_call_print():
    violations: list[str] = []
    for sub in ("core", "sast", "dast"):
        for py_file in sorted((PKG_DIR / sub).rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                    violations.append(f"{py_file.relative_to(PKG_DIR)}:{node.lineno}")
    assert not violations, f"Disallowed print() calls in core/sast/dast: {violations}"


def test_dast_reports_and_comparison_never_use_raw_state_query():
    forbidden_attrs = {"_query", "_query_one", "_exec"}
    targets = [
        PKG_DIR / "dast" / "reports.py",
        PKG_DIR / "dast" / "comparison.py",
        PKG_DIR / "dast" / "map_render.py",
        PKG_DIR / "dast" / "report_formatters.py",
    ]
    violations: list[str] = []
    for py_file in targets:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in forbidden_attrs:
                violations.append(f"{py_file.relative_to(PKG_DIR)}:{node.lineno} -> .{node.attr}")
    assert not violations, f"Raw SQL access outside storage repos: {violations}"


def test_state_storage_repos_named_read_queries(tmp_path: Path):
    state = State(tmp_path / "test_repos.db")
    try:
        state.register_bot("@shop_bot", chat_id=101)
        state.upsert_screen("@shop_bot", "scr_1", "fp_1", depth=0, text_norm="Catalog", requires_input=False)

        cap1 = MessageCapture(
            bot="@shop_bot",
            chat_id=101,
            message_id=1,
            version=1,
            event_type="new",
            captured_at="2026-11-29T12:00:00+00:00",
            raw_text="First draft",
            html="First draft",
            date="2026-11-29T12:00:00+00:00",
            edit_date=None,
            reply_to_msg_id=None,
            has_force_reply=False,
            entities=[EntityInfo(type="custom_emoji", offset=0, length=2, document_id=555001, is_premium=True, symbol="★")],
            media=[MediaInfo(kind="photo", tg_id="p1", size=1234, file_path="/tmp/p1.jpg")],
        )
        cap2 = MessageCapture(
            bot="@shop_bot",
            chat_id=101,
            message_id=1,
            version=2,
            event_type="edit",
            captured_at="2026-11-29T12:01:00+00:00",
            raw_text="Price: 500 RUB",
            html="Price: 500 RUB",
            date="2026-11-29T12:01:00+00:00",
            edit_date=None,
            reply_to_msg_id=None,
            has_force_reply=False,
        )
        state.insert_message(cap1, "scr_1")
        state.insert_message(cap2, "scr_1")

        assert state.screen_texts_map("@shop_bot") == {"scr_1": "Price: 500 RUB"}
        latest = state.latest_message_with_details("@shop_bot", "scr_1")
        assert latest is not None and latest["raw_text"] == "Price: 500 RUB"
        assert state.screen_premium_emojis("@shop_bot") == {"scr_1": {"555001"}}
        assert [v["version"] for v in state.screen_message_versions("@shop_bot", "scr_1")] == [1, 2]
        assert len(state.screen_media_rows("@shop_bot", "scr_1")) == 1
        assert state.screens_with_photo_media("@shop_bot") == {"scr_1"}
    finally:
        state.close()


def test_dast_map_template_renders_valid_html(tmp_path: Path):
    template_file = PKG_DIR / "dast" / "templates" / "dast_map.html"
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


def test_sast_linter_and_builder_utils_directly():
    call_expr = ast.parse("InlineKeyboardBuilder().button(text='Go', callback_data='go').adjust(2)").body[0].value
    root_id, chain = unwind_call_chain(call_expr)
    assert root_id is not None and "InlineKeyboardBuilder" in root_id
    assert [name for name, _ in chain] == ["button", "adjust"]

    kb = Keyboard(name="test_kb", rows=[[Button(text="Broken", icon_custom_emoji_id="bad_id")]])
    node = MessageNode(id="cb:test", title="Test", keyboard=kb, source_file="bot.py", line_number=10)
    issues = lint_button(kb.rows[0][0], node)
    issue_types = {i.issue_type for i in issues}
    assert "null_emoji" in issue_types
    assert "invalid_button" in issue_types


def test_crawler_recovery_mixin_removed(tmp_path: Path):
    import importlib
    from tg_flowmap.dast.action_runner import ActionRunner
    from tg_flowmap.dast.config import Config
    from tg_flowmap.dast.crawler import BotCrawler
    from tg_flowmap.dast.observer import ScreenObserver
    from tg_flowmap.dast.recovery import RecoveryService
    from tg_flowmap.dast.safety import SafetyFilter
    from tg_flowmap.dast.timeline_log import ActionLogger, TimelineWriter

    assert not (PKG_DIR / "dast" / "crawler_recovery.py").exists()
    try:
        importlib.import_module("tg_flowmap.dast.crawler_recovery")
        raised = False
    except ModuleNotFoundError:
        raised = True
    assert raised
    assert "CrawlerRecoveryMixin" not in [cls.__name__ for cls in BotCrawler.__mro__]

    cfg = Config(root=tmp_path)
    state = State(tmp_path / "crawler_comp.db")
    writer = TimelineWriter(tmp_path / "timeline.jsonl")
    try:
        crawler = BotCrawler(
            cfg=cfg,
            state=state,
            logger=ActionLogger(state, writer),
            safety=SafetyFilter(cfg),
            navigator=None,
            manual_answers={},
            bot="@demo_bot",
        )
        assert isinstance(crawler.observer, ScreenObserver)
        assert isinstance(crawler.recovery, RecoveryService)
        assert isinstance(crawler.action_runner, ActionRunner)
    finally:
        writer.close()
        state.close()


def test_navigation_graph_shared_dijkstra():
    from tg_flowmap.dast.navigation_graph import NavigationGraph

    graph = NavigationGraph("@demo_bot")
    graph.record_transition("s0", "act_1", "s1", "edit", success=True)
    graph.record_transition("s1", "act_2", "s2", "edit", success=True)
    graph.record_transition("s0", "act_3", "s3", "edit", success=True)

    shortest = graph.find_shortest_path("s0", "s2")
    assert shortest is not None
    assert [edge.destination_screen_id for edge in shortest] == ["s1", "s2"]

    nearest = graph.find_nearest_screen_with_targets("s0", {"s2", "s3"})
    assert nearest is not None
    sid, edges, _cost = nearest
    assert sid == "s3"
    assert len(edges) == 1

    direct = graph._dijkstra("s0", lambda node: node == "s2")
    assert direct is not None and direct[0] == "s2"


def test_core_env_and_sast_markdown_and_compare_loader(tmp_path: Path, monkeypatch):
    from tg_flowmap.compare_loader import load_target_data
    from tg_flowmap.core.env import load_env_token
    from tg_flowmap.core.models import BotMap, Issue
    from tg_flowmap.sast.markdown_report import build_sast_markdown_report

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    bot_dir = tmp_path / "bot_proj"
    bot_dir.mkdir()
    bot_file = bot_dir / "bot.py"
    bot_file.write_text(
        'from aiogram.types import InlineKeyboardButton\n'
        'kb = [[InlineKeyboardButton(text="Go", callback_data="go")]]\n',
        encoding="utf-8",
    )
    (bot_dir / ".env").write_text("BOT_TOKEN=123456:ABCDEF_test_token\n", encoding="utf-8")

    assert load_env_token(bot_file) == "123456:ABCDEF_test_token"

    kb = Keyboard(name="main_kb", rows=[[Button(text="Catalog", callback_data="cat")]])
    bmap = BotMap(
        nodes={"start": MessageNode(id="start", title="Start", keyboard=kb)},
        issues=[Issue(issue_type="dead_end", severity="warning", message="Dead end", source_file=str(bot_file), line_number=1)],
        stats={"total_nodes": 1, "dead_ends": 1},
    )
    md = build_sast_markdown_report(bmap, bot_file)
    assert "TG-FLOWMAP SAST Report: bot.py" in md
    assert "`Catalog`" in md
    assert "[DEAD_END]" in md

    loaded = load_target_data(str(bot_file), tmp_path / "out")
    assert loaded is not None
    assert "metrics" in loaded and "screens" in loaded


def test_launcher_ui_and_actions_importable(tmp_path: Path):
    from tg_flowmap.launcher.actions import RESERVED_CLI_COMMANDS
    from tg_flowmap.launcher.config_wizard import is_telethon_configured
    from tg_flowmap.launcher.ui import clean_input_path

    sample = tmp_path / "bot_entry.py"
    sample.write_text("# bot", encoding="utf-8")
    assert clean_input_path(f'"{sample}"') == sample.resolve()

    cfg_path = tmp_path / "config.json"
    assert is_telethon_configured(cfg_path) is False
    cfg_path.write_text('{"api_id": 42, "api_hash": "0123456789abcdef"}', encoding="utf-8")
    assert is_telethon_configured(cfg_path) is True
    assert {"sast", "dast", "compare"}.issubset(RESERVED_CLI_COMMANDS)


def test_core_package_has_no_sast_or_dast_imports():
    """Verify tg_flowmap.core never imports upper-layer sast or dast packages."""
    core_dir = PKG_DIR / "core"
    violations: list[str] = []
    for py_file in sorted(core_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(("tg_flowmap.sast", "tg_flowmap.dast")):
                        violations.append(f"{py_file.name}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith(("tg_flowmap.sast", "tg_flowmap.dast")) or (
                    node.level >= 2 and node.module.split(".")[0] in {"sast", "dast"}
                ):
                    violations.append(f"{py_file.name}:{node.lineno} imports {node.module}")
    assert violations == []


def test_env_token_logs_warning_on_unreadable_dotenv(tmp_path: Path, monkeypatch, caplog):
    from tg_flowmap.core.env import load_env_token

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)

    # Make .env a directory so read_text raises OSError/PermissionError/IsADirectoryError
    (tmp_path / ".env").mkdir()
    with caplog.at_level("WARNING", logger="tg_flowmap.core.env"):
        token = load_env_token(tmp_path)

    assert token is None
    assert any(rec.levelname == "WARNING" and ".env" in rec.message for rec in caplog.records)


def test_comparator_supports_raw_screens_list_and_omits_fabricated_depth(tmp_path: Path):
    from tg_flowmap.core.comparator import BotComparator

    raw_dast = {
        "bot": "@sample_bot",
        "screens": [
            {"id": "s1", "title": "Start", "text": "Welcome", "buttons": [{"label": "Go"}, {"label": "Back"}]},
            {"id": "s2", "title": "Leaf", "text": "Done", "buttons": []},
        ],
    }
    comp = BotComparator("SampleBot", raw_dast, "OtherBot", {"nodes": {}})
    metrics_a, _ = comp._resolve_metrics()

    assert metrics_a["screens_count"] == 2
    assert metrics_a["buttons_count"] == 2
    assert metrics_a["max_depth"] is None
