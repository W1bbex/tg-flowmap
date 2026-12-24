    let _connectorsRaf = null;
    function scheduleConnectors() {
      if (_connectorsRaf !== null) return;
      _connectorsRaf = window.requestAnimationFrame(() => {
        _connectorsRaf = null;
        renderConnectors();
      });
    }

    const renderedEdgePaths = [];
    let showBackEdges = false;
    let showOrphans = true;
    let tempReturnPath = null;

    function isReturnOrCross(edge, fromPos, toPos) {
      if (edge.is_back && edge.from_node_id !== "cmd:/start") return true;
      const fromLayout = (typeof initialNodePositions !== "undefined" && initialNodePositions.get(edge.from_node_id)) || fromPos;
      const toLayout = (typeof initialNodePositions !== "undefined" && initialNodePositions.get(edge.to_node_id)) || toPos;
      if (toLayout.y < fromLayout.y) return true;
      const fromRoot = nodeToRoot.get(edge.from_node_id);
      const toRoot = nodeToRoot.get(edge.to_node_id);
      return (toRoot === rootId || toRoot === hubId) && fromRoot !== toRoot;
    }

    function _isNonGraphButtonEl(b) {
      const k = b && b.dataset ? b.dataset.btnKind : null;
      return k === "url" || k === "web_app" || k === "other_inline";
    }

    function findButtonElForEdge(fromCard, btnText, callbackData) {
      const buttons = Array.from(fromCard.querySelectorAll(".tg-btn"));
      if (callbackData) {
        const exactCb = buttons.find(b => b.dataset.callbackData === callbackData);
        if (exactCb) return exactCb;
        return buttons.find(b => !_isNonGraphButtonEl(b) && !b.dataset.callbackData && b.dataset.btnText === btnText) || null;
      }
      return buttons.find(b => !_isNonGraphButtonEl(b) && b.dataset.btnText === btnText) || null;
    }

    function _matchesAttrOrJsonList(attrVal, listAttrVal, expected) {
      if (attrVal === expected) return true;
      if (!listAttrVal) return false;
      try {
        const parsed = JSON.parse(listAttrVal);
        if (Array.isArray(parsed) && parsed.includes(expected)) return true;
      } catch (_) {
        return listAttrVal === expected;
      }
      return false;
    }

    function pathMatchesButton(p, btnText, callbackData, btnKind = null) {
      if (btnKind === "url" || btnKind === "web_app" || btnKind === "other_inline") return false;
      if (callbackData) {
        return _matchesAttrOrJsonList(p.dataset.callbackData, p.dataset.callbackList, callbackData);
      }
      return _matchesAttrOrJsonList(p.dataset.btn, p.dataset.buttonList, btnText);
    }

    function resizeSvgWorld() {
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      for (const pos of nodePositions.values()) {
        minX = Math.min(minX, pos.x);
        minY = Math.min(minY, pos.y);
        maxX = Math.max(maxX, pos.x + CARD_W);
        maxY = Math.max(maxY, pos.y + CARD_H);
      }
      const worldW = Math.max(2000, maxX - minX + 600);
      const worldH = Math.max(2000, maxY - minY + 600);
      svgLayer.setAttribute("width", worldW);
      svgLayer.setAttribute("height", worldH);
      svgLayer.style.width = worldW + "px";
      svgLayer.style.height = worldH + "px";
    }

    function collectEdgeBundles() {
      const bundles = new Map();
      for (const edge of rawData.edges) {
        if (edge.from_node_id === edge.to_node_id || UTILITY_TARGETS.has(edge.to_node_id)) continue;
        const fromPos = nodePositions.get(edge.from_node_id);
        const toPos = nodePositions.get(edge.to_node_id);
        if (!fromPos || !toPos) continue;
        if (!showOrphans && (unvisited.includes(edge.from_node_id) || unvisited.includes(edge.to_node_id))) continue;

        const isRet = isReturnOrCross(edge, fromPos, toPos);
        if (isRet && !showBackEdges) continue;

        const bKey = `${edge.from_node_id}:::${edge.to_node_id}:::${!!isRet}`;
        if (!bundles.has(bKey)) {
          bundles.set(bKey, {
            from_node_id: edge.from_node_id,
            to_node_id: edge.to_node_id,
            is_back: !!isRet,
            status: edge.status,
            edges: [],
          });
        }
        const bundle = bundles.get(bKey);
        if (edge.status === "dead_end") bundle.status = "dead_end";
        bundle.edges.push(edge);
      }
      return bundles;
    }

    function resolveBundleStyle(bundle, btnEl) {
      if (bundle.status === "dead_end") return { strokeColor: "#ef4444", markerId: "url(#arrow-dead)" };
      if (bundle.is_back) return { strokeColor: "#64748b", markerId: "url(#arrow-back)" };
      if (btnEl) {
        if (btnEl.classList.contains("style-success")) return { strokeColor: "#31b545", markerId: "url(#arrow-green)" };
        if (btnEl.classList.contains("style-danger")) return { strokeColor: "#df3f40", markerId: "url(#arrow-red)" };
        if (btnEl.classList.contains("style-primary")) return { strokeColor: "#2ea6ff", markerId: "url(#arrow-blue)" };
      }
      return { strokeColor: "#38bdf8", markerId: "url(#arrow-default)" };
    }

    function measureButtonOffsetInCard(btnEl, fromCard) {
      let cur = btnEl, offLeft = 0, offTop = 0;
      while (cur && cur !== fromCard) {
        offLeft += cur.offsetLeft;
        offTop += cur.offsetTop;
        cur = cur.offsetParent;
      }
      return { offLeft, offTop, bW: btnEl.offsetWidth || 140, bH: btnEl.offsetHeight || 34 };
    }

    function computeButtonAnchor(fromCard, fromPos, toPos, btnEl, isReturnBundle) {
      const toCenterX = toPos.x + CARD_W / 2;
      const toY = toPos.y;
      const fromCardBottom = fromPos.y + (fromCard.offsetHeight || CARD_H);
      let fromX = fromPos.x + CARD_W / 2;
      let fromY = fromCardBottom;
      if (!btnEl) return { fromX, fromY, portDirection: "down", btnCenterY: null };

      const { offLeft, offTop, bW, bH } = measureButtonOffsetInCard(btnEl, fromCard);
      const btnCenterY = offTop + bH / 2;
      const rowEl = btnEl.closest(".tg-row");
      const rowButtons = rowEl ? Array.from(rowEl.querySelectorAll(".tg-btn")) : [btnEl];
      const idxInRow = rowButtons.indexOf(btnEl);
      const isLeftCol = rowButtons.length > 1 && idxInRow === 0;
      const isRightCol = rowButtons.length > 1 && idxInRow === rowButtons.length - 1;
      const fromCardCenterX = fromPos.x + CARD_W / 2;
      const isDirectlyBelow = toY >= fromCardBottom - 50 && Math.abs(toCenterX - fromCardCenterX) <= CARD_W * 0.85;

      let portDirection = "down";
      if (isReturnBundle) {
        portDirection = "return";
        fromX = fromPos.x + CARD_W;
        fromY = fromPos.y + btnCenterY;
      } else if (isDirectlyBelow) {
        fromX = fromPos.x + (isLeftCol ? CARD_W * 0.35 : (isRightCol ? CARD_W * 0.65 : CARD_W * 0.5));
      } else if (toCenterX < fromCardCenterX - 30) {
        portDirection = "left";
        fromX = fromPos.x;
        fromY = fromPos.y + btnCenterY;
      } else if (toCenterX > fromCardCenterX + 30) {
        portDirection = "right";
        fromX = fromPos.x + CARD_W;
        fromY = fromPos.y + btnCenterY;
      } else {
        fromX = fromPos.x + offLeft + bW / 2;
      }
      return { fromX, fromY, portDirection, btnCenterY };
    }

    function ensureEdgePort(fromCard, fromPos, btnEl, anchor, strokeColor) {
      if (!btnEl || anchor.btnCenterY === null) return;
      const escBtnId = (typeof CSS !== "undefined" && typeof CSS.escape === "function")
        ? CSS.escape(btnEl.id)
        : String(btnEl.id).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
      if (fromCard.querySelector(`.card-edge-port[data-btn-id="${escBtnId}"]`)) return;

      const portEl = document.createElement("div");
      portEl.className = `card-edge-port port-${anchor.portDirection}`;
      portEl.dataset.btnId = btnEl.id;
      portEl.style.color = strokeColor;
      portEl.style.backgroundColor = strokeColor;
      if (anchor.portDirection === "down") {
        portEl.style.left = `${anchor.fromX - fromPos.x}px`;
      } else {
        portEl.style.top = `${anchor.btnCenterY}px`;
      }
      fromCard.appendChild(portEl);
    }

    function computeEdgePathGeometry(portDirection, isBack, fromX, fromY, toX, toY, fromCardBottomY) {
      if (portDirection === "return" || isBack || toY <= fromY) {
        const loop = Math.max(50, Math.min(120, Math.abs(toX - fromX) * 0.4));
        return {
          d: `M ${fromX} ${fromY} C ${fromX + loop} ${fromY}, ${toX - loop} ${toY - 50}, ${toX} ${toY}`,
          midX: (fromX + toX) / 2 + loop / 2,
          midY: (fromY + toY) / 2 - 25,
        };
      }
      if (portDirection === "left" || portDirection === "right") {
        const sign = portDirection === "left" ? -1 : 1;
        const cdx = Math.min(100, Math.max(35, Math.abs(toX - fromX) * 0.35));
        const cdy = Math.max(40, (toY - fromY) * 0.4);
        const wrapsBack = portDirection === "left" ? toX >= fromX : toX <= fromX;
        const d = wrapsBack && toY >= fromCardBottomY - 20
          ? `M ${fromX} ${fromY} C ${fromX + sign * cdx} ${fromY}, ${fromX + sign * cdx} ${fromCardBottomY + 20}, ${toX} ${toY}`
          : `M ${fromX} ${fromY} C ${fromX + sign * cdx} ${fromY}, ${toX} ${toY - cdy}, ${toX} ${toY}`;
        return { d, midX: (fromX + toX) / 2 + sign * cdx * 0.3, midY: (fromY + toY) / 2 };
      }
      const dy = Math.max(35, (toY - fromY) * 0.5);
      return {
        d: `M ${fromX} ${fromY} C ${fromX} ${fromY + dy}, ${toX} ${toY - dy}, ${toX} ${toY}`,
        midX: (fromX + toX) / 2,
        midY: (fromY + toY) / 2,
      };
    }

    function createEdgeLabelPill(bundle, firstEdge, midX, midY, strokeColor) {
      const pill = document.createElement("div");
      pill.className = "edge-label-pill";
      pill.style.left = `${midX}px`;
      pill.style.top = `${midY}px`;
      pill.style.borderColor = strokeColor;

      if (bundle.edges.length > 1) {
        const targetTitle = rawData.nodes[bundle.to_node_id]
          ? rawData.nodes[bundle.to_node_id].title
          : bundle.to_node_id.replace(/^cb:/, "");
        pill.innerHTML = `<span style="color:${strokeColor}; font-weight:700;">×${bundle.edges.length} кнопок</span> <code>${escapeHtml(targetTitle)}</code>`;
      } else {
        pill.innerHTML = `<span style="color:${strokeColor}">${escapeHtml(firstEdge.button_text)}</span> <code>${escapeHtml(firstEdge.callback_data)}</code>`;
      }

      pill.addEventListener("mouseenter", () => highlightEdgeBranch(bundle.from_node_id, firstEdge.button_text, firstEdge.callback_data));
      pill.addEventListener("mouseleave", () => resetEdgeHighlights());
      pill.addEventListener("click", () => {
        pulseEdgeBranch(bundle.from_node_id, bundle.to_node_id, firstEdge.button_text, firstEdge.callback_data);
        focusOnCard(bundle.to_node_id, 700);
      });
      labelsContainer.appendChild(pill);
    }

    function renderConnectors() {
      const edgesGroup = document.getElementById("edges-group");
      if (!edgesGroup) return;
      edgesGroup.innerHTML = "";
      labelsContainer.innerHTML = "";
      renderedEdgePaths.length = 0;
      removeTempTargetArrow();
      document.querySelectorAll(".card-edge-port").forEach(p => p.remove());
      resizeSvgWorld();

      for (const bundle of collectEdgeBundles().values()) {
        const fromCard = nodeElements.get(bundle.from_node_id);
        const toCard = nodeElements.get(bundle.to_node_id);
        const fromPos = nodePositions.get(bundle.from_node_id);
        const toPos = nodePositions.get(bundle.to_node_id);
        if (!fromCard || !toCard || !fromPos || !toPos) continue;

        const firstEdge = bundle.edges[0];
        const btnEl = findButtonElForEdge(fromCard, firstEdge.button_text, firstEdge.callback_data);
        const { strokeColor, markerId } = resolveBundleStyle(bundle, btnEl);
        const anchor = computeButtonAnchor(fromCard, fromPos, toPos, btnEl, bundle.is_back || toPos.y <= fromPos.y);
        ensureEdgePort(fromCard, fromPos, btnEl, anchor, strokeColor);

        const topPort = toCard.querySelector(".card-top-port");
        if (topPort && !bundle.is_back) {
          topPort.style.backgroundColor = strokeColor;
          topPort.style.color = strokeColor;
        }

        const fromCardBottomY = fromPos.y + (fromCard.offsetHeight || CARD_H);
        const geom = computeEdgePathGeometry(
          anchor.portDirection, bundle.is_back, anchor.fromX, anchor.fromY, toPos.x + CARD_W / 2, toPos.y, fromCardBottomY
        );
        const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        path.setAttribute("d", geom.d);
        let cls = "flow-edge";
        if (bundle.status === "dead_end") cls += " dead";
        if (bundle.is_back) cls += " back";
        path.setAttribute("class", cls);
        path.setAttribute("stroke", strokeColor);
        path.setAttribute("stroke-width", bundle.edges.length > 1 ? "3.6" : "2.6");
        path.setAttribute("fill", "none");
        path.setAttribute("marker-end", markerId);
        path.dataset.from = bundle.from_node_id;
        path.dataset.to = bundle.to_node_id;
        path.dataset.btn = firstEdge.button_text;
        path.dataset.buttonList = JSON.stringify(bundle.edges.map(e => e.button_text));
        path.dataset.callbackData = firstEdge.callback_data || "";
        path.dataset.callbackList = JSON.stringify(bundle.edges.map(e => e.callback_data || ""));
        edgesGroup.appendChild(path);
        renderedEdgePaths.push(path);

        if (showLabels && !bundle.is_back) {
          createEdgeLabelPill(bundle, firstEdge, geom.midX, geom.midY, strokeColor);
        }
      }
    }

    function showTempTargetArrow(fromId, btnText, callbackData = null, btnKind = null) {
      removeTempTargetArrow();
      if (btnKind === "url" || btnKind === "web_app" || btnKind === "other_inline") return;
      const edge = rawData.edges.filter(e => e.from_node_id === fromId).find(e => edgeMatchesButton(e, btnText, callbackData, btnKind));
      if (!edge || !edge.to_node_id) return;
      const fromPos = nodePositions.get(edge.from_node_id);
      const toPos = nodePositions.get(edge.to_node_id);
      if (!fromPos || !toPos) return;

      const isUtil = UTILITY_TARGETS.has(edge.to_node_id);
      const isRet = isReturnOrCross(edge, fromPos, toPos);
      if ((!isUtil && !isRet && !edge.is_back) || (isRet && showBackEdges)) return;

      const fromCard = nodeElements.get(edge.from_node_id);
      const toCard = nodeElements.get(edge.to_node_id);
      if (!fromCard || !toCard) return;

      const toX = toPos.x + CARD_W / 2;
      const toY = toPos.y;
      const btnEl = findButtonElForEdge(fromCard, btnText, callbackData);
      const { fromX, fromY } = computeButtonAnchor(fromCard, fromPos, toPos, btnEl, false);
      const d = toY <= fromY
        ? `M ${fromX} ${fromY} C ${fromX - 80} ${fromY - 50}, ${toX + 80} ${toY + 50}, ${toX} ${toY}`
        : `M ${fromX} ${fromY} C ${fromX + 40} ${fromY + Math.max(30, (toY - fromY) * 0.5)}, ${toX} ${toY - Math.max(30, (toY - fromY) * 0.5)}, ${toX} ${toY}`;

      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", d);
      path.setAttribute("class", "flow-edge back highlighted edge-pulse");
      path.setAttribute("stroke", isUtil ? "#ef4444" : "#94a3b8");
      path.setAttribute("stroke-width", "3.6");
      path.setAttribute("stroke-dasharray", "6, 4");
      path.setAttribute("fill", "none");
      path.setAttribute("marker-end", isUtil ? "url(#arrow-dead)" : "url(#arrow-back)");

      const edgesGroup = document.getElementById("edges-group");
      if (edgesGroup) {
        edgesGroup.appendChild(path);
        tempReturnPath = path;
      }
      toCard.classList.add("highlighted");
    }

    function removeTempTargetArrow() {
      if (tempReturnPath && tempReturnPath.parentNode) {
        tempReturnPath.parentNode.removeChild(tempReturnPath);
        tempReturnPath = null;
      }
    }

    function pulseEdgeBranch(fromId, toId, btnText, callbackData = null, btnKind = null) {
      highlightEdgeBranch(fromId, btnText, callbackData, btnKind);
      for (const p of renderedEdgePaths) {
        if ((p.dataset.from === fromId && p.dataset.to === toId) || (p.dataset.from === fromId && pathMatchesButton(p, btnText, callbackData, btnKind))) {
          p.classList.add("edge-pulse");
          setTimeout(() => p.classList.remove("edge-pulse"), 1400);
        }
      }
    }

    function highlightEdgeBranch(fromId, btnText, callbackData = null, btnKind = null) {
      for (const p of renderedEdgePaths) {
        if (p.dataset.from === fromId && pathMatchesButton(p, btnText, callbackData, btnKind)) {
          p.classList.add("highlighted");
          const targetCard = nodeElements.get(p.dataset.to);
          if (targetCard) targetCard.classList.add("highlighted");
        } else {
          p.classList.add("dimmed");
        }
      }
    }

    function resetEdgeHighlights() {
      for (const p of renderedEdgePaths) p.classList.remove("highlighted", "dimmed");
      document.querySelectorAll(".tg-card.highlighted").forEach(c => c.classList.remove("highlighted"));
    }

    function startConnectorRendering() {
      setTimeout(renderConnectors, 60);
      setTimeout(renderConnectors, 250);
      window.addEventListener("load", renderConnectors);
    }
