import json

import pytest

from tg_flowmap.cli import run_compare
from tg_flowmap.compare_loader import load_target_data
from tg_flowmap.core.comparison_metrics import extract_snapshot_metrics
from tg_flowmap.core.comparator import BotComparator


@pytest.mark.parametrize("scan_directory", [False, True])
def test_compare_rejects_a_source_with_no_readable_python(scan_directory, tmp_path):
    project = tmp_path / "broken"
    project.mkdir()
    invalid = project / "broken.py"
    invalid.write_text("async def bad(:\n", encoding="utf-8")
    good = tmp_path / "good.py"
    good.write_text("VALUE = 'valid Python without handlers'\n", encoding="utf-8")
    out = tmp_path / "output"

    assert run_compare(str(project if scan_directory else invalid), str(good), output_dir=out) == 1
    assert not (out / "comparison.md").exists()
    assert not (out / "llm_prompt.md").exists()


def test_compare_marks_partial_analysis_in_both_reports(tmp_path):
    project = tmp_path / "partial"
    project.mkdir()
    (project / "broken.py").write_text("async def bad(:\n", encoding="utf-8")
    (project / "valid.py").write_text("VALUE = 'valid Python without handlers'\n", encoding="utf-8")
    good = tmp_path / "good.py"
    good.write_text("VALUE = 'valid Python without handlers'\n", encoding="utf-8")
    out = tmp_path / "output"

    assert run_compare(str(project), str(good), output_dir=out) == 0
    for filename in ("comparison.md", "llm_prompt.md"):
        report = (out / filename).read_text(encoding="utf-8")
        assert "partial" in report
        assert "пропущено файлов: 1" in report


@pytest.mark.parametrize("nodes, expected_buttons", [
    ([{"id": "a", "buttons": []}, {"id": "b", "buttons": []}], 0),
    ([{"id": "a"}, {"id": "b"}], 1),
    ([{"id": "a", "buttons": []}, {"id": "b"}], 0),
])
def test_compare_uses_edge_count_only_for_legacy_graphs_without_buttons(nodes, expected_buttons, tmp_path):
    graph = {"nodes": nodes, "edges": [{"from": "a", "to": "b", "action_type": "manual_answer"}]}
    bot_dir = tmp_path / "target_bot"
    bot_dir.mkdir()
    (bot_dir / "graph.json").write_text(json.dumps(graph), encoding="utf-8")

    loaded = load_target_data("@target_bot", tmp_path)
    assert loaded["metrics"]["buttons_count"] == expected_buttons
    comparator = BotComparator("Loaded", loaded, "Raw", graph)
    report = comparator.build_comparison_markdown()
    assert f"| Всего интерактивных действий | {expected_buttons} | {expected_buttons} | — |" in report


def test_load_target_data_handles_camelcase_and_telegram_url(tmp_path):
    bot_out = tmp_path / "output" / "camel_bot"
    bot_out.mkdir(parents=True)
    (bot_out / "graph.json").write_text(
        json.dumps({"nodes": [{"id": "s1", "text_normalized": "Hi", "buttons": [{"label": "Go"}]}], "edges": []}),
        encoding="utf-8",
    )
    loaded = load_target_data("https://t.me/Camel_Bot", tmp_path / "output")
    assert loaded is not None
    assert loaded["metrics"]["screens_count"] == 1


