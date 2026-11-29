import json

import pytest

from tg_flowmap.cli import run_compare
from tg_flowmap.core.compare_loader import load_target_data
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
    assert f"| Всего интерактивных действий | {expected_buttons} | {expected_buttons} | Ничья |" in report
