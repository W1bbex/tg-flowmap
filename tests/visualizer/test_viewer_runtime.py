from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tg_flowmap.core.models import BotMap, Button, Edge, Keyboard, MessageNode
from tg_flowmap.visualizer.html_builder import HtmlVisualizer

HARNESS_PATH = Path(__file__).with_name("viewer_harness.cjs")


def run_viewer_probe(
    bot_map: BotMap,
    tmp_path: Path,
    probe: str,
    *,
    card_heights: dict[str, int] | None = None,
    width: int = 1280,
    height: int = 800,
    url_hash: str = "",
):
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("Node.js is required to run visualizer runtime tests")

    html_path = tmp_path / "map.html"
    HtmlVisualizer(bot_map).render(html_path)

    cfg_path = tmp_path / "harness_cfg.json"
    cfg_path.write_text(
        json.dumps(
            {
                "probe": probe,
                "cardHeights": card_heights or {},
                "width": width,
                "height": height,
                "hash": url_hash,
            }
        ),
        encoding="utf-8",
    )

    result = subprocess.run(
        [node_bin, str(HARNESS_PATH), str(html_path), str(cfg_path)],
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 0, f"stderr: {result.stderr}\nstdout: {result.stdout}"
    return json.loads(result.stdout)


def test_independent_menu_hub_forest_root_not_marked_orphan_and_refines_heights(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(id="cmd:/start", title="Start", text_template="Welcome"),
            "cb:menu": MessageNode(
                id="cb:menu",
                title="Menu",
                text_template="Main Menu",
                keyboard=Keyboard(name="menu_kb", rows=[[Button(text="Settings", callback_data="settings")]]),
            ),
            "cb:settings": MessageNode(id="cb:settings", title="Settings", text_template="Prefs"),
            "cb:orphan": MessageNode(id="cb:orphan", title="Orphan", text_template="Detached"),
        },
        edges=[
            Edge(from_node_id="cb:menu", to_node_id="cb:settings", button_text="Settings", callback_data="settings"),
        ],
    )

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        return {
          forestRoots,
          unvisited,
          positions: Object.fromEntries(nodePositions.entries()),
          menuIsOrphan: nodeElements.get("cb:menu").classList.contains("is-orphan-card"),
          settingsIsOrphan: nodeElements.get("cb:settings").classList.contains("is-orphan-card"),
          orphanIsOrphan: nodeElements.get("cb:orphan").classList.contains("is-orphan-card"),
          menuLeft: parseFloat(nodeElements.get("cb:menu").style.left),
        };
        """,
        card_heights={"card-cb:menu": 620},
    )

    assert data["forestRoots"] == ["cmd:/start", "cb:menu"]
    assert data["unvisited"] == ["cb:orphan"]
    assert data["menuIsOrphan"] is False
    assert data["settingsIsOrphan"] is False
    assert data["orphanIsOrphan"] is True

    start_pos = data["positions"]["cmd:/start"]
    menu_pos = data["positions"]["cb:menu"]
    settings_pos = data["positions"]["cb:settings"]
    orphan_pos = data["positions"]["cb:orphan"]

    assert menu_pos["x"] >= start_pos["x"] + 320
    assert menu_pos["y"] == 0
    assert settings_pos["y"] >= menu_pos["y"] + 620 + 160
    assert orphan_pos["x"] > menu_pos["x"]


def test_center_on_start_respects_nonzero_start_y(tmp_path: Path):
    bmap = BotMap(nodes={"cmd:/start": MessageNode(id="cmd:/start", title="Start", text_template="Hi")})

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        nodePositions.set("cmd:/start", { x: 200, y: 900 });
        centerOnStart(0);
        return { panX, panY, scale, topScreenY: panY + 900 * scale };
        """,
        width=1000,
        height=800,
    )

    assert data["scale"] == pytest.approx(0.8)
    assert data["panY"] == pytest.approx(60 - 900 * 0.8)
    assert data["topScreenY"] == pytest.approx(60)


def test_fit_view_vertically_centers_negative_and_positive_y_bounds(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(id="cmd:/start", title="Start", text_template="Hi"),
            "cb:child": MessageNode(id="cb:child", title="Child", text_template="Sub"),
        },
        edges=[Edge(from_node_id="cmd:/start", to_node_id="cb:child", button_text="Go", callback_data="child")],
    )

    neg_data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        nodePositions.set("cmd:/start", { x: 0, y: -500 });
        nodePositions.set("cb:child", { x: 0, y: -50 });
        fitView(0);
        return {
          panY, scale,
          topY: panY + (-500) * scale,
          bottomY: panY + (-50 + 380) * scale
        };
        """,
        width=1280,
        height=800,
    )
    assert neg_data["topY"] >= 0
    assert neg_data["bottomY"] <= 800

    pos_data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        nodePositions.set("cmd:/start", { x: 0, y: 1200 });
        nodePositions.set("cb:child", { x: 0, y: 1800 });
        fitView(0);
        return {
          panY, scale,
          topY: panY + 1200 * scale,
          bottomY: panY + (1800 + 380) * scale
        };
        """,
        width=1280,
        height=800,
    )
    assert pos_data["topY"] >= 0
    assert pos_data["bottomY"] <= 800


