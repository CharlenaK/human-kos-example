import "./styles/app.css";
import { ALL_FACETS, FACET_LABELS, type FacetType, type LicenseBoundary, kosApi } from "./api";
import { installDiagnostics } from "./diagnostics";
import { KnowledgeWorldMap } from "./mapView";
import { connectMcpHost } from "./mcpHost";
import { initWorkbench } from "./workbenchView";

declare global {
  interface Window {
    openwebui?: {
      sendMessage?: (content: string) => void;
    };
  }
}

function escapeHtml(str: string): string {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg: string): void {
  const el = document.getElementById("kos-toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("is-hidden");
  window.setTimeout(() => el.classList.add("is-hidden"), 2800);
}

function updateComplianceBanner(boundary: LicenseBoundary): void {
  const banner = document.getElementById("compliance-banner");
  const badge = document.getElementById("compliance-badge");
  const text = document.getElementById("compliance-text");
  if (!banner || !badge || !text) return;

  if (boundary.local_only_triggered) {
    banner.classList.remove("is-hidden");
    badge.textContent = "LOCAL ONLY";
    badge.classList.add("is-error");
    text.textContent = boundary.summary;
  } else if (boundary.share_alike_triggered) {
    banner.classList.remove("is-hidden");
    badge.textContent = "CC BY-SA";
    badge.classList.remove("is-error");
    text.textContent = boundary.summary;
  } else {
    banner.classList.add("is-hidden");
  }
}

function resolveInitialTheme(): "light" | "dark" {
  const q = new URLSearchParams(window.location.search).get("theme");
  if (q === "dark" || q === "light") return q;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applyTheme(theme: "light" | "dark"): void {
  document.documentElement.dataset.theme = theme;
  const btn = document.getElementById("theme-toggle-btn");
  if (btn) {
    btn.textContent = theme === "dark" ? "切换浅色" : "切换深色";
  }
}

async function bootstrap(): Promise<void> {
  let currentTheme = resolveInitialTheme();
  applyTheme(currentTheme);

  const sigmaEl = document.getElementById("sigma-container") as HTMLElement;
  const liveStatusEl = document.getElementById("map-live-status") as HTMLElement | null;
  let lastFocusedBeforeDrawer: HTMLElement | null = null;
  let lastFocusedBeforeSearch: HTMLElement | null = null;

  // FEAT-9: screen-reader announcements for explicit keyboard actions only.
  // The viewport counter updates on every pan and would be too noisy live.
  function announce(message: string): void {
    if (!liveStatusEl) return;
    liveStatusEl.textContent = "";
    window.setTimeout(() => {
      liveStatusEl.textContent = message;
    }, 30);
  }
  const voronoiCanvas = document.getElementById("voronoi-canvas") as HTMLCanvasElement;
  const labelCanvas = document.getElementById("label-canvas") as HTMLCanvasElement;
  const counterEl = document.getElementById("viewport-counter") as HTMLElement;
  const drawerEl = document.getElementById("node-drawer") as HTMLElement;
  const drawerFacetRow = document.getElementById("drawer-facet-row") as HTMLElement;
  const drawerTitle = document.getElementById("drawer-title") as HTMLElement;
  const drawerSubtitle = document.getElementById("drawer-subtitle") as HTMLElement;
  const drawerBody = document.getElementById("drawer-body") as HTMLElement;

  let selectedNodeId: string | null = null;
  let selectedNodeLabel = "";
  let includeNegativeEdges = false;
  // The node whose 2-hop overlay is currently drawn, or null. Only one overlay exists at
  // a time: expanding another node replaces it and selecting another node clears it.
  let traversalNodeId: string | null = null;
  const expandBtn = document.getElementById("btn-expand-2hop") as HTMLButtonElement | null;

  const map = new KnowledgeWorldMap(
    sigmaEl,
    voronoiCanvas,
    labelCanvas,
    (nodeId) => void openInspector(nodeId),
    (statusText) => {
      counterEl.textContent = statusText;
    },
  );
  installDiagnostics(map);

  // MCP Apps guest handshake (BUG-01). Open WebUI mounts this page in a sandboxed
  // `srcdoc` iframe and waits 30 s for `ui/initialize`; without it the host prints
  // "App did not initialize" above a map that is rendering and fetching perfectly well.
  // Standalone `/map` has no parent frame, where the handshake is a no-op by design.
  connectMcpHost({
    appName: "human-kos-map",
    appVersion: "0.1.0",
    // The host is authoritative about its own theme, and it re-announces it on change.
    onHostContext: (ctx) => {
      if (ctx.theme !== "dark" && ctx.theme !== "light") return;
      currentTheme = ctx.theme;
      applyTheme(currentTheme);
      map.refreshTheme();
    },
  });

  // Theme toggle + Open WebUI parent postMessage theme sync
  document.getElementById("theme-toggle-btn")?.addEventListener("click", () => {
    currentTheme = currentTheme === "dark" ? "light" : "dark";
    applyTheme(currentTheme);
    map.refreshTheme();
  });

  window.addEventListener("message", (ev) => {
    const data = ev.data;
    if (data && typeof data === "object" && (data.theme === "dark" || data.theme === "light")) {
      currentTheme = data.theme;
      applyTheme(currentTheme);
      map.refreshTheme();
    }
  });

  // Tab switching
  const tabButtons = Array.from(document.querySelectorAll<HTMLButtonElement>(".kos-tab"));
  function activateTab(tabName: "map" | "workbench"): void {
    for (const btn of tabButtons) {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", String(active));
      btn.tabIndex = active ? 0 : -1;
    }
    document.getElementById("view-map")?.classList.toggle("is-active", tabName === "map");
    document.getElementById("view-workbench")?.classList.toggle("is-active", tabName === "workbench");
    if (tabName === "map") {
      window.requestAnimationFrame(() => map.refreshTheme());
    } else if (tabName === "workbench") {
      void workbench.refresh();
    }
  }

  for (const [index, btn] of tabButtons.entries()) {
    const tabName = (btn.dataset.tab as "map" | "workbench") || "map";
    btn.tabIndex = tabName === "map" ? 0 : -1;
    btn.addEventListener("click", () => activateTab(tabName));
    // WAI-ARIA tabs: Left/Right move between tabs, Home/End jump to the edges.
    btn.addEventListener("keydown", (ev) => {
      let nextIndex: number | null = null;
      if (ev.key === "ArrowRight") nextIndex = (index + 1) % tabButtons.length;
      else if (ev.key === "ArrowLeft") nextIndex = (index - 1 + tabButtons.length) % tabButtons.length;
      else if (ev.key === "Home") nextIndex = 0;
      else if (ev.key === "End") nextIndex = tabButtons.length - 1;
      if (nextIndex === null) return;
      ev.preventDefault();
      const nextBtn = tabButtons[nextIndex];
      activateTab((nextBtn.dataset.tab as "map" | "workbench") || "map");
      nextBtn.focus();
    });
  }

  // Build 5 Orthogonal Facet Filter Chips
  const activeFacets = new Set<FacetType>(ALL_FACETS);
  const facetBar = document.getElementById("facet-filter-bar") as HTMLElement;
  for (const facet of ALL_FACETS) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "kos-facet-chip is-active";
    chip.innerHTML = `<span class="kos-swatch" data-facet="${facet}"></span><span>${facet}</span>`;
    chip.setAttribute("aria-pressed", "true");
    chip.setAttribute("aria-label", `筛选分面 ${FACET_LABELS[facet]}`);
    chip.addEventListener("click", () => {
      if (activeFacets.has(facet)) {
        activeFacets.delete(facet);
        chip.classList.remove("is-active");
      } else {
        activeFacets.add(facet);
        chip.classList.add("is-active");
      }
      chip.setAttribute("aria-pressed", String(activeFacets.has(facet)));
      map.setFacets(activeFacets);
    });
    facetBar.appendChild(chip);
  }

  // LoD selector
  const lodBtns = Array.from(document.querySelectorAll<HTMLButtonElement>("#lod-selector [data-lod]"));
  for (const btn of lodBtns) {
    btn.setAttribute("aria-pressed", btn.classList.contains("is-active") ? "true" : "false");
    btn.addEventListener("click", () => {
      for (const b of lodBtns) {
        b.classList.remove("is-active");
        b.setAttribute("aria-pressed", "false");
      }
      btn.classList.add("is-active");
      btn.setAttribute("aria-pressed", "true");
      map.setZoomTier(Number(btn.dataset.lod || "1"));
    });
  }

  document.getElementById("toggle-voronoi")?.addEventListener("change", (ev) => {
    map.setShowVoronoi((ev.target as HTMLInputElement).checked);
  });

  document.getElementById("btn-reset-camera")?.addEventListener("click", () => {
    map.resetCamera();
    announce("视口已重置");
  });

  // FEAT-9: keyboard map navigation. The sigma container is the focus target, so
  // arrow keys pan the camera, +/- zoom, and 0/Home reset the viewport.
  const mapKeys = new Set(["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "+", "=", "-", "_", "0", "Home"]);
  sigmaEl.addEventListener("keydown", (ev) => {
    if (!mapKeys.has(ev.key)) return;
    ev.preventDefault();
    const step = ev.shiftKey ? 0.2 : 0.08;
    switch (ev.key) {
      case "ArrowLeft":
        map.panBy(-step, 0);
        announce("地图向左平移");
        break;
      case "ArrowRight":
        map.panBy(step, 0);
        announce("地图向右平移");
        break;
      case "ArrowUp":
        map.panBy(0, -step);
        announce("地图向上平移");
        break;
      case "ArrowDown":
        map.panBy(0, step);
        announce("地图向下平移");
        break;
      case "+":
      case "=":
        map.zoomBy(0.8);
        announce("地图放大");
        break;
      case "-":
      case "_":
        map.zoomBy(1.25);
        announce("地图缩小");
        break;
      case "0":
      case "Home":
        map.resetCamera();
        announce("视口已重置");
        break;
    }
  });
  sigmaEl.addEventListener("pointerdown", () => sigmaEl.focus({ preventScroll: true }));

  // On-demand extension mount/unmount chips.
  // The list comes from the running engine (`/v1/meta`), so every pack under
  // `human_kos_ext/` is reachable here, not just a hand-picked few.
  const extBar = document.getElementById("ext-pack-bar");
  const extAnchor = document.getElementById("btn-reset-camera");
  type MetaPayload = Awaited<ReturnType<typeof kosApi.getMeta>>;

  // Pack ids (`aat`, `cn_rel`) are storage keys, not names a reader can interpret.
  // The engine ships `pack_id -> 【中文全称（英文缩写）】`; fall back to the raw id only
  // if an unlabelled pack shows up, so a new pack is obviously unlabelled rather than
  // silently misnamed.
  function packLabel(meta: MetaPayload, packId: string): string {
    return meta.extension_labels?.[packId] || packId;
  }

  // The ShareAlike attribution notice is a STANDING row, never an append-only
  // toast: it is always present in the DOM and its text is re-derived from
  // `/v1/meta` on every render. Mounting or unmounting therefore only changes
  // the listed packs — the row cannot go stale after an unmount, and mounting a
  // second CC BY-SA pack cannot hide the first one.
  function renderShareAlikeMountNotice(meta: MetaPayload): void {
    const row = document.getElementById("ext-mount-notice");
    const listEl = document.getElementById("ext-mount-list");
    const packsEl = document.getElementById("ext-mount-packs");
    const hintEl = document.getElementById("ext-mount-hint");
    if (!row || !listEl || !packsEl || !hintEl) return;

    const attached = meta.attached_extensions || {};
    const saPacks = Object.keys(attached)
      .filter((packId) => attached[packId]?.share_alike)
      .sort();

    row.classList.toggle("is-active", saPacks.length > 0);
    listEl.textContent =
      saPacks.length > 0 ? "已挂载如下 CC BY-SA 扩展包：" : "已挂载如下 CC BY-SA 扩展包：无";

    // One mounted pack per list item — never a punctuation-joined sentence.
    packsEl.textContent = "";
    for (const packId of saPacks) {
      const item = document.createElement("li");
      item.textContent = packLabel(meta, packId);
      packsEl.appendChild(item);
    }
    packsEl.classList.toggle("is-hidden", saPacks.length === 0);

    hintEl.textContent =
      saPacks.length > 0
        ? "对外导出衍生结果时，应保留这些扩展包的 ShareAlike 署名声明。"
        : "对外导出衍生结果时，无需额外的 ShareAlike 署名声明。";
  }

  function renderExtensionBar(meta: MetaPayload): void {
    renderShareAlikeMountNotice(meta);
    // FEAT-16: the viewport and partition layers follow the mounted pack set.
    map.setMountedPacks(Object.keys(meta.attached_extensions || {}));
    if (!extBar) return;
    for (const stale of Array.from(extBar.querySelectorAll<HTMLButtonElement>("[data-ext]"))) {
      stale.remove();
    }
    const packs = meta.available_extensions || [];
    if (packs.length === 0) {
      const hint = document.createElement("span");
      hint.className = "kos-label-micro";
      hint.textContent = "未发现扩展包（把扩展包放到核心库同级的 human_kos_ext/ 后刷新）";
      extBar.insertBefore(hint, extAnchor);
      return;
    }
    for (const packId of packs) {
      const attached = meta.attached_extensions?.[packId];
      const label = packLabel(meta, packId);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "kos-chip-sm";
      btn.dataset.ext = packId;
      btn.textContent = attached?.share_alike ? `${label} · SA` : label;
      btn.title = packId;
      if (attached) btn.classList.add("is-active");
      btn.addEventListener("click", async () => {
        const mounted = btn.classList.contains("is-active");
        btn.disabled = true;
        try {
          if (mounted) {
            await kosApi.detachExtension(packId);
            showToast(`已卸载扩展包 ${label}`);
          } else {
            await kosApi.attachExtension(packId);
            showToast(`已按需挂载只读扩展包 ${label}`);
          }
          // Re-render the whole bar (and the standing ShareAlike notice) from
          // `/v1/meta` so chip state and the licence notice share one source of
          // truth and can never drift apart.
          renderExtensionBar(await kosApi.getMeta());
        } catch (err) {
          showToast(`扩展包操作失败：${String(err)}`);
        } finally {
          if (btn.isConnected) btn.disabled = false;
        }
      });
      extBar.insertBefore(btn, extAnchor);
    }
  }

  // Global 5-Facet Isolated Search
  const searchForm = document.getElementById("global-search-form") as HTMLFormElement;
  const searchInput = document.getElementById("global-search-input") as HTMLInputElement;
  const modeSelect = document.getElementById("global-mode-select") as HTMLSelectElement;
  const searchPopover = document.getElementById("search-popover") as HTMLElement;
  const searchBody = document.getElementById("search-results-body") as HTMLElement;

  document.getElementById("close-search-popover")?.addEventListener("click", () => closeSearchPopover());

  searchForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const q = searchInput.value.trim();
    if (!q) return;
    activateTab("map");
    try {
      const res = await kosApi.searchAll(q, (modeSelect.value as "hybrid" | "bm25") || "hybrid", 4);
      updateComplianceBanner(res.license_boundary);
      searchBody.innerHTML = "";
      for (const facet of ALL_FACETS) {
        const list = res.results[facet] || [];
        if (list.length === 0) continue;
        const sec = document.createElement("div");
        sec.className = "kos-facet-group";
        sec.innerHTML = `<div class="kos-facet-group-title"><span class="kos-swatch" data-facet="${facet}"></span><span>${FACET_LABELS[facet]}</span></div>`;
        for (const c of list) {
          const lbl = c.canonical_label_zh || c.canonical_label_en || c.node_id;
          const row = document.createElement("div");
          row.className = "kos-inner-row";
          row.innerHTML = `
            <div class="kos-inner-row-main">
              <span class="kos-row-label">${escapeHtml(lbl)}</span>
              <span class="kos-row-meta">${escapeHtml(c.breadcrumb_path)}</span>
              <span class="kos-code-id">${escapeHtml(c.node_id)} · ${escapeHtml(c.license_spdx)}</span>
            </div>
          `;
          row.tabIndex = 0;
          row.setAttribute("role", "button");
          row.setAttribute("aria-label", `${lbl}，${c.breadcrumb_path}`);
          row.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter" || ev.key === " ") {
              ev.preventDefault();
              row.click();
            }
          });
          row.addEventListener("click", () => {
            closeSearchPopover();
            map.focusNode({
              node_id: c.node_id,
              map_x: c.map_x,
              map_y: c.map_y,
              facet_type: c.facet_type,
              label: lbl,
            });
            void openInspector(c.node_id);
          });
          sec.appendChild(row);
        }
        searchBody.appendChild(sec);
      }
      if (!searchBody.hasChildNodes()) {
        searchBody.innerHTML = `<div class="kos-row-meta">五个正交分面均未检索到匹配概念。</div>`;
      }
      if (searchPopover.classList.contains("is-hidden") && document.activeElement instanceof HTMLElement) {
        lastFocusedBeforeSearch = document.activeElement;
      }
      searchPopover.classList.remove("is-hidden");
      searchBody.querySelector<HTMLElement>('[role="button"]')?.focus();
    } catch (err) {
      showToast(`检索失败：${String(err)}`);
    }
  });

  // Node Inspector Drawer
  async function openInspector(nodeId: string): Promise<void> {
    const wasHidden = drawerEl.classList.contains("is-hidden");
    if (wasHidden && document.activeElement instanceof HTMLElement) {
      lastFocusedBeforeDrawer = document.activeElement;
    }
    // The 2-hop overlay always describes the node in the drawer; moving to another node
    // retires the previous one instead of leaving two highlights on the map.
    if (traversalNodeId !== null && traversalNodeId !== nodeId) {
      map.clearTraversal();
      setExpandButtonState(null);
    }
    selectedNodeId = nodeId;
    drawerEl.classList.remove("is-hidden");
    if (wasHidden) {
      document.getElementById("close-drawer-btn")?.focus();
    }
    drawerTitle.textContent = "加载概念详情…";
    drawerSubtitle.textContent = nodeId;
    drawerBody.innerHTML = "";

    try {
      const data = await kosApi.getNode(nodeId, includeNegativeEdges);
      const n = data.node;
      updateComplianceBanner(data.license_boundary);

      const primaryLabel = n.canonical_label_zh || n.canonical_label_en || n.node_id;
      selectedNodeLabel = primaryLabel;

      drawerFacetRow.innerHTML = `
        <span class="kos-swatch" data-facet="${n.facet_type}"></span>
        <span class="kos-badge-neutral">${escapeHtml(n.facet_type)}</span>
        <span class="kos-badge-neutral ${n.dist_tier === "dist_ext_sa" ? "kos-badge-warn" : "kos-badge-ok"}">${escapeHtml(n.license_spdx)}</span>
      `;
      drawerTitle.textContent = primaryLabel;
      drawerSubtitle.textContent = n.canonical_label_en && n.canonical_label_zh ? n.canonical_label_en : n.node_id;

      const icPct = Math.min(100, Math.round((n.info_content / 8) * 100));
      const nbrRows = data.neighbors
        .slice(0, 12)
        .map((e) => {
          const nl = e.neighbor_label_zh || e.neighbor_label_en || e.neighbor_id;
          const badgeCls = e.polarity < 0 ? "kos-badge-error" : "";
          return `
            <div class="kos-inner-row" data-jump-node="${escapeHtml(e.neighbor_id)}">
              <div class="kos-inner-row-main">
                <span class="kos-row-label">${escapeHtml(nl)}</span>
                <span class="kos-code-id">${escapeHtml(e.relation_type)} · w=${e.weight.toFixed(2)} · IC ${e.neighbor_info_content.toFixed(2)}</span>
              </div>
              <span class="kos-badge-neutral ${badgeCls}">${e.polarity < 0 ? "负边" : e.direction}</span>
            </div>
          `;
        })
        .join("");

      drawerBody.innerHTML = `
        <div>
          <div class="kos-label-micro">面包屑路径</div>
          <div class="kos-row-meta">${escapeHtml(n.breadcrumb_path)}</div>
        </div>
        <div>
          <div class="kos-label-micro">信息量 IC = ${n.info_content.toFixed(2)} · LoD T${n.min_zoom_tier} · (${n.map_x.toFixed(0)}, ${n.map_y.toFixed(0)})</div>
          <div class="kos-ic-track"><div class="kos-ic-fill" style="width:${icPct}%"></div></div>
        </div>
        ${
          n.definition_summary
            ? `<div><div class="kos-label-micro">定义摘要</div><div class="kos-row-meta">${escapeHtml(n.definition_summary)}</div></div>`
            : ""
        }
        <label class="kos-toggle-inline">
          <input type="checkbox" id="drawer-neg-toggle" ${includeNegativeEdges ? "checked" : ""} />
          <span>包含负边（polarity = -1，默认关闭）</span>
        </label>
        <div>
          <div class="kos-label-micro">1 跳邻居（IC ≥ 1.5，已防根坍缩 · ${data.neighbors.length}）</div>
          <div class="kos-stack-list">${nbrRows || '<div class="kos-row-meta">当前门禁下无相邻边。</div>'}</div>
        </div>
        <div>
          <div class="kos-label-micro">Provenance 溯源</div>
          <div class="kos-code-id">${escapeHtml(n.source_id)} · ${escapeHtml(n.license_spdx)} · ${escapeHtml(n.dist_tier)}</div>
        </div>
      `;

      drawerBody.querySelector("#drawer-neg-toggle")?.addEventListener("change", (ev) => {
        includeNegativeEdges = (ev.target as HTMLInputElement).checked;
        if (selectedNodeId) void openInspector(selectedNodeId);
      });

      for (const el of Array.from(drawerBody.querySelectorAll<HTMLElement>("[data-jump-node]"))) {
        el.tabIndex = 0;
        el.setAttribute("role", "button");
        el.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            el.click();
          }
        });
        el.addEventListener("click", () => {
          const targetId = el.dataset.jumpNode;
          if (targetId) void openInspector(targetId);
        });
      }
    } catch (err) {
      drawerBody.innerHTML = `<div class="kos-row-meta">加载失败：${escapeHtml(String(err))}</div>`;
    }
  }

  function closeDrawer(): void {
    if (drawerEl.classList.contains("is-hidden")) return;
    drawerEl.classList.add("is-hidden");
    if (lastFocusedBeforeDrawer?.isConnected) lastFocusedBeforeDrawer.focus();
  }

  function closeSearchPopover(): void {
    if (searchPopover.classList.contains("is-hidden")) return;
    searchPopover.classList.add("is-hidden");
    if (lastFocusedBeforeSearch?.isConnected) lastFocusedBeforeSearch.focus();
  }

  document.getElementById("close-drawer-btn")?.addEventListener("click", () => closeDrawer());

  window.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if (!searchPopover.classList.contains("is-hidden")) {
      closeSearchPopover();
      return;
    }
    closeDrawer();
  });

  // 2-hop expansion is a toggle: the same button cancels it, and expanding a second node
  // replaces the first rather than stacking another overlay on the map.
  function setExpandButtonState(nodeId: string | null): void {
    traversalNodeId = nodeId;
    if (!expandBtn) return;
    expandBtn.textContent = nodeId ? "取消展开 (2-hop)" : "沿边展开 (2-hop)";
    expandBtn.classList.toggle("is-active", nodeId !== null);
    expandBtn.setAttribute("aria-pressed", nodeId ? "true" : "false");
  }

  expandBtn?.addEventListener("click", async () => {
    if (!selectedNodeId) return;
    if (traversalNodeId === selectedNodeId) {
      map.clearTraversal();
      setExpandButtonState(null);
      showToast("已取消沿边展开");
      return;
    }
    try {
      const sub = await kosApi.traverse([selectedNodeId], 2, includeNegativeEdges);
      map.overlayTraversal(sub);
      setExpandButtonState(selectedNodeId);
      updateComplianceBanner(sub.license_boundary);
      showToast(`已在地图高亮 ${sub.nodes.length} 节点 / ${sub.edges.length} 边（2-hop）`);
    } catch (err) {
      showToast(`沿边展开失败：${String(err)}`);
    }
  });

  document.getElementById("btn-explore-chat")?.addEventListener("click", async () => {
    if (!selectedNodeId) return;
    const prompt = `/attach 围绕概念「${selectedNodeLabel}」(${selectedNodeId}) 展开跨领域探索，请结合其相邻节点给出问题切入点。`;
    if (typeof window.openwebui?.sendMessage === "function") {
      window.openwebui.sendMessage(prompt);
      showToast("已通过 Open WebUI 回调发起新探索对话。");
      return;
    }
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({ type: "openwebui:sendMessage", content: prompt, nodeId: selectedNodeId }, "*");
      showToast("已向宿主窗口发送探索指令。");
      return;
    }
    try {
      await navigator.clipboard.writeText(prompt);
      showToast("已复制探索提示词到剪贴板。");
    } catch {
      showToast(prompt);
    }
  });

  // Init Workbench Tab (T3.7)
  const workbench = initWorkbench({
    onFocusNodeOnMap: (node) => {
      activateTab("map");
      map.focusNode(node);
      void openInspector(node.node_id);
    },
    onComplianceUpdate: updateComplianceBanner,
    onToast: showToast,
  });

  // Meta handshake + initial map render
  try {
    const meta = await kosApi.getMeta();
    const badge = document.getElementById("meta-badge");
    if (badge) {
      badge.textContent = `L1 v${meta.meta.schema_version} · ${meta.meta.core_node_count.toLocaleString()} 节点`;
    }
    renderExtensionBar(meta);
  } catch {
    showToast("连接 kos-engine API 失败，请确认本地服务已启动。");
  }

  await map.init();
}

void bootstrap();
