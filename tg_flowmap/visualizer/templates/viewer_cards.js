    function createCard(nodeId, node) {
      const pos = nodePositions.get(nodeId) || { x: 0, y: 0 };
      const card = document.createElement("div");
      card.className = "tg-card";
      const nodeType = getNodeType(nodeId, node);
      card.dataset.nodeType = nodeType;
      card.classList.add(`card-type-${nodeType}`);


      if (nodeId === "cmd:/start") card.classList.add("is-root-start");
      if (nodeId === "cb:menu") card.classList.add("is-hub-menu");
      if (nodeType === "popup") card.classList.add("is-utility-card");
      if (unvisited.includes(nodeId)) card.classList.add("is-orphan-card");
      card.id = `card-${nodeId}`;
      card.style.left = `${pos.x}px`;
      card.style.top = `${pos.y}px`;

      // Top Port for incoming arrows
      const topPort = document.createElement("div");
      topPort.className = "card-top-port";
      card.appendChild(topPort);

      // Card Header
      const header = document.createElement("div");
      header.className = "tg-card-header";
      const srcName = node.source_file ? node.source_file.split(/[/\\\\]/).pop() : "";
      const hasLine = node.line_number !== null && node.line_number !== undefined && node.line_number !== "";
      const lineStr = hasLine ? `:${escapeHtml(node.line_number)}` : "";

      let icon = "💬";
      let badgeHtml = "";
      if (nodeId === "cmd:/start") {
        icon = "⭐";
        badgeHtml = `<span class="badge-type badge-type-entry">⭐ Вход</span>`;
      } else if (nodeId === "cb:menu") {
        icon = "🏠";
        badgeHtml = `<span class="badge-type badge-type-hub">🏠 Меню</span>`;
      } else if (nodeType === "command") {
        icon = "⚡";
        badgeHtml = `<span class="badge-type badge-type-command">⚡ Команда</span>`;
      } else if (nodeType === "popup") {
        icon = "🔔";
        badgeHtml = `<span class="badge-type badge-type-popup">🔔 Всплывающее</span>`;
      } else if (nodeType === "callback") {
        icon = "🔘";
        badgeHtml = `<span class="badge-type badge-type-callback">🔘 Действие</span>`;
      } else {
        icon = "💬";
        badgeHtml = `<span class="badge-type badge-type-message">💬 Экран</span>`;
      }

      if (Array.isArray(node.aliases) && node.aliases.length > 0) {
        for (const alias of node.aliases) {
          if (typeof alias !== "string") continue;
          if (alias.startsWith("/") || alias.startsWith("cmd:/")) {
            const rawClean = alias.startsWith("cmd:/") ? alias.slice(4) : alias;
            const cleanCmd = escapeHtml(rawClean);
            badgeHtml += ` <span class="badge-type badge-type-command" title="Альтернативная команда вызова: ${cleanCmd}">⚡ ${cleanCmd}</span>`;
          }
        }
      }

      const cleanTitle = (node.title || "").replace(/^cb:/, "").replace(/^cmd:[/]*/, "/");
      const displayTitle = nodeType === "command"
        ? (nodeId.startsWith("cmd:/") ? nodeId.slice(4) : (nodeId.startsWith("cmd:") ? "/" + nodeId.slice(4) : cleanTitle))
        : cleanTitle;
      const safeTitle = escapeHtml(displayTitle);
      const safeSrcName = escapeHtml(srcName);

      header.innerHTML = `
        <div class="card-title-group">
          <span style="font-size:13px;">${icon}</span>
          <span class="card-screen-title" title="${safeTitle}">${safeTitle}</span>
          ${badgeHtml}
        </div>
        <div class="card-meta">${safeSrcName}${lineStr}</div>
      `;
      card.appendChild(header);

      // Message Body / Custom Box Mockup
      if (nodeType === "popup") {
        const body = document.createElement("div");
        body.className = "tg-card-body";
        body.innerHTML = `
          <div class="popup-modal-mockup">
            <div class="popup-modal-icon">🔔</div>
            <div class="popup-modal-content">
              <div class="popup-modal-title">Всплывающее окно</div>
              <div class="popup-modal-text">${formatMessageText(node.text_template || "Уведомление answerCallbackQuery")}</div>
            </div>
          </div>
          <div class="popup-modal-footer">
            <div class="popup-modal-btn">OK</div>
          </div>
        `;
        card.appendChild(body);
      } else if (nodeType === "command") {
        const body = document.createElement("div");
        body.className = "tg-card-body";
        const rawCmd = nodeId.startsWith("cmd:/") ? nodeId.slice(5) : (nodeId.startsWith("cmd:") ? nodeId.slice(4) : (node.title || nodeId).replace(/^[/]+/, ""));
        const cmdName = escapeHtml(rawCmd);
        body.innerHTML = `
          <div class="command-box">
            <div class="command-box-prompt"><code>/${cmdName}</code></div>
            <div class="command-box-text">${formatMessageText(node.text_template || "Команда Telegram-чата")}</div>
          </div>
        `;
        card.appendChild(body);
      } else if (nodeType === "callback" && (!node.keyboard || !node.keyboard.rows || !node.keyboard.rows.length)) {
        const body = document.createElement("div");
        body.className = "tg-card-body";
        const cbName = escapeHtml(nodeId.replace(/^cb:/, ''));
        body.innerHTML = `
          <div class="callback-action-box">
            <div class="callback-action-header">🔘 Действие: <code>${cbName}</code></div>
            <div class="callback-action-text">${formatMessageText(node.text_template || "Обрабатывает нажатие инлайн-кнопки")}</div>
          </div>
        `;
        card.appendChild(body);
      } else {
        const body = document.createElement("div");
        body.className = "tg-card-body";
        body.innerHTML = formatMessageText(node.text_template || "<i>(Пустой текст)</i>");
        card.appendChild(body);
      }

      // Keyboard with Colored Buttons
      if (node.keyboard && node.keyboard.rows && node.keyboard.rows.length) {
        const kbDiv = document.createElement("div");
        kbDiv.className = "tg-keyboard";
        const kbType = node.keyboard.keyboard_type || "inline";

        node.keyboard.rows.forEach((row, rowIdx) => {
          const rowDiv = document.createElement("div");
          rowDiv.className = "tg-row";

          row.forEach((btn, btnIdx) => {
            const btnEl = document.createElement("div");
            btnEl.className = "tg-btn";
            btnEl.id = `btn-${nodeId}-${rowIdx}-${btnIdx}`;
            btnEl.dataset.btnText = btn.text;
            if (btn.callback_data) btnEl.dataset.callbackData = btn.callback_data;

            // Color Class
            const btnStyle = getButtonColorClass(btn);
            if (btnStyle) btnEl.classList.add(btnStyle);

            const btnSpec = getButtonEdgeSpec(btn, kbType);
            btnEl.dataset.btnKind = btnSpec.kind;

            // Dead end
            const isDead = Boolean(btn.dead_end) || rawData.edges.some(e =>
              e.from_node_id === nodeId &&
              e.status === "dead_end" &&
              edgeMatchesButton(e, btn.text, btnSpec.data, btnSpec.kind)
            );
            if (isDead) {
              btnEl.classList.add("dead-end-btn");
              btnEl.title = btn.callback_data
                ? `❌ ТУПИК: коллбек '${btn.callback_data}' не найден!`
                : `❌ ТУПИК: кнопка '${btn.text}' не имеет обработчика!`;
            }

            let iconHtml = "";
            const customEmojiUrl = (rawData.custom_emojis && btn.icon_custom_emoji_id && rawData.custom_emojis[btn.icon_custom_emoji_id]);
            if (customEmojiUrl) {
              iconHtml = renderEmojiMarkup(customEmojiUrl, "icon");
            }

            btnEl.innerHTML = `<span>${iconHtml}${escapeHtml(btn.text)}</span>`;

            btnEl.addEventListener("mouseenter", () => {
              highlightEdgeBranch(nodeId, btn.text, btnSpec.data, btnSpec.kind);
              showTempTargetArrow(nodeId, btn.text, btnSpec.data, btnSpec.kind);
            });
            btnEl.addEventListener("mouseleave", () => {
              resetEdgeHighlights();
              removeTempTargetArrow();
            });
            btnEl.addEventListener("click", (e) => {
              e.stopPropagation();
              const edge = rawData.edges.find(e =>
                e.from_node_id === nodeId &&
                edgeMatchesButton(e, btn.text, btnSpec.data, btnSpec.kind)
              );
              if (edge && edge.to_node_id) {
                pulseEdgeBranch(nodeId, edge.to_node_id, btn.text, btnSpec.data, btnSpec.kind);
                focusOnCard(edge.to_node_id, 700);
              }
            });

            rowDiv.appendChild(btnEl);
          });

          kbDiv.appendChild(rowDiv);
        });

        card.appendChild(kbDiv);
      }

      setupCardDrag(card, header, nodeId);
      nodesContainer.appendChild(card);
      nodeElements.set(nodeId, card);
    }

    function setupCardDrag(card, handle, nodeId) {
      let dragStartX, dragStartY, cardStartX, cardStartY;

      const onMouseMove = (e) => {
        const dx = (e.clientX - dragStartX) / scale;
        const dy = (e.clientY - dragStartY) / scale;
        const newX = Math.round(cardStartX + dx);
        const newY = Math.round(cardStartY + dy);
        card.style.left = `${newX}px`;
        card.style.top = `${newY}px`;
        nodePositions.set(nodeId, { x: newX, y: newY });
        scheduleConnectors();
      };

      const onMouseUp = () => {
        window.removeEventListener("mousemove", onMouseMove);
        window.removeEventListener("mouseup", onMouseUp);
        window.removeEventListener("blur", onMouseUp);
      };

      handle.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        if (animFrameId) {
          cancelAnimationFrame(animFrameId);
          animFrameId = null;
        }
        dragStartX = e.clientX;
        dragStartY = e.clientY;
        const pos = nodePositions.get(nodeId);
        if (!pos) return;
        cardStartX = pos.x;
        cardStartY = pos.y;
        e.stopPropagation();

        window.addEventListener("mousemove", onMouseMove);
        window.addEventListener("mouseup", onMouseUp);
        window.addEventListener("blur", onMouseUp);
      });
    }

    function mountCards() {
      for (const [nodeId, node] of Object.entries(rawData.nodes)) {
        createCard(nodeId, node);
      }

      for (const fRoot of forestRoots) {
        refineTreeWithDomHeights(fRoot);
      }
      const realCmdMaxY = refineDeckWithDomHeights(cmdLayout, "zone-commands");
      const realUtilMaxY = refineDeckWithDomHeights(utilLayout, "zone-popups");
      const realRemStartY = Math.max(realCmdMaxY, realUtilMaxY) + 100;
      refineDeckWithDomHeights(remLayout, "zone-handlers", realRemStartY);
      snapshotInitialNodePositions();
    }

    function highlightCard(nodeId) {
      document.querySelectorAll(".tg-card.highlighted").forEach(c => c.classList.remove("highlighted"));
      const card = nodeElements.get(nodeId);
      if (card) card.classList.add("highlighted");
    }

    function focusOnCard(nodeId, duration = 650) {
      const pos = nodePositions.get(nodeId);
      if (!pos) return;
      highlightCard(nodeId);
      const targetPanX = window.innerWidth / 2 - (pos.x + CARD_W / 2) * scale;
      const targetPanY = window.innerHeight / 2 - (pos.y + 160) * scale;
      smoothFlyTo(targetPanX, targetPanY, scale, duration);
    }
