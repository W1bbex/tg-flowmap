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
      if (btnKind === "url") {
        return edge.status === "url" && edge.callback_data === callbackData;
      }
      if (btnKind === "web_app") {
        return edge.status === "web_app" && edge.callback_data === callbackData;
      }
      if (btnKind === "other_inline") {
        return false;
      }
      if (btnKind === "callback") {
        return edge.status !== "url" && edge.status !== "web_app" && edge.callback_data === callbackData;
      }
      if (btnKind === "reply") {
        return (
          edge.status !== "url" &&
          edge.status !== "web_app" &&
          edge.button_text === btnText &&
          (!edge.callback_data || edge.callback_data === btnText)
        );
      }
      if (callbackData) {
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
          if (match) {
            if (row.length > 2) {
              if (c === 0) return "left";
              if (c === row.length - 1) return "right";
              return "bottom";
            } else if (row.length === 2) {
              return c === 0 ? "left" : "right";
            } else {
              // Full-width (row.length === 1):
              // If bottom row (or in lower half of rows): goes bottom/center!
              if (r === numRows - 1 || r >= Math.ceil(numRows / 2)) {
                return "bottom";
              } else {
                return "left";
              }
            }
          }
        }
      }
      return "left";
    }

    // Sort children so "left" comes first, "bottom" comes second, "right" comes third
    const CATEGORY_ORDER = { left: 0, bottom: 1, right: 2 };
    for (const [id, kids] of forwardEdgesMap.entries()) {
      const node = rawData.nodes[id];
      if (node && node.keyboard && node.keyboard.rows && node.keyboard.rows.some(r => r.length > 1)) {
        kids.sort((a, b) => {
          const catA = CATEGORY_ORDER[getChildCategory(id, a)] ?? 0;
          const catB = CATEGORY_ORDER[getChildCategory(id, b)] ?? 0;
          return catA - catB;
        });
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
          if (UTILITY_TARGETS.has(childId)) continue;
          if (!visitedNodes.has(childId)) {
            visitedNodes.add(childId);
            nodeToRoot.set(childId, startRoot);
            treeChildren.get(curr).push(childId);
            queue.push(childId);
          }
        }
      }
    }

    // Explore main bot tree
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

    // 3. Exact Subtree Width on the Spanning Tree with Trifurcation Support (Left / Bottom-Center / Right)
    function computeSubtreeWidth(nodeId) {
      const children = treeChildren.get(nodeId) || [];
      if (children.length === 0) return CARD_W;

      const isHub = (nodeId === hubId);
      if (isHub) {
        const leftKids = children.filter(c => getChildCategory(nodeId, c) === "left");
        const bottomKids = children.filter(c => getChildCategory(nodeId, c) === "bottom");
        const rightKids = children.filter(c => getChildCategory(nodeId, c) === "right");

        if (leftKids.length > 0 || rightKids.length > 0 || bottomKids.length > 0) {
          let leftW = 0;
          for (let i = 0; i < leftKids.length; i++) {
            if (i > 0) leftW += SIBLING_GAP_X;
            leftW += computeSubtreeWidth(leftKids[i]);
          }

          let bottomW = 0;
          for (let i = 0; i < bottomKids.length; i++) {
            if (i > 0) bottomW += SIBLING_GAP_X;
            bottomW += computeSubtreeWidth(bottomKids[i]);
          }

          let rightW = 0;
          for (let i = 0; i < rightKids.length; i++) {
            if (i > 0) rightW += SIBLING_GAP_X;
            rightW += computeSubtreeWidth(rightKids[i]);
          }

          const centerBlockW = Math.max(CARD_W, bottomW);
          const gapLeft = (leftW > 0) ? Math.max(SIBLING_GAP_X, 80) : 0;
          const gapRight = (rightW > 0) ? Math.max(SIBLING_GAP_X, 80) : 0;

          return leftW + gapLeft + centerBlockW + gapRight + rightW;
        }
      }

      let totalW = 0;
      for (let i = 0; i < children.length; i++) {
        if (i > 0) totalW += SIBLING_GAP_X;
        totalW += computeSubtreeWidth(children[i]);
      }
      return Math.max(CARD_W, totalW);
    }

    function estimateCardHeight(nodeId) {
      const node = rawData.nodes[nodeId];
      if (!node) return 260;
      let h = 55;
      const txt = node.text_template || "";
      const lines = txt.split("\n").length;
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
      const kids = treeChildren.get(nodeId) || [];
      for (const kid of kids) shiftSubtree(kid, dx, dy);
    }

    function placeTreeNode(nodeId, leftX, levelY) {
      const children = treeChildren.get(nodeId) || [];
      const isHub = (nodeId === hubId);
      const nextLevelY = levelY + Math.max(CARD_H, estimateCardHeight(nodeId)) + LEVEL_GAP_Y;

      if (isHub) {
        const leftKids = children.filter(c => getChildCategory(nodeId, c) === "left");
        const bottomKids = children.filter(c => getChildCategory(nodeId, c) === "bottom");
        const rightKids = children.filter(c => getChildCategory(nodeId, c) === "right");

        if (leftKids.length > 0 || rightKids.length > 0 || bottomKids.length > 0) {
          let leftW = 0;
          for (let i = 0; i < leftKids.length; i++) {
            if (i > 0) leftW += SIBLING_GAP_X;
            leftW += computeSubtreeWidth(leftKids[i]);
          }

          let bottomW = 0;
          for (let i = 0; i < bottomKids.length; i++) {
            if (i > 0) bottomW += SIBLING_GAP_X;
            bottomW += computeSubtreeWidth(bottomKids[i]);
          }

          let rightW = 0;
          for (let i = 0; i < rightKids.length; i++) {
            if (i > 0) rightW += SIBLING_GAP_X;
            rightW += computeSubtreeWidth(rightKids[i]);
          }

          const centerBlockW = Math.max(CARD_W, bottomW);
          const gapLeft = (leftW > 0) ? Math.max(SIBLING_GAP_X, 80) : 0;
          const gapRight = (rightW > 0) ? Math.max(SIBLING_GAP_X, 80) : 0;

          const centerBlockX = leftX + (leftW > 0 ? leftW + gapLeft : 0);
          const myX = centerBlockX + (centerBlockW - CARD_W) / 2;
          nodePositions.set(nodeId, { x: myX, y: levelY });

          // 1. Place leftKids
          let childLeftX = leftX;
          for (const childId of leftKids) {
            const childW = computeSubtreeWidth(childId);
            placeTreeNode(childId, childLeftX, nextLevelY);
            childLeftX += childW + SIBLING_GAP_X;
          }

          // 2. Place bottomKids (centered directly under parent card!)
          let childBottomX = centerBlockX + (centerBlockW - bottomW) / 2;
          for (const childId of bottomKids) {
            const childW = computeSubtreeWidth(childId);
            placeTreeNode(childId, childBottomX, nextLevelY);
            childBottomX += childW + SIBLING_GAP_X;
          }

          // If single bottom kid, align its card center directly under parent card center!
          if (bottomKids.length === 1) {
            const bKid = bottomKids[0];
            const bPos = nodePositions.get(bKid);
            if (bPos) shiftSubtree(bKid, myX - bPos.x);
          }

          // 3. Place rightKids
          let childRightX = centerBlockX + centerBlockW + gapRight;
          for (const childId of rightKids) {
            const childW = computeSubtreeWidth(childId);
            placeTreeNode(childId, childRightX, nextLevelY);
            childRightX += childW + SIBLING_GAP_X;
          }
          return;
        }
      }

      const subtreeW = computeSubtreeWidth(nodeId);
      const myX = leftX + (subtreeW - CARD_W) / 2;
      nodePositions.set(nodeId, { x: myX, y: levelY });

      let childLeftX = leftX;
      for (const childId of children) {
        const childW = computeSubtreeWidth(childId);
        placeTreeNode(childId, childLeftX, nextLevelY);
        childLeftX += childW + SIBLING_GAP_X;
      }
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

    function layoutDeck(nodeIds, cols, startX, startY, colGap = 60, rowGap = 50) {
      if (!nodeIds || nodeIds.length === 0) {
        return { box: null, maxX: startX, maxY: startY, nodeIds: [], cols, startX, startY, rowGap, colGap };
      }

      const numRows = Math.ceil(nodeIds.length / cols);
      const rowHeights = new Array(numRows).fill(0);

      nodeIds.forEach((id, idx) => {
        const r = Math.floor(idx / cols);
        const estH = estimateCardHeight(id);
        rowHeights[r] = Math.max(rowHeights[r], estH);
      });

      const rowY = [startY];
      for (let r = 0; r < numRows; r++) {
        rowY.push(rowY[r] + rowHeights[r] + rowGap);
      }

      let maxX = startX;
      nodeIds.forEach((id, idx) => {
        const c = idx % cols;
        const r = Math.floor(idx / cols);
        const gx = startX + c * (CARD_W + colGap);
        const gy = rowY[r];
        nodePositions.set(id, { x: gx, y: gy });
        maxX = Math.max(maxX, gx + CARD_W);
      });

      const maxY = rowY[numRows];
      return {
        box: {
          x: startX - 20,
          y: startY - 20,
          w: maxX - startX + 40,
          h: maxY - startY + 40,
          count: nodeIds.length,
        },
        maxX,
        maxY,
        nodeIds,
        cols,
        startX,
        startY,
        rowGap,
        colGap
      };
    }

    // 5. Place Secondary Commands in a Dynamic Multi-Row Deck
    const secondaryCmds = Object.keys(rawData.nodes).filter(k => k.startsWith("cmd:") && !nodePositions.has(k));
    const cmdStartX = mainTreeWidth + 120;
    const cmdLayout = layoutDeck(secondaryCmds, 3, cmdStartX, 0, 60, 50);
    const cmdBox = cmdLayout.box;
    const maxCmdX = cmdLayout.maxX;
    const maxCmdY = cmdLayout.maxY;

    // 6. Place Utility / Popups in a Dynamic Multi-Row Deck
    const utilNodesList = Object.keys(rawData.nodes).filter(k => UTILITY_TARGETS.has(k) && !nodePositions.has(k));
    const utilStartX = maxCmdX + 70;
    const utilLayout = layoutDeck(utilNodesList, 2, utilStartX, 0, 60, 50);
    const utilBox = utilLayout.box;
    const maxUtilX = utilLayout.maxX;
    const maxUtilY = utilLayout.maxY;

    // 7. Place Remaining Handlers in a Dynamic Multi-Row Deck below
    const remaining = Object.keys(rawData.nodes).filter(k => !nodePositions.has(k));
    const commandReachable = new Set(visitedNodes);
    const commandQueue = Object.entries(rawData.nodes)
      .filter(([id, node]) => id.startsWith("cmd:") || node.trigger_type === "command" ||
        (node.command_aliases || node.aliases || []).some(alias => alias.startsWith("/")))
      .map(([id]) => id);
    const edgeTargets = new Map();
    for (const edge of rawData.edges) {
      if (!["ok", "dynamic"].includes(edge.status) || !rawData.nodes[edge.to_node_id]) continue;
      if (!edgeTargets.has(edge.from_node_id)) edgeTargets.set(edge.from_node_id, []);
      edgeTargets.get(edge.from_node_id).push(edge.to_node_id);
    }
    const expandedCommands = new Set(commandQueue);
    for (const id of commandQueue) {
      commandReachable.add(id);
      for (const to of edgeTargets.get(id) || []) {
        if (expandedCommands.has(to)) continue;
        expandedCommands.add(to);
        commandQueue.push(to);
      }
    }
    const unvisited = remaining.filter(id => !commandReachable.has(id));
    const remStartX = mainTreeWidth + 120;
    const remStartY = Math.max(maxCmdY, maxUtilY) + 80;
    const remLayout = layoutDeck(remaining, 4, remStartX, remStartY, 60, 50);
    const remBox = remLayout.box;
    const initialNodePositions = new Map();
    function snapshotInitialNodePositions() {
      initialNodePositions.clear();
      for (const [id, pos] of nodePositions.entries()) {
        initialNodePositions.set(id, { x: pos.x, y: pos.y });
      }
    }
    snapshotInitialNodePositions();

    // Render Canvas Zone Boxes
    if (cmdBox) {
      const z = document.createElement("div");
      z.className = "canvas-zone zone-commands";
      z.style.left = `${cmdBox.x}px`;
      z.style.top = `${cmdBox.y}px`;
      z.style.width = `${cmdBox.w}px`;
      z.style.height = `${cmdBox.h}px`;
      z.innerHTML = `
        <div class="canvas-zone-header">
          <span class="zone-icon">⚡</span>
          <span>Слэш-команды Telegram (${cmdBox.count})</span>
          <span class="zone-sub">// вводятся в чат через /</span>
        </div>
      `;
      nodesContainer.appendChild(z);
    }

    if (utilBox) {
      const z = document.createElement("div");
      z.className = "canvas-zone zone-popups";
      z.style.left = `${utilBox.x}px`;
      z.style.top = `${utilBox.y}px`;
      z.style.width = `${utilBox.w}px`;
      z.style.height = `${utilBox.h}px`;
      z.innerHTML = `
        <div class="canvas-zone-header">
          <span class="zone-icon">🔔</span>
          <span>Всплывающие окна и диалоги (${utilBox.count})</span>
          <span class="zone-sub">// answerCallbackQuery</span>
        </div>
      `;
      nodesContainer.appendChild(z);
    }

    if (remBox) {
      const z = document.createElement("div");
      z.className = "canvas-zone zone-handlers";
      z.style.left = `${remBox.x}px`;
      z.style.top = `${remBox.y}px`;
      z.style.width = `${remBox.w}px`;
      z.style.height = `${remBox.h}px`;
      z.innerHTML = `
        <div class="canvas-zone-header">
          <span class="zone-icon">📦</span>
          <span>Дополнительные сценарии и обработчики (${remBox.count})</span>
          <span class="zone-sub">// вспомогательные действия и подсистемы</span>
        </div>
      `;
      nodesContainer.appendChild(z);
    }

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
          for (const childId of children) {
            shiftSubtree(childId, 0, dy);
          }
        }
      }
      for (const childId of children) {
        refineTreeWithDomHeights(childId);
      }
    }

    function refineDeckWithDomHeights(deckLayout, zoneClass, customStartY = null) {
      if (!deckLayout || !deckLayout.nodeIds || deckLayout.nodeIds.length === 0) return (customStartY !== null ? customStartY : 0);
      const { nodeIds, cols, startX, rowGap, colGap } = deckLayout;
      const startY = (customStartY !== null) ? customStartY : deckLayout.startY;
      const numRows = Math.ceil(nodeIds.length / cols);
      const measuredRowH = new Array(numRows).fill(0);

      nodeIds.forEach((id, idx) => {
        const r = Math.floor(idx / cols);
        const cardEl = nodeElements.get(id);
        const h = cardEl ? (cardEl.offsetHeight || 260) : 260;
        measuredRowH[r] = Math.max(measuredRowH[r], h);
      });

      const rowY = [startY];
      for (let r = 0; r < numRows; r++) {
        rowY.push(rowY[r] + measuredRowH[r] + rowGap);
      }

      let maxX = startX;
      nodeIds.forEach((id, idx) => {
        const c = idx % cols;
        const r = Math.floor(idx / cols);
        const gx = startX + c * (CARD_W + (colGap || 60));
        const gy = rowY[r];
        nodePositions.set(id, { x: gx, y: gy });
        const cardEl = nodeElements.get(id);
        if (cardEl) {
          cardEl.style.left = `${gx}px`;
          cardEl.style.top = `${gy}px`;
        }
        maxX = Math.max(maxX, gx + CARD_W);
      });

      const maxY = rowY[numRows];
      const zoneEl = document.querySelector(`.${zoneClass}`);
      if (zoneEl) {
        zoneEl.style.top = `${startY - 20}px`;
        zoneEl.style.width = `${maxX - startX + 40}px`;
        zoneEl.style.height = `${maxY - startY + 40}px`;
      }
      return maxY;
    }
