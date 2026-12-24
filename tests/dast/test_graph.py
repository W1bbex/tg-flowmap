"""Тесты построения графа/дерева и генерации отчётов."""

import asyncio

from conftest import FakeMessage, FakeNavigator, inline_markup

from tg_flowmap.dast.models import CallbackResult
from tg_flowmap.dast.reports import (
    build_callbacks_json,
    build_graph,
    generate_reports,
    render_tree,
)

BOT = "@fake_bot"


def _screens_rows():
    return [
        {"screen_id": "s_menu", "depth_min": 0},
        {"screen_id": "s_cat", "depth_min": 1},
        {"screen_id": "s_item", "depth_min": 2},
    ]


def _transitions_rows():
    return [
        {"from_screen": "s_menu", "to_screen": "s_cat", "action": "Catalog",
         "action_type": "callback", "result_type": "edit"},
        {"from_screen": "s_cat", "to_screen": "s_item", "action": "Xbox",
         "action_type": "callback", "result_type": "edit"},
        # цикл назад: не должен размножать дерево
        {"from_screen": "s_item", "to_screen": "s_menu", "action": "Back",
         "action_type": "callback", "result_type": "edit"},
    ]


def test_render_tree_shape():
    tree = render_tree(_screens_rows(), _transitions_rows())
    lines = tree.splitlines()
    assert lines[0].startswith("Root 1")
    assert any("── Catalog" in line for line in lines)
    assert any("└── Back" in line and "(повтор)" in line for line in lines)
    assert any("── Xbox" in line for line in lines)


def test_render_tree_empty():
    assert render_tree([], []) == "(экранов нет)"


def test_render_tree_expands_shared_screen_once():
    screen_ids = ("home", "categories", "brands", "product", "summary")
    screens = [
        {"screen_id": screen_id, "depth_min": depth}
        for screen_id, depth in zip(screen_ids, (0, 1, 1, 2, 3), strict=True)
    ]
    transitions = [
        {"from_screen": start, "to_screen": end, "action": action, "result_type": "edit"}
        for start, end, action in [
            ("home", "categories", "Categories"),
            ("home", "brands", "Brands"),
            ("categories", "product", "Open from categories"),
            ("brands", "product", "Open from brands"),
            ("product", "summary", "Show summary"),
        ]
    ]

    tree = render_tree(screens, transitions)

    assert tree.count("Show summary") == 1
    assert "Open from categories" in tree
    assert "Open from brands (повтор) → product" in tree


def _run_happy_scan(cfg, state, tmp_path):
    from conftest import make_crawler as mk

    def menu_msg():
        return FakeMessage(1, "Main menu",
                           reply_markup=inline_markup([[("Catalog", b"cat"),
                                                        ("Profile", b"prof")]]))

    def catalog_msg():
        return FakeMessage(1, "Catalog",
                           reply_markup=inline_markup([
                               [("Back", b"back")],
                               [("Info", b"info"), ("Item $100", b"item100")]]))

    def profile_msg():
        return FakeMessage(1, "Profile", reply_markup=inline_markup(
            [[("Back", b"back2")]]))

    def card_msg():
        return FakeMessage(1, "Card $100", reply_markup=inline_markup(
            [[("Back", b"cardback")]]))

    transitions = {
        b"cat": {"kind": "edit", "msg": catalog_msg()},
        b"prof": {"kind": "edit", "msg": profile_msg()},
        b"back": {"kind": "edit", "msg": menu_msg()},
        b"back2": {"kind": "edit", "msg": menu_msg()},
        b"info": {"kind": "answer_only", "msg": None,
                  "callback": CallbackResult(message="FYI", alert=False)},
        b"item100": {"kind": "edit", "msg": card_msg()},
        b"cardback": {"kind": "edit", "msg": catalog_msg()},
    }
    nav = FakeNavigator(menu_msg(), transitions)
    crawler, _ = mk(cfg, state, nav, BOT, tmp_path)
    asyncio.run(crawler.run())
    return nav


