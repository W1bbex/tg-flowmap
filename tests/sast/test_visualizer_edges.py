import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tg_flowmap.core.models import BotMap, Edge, MessageNode
from tg_flowmap.visualizer.html_builder import HtmlVisualizer


@pytest.mark.parametrize("targets", [("cb:profile",), ("cb:menu", "cb:profile"), ()])
def test_html_viewer_renders_only_real_start_edges(targets, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to run the bundled viewer")

    root = "cmd:/start"
    nodes = {key: MessageNode(id=key, title=key) for key in (root, "cb:menu", "cb:profile")}
    edges = [
        Edge(root, target, f"Open {target}", target[3:], is_back=target == "cb:menu", status="ok")
        for target in targets
    ]
    viewer = tmp_path / "map.html"
    HtmlVisualizer(BotMap(nodes=nodes, edges=edges)).render(viewer)

    result = subprocess.run(
        [node, str(Path(__file__).with_name("run_viewer.cjs")), str(viewer)],
        capture_output=True, encoding="utf-8", timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert sorted(json.loads(result.stdout)) == sorted([[root, target, f"Open {target}"] for target in targets])
