    // ==========================================
    // RIGOROUS NON-OVERLAPPING MULTI-ROOT DAG FOREST
    // ==========================================
    const SIBLING_GAP_X = 70;
    const LEVEL_GAP_Y = 160;

    const rootId = rawData.nodes["cmd:/start"] ? "cmd:/start" : (rawData.nodes["cb:menu"] ? "cb:menu" : Object.keys(rawData.nodes)[0]);
    const hubId = rawData.nodes["cb:menu"] ? "cb:menu" : rootId;

    // ==========================================
    // UTILITY / SYSTEM TARGETS DEFINITION
    // ==========================================
    const UTILITY_TARGETS = new Set();

    // Automatically detect terminal utility callback targets (no keyboard, no outgoing transitions)
    for (const [nodeId, node] of Object.entries(rawData.nodes)) {
      const hasKb = !!(node.keyboard && Array.isArray(node.keyboard.rows) && node.keyboard.rows.length > 0);
      const hasOutgoing = rawData.edges.some(e => e.from_node_id === nodeId && e.to_node_id !== nodeId);
      if (hasKb || hasOutgoing) continue;
      if (nodeId === "cb:noop") {
        UTILITY_TARGETS.add(nodeId);
        continue;
      }
      const incoming = rawData.edges.filter(e => e.to_node_id === nodeId);
      if (incoming.length >= 3) {
        const allUtility = incoming.every(e => {
          const t = (e.button_text || "").toLowerCase();
          return t.includes("отмена") || t.includes("попробовать") || t.includes("cancel") || t.includes("retry") || t.includes("закрыть") || t.includes("close") || t.includes("выйти");
        });
        if (allUtility) UTILITY_TARGETS.add(nodeId);
      }
    }

    // 1. Build Adjacency List (ignoring back buttons & utility popups)
    const forwardEdgesMap = new Map();
    for (const id of Object.keys(rawData.nodes)) {
      forwardEdgesMap.set(id, []);
    }

    for (const edge of rawData.edges) {
      if (edge.is_back && edge.from_node_id !== "cmd:/start") continue;
      if (edge.from_node_id === edge.to_node_id) continue;
      if (UTILITY_TARGETS.has(edge.to_node_id)) continue;

      const list = forwardEdgesMap.get(edge.from_node_id);
      if (list && !list.includes(edge.to_node_id) && rawData.nodes[edge.to_node_id]) {
        list.push(edge.to_node_id);
      }
    }

    function getButtonEdgeSpec(btn, keyboardType = "inline") {
      if (btn && btn.callback_data) return { kind: "callback", data: btn.callback_data };
      if (btn && btn.url) return { kind: "url", data: btn.url };
      if (btn && btn.web_app) return { kind: "web_app", data: btn.web_app };
      if (keyboardType === "reply") return { kind: "reply", data: null };
      return { kind: "other_inline", data: null };
    }

    function edgeMatchesButton(edge, btnText, callbackData, btnKind = null) {
      if (btnKind === "url") return edge.status === "url" && edge.callback_data === callbackData;
      if (btnKind === "web_app") return edge.status === "web_app" && edge.callback_data === callbackData;
      if (btnKind === "other_inline") return false;
      if (btnKind === "callback") {
        return edge.status !== "url" && edge.status !== "web_app" && edge.callback_data === callbackData;
      }
      if (btnKind !== "reply" && callbackData) {
        return edge.callback_data === callbackData;
      }
      return (
        edge.status !== "url" &&
        edge.status !== "web_app" &&
        edge.button_text === btnText &&
        (!edge.callback_data || edge.callback_data === btnText)
      );
    }

    function getChildCategory(parentId, childId) {
      const node = rawData.nodes[parentId];
      if (!node || !node.keyboard || !node.keyboard.rows) return "left";
      const kbType = node.keyboard.keyboard_type || "inline";
      const numRows = node.keyboard.rows.length;
      for (let r = 0; r < numRows; r++) {
        const row = node.keyboard.rows[r];
        for (let c = 0; c < row.length; c++) {
          const btn = row[c];
          const btnSpec = getButtonEdgeSpec(btn, kbType);
          const match = rawData.edges.some(e =>
            e.from_node_id === parentId &&
            e.to_node_id === childId &&
            edgeMatchesButton(e, btn.text, btnSpec.data, btnSpec.kind)
          );
          if (!match) continue;
          if (row.length > 2) {
            if (c === 0) return "left";
            if (c === row.length - 1) return "right";
            return "bottom";
          }
          if (row.length === 2) return c === 0 ? "left" : "right";
          return (r === numRows - 1 || r >= Math.ceil(numRows / 2)) ? "bottom" : "left";
        }
      }
      return "left";
    }

    // Sort children so "left" comes first, "bottom" comes second, "right" comes third
    const CATEGORY_ORDER = { left: 0, bottom: 1, right: 2 };
    for (const [id, kids] of forwardEdgesMap.entries()) {
      const node = rawData.nodes[id];
      if (node && node.keyboard && node.keyboard.rows && node.keyboard.rows.some(r => r.length > 1)) {
        kids.sort((a, b) => (CATEGORY_ORDER[getChildCategory(id, a)] ?? 0) - (CATEGORY_ORDER[getChildCategory(id, b)] ?? 0));
      }
    }

    // 2. Build Strict BFS Spanning Forest
    const treeChildren = new Map();
    for (const id of Object.keys(rawData.nodes)) {
      treeChildren.set(id, []);
    }

    const visitedNodes = new Set();
    const nodeToRoot = new Map();
    const forestRoots = [];

    function exploreBfsTree(startRoot) {
      if (!rawData.nodes[startRoot] || visitedNodes.has(startRoot) || UTILITY_TARGETS.has(startRoot)) return;
      visitedNodes.add(startRoot);
      forestRoots.push(startRoot);
      nodeToRoot.set(startRoot, startRoot);
      const queue = [startRoot];

      while (queue.length > 0) {
        const curr = queue.shift();
        const children = forwardEdgesMap.get(curr) || [];
        for (const childId of children) {
          if (UTILITY_TARGETS.has(childId) || visitedNodes.has(childId)) continue;
          visitedNodes.add(childId);
          nodeToRoot.set(childId, startRoot);
          treeChildren.get(curr).push(childId);
          queue.push(childId);
        }
      }
    }

    exploreBfsTree(rootId);
    if (!visitedNodes.has(hubId)) exploreBfsTree(hubId);

    // Classification helper for the 4 core types
    function getNodeType(nodeId, node) {
      if (node && node.node_type) return node.node_type;
      if (nodeId.startsWith("cmd:") || (node && node.trigger_type === "command")) return "command";
      if (UTILITY_TARGETS.has(nodeId) || (node && node.is_alert)) return "popup";
      if (node && node.keyboard && node.keyboard.rows && node.keyboard.rows.length > 0) return "message";
      return "callback";
    }

    function sumKidsWidth(kids) {
      let total = 0;
      for (let i = 0; i < kids.length; i++) {
        if (i > 0) total += SIBLING_GAP_X;
        total += computeSubtreeWidth(kids[i]);
      }
      return total;
    }

    function splitHubBranches(nodeId, children) {
      const leftKids = children.filter(c => getChildCategory(nodeId, c) === "left");
      const bottomKids = children.filter(c => getChildCategory(nodeId, c) === "bottom");
      const rightKids = children.filter(c => getChildCategory(nodeId, c) === "right");
      const leftW = sumKidsWidth(leftKids);
      const bottomW = sumKidsWidth(bottomKids);
      const rightW = sumKidsWidth(rightKids);
      const centerBlockW = Math.max(CARD_W, bottomW);
      const gapLeft = leftW > 0 ? Math.max(SIBLING_GAP_X, 80) : 0;
      const gapRight = rightW > 0 ? Math.max(SIBLING_GAP_X, 80) : 0;
      return { leftKids, bottomKids, rightKids, leftW, bottomW, rightW, centerBlockW, gapLeft, gapRight };
    }

    // 3. Exact Subtree Width on the Spanning Tree with Trifurcation Support (Left / Bottom-Center / Right)
    function computeSubtreeWidth(nodeId) {
      const children = treeChildren.get(nodeId) || [];
      if (children.length === 0) return CARD_W;
      if (nodeId === hubId) {
        const hb = splitHubBranches(nodeId, children);
        if (hb.leftKids.length > 0 || hb.rightKids.length > 0 || hb.bottomKids.length > 0) {
          return hb.leftW + hb.gapLeft + hb.centerBlockW + hb.gapRight + hb.rightW;
        }
      }
      return Math.max(CARD_W, sumKidsWidth(children));
    }

    function estimateCardHeight(nodeId) {
      const node = rawData.nodes[nodeId];
      if (!node) return 260;
      let h = 55;
      const lines = (node.text_template || "").split("\n").length;
      h += Math.max(65, Math.min(450, lines * 19 + 35));
      if (node.keyboard && node.keyboard.rows) {
        h += node.keyboard.rows.length * 44 + 16;
      }
      return Math.max(220, h);
    }

    function shiftSubtree(nodeId, dx, dy = 0) {
      if (dx === 0 && dy === 0) return;
      const pos = nodePositions.get(nodeId);
      if (pos) {
        pos.x += dx;
        pos.y += dy;
        const cardEl = typeof nodeElements !== "undefined" ? nodeElements.get(nodeId) : null;
        if (cardEl) {
          cardEl.style.left = `${pos.x}px`;
          cardEl.style.top = `${pos.y}px`;
        }
      }
      for (const kid of (treeChildren.get(nodeId) || [])) shiftSubtree(kid, dx, dy);
    }

    function placeChildrenRow(kids, startX, nextLevelY) {
      let childX = startX;
      for (const childId of kids) {
        const childW = computeSubtreeWidth(childId);
        placeTreeNode(childId, childX, nextLevelY);
        childX += childW + SIBLING_GAP_X;
      }
    }

    function placeTreeNode(nodeId, leftX, levelY) {
      const children = treeChildren.get(nodeId) || [];
      const nextLevelY = levelY + Math.max(CARD_H, estimateCardHeight(nodeId)) + LEVEL_GAP_Y;

      if (nodeId === hubId) {
        const hb = splitHubBranches(nodeId, children);
        if (hb.leftKids.length > 0 || hb.rightKids.length > 0 || hb.bottomKids.length > 0) {
          const centerBlockX = leftX + (hb.leftW > 0 ? hb.leftW + hb.gapLeft : 0);
          const myX = centerBlockX + (hb.centerBlockW - CARD_W) / 2;
          nodePositions.set(nodeId, { x: myX, y: levelY });

          placeChildrenRow(hb.leftKids, leftX, nextLevelY);
          placeChildrenRow(hb.bottomKids, centerBlockX + (hb.centerBlockW - hb.bottomW) / 2, nextLevelY);
          if (hb.bottomKids.length === 1) {
            const bPos = nodePositions.get(hb.bottomKids[0]);
            if (bPos) shiftSubtree(hb.bottomKids[0], myX - bPos.x);
          }
          placeChildrenRow(hb.rightKids, centerBlockX + hb.centerBlockW + hb.gapRight, nextLevelY);
          return;
        }
      }

      const subtreeW = computeSubtreeWidth(nodeId);
      nodePositions.set(nodeId, { x: leftX + (subtreeW - CARD_W) / 2, y: levelY });
      placeChildrenRow(children, leftX, nextLevelY);
    }

    // 4. Place Main Tree Forest
    const FOREST_GAP_X = 140;
    let cursorX = 0;
    for (let i = 0; i < forestRoots.length; i++) {
      const fRoot = forestRoots[i];
      if (i > 0) cursorX += FOREST_GAP_X;
      placeTreeNode(fRoot, cursorX, 0);
      cursorX += computeSubtreeWidth(fRoot);
    }
    const mainTreeWidth = cursorX;

    // Pass 2: Exact DOM-measured height refinement to ensure zero collisions
    function refineTreeWithDomHeights(nodeId) {
      if (!nodeId) return;
      const children = treeChildren.get(nodeId) || [];
      if (children.length === 0) return;
      const parentPos = nodePositions.get(nodeId);
      const cardEl = nodeElements.get(nodeId);
      if (parentPos && cardEl && cardEl.offsetHeight > 0) {
        const minChildY = parentPos.y + cardEl.offsetHeight + LEVEL_GAP_Y;
        let currentMinChildY = Infinity;
        for (const childId of children) {
          const cPos = nodePositions.get(childId);
          if (cPos && cPos.y < currentMinChildY) currentMinChildY = cPos.y;
        }
        if (isFinite(currentMinChildY) && currentMinChildY < minChildY) {
          const dy = minChildY - currentMinChildY;
          for (const childId of children) shiftSubtree(childId, 0, dy);
        }
      }
      for (const childId of children) refineTreeWithDomHeights(childId);
    }
