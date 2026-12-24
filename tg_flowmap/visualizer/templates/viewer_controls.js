    mountCards();
    startConnectorRendering();

    function isCardHidden(nodeId) {
      if (!showOrphans && unvisited.includes(nodeId)) return true;
      const cardEl = nodeElements.get(nodeId);
      if (!cardEl) return false;
      if (cardEl.style && cardEl.style.display === "none") return true;
      if (typeof window.getComputedStyle === "function") {
        try {
          if (window.getComputedStyle(cardEl).display === "none") return true;
        } catch (_) {}
      }
      return false;
    }

    // Search Input
    document.getElementById("search-input").addEventListener("input", (e) => {
      const q = e.target.value.toLowerCase().trim();
      if (!q) {
        document.querySelectorAll(".tg-card.highlighted").forEach(c => c.classList.remove("highlighted"));
        return;
      }

      let partialId = null;
      for (const [id, node] of Object.entries(rawData.nodes)) {
        if (isCardHidden(id)) continue;
        const aliases = Array.isArray(node.aliases)
          ? node.aliases.filter(a => typeof a === "string").map(a => a.toLowerCase())
          : [];
        const exactNames = [id.toLowerCase(), (node.title || "").toLowerCase(), ...aliases];
        if (exactNames.includes(q)) {
          focusOnCard(id, 700);
          return;
        }
        const titleMatch = (node.title || "").toLowerCase().includes(q) || id.toLowerCase().includes(q);
        const aliasMatch = aliases.some(a => a.includes(q));
        const btnMatch = Boolean(
          node.keyboard &&
          Array.isArray(node.keyboard.rows) &&
          node.keyboard.rows.some(r => Array.isArray(r) && r.some(b => (b.text || "").toLowerCase().includes(q) || (b.callback_data && b.callback_data.toLowerCase().includes(q))))
        );
        if (partialId === null && (titleMatch || aliasMatch || btnMatch)) {
          partialId = id;
        }
      }
      if (partialId !== null) {
        focusOnCard(partialId, 700);
      } else {
        document.querySelectorAll(".tg-card.highlighted").forEach(c => c.classList.remove("highlighted"));
      }
    });

    // Type Filters Engine
    let currentFilterType = "all";
    const filterChips = document.querySelectorAll(".filter-chip");

    // Populate live counts
    const typeCounts = { all: Object.keys(rawData.nodes).length, command: 0, message: 0, callback: 0, popup: 0 };
    for (const [id, node] of Object.entries(rawData.nodes)) {
      const t = getNodeType(id, node);
      if (typeCounts[t] !== undefined) typeCounts[t]++;
    }
    const elCountAll = document.getElementById("count-all");
    const elCountCmd = document.getElementById("count-command");
    const elCountMsg = document.getElementById("count-message");
    const elCountCb = document.getElementById("count-callback");
    const elCountPop = document.getElementById("count-popup");

    if (elCountAll) elCountAll.textContent = typeCounts.all;
    if (elCountCmd) elCountCmd.textContent = typeCounts.command;
    if (elCountMsg) elCountMsg.textContent = typeCounts.message;
    if (elCountCb) elCountCb.textContent = typeCounts.callback;
    if (elCountPop) elCountPop.textContent = typeCounts.popup;

    filterChips.forEach(chip => {
      const type = chip.dataset.type;

      chip.addEventListener("mouseenter", () => {
        if (type === "all") return;
        document.querySelectorAll(".tg-card").forEach(c => {
          if (c.dataset.nodeType === type) {
            c.classList.add("type-highlighted");
            c.classList.remove("dimmed");
          } else {
            c.classList.remove("type-highlighted");
            c.classList.add("dimmed");
          }
        });
      });

      chip.addEventListener("mouseleave", () => {
        if (currentFilterType !== "all") {
          applyFilter(currentFilterType, false);
        } else {
          document.querySelectorAll(".tg-card").forEach(c => {
            c.classList.remove("type-highlighted", "dimmed");
          });
        }
      });

      chip.addEventListener("click", () => {
        filterChips.forEach(ch => ch.classList.remove("active"));
        chip.classList.add("active");
        currentFilterType = type;
        applyFilter(type, true);
      });
    });

    function applyFilter(type, shouldFly = false) {
      if (type === "all") {
        document.querySelectorAll(".tg-card").forEach(c => {
          c.classList.remove("dimmed", "type-highlighted");
        });
        if (shouldFly) centerOnStart(600);
        return;
      }

      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      let matchedCount = 0;

      document.querySelectorAll(".tg-card").forEach(c => {
        const nodeId = c.id.replace(/^card-/, "");
        if (!showOrphans && unvisited.includes(nodeId)) {
          c.classList.remove("type-highlighted", "dimmed");
          return;
        }
        if (c.dataset.nodeType === type) {
          c.classList.remove("dimmed");
          c.classList.add("type-highlighted");
          matchedCount++;
          const pos = nodePositions.get(nodeId);
          if (pos) {
            minX = Math.min(minX, pos.x);
            minY = Math.min(minY, pos.y - 36);
            maxX = Math.max(maxX, pos.x + CARD_W);
            maxY = Math.max(maxY, pos.y + CARD_H);
          }
        } else {
          c.classList.add("dimmed");
          c.classList.remove("type-highlighted");
        }
      });

      if (shouldFly && matchedCount > 0 && isFinite(minX)) {
        const boxW = maxX - minX + 240;
        const boxH = maxY - minY + 240;
        const targetScale = Math.min(1.0, Math.max(0.15, Math.min(window.innerWidth / boxW, window.innerHeight / boxH)));
        const targetPanX = (window.innerWidth - (maxX + minX) * targetScale) / 2;
        const targetPanY = (window.innerHeight - (maxY + minY) * targetScale) / 2;
        smoothFlyTo(targetPanX, targetPanY, targetScale, 700);
      }
    }

    // Toggle Labels
    document.getElementById("btn-labels").addEventListener("click", function() {
      showLabels = !showLabels;
      this.classList.toggle("active", showLabels);
      renderConnectors();
    });

    // Toggle Back Edges
    document.getElementById("btn-back-edges").addEventListener("click", function() {
      showBackEdges = !showBackEdges;
      this.classList.toggle("active", showBackEdges);
      renderConnectors();
    });

    // Toggle Orphans
    const btnOrphans = document.getElementById("btn-orphans");
    if (btnOrphans) {
      btnOrphans.addEventListener("click", function() {
        showOrphans = !showOrphans;
        this.classList.toggle("active", showOrphans);
        world.classList.toggle("hide-orphans", !showOrphans);
        applyFilter(currentFilterType, false);
        renderConnectors();
      });
    }

    // Fit View
    function fitView(duration = 700) {
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      for (const [id, pos] of nodePositions.entries()) {
        if (!showOrphans && unvisited.includes(id)) continue;
        const cardEl = nodeElements.get(id);
        const cardH = (cardEl && cardEl.offsetHeight) || CARD_H;
        minX = Math.min(minX, pos.x);
        minY = Math.min(minY, pos.y - 36);
        maxX = Math.max(maxX, pos.x + CARD_W);
        maxY = Math.max(maxY, pos.y + cardH);
      }
      if (!isFinite(minX)) {
        minX = 0; minY = 0; maxX = 1200; maxY = 800;
      }
      const worldW = maxX - minX + 240;
      const worldH = maxY - minY + 240;
      const viewW = (viewport && viewport.clientWidth) || window.innerWidth;
      const viewH = (viewport && viewport.clientHeight) || window.innerHeight;
      const targetScale = Math.min(1.0, Math.max(0.015, Math.min(viewW / worldW, viewH / worldH)));
      const targetPanX = (viewW - (maxX + minX) * targetScale) / 2;
      const targetPanY = (viewH - (maxY + minY) * targetScale) / 2;
      smoothFlyTo(targetPanX, targetPanY, targetScale, duration);
    }

    document.getElementById("btn-fit").addEventListener("click", () => fitView(700));

    window.addEventListener("resize", () => {
      scheduleConnectors();
    });

    // Initial View on load
    if (window.location.hash === "#fit") {
      fitView(0);
    } else {
      centerOnStart(0);
    }
