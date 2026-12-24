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
        timeout=30,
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


def test_duplicate_button_text_disambiguates_by_callback_data(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(
                id="cmd:/start",
                title="Start",
                text_template="Choose",
                keyboard=Keyboard(
                    name="main",
                    rows=[
                        [
                            Button(text="Открыть", callback_data="open_a"),
                            Button(text="Открыть", callback_data="open_b"),
                            Button(text="Открыть", callback_data="open_dead"),
                        ],
                        [
                            Button(text="Назад", callback_data="back_a"),
                            Button(text="Назад", callback_data="back_b"),
                        ],
                    ],
                ),
            ),
            "cb:a": MessageNode(id="cb:a", title="Target A"),
            "cb:b": MessageNode(id="cb:b", title="Target B"),
            "cb:noop": MessageNode(id="cb:noop", title="Cancel"),
            "cb:ret_b": MessageNode(id="cb:ret_b", title="Return B"),
        },
        edges=[
            Edge(from_node_id="cmd:/start", to_node_id="cb:a", button_text="Открыть", callback_data="open_a"),
            Edge(from_node_id="cmd:/start", to_node_id="cb:b", button_text="Открыть", callback_data="open_b"),
            Edge(from_node_id="cmd:/start", to_node_id="cb:a", button_text="Открыть", callback_data="open_dead", status="dead_end"),
            Edge(from_node_id="cmd:/start", to_node_id="cb:noop", button_text="Назад", callback_data="back_a", is_back=True),
            Edge(from_node_id="cmd:/start", to_node_id="cb:ret_b", button_text="Назад", callback_data="back_b", is_back=True),
        ],
    )
    # Use a back_a target not in UTILITY_TARGETS and hidden at start (is_back=True, showBackEdges=false)
    bmap.edges[2].to_node_id = ""
    bmap.edges[3].to_node_id = "cb:a"
    bmap.edges[3].is_back = True

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        renderConnectors();
        const card = nodeElements.get("cmd:/start");
        const buttons = card.querySelectorAll(".tg-btn");
        const btnA = buttons.find(b => b.dataset.callbackData === "open_a");
        const btnB = buttons.find(b => b.dataset.callbackData === "open_b");
        const btnDead = buttons.find(b => b.dataset.callbackData === "open_dead");
        const btnBackB = buttons.find(b => b.dataset.callbackData === "back_b");

        // Click on open_dead must NOT navigate to cb:a
        btnDead.dispatchEvent("click");
        const deadClickedAHighlighted = nodeElements.get("cb:a").classList.contains("highlighted");

        // Click on open_b must navigate to cb:b
        btnB.dispatchEvent("click");
        const bHighlightedOnClick = nodeElements.get("cb:b").classList.contains("highlighted");
        const aHighlightedOnBClick = nodeElements.get("cb:a").classList.contains("highlighted");
        resetEdgeHighlights();

        // Hover on open_b highlights open_b path and dims open_a path
        btnB.dispatchEvent("mouseenter");
        const pathA = renderedEdgePaths.find(p => p.dataset.callbackData === "open_a");
        const pathB = renderedEdgePaths.find(p => p.dataset.callbackData === "open_b");
        const pathBHighlighted = pathB.classList.contains("highlighted");
        const pathADimmed = pathA.classList.contains("dimmed");
        const pathAHighlighted = pathA.classList.contains("highlighted");
        btnB.dispatchEvent("mouseleave");

        // Hover on hidden back_b (cb:ret_b is placed above cmd:/start if at same/lower y? Wait: ensure back edge triggers tempReturnPath)
        nodePositions.set("cb:ret_b", { x: 200, y: -200 });
        btnBackB.dispatchEvent("mouseenter");
        const tempTargetHighlighted = nodeElements.get("cb:ret_b").classList.contains("highlighted");
        const wrongBackHighlighted = nodeElements.get("cb:a").classList.contains("highlighted");
        const hasTempArrow = Boolean(tempReturnPath);

        return {
          catA: getChildCategory("cmd:/start", "cb:a"),
          catB: getChildCategory("cmd:/start", "cb:b"),
          deadIsMarked: btnDead.classList.contains("dead-end-btn"),
          deadClickedAHighlighted,
          bHighlightedOnClick,
          aHighlightedOnBClick,
          pathBHighlighted,
          pathADimmed,
          pathAHighlighted,
          tempTargetHighlighted,
          wrongBackHighlighted,
          hasTempArrow,
        };
        """,
    )

    assert data["catA"] == "left"
    assert data["catB"] == "bottom"
    assert data["deadIsMarked"] is True
    assert data["deadClickedAHighlighted"] is False
    assert data["bHighlightedOnClick"] is True
    assert data["aHighlightedOnBClick"] is False
    assert data["pathBHighlighted"] is True
    assert data["pathADimmed"] is True
    assert data["pathAHighlighted"] is False
    assert data["hasTempArrow"] is True
    assert data["tempTargetHighlighted"] is True
    assert data["wrongBackHighlighted"] is False


def test_reply_button_without_callback_data_matches_by_text(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(
                id="cmd:/start",
                title="Start",
                keyboard=Keyboard(
                    name="reply_kb",
                    keyboard_type="reply",
                    rows=[[Button(text="Профиль", callback_data=None)]],
                ),
            ),
            "txt:Профиль": MessageNode(id="txt:Профиль", title="Profile"),
        },
        edges=[
            Edge(from_node_id="cmd:/start", to_node_id="txt:Профиль", button_text="Профиль", callback_data="Профиль"),
        ],
    )

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        renderConnectors();
        const btn = nodeElements.get("cmd:/start").querySelector(".tg-btn");
        btn.dispatchEvent("mouseenter");
        const path = renderedEdgePaths.find(p => p.dataset.to === "txt:Профиль");
        const pathHighlighted = Boolean(path && path.classList.contains("highlighted"));
        btn.dispatchEvent("mouseleave");
        btn.dispatchEvent("click");
        const targetHighlighted = nodeElements.get("txt:Профиль").classList.contains("highlighted");
        return { pathHighlighted, targetHighlighted };
        """,
    )

    assert data["pathHighlighted"] is True
    assert data["targetHighlighted"] is True


