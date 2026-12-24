    function computeGridRowPositions(nodeIds, cols, startX, startY, colGap, rowGap, measureHeightFn, applyDomFn) {
      const numRows = Math.ceil(nodeIds.length / cols);
      const rowHeights = new Array(numRows).fill(0);
      nodeIds.forEach((id, idx) => {
        const r = Math.floor(idx / cols);
        rowHeights[r] = Math.max(rowHeights[r], measureHeightFn(id));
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
        if (applyDomFn) applyDomFn(id, gx, gy);
        maxX = Math.max(maxX, gx + CARD_W);
      });
      return { maxX, maxY: rowY[numRows] };
    }

    function layoutDeck(nodeIds, cols, startX, startY, colGap = 60, rowGap = 50) {
      if (!nodeIds || nodeIds.length === 0) {
        return { box: null, maxX: startX, maxY: startY, nodeIds: [], cols, startX, startY, rowGap, colGap };
      }
      const { maxX, maxY } = computeGridRowPositions(
        nodeIds, cols, startX, startY, colGap, rowGap, estimateCardHeight, null
      );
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
        colGap,
      };
    }

    function collectUnvisitedHandlers(remaining) {
      const commandReachable = new Set(visitedNodes);
      const commandQueue = Object.entries(rawData.nodes)
        .filter(([id, node]) => {
          const aliasList = (Array.isArray(node.command_aliases) && node.command_aliases.length > 0)
            ? node.command_aliases
            : (Array.isArray(node.aliases) ? node.aliases : []);
          return id.startsWith("cmd:") || node.trigger_type === "command" ||
            aliasList.some(alias => typeof alias === "string" && alias.startsWith("/"));
        })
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
      return remaining.filter(id => !commandReachable.has(id));
    }

    function renderCanvasZone(box, zoneClass, icon, title, subtitle) {
      if (!box) return;
      const z = document.createElement("div");
      z.className = `canvas-zone ${zoneClass}`;
      z.style.left = `${box.x}px`;
      z.style.top = `${box.y}px`;
      z.style.width = `${box.w}px`;
      z.style.height = `${box.h}px`;
      z.innerHTML = `
        <div class="canvas-zone-header">
          <span class="zone-icon">${escapeHtml(icon)}</span>
          <span>${escapeHtml(title)} (${escapeHtml(box.count)})</span>
          <span class="zone-sub">${escapeHtml(subtitle)}</span>
        </div>
      `;
      nodesContainer.appendChild(z);
    }

    // 5. Place Secondary Commands in a Dynamic Multi-Row Deck
    const secondaryCmds = Object.keys(rawData.nodes).filter(k => k.startsWith("cmd:") && !nodePositions.has(k));
    const cmdLayout = layoutDeck(secondaryCmds, 3, mainTreeWidth + 120, 0, 60, 50);

    // 6. Place Utility / Popups in a Dynamic Multi-Row Deck
    const utilNodesList = Object.keys(rawData.nodes).filter(k => UTILITY_TARGETS.has(k) && !nodePositions.has(k));
    const utilLayout = layoutDeck(utilNodesList, 2, cmdLayout.maxX + 70, 0, 60, 50);

    // 7. Place Remaining Handlers in a Dynamic Multi-Row Deck below
    const remaining = Object.keys(rawData.nodes).filter(k => !nodePositions.has(k));
    const unvisited = collectUnvisitedHandlers(remaining);
    const remLayout = layoutDeck(remaining, 4, mainTreeWidth + 120, Math.max(cmdLayout.maxY, utilLayout.maxY) + 80, 60, 50);

    const initialNodePositions = new Map();
    function snapshotInitialNodePositions() {
      initialNodePositions.clear();
      for (const [id, pos] of nodePositions.entries()) {
        initialNodePositions.set(id, { x: pos.x, y: pos.y });
      }
    }
    snapshotInitialNodePositions();

    renderCanvasZone(cmdLayout.box, "zone-commands", "⚡", "Слэш-команды Telegram", "// вводятся в чат через /");
    renderCanvasZone(utilLayout.box, "zone-popups", "🔔", "Всплывающие окна и диалоги", "// answerCallbackQuery");
    renderCanvasZone(remLayout.box, "zone-handlers", "📦", "Дополнительные сценарии и обработчики", "// вспомогательные действия и подсистемы");

    function refineDeckWithDomHeights(deckLayout, zoneClass, customStartY = null) {
      if (!deckLayout || !deckLayout.nodeIds || deckLayout.nodeIds.length === 0) {
        return customStartY !== null ? customStartY : 0;
      }
      const { nodeIds, cols, startX, rowGap, colGap } = deckLayout;
      const startY = customStartY !== null ? customStartY : deckLayout.startY;
      const { maxX, maxY } = computeGridRowPositions(
        nodeIds,
        cols,
        startX,
        startY,
        colGap || 60,
        rowGap,
        id => {
          const cardEl = nodeElements.get(id);
          return cardEl ? (cardEl.offsetHeight || 260) : 260;
        },
        (id, gx, gy) => {
          const cardEl = nodeElements.get(id);
          if (cardEl) {
            cardEl.style.left = `${gx}px`;
            cardEl.style.top = `${gy}px`;
          }
        }
      );

      const zoneEl = document.querySelector(`.${zoneClass}`);
      if (zoneEl) {
        zoneEl.style.top = `${startY - 20}px`;
        zoneEl.style.width = `${maxX - startX + 40}px`;
        zoneEl.style.height = `${maxY - startY + 40}px`;
      }
      return maxY;
    }