def test_build_graph_nodes_and_edges(cfg, state, tmp_path):
    _run_happy_scan(cfg, state, tmp_path)
    g = build_graph(state, BOT)
    assert len(g["nodes"]) == len(state.screens_all(BOT))
    ids = {n["id"] for n in g["nodes"]}
    for e in g["edges"]:
        assert e["from"] in ids
        assert e["action"] and e["action_type"] and e["result_type"]
    # у узлов есть кнопки с callback_data/hex и текст
    node_with_buttons = [n for n in g["nodes"] if n["buttons"]]
    assert node_with_buttons
    b = node_with_buttons[0]["buttons"][0]
    assert {"row", "col", "label", "button_type", "callback_hex"} <= set(b)


def test_callbacks_json_links_answer(cfg, state, tmp_path):
    _run_happy_scan(cfg, state, tmp_path)
    rows = build_callbacks_json(state, BOT)
    info = [r for r in rows if r["button"] == "Info"]
    assert info, "callback Info должен быть в callbacks.json"
    assert info[0]["answer"] == "FYI"
    assert info[0]["result"] == "answer_only"
    assert info[0]["next_screen"] is None
    assert info[0]["callback_data_hex"] == b"info".hex()


def test_generate_reports_files(cfg, state, tmp_path):
    _run_happy_scan(cfg, state, tmp_path)
    paths = generate_reports(cfg, state, BOT)
    bot_dir = paths["report"].parent
    for name in ("graph.json", "report.md", "messages.json", "callbacks.json",
                 "premium_emojis.json", "timeline.json", "errors.log"):
        assert (bot_dir / name).exists(), f"{name} не создан"
    preview_dir = bot_dir / "screenshots_or_previews"
    assert preview_dir.exists() and list(preview_dir.glob("*.html"))
    report = (bot_dir / "report.md").read_text(encoding="utf-8")
    assert "Карта экранов" in report
    assert "├──" in report or "└──" in report
    assert "Полный путь" in report
    # comparison.md по всем ботам
    from tg_flowmap.dast.comparison import generate_comparison
    comp = generate_comparison(cfg, state, [BOT])
    assert comp.exists()
    assert "Сравнение" in comp.read_text(encoding="utf-8")


def test_navigation_graph_persists_unstable_edges_to_sqlite(tmp_path) -> None:
    from tg_flowmap.dast.navigation_graph import NavigationGraph
    from tg_flowmap.dast.state import State

    db_file = tmp_path / "state.db"
    state = State(db_file)
    try:
        graph = NavigationGraph(state=state, bot="test_bot")

        graph.record_transition("scr_a", "act_1", "scr_b", "edit", success=True)
        graph.record_transition("scr_a", "act_1", "scr_c", "edit", success=True)

        edges_in_db = state.graph_edges_all("test_bot")
        assert len(edges_in_db) == 2
        for e in edges_in_db:
            assert e["is_stable"] == 0
            assert e["confidence"] <= 0.5
    finally:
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


def test_route_planner_filters_stale_routes_and_picks_shortest(tmp_path):
    from tg_flowmap.dast.navigation_graph import NavigationGraph
    from tg_flowmap.dast.route_planner import RoutePlanner
    from tg_flowmap.dast.state import State

    state = State(tmp_path / "planner_routes.db")
    try:
        state.register_bot("@bulk", 10)
        state.upsert_route("@bulk", "r_stale", "rfp1", None, "s1", [{"screen_id": "s1", "action": "stale"}], 1)
        state.mark_route_stale("@bulk", "r_stale")
        state.upsert_route("@bulk", "r_short", "rfp2", None, "s1", [{"screen_id": "s1", "action": "short"}], 1)
        state.upsert_route("@bulk", "r_deep", "rfp3", None, "s1", [{"screen_id": "s1", "action": "s1"}, {"screen_id": "s1", "action": "s1"}], 2)
        planner = RoutePlanner("@bulk", NavigationGraph("@bulk", state), frontier_strategy="bfs")
        plan = planner.plan_next_step(
            current_screen_id=None,
            unexplored_actions_by_screen={"s1": [{"action_id": "act_x"}]},
            known_routes=state.routes_all("@bulk"),
        )
        assert plan.plan_type == "recovery_start"
        assert plan.recovery_route_id == "r_short"
        assert len(plan.recovery_path_steps) == 1
    finally:
        state.close()