def test_orphans_toggle_reapplies_active_type_filter_and_search_skips_hidden(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(id="cmd:/start", title="Start", text_template="Root", node_type="command"),
            "cb:secret": MessageNode(id="cb:secret", title="UniqueSecretTarget", text_template="Orphan", node_type="callback"),
        },
        edges=[],
    )

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        const btnOrphans = document.getElementById("btn-orphans");
        const searchInput = document.getElementById("search-input");
        const cmdChip = Array.from(document.querySelectorAll(".filter-chip")).find(c => c.dataset.type === "command");

        // Hide orphans first
        btnOrphans.dispatchEvent("click");
        const hiddenOrphanSkipped = (() => {
          searchInput.value = "UniqueSecretTarget";
          searchInput.dispatchEvent("input");
          return !nodeElements.get("cb:secret").classList.contains("highlighted");
        })();

        const visibleMatched = (() => {
          searchInput.value = "Start";
          searchInput.dispatchEvent("input");
          return nodeElements.get("cmd:/start").classList.contains("highlighted");
        })();

        // Activate command filter while orphans are hidden, then re-enable orphans
        cmdChip.dispatchEvent("click");
        btnOrphans.dispatchEvent("click");

        return {
          hiddenOrphanSkipped,
          visibleMatched,
          showOrphansAfterToggle: showOrphans,
          orphanDimmedAfterRestore: nodeElements.get("cb:secret").classList.contains("dimmed"),
          cmdHighlightedAfterRestore: nodeElements.get("cmd:/start").classList.contains("type-highlighted"),
        };
        """,
    )

    assert data["hiddenOrphanSkipped"] is True
    assert data["visibleMatched"] is True
    assert data["showOrphansAfterToggle"] is True
    assert data["orphanDimmedAfterRestore"] is True
    assert data["cmdHighlightedAfterRestore"] is True


def test_mousedown_ignores_right_click_and_card_drag_cancels_animation(tmp_path: Path):
    bmap = BotMap(nodes={"cmd:/start": MessageNode(id="cmd:/start", title="Start", text_template="Root")})

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        const startCard = nodeElements.get("cmd:/start");
        const header = startCard.querySelector(".tg-card-header");
        const beforePos = Object.assign({}, nodePositions.get("cmd:/start"));

        // Start an active fly animation
        smoothFlyTo(300, 200, 0.9, 650);
        const animBeforeRightClick = animFrameId;

        // Right click on viewport and card header must do nothing
        viewport.dispatchEvent("mousedown", { button: 2, clientX: 100, clientY: 100 });
        const panningAfterRightClick = isPanning;
        const animAfterViewportRightClick = animFrameId;

        header.dispatchEvent("mousedown", { button: 2, clientX: 100, clientY: 100 });
        window.dispatchEvent("mousemove", { clientX: 250, clientY: 250 });
        const posAfterRightDrag = Object.assign({}, nodePositions.get("cmd:/start"));
        const animAfterHeaderRightClick = animFrameId;

        // Left click on card header must cancel active animation and drag card cleanly
        header.dispatchEvent("mousedown", { button: 0, clientX: 100, clientY: 100 });
        const animAfterLeftClick = animFrameId;
        window.dispatchEvent("mousemove", { clientX: 180, clientY: 140 });
        const posAfterLeftDrag = Object.assign({}, nodePositions.get("cmd:/start"));
        window.dispatchEvent("mouseup");
        window.dispatchEvent("mousemove", { clientX: 300, clientY: 300 });
        const posAfterMouseUp = Object.assign({}, nodePositions.get("cmd:/start"));

        return {
          beforePos,
          animBeforeRightClick,
          panningAfterRightClick,
          animAfterViewportRightClick,
          posAfterRightDrag,
          animAfterHeaderRightClick,
          animAfterLeftClick,
          cancelledFrames: __cancelledFrames,
          posAfterLeftDrag,
          posAfterMouseUp,
        };
        """,
    )

    assert data["animBeforeRightClick"] is not None
    assert data["panningAfterRightClick"] is False
    assert data["animAfterViewportRightClick"] == data["animBeforeRightClick"]
    assert data["posAfterRightDrag"] == data["beforePos"]
    assert data["animAfterHeaderRightClick"] == data["animBeforeRightClick"]
    assert data["animAfterLeftClick"] is None
    assert data["animBeforeRightClick"] in data["cancelledFrames"]
    assert data["posAfterLeftDrag"]["x"] != data["beforePos"]["x"]
    assert data["posAfterMouseUp"] == data["posAfterLeftDrag"]
