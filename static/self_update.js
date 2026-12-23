"use strict";
(() => {
  const rail = document.querySelector(".rail");
  if (!rail) return;

  const getCsrf = () =>
    rail.dataset.csrf ||
    document.body.dataset.csrf ||
    document.querySelector('input[name="csrf"]')?.value ||
    "";

  const toast = (msg, tone = "info") => {
    if (typeof window.dmToast === "function") window.dmToast(msg, tone);
  };

  let state = null;
  let pollTimer = null;
  let reconnectTimer = null;
  let reconnectStartedAt = 0;
  let cardMinimized = false;
  let modal = null;
  let busyAction = false;
  let savingPrefs = false;
  let mutationSeq = 0;
  let draftPrefs = null;

  async function apiGet(path) {
    const res = await fetch(path, {
      headers: { "X-Requested-With": "XMLHttpRequest" },
      cache: "no-store",
    });
    const data = await res.json().catch(() => null);
    if (!res.ok || !data) throw new Error(data?.message || "获取面板更新状态失败");
    return data;
  }

  async function apiPost(path, params = {}) {
    const body = new URLSearchParams(params);
    body.set("csrf", getCsrf());
    const res = await fetch(path, {
      method: "POST",
      body,
      headers: { "X-Requested-With": "XMLHttpRequest" },
      cache: "no-store",
    });
    const data = await res.json().catch(() => null);
    if (!res.ok || !data) throw new Error(data?.message || "操作失败");
    return data;
  }

  function updateSidebarBadge(d) {
    const btn = document.getElementById("rail-self-update");
    if (!btn) return;
    const dot = btn.querySelector(".dm-su-dot");
    const label = btn.querySelector(".ver-label");
    if (label && d.current_version) label.textContent = "版本 " + d.current_version;
    const active = d.state === "available" || d.state === "preparing" || d.state === "ready" || d.state === "applying";
    if (dot) dot.hidden = !active;
    btn.classList.toggle("has-update", active);
    btn.title = d.state === "ready"
      ? `主程序更新包已准备完成 (${d.current_version} → ${d.target_version})，点击重启升级`
      : d.state === "available"
      ? `发现新版本 ${d.target_version}，点击查看更新`
      : `LyDeck ${d.current_version || ""} · 点击检查更新`;
  }

  function ensureCard() {
    let card = document.getElementById("dm-self-update-card");
    if (!card) {
      card = document.createElement("div");
      card.id = "dm-self-update-card";
      card.className = "dm-su-card";
      card.setAttribute("role", "status");
      card.setAttribute("aria-live", "polite");
      document.body.append(card);
    }
    return card;
  }

  function removeCard() {
    document.getElementById("dm-self-update-card")?.remove();
  }

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderFloatingCard(d) {
    if (!d || !d.is_admin || !d.show_card || (cardMinimized && d.state !== "applying")) {
      removeCard();
      return;
    }
    const card = ensureCard();
    card.dataset.state = d.state;

    const curVer = d.current_version || "";
    const tgtVer = d.target_version || d.latest_version || "";
    const verChip = tgtVer && tgtVer !== curVer ? `${curVer} → ${tgtVer}` : (tgtVer || curVer);

    if (d.state === "ready") {
      const canRestart = Boolean(d.self_container && d.self_container.can_self_restart);
      const secondaryChip = d.rollback_tag ? "已保留回滚点" : (d.target_digest ? "镜像: " + d.target_digest.slice(0, 14) : "更新镜像已就绪");
      card.innerHTML = `
        <div class="dm-su-top">
          <div class="dm-su-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 3-6.7L3 8m0-5v5h5M12 7v5l3 2"/></svg>
          </div>
          <div class="dm-su-head">
            <div class="dm-su-title-row">
              <strong>主程序更新包已准备完成</strong>
              <span class="dm-su-sys">SYSTEM</span>
            </div>
            <div class="dm-su-chips">
              <span class="dm-su-chip">${escapeHtml(verChip)}</span>
              <span class="dm-su-chip">${escapeHtml(secondaryChip)}</span>
            </div>
          </div>
        </div>
        <p class="dm-su-desc">重启前会保留当前版本镜像与全部挂载卷/端口配置，随后自动切换新版本并重启面板。</p>
        <div class="dm-su-actions">
          <button type="button" class="dm-su-btn ghost" data-su-action="ignore">忽略</button>
          <div class="dm-su-actions-right">
            <button type="button" class="dm-su-btn secondary" data-su-action="snooze">稍后重启</button>
            <button type="button" class="dm-su-btn primary" data-su-action="${canRestart ? "apply" : "modal"}">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.64-6.36M21 3v6h-6"/></svg>
              <span>${canRestart ? "立即重启" : "查看升级指引"}</span>
            </button>
          </div>
        </div>`;
    } else if (d.state === "available") {
      card.innerHTML = `
        <div class="dm-su-top">
          <div class="dm-su-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="M12 3v12m0 0-4-4m4 4 4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>
          </div>
          <div class="dm-su-head">
            <div class="dm-su-title-row">
              <strong>发现主程序新版本</strong>
              <span class="dm-su-sys">SYSTEM</span>
            </div>
            <div class="dm-su-chips">
              <span class="dm-su-chip">${escapeHtml(verChip)}</span>
              <span class="dm-su-chip">在线热准备</span>
            </div>
          </div>
        </div>
        <p class="dm-su-desc">可后台预拉取更新镜像并自动保留当前版本回滚点，拉取期间不影响面板正常使用。</p>
        <div class="dm-su-actions">
          <button type="button" class="dm-su-btn ghost" data-su-action="ignore">忽略</button>
          <div class="dm-su-actions-right">
            <button type="button" class="dm-su-btn secondary" data-su-action="snooze">稍后</button>
            <button type="button" class="dm-su-btn primary" data-su-action="prepare">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4v11m0 0-4-4m4 4 4-4M5 19h14"/></svg>
              <span>下载更新包</span>
            </button>
          </div>
        </div>`;
    } else if (d.state === "preparing") {
      const pct = Math.max(5, Math.min(100, Number(d.progress) || 10));
      card.innerHTML = `
        <div class="dm-su-top">
          <div class="dm-su-icon spin" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-6.2-8.56"/></svg>
          </div>
          <div class="dm-su-head">
            <div class="dm-su-title-row">
              <strong>正在准备主程序更新包</strong>
              <span class="dm-su-sys">SYSTEM</span>
            </div>
            <div class="dm-su-chips">
              <span class="dm-su-chip">${escapeHtml(verChip)}</span>
              <span class="dm-su-chip">${pct}%</span>
            </div>
          </div>
        </div>
        <div class="dm-su-progress"><span style="width:${pct}%"></span></div>
        <p class="dm-su-desc">${escapeHtml(d.message || "正在从仓库拉取新版本镜像…")}</p>
        <div class="dm-su-actions">
          <button type="button" class="dm-su-btn ghost" data-su-action="minimize">后台继续</button>
          <div class="dm-su-actions-right">
            <button type="button" class="dm-su-btn secondary" data-su-action="modal">查看详情</button>
          </div>
        </div>`;
    } else if (d.state === "applying") {
      const elapsed = reconnectStartedAt ? Math.max(0, Math.floor((Date.now() - reconnectStartedAt) / 1000)) : 0;
      card.innerHTML = `
        <div class="dm-su-top">
          <div class="dm-su-icon spin" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.64-6.36M21 3v6h-6"/></svg>
          </div>
          <div class="dm-su-head">
            <div class="dm-su-title-row">
              <strong>正在重启并升级主程序</strong>
              <span class="dm-su-sys">SYSTEM</span>
            </div>
            <div class="dm-su-chips">
              <span class="dm-su-chip">${escapeHtml(verChip)}</span>
              <span class="dm-su-chip">等待重连 ${elapsed}s</span>
            </div>
          </div>
        </div>
        <div class="dm-su-progress is-indeterminate"><span></span></div>
        <p class="dm-su-desc">独立升级守护容器正在切换镜像并启动新版本面板，就绪后页面将自动刷新…</p>`;
    }

    card.querySelectorAll("[data-su-action]").forEach(btn => {
      btn.onclick = () => handleCardAction(btn.dataset.suAction);
    });
  }

  function startReconnectLoop(expectedVersion) {
    if (reconnectTimer) return;
    reconnectStartedAt = Date.now();
    const tick = async () => {
      if (state) renderFloatingCard({ ...state, state: "applying", show_card: true });
      const elapsed = (Date.now() - reconnectStartedAt) / 1000;
      if (elapsed > 120) {
        reconnectTimer = null;
        toast("等待新版本重启超时，请手动刷新页面或检查宿主机容器状态。", "warning");
        return;
      }
      try {
        const res = await fetch("/system/api/self-update/status", {
          headers: { "X-Requested-With": "XMLHttpRequest" },
          cache: "no-store",
        });
        if (res.ok) {
          const fresh = await res.json().catch(() => null);
          if (fresh && fresh.state !== "applying") {
            reconnectTimer = null;
            if (expectedVersion && fresh.current_version === expectedVersion) {
              toast(`已成功升级并重启至 ${fresh.current_version}，正在刷新页面…`, "success");
            } else {
              toast(`面板已重新上线（当前版本 ${fresh.current_version}），正在刷新页面…`, "info");
            }
            setTimeout(() => location.reload(), 900);
            return;
          }
        }
      } catch {
        // Expected while old container stops and new container boots
      }
      reconnectTimer = setTimeout(tick, 2000);
    };
    reconnectTimer = setTimeout(tick, 2500);
  }

  async function handleCardAction(action) {
    if (busyAction) return;
    if (action === "minimize") {
      cardMinimized = true;
      removeCard();
      toast("更新包正在后台下载，可在左下角版本入口查看进度", "info");
      return;
    }
    if (action === "modal") {
      openSelfUpdateModal();
      return;
    }
    busyAction = true;
    try {
      if (action === "ignore") {
        const data = await apiPost("/system/api/self-update/dismiss", {
          action: "ignore",
          version: state?.target_version || state?.latest_version || "",
        });
        applyStatus(data);
        toast(data.message || "已忽略此版本提醒", "info");
      } else if (action === "snooze") {
        const data = await apiPost("/system/api/self-update/dismiss", {
          action: "snooze",
          hours: "4",
        });
        applyStatus(data);
        toast(data.message || "已推迟提醒", "info");
      } else if (action === "prepare") {
        cardMinimized = false;
        const data = await apiPost("/system/api/self-update/prepare", {
          target_version: state?.target_version || state?.latest_version || "",
        });
        applyStatus(data);
        toast("已开始在后台拉取主程序更新镜像", "info");
      } else if (action === "apply") {
        const tgt = state?.target_version || state?.target_image || "新版本";
        if (!confirm(`确认立即重启 LyDeck 并切换至 ${tgt}？\n\n系统会自动保留当前版本回滚镜像与全部挂载卷/端口配置；如果新版本启动异常会自动回退原容器。`)) {
          return;
        }
        const data = await apiPost("/system/api/self-update/apply", {});
        state = { ...(state || {}), state: "applying", show_card: true, message: data.message };
        renderFloatingCard(state);
        if (modal && modal.open) renderModal(state);
        toast(data.message || "正在重启并升级主程序…", "info");
        startReconnectLoop(data.target_version || "");
      }
    } catch (err) {
      toast(err.message || "操作失败", "error");
    } finally {
      busyAction = false;
    }
  }

  function ensureModal() {
    if (modal) return modal;
    modal = document.createElement("dialog");
    modal.id = "dm-self-update-modal";
    modal.className = "dm-su-modal";
    modal.innerHTML = `
      <div class="dm-su-modal-head">
        <div>
          <h2>LyDeck 系统更新与重启</h2>
          <small id="dm-su-modal-sub">检测新版本、预拉取更新包并一键安全重启</small>
        </div>
        <button type="button" class="dm-su-close" data-su-close aria-label="关闭">×</button>
      </div>
      <div id="dm-su-modal-body" class="dm-su-modal-body">正在加载版本信息…</div>
      <div class="dm-su-modal-foot">
        <span id="dm-su-modal-msg" class="note"></span>
        <div class="dm-su-modal-btns">
          <button type="button" class="ghost" id="dm-su-check-btn">↻ 检查更新</button>
          <button type="button" class="ghost" id="dm-su-prepare-btn" hidden>⬇ 下载更新包</button>
          <button type="button" class="primary" id="dm-su-apply-btn" hidden>↻ 立即重启升级</button>
          <button type="button" class="ghost" data-su-close>关闭</button>
        </div>
      </div>`;
    document.body.append(modal);
    modal.querySelectorAll("[data-su-close]").forEach(b => (b.onclick = () => modal.close()));
    modal.addEventListener("click", e => {
      if (e.target === modal) modal.close();
    });
    modal.querySelector("#dm-su-check-btn").onclick = async () => {
      const msg = modal.querySelector("#dm-su-modal-msg");
      const btn = modal.querySelector("#dm-su-check-btn");
      btn.disabled = true;
      msg.textContent = "正在检查远程仓库版本…";
      try {
        const data = await apiPost("/system/api/self-update/check", {});
        cardMinimized = false;
        applyStatus(data);
        msg.textContent = data.has_update
          ? `发现新版本 ${data.target_version || data.latest_version}`
          : (data.error ? `检查提示：${data.error}` : "当前已是最新版本");
      } catch (err) {
        msg.textContent = err.message;
      } finally {
        btn.disabled = false;
      }
    };
    modal.querySelector("#dm-su-prepare-btn").onclick = () => handleCardAction("prepare");
    modal.querySelector("#dm-su-apply-btn").onclick = () => handleCardAction("apply");
    return modal;
  }

  function renderModal(d) {
    if (!modal || !d) return;
    const body = modal.querySelector("#dm-su-modal-body");
    const prepBtn = modal.querySelector("#dm-su-prepare-btn");
    const applyBtn = modal.querySelector("#dm-su-apply-btn");
    const sc = d.self_container || {};
    const canRestart = Boolean(sc.can_self_restart);

    const statusBadge =
      d.state === "ready" ? '<span class="dm-su-pill ok">更新包已就绪</span>' :
      d.state === "preparing" ? `<span class="dm-su-pill info">正在拉取 ${d.progress || 0}%</span>` :
      d.state === "applying" ? '<span class="dm-su-pill info">正在重启切换…</span>' :
      d.state === "available" ? '<span class="dm-su-pill warn">有新版本可升级</span>' :
      d.state === "error" ? '<span class="dm-su-pill bad">上次操作异常</span>' :
      '<span class="dm-su-pill">已是最新</span>';

    const checkedTime = d.last_checked ? new Date(d.last_checked * 1000).toLocaleString("zh-CN") : "尚未检测";
    const notesHtml = d.release_notes
      ? `<details class="dm-su-details" open><summary>版本更新说明${d.release_url ? ` <a href="${escapeHtml(d.release_url)}" target="_blank" rel="noopener">GitHub ↗</a>` : ""}</summary><pre class="dm-su-notes">${escapeHtml(d.release_notes)}</pre></details>`
      : "";
    const progressHtml = d.state === "preparing"
      ? `<div class="dm-su-progress"><span style="width:${Math.max(5, d.progress || 10)}%"></span></div><p class="dm-su-inline-note">${escapeHtml(d.message || "")}</p>`
      : "";
    const errHtml = d.error
      ? `<p class="dm-su-err">${escapeHtml(d.error)}</p>`
      : "";
    const envWarn = !canRestart
      ? `<p class="dm-su-warn">当前环境不支持页面一键重启：${escapeHtml(sc.restart_unavailable_reason || "非 Docker 容器运行")}，请使用下方宿主机命令升级。</p>`
      : "";

    const checkedAutoCheck = draftPrefs ? draftPrefs.auto_check : (d.auto_check !== false);
    const checkedAutoPrepare = draftPrefs ? draftPrefs.auto_prepare : Boolean(d.auto_prepare);
    const selectedChannel = draftPrefs ? draftPrefs.channel : (d.channel === "main" ? "main" : "stable");
    const manualTagVal = draftPrefs && draftPrefs.manual_tag !== undefined ? draftPrefs.manual_tag : (d.target_version || "");
    const activeId = modal.contains(document.activeElement) ? document.activeElement.id : "";

    body.innerHTML = `
      <div class="dm-su-summary">
        <div class="dm-su-kv"><span>当前运行版本</span><code>${escapeHtml(d.current_version)} (${escapeHtml(d.revision || "local")})</code></div>
        <div class="dm-su-kv"><span>远程最新版本</span><span><code>${escapeHtml(d.latest_version || d.current_version)}</code> ${statusBadge}</span></div>
        <div class="dm-su-kv"><span>当前面板容器</span><code>${escapeHtml(sc.container_name || "未检测到容器")} · ${escapeHtml(sc.current_image || "—")}</code></div>
        <div class="dm-su-kv"><span>目标更新镜像</span><code>${escapeHtml(d.target_image || ((d.image_repo || "") + ":" + (d.latest_version || d.current_version)))}</code></div>
        ${d.rollback_tag ? `<div class="dm-su-kv"><span>自动回滚镜像</span><code>${escapeHtml(d.rollback_tag)}</code></div>` : ""}
        <div class="dm-su-kv"><span>最近检查时间</span><span>${escapeHtml(checkedTime)}</span></div>
      </div>
      ${progressHtml}
      ${errHtml}
      ${envWarn}
      ${notesHtml}
      <div class="dm-su-prefs">
        <h4>自动检测与更新渠道</h4>
        <label class="dm-su-check"><input type="checkbox" id="dm-su-auto-check" ${checkedAutoCheck ? "checked" : ""}><span>每 6 小时自动检查 LyDeck 新版本</span></label>
        <label class="dm-su-check"><input type="checkbox" id="dm-su-auto-prepare" ${checkedAutoPrepare ? "checked" : ""}><span>发现新版本时自动在后台预拉取镜像（就绪后弹窗提示一键重启）</span></label>
        <div class="dm-su-inline-form">
          <label><span>更新渠道</span>
            <select id="dm-su-channel">
              <option value="stable" ${selectedChannel !== "main" ? "selected" : ""}>稳定发布版 (v*)</option>
              <option value="main" ${selectedChannel === "main" ? "selected" : ""}>最新开发版 (main)</option>
            </select>
          </label>
          <button type="button" class="ghost" id="dm-su-save-prefs">保存设置</button>
        </div>
        <div class="dm-su-inline-form">
          <input type="text" id="dm-su-manual-tag" placeholder="手动指定镜像标签，如 v1.7.0 或 main" value="${escapeHtml(manualTagVal)}">
          <button type="button" class="ghost" id="dm-su-manual-pull">拉取指定标签</button>
        </div>
      </div>
      <details class="dm-su-details">
        <summary>宿主机手动升级 / 回退命令（Compose 同步参考）</summary>
        <div class="dm-su-cmd-list">
          <div><span>安全升级：</span><code>${escapeHtml(d.safe_upgrade_cmd)}</code></div>
          <div><span>回退当前：</span><code>${escapeHtml(d.rollback_cmd)}</code></div>
        </div>
      </details>`;

    const isAdmin = Boolean(d.is_admin);
    prepBtn.hidden = !isAdmin || d.state === "preparing" || d.state === "applying" || (!d.has_update && d.state !== "error");
    prepBtn.textContent = d.state === "ready" ? "↻ 重新拉取" : "⬇ 下载更新包";
    applyBtn.hidden = !isAdmin || d.state !== "ready" || !canRestart;

    const autoCheckEl = body.querySelector("#dm-su-auto-check");
    const autoPrepareEl = body.querySelector("#dm-su-auto-prepare");
    const channelEl = body.querySelector("#dm-su-channel");
    const manualTagEl = body.querySelector("#dm-su-manual-tag");
    const saveBtn = body.querySelector("#dm-su-save-prefs");

    const syncDraft = () => {
      draftPrefs = {
        auto_check: Boolean(autoCheckEl?.checked),
        auto_prepare: Boolean(autoPrepareEl?.checked),
        channel: channelEl?.value || "stable",
        manual_tag: manualTagEl ? manualTagEl.value : "",
      };
    };

    const persistPrefs = async (successMsg) => {
      if (!isAdmin || savingPrefs) return;
      syncDraft();
      savingPrefs = true;
      const mySeq = ++mutationSeq;
      if (saveBtn) saveBtn.disabled = true;
      if (autoCheckEl) autoCheckEl.disabled = true;
      if (autoPrepareEl) autoPrepareEl.disabled = true;
      try {
        const res = await apiPost("/system/api/self-update/settings", {
          auto_check: draftPrefs.auto_check ? "1" : "0",
          auto_prepare: draftPrefs.auto_prepare ? "1" : "0",
          channel: draftPrefs.channel,
        });
        if (mySeq === mutationSeq) {
          const keepTag = draftPrefs ? draftPrefs.manual_tag : undefined;
          draftPrefs = keepTag !== undefined && keepTag !== (res.target_version || "")
            ? {
                auto_check: res.auto_check !== false,
                auto_prepare: Boolean(res.auto_prepare),
                channel: res.channel === "main" ? "main" : "stable",
                manual_tag: keepTag,
              }
            : null;
          applyStatus(res, mySeq);
        }
        toast(successMsg || res.message || "设置已保存", "success");
      } catch (err) {
        if (mySeq === mutationSeq) {
          draftPrefs = null;
          if (state) renderModal(state);
        }
        toast(err.message, "error");
      } finally {
        savingPrefs = false;
        if (saveBtn) saveBtn.disabled = !isAdmin;
        if (autoCheckEl) autoCheckEl.disabled = !isAdmin;
        if (autoPrepareEl) autoPrepareEl.disabled = !isAdmin;
      }
    };

    if (autoCheckEl) {
      autoCheckEl.disabled = !isAdmin;
      autoCheckEl.onchange = () => persistPrefs(autoCheckEl.checked ? "已开启每 6 小时自动检查新版本" : "已关闭自动检查新版本");
    }
    if (autoPrepareEl) {
      autoPrepareEl.disabled = !isAdmin;
      autoPrepareEl.onchange = () => persistPrefs(autoPrepareEl.checked ? "已开启发现新版本自动后台预拉取" : "已关闭自动后台预拉取");
    }
    if (channelEl) {
      channelEl.disabled = !isAdmin;
      channelEl.onchange = syncDraft;
    }
    if (manualTagEl) {
      manualTagEl.oninput = syncDraft;
    }
    if (saveBtn) {
      saveBtn.disabled = !isAdmin;
      saveBtn.onclick = () => persistPrefs("面板更新设置已保存");
    }
    if (activeId) {
      const el = body.querySelector("#" + activeId);
      if (el && typeof el.focus === "function") el.focus();
    }

    const pullTagBtn = body.querySelector("#dm-su-manual-pull");
    if (pullTagBtn) {
      pullTagBtn.disabled = !isAdmin || d.state === "preparing" || d.state === "applying";
      pullTagBtn.onclick = async () => {
        const tag = (body.querySelector("#dm-su-manual-tag").value || "").trim();
        if (!tag) {
          toast("请先输入目标版本标签（如 v1.7.0 或 main）", "warning");
          return;
        }
        pullTagBtn.disabled = true;
        cardMinimized = false;
        try {
          const res = await apiPost("/system/api/self-update/prepare", { target_version: tag });
          applyStatus(res);
          toast(`开始后台拉取标签 ${tag}…`, "info");
        } catch (err) {
          toast(err.message, "error");
        } finally {
          pullTagBtn.disabled = false;
        }
      };
    }
  }

  function applyStatus(data, reqSeq = mutationSeq) {
    if (!data || reqSeq < mutationSeq) return;
    const prevState = state?.state;
    state = data;
    if (data.just_upgraded_to) {
      toast(`🎉 LyDeck 已成功升级并重启至 ${data.just_upgraded_to}`, "success");
    }
    if (prevState === "preparing" && data.state === "ready") {
      cardMinimized = false;
      toast(`主程序更新包 ${data.target_version || ""} 已准备完成，随时可重启升级`, "success");
    }
    updateSidebarBadge(data);
    renderFloatingCard(data);
    if (modal && modal.open) renderModal(data);

    clearTimeout(pollTimer);
    if (data.state === "preparing") {
      pollTimer = setTimeout(pollStatus, 1200);
    } else if (data.state === "applying") {
      startReconnectLoop(data.target_version || "");
    } else {
      pollTimer = setTimeout(pollStatus, 180000);
    }
  }

  async function pollStatus() {
    const seq = mutationSeq;
    try {
      const data = await apiGet("/system/api/self-update/status");
      applyStatus(data, seq);
    } catch {
      clearTimeout(pollTimer);
      pollTimer = setTimeout(pollStatus, 60000);
    }
  }

  async function openSelfUpdateModal() {
    const dlg = ensureModal();
    draftPrefs = null;
    if (!dlg.open) dlg.showModal();
    if (state) renderModal(state);
    const seq = mutationSeq;
    try {
      const data = await apiGet("/system/api/self-update/status");
      applyStatus(data, seq);
    } catch (err) {
      dlg.querySelector("#dm-su-modal-msg").textContent = err.message;
    }
  }

  window.dmOpenSelfUpdateModal = openSelfUpdateModal;

  const railBtn = document.getElementById("rail-self-update");
  if (railBtn) railBtn.onclick = openSelfUpdateModal;

  // Initial lightweight status check (non-blocking)
  setTimeout(pollStatus, 600);
})();
