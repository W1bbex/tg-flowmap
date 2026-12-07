import json

import pytest

from tg_flowmap.cli import run_compare
from tg_flowmap.compare_loader import load_target_data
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
