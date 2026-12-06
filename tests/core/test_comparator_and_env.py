from __future__ import annotations

from pathlib import Path

from tg_flowmap.core.comparator import BotComparator
from tg_flowmap.core.env import load_env_token
from tg_flowmap.core.llm_exporter import generate_llm_benchmark_prompt
from tg_flowmap.core.models import BotMap, Issue, MessageNode


def test_comparator_extract_metrics_nodes_list() -> None:
    """Verifies that extract_metrics_from_bot_map supports bot_map with nodes as a list (DAST format)."""
    bot_map = {
        "nodes": [
            {
                "id": "screen_1",
                "keyboard": {
                    "rows": [[{"label": "Btn1"}], [{"label": "Btn2"}]]
                },
            }
        ],
        "issues": [{"issue_type": "dead_end"}],
    }
    metrics = BotComparator.extract_metrics_from_bot_map(bot_map)
    assert metrics["screens_count"] == 1
    assert metrics["buttons_count"] == 2
    assert metrics["dead_ends"] == 1


def test_comparator_dast_routing_and_screens_fallback(tmp_path: Path) -> None:
    dast_a = {
        "summary": {"screens": 5, "buttons": 12, "routes": 4, "dead_ends": 1, "max_depth": 3},
        "nodes": [{"id": "s1"}, {"id": "s2"}],
    }
    dast_b = {
        "summary": {"screens": 3, "buttons": 8, "routes": 2, "dead_ends": 0, "max_depth": 2},
        "nodes": [{"id": "s1"}],
    }
    comp = BotComparator("BotA", dast_a, "BotB", dast_b)
    comparison_md = comp.build_comparison_markdown()
    assert "| Всего интерактивных действий | 12 | 8 | — |" in comparison_md

    out = comp.export(tmp_path)
    prompt_content = out["llm_prompt"].read_text(encoding="utf-8")
    assert "BotA" in prompt_content
    assert "BotB" in prompt_content


def test_llm_exporter_dict_and_list_screens():
    dict_screens = {
        "s1": {"screen_id": "s1", "title": "Screen 1", "buttons": [{"label": "Btn1"}]}
    }
    prompt = generate_llm_benchmark_prompt(
        "BotA", {}, "BotB", {}, bot_a_screens=dict_screens, bot_b_screens=[{"screen_id": "s2"}]
    )
    assert "Screen 1" in prompt
    assert "s2" in prompt


def test_comparator_metrics_with_issue_dataclass():
    """Verifies extract_metrics_from_bot_map works when issues list contains Issue dataclasses."""
    issue1 = Issue(issue_type="dead_end", severity="warning", message="dead end test")
    issue2 = Issue(issue_type="missing_back", severity="info", message="missing back test")
    bot_map = {
        "nodes": {"start": {"keyboard": {"rows": []}}},
        "issues": [issue1, issue2],
    }
    metrics = BotComparator.extract_metrics_from_bot_map(bot_map)
    assert metrics["dead_ends"] == 1
    assert metrics["missing_back"] == 1


def test_llm_exporter_extracts_buttons_from_keyboard_rows():
    """Verifies that screens with keyboard.rows extract button text in llm benchmark prompt."""
    screens = {
        "scr_1": {
            "title": "Main Menu",
            "keyboard": {
                "rows": [
                    [{"text": "Каталог", "callback_data": "cat"}, {"text": "Помощь", "callback_data": "help"}],
                ]
            },
        }
    }
    prompt = generate_llm_benchmark_prompt(
        bot_a_name="BotA",
        bot_a_metrics={"screens_count": 1, "buttons_count": 2},
        bot_b_name="BotB",
        bot_b_metrics={},
        bot_a_screens=screens,
    )
    assert "Каталог, Помощь" in prompt
    assert "нет кнопок" not in prompt


def test_comparator_does_not_fabricate_max_depth(tmp_path: Path):
    metrics = BotComparator.extract_metrics_from_dast({})
    assert metrics["max_depth"] is None

    empty_graph = {"nodes": [], "edges": []}
    exported = BotComparator("BotA", {}, "BotB", empty_graph).export(tmp_path)
    prompt = exported["llm_prompt"].read_text(encoding="utf-8")
    assert "не измерено" in prompt
    assert "| Глубина каталога | 8" not in prompt


def test_comparator_distinguishes_dast_list_nodes_and_exports_botmap(tmp_path: Path):
    bmap = BotMap(nodes={"s0": MessageNode(id="s0", title="Home")})
    comp = BotComparator("MyBot", bmap, "DastBot", {"nodes": [{"id": "s1", "buttons": [{"label": "B1"}]}], "edges": []})
    exported = comp.export(tmp_path / "cmp")
    assert "Home" in exported["llm_prompt"].read_text(encoding="utf-8")
    assert "| Всего экранов в структуре | 1 | 1 |" in exported["comparison"].read_text(encoding="utf-8")


def test_env_token_prefers_project_dotenv_over_cwd(tmp_path: Path, monkeypatch):
    proj = tmp_path / "proj"
    cwd_dir = tmp_path / "cwd"
    proj.mkdir()
    cwd_dir.mkdir()
    (cwd_dir / ".env").write_text("BOT_TOKEN=111:cwd\n", encoding="utf-8")
    (proj / ".env").write_text("BOT_TOKEN=222:proj\n", encoding="utf-8")
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.chdir(cwd_dir)
    assert load_env_token(proj) == "222:proj"
