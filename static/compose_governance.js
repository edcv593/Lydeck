"use strict";

(() => {
  const root = document.getElementById("compose-governance");
  if (!root) return;

  const project = root.dataset.project || "";
  const csrf = root.dataset.csrf || "";
  const isManaged = root.dataset.managed === "1";
  const isPanelSelf = root.dataset.panelSelf === "1";
  let currentRevision = root.dataset.revision || "";
  let loadedData = null;

  const statusBox = document.getElementById("cg-status");
  const sourceBadge = document.getElementById("cg-source-badge");
  const sourceSummary = document.getElementById("cg-source-summary");
  const driftBadge = document.getElementById("cg-drift-badge");
  const driftMeta = document.getElementById("cg-drift-meta");
  const driftList = document.getElementById("cg-drift-list");
  const originalMeta = document.getElementById("cg-original-meta");
  const historyList = document.getElementById("cg-history-list");
  const historyPreview = document.getElementById("cg-history-preview");
  const envEditor = document.getElementById("cg-env-editor");
  const envSaveBtn = document.getElementById("cg-env-save");
  const dependsEditor = document.getElementById("cg-depends-editor");
  const dependsSaveBtn = document.getElementById("cg-depends-save");
  const tiersBox = document.getElementById("cg-startup-tiers");
  const refreshBtn = document.getElementById("cg-refresh-btn");
  const reverseGenBtn = document.getElementById("cg-reverse-gen");
  const reverseCopyBtn = document.getElementById("cg-reverse-copy");
  const reverseWarnings = document.getElementById("cg-reverse-warnings");
  const reversePreview = document.getElementById("cg-reverse-preview");
  const adoptBtn = document.getElementById("cg-adopt-btn");
  const exportSecretsChk = document.getElementById("cg-export-secrets");
  const exportLink = document.getElementById("cg-export-link");
  const importFile = document.getElementById("cg-import-file");
  const importProject = document.getElementById("cg-import-project");
  const importOverwrite = document.getElementById("cg-import-overwrite");
  const importPreviewBtn = document.getElementById("cg-import-preview-btn");
  const importApplyBtn = document.getElementById("cg-import-apply-btn");
  const importPreviewBox = document.getElementById("cg-import-preview");

  const base = `/workbench/project/${encodeURIComponent(project)}/compose`;
  const subTabs = Array.from(root.querySelectorAll("[data-cg-tab]"));
  const panes = Array.from(root.querySelectorAll("[data-cg-pane]"));

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") node.className = String(v);
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
    for (const ch of children) {
      if (ch === undefined || ch === null || ch === false) continue;
      node.append(typeof ch === "string" ? document.createTextNode(ch) : ch);
    }
    return node;
  }

  function showStatus(msg, isError = false, reloadLink = false) {
    if (!statusBox) return;
    statusBox.replaceChildren(document.createTextNode(msg));
    if (reloadLink) {
      const a = el("a", { href: `${location.pathname}?tab=compose#compose-governance`, text: "刷新页面查看最新草稿" });
      statusBox.append(a);
    }
    statusBox.classList.toggle("is-err", isError);
    statusBox.hidden = false;
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    try { return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }); }
    catch { return String(ts); }
  }

  function selectSubTab(key) {
    for (const btn of subTabs) {
      const active = btn.dataset.cgTab === key;
      btn.setAttribute("aria-selected", String(active));
    }
    for (const pane of panes) {
      pane.hidden = pane.dataset.cgPane !== key;
    }
  }

  for (const btn of subTabs) {
    btn.addEventListener("click", () => selectSubTab(btn.dataset.cgTab));
  }

  function highlightContainerCards(driftedServices) {
    const drifted = new Set(driftedServices || []);
    for (const strong of document.querySelectorAll("[data-service][data-owner]")) {
      const card = strong.closest(".container-control-card");
      if (!card) continue;
      const isDiff = drifted.has(strong.dataset.service);
      card.classList.toggle("is-drifted", isDiff);
      const oldBadge = card.querySelector(".cg-svc-drift-chip");
      if (isDiff && !oldBadge) {
        strong.parentElement?.append(
          document.createTextNode(" "),
          el("span", { class: "chip cg-svc-drift-chip", text: "配置漂移" }),
        );
      } else if (!isDiff && oldBadge) {
        oldBadge.remove();
      }
    }
  }

  function renderOriginalAndDrift(original, drift) {
    const srcLabel = {
      managed: "面板托管",
      external_compose: "外部 Compose",
      standalone: "独立容器",
    }[original?.source] || "未知";
    if (sourceBadge) sourceBadge.textContent = srcLabel;
    if (sourceSummary) sourceSummary.textContent = original?.summary || "未检测到来源信息。";

    if (driftBadge) {
      const count = drift?.drift_count || 0;
      driftBadge.textContent = count ? `发现 ${count} 项差异` : "运行态一致";
      driftBadge.classList.toggle("cg-chip-drift", count > 0);
      driftBadge.classList.toggle("cg-chip-ok", count === 0);
    }
    if (driftMeta && drift?.checked_at) {
      driftMeta.textContent = `最近检测：${fmtTime(drift.checked_at)} · 对比 Compose 声明与实际容器运行态`;
    }
    highlightContainerCards(drift?.drifted_services || []);

    if (driftList) {
      driftList.replaceChildren();
      const items = drift?.items || [];
      if (!items.length) {
        driftList.append(el("div", { class: "cg-item is-ok", text: "✓ 当前运行容器与 Compose 声明一致，未检测到配置漂移。" }));
      } else {
        for (const item of items) {
          const sevCls = item.severity === "high" ? "sev-high" : item.severity === "low" ? "sev-low" : "sev-medium";
          driftList.append(
            el("div", { class: `cg-item ${sevCls}` },
              el("div", {},
                el("strong", { text: `${item.service} · ${item.field_label} ` }),
                el("span", { text: item.detail }),
              ),
              el("span", { class: "chip", text: item.severity === "high" ? "高风险" : item.severity === "low" ? "提示" : "中风险" }),
            ),
          );
        }
      }
    }

    if (originalMeta) {
      originalMeta.replaceChildren();
      const cards = [
        ["识别来源", srcLabel],
        ["原始文件", (original?.config_files || []).join(", ") || "未标注"],
        ["Compose 版本", (original?.compose_versions || []).join(", ") || "未知"],
        ["工作目录名", (original?.working_dir_names || []).join(", ") || "未标注"],
        ["多文件/EnvFile", `${original?.has_multiple_files ? "多文件" : "单文件"} · ${original?.has_env_file ? "含 env_file" : "无 env_file"}`],
      ];
      for (const [k, v] of cards) {
        originalMeta.append(el("div", { class: "cg-meta-card" }, el("strong", { text: k }), el("span", { text: v })));
      }
    }
  }

  function renderHistory(history) {
    if (!historyList) return;
    historyList.replaceChildren();
    if (historyPreview) historyPreview.hidden = true;
    if (!isManaged) {
      historyList.append(el("div", { class: "cg-item", text: "当前项目未纳管，请先在「反推与迁移包」中纳管后再跟踪修改历史。" }));
      return;
    }
    if (!history || !history.length) {
      historyList.append(el("div", { class: "cg-item", text: "暂无 Compose 修改历史记录。" }));
      return;
    }
    for (const row of history) {
      const ops = el("div", { class: "cg-item-ops" },
        el("button", { type: "button", text: "预览差异", onclick: () => previewHistory(row.id) }),
      );
      if (!isPanelSelf) {
        ops.append(
          el("button", { type: "button", text: "恢复到草稿", onclick: () => restoreHistory(row.id, false) }),
          el("button", { type: "button", class: "danger", text: "回退并部署", onclick: () => restoreHistory(row.id, true) }),
        );
      }
      historyList.append(
        el("div", { class: "cg-item" },
          el("div", {},
            el("strong", { text: `#${row.id} ${row.action_label}` }),
            row.is_current ? el("span", { class: "chip cg-chip-ok", text: "当前运行", style: "margin-left:6px" }) : null,
            el("div", { class: "meta", text: `${fmtTime(row.created_at)} · ${row.short_digest} · ${row.service_count} 个服务 · ${row.line_count} 行 · ${row.actor}${row.note ? " · " + row.note : ""}` }),
          ),
          ops,
        ),
      );
    }
  }

  async function previewHistory(hid) {
    if (!historyPreview) return;
    try {
      const res = await fetch(`${base}/history/${encodeURIComponent(hid)}`, { cache: "no-store" });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || "读取失败");
      const item = data.item;
      historyPreview.replaceChildren(
        el("strong", { text: `版本 #${item.id}（${item.action_label} · ${item.short_digest}）脱敏预览` }),
      );
      const diffs = item.impact_vs_live || [];
      if (diffs.length) {
        const ul = el("ul", { class: "compose-impact" });
        for (const d of diffs) {
          ul.append(el("li", {}, el("strong", { text: `${d.service} · ${d.field}` }), el("b", { text: d.action }), el("span", { text: d.detail })));
        }
        historyPreview.append(ul);
      } else {
        historyPreview.append(el("p", { class: "meta", text: "与当前运行配置无结构差异。" }));
      }
      historyPreview.append(el("pre", { class: "cg-code", text: item.masked_yaml || "" }));
      historyPreview.hidden = false;
    } catch (err) {
      showStatus(err.message || "预览历史版本失败", true);
    }
  }

  async function restoreHistory(hid, applyNow) {
    const prompt = applyNow
      ? `确认将版本 #${hid} 恢复并立即备份重新部署？服务可能短暂中断。`
      : `确认将版本 #${hid} 恢复到 Compose 草稿？`;
    if (!window.confirm(prompt)) return;
    try {
      const res = await fetch(`${base}/history/${encodeURIComponent(hid)}/restore`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ apply_now: applyNow }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || "回退失败");
      if (data.revision) currentRevision = String(data.revision);
      showStatus(data.message || "操作完成", false, true);
      await loadGovernance();
    } catch (err) {
      showStatus(err.message || "回退历史版本失败", true);
    }
  }

  function makeEnvRow(svcBox, entry = {}) {
    const keyInput = el("input", { type: "text", class: "cg-env-key", placeholder: "VARIABLE_NAME", value: entry.key || "" });
    const isMasked = !!entry.masked;
    const valInput = el("input", {
      type: entry.sensitive ? "password" : "text",
      class: "cg-env-val",
      placeholder: isMasked ? "已掩码保留原值（留空不改）" : "变量值",
      value: entry.value || "",
      autocomplete: "off",
    });
    const keepChk = el("input", { type: "checkbox", class: "cg-env-keep", checked: isMasked });
    const keepLabel = el("label", { class: "cg-check" }, keepChk, "保留原值");
    if (!isMasked) keepLabel.hidden = true;
    const delBtn = el("button", { type: "button", class: "danger", text: "删除", onclick: () => row.remove() });
    const row = el("div", { class: "cg-env-row" }, keyInput, valInput, keepLabel, delBtn);
    svcBox.querySelector(".cg-env-rows")?.append(row);
  }

  function renderEnvEditor(envMatrix) {
    if (!envEditor) return;
    envEditor.replaceChildren();
    if (!envMatrix || !envMatrix.length) {
      envEditor.append(el("p", { class: "meta", text: "未检测到可编辑的服务定义。" }));
      return;
    }
    for (const svcRow of envMatrix) {
      const rowsWrap = el("div", { class: "cg-env-rows" });
      const card = el("div", { class: "cg-env-svc", "data-cg-env-svc": svcRow.service },
        el("header", {},
          el("strong", { text: svcRow.service }),
          el("button", { type: "button", class: "btn", text: "+ 新增变量", disabled: !isManaged || isPanelSelf, onclick: () => makeEnvRow(card, {}) }),
        ),
        svcRow.env_files?.length ? el("p", { class: "meta", text: `引用 env_file：${svcRow.env_files.join(", ")}` }) : null,
        rowsWrap,
      );
      for (const entry of svcRow.env || []) makeEnvRow(card, entry);
      if (!(svcRow.env || []).length) {
        rowsWrap.append(el("p", { class: "meta", text: "暂无显式环境变量，点击右上角新增。" }));
      }
      envEditor.append(card);
    }
  }

  envSaveBtn?.addEventListener("click", async () => {
    const serviceEnvs = {};
    for (const card of envEditor.querySelectorAll("[data-cg-env-svc]")) {
      const svc = card.dataset.cgEnvSvc;
      const items = [];
      for (const row of card.querySelectorAll(".cg-env-row")) {
        const key = row.querySelector(".cg-env-key")?.value.trim() || "";
        if (!key) continue;
        const val = row.querySelector(".cg-env-val")?.value ?? "";
        const keep = !!row.querySelector(".cg-env-keep")?.checked;
        items.push({ key, value: val, keep_existing: keep });
      }
      serviceEnvs[svc] = items;
    }
    try {
      const res = await fetch(`${base}/env`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ service_envs: serviceEnvs, revision: currentRevision }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || "保存环境变量失败");
      if (data.revision) currentRevision = String(data.revision);
      showStatus(data.message || "环境变量已保存至草稿。", false, true);
      renderEnvEditor(data.env || []);
      await loadGovernance();
    } catch (err) {
      showStatus(err.message || "保存环境变量失败", true);
    }
  });

  function renderDependsEditor(depGraph) {
    if (!dependsEditor || !tiersBox) return;
    tiersBox.replaceChildren();
    dependsEditor.replaceChildren();
    if (!depGraph) return;
    if (depGraph.cycle?.length) {
      tiersBox.append(el("div", { class: "cg-item sev-high", text: `检测到循环依赖：${depGraph.cycle.join(" → ")}` }));
    } else if (depGraph.start_order?.length) {
      depGraph.start_order.forEach((wave, idx) => {
        if (idx > 0) tiersBox.append(el("span", { class: "meta", text: "→" }));
        tiersBox.append(el("span", { class: "cg-tier-pill", text: `第 ${idx + 1} 批：${wave.join(", ")}` }));
      });
    }
    const allServices = depGraph.all_services || [];
    for (const svcObj of depGraph.services || []) {
      const currentDeps = new Map((svcObj.depends_on || []).map(d => [d.service, d]));
      const card = el("div", { class: "cg-dep-svc", "data-cg-dep-svc": svcObj.service },
        el("header", {}, el("strong", { text: svcObj.service }), el("span", { class: "meta", text: svcObj.has_healthcheck ? "已配 healthcheck" : "无 healthcheck" })),
      );
      const targets = allServices.filter(name => name !== svcObj.service);
      if (!targets.length) {
        card.append(el("p", { class: "meta", text: "单服务项目无需配置 depends_on。" }));
      } else {
        for (const target of targets) {
          const existing = currentDeps.get(target);
          const chk = el("input", { type: "checkbox", class: "cg-dep-chk", checked: !!existing, disabled: !isManaged || isPanelSelf });
          const cond = el("select", { class: "cg-dep-cond", disabled: !isManaged || isPanelSelf },
            el("option", { value: "service_started", selected: !existing || existing.condition === "service_started", text: "service_started（已启动）" }),
            el("option", { value: "service_healthy", selected: existing?.condition === "service_healthy", text: "service_healthy（健康检查通过）" }),
            el("option", { value: "service_completed_successfully", selected: existing?.condition === "service_completed_successfully", text: "service_completed_successfully（成功退出）" }),
          );
          const reqChk = el("input", { type: "checkbox", class: "cg-dep-req", checked: existing ? existing.required !== false : true, disabled: !isManaged || isPanelSelf });
          const rstChk = el("input", { type: "checkbox", class: "cg-dep-rst", checked: !!existing?.restart, disabled: !isManaged || isPanelSelf });
          card.append(
            el("div", { class: "cg-dep-row", "data-target": target },
              el("label", { class: "cg-check" }, chk, el("strong", { text: target })),
              cond,
              el("label", { class: "cg-check" }, reqChk, "必需"),
              el("label", { class: "cg-check" }, rstChk, "联动重启"),
            ),
          );
        }
      }
      dependsEditor.append(card);
    }
  }

  dependsSaveBtn?.addEventListener("click", async () => {
    const depMap = {};
    for (const card of dependsEditor.querySelectorAll("[data-cg-dep-svc]")) {
      const svc = card.dataset.cgDepSvc;
      const list = [];
      for (const row of card.querySelectorAll(".cg-dep-row")) {
        if (!row.querySelector(".cg-dep-chk")?.checked) continue;
        list.push({
          service: row.dataset.target,
          condition: row.querySelector(".cg-dep-cond")?.value || "service_started",
          required: !!row.querySelector(".cg-dep-req")?.checked,
          restart: !!row.querySelector(".cg-dep-rst")?.checked,
        });
      }
      depMap[svc] = list;
    }
    try {
      const res = await fetch(`${base}/depends`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ depends_by_service: depMap, revision: currentRevision }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || "保存启动顺序失败");
      if (data.revision) currentRevision = String(data.revision);
      showStatus(data.message || "启动顺序已保存至草稿。", false, true);
      renderDependsEditor(data.depends);
      await loadGovernance();
    } catch (err) {
      showStatus(err.message || "保存启动顺序失败", true);
    }
  });

  reverseGenBtn?.addEventListener("click", async () => {
    try {
      const res = await fetch(`${base}/reverse`, { cache: "no-store" });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || "反推失败");
      if (reversePreview) {
        reversePreview.textContent = data.yaml || "";
        reversePreview.hidden = false;
      }
      if (reverseCopyBtn) reverseCopyBtn.disabled = !data.yaml;
      if (reverseWarnings) reverseWarnings.textContent = (data.warnings || []).join(" ");
    } catch (err) {
      showStatus(err.message || "反推 Compose 失败", true);
    }
  });

  reverseCopyBtn?.addEventListener("click", async () => {
    const txt = reversePreview?.textContent || "";
    if (!txt) return;
    try {
      await navigator.clipboard.writeText(txt);
      showStatus("已复制反推生成的 Compose YAML。");
    } catch {
      showStatus("复制失败，请手动选中复制。", true);
    }
  });

  adoptBtn?.addEventListener("click", async () => {
    if (!window.confirm("确认将该项目的反推 Compose 纳管到面板编辑器？此操作仅写入面板数据库，不会重启现有容器。")) return;
    try {
      const res = await fetch(`${base}/adopt`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ confirm: true }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || "纳管失败");
      showStatus(data.message || "纳管成功，正在刷新…");
      setTimeout(() => location.reload(), 600);
    } catch (err) {
      showStatus(err.message || "纳管失败", true);
    }
  });

  exportSecretsChk?.addEventListener("change", () => {
    if (exportLink) {
      exportLink.href = `${base}/export?include_secrets=${exportSecretsChk.checked ? "1" : "0"}`;
    }
  });

  async function submitImport(preview) {
    const file = importFile?.files?.[0];
    if (!file) {
      showStatus("请先选择 .tar.gz 迁移包文件。", true);
      return;
    }
    const form = new FormData();
    form.append("bundle", file);
    if (importProject?.value.trim()) form.append("project", importProject.value.trim());
    if (preview) form.append("preview", "1");
    if (importOverwrite?.checked) form.append("overwrite", "1");
    try {
      const res = await fetch("/workbench/compose/import-bundle", {
        method: "POST",
        headers: { "X-CSRF-Token": csrf },
        body: form,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || "迁移包处理失败");
      if (preview) {
        if (importPreviewBox) {
          importPreviewBox.replaceChildren(
            el("strong", { text: `校验通过 · 来源 ${data.source_project || "未知"} → 目标 ${data.target_project}` }),
            el("p", { class: "meta", text: `服务：${(data.services || []).join(", ")} · 签名状态：${data.signature_status} · ${data.mask_secrets ? "已脱敏" : "含完整变量值"}` }),
            el("pre", { class: "cg-code", text: data.masked_preview || "" }),
          );
          importPreviewBox.hidden = false;
        }
        if (importApplyBtn) importApplyBtn.disabled = false;
      } else {
        showStatus(data.message || "迁移包已导入。");
        if (data.redirect_url) setTimeout(() => { location.href = data.redirect_url; }, 600);
      }
    } catch (err) {
      if (preview && importApplyBtn) importApplyBtn.disabled = true;
      showStatus(err.message || "导入迁移包失败", true);
    }
  }

  importPreviewBtn?.addEventListener("click", () => submitImport(true));
  importApplyBtn?.addEventListener("click", () => submitImport(false));
  importFile?.addEventListener("change", () => { if (importApplyBtn) importApplyBtn.disabled = true; });

  async function loadGovernance() {
    try {
      const res = await fetch(`${base}/governance`, { cache: "no-store" });
      if (!res.ok) return;
      const data = await res.json();
      if (!data.ok) return;
      loadedData = data;
      if (data.draft_revision !== undefined) currentRevision = String(data.draft_revision);
      renderOriginalAndDrift(data.original, data.drift);
      renderHistory(data.history);
      renderEnvEditor(data.env);
      renderDependsEditor(data.depends);
    } catch {
      if (sourceSummary) sourceSummary.textContent = "暂时无法加载 Compose 治理信息。";
    }
  }

  refreshBtn?.addEventListener("click", async () => {
    refreshBtn.disabled = true;
    try {
      await loadGovernance();
      if (loadedData) showStatus("已完成最新运行态与来源检测。");
    } finally {
      refreshBtn.disabled = false;
    }
  });

  loadGovernance();
})();