def test_viewer_css_defines_dimmed_edge_and_wrapping_header(tmp_path: Path):
    bmap = BotMap(nodes={"cmd:/start": MessageNode(id="cmd:/start", title="Start")})
    html_path = tmp_path / "map.html"
    HtmlVisualizer(bmap).render(html_path)
    html = html_path.read_text(encoding="utf-8")

    style_block = html.split("<style>", 1)[1].split("</style>", 1)[0]
    base_css = style_block.split("@media", 1)[0]

    assert ".flow-edge.dimmed" in style_block
    assert "opacity:" in style_block.split(".flow-edge.dimmed", 1)[1].split("}", 1)[0]
    header_rule = base_css.split("header {", 1)[1].split("}", 1)[0]
    assert "flex-wrap: wrap" in header_rule
    assert "min-height: 48px" in header_rule


def test_html_visualizer_escapes_html_script_breakout(tmp_path: Path):
    node = MessageNode(id="cmd:/start", title="<!-- <script>alert(1)</script> & test")
    bmap = BotMap(nodes={"cmd:/start": node})
    out = tmp_path / "map.html"
    HtmlVisualizer(bmap).render(out)
    html_text = out.read_text(encoding="utf-8")
    assert "\\u003cscript\\u003e" in html_text
    assert "\\u0026" in html_text