def test_failed_edge_preserves_zero_values_after_reload():
    from tg_flowmap.dast.navigation_graph import NavigationGraph
    from tg_flowmap.dast.state import State

    state = State(":memory:")
    try:
        graph = NavigationGraph("@assessment", state)
        edge = graph.record_transition("source", "action", "target", success=False)
        before = (edge.confidence, edge.success_count)
        reloaded = NavigationGraph("@assessment", state).edges[("source", "action", "target")]
        assert (reloaded.confidence, reloaded.success_count) == before
    finally:
        state.close()


def test_navigation_graph_clamps_out_of_range_confidence_on_load():
    from tg_flowmap.dast.navigation_graph import NavigationGraph
    from tg_flowmap.dast.state import State

    state = State(":memory:")
    try:
        state.register_bot("@clamp_bot")
        state.upsert_screen("@clamp_bot", "s1", "fp1", 0, "A")
        state.upsert_screen("@clamp_bot", "s2", "fp2", 1, "B")
        state.upsert_graph_edge(
            "@clamp_bot",
            {
                "source_screen_id": "s1",
                "action_id": "a1",
                "destination_screen_id": "s2",
                "confidence": 99.0,
                "is_stable": 1,
            },
        )
        reloaded = NavigationGraph("@clamp_bot", state).edges[("s1", "a1", "s2")]
        assert reloaded.confidence == 1.0
    finally:
        state.close()


def test_dijkstra_tie_breaker_equal_costs():
    """Ensures Dijkstra doesn't crash with TypeError when alternative paths have equal cost."""
    from tg_flowmap.dast.navigation_graph import EdgeInfo, NavigationGraph

    graph = NavigationGraph("@test_bot")
    graph.add_node("start")
    graph.add_node("mid1")
    graph.add_node("mid2")
    graph.add_node("target")

    edge1 = EdgeInfo("start", "act_mid1", "mid1", confidence=1.0)
    edge2 = EdgeInfo("mid1", "act_target1", "target", confidence=1.0)
    edge3 = EdgeInfo("start", "act_mid2", "mid2", confidence=1.0)
    edge4 = EdgeInfo("mid2", "act_target2", "target", confidence=1.0)

    graph.outgoing["start"] = [edge1, edge3]
    graph.outgoing["mid1"] = [edge2]
    graph.outgoing["mid2"] = [edge4]

    path = graph.find_shortest_path("start", "target")
    assert path is not None
    assert len(path) == 2

    nearest = graph.find_nearest_screen_with_targets("start", {"target"})
    assert nearest is not None
    assert nearest[0] == "target"


def test_dijkstra_reconstructs_optimal_route_via_predecessors():
    """Reconstructs lowest-cost multi-hop path instead of first/shortest unstable hop."""
    from tg_flowmap.dast.navigation_graph import EdgeInfo, NavigationGraph

    graph = NavigationGraph("@test_bot")
    for node in ("start", "m1", "m2", "goal", "isolated"):
        graph.add_node(node)

    # Direct unstable/low-confidence hop costs 1 + (1-0.3)*2 + 2 = 4.4
    unstable = EdgeInfo("start", "risky", "goal", confidence=0.3, is_stable=False)
    # Stable 3-hop path costs 3.0
    e1 = EdgeInfo("start", "a1", "m1", confidence=1.0, is_stable=True)
    e2 = EdgeInfo("m1", "a2", "m2", confidence=1.0, is_stable=True)
    e3 = EdgeInfo("m2", "a3", "goal", confidence=1.0, is_stable=True)
    # Cycle edge back to start must not loop or corrupt predecessors
    back = EdgeInfo("m1", "back", "start", confidence=1.0, is_stable=True)

    graph.outgoing["start"] = [unstable, e1]
    graph.outgoing["m1"] = [e2, back]
    graph.outgoing["m2"] = [e3]

    path = graph.find_shortest_path("start", "goal")
    assert path is not None
    assert [e.action_id for e in path] == ["a1", "a2", "a3"]
    assert graph.find_shortest_path("start", "isolated") is None
    assert graph.find_shortest_path("start", "start") == []
    assert graph.find_nearest_screen_with_targets("unknown", {"goal"}) is None
