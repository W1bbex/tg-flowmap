    let scale = 0.8;
    let panX = window.innerWidth / 2 - 160;
    let panY = 60;
    let isPanning = false;
    let startX = 0;
    let startY = 0;
    let showLabels = true;
    let animFrameId = null;

    const CARD_W = 320;
    const CARD_H = 380;
    const nodePositions = new Map();
    const nodeElements = new Map();

    const viewport = document.getElementById("viewport");
    const world = document.getElementById("canvas-world");
    const svgLayer = document.getElementById("svg-layer");
    const labelsContainer = document.getElementById("edge-labels-container");
    const nodesContainer = document.getElementById("nodes-container");

    let isTransformPending = false;
    let isInteracting = false;

    function scheduleTransform(interacting = true) {
      if (interacting && !isInteracting) {
        isInteracting = true;
        world.style.willChange = "transform";
      }
      if (!isTransformPending) {
        isTransformPending = true;
        requestAnimationFrame(() => {
          updateTransform(isInteracting);
          isTransformPending = false;
        });
      }
    }

    function updateTransform(hardwareAccelerated = false) {
      const rx = Math.round(panX);
      const ry = Math.round(panY);
      if (hardwareAccelerated) {
        world.style.transform = `translate3d(${rx}px, ${ry}px, 0) scale(${scale})`;
      } else {
        world.style.willChange = "";
        world.style.transform = `translate(${rx}px, ${ry}px) scale(${scale})`;
        isInteracting = false;
      }
      if (scale < 0.25) {
        viewport.classList.add("zoomed-out");
      } else {
        viewport.classList.remove("zoomed-out");
      }
    }
    updateTransform(false);

    // Smooth Flying Animation Engine
    function smoothFlyTo(targetPanX, targetPanY, targetScale = scale, duration = 650) {
      if (animFrameId) {
        cancelAnimationFrame(animFrameId);
        animFrameId = null;
      }
      if (duration <= 0) {
        panX = targetPanX;
        panY = targetPanY;
        scale = targetScale;
        updateTransform(false);
        return;
      }

      const startPanX = panX;
      const startPanY = panY;
      const startScale = scale;
      const startTime = performance.now();

      function easeInOutCubic(t) {
        return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
      }

      function frame(now) {
        const elapsed = now - startTime;
        const p = Math.min(1.0, elapsed / duration);
        const ease = easeInOutCubic(p);

        panX = startPanX + (targetPanX - startPanX) * ease;
        panY = startPanY + (targetPanY - startPanY) * ease;
        scale = startScale + (targetScale - startScale) * ease;

        if (p < 1.0) {
          updateTransform(true);
          animFrameId = requestAnimationFrame(frame);
        } else {
          animFrameId = null;
          updateTransform(false);
        }
      }

      world.style.willChange = "transform";
      animFrameId = requestAnimationFrame(frame);
    }

    // Pan & Zoom
    viewport.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      if (animFrameId) {
        cancelAnimationFrame(animFrameId);
        animFrameId = null;
      }
      if (e.target.closest(".tg-card") || e.target.closest(".hud-controls") || e.target.closest(".edge-label-pill")) return;
      isPanning = true;
      startX = e.clientX - panX;
      startY = e.clientY - panY;
      viewport.classList.add("panning");
      world.style.willChange = "transform";
    });

    window.addEventListener("mousemove", (e) => {
      if (!isPanning) return;
      panX = e.clientX - startX;
      panY = e.clientY - startY;
      scheduleTransform(true);
    });

    const stopPanning = () => {
      if (isPanning) {
        isPanning = false;
        viewport.classList.remove("panning");
        updateTransform(false);
      }
    };
    window.addEventListener("mouseup", stopPanning);
    window.addEventListener("blur", stopPanning);

    let wheelStopTimer = null;
    viewport.addEventListener("wheel", (e) => {
      const cardBody = e.target && typeof e.target.closest === "function" ? e.target.closest(".tg-card-body") : null;
      if (cardBody && cardBody.scrollHeight > cardBody.clientHeight + 1) {
        const canScrollDown = e.deltaY > 0 && cardBody.scrollTop + cardBody.clientHeight < cardBody.scrollHeight - 1;
        const canScrollUp = e.deltaY < 0 && cardBody.scrollTop > 0;
        if (canScrollDown || canScrollUp) {
          return;
        }
      }
      e.preventDefault();
      if (animFrameId) {
        cancelAnimationFrame(animFrameId);
        animFrameId = null;
      }
      const zoomFactor = 1.15;
      const oldScale = scale;
      if (e.deltaY < 0) {
        scale = Math.min(2.5, scale * zoomFactor);
      } else {
        scale = Math.max(0.015, scale / zoomFactor);
      }
      const rect = viewport.getBoundingClientRect();
      const mouseX = e.clientX - rect.left;
      const mouseY = e.clientY - rect.top;
      panX = mouseX - (mouseX - panX) * (scale / oldScale);
      panY = mouseY - (mouseY - panY) * (scale / oldScale);
      scheduleTransform(true);
      if (wheelStopTimer) clearTimeout(wheelStopTimer);
      wheelStopTimer = setTimeout(() => {
        if (!isPanning && !animFrameId) {
          updateTransform(false);
        }
      }, 100);
    }, { passive: false });

    document.getElementById("btn-zoom-in").addEventListener("click", () => {
      const cx = ((viewport && viewport.clientWidth) || window.innerWidth) / 2;
      const cy = ((viewport && viewport.clientHeight) || window.innerHeight) / 2;
      const targetScale = Math.min(2.5, scale * 1.3);
      const ratio = targetScale / scale;
      const targetPanX = cx - (cx - panX) * ratio;
      const targetPanY = cy - (cy - panY) * ratio;
      smoothFlyTo(targetPanX, targetPanY, targetScale, 300);
    });
    document.getElementById("btn-zoom-out").addEventListener("click", () => {
      const cx = ((viewport && viewport.clientWidth) || window.innerWidth) / 2;
      const cy = ((viewport && viewport.clientHeight) || window.innerHeight) / 2;
      const targetScale = Math.max(0.015, scale / 1.3);
      const ratio = targetScale / scale;
      const targetPanX = cx - (cx - panX) * ratio;
      const targetPanY = cy - (cy - panY) * ratio;
      smoothFlyTo(targetPanX, targetPanY, targetScale, 300);
    });
    document.getElementById("btn-reset").addEventListener("click", () => centerOnStart(650));

    function centerOnStart(duration = 650) {
      let targetNodeId = "cmd:/start";
      if (!nodePositions.has(targetNodeId)) {
        targetNodeId = nodePositions.has("cb:menu") ? "cb:menu" : (nodePositions.keys().next().value || null);
      }
      const startPos = targetNodeId ? (nodePositions.get(targetNodeId) || { x: 0, y: 0 }) : { x: 0, y: 0 };
      const targetScale = 0.8;
      const viewW = (viewport && viewport.clientWidth) || window.innerWidth;
      const targetPanX = viewW / 2 - (startPos.x + CARD_W / 2) * targetScale;
      const targetPanY = 60 - startPos.y * targetScale;
      smoothFlyTo(targetPanX, targetPanY, targetScale, duration);
      if (targetNodeId) {
        highlightCard(targetNodeId);
      }
    }
