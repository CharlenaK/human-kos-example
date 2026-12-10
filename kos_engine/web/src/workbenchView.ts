import { ALL_FACETS, FACET_LABELS, type FacetCandidate, type FacetType, type LicenseBoundary, kosApi } from "./api";

export interface WorkbenchCallbacks {
  onFocusNodeOnMap: (node: { node_id: string; map_x: number; map_y: number; facet_type: FacetType; label: string }) => void;
  onComplianceUpdate: (boundary: LicenseBoundary) => void;
  onToast: (msg: string) => void;
}

export function initWorkbench(cb: WorkbenchCallbacks): { refresh: () => Promise<void> } {
  const titleInput = document.getElementById("attach-title") as HTMLInputElement;
  const textInput = document.getElementById("attach-text") as HTMLTextAreaElement;
  const proposeBtn = document.getElementById("btn-propose-attach") as HTMLButtonElement;
  const confirmBtn = document.getElementById("btn-confirm-attach") as HTMLButtonElement;
  const proposalBox = document.getElementById("attach-proposal-box") as HTMLElement;

  const serendipityBtn = document.getElementById("btn-run-serendipity") as HTMLButtonElement;
  const serendipityOut = document.getElementById("serendipity-output") as HTMLElement;

  const refreshBtn = document.getElementById("btn-refresh-bridge") as HTMLButtonElement;
  const collectionsOut = document.getElementById("collections-output") as HTMLElement;
  const sessionsOut = document.getElementById("sessions-output") as HTMLElement;

  const cherryPathInput = document.getElementById("cherry-path-input") as HTMLInputElement;
  const cherryDryRun = document.getElementById("cherry-dryrun-check") as HTMLInputElement;
  const cherryBtn = document.getElementById("btn-import-cherry") as HTMLButtonElement;
  const cherryOut = document.getElementById("cherry-import-output") as HTMLElement;

  const selectedBindings = new Map<string, { facet_type: FacetType; node_id: string; pack_id: string; confidence: number }>();

  // The collection list is a *complete* ledger: every anchor gets a row. The first page
  // keeps the card scannable, `collectionsExpanded` asks for the full set (at most 5
  // anchors per one of the 500 sessions the engine materialises), and the summary line
  // always reports the untouched total so no anchor can silently disappear.
  const COLLECTIONS_PAGE = 50;
  const COLLECTIONS_ALL = 5000;
  let collectionsExpanded = false;

  function syncConfirmBtn(): void {
    confirmBtn.disabled = selectedBindings.size === 0;
  }

  function renderProposal(byFacet: Record<FacetType, FacetCandidate[]>): void {
    selectedBindings.clear();
    syncConfirmBtn();
    proposalBox.innerHTML = "";

    for (const facet of ALL_FACETS) {
      const cands = byFacet[facet] || [];
      const group = document.createElement("div");
      group.className = "kos-facet-group";

      const head = document.createElement("div");
      head.className = "kos-facet-group-title";
      head.innerHTML = `<span class="kos-swatch" data-facet="${facet}"></span><span>${FACET_LABELS[facet]} (${cands.length})</span>`;
      group.appendChild(head);

      if (cands.length === 0) {
        const empty = document.createElement("div");
        empty.className = "kos-row-meta";
        empty.textContent = "该分面暂无匹配候选。";
        group.appendChild(empty);
      } else {
        for (const c of cands) {
          const row = document.createElement("label");
          row.className = "kos-inner-row";

          const left = document.createElement("div");
          left.className = "kos-inner-row-main";
          const lbl = c.canonical_label_zh || c.canonical_label_en || c.node_id;
          left.innerHTML = `
            <span class="kos-row-label">${escapeHtml(lbl)}</span>
            <span class="kos-row-meta">${escapeHtml(c.breadcrumb_path)}</span>
            <span class="kos-code-id">${escapeHtml(c.node_id)} · IC ${c.info_content.toFixed(2)} · ${escapeHtml(c.license_spdx)}</span>
          `;

          const chk = document.createElement("input");
          chk.type = "checkbox";
          chk.addEventListener("change", () => {
            const key = `${facet}:${c.node_id}`;
            if (chk.checked) {
              selectedBindings.set(key, {
                facet_type: facet,
                node_id: c.node_id,
                pack_id: c.pack_id || "core",
                confidence: Math.min(1, Math.max(0.5, c.fused_score * 25 + 0.5)),
              });
            } else {
              selectedBindings.delete(key);
            }
            syncConfirmBtn();
          });

          row.appendChild(left);
          row.appendChild(chk);
          group.appendChild(row);
        }
      }
      proposalBox.appendChild(group);
    }
  }

  proposeBtn.addEventListener("click", async () => {
    const query = `${titleInput.value} ${textInput.value}`.trim();
    if (!query) {
      cb.onToast("请输入会话标题或内容后再生成五维候选。");
      return;
    }
    proposeBtn.disabled = true;
    proposeBtn.textContent = "检索五维候选中…";
    try {
      const prop = await kosApi.proposeAttach(query, "hybrid");
      renderProposal(prop.candidates_by_facet);
      cb.onComplianceUpdate(prop.license_boundary);
      cb.onToast("已生成五维隔离候选池，请勾选后确认挂载。");
    } catch (err) {
      cb.onToast(`生成候选失败：${String(err)}`);
    } finally {
      proposeBtn.disabled = false;
      proposeBtn.textContent = "生成五维候选";
    }
  });

  confirmBtn.addEventListener("click", async () => {
    if (selectedBindings.size === 0) return;
    confirmBtn.disabled = true;
    try {
      const title = titleInput.value.trim() || "未命名探索会话";
      const content = textInput.value.trim() || title;
      const res = await kosApi.confirmAttach({
        session: {
          source_client: "kos_workbench",
          external_session_id: `wb-${Date.now()}`,
          title,
          content_text: content,
        },
        bindings: Array.from(selectedBindings.values()),
      });
      cb.onComplianceUpdate(res.license_boundary);
      cb.onToast(`已挂载 ${res.applied_bindings.length} 个五维锚点至 DB III（${res.session.session_uid}）。`);
      await refreshBridge();
    } catch (err) {
      cb.onToast(`挂载失败：${String(err)}`);
    } finally {
      syncConfirmBtn();
    }
  });

  serendipityBtn.addEventListener("click", async () => {
    serendipityBtn.disabled = true;
    try {
      const brf = await kosApi.runSerendipity();
      cb.onComplianceUpdate(brf.license_boundary);
      serendipityOut.innerHTML = "";
      if (brf.items.length === 0) {
        serendipityOut.innerHTML = `<div class="kos-row-meta">当前 DB III 尚无种子映射，请先完成一次 /attach 挂载。</div>`;
      } else {
        for (const it of brf.items) {
          const row = document.createElement("div");
          row.className = "kos-inner-row";
          row.innerHTML = `
            <div class="kos-inner-row-main">
              <div class="kos-drawer-eyebrow">
                <span class="kos-swatch" data-facet="${it.target_facet_type}"></span>
                <span class="kos-row-label">${escapeHtml(it.target_label)}</span>
                <span class="kos-badge-neutral">score ${it.score.toFixed(2)}</span>
                <span class="kos-badge-neutral">UCB +${it.ucb_bonus.toFixed(2)}</span>
              </div>
              <span class="kos-row-meta">${escapeHtml(it.rationale)}</span>
              <span class="kos-code-id">${escapeHtml(it.target_breadcrumb)} · ${escapeHtml(it.license_spdx)}</span>
            </div>
          `;
          row.addEventListener("click", () => {
            cb.onFocusNodeOnMap({
              node_id: it.target_node_id,
              map_x: it.map_x,
              map_y: it.map_y,
              facet_type: it.target_facet_type,
              label: it.target_label,
            });
          });
          serendipityOut.appendChild(row);
        }
      }
      cb.onToast(`已生成受控漫游简报（${brf.items.length} 条拓扑推荐）。`);
    } catch (err) {
      cb.onToast(`简报生成失败：${String(err)}`);
    } finally {
      serendipityBtn.disabled = false;
    }
  });

  async function refreshBridge(): Promise<void> {
    try {
      const limit = collectionsExpanded ? COLLECTIONS_ALL : COLLECTIONS_PAGE;
      const [cols, sessions, health, meta] = await Promise.all([
        kosApi.getCollections(limit),
        kosApi.getSessions(),
        kosApi.getHealth().catch(() => null),
        kosApi.getMeta().catch(() => null),
      ]);
      // A mapping can outlive its extension mount: the pack is detached, so the node is no
      // longer resolvable on the map (only the core-embedded subset stays). Say so instead
      // of leaving the user to conclude the detach failed.
      const mountedPacks = new Set<string>(["core", ...Object.keys(meta?.attached_extensions || {})]);
      const packIsMounted = (packId?: string): boolean => {
        const pack = packId || "core";
        return pack === "core" || mountedPacks.has(pack);
      };

      collectionsOut.innerHTML = "";
      if (cols.total === 0) {
        collectionsOut.innerHTML = `<div class="kos-row-meta">暂无动态专题集合。</div>`;
      } else {
        const unmountedAnchors = cols.items.filter((c) => !packIsMounted(c.pack_id)).length;
        const summary = document.createElement("div");
        summary.className = "kos-row-meta";
        summary.textContent =
          (cols.items.length < cols.total
            ? `共 ${cols.total} 个锚点，当前显示前 ${cols.items.length} 个（五个分面全部纳入）。`
            : `共 ${cols.total} 个锚点（五个分面全部纳入）。`) +
          (unmountedAnchors > 0
            ? ` 其中 ${unmountedAnchors} 个锚点所属扩展包当前未挂载（仅账本可见）。`
            : "");
        collectionsOut.appendChild(summary);

        for (const col of cols.items) {
          const mounted = packIsMounted(col.pack_id);
          const el = document.createElement("div");
          el.className = "kos-inner-row";
          el.innerHTML = `
            <div class="kos-inner-row-main">
              <div class="kos-drawer-eyebrow">
                <span class="kos-swatch" data-facet="${col.facet_type}"></span>
                <span class="kos-row-label">${escapeHtml(col.anchor_label)}</span>
                <span class="kos-badge-neutral">${col.session_count} 会话</span>
                ${
                  mounted
                    ? ""
                    : `<span class="kos-badge-neutral kos-badge-warn" title="扩展包 ${escapeHtml(col.pack_id || "")} 当前未挂载，地图上无法打开该锚点">${escapeHtml(col.pack_id || "")} 未挂载</span>`
                }
              </div>
              <span class="kos-code-id">${col.facet_type} · ${escapeHtml(col.anchor_node_id)} · 有效激活 ${col.effective_activation.toFixed(2)}</span>
            </div>
            <span class="kos-heat-cell" title="有效激活度"></span>
          `;
          collectionsOut.appendChild(el);
        }

        if (cols.total > COLLECTIONS_PAGE) {
          const footer = document.createElement("div");
          footer.className = "kos-hud-row";
          const expandBtn = document.createElement("button");
          expandBtn.type = "button";
          expandBtn.className = "kos-btn kos-btn-secondary";
          expandBtn.textContent = collectionsExpanded
            ? `收起至前 ${COLLECTIONS_PAGE} 个锚点`
            : `显示全部 ${cols.total} 个锚点`;
          expandBtn.setAttribute("aria-expanded", String(collectionsExpanded && cols.items.length >= cols.total));
          expandBtn.addEventListener("click", () => {
            collectionsExpanded = !collectionsExpanded;
            void refreshBridge();
          });
          footer.appendChild(expandBtn);
          collectionsOut.appendChild(footer);
        }
      }

      sessionsOut.innerHTML = "";
      if (sessions.length === 0) {
        sessionsOut.innerHTML = `<div class="kos-row-meta">DB III 当前为干净状态（0 条会话）。</div>`;
      } else {
        for (const s of sessions) {
          sessionsOut.appendChild(renderSessionRow(s, packIsMounted));
        }
        const dangling = sessions.filter((s) => Boolean(s.dangling_at));
        if (dangling.length > 0) {
          sessionsOut.appendChild(renderPurgeRow(dangling.length));
        }
        const totalSessions = health?.bridge_stats?.sessions ?? sessions.length;
        if (totalSessions > sessions.length) {
          const note = document.createElement("div");
          note.className = "kos-row-meta";
          note.textContent = `仅列出最近 ${sessions.length} 条会话，DB III 共 ${totalSessions} 条。`;
          sessionsOut.appendChild(note);
        }
      }
    } catch (err) {
      cb.onToast(`刷新账本失败：${String(err)}`);
    }
  }

  /** One DB III session card with a two-step, in-place delete confirmation. */
  function renderSessionRow(
    s: {
      session_uid: string;
      source_client: string;
      title: string;
      dangling_at?: string | null;
      mappings: Array<{
        facet_type: FacetType;
        canonical_label: string;
        pack_id?: string;
        breadcrumb_path?: string;
      }>;
    },
    packIsMounted: (packId?: string) => boolean,
  ): HTMLElement {
    const el = document.createElement("div");
    el.className = "kos-inner-row";
    // The mapping badge carries the pack + breadcrumb in its tooltip: a detach removes the
    // extension node from the map while the ledger row (correctly) remains.
    const tags = s.mappings
      .map((m) => {
        const pack = m.pack_id || "core";
        const missing = !packIsMounted(pack);
        const cls = missing ? "kos-badge-neutral kos-badge-warn" : "kos-badge-neutral";
        const hint = `${missing ? `所属扩展包 ${pack} 当前未挂载；` : ""}面包屑：${m.breadcrumb_path || "无"}`;
        return `<span class="${cls}" title="${escapeHtml(hint)}">${escapeHtml(m.facet_type)}: ${escapeHtml(m.canonical_label)}${
          missing ? ` · ${escapeHtml(pack)} 未挂载` : ""
        }</span>`;
      })
      .join(" ");
    const danglingBadge = s.dangling_at
      ? `<span class="kos-badge-neutral" title="源客户端已报告该会话被删除，或临时会话（temporary:/local:）已超过 TTL">源会话已删除</span>`
      : "";

    const main = document.createElement("div");
    main.className = "kos-inner-row-main";
    main.innerHTML = `
      <span class="kos-row-label">${escapeHtml(s.title)}</span>
      <span class="kos-code-id">${escapeHtml(s.source_client)} · ${escapeHtml(s.session_uid)}</span>
      <div class="kos-hud-row">${danglingBadge}${tags || '<span class="kos-row-meta">尚未挂载分面</span>'}</div>
    `;

    let armed = false;
    const deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "kos-btn kos-btn-secondary";
    deleteBtn.textContent = "删除";
    deleteBtn.title = `从 DB III 删除该会话及其 ${s.mappings.length} 个五维锚点`;
    deleteBtn.addEventListener("click", async () => {
      if (!armed) {
        // First click only arms the action: no dialog, no accidental data loss.
        armed = true;
        deleteBtn.textContent = "确认删除";
        cb.onToast(
          `再点一次「确认删除」：将从 DB III 移除该会话与 ${s.mappings.length} 个五维锚点（源会话不受影响）。`,
        );
        window.setTimeout(() => {
          if (!armed) return;
          armed = false;
          deleteBtn.textContent = "删除";
        }, 8000);
        return;
      }
      armed = false;
      deleteBtn.disabled = true;
      try {
        const res = await kosApi.deleteSession(s.session_uid);
        cb.onToast(
          res.deleted
            ? `已从 DB III 删除会话，回收 ${res.mappings_removed} 条锚点。`
            : "该会话已不存在（幂等删除）。",
        );
        await refreshBridge();
      } catch (err) {
        deleteBtn.disabled = false;
        deleteBtn.textContent = "删除";
        cb.onToast(`删除失败：${String(err)}`);
      }
    });

    el.appendChild(main);
    el.appendChild(deleteBtn);
    return el;
  }

  /** Bulk purge for sessions whose source conversation is already gone. */
  function renderPurgeRow(count: number): HTMLElement {
    const row = document.createElement("div");
    row.className = "kos-inner-row";
    const main = document.createElement("div");
    main.className = "kos-inner-row-main";
    main.innerHTML = `<span class="kos-row-meta">${count} 条会话的源对话已删除，可确认后一并清理。</span>`;
    let armed = false;
    const purgeBtn = document.createElement("button");
    purgeBtn.type = "button";
    purgeBtn.className = "kos-btn kos-btn-secondary";
    purgeBtn.textContent = "清理待确认";
    purgeBtn.addEventListener("click", async () => {
      if (!armed) {
        armed = true;
        purgeBtn.textContent = "确认清理";
        cb.onToast(`再点一次「确认清理」：将删除 ${count} 条 dangling 会话及其锚点，并回收独占激活度。`);
        window.setTimeout(() => {
          if (!armed) return;
          armed = false;
          purgeBtn.textContent = "清理待确认";
        }, 8000);
        return;
      }
      armed = false;
      purgeBtn.disabled = true;
      try {
        const res = await kosApi.purgeDangling();
        cb.onToast(`已清理 ${res.purged} 条 dangling 会话，回收 ${res.mappings_removed} 条锚点。`);
        await refreshBridge();
      } catch (err) {
        purgeBtn.disabled = false;
        purgeBtn.textContent = "清理待确认";
        cb.onToast(`清理失败：${String(err)}`);
      }
    });
    row.appendChild(main);
    row.appendChild(purgeBtn);
    return row;
  }

  refreshBtn.addEventListener("click", () => void refreshBridge());

  cherryBtn.addEventListener("click", async () => {
    const path = cherryPathInput.value.trim();
    if (!path) {
      cb.onToast("请先显式填写备份文件路径；工具不会自动扫描本机目录。");
      return;
    }
    cherryBtn.disabled = true;
    try {
      const res = await kosApi.importCherry(path, cherryDryRun.checked);
      cherryOut.innerHTML = `
        <div class="kos-inner-row">
          <div class="kos-inner-row-main">
            <span class="kos-row-label">${res.dry_run ? "Dry-Run 预览结果" : "导入完成"}（共 ${res.total_seen} 条）</span>
            <span class="kos-row-meta">新增 ${res.inserted_count} · 更新 ${res.updated_count} · 跳过重复 ${res.skipped_count} · 密钥过滤 ${res.private_filtered_count}</span>
            <span class="kos-code-id">receipt: ${escapeHtml(res.receipt_id)}</span>
          </div>
        </div>
      `;
      if (!res.dry_run) {
        await refreshBridge();
      }
      cb.onToast(res.dry_run ? "Cherry Studio Dry-Run 预览完成。" : "Cherry Studio 备份导入完成。");
    } catch (err) {
      cb.onToast(`导入失败：${String(err)}`);
    } finally {
      cherryBtn.disabled = false;
    }
  });

  return { refresh: refreshBridge };
}

function escapeHtml(str: string): string {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
