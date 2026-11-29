import json

import pytest

from tg_flowmap.core.compare_loader import load_target_data
from tg_flowmap.core.comparator import BotComparator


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
