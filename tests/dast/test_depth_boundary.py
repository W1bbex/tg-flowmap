import asyncio

import pytest

from conftest import FakeMessage, FakeNavigator, inline_markup, make_crawler


@pytest.mark.parametrize("mode", ["graph", "legacy"])
def test_crawl_stops_at_configured_depth(cfg, state, tmp_path, mode):
    cfg.max_depth = 1
    cfg.navigation_mode = mode
    messages = [FakeMessage(1, f"Screen {i}", reply_markup=(
        inline_markup([[(f"Open step {i + 1}", f"step_{i + 1}".encode())]])
        if i < 4 else None
    )) for i in range(5)]
    nav = FakeNavigator(messages[0], {
        f"step_{i + 1}".encode(): {"kind": "edit", "msg": messages[i + 1]}
        for i in range(4)
    })
    crawler, writer = make_crawler(cfg, state, nav, tmp_path=tmp_path)
    try:
        assert asyncio.run(crawler.run()) == "done"
        assert nav.presses == [b"step_1"]
        assert max(s["depth_min"] for s in state.screens_all("@fake_bot")) == 1
    finally:
        writer.close()


def test_depth_limited_crawl_marks_graph_incomplete_and_warns_in_compare(cfg, state, tmp_path):
    from tg_flowmap.core.comparator import BotComparator
    from tg_flowmap.dast.reports import build_graph

    cfg.max_depth = 1
    cfg.navigation_mode = "graph"
    messages = [FakeMessage(1, f"Screen {i}", reply_markup=(
        inline_markup([[(f"Open step {i + 1}", f"step_{i + 1}".encode())]])
        if i < 3 else None
    )) for i in range(4)]
    nav = FakeNavigator(messages[0], {
        f"step_{i + 1}".encode(): {"kind": "edit", "msg": messages[i + 1]}
        for i in range(3)
    })
    crawler, writer = make_crawler(cfg, state, nav, tmp_path=tmp_path)
    try:
        assert asyncio.run(crawler.run()) == "done"
        graph = build_graph(state, "@fake_bot")
        meta = graph["crawl_meta"]
        assert meta["status"] == "done"
        assert meta["complete"] is False
        assert meta["depth_limited_actions"] == 1
        assert meta["limit_reason"] == "max_depth"

        comp = BotComparator(
            "@fake_bot",
            graph,
            "@other",
            {"nodes": [], "edges": [], "crawl_meta": {"status": "done", "complete": True, "frontier_remaining": 0}},
        ).build_comparison_markdown()
        assert "Неполный DAST-снимок @fake_bot" in comp
        assert "max_depth" in comp
    finally:
        writer.close()


def test_terminal_screen_at_max_depth_without_actions_remains_complete(cfg, state, tmp_path):
    from tg_flowmap.dast.reports import build_graph

    cfg.max_depth = 1
    cfg.navigation_mode = "graph"
    root = FakeMessage(1, "Root", reply_markup=inline_markup([[("Leaf", b"leaf")]]))
    leaf = FakeMessage(2, "Terminal Leaf", reply_markup=None)
    nav = FakeNavigator(root, {b"leaf": {"kind": "edit", "msg": leaf}})
    crawler, writer = make_crawler(cfg, state, nav, tmp_path=tmp_path)
    try:
        assert asyncio.run(crawler.run()) == "done"
        meta = build_graph(state, "@fake_bot")["crawl_meta"]
        assert meta["status"] == "done"
        assert meta["complete"] is True
        assert meta["depth_limited_actions"] == 0
        assert "limit_reason" not in meta
    finally:
        writer.close()
