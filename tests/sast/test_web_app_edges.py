from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tg_flowmap.core.models import Button, Keyboard, MessageNode
from tg_flowmap.sast.analyzer import GraphAnalyzer
from tg_flowmap.visualizer.html_builder import HtmlVisualizer


def test_web_app_button_emits_edge_without_dead_end_or_invalid_issue():
    kb = Keyboard(
        name="main_menu",
        rows=[[
            Button(text="Open App", web_app="https://app.example.com"),
            Button(text="Profile", callback_data="profile"),
        ]],
    )
    nodes = {
        "cmd:/start": MessageNode(id="cmd:/start", title="Start", keyboard=kb),
        "cb:profile": MessageNode(id="cb:profile", title="Profile"),
    }

    bot_map = GraphAnalyzer(nodes=nodes, keyboards={"main_menu": kb}).build_map()

    web_edges = [edge for edge in bot_map.edges if edge.status == "web_app"]
    assert len(web_edges) == 1
    assert web_edges[0].from_node_id == "cmd:/start"
    assert web_edges[0].to_node_id == "web_app:https://app.example.com"
    assert web_edges[0].button_text == "Open App"
    assert web_edges[0].callback_data == "https://app.example.com"
    assert web_edges[0].is_back is False

    issue_types = {issue.issue_type for issue in bot_map.issues}
    assert "dead_end" not in issue_types
    assert "invalid_button" not in issue_types


def test_html_visualizer_renders_graph_with_web_app_edge(tmp_path: Path):
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("Node.js is required to run the bundled viewer")

    kb = Keyboard(
        name="main_menu",
        rows=[[
            Button(text="Open App", web_app="https://app.example.com"),
            Button(text="Profile", callback_data="profile"),
        ]],
    )
    nodes = {
        "cmd:/start": MessageNode(id="cmd:/start", title="Start", keyboard=kb),
        "cb:profile": MessageNode(id="cb:profile", title="Profile"),
    }
    bot_map = GraphAnalyzer(nodes=nodes, keyboards={"main_menu": kb}).build_map()

    viewer = tmp_path / "map.html"
    HtmlVisualizer(bot_map).render(viewer)

    result = subprocess.run(
        [node_bin, str(Path(__file__).with_name("run_viewer.cjs")), str(viewer)],
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    rendered_edges = json.loads(result.stdout)
    assert rendered_edges == [["cmd:/start", "cb:profile", "Profile"]]