def test_html_script_tag_escaping(tmp_path: Path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    nodes = {
        "cb:test": MessageNode(
            id="cb:test",
            title="XSS Test </script><script>alert(1)</script>",
            text_template="Dangerous content: </script><!-- test -->",
        )
    }
    bot_map = GraphAnalyzer(nodes, {}).build_map()
    out_html = tmp_path / "script_escape.html"
    HtmlVisualizer(bot_map).render(out_html)
    content = out_html.read_text(encoding="utf-8")
    assert "\\u003c/script\\u003e" in content
    assert "Dangerous content: </script>" not in content


def test_xss_payload_escaped_in_html_output(tmp_path: Path):
    nodes = {
        "cmd:/xss": MessageNode(
            id="cmd:/xss",
            title="<script>alert(1)</script>",
            text_template='<img src=x onerror=alert("XSS")> <a href="javascript:alert(2)">bad</a> <a href="https://example.com">ok</a>',
        )
    }
    bot_map = BotMap(nodes=nodes, edges=[], issues=[], stats={})
    p = tmp_path / "map.html"
    HtmlVisualizer(bot_map).render(p)
    content = p.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in content
    assert '<img src=x onerror=alert("XSS")>' not in content

    node_bin = shutil.which("node")
    if node_bin is None:
        import os

        if os.environ.get("REQUIRE_NODE") == "1":
            raise AssertionError("Node.js is required when REQUIRE_NODE=1")
        pytest.skip("Node.js is required for visualizer XSS probe")
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(
        json.dumps({"probe": 'return { bodyHtml: nodeElements.get("cmd:/xss").innerHTML };'}),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node_bin, str(HARNESS_PATH), str(p), str(cfg_file)],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    body_html = json.loads(proc.stdout)["bodyHtml"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body_html
    assert "&lt;img src=x onerror=alert(&quot;XSS&quot;)&gt;" in body_html
    assert 'href="javascript:' not in body_html
    assert '<a href="https://example.com" target="_blank" rel="noopener noreferrer">ok</a>' in body_html


def test_buttons_only_use_explicit_style_and_real_custom_emojis(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(
                id="cmd:/start",
                title="Start",
                keyboard=Keyboard(
                    name="main_kb",
                    rows=[
                        [
                            Button(text="Питание", callback_data="pwr"),
                            Button(text="Скриншот", callback_data="shot"),
                            Button(text="Param", callback_data="prm"),
                            Button(text="Telegram", callback_data="tg", icon_custom_emoji_id="power"),
                        ],
                        [
                            Button(
                                text="Подтвердить",
                                callback_data="ok",
                                style="primary",
                                icon_custom_emoji_id="5368324170671202286",
                            ),
                        ],
                    ],
                ),
            ),
        },
        custom_emojis={"5368324170671202286": "data:image/png;base64,AA=="},
    )

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        const card = nodeElements.get("cmd:/start");
        const q = (txt) => card.querySelector(`[data-btn-text="${txt}"]`);
        const pwr = q("Питание");
        const shot = q("Скриншот");
        const param = q("Param");
        const tg = q("Telegram");
        const ok = q("Подтвердить");
        return {
          pwrClass: pwr.className,
          shotClass: shot.className,
          paramHtml: param.innerHTML,
          tgHtml: tg.innerHTML,
          okClass: ok.className,
          okHtml: ok.innerHTML,
        };
        """,
    )

    assert data["pwrClass"] == "tg-btn"
    assert data["shotClass"] == "tg-btn"
    assert data["paramHtml"] == "<span>Param</span>"
    assert data["tgHtml"] == "<span>Telegram</span>"
    assert "style-primary" in data["okClass"]
    assert '<img class="tg-premium-emoji" src="data:image/png;base64,AA=="' in data["okHtml"]


def test_utility_targets_do_not_hardcode_domain_callbacks(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(
                id="cmd:/start",
                title="Start",
                keyboard=Keyboard(
                    name="menu_kb",
                    rows=[
                        [Button(text="Retry unlock", callback_data="flow_unlock_retry")],
                        [Button(text="Close ws", callback_data="flow_workspace_cancel")],
                        [Button(text="Noop", callback_data="noop")],
                        [Button(text="S1", callback_data="s1")],
                        [Button(text="S2", callback_data="s2")],
                        [Button(text="S3", callback_data="s3")],
                    ],
                ),
            ),
            "cb:flow_unlock_retry": MessageNode(id="cb:flow_unlock_retry", title="Retry", node_type=""),
            "cb:flow_workspace_cancel": MessageNode(id="cb:flow_workspace_cancel", title="CancelWS", node_type=""),
            "cb:noop": MessageNode(id="cb:noop", title="Noop", node_type=""),
            "cb:s1": MessageNode(id="cb:s1", title="S1"),
            "cb:s2": MessageNode(id="cb:s2", title="S2"),
            "cb:s3": MessageNode(id="cb:s3", title="S3"),
            "cb:shared_cancel": MessageNode(id="cb:shared_cancel", title="SharedCancel", node_type=""),
        },
        edges=[
            Edge(from_node_id="cmd:/start", to_node_id="cb:flow_unlock_retry", button_text="Retry unlock", callback_data="flow_unlock_retry"),
            Edge(from_node_id="cmd:/start", to_node_id="cb:flow_workspace_cancel", button_text="Close ws", callback_data="flow_workspace_cancel"),
            Edge(from_node_id="cmd:/start", to_node_id="cb:noop", button_text="Noop", callback_data="noop"),
            Edge(from_node_id="cb:s1", to_node_id="cb:shared_cancel", button_text="Отмена", callback_data="shared_cancel"),
            Edge(from_node_id="cb:s2", to_node_id="cb:shared_cancel", button_text="Cancel", callback_data="shared_cancel"),
            Edge(from_node_id="cb:s3", to_node_id="cb:shared_cancel", button_text="Закрыть", callback_data="shared_cancel"),
        ],
    )

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        return {
          unlockType: nodeElements.get("cb:flow_unlock_retry").dataset.nodeType,
          wsType: nodeElements.get("cb:flow_workspace_cancel").dataset.nodeType,
          noopType: nodeElements.get("cb:noop").dataset.nodeType,
          sharedCancelType: nodeElements.get("cb:shared_cancel").dataset.nodeType,
        };
        """,
    )

    assert data["unlockType"] != "popup"
    assert data["wsType"] != "popup"
    assert data["noopType"] == "popup"
    assert data["sharedCancelType"] == "popup"