def test_load_target_data_blocks_legacy_path_traversal(tmp_path):
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "graph.json").write_text(json.dumps({"nodes": [], "edges": []}), encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    assert load_target_data("../secret", out_dir) is None


def test_run_compare_does_not_create_output_dir_on_missing_source(tmp_path):
    out_dir = tmp_path / "deferred_out"
    assert run_compare(str(tmp_path / "missing_a.py"), str(tmp_path / "missing_b.py"), output_dir=out_dir) == 1
    assert not out_dir.exists()


def test_load_target_data_reads_single_python_file(tmp_path):
    bot_file = tmp_path / "bot.py"
    bot_file.write_text(
        'from aiogram.types import InlineKeyboardButton\n'
        'kb = [[InlineKeyboardButton(text="Go", callback_data="go")]]\n',
        encoding="utf-8",
    )
    loaded = load_target_data(str(bot_file), tmp_path / "out")
    assert loaded is not None
    assert "metrics" in loaded and "screens" in loaded


def test_empty_dir_fails_strict_and_rejected_by_compare_loader(tmp_path):
    from tg_flowmap.cli import run_analysis

    empty_dir = tmp_path / "empty_build"
    empty_dir.mkdir()
    (empty_dir / "README.txt").write_text("no python here", encoding="utf-8")

    assert run_analysis(empty_dir, strict=True) == 1
    assert load_target_data(str(empty_dir), tmp_path / "out") is None


def test_load_target_data_rejects_invalid_graph_json_shape(tmp_path):
    bad_obj_dir = tmp_path / "out" / "wrong_obj"
    bad_obj_dir.mkdir(parents=True)
    (bad_obj_dir / "graph.json").write_text(json.dumps({"foo": "bar"}), encoding="utf-8")
    assert load_target_data("@wrong_obj", tmp_path / "out") is None

    bad_list_dir = tmp_path / "out" / "wrong_list"
    bad_list_dir.mkdir(parents=True)
    (bad_list_dir / "graph.json").write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert load_target_data("@wrong_list", tmp_path / "out") is None


def test_dast_graph_records_completeness_and_compare_warns(tmp_path):
    from tg_flowmap.dast.reports import build_graph
    from tg_flowmap.dast.state import State

    state = State(tmp_path / "dast.db")
    try:
        state.register_bot("@partial_bot", 1)
        state.upsert_screen("@partial_bot", "s1", "fp1", 0, "Root", False)
        state.push_frontier("@partial_bot", "s1", "act_1", [], depth=1)
        state.set_bot_status("@partial_bot", "limit_reached")
        partial_graph = build_graph(state, "@partial_bot")
        assert partial_graph["crawl_meta"]["complete"] is False
        assert partial_graph["crawl_meta"]["status"] == "limit_reached"
        assert partial_graph["crawl_meta"]["frontier_remaining"] == 1

        state.register_bot("@done_bot", 2)
        state.upsert_screen("@done_bot", "s2", "fp2", 0, "DoneRoot", False)
        state.set_bot_status("@done_bot", "done")
        done_graph = build_graph(state, "@done_bot")
        assert done_graph["crawl_meta"]["complete"] is True
        assert done_graph["crawl_meta"]["status"] == "done"
        assert done_graph["crawl_meta"]["frontier_remaining"] == 0
    finally:
        state.close()

    out_dir = tmp_path / "out"
    (out_dir / "partial_bot").mkdir(parents=True)
    (out_dir / "partial_bot" / "graph.json").write_text(json.dumps(partial_graph), encoding="utf-8")
    (out_dir / "legacy_bot").mkdir(parents=True)
    (out_dir / "legacy_bot" / "graph.json").write_text(json.dumps({"nodes": [], "edges": []}), encoding="utf-8")

    assert run_compare("@partial_bot", "@legacy_bot", output_dir=out_dir) == 0
    comp_md = (out_dir / "comparison.md").read_text(encoding="utf-8")
    prompt_md = (out_dir / "llm_prompt.md").read_text(encoding="utf-8")
    for doc in (comp_md, prompt_md):
        assert "Неполный DAST-снимок @partial_bot" in doc
        assert "limit_reached" in doc
        assert "Полнота DAST-снимка @legacy_bot неизвестна" in doc


def test_run_compare_distinguishes_same_filename_sources(tmp_path):
    dir_a = tmp_path / "v1"
    dir_b = tmp_path / "v2"
    dir_a.mkdir()
    dir_b.mkdir()
    bot_a = dir_a / "bot.py"
    bot_b = dir_b / "bot.py"

    bot_a.write_text(
        '''
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

@router.message(Command("start"))
async def start_cmd(msg):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Missing", callback_data="missing_route")]])
    await msg.answer("V1", reply_markup=kb)
''',
        encoding="utf-8",
    )
    bot_b.write_text(
        '''
from aiogram.filters import Command

@router.message(Command("start"))
async def start_cmd(msg):
    await msg.answer("V2")
''',
        encoding="utf-8",
    )

    out_dir = tmp_path / "cmp_out"
    assert run_compare(str(bot_a), str(bot_b), output_dir=out_dir) == 0

    comp_md = (out_dir / "comparison.md").read_text(encoding="utf-8")
    prompt_md = (out_dir / "llm_prompt.md").read_text(encoding="utf-8")
    for doc in (comp_md, prompt_md):
        assert "v1/bot.py [A]" in doc
        assert "v2/bot.py [B]" in doc
    assert "| Тупиковые кнопки (Dead-ends) | 1 | 0 | v2/bot.py [B] (меньше = лучше) |" in comp_md



@pytest.mark.parametrize("selected_snapshot", ["{", '{"nodes": []}', None])
def test_compare_fallback_is_reserved_for_absent_snapshots_and_is_disclosed(selected_snapshot, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for folder in (tmp_path / "output" / "alpha_bot", tmp_path / "chosen" / "alpha_bot"):
        folder.mkdir(parents=True)
    (tmp_path / "output" / "alpha_bot" / "graph.json").write_text(
        '{"nodes": [{"id": "stale", "text": "OLDER SNAPSHOT"}]}', encoding="utf-8",
    )
    selected = tmp_path / "chosen" / "alpha_bot" / "graph.json"
    if selected_snapshot is not None:
        selected.write_text(selected_snapshot, encoding="utf-8")
    source = tmp_path / "bot.py"
    source.write_text("x = 0\n", encoding="utf-8")

    assert run_compare("@alpha_bot", str(source), tmp_path / "chosen") == (1 if selected_snapshot == "{" else 0)
    for name in ("comparison.md", "llm_prompt.md"):
        report = tmp_path / "chosen" / name
        if selected_snapshot == "{":
            assert not report.exists()
        else:
            assert ("резервного каталога" in report.read_text(encoding="utf-8")) is (selected_snapshot is None)


@pytest.mark.parametrize("summary", [{"screens": 0, "buttons": 12, "max_depth": 0}, {}])
def test_compare_loader_preserves_known_metrics_or_uses_node_depth(summary, tmp_path):
    bot = tmp_path / "sample_bot"
    bot.mkdir()
    (bot / "graph.json").write_text(json.dumps({
        "summary": summary, "nodes": [{"id": "a", "depth": 3}], "edges": [],
    }), encoding="utf-8")
    data = load_target_data("@sample_bot", tmp_path)
    assert data is not None
    metrics = data["metrics"]
    assert (metrics["screens_count"], metrics["buttons_count"], metrics["max_depth"]) == (
        (0, 12, 0) if summary else (1, 0, 3)
    )


def test_compare_rejects_missing_source_path_and_mismatched_snapshot_owner(tmp_path):
    rogue_dir = tmp_path / "alpha_bot_py"
    rogue_dir.mkdir()
    (rogue_dir / "graph.json").write_text('{"nodes": [{"id": "s1", "text": "Rogue"}], "edges": []}', encoding="utf-8")
    assert load_target_data(str(tmp_path / "alpha_bot.py"), tmp_path) is None
    assert load_target_data("alpha_bot.py", tmp_path) is None

    mismatch_dir = tmp_path / "missing_bot"
    mismatch_dir.mkdir()
    (mismatch_dir / "graph.json").write_text(
        json.dumps({"nodes": [{"id": "s1", "bot": "@different_bot", "text": "Other"}], "edges": []}),
        encoding="utf-8",
    )
    assert load_target_data("@missing_bot", tmp_path) is None


def test_compare_incomplete_sast_at_bot_shadow_schema_warnings_legacy_dict_and_long_paths(tmp_path, monkeypatch):
    from tg_flowmap.core.fs_utils import atomic_write_text
    from tg_flowmap.core.models import BotMap, MessageNode
    from tg_flowmap.sast.markdown_report import build_sast_markdown_report

    # 1. Incomplete SAST propagates to comparison + LLM prompt
    inc_bot = tmp_path / "inc_bot"
    inc_bot.mkdir()
    (inc_bot / "bot.py").write_text(
        "from telegram.ext import Application, MessageHandler, filters\n"
        "def wire(app): app.add_handler(MessageHandler(filters.ALL, fn))\n",
        encoding="utf-8",
    )
    sast_data = load_target_data(str(inc_bot), tmp_path / "out")
    assert sast_data is not None and sast_data["incomplete_coverage"] is True
    comp = BotComparator("MyBot", sast_data, "Other", {"summary": {"screens": 1, "buttons": 1}})
    exported_inc = comp.export(tmp_path / "exp_inc")
    assert "Неполное SAST-покрытие" in exported_inc["comparison"].read_text(encoding="utf-8")
    assert "Неполное SAST-покрытие" in exported_inc["llm_prompt"].read_text(encoding="utf-8")

    # 2. Local directory '@shadow' must not shadow '@shadow' snapshot
    monkeypatch.chdir(tmp_path)
    (tmp_path / "@shadow").mkdir()
    snap_dir = tmp_path / "out" / "shadow"
    snap_dir.mkdir(parents=True)
    (snap_dir / "graph.json").write_text(
        json.dumps({"nodes": [{"id": "s1", "text": "Snap", "buttons": "oops"}], "edges": [], "crawl_meta": {"status": "done", "complete": "false"}}),
        encoding="utf-8",
    )
    assert load_target_data("", tmp_path / "out") is None
    loaded_snap = load_target_data("@shadow", tmp_path / "out")
    assert loaded_snap is not None
    assert any("buttons" in w for w in loaded_snap.get("schema_warnings", []))
    assert sum("complete" in w for w in loaded_snap.get("schema_warnings", [])) == 1

    # 3. Legacy dict 'screens' classifies as DAST and preserves keys in LLM prompt
    legacy = {"screens": {"menu_screen": {"buttons": ["Go"]}, "help_screen": {"buttons": ["Back"]}}, "edges": []}
    comp_leg = BotComparator("LegBot", legacy, "Raw", {"nodes": [], "edges": []})
    metrics_leg, _ = comp_leg._resolve_metrics()
    assert metrics_leg["screens_count"] == 2
    assert metrics_leg["buttons_count"] == 2
    prompt_leg = comp_leg.export(tmp_path / "exp_leg")["llm_prompt"].read_text(encoding="utf-8")
    assert "[menu_screen]" in prompt_leg and "[help_screen]" in prompt_leg

    # 4. Header name for Path('.') + clamped atomic write temp name
    from pathlib import Path
    md = build_sast_markdown_report(BotMap(nodes={"s": MessageNode(id="s", title="S")}), Path("."))
    assert md.splitlines()[0].strip().endswith(tmp_path.name)
    long_target = tmp_path / ("a" * 240 + ".md")
    atomic_write_text(long_target, "ok")
    assert long_target.read_text(encoding="utf-8") == "ok"


def test_compare_path_prefix_at_summary_warnings_legacy_dict_nodes_and_atomic_pair(tmp_path):
    from unittest.mock import patch

    out_dir = tmp_path / "out"
    snap_dir = out_dir / "demo_bot"
    snap_dir.mkdir(parents=True)
    bad_summary_graph = {
        "nodes": [{"id": "s1", "buttons": [{"label": "Go"}]}],
        "edges": [],
        "summary": {"screens": 99, "buttons": 1},
    }
    (snap_dir / "graph.json").write_text(json.dumps(bad_summary_graph), encoding="utf-8")

    # Missing path prefixed with '@' must NOT resolve to '@demo_bot' snapshot
    assert load_target_data("@demo_bot/missing.json", out_dir) is None

    # CLI compare path must preserve DAST summary contradiction warnings
    loaded = load_target_data("@demo_bot", out_dir)
    assert loaded is not None
    assert any("summary" in w for w in loaded.get("schema_warnings", []))
    comp = BotComparator("Snap", loaded, "Other", {"summary": {"screens": 1, "buttons": 1}})
    exported = comp.export(tmp_path / "exp_sum")
    assert "99" in exported["comparison"].read_text(encoding="utf-8")
    assert "Некорректная схема снимка Snap" in exported["comparison"].read_text(encoding="utf-8")
    assert "Некорректная схема снимка Snap" in exported["llm_prompt"].read_text(encoding="utf-8")

    # Direct API classifies legacy DAST dict 'nodes' without crawl_meta consistently with llm_exporter
    legacy_nodes_dict = {
        "nodes": {"scr1": {"text": "Home", "buttons": [{"label": "Catalog"}]}},
        "edges": [],
    }
    direct_comp = BotComparator("Legacy", legacy_nodes_dict, "Raw", {"nodes": [], "edges": []})
    direct_metrics, _ = direct_comp._resolve_metrics()
    assert direct_metrics["buttons_count"] == 1
    direct_out = direct_comp.export(tmp_path / "exp_direct")
    assert "| Всего интерактивных действий | 1 | 0 | — |" in direct_out["comparison"].read_text(encoding="utf-8")
    assert "Catalog" in direct_out["llm_prompt"].read_text(encoding="utf-8")

    # Concurrent/interleaved export keeps comparison.md & llm_prompt.md paired from a single run
    pair_dir = tmp_path / "pair"
    comp_a = BotComparator("BotA", {"summary": {"screens": 1, "buttons": 1}}, "Ref", {"summary": {"screens": 1, "buttons": 1}})
    comp_b = BotComparator("BotB", {"summary": {"screens": 2, "buttons": 2}}, "Ref", {"summary": {"screens": 1, "buttons": 1}})
    orig_generate = BotComparator.export

    interleaved_once = {"done": False}
    from tg_flowmap.core import comparator as comp_mod
    real_gen = comp_mod.generate_llm_benchmark_prompt

    def interleaved_gen(*args, **kwargs):
        if not interleaved_once["done"] and kwargs.get("bot_a_name") == "BotA":
            interleaved_once["done"] = True
            orig_generate(comp_b, pair_dir)
        return real_gen(*args, **kwargs)

    with patch.object(comp_mod, "generate_llm_benchmark_prompt", side_effect=interleaved_gen):
        comp_a.export(pair_dir)

    comp_md = (pair_dir / "comparison.md").read_text(encoding="utf-8")
    prompt_md = (pair_dir / "llm_prompt.md").read_text(encoding="utf-8")
    assert ("BotA" in comp_md and "BotA" in prompt_md) or ("BotB" in comp_md and "BotB" in prompt_md)

@pytest.mark.parametrize("summary, expected", [({}, (1, 1, None)), ({"screens": 0, "buttons": 0, "dead_ends": 0}, (0, 0, 0))])
def test_snapshot_metrics_match_loader_and_direct_comparison(summary, expected, tmp_path):
    graph = {"nodes": {"a": {"buttons": [{"label": "Go"}]}}, "edges": [], "summary": summary, "crawl_meta": {}}
    bot_dir = tmp_path / "target_bot"
    bot_dir.mkdir()
    (bot_dir / "graph.json").write_text(json.dumps(graph), encoding="utf-8")

    loaded = load_target_data("@target_bot", tmp_path)
    assert loaded is not None
    direct = extract_snapshot_metrics(graph)
    assert direct == extract_snapshot_metrics(loaded)
    assert (direct["screens_count"], direct["buttons_count"], direct["dead_ends"]) == expected

@pytest.mark.parametrize("data, expected", [
    ({"nodes": {}}, 123),
    ({"summary": {}}, 234),
    ({"nodes": [{"id": "s1"}]}, 1),
    ({"metrics": {"screens_count": 0}, "nodes": []}, 0),
])
def test_comparator_report_respects_custom_metric_extractors(data, expected):
    class CustomComparator(BotComparator):
        @staticmethod
        def extract_metrics_from_bot_map(data):
            return {"screens_count": 123}

        @staticmethod
        def extract_metrics_from_dast(data):
            return {"screens_count": 234}

    comparator = CustomComparator("Custom", data, "Reference", {"metrics": {"screens_count": 456}})
    assert any(f"| {expected} | 456 |" in row for row in comparator.build_comparison_markdown().splitlines())
