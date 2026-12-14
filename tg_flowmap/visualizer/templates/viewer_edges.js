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
      if ((toRoot === rootId || toRoot === hubId) && fromRoot !== toRoot) {
        return true;
      }
      return false;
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

    function pathMatchesButton(p, btnText, callbackData, btnKind = null) {
      if (btnKind === "url" || btnKind === "web_app" || btnKind === "other_inline") {
        return false;
      }
      if (callbackData) {
        if (p.dataset.callbackData === callbackData) return true;
        if (p.dataset.callbackList) {
          try {
            const cbList = JSON.parse(p.dataset.callbackList);
            if (Array.isArray(cbList) && cbList.includes(callbackData)) return true;
          } catch (_) {
            if (p.dataset.callbackList === callbackData) return true;
          }
        }
        return false;
      }
      if (p.dataset.btn === btnText) return true;
      if (p.dataset.buttonList) {
        try {
          const list = JSON.parse(p.dataset.buttonList);
          if (Array.isArray(list) && list.includes(btnText)) return true;
        } catch (_) {
          if (p.dataset.buttonList === btnText) return true;
        }
      }
      return false;
    }

    function renderConnectors() {
      const edgesGroup = document.getElementById("edges-group");
      if (!edgesGroup) return;
      edgesGroup.innerHTML = "";
      labelsContainer.innerHTML = "";
      renderedEdgePaths.length = 0;
      removeTempTargetArrow();
      document.querySelectorAll(".card-edge-port").forEach(p => p.remove());

      // Dynamically size SVG layer to match graph bounds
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

      // Group edges by (from_node_id, to_node_id, is_back) to eliminate duplicate fans
      const bundles = new Map();
      for (const edge of rawData.edges) {
        if (edge.from_node_id === edge.to_node_id) continue;
        if (UTILITY_TARGETS.has(edge.to_node_id)) continue;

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
            edges: []
          });
        }
        bundles.get(bKey).edges.push(edge);
      }

      for (const bundle of bundles.values()) {
        const fromCard = nodeElements.get(bundle.from_node_id);
        const toCard = nodeElements.get(bundle.to_node_id);
        const fromPos = nodePositions.get(bundle.from_node_id);
        const toPos = nodePositions.get(bundle.to_node_id);
        if (!fromCard || !toCard || !fromPos || !toPos) continue;

        const firstEdge = bundle.edges[0];
        const btnEl = findButtonElForEdge(fromCard, firstEdge.button_text, firstEdge.callback_data);

        let strokeColor = "#38bdf8";
        let markerId = "url(#arrow-default)";

        if (bundle.status === "dead_end") {
          strokeColor = "#ef4444";
          markerId = "url(#arrow-dead)";
        } else if (bundle.is_back) {
          strokeColor = "#64748b";
          markerId = "url(#arrow-back)";
        } else if (btnEl) {
          if (btnEl.classList.contains("style-success")) { strokeColor = "#31b545"; markerId = "url(#arrow-green)"; }
          else if (btnEl.classList.contains("style-danger")) { strokeColor = "#df3f40"; markerId = "url(#arrow-red)"; }
          else if (btnEl.classList.contains("style-primary")) { strokeColor = "#2ea6ff"; markerId = "url(#arrow-blue)"; }
        }

        const toX = toPos.x + CARD_W / 2;
        const toY = toPos.y;
        let fromX = fromPos.x + CARD_W / 2;
        let fromY = fromPos.y + (fromCard.offsetHeight || CARD_H);
        let portDirection = "down";

        if (btnEl) {
          let cur = btnEl;
          let offLeft = 0;
          let offTop = 0;
          while (cur && cur !== fromCard) {
            offLeft += cur.offsetLeft;
            offTop += cur.offsetTop;
            cur = cur.offsetParent;
          }
          const bW = btnEl.offsetWidth || 140;
          const bH = btnEl.offsetHeight || 34;
          const btnCenterY = offTop + bH / 2;

          const rowEl = btnEl.closest(".tg-row");
          const rowButtons = rowEl ? Array.from(rowEl.querySelectorAll(".tg-btn")) : [btnEl];
          const btnIdxInRow = rowButtons.indexOf(btnEl);
          const isLeftCol = (rowButtons.length > 1 && btnIdxInRow === 0);
          const isRightCol = (rowButtons.length > 1 && btnIdxInRow === rowButtons.length - 1);

          const toCenterX = toPos.x + CARD_W / 2;
          const fromCardCenterX = fromPos.x + CARD_W / 2;
          const fromCardBottom = fromPos.y + (fromCard.offsetHeight || CARD_H);
          const isDirectlyBelow = (toY >= fromCardBottom - 50 && Math.abs(toCenterX - fromCardCenterX) <= CARD_W * 0.85);

          if (bundle.is_back || toY <= fromPos.y) {
            portDirection = "return";
            fromX = fromPos.x + CARD_W;
            fromY = fromPos.y + btnCenterY;
          } else if (isDirectlyBelow) {
            portDirection = "down";
            fromX = fromPos.x + (isLeftCol ? CARD_W * 0.35 : (isRightCol ? CARD_W * 0.65 : CARD_W * 0.5));
            fromY = fromCardBottom;
          } else if (toCenterX < fromCardCenterX - 30) {
            portDirection = "left";
            fromX = fromPos.x;
            fromY = fromPos.y + btnCenterY;
          } else if (toCenterX > fromCardCenterX + 30) {
            portDirection = "right";
            fromX = fromPos.x + CARD_W;
            fromY = fromPos.y + btnCenterY;
          } else {
            portDirection = "down";
            fromX = fromPos.x + offLeft + bW / 2;
            fromY = fromCardBottom;
          }

          const escBtnId = (typeof CSS !== "undefined" && typeof CSS.escape === "function")
            ? CSS.escape(btnEl.id)
            : String(btnEl.id).replace(/"/g, '\\"');
          let portEl = fromCard.querySelector(`.card-edge-port[data-btn-id="${escBtnId}"]`);
          if (!portEl) {
            portEl = document.createElement("div");
            portEl.className = `card-edge-port port-${portDirection}`;
            portEl.dataset.btnId = btnEl.id;
            portEl.style.color = strokeColor;
            portEl.style.backgroundColor = strokeColor;
            if (portDirection === "left" || portDirection === "right" || portDirection === "return") {
              portEl.style.top = `${btnCenterY}px`;
            } else if (portDirection === "down") {
              portEl.style.left = `${fromX - fromPos.x}px`;
            }
            fromCard.appendChild(portEl);
          }
        }

        const topPort = toCard.querySelector(".card-top-port");
        if (topPort && !bundle.is_back) {
          topPort.style.backgroundColor = strokeColor;
          topPort.style.color = strokeColor;
        }

        const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
        let d, midX, midY;
        const fromCardBottomY = fromPos.y + (fromCard.offsetHeight || CARD_H);

        if (portDirection === "return" || bundle.is_back || toY <= fromY) {
          const loop = Math.max(50, Math.min(120, Math.abs(toX - fromX) * 0.4));
          d = `M ${fromX} ${fromY} C ${fromX + loop} ${fromY}, ${toX - loop} ${toY - 50}, ${toX} ${toY}`;
          midX = (fromX + toX) / 2 + loop / 2;
          midY = (fromY + toY) / 2 - 25;
        } else if (portDirection === "left") {
          const cdx = Math.min(100, Math.max(35, Math.abs(fromX - toX) * 0.35));
          const cdy = Math.max(40, (toY - fromY) * 0.4);
          if (toX >= fromX && toY >= fromCardBottomY - 20) {
            d = `M ${fromX} ${fromY} C ${fromX - cdx} ${fromY}, ${fromX - cdx} ${fromCardBottomY + 20}, ${toX} ${toY}`;
          } else {
            d = `M ${fromX} ${fromY} C ${fromX - cdx} ${fromY}, ${toX} ${toY - cdy}, ${toX} ${toY}`;
          }
          midX = (fromX + toX) / 2 - cdx * 0.3;
          midY = (fromY + toY) / 2;
        } else if (portDirection === "right") {
          const cdx = Math.min(100, Math.max(35, Math.abs(toX - fromX) * 0.35));
          const cdy = Math.max(40, (toY - fromY) * 0.4);
          if (toX <= fromX && toY >= fromCardBottomY - 20) {
            d = `M ${fromX} ${fromY} C ${fromX + cdx} ${fromY}, ${fromX + cdx} ${fromCardBottomY + 20}, ${toX} ${toY}`;
          } else {
            d = `M ${fromX} ${fromY} C ${fromX + cdx} ${fromY}, ${toX} ${toY - cdy}, ${toX} ${toY}`;
          }
          midX = (fromX + toX) / 2 + cdx * 0.3;
          midY = (fromY + toY) / 2;
        } else {
          const dy = Math.max(35, (toY - fromY) * 0.5);
          d = `M ${fromX} ${fromY} C ${fromX} ${fromY + dy}, ${toX} ${toY - dy}, ${toX} ${toY}`;
          midX = (fromX + toX) / 2;
          midY = (fromY + toY) / 2;
        }

        path.setAttribute("d", d);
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

        // Edge Floating Label Pill
        if (showLabels && !bundle.is_back) {
          const pill = document.createElement("div");
          pill.className = "edge-label-pill";
          pill.style.left = `${midX}px`;
          pill.style.top = `${midY}px`;
          pill.style.borderColor = strokeColor;

          if (bundle.edges.length > 1) {
            const targetTitle = (rawData.nodes[bundle.to_node_id] ? rawData.nodes[bundle.to_node_id].title : bundle.to_node_id.replace(/^cb:/, ''));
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
      }
    }

    function showTempTargetArrow(fromId, btnText, callbackData = null, btnKind = null) {
      removeTempTargetArrow();
      if (btnKind === "url" || btnKind === "web_app" || btnKind === "other_inline") {
        return;
      }
      const matchingEdges = rawData.edges.filter(e => e.from_node_id === fromId);
      const edge = matchingEdges.find(e => edgeMatchesButton(e, btnText, callbackData, btnKind));
      if (!edge || !edge.to_node_id) return;
      const fromPos = nodePositions.get(edge.from_node_id);
      const toPos = nodePositions.get(edge.to_node_id);
      if (!fromPos || !toPos) return;

      const isUtil = UTILITY_TARGETS.has(edge.to_node_id);
      const isRet = isReturnOrCross(edge, fromPos, toPos);

      // Only draw dynamic arrow if the edge is hidden on canvas
      if (!isUtil && !isRet && !edge.is_back) return;
      if (isRet && showBackEdges) return; // already visible on canvas

      const fromCard = nodeElements.get(edge.from_node_id);
      const toCard = nodeElements.get(edge.to_node_id);
      if (!fromCard || !toCard) return;

      const toX = toPos.x + CARD_W / 2;
      const toY = toPos.y;

      let fromX = fromPos.x + CARD_W / 2;
      let fromY = fromPos.y + (fromCard.offsetHeight || CARD_H);
      const btnEl = findButtonElForEdge(fromCard, btnText, callbackData);
      if (btnEl) {
        let cur = btnEl;
        let offLeft = 0;
        let offTop = 0;
        while (cur && cur !== fromCard) {
          offLeft += cur.offsetLeft;
          offTop += cur.offsetTop;
          cur = cur.offsetParent;
        }
        const bH = btnEl.offsetHeight || 34;
        const btnCenterY = offTop + bH / 2;
        const rowEl = btnEl.closest(".tg-row");
        const rowButtons = rowEl ? Array.from(rowEl.querySelectorAll(".tg-btn")) : [btnEl];
        const btnIdxInRow = rowButtons.indexOf(btnEl);
        const isLeftCol = (rowButtons.length > 1 && btnIdxInRow === 0);
        const isRightCol = (rowButtons.length > 1 && btnIdxInRow === rowButtons.length - 1);
        const toCenterX = toPos.x + CARD_W / 2;
        const fromCardCenterX = fromPos.x + CARD_W / 2;
        const fromCardBottom = fromPos.y + (fromCard.offsetHeight || CARD_H);
        const isDirectlyBelow = (toY >= fromCardBottom - 50 && Math.abs(toCenterX - fromCardCenterX) <= CARD_W * 0.85);

        if (isDirectlyBelow) {
          fromX = fromPos.x + (isLeftCol ? CARD_W * 0.35 : (isRightCol ? CARD_W * 0.65 : CARD_W * 0.5));
          fromY = fromCardBottom;
        } else if (isLeftCol) {
          fromX = fromPos.x;
          fromY = fromPos.y + btnCenterY;
        } else if (isRightCol) {
          fromX = fromPos.x + CARD_W;
          fromY = fromPos.y + btnCenterY;
        } else {
          fromX = fromPos.x + offLeft + (btnEl.offsetWidth || 140) / 2;
          fromY = fromCardBottom;
        }
      }

      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      let d;
      if (toY <= fromY) {
        const loop = 80;
        d = `M ${fromX} ${fromY} C ${fromX - loop} ${fromY - 50}, ${toX + loop} ${toY + 50}, ${toX} ${toY}`;
      } else {
        const dy = Math.max(30, (toY - fromY) * 0.5);
        d = `M ${fromX} ${fromY} C ${fromX + 40} ${fromY + dy}, ${toX} ${toY - dy}, ${toX} ${toY}`;
      }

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
        const match = (p.dataset.from === fromId) && pathMatchesButton(p, btnText, callbackData, btnKind);
        if (match) {
          p.classList.add("highlighted");
          const targetCard = nodeElements.get(p.dataset.to);
          if (targetCard) targetCard.classList.add("highlighted");
        } else {
          p.classList.add("dimmed");
        }
      }
    }

    function resetEdgeHighlights() {
      for (const p of renderedEdgePaths) {
        p.classList.remove("highlighted", "dimmed");
      }
      document.querySelectorAll(".tg-card.highlighted").forEach(c => c.classList.remove("highlighted"));
    }

    function startConnectorRendering() {
      setTimeout(renderConnectors, 60);
      setTimeout(renderConnectors, 250);
      window.addEventListener("load", renderConnectors);
    }