def test_url_button_does_not_inherit_same_label_callback_edge(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(
                id="cmd:/start",
                title="Start",
                keyboard=Keyboard(
                    name="main_kb",
                    rows=[
                        [
                            Button(text="Открыть", url="https://example.com/site"),
                            Button(text="Открыть", callback_data="missing_cb"),
                        ],
                        [
                            Button(text="Подробнее", url="https://example.com/info"),
                            Button(text="Подробнее", callback_data="cb_info"),
                        ],
                    ],
                ),
            ),
            "cb:cb_info": MessageNode(id="cb:cb_info", title="Info", text_template="Details"),
        },
        edges=[
            Edge(
                from_node_id="cmd:/start",
                to_node_id="url:https://example.com/site",
                button_text="Открыть",
                callback_data="https://example.com/site",
                status="url",
            ),
            Edge(
                from_node_id="cmd:/start",
                to_node_id="unresolved:missing_cb",
                button_text="Открыть",
                callback_data="missing_cb",
                status="dead_end",
            ),
            Edge(
                from_node_id="cmd:/start",
                to_node_id="url:https://example.com/info",
                button_text="Подробнее",
                callback_data="https://example.com/info",
                status="url",
            ),
            Edge(
                from_node_id="cmd:/start",
                to_node_id="cb:cb_info",
                button_text="Подробнее",
                callback_data="cb_info",
                status="ok",
            ),
        ],
    )

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        renderConnectors();
        const startCard = nodeElements.get("cmd:/start");
        const buttons = Array.from(startCard.querySelectorAll(".tg-btn"));
        const urlDeadBtn = buttons[0];
        const cbDeadBtn = buttons[1];
        const urlLiveBtn = buttons[2];
        const cbLiveBtn = buttons[3];

        urlLiveBtn.dispatchEvent("click");
        const focusedAfterUrlClick = nodeElements.get("cb:cb_info").classList.contains("highlighted");

        cbLiveBtn.dispatchEvent("click");
        const focusedAfterCbClick = nodeElements.get("cb:cb_info").classList.contains("highlighted");

        return {
          urlHasDeadClass: urlDeadBtn.classList.contains("dead-end-btn"),
          cbHasDeadClass: cbDeadBtn.classList.contains("dead-end-btn"),
          focusedAfterUrlClick,
          focusedAfterCbClick,
        };
        """,
    )

    assert data["urlHasDeadClass"] is False
    assert data["cbHasDeadClass"] is True
    assert data["focusedAfterUrlClick"] is False
    assert data["focusedAfterCbClick"] is True


def test_search_input_matches_visible_command_alias(tmp_path: Path):
    bmap = BotMap(
        nodes={
            "cmd:/start": MessageNode(id="cmd:/start", title="Start"),
            "cb:settings_menu": MessageNode(
                id="cb:settings_menu",
                title="Настройки",
                aliases=["/prefs"],
                text_template="Экран настроек",
            ),
        },
        edges=[],
    )

    data = run_viewer_probe(
        bmap,
        tmp_path,
        """
        const searchInput = document.getElementById("search-input");
        searchInput.value = "/prefs";
        searchInput.dispatchEvent("input");
        return {
          aliasHighlighted: nodeElements.get("cb:settings_menu").classList.contains("highlighted"),
        };
        """,
    )

    assert data["aliasHighlighted"] is True


def test_reply_hover_and_click_ignore_partial_button_label(tmp_path):
    keyboard = Keyboard(name="menu", keyboard_type="reply", rows=[[Button(text="Back"), Button(text="Back to list")]])
    bot_map = BotMap(
        nodes={
            "cmd:/start": MessageNode(id="cmd:/start", title="Start"),
            "cb:profile": MessageNode(id="cb:profile", title="Profile", keyboard=keyboard),
        },
        edges=[Edge("cb:profile", "cmd:/start", "Back", "Back", is_back=True)],
    )
    result = run_viewer_probe(bot_map, tmp_path, """
        const valid = document.getElementById("btn-cb:profile-0-0");
        const invalid = document.getElementById("btn-cb:profile-0-1");
        valid.dispatchEvent("mouseenter");
        const validArrow = Boolean(tempReturnPath);
        valid.dispatchEvent("mouseleave");
        invalid.dispatchEvent("mouseenter");
        const invalidArrow = Boolean(tempReturnPath);
        invalid.dispatchEvent("click");
        return {validArrow, invalidArrow, targetHighlighted: nodeElements.get("cmd:/start").classList.contains("highlighted")};
    """)
    assert result == {"validArrow": True, "invalidArrow": False, "targetHighlighted": False}


def test_secondary_command_descendants_stay_visible_after_hiding_orphans(tmp_path):
    nodes = {
        node: MessageNode(id=node, title=label)
        for node, label in (("cmd:/start", "Start"), ("cmd:/help", "Help"), ("txt:FAQ", "FAQ"), ("txt:orphan", "Orphan"))
    }
    bot_map = BotMap(nodes=nodes, edges=[Edge("cmd:/help", "txt:FAQ", "FAQ", "FAQ")])
    result = run_viewer_probe(bot_map, tmp_path, """
        document.getElementById("btn-orphans").dispatchEvent("click");
        return {faqHidden: isCardHidden("txt:FAQ"), orphanHidden: isCardHidden("txt:orphan")};
    """)
    assert result == {"faqHidden": False, "orphanHidden": True}


def test_search_prefers_exact_command_alias_to_earlier_partial_match(tmp_path):
    bot_map = BotMap(
        nodes={
            "cmd:/start": MessageNode(id="cmd:/start", title="Start"),
            "cmd:/prefs_extra": MessageNode(id="cmd:/prefs_extra", title="Extra"),
            "cb:settings": MessageNode(id="cb:settings", title="Settings", aliases=["/prefs"]),
        },
        edges=[],
    )
    result = run_viewer_probe(bot_map, tmp_path, """
        const search = document.getElementById("search-input");
        search.value = "/prefs";
        search.dispatchEvent("input");
        return {
          exact: nodeElements.get("cb:settings").classList.contains("highlighted"),
          partial: nodeElements.get("cmd:/prefs_extra").classList.contains("highlighted")
        };
    """)
    assert result == {"exact": True, "partial": False}


def test_same_depth_edges_visible_and_real_screens_not_hidden_as_utility(tmp_path):
    bot_map = BotMap(
        nodes={
            "cmd:/start": MessageNode(
                id="cmd:/start",
                title="Start",
                keyboard=Keyboard(
                    name="start_kb",
                    rows=[
                        [Button(text="A", callback_data="a"), Button(text="B", callback_data="b")],
                        [Button(text="C", callback_data="c")],
                    ],
                ),
            ),
            "cb:a": MessageNode(
                id="cb:a",
                title="A",
                keyboard=Keyboard(name="ka", rows=[[Button(text="Закрыть", callback_data="target_hub")]]),
            ),
            "cb:b": MessageNode(
                id="cb:b",
                title="B",
                keyboard=Keyboard(name="kb", rows=[[Button(text="Отмена", callback_data="target_hub")]]),
            ),
            "cb:c": MessageNode(
                id="cb:c",
                title="C",
                keyboard=Keyboard(
                    name="kc",
                    rows=[
                        [Button(text="Выйти", callback_data="target_hub")],
                        [Button(text="To A", callback_data="a")],
                    ],
                ),
            ),
            "cb:target_hub": MessageNode(
                id="cb:target_hub",
                title="TargetHub",
                keyboard=Keyboard(name="hub_kb", rows=[[Button(text="Next", callback_data="a")]]),
            ),
        },
        edges=[
            Edge("cmd:/start", "cb:a", "A", "a"),
            Edge("cmd:/start", "cb:b", "B", "b"),
            Edge("cmd:/start", "cb:c", "C", "c"),
            Edge("cb:c", "cb:a", "To A", "a"),
            Edge("cb:a", "cb:target_hub", "Закрыть", "target_hub"),
            Edge("cb:b", "cb:target_hub", "Отмена", "target_hub"),
            Edge("cb:c", "cb:target_hub", "Выйти", "target_hub"),
            Edge("cb:target_hub", "cb:a", "Next", "a"),
        ],
    )
    result = run_viewer_probe(bot_map, tmp_path, """
        renderConnectors();
        const aPos = nodePositions.get("cb:a");
        const cPos = nodePositions.get("cb:c");
        const cToA = renderedEdgePaths.find(p => p.dataset.from === "cb:c" && p.dataset.to === "cb:a");
        return {
          sameY: aPos.y === cPos.y,
          cToAVisible: Boolean(cToA),
          hubIsUtility: UTILITY_TARGETS.has("cb:target_hub"),
          hubType: nodeElements.get("cb:target_hub").dataset.nodeType,
        };
    """)
    assert result["sameY"] is True
    assert result["cToAVisible"] is True
    assert result["hubIsUtility"] is False
    assert result["hubType"] != "popup"


def test_visualizer_incomplete_coverage_reply_dead_end_noop_drag_and_wheel_scroll(tmp_path):
    from tg_flowmap.sast.analyzer import GraphAnalyzer

    start_kb = Keyboard(
        name="start_kb",
        rows=[
            [Button(text="MissingReply", callback_data=None)],
        ],
        keyboard_type="reply",
    )
    inline_start_kb = Keyboard(
        name="inline_start",
        rows=[
            [Button(text="ToChild", callback_data="child"), Button(text="OpenNoop", callback_data="noop")],
        ],
    )
    child_kb = Keyboard(name="child_kb", rows=[[Button(text="Back", callback_data="start")]])
    noop_kb = Keyboard(name="noop_kb", rows=[[Button(text="Continue", callback_data="child")]])
    nodes = {
        "cmd:/start": MessageNode(id="cmd:/start", title="Start", keyboard=inline_start_kb),
        "cb:child": MessageNode(id="cb:child", title="Child", keyboard=child_kb),
        "cb:noop": MessageNode(id="cb:noop", title="NoopScreen", keyboard=noop_kb),
        "cb:reply_host": MessageNode(id="cb:reply_host", title="ReplyHost", keyboard=start_kb),
    }
    bmap = GraphAnalyzer(nodes, {}, unparsed_registrations=[(tmp_path / "b.py", 10, "unknown.register")]).build_map()
    html_file = tmp_path / "cov.html"
    HtmlVisualizer(bmap).render(html_file)
    html_text = html_file.read_text(encoding="utf-8")
    assert "coverage-notice" in html_text
    assert "Карта неполная" in html_text

    assert bmap.nodes["cb:reply_host"].keyboard.all_buttons()[0].dead_end is True
    result = run_viewer_probe(bmap, tmp_path, """
        renderConnectors();
        const noopUtility = UTILITY_TARGETS.has("cb:noop");
        const noopEdgeBefore = Boolean(renderedEdgePaths.find(p => p.dataset.from === "cmd:/start" && p.dataset.to === "cb:noop"));

        // Simulate dragging cb:child above cmd:/start in Y
        const startPos = nodePositions.get("cmd:/start");
        nodePositions.set("cb:child", { x: startPos.x + 120, y: startPos.y - 20 });
        renderConnectors();
        const forwardAfterDrag = Boolean(renderedEdgePaths.find(p => p.dataset.from === "cmd:/start" && p.dataset.to === "cb:child"));

        const replyCard = nodeElements.get("cb:reply_host");
        const replyDeadBtn = replyCard ? replyCard.querySelector(".tg-btn") : null;
        const deadClass = Boolean(replyDeadBtn && replyDeadBtn.classList.contains("dead-end-btn"));

        // Wheel inside scrollable card body must NOT preventDefault()
        const bodyEl = document.querySelector(".tg-card-body");
        Object.defineProperty(bodyEl, "scrollHeight", { value: 500, configurable: true });
        Object.defineProperty(bodyEl, "clientHeight", { value: 200, configurable: true });
        Object.defineProperty(bodyEl, "scrollTop", { value: 0, writable: true, configurable: true });
        let preventedOnScrollable = false;
        viewport.dispatchEvent("wheel", {
          target: bodyEl,
          deltaY: 40,
          preventDefault() { preventedOnScrollable = true; }
        });

        return {
          noopUtility,
          noopEdgeBefore,
          forwardAfterDrag,
          deadClass,
          wheelPreventedOnScrollable: preventedOnScrollable
        };
    """)
    assert result["noopUtility"] is False
    assert result["noopEdgeBefore"] is True
    assert result["forwardAfterDrag"] is True
    assert result["deadClass"] is True
    assert result["wheelPreventedOnScrollable"] is False
