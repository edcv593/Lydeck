(() => {
  "use strict";
  const el = id => document.getElementById("jl-" + id);
  const sources = Object.fromEntries([...el("source").options].map(o => [o.value, o.textContent]));
  const categories = Object.fromEntries([...el("category").options].map(o => [o.value, o.textContent]));
  const levels = {error: "错误", warn: "提醒", ok: "正常"};
  const versionLabels = {current: "当前版", history: "历史版", untracked: "未标记"};
  const exportLabels = {json: "导出脱敏 JSON", ndjson: "导出脱敏 NDJSON", csv: "导出脱敏 CSV"};

  const params = new URLSearchParams(location.search);
  for (const key of ["source", "category", "level", "version", "diag", "time"]) {
    const val = params.get(key);
    if (val && el(key) && [...el(key).options].some(o => o.value === val)) {
      el(key).value = val;
    }
  }
  if (params.get("q")) el("search").value = params.get("q");
  if (params.get("regex") === "1") el("regex").checked = true;

  const pageSize = 30;
  let rows = [], activeIssues = [], archivedIssues = [], page = 0;
  let warning = "", activeTab = "logs", liveTimer = null, searchTimer = null;
  let lastMeta = {raw_total: 0, total: 0, version_counts: {current: 0, history: 0, untracked: 0}, stats: null, policy: null};

  const format = stamp => stamp ? new Date(stamp * 1000).toLocaleString("sv-SE") : "-";
  const formatBytes = bytes => {
    const n = Number(bytes || 0);
    if (n >= 1048576) return (n / 1048576).toFixed(2) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
    return n + " B";
  };

  function make(tag, text = "", className = "") {
    const node = document.createElement(tag);
    if (text !== "") node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  async function copy(text) {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
      else {
        const box = document.createElement("textarea");
        box.value = text;
        document.body.append(box);
        try {
          box.select();
          if (!document.execCommand("copy")) throw Error();
        } finally { box.remove(); }
      }
      el("notice").textContent = "已复制脱敏详情";
    } catch {
      el("notice").textContent = "复制失败，请选中详情手动复制";
    }
  }

  function buildFilterParams() {
    const qs = new URLSearchParams();
    for (const [id, key] of [
      ["source", "source"],
      ["category", "category"],
      ["level", "level"],
      ["version", "version"],
      ["diag", "diag"],
      ["time", "days"],
    ]) {
      const val = el(id)?.value || "";
      if (val) qs.set(key, val);
    }
    const q = el("search").value.trim();
    if (q) qs.set("q", q);
    if (el("regex").checked) qs.set("regex", "1");
    return qs;
  }

  function switchTab(tab, highlightFp = "") {
    activeTab = tab;
    for (const btn of document.querySelectorAll(".jl-tab")) {
      const on = btn.dataset.tab === tab;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    }
    el("panel-logs").hidden = tab !== "logs";
    el("panel-active").hidden = tab !== "active";
    el("panel-archived").hidden = tab !== "archived";
    if (highlightFp) {
      const card = [...document.querySelectorAll(".jl-issue-card")].find(c => c.dataset.fp === highlightFp);
      if (card) {
        card.scrollIntoView({behavior: "smooth", block: "center"});
        card.classList.add("is-highlight");
        setTimeout(() => card.classList.remove("is-highlight"), 2000);
      }
    }
  }

  function renderLogs() {
    const list = el("entries");
    list.replaceChildren();
    const total = rows.length, offset = page * pageSize;
    for (const r of rows.slice(offset, offset + pageSize)) {
      const row = make("div", "", "jl-row");
      const timeBox = make("div", "", "jl-time");
      timeBox.append(make("time", format(r.last_seen || r.stamp)));
      if ((r.repeat_count || 1) > 1 && r.first_seen && r.first_seen !== r.last_seen) {
        timeBox.append(make("small", "首次 " + format(r.first_seen), "jl-muted"));
      }

      const srcBox = make("div", "", "jl-src");
      srcBox.append(make("span", sources[r.source] || r.source));
      if (r.category && categories[r.category]) {
        srcBox.append(make("small", categories[r.category], "jl-muted"));
      }

      const statusBox = make("div", "", "jl-status");
      statusBox.append(make("span", levels[r.level] || r.level, "jl-badge jl-" + (r.level || "ok")));
      if (r.app_version) {
        const scopeCls = r.version_scope === "current" ? "jl-chip-cur" : "jl-chip-hist";
        statusBox.append(make("span", r.app_version, "jl-chip " + scopeCls));
      } else {
        statusBox.append(make("span", versionLabels[r.version_scope] || "未标记", "jl-chip jl-chip-muted"));
      }

      const detail = make("div", "", "jl-detail");
      const titleLine = make("div", "", "jl-title-line");
      titleLine.append(make("b", r.title || ""));
      if ((r.repeat_count || 1) > 1) {
        titleLine.append(make("span", "×" + r.repeat_count, "jl-chip jl-chip-count"));
      }
      if (r.diag_label) {
        titleLine.append(make("span", r.diag_label, "jl-chip jl-chip-diag"));
      }
      if (r.issue_status === "archived") {
        titleLine.append(make("span", "已恢复归档", "jl-chip jl-chip-ok"));
      }
      detail.append(titleLine);
      if (r.detail) detail.append(make("small", r.detail));
      if (r.diagnostic?.estimated_recovery_text) {
        detail.append(make("small", r.diagnostic.estimated_recovery_text, "jl-backoff"));
      }

      const actions = make("div", "", "jl-row-actions");
      const copyBtn = make("button", "复制");
      copyBtn.onclick = () => copy([
        format(r.last_seen || r.stamp),
        sources[r.source] || r.source,
        levels[r.level] || r.level,
        r.app_version || "-",
        r.title || "",
        r.detail || "",
      ].join(" · "));
      actions.append(copyBtn);
      if (r.fingerprint) {
        const jumpBtn = make("button", "诊断");
        jumpBtn.onclick = () => switchTab(r.issue_status === "archived" ? "archived" : "active", r.fingerprint);
        actions.append(jumpBtn);
      }

      row.append(timeBox, srcBox, statusBox, detail, actions);
      list.append(row);
    }
    if (!total) {
      list.append(make("div", "当前条件下没有记录", "jl-empty"));
    }
    el("prev").disabled = page === 0;
    el("next").disabled = offset + pageSize >= total;
    el("export").disabled = !total;
    el("count").textContent = total ? "第 " + (page + 1) + " / " + Math.ceil(total / pageSize) + " 页" : "";
  }

  function renderIssueCards(container, items, isArchived) {
    container.replaceChildren();
    if (!items.length) {
      container.append(make("div", isArchived ? "暂无已恢复归档的问题" : "当前筛选范围内无活跃异常 🎉", "jl-empty"));
      return;
    }
    for (const item of items) {
      const card = make("article", "", "jl-issue-card" + (isArchived ? " is-archived" : ""));
      card.dataset.fp = item.fingerprint || "";

      const head = make("div", "", "jl-issue-head");
      const left = make("div", "", "jl-issue-title");
      const sevText = isArchived ? "已恢复" : (item.severity === "error" ? "错误" : "提醒");
      const sevCls = isArchived ? "jl-ok" : (item.severity === "error" ? "jl-error" : "jl-warn");
      left.append(
        make("span", sevText, "jl-badge " + sevCls),
        make("b", item.label || item.code),
        make("span", "指纹 " + (item.fingerprint || "-"), "jl-chip jl-chip-muted"),
        make("span", "累计 " + (item.count || 0) + " 次", "jl-chip jl-chip-count")
      );
      head.append(left);
      const timeMeta = make(
        "small",
        "首次 " + format(item.first_seen) + " · 最近 " + format(item.last_seen),
        "jl-muted"
      );
      head.append(timeMeta);
      card.append(head);

      if (item.sample_title) {
        card.append(make("p", "示例：" + item.sample_title, "jl-issue-sample"));
      }
      if (isArchived) {
        card.append(make(
          "p",
          "已于 " + format(item.resolved_at) + " 自动归档" + (item.resolved_by ? " · 依据：" + item.resolved_by : ""),
          "jl-issue-recovery"
        ));
      } else {
        if (item.estimated_recovery_text) {
          card.append(make("p", item.estimated_recovery_text, "jl-backoff"));
        }
        card.append(make("p", "根因：" + (item.root_cause || "-"), "jl-issue-cause"));
        if (Array.isArray(item.suggestions) && item.suggestions.length) {
          const ul = make("ul", "", "jl-issue-tips");
          for (const tip of item.suggestions) ul.append(make("li", tip));
          card.append(ul);
        }
      }

      const foot = make("div", "", "jl-issue-foot");
      const tags = make("div", "", "jl-tools");
      const srcNames = (item.sources || []).map(s => sources[s] || s).join(" / ");
      if (srcNames) tags.append(make("span", "来源：" + srcNames, "jl-muted"));
      if (Array.isArray(item.versions) && item.versions.length) {
        tags.append(make("span", "版本：" + item.versions.join(", "), "jl-muted"));
      }
      foot.append(tags);

      const links = make("div", "", "jl-tools");
      for (const act of item.actions || []) {
        if (act && typeof act.href === "string" && act.href.startsWith("/")) {
          const a = make("a", act.label || "前往处理", "jl-action-link");
          a.href = act.href;
          links.append(a);
        }
      }
      foot.append(links);
      card.append(foot);
      container.append(card);
    }
  }

  function updateSummary() {
    const vc = lastMeta.version_counts || {};
    const errCount = rows.filter(r => r.level === "error").length;
    const warnCount = rows.filter(r => r.level === "warn").length;
    const rawTotal = lastMeta.raw_total ?? rows.length;
    const countText = el("dedupe").checked && rawTotal !== rows.length
      ? "展示 " + rows.length + " 组（原始 " + rawTotal + " 条）"
      : "共 " + rows.length + " 条";
    el("summary").textContent =
      countText + " · 错误 " + errCount + " · 提醒 " + warnCount +
      " · 活跃问题 " + activeIssues.length + " · 已归档 " + archivedIssues.length +
      " · 当前版 " + (vc.current || 0) + " / 历史 " + (vc.history || 0);
    el("tab-logs-count").textContent = String(rows.length);
    el("tab-active-count").textContent = String(activeIssues.length);
    el("tab-archived-count").textContent = String(archivedIssues.length);
    if (lastMeta.stats) {
      el("stat-inline").textContent = String(lastMeta.stats.entries ?? 0);
      const oldest = lastMeta.stats.oldest_stamp ? " · 最早 " + format(lastMeta.stats.oldest_stamp) : "";
      el("policy-meta").textContent =
        "当前日志库：" + (lastMeta.stats.entries ?? 0) + " 条 · " +
        formatBytes(lastMeta.stats.size_bytes) + oldest;
    }
    el("notice").textContent = warning;
  }

  async function request(path, options) {
    const response = await fetch("/runtime-logs/" + path, options);
    const data = await response.json().catch(() => null);
    if (!data || !response.ok) {
      throw Error(data?.message || "请求失败，请检查登录状态和管理员权限");
    }
    return data;
  }

  async function load(note = "") {
    el("refresh").disabled = true;
    if (!note) el("notice").textContent = "正在刷新…";
    try {
      const qs = buildFilterParams();
      if (el("dedupe").checked) qs.set("dedupe", "1");
      const data = await request("entries?" + qs.toString());
      rows = data.rows || [];
      activeIssues = data.active_diagnostics || [];
      archivedIssues = data.archived_diagnostics || [];
      lastMeta = {
        raw_total: data.raw_total ?? rows.length,
        total: data.total ?? rows.length,
        version_counts: data.version_counts || {},
        stats: data.stats || null,
        policy: data.policy || null,
      };
      if (lastMeta.policy) {
        el("policy-days").value = String(lastMeta.policy.retention_days);
        el("policy-cap").value = String(lastMeta.policy.max_entries);
      }
      warning = data.unavailable?.length ? data.unavailable.join("、") + "暂不可用" : note;
      page = 0;
      renderLogs();
      renderIssueCards(el("active-list"), activeIssues, false);
      renderIssueCards(el("archived-list"), archivedIssues, true);
      updateSummary();
    } catch (e) {
      warning = e.message;
      rows = [];
      activeIssues = [];
      archivedIssues = [];
      renderLogs();
      renderIssueCards(el("active-list"), [], false);
      renderIssueCards(el("archived-list"), [], true);
      updateSummary();
    } finally {
      el("refresh").disabled = false;
    }
  }

  function triggerDownload(url) {
    const link = document.createElement("a");
    link.href = url;
    document.body.append(link);
    link.click();
    link.remove();
  }

  for (const btn of document.querySelectorAll(".jl-tab")) {
    btn.onclick = () => switchTab(btn.dataset.tab);
  }
  for (const key of ["source", "category", "level", "version", "diag", "time", "regex", "dedupe"]) {
    el(key).onchange = () => load();
  }
  el("search").oninput = () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => load(), 220);
  };
  el("live").onchange = () => {
    clearInterval(liveTimer);
    liveTimer = null;
    if (el("live").checked) {
      liveTimer = setInterval(() => load("已自动刷新"), 10000);
      el("notice").textContent = "已开启实时刷新（每 10 秒）";
    } else {
      el("notice").textContent = "已暂停实时刷新";
    }
  };
  el("export-format").onchange = () => {
    el("export").textContent = exportLabels[el("export-format").value] || "导出脱敏日志";
  };
  el("export").onclick = () => {
    const qs = buildFilterParams();
    qs.set("format", el("export-format").value || "json");
    triggerDownload("/runtime-logs/export?" + qs.toString());
  };
  el("report-md").onclick = () => {
    const qs = buildFilterParams();
    qs.set("format", "markdown");
    qs.set("download", "1");
    triggerDownload("/runtime-logs/diagnostic-report?" + qs.toString());
  };
  el("report-json").onclick = () => {
    const qs = buildFilterParams();
    qs.set("format", "json");
    qs.set("download", "1");
    triggerDownload("/runtime-logs/diagnostic-report?" + qs.toString());
  };

  el("refresh").onclick = () => load();
  el("prev").onclick = () => { page--; renderLogs(); };
  el("next").onclick = () => { page++; renderLogs(); };

  el("policy").onclick = async () => {
    try {
      const info = await request("policy");
      el("policy-days").value = String(info.policy.retention_days);
      el("policy-cap").value = String(info.policy.max_entries);
      lastMeta.stats = info.stats;
      updateSummary();
    } catch { /* fallback to rendered values */ }
    el("policy-dialog").showModal();
  };
  el("policy-cancel").onclick = () => el("policy-dialog").close();
  el("policy-save").onclick = async () => {
    el("policy-save").disabled = true;
    try {
      const body = new URLSearchParams({
        csrf: document.body.dataset.csrf,
        retention_days: el("policy-days").value,
        max_entries: el("policy-cap").value,
        apply_now: el("policy-apply").checked ? "1" : "0",
      });
      const data = await request("policy", {method: "POST", body});
      el("policy-dialog").close();
      await load(data.message);
    } catch (e) {
      el("notice").textContent = e.message;
    } finally {
      el("policy-save").disabled = false;
    }
  };

  el("clean").onclick = () => el("dialog").showModal();
  el("cancel").onclick = () => el("dialog").close();
  el("confirm").onclick = async () => {
    el("dialog").close();
    el("clean").disabled = true;
    try {
      const body = new URLSearchParams({
        csrf: document.body.dataset.csrf,
        days: el("days").value,
        confirm: "cleanup",
      });
      const data = await request("cleanup", {method: "POST", body});
      await load(data.message);
    } catch (e) {
      el("notice").textContent = e.message;
    } finally {
      el("clean").disabled = false;
    }
  };

  load();
})();
