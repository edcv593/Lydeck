"use strict";

const picker = document.getElementById("log-container");
if (picker) {
  const toggle = document.getElementById("log-toggle");
  const output = document.getElementById("live-log");
  const status = document.getElementById("log-state");
  const search = document.getElementById("log-search");
  const regexToggle = document.getElementById("log-regex");
  const tailSelect = document.getElementById("log-tail");
  const level = document.getElementById("log-level");
  const count = document.getElementById("log-count");
  const download = document.getElementById("log-download");
  const clearFilters = document.getElementById("log-clear");
  const latest = document.getElementById("log-latest");
  function syncLatest() {
    latest.hidden = output.scrollHeight - output.clientHeight - output.scrollTop < 24;
  }
  output.addEventListener("scroll", syncLatest, {passive:true});
  latest.onclick = () => {
    output.scrollTop = output.scrollHeight;
    output.focus({preventScroll:true});
    syncLatest();
  };
  clearFilters.onclick = () => {
    search.value = level.value = "";
    if (regexToggle) regexToggle.checked = false;
    renderLogs();
    search.focus();
  };
  let lines = [];
  let loaded = false;
  let displayed = [];
  const svcColors = new Map();
  function svcColorIdx(name) {
    if (!svcColors.has(name)) svcColors.set(name, svcColors.size % 6);
    return svcColors.get(name);
  }

  function logLevel(line) {
    const match = line.slice(0, 192).match(/\b(fatal|critical|error|warn(?:ing)?|info|debug|trace)\b/i);
    switch (match?.[1].toLowerCase()) {
      case "fatal": case "critical": case "error": return "error";
      case "warn": case "warning": return "warn";
      case "debug": case "trace": return "debug";
      case "info": return "info";
      default: return "unknown";
    }
  }

  function renderLogs() {
    clearFilters.hidden = !search.value && !level.value && !(regexToggle && regexToggle.checked);
    if (!loaded) return;
    const rawQuery = search.value.trim();
    const useRegex = !!(regexToggle && regexToggle.checked && rawQuery);
    let rx = null;
    let rxErr = "";
    if (useRegex) {
      try { rx = new RegExp(rawQuery, "i"); } catch { rxErr = "正则表达式无效"; }
    }
    const keyword = useRegex ? "" : rawQuery.toLocaleLowerCase();
    displayed = rxErr ? [] : lines.filter(line => {
      if (level.value && logLevel(line) !== level.value) return false;
      if (rx) return rx.test(line);
      if (keyword) return line.toLocaleLowerCase().includes(keyword);
      return true;
    });
    const atBottom = output.scrollHeight - output.clientHeight - output.scrollTop < 24;
    const isMulti = picker.selectedOptions[0]?.dataset?.multi === "1";
    const fragment = document.createDocumentFragment();
    for (const line of displayed) {
      const row = document.createElement("span");
      row.className = "line-" + logLevel(line);
      let body = line;
      if (isMulti) {
        const sm = line.match(/^(\S+\s+)?\[([^\]]+)\]\s?(.*)$/);
        if (sm) {
          if (sm[1]) row.append(sm[1]);
          const badge = document.createElement("span");
          badge.className = "log-svc-tag svc-c-" + svcColorIdx(sm[2]);
          badge.textContent = "[" + sm[2] + "]";
          row.append(badge, " ");
          body = sm[3];
        }
      }
      if (rx) {
        const m = body.match(rx);
        if (m && m[0]) {
          const mark = document.createElement("mark");
          mark.textContent = m[0];
          row.append(body.slice(0, m.index), mark, body.slice(m.index + m[0].length));
        } else {
          row.append(body);
        }
      } else {
        const index = keyword ? body.toLocaleLowerCase().indexOf(keyword) : -1;
        if (index < 0) row.append(body);
        else {
          const mark = document.createElement("mark");
          mark.textContent = body.slice(index, index + keyword.length);
          row.append(body.slice(0, index), mark, body.slice(index + keyword.length));
        }
      }
      fragment.append(row, "\n");
    }
    const offset = output.scrollTop;
    output.replaceChildren(fragment);
    if (!displayed.length) output.textContent = rxErr || (lines.length ? "没有匹配的日志。" : "当前没有日志。");
    count.textContent = displayed.length + " / " + lines.length + " 行";
    download.disabled = displayed.length === 0;
    output.scrollTop = atBottom ? output.scrollHeight : offset;
    syncLatest();
  }

  const wrap = document.getElementById("log-wrap");
  wrap.onclick = () => {
    const enabled = output.classList.toggle("nowrap");
    wrap.setAttribute("aria-pressed", String(!enabled));
    syncLatest();
  };
  search.addEventListener("input", renderLogs);
  if (regexToggle) regexToggle.addEventListener("change", renderLogs);
  level.addEventListener("change", renderLogs);
  download.addEventListener("click", () => {
    if (!displayed.length) return;
    const url = URL.createObjectURL(new Blob([displayed.join("\n") + "\n"], {type:"text/plain;charset=utf-8"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = picker.selectedOptions[0].dataset.name + ".log";
    link.click();
    download.textContent = "已请求下载";
    setTimeout(() => download.textContent = "下载显示结果", 1400);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });

  let active = false;
  let timer;
  let request;

  function logFetchUrl() {
    const tailVal = tailSelect ? tailSelect.value : "150";
    const sep = picker.value.includes("?") ? "&" : "?";
    return picker.value + sep + "tail=" + encodeURIComponent(tailVal);
  }

  async function refresh() {
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch(logFetchUrl(), {cache: "no-store", signal: controller.signal});
      if (!response.ok) throw new Error("Logs unavailable");
      const logs = await response.text();
      if (request !== controller) return;
      lines = logs ? logs.replace(/\r?\n$/, "").split(/\r?\n/) : [];
      loaded = true;
      renderLogs();
      status.textContent = "每 2 秒刷新";
    } catch (error) {
      if (request !== controller || error.name === "AbortError") return;
      status.textContent = "读取失败，正在重试";
    } finally {
      if (active && request === controller) timer = setTimeout(refresh, 2000);
    }
  }

  function pause() {
    active = false;
    clearTimeout(timer);
    request?.abort();
    request = undefined;
    toggle.textContent = "开始刷新";
    toggle.setAttribute("aria-pressed", "false");
    status.textContent = "已暂停";
  }

  toggle.addEventListener("click", () => {
    if (active) {
      pause();
      return;
    }
    active = true;
    toggle.textContent = "暂停刷新";
    toggle.setAttribute("aria-pressed", "true");
    status.textContent = "正在读取";
    refresh();
  });

  picker.addEventListener("change", () => {
    clearTimeout(timer);
    request?.abort();
    loaded = false;
    lines = [];
    displayed = [];
    count.textContent = "最近 " + (tailSelect ? tailSelect.value : "150") + " 行";
    download.disabled = true;
    latest.hidden = true;
    output.textContent = active ? "正在读取新容器…" : "点击「开始刷新」查看最近日志。";
    if (active) {
      status.textContent = "正在读取";
      refresh();
    }
  });
  if (tailSelect) {
    tailSelect.addEventListener("change", () => {
      if (active) {
        clearTimeout(timer);
        request?.abort();
        status.textContent = "正在读取";
        refresh();
      } else {
        count.textContent = "最近 " + tailSelect.value + " 行";
      }
    });
  }

  document.addEventListener("project-tab-change", event => { if (active && event.detail !== "logs") pause(); });
  window.addEventListener("pagehide", pause);
}

for (const form of document.querySelectorAll("[data-compose-confirm]")) {
  form.addEventListener("submit", async event => {
    if (form.hasAttribute("aria-busy")) return event.preventDefault();
    const button = event.submitter || form.querySelector("button");
    const confirmMsg = button?.dataset?.composeConfirm || form.dataset.composeConfirm;
    if (confirmMsg && !window.confirm(confirmMsg)) {
      event.preventDefault();
      return;
    }
    const applyField = form.querySelector('input[name="apply_now"]');
    if (applyField && button?.dataset?.applyNow !== undefined) {
      applyField.value = button.dataset.applyNow;
    }
    const progressUrl = form.dataset.progressUrl || "";
    const isDeployOp = progressUrl && (!applyField || applyField.value === "1");
    button.dataset.original = button.textContent;
    button.disabled = true;
    button.textContent = isDeployOp ? "正在部署…" : "处理中…";
    form.setAttribute("aria-busy", "true");

    if (!isDeployOp) return;
    event.preventDefault();

    const pBox = document.getElementById("compose-progress-box");
    const pStage = document.getElementById("compose-progress-stage");
    const pMeta = document.getElementById("compose-progress-meta");
    const pBar = document.getElementById("compose-progress-bar");
    const pDetail = document.getElementById("compose-progress-detail");
    const startedAt = Date.now();
    let lastPct = 10;
    let pollTimer = null;
    let tickTimer = null;

    const renderProgress = (stage, pct, detail = "", tone = "") => {
      if (!pBox) return;
      pBox.hidden = false;
      pBox.classList.remove("is-error", "is-done");
      if (tone === "error") pBox.classList.add("is-error");
      if (tone === "done") pBox.classList.add("is-done");
      lastPct = Math.max(0, Math.min(100, Number(pct) || 0));
      const sec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
      if (pStage) pStage.textContent = stage || "正在部署…";
      if (pMeta) pMeta.textContent = `${lastPct}% · 已耗时 ${sec} 秒`;
      if (pBar) pBar.style.width = `${lastPct}%`;
      if (pDetail) pDetail.textContent = detail || "";
      button.textContent = tone === "done" ? "部署完成 ✓" : tone === "error" ? button.dataset.original : `正在部署 ${lastPct}%…`;
    };

    const stopTimers = () => {
      if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
    };

    renderProgress("正在提交并校验 Compose 配置…", 10, "步骤：校验配置 → 回滚点 → 数据备份 → 重建容器");
    pBox?.scrollIntoView({ behavior: "smooth", block: "nearest" });

    tickTimer = setInterval(() => {
      const sec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
      if (pMeta) pMeta.textContent = `${lastPct}% · 已耗时 ${sec} 秒`;
    }, 1000);

    const pollOnce = async () => {
      try {
        const res = await fetch(progressUrl, { cache: "no-store" });
        if (!res.ok) return;
        const st = await res.json().catch(() => null);
        if (!st || !st.stage) return;
        if (st.state === "running") {
          renderProgress(st.stage, Math.max(lastPct, st.percent || 15), st.detail || "");
        }
      } catch {}
    };
    pollTimer = setInterval(pollOnce, 650);

    try {
      const actionUrl = form.getAttribute("action") || window.location.href;
      const res = await fetch(actionUrl, {
        method: "POST",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body: new URLSearchParams(new FormData(form)),
      });
      stopTimers();
      const payload = await res.json().catch(() => null);
      if (payload && payload.redirect_url) {
        renderProgress(
          payload.message || (payload.ok ? "部署完成，正在刷新…" : "部署未完成，正在跳转…"),
          100,
          payload.ok ? "正在刷新页面显示最新状态" : "正在跳转到对应页面查看详情",
          payload.ok ? "done" : "error",
        );
        setTimeout(() => { window.location.href = payload.redirect_url; }, 450);
        return;
      }
      if (!res.ok) {
        renderProgress(payload?.message || `部署请求失败（HTTP ${res.status}）`, 100, "编辑内容已保留，请检查配置后重试。", "error");
        button.disabled = false;
        button.textContent = button.dataset.original;
        form.removeAttribute("aria-busy");
        return;
      }
      renderProgress("部署完成，正在刷新…", 100, "", "done");
      setTimeout(() => { window.location.reload(); }, 400);
    } catch {
      stopTimers();
      renderProgress("请求超时或连接中断，后台可能仍在完成部署，请稍后刷新查看容器状态。", lastPct, "", "error");
      button.disabled = false;
      button.textContent = button.dataset.original;
      form.removeAttribute("aria-busy");
    }
  });
}

const projectTabs = [...document.querySelectorAll("[data-project-tab]")];
function selectProjectTab(tab, updateAddress) {
  for (const candidate of projectTabs) {
    const selected = candidate === tab;
    candidate.setAttribute("aria-selected", String(selected));
    candidate.tabIndex = selected ? 0 : -1;
    document.getElementById(candidate.getAttribute("aria-controls")).hidden = !selected;
  }
  if (updateAddress && location.href !== tab.href) history.pushState(null, "", tab.href);
  document.dispatchEvent(new CustomEvent("project-tab-change", {detail: tab.dataset.projectTab}));
}

for (const tab of projectTabs) {
  tab.addEventListener("click", event => {
    if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    event.preventDefault();
    selectProjectTab(tab, true);
  });
  tab.addEventListener("keydown", event => {
    const index = projectTabs.indexOf(tab);
    const last = projectTabs.length - 1;
    const next = {
      ArrowLeft: (index + last) % projectTabs.length,
      ArrowRight: (index + 1) % projectTabs.length,
      Home: 0,
      End: last,
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    projectTabs[next].focus();
    selectProjectTab(projectTabs[next], true);
  });
}

window.addEventListener("popstate", () => {
  const key = new URLSearchParams(location.search).get("tab");
  const tab = projectTabs.find(item => item.dataset.projectTab === key) || projectTabs[0];
  if (tab) selectProjectTab(tab, false);
});

const usageCards = [...document.querySelectorAll("[data-stats-url]")];
const statsHistory = new WeakMap();
const historyWindow = 240000;
function formatMemory(bytes) {
  const unit = bytes >= 1073741824 ? "GiB" : "MiB";
  return (bytes / (unit === "GiB" ? 1073741824 : 1048576)).toFixed(1) + " " + unit;
}

function formatRate(bytes) {
  if (bytes < 1024) return Math.round(bytes) + " B/s";
  const unit = bytes >= 1048576 ? "MiB/s" : "KiB/s";
  return (bytes / (unit === "MiB/s" ? 1048576 : 1024)).toFixed(1) + " " + unit;
}

const rateFields = ["rx", "tx", "read", "write"];
const trends = [
  ["cpu", [["cpu","#5268ee"]], 5, value => value.toFixed(1) + "%"],
  ["memory", [["memory","#9061dd"]], 1048576, formatMemory],
  ["network", [["rx","#107971"],["tx","#4664b4"]], 1024, formatRate],
  ["disk", [["read","#107971"],["write","#4664b4"]], 1024, formatRate],
];

function drawTrend(canvas, points, series, minimum) {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const top = Math.max(minimum, ...points.flatMap(point => series.map(([key]) => point[key] ?? 0))) * 1.12;
  ctx.strokeStyle = "#dfe6f4";
  ctx.setLineDash([3,4]);
  for (const fraction of [0.25, 0.5, 0.75, 1]) {
    ctx.beginPath();
    ctx.moveTo(0, height * fraction - 1);
    ctx.lineTo(width, height * fraction - 1);
    ctx.stroke();
  }
  ctx.setLineDash([]);
  const end = Date.now();
  const start = Math.max(end - historyWindow, (points[0]?.time || end) - 4000);
  const span = Math.max(15000, end - start);
  const x = point => (point.time - (end - span)) / span * (width - 4);
  const y = value => height - 2 - value / top * (height - 5);
  canvas.onpointermove = event => {
    const pos = event.clientX - canvas.getBoundingClientRect().left;
    const point = points.reduce((best,p) => !best || Math.abs(x(p)-pos) < Math.abs(x(best)-pos) ? p : best, null);
    if (!point) return;
    const labels = {cpu:"CPU", memory:"内存",rx:"收",tx:"发",read:"读",write:"写"};
    const values = series.map(([k]) => labels[k]+" "+(!Number.isFinite(point[k]) ? "—" :
      k==="cpu" ? point[k].toFixed(1)+"%" : k==="memory" ? formatMemory(point[k]) : formatRate(point[k])));
    canvas.nextElementSibling.textContent = new Date(point.time).toTimeString().slice(0,8)+" · "+values.join(" / ");
  };
  canvas.onpointerleave = () => {
    canvas.nextElementSibling.textContent = "刻度 0–" + trends.find(t=>t[1]===series)[3](top);
  };
  for (const [metric, color] of series) {
    const fill = ctx.createLinearGradient(0,0,0,height);
    fill.addColorStop(0,color+"44");
    fill.addColorStop(1,color+"02");
    ctx.fillStyle = fill;
    let last;
    for (const point of points) {
      if (last && Number.isFinite(last[metric]) && Number.isFinite(point[metric])) {
        ctx.beginPath();
        ctx.moveTo(x(last),height);
        ctx.lineTo(x(last),y(last[metric]));
        ctx.lineTo(x(point),y(point[metric]));
        ctx.lineTo(x(point),height);
        ctx.fill();
      }
      last = point;
    }
    ctx.beginPath();
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.8;
    let latest;
    let contiguous = false;
    for (const point of points) {
      if (!Number.isFinite(point[metric])) {
        contiguous = false;
        continue;
      }
      if (contiguous) ctx.lineTo(x(point), y(point[metric]));
      else ctx.moveTo(x(point), y(point[metric]));
      contiguous = true;
      latest = point;
    }
    ctx.stroke();
    if (latest) {
      ctx.beginPath();
      ctx.fillStyle = color;
      ctx.arc(x(latest), y(latest[metric]), 3, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  return top;
}

function renderTrend(card) {
  const points = statsHistory.get(card)?.points || [];
  for (const [name, series, minimum, format] of trends) {
    const canvas = card.querySelector('[data-series="' + name + '"]');
    const top = drawTrend(canvas, points, series, minimum);
    if (top && !canvas.matches(":hover")) card.querySelector("[data-" + name + "-scale]").textContent = "刻度 0–" + format(top);
  }
}

async function refreshUsage() {
  const panel = document.getElementById("panel-containers");
  if (panel && !panel.hidden && !document.hidden) {
    await Promise.allSettled(usageCards.map(async card => {
      const cpu = card.querySelector("[data-cpu]");
      const memory = card.querySelector("[data-memory]");
      const history = statsHistory.get(card) || {points:[]};
      const now = Date.now();
      const point = {time:now};
      try {
        const response = await fetch(card.dataset.statsUrl, {cache:"no-store", signal:AbortSignal.timeout(8000)});
        if (!response.ok) throw new Error();
        const sample = await response.json();
        const previous = history.previous;
        const comparable = sample.running && previous && now - previous.time < 15000;
        const systemDelta = comparable ? sample.system - previous.system : 0;
        const cpuDelta = comparable ? sample.cpu - previous.cpu : -1;
        if (systemDelta > 0 && cpuDelta >= 0 && sample.cpu !== null && previous.cpu !== null) {
          point.cpu = cpuDelta / systemDelta * sample.cpus * 100;
        }
        if (sample.running && sample.memory !== null) point.memory = sample.memory;
        if (comparable && now > previous.time) {
          for (const metric of rateFields) {
            if (Number.isFinite(sample[metric]) && Number.isFinite(previous[metric]) && sample[metric] >= previous[metric]) {
              point[metric] = (sample[metric] - previous[metric]) * 1000 / (now - previous.time);
            }
          }
        }
        history.previous = sample.running ? {...sample,time:now} : undefined;
        cpu.textContent = !sample.running ? "已停止" : point.cpu === undefined ? "采样中" : point.cpu.toFixed(1) + "%";
        memory.textContent = point.memory === undefined
          ? "—" : formatMemory(point.memory) + (sample.limit ? " / " + formatMemory(sample.limit) : "");
      } catch {
        history.previous = undefined;
        cpu.textContent = "暂不可用";
        memory.textContent = "—";
      }
      for (const metric of rateFields) {
        card.querySelector('[data-rate="' + metric + '"]').textContent = point[metric] === undefined ? "—" : formatRate(point[metric]);
      }
      history.points.push(point);
      history.points = history.points.filter(item => item.time >= now - historyWindow);
      statsHistory.set(card, history);
      renderTrend(card);
    }));
  }
  setTimeout(refreshUsage, 4000);
}
if (usageCards.length) {
  const chartObserver = new ResizeObserver(entries => {
    for (const entry of entries) renderTrend(entry.target);
  });
  for (const card of usageCards) chartObserver.observe(card);
  refreshUsage();
}

const terminal = document.getElementById("container-terminal");
if (terminal) {
  const title = document.getElementById("terminal-title");
  const rootStatus = document.getElementById("terminal-state");
  const rootScreen = document.getElementById("terminal-screen");
  const fullscreen = document.getElementById("terminal-fullscreen");
  const reconnectBtn = document.getElementById("terminal-reconnect");
  const shellSelect = document.getElementById("terminal-shell");
  const timerBadge = document.getElementById("terminal-timer");
  const fontDownBtn = document.getElementById("terminal-font-down");
  const fontUpBtn = document.getElementById("terminal-font-up");
  const copyBtn = document.getElementById("terminal-copy");
  const pasteBtn = document.getElementById("terminal-paste");
  const clearBtn = document.getElementById("terminal-clear");
  const exportBtn = document.getElementById("terminal-export");
  const tabBar = document.getElementById("terminal-tabs");
  const keys = [...terminal.querySelectorAll("[data-terminal-key]")];
  const cmdBtns = [...terminal.querySelectorAll("[data-terminal-cmd]")];
  const tabs = new Set();
  let active, serial = 0, origin, timerTick = null;
  let termFontSize = 14;
  try {
    const savedSize = Number(localStorage.getItem("dm-term-font"));
    if (Number.isFinite(savedSize) && savedSize >= 11 && savedSize <= 22) termFontSize = savedSize;
  } catch {}
  function refreshTimer() {
    if (!timerBadge) return;
    if (!active || !active.expiresAt) { timerBadge.hidden = true; return; }
    const rem = Math.max(0, Math.floor((active.expiresAt - Date.now()) / 1000));
    const mm = String(Math.floor(rem / 60)).padStart(2, "0");
    const ss = String(rem % 60).padStart(2, "0");
    timerBadge.textContent = mm + ":" + ss;
    timerBadge.hidden = false;
  }
  function setFontSize(next) {
    termFontSize = Math.max(11, Math.min(22, next));
    try { localStorage.setItem("dm-term-font", String(termFontSize)); } catch {}
    for (const t of tabs) t.applyFont?.(termFontSize);
  }
  if (fontDownBtn) fontDownBtn.onclick = () => setFontSize(termFontSize - 1);
  if (fontUpBtn) fontUpBtn.onclick = () => setFontSize(termFontSize + 1);
  if (copyBtn) copyBtn.onclick = async () => {
    const txt = active?.getSelection?.() || "";
    if (!txt) { window.dmToast?.("请先在终端内拖选文本", "info"); return; }
    try { await navigator.clipboard.writeText(txt); window.dmToast?.("已复制终端选区", "success"); }
    catch { window.dmToast?.("复制失败，请使用快捷键", "error"); }
  };
  if (pasteBtn) pasteBtn.onclick = async () => {
    if (!active) return;
    try {
      const txt = await navigator.clipboard.readText();
      if (txt) active.paste(txt);
    } catch {
      window.dmToast?.("无法读取剪贴板，请直接 Ctrl+V 粘贴", "info");
    }
  };
  if (clearBtn) clearBtn.onclick = () => active?.clear?.();
  if (exportBtn) exportBtn.onclick = () => {
    const dumped = active?.dumpBuffer?.() || "";
    if (!dumped) { window.dmToast?.("当前终端暂无可导出输出", "info"); return; }
    const blob = new Blob([dumped], {type:"text/plain;charset=utf-8"});
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = (active.button?.dataset?.terminalName || "container") + "-terminal.txt";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    window.dmToast?.("已导出终端输出", "success");
  };
  if (shellSelect) shellSelect.onchange = () => { if (active) active.connect(); };
  const plus = document.createElement("button"), closeTab = document.createElement("button");
  plus.textContent = "＋ 新会话";
  closeTab.textContent = "关闭当前";
  tabBar.hidden = false;
  tabBar.replaceChildren(plus, closeTab);
  function select(item) {
    active = item;
    for (const t of tabs) {
      t.screen.hidden = t.status.hidden = t !== item;
      t.tab.setAttribute("aria-selected", String(t === item));
    }
    item.focus();
    refreshTimer();
  }
  function add(button) {
    if (tabs.size >= 5) return window.dmToast?.("最多打开 5 个会话","error");
    if (!tabs.size) origin = button;
    const screen = document.createElement("div"), status = document.createElement("span");
    screen.style.height = "100%";
    rootScreen.append(screen);
    rootStatus.append(status);
    const tab = document.createElement("button");
    tab.role = "tab";
    tab.textContent = button.dataset.terminalName + " · " + (++serial);
    tabBar.insertBefore(tab, plus);
    const item = {screen,status,tab,button};
    tabs.add(item);
    tab.onclick = () => select(item);
    let lastTarget;
    function controls() {
      if (active !== item) return;
      reconnectBtn.hidden = !!current || !view;
      for (const b of [...keys,...cmdBtns]) b.disabled = !current;
    }
    const sequences = {tab:"\t", up:"\x1b[A", down:"\x1b[B", left:"\x1b[D", right:"\x1b[C", interrupt:"\x03", clear:"\x0c", eof:"\x04"};
    let current;
    let view;
    let fit;
    let generation = 0;
    let opener;

    function post(url, fields, keepalive = false) {
      return fetch(url, {
        method:"POST",
        headers:{"X-Requested-With":"XMLHttpRequest"},
        body:new URLSearchParams({...fields, csrf:terminal.dataset.csrf}),
        keepalive,
      });
    }

    function stop() {
      generation += 1;
      const session = current;
      current = undefined;
      item.expiresAt = 0;
      if (session) {
        clearTimeout(session.timer);
        post(session.url, {close:"yes"}, true).catch(() => {});
      }
      view?.dispose();
      view = undefined;
      fit = undefined;
      screen.replaceChildren();
      controls();
      if (active === item) refreshTimer();
    }

    async function exchange(session) {
      session.busy = true;
      try {
        const chars = [...session.pending];
        const fields = {input:chars.slice(0, 768).join(""), ...session.size};
        session.pending = chars.slice(768).join("");
        session.size = undefined;
        const response = await post(session.url, fields);
        if (!response.ok) throw new Error();
        const reply = await response.json();
        if (current !== session) return;
        view.write(Uint8Array.from(atob(reply.output), char => char.charCodeAt(0)));
        if (reply.closed) {
          current = undefined;
          view.options.disableStdin = true;
        controls();
          if (active === item && reconnectBtn && lastTarget) reconnectBtn.hidden = false;
          status.textContent = "终端已结束";
          return;
        }
        session.timer = setTimeout(() => exchange(session), session.pending || session.size ? 0 : 160);
      } catch {
        if (current !== session) return;
        const url = session.url;
        current = undefined;
        view.options.disableStdin = true;
        controls();
        post(url, {close:"yes"}, true).catch(() => {});
        controls();
        if (active === item && reconnectBtn && lastTarget) reconnectBtn.hidden = false;
        status.textContent = "终端连接已中断";
      } finally {
        session.busy = false;
      }
    }

    function wake() {
      if (!current || current.busy) return;
      clearTimeout(current.timer);
      exchange(current);
    }

    function send(data) {
      if (!current) return;
      if (current.pending.length + data.length > 32000) {
        status.textContent = "单次粘贴内容过长，请分段发送。";
        return;
      }
      current.pending += data;
      wake();
    }

    const terminalObserver = new ResizeObserver(() => {
      if (screen.offsetWidth && terminal.open) fit?.fit();
    });
    terminalObserver.observe(screen);

    async function connectTerminal(targetUrl, targetName, btn) {
        stop();
        lastTarget = { url: targetUrl, name: targetName, opener: btn };
        reconnectBtn.hidden = true;
        const opening = generation;
        opener = btn;
        title.textContent = targetName + " · 终端";
        title.title = title.textContent;
        if (!terminal.open) terminal.showModal();
        if (!window.Terminal || !window.FitAddon) {
          status.textContent = "终端组件未加载，请刷新页面。";
          return;
        }
        status.textContent = "正在连接…";
        view = new window.Terminal({cursorBlink:true, lineHeight:1.25, fontSize:termFontSize, scrollback:3000,
                                    disableStdin:true, theme:{background:"#101827",foreground:"#e2ecff",cursor:"#67e8d2",selectionBackground:"#43528f",green:"#60dfba",blue:"#89adff"}});
        view.attachCustomKeyEventHandler(ev => {
          if (ev.type === "keydown" && ev.ctrlKey && ev.shiftKey && ev.key.toLowerCase() === "c") {
            const sel = view.getSelection();
            if (sel) navigator.clipboard?.writeText(sel).catch(() => {});
            return false;
          }
          if (ev.type === "keydown" && ev.ctrlKey && ev.shiftKey && ev.key.toLowerCase() === "v") {
            navigator.clipboard?.readText().then(t => { if (t) send(t); }).catch(() => {});
            return false;
          }
          return true;
        });
        fit = new window.FitAddon.FitAddon();
        view.loadAddon(fit);
        view.open(screen);
        view.onData(send);
        view.onResize(({rows, cols}) => {
          if (current) {
            current.size = {rows:Math.min(300, rows),cols:Math.min(500, cols)};
            wake();
          }
        });
        fit.fit();
        try {
          const chosenShell = shellSelect?.value || "auto";
          const result = await post(targetUrl, {shell: chosenShell});
          const reply = await result.json();
          if (!result.ok) throw new Error(reply.message || "终端连接失败");
          const url = "/workbench/terminal/" + reply.token;
          if (generation !== opening || !terminal.open) {
            post(url, {close:"yes"}, true).catch(() => {});
            return;
          }
          current = {url, pending:"", size:{rows:Math.min(300,view.rows),cols:Math.min(500,view.cols)}};
          item.expiresAt = Date.now() + 600000;
          if (!timerTick) timerTick = setInterval(refreshTimer, 1000);
          status.textContent = `已连接 (${reply.shell || chosenShell}) · 会话最长 10 分钟`;
          view.options.disableStdin = false;
          controls();
          if (active === item) { refreshTimer(); view.focus(); }
          wake();
        } catch (error) {
          if (generation === opening) {
            status.textContent = error.message;
            if (active === item && reconnectBtn && lastTarget) reconnectBtn.hidden = false;
          }
        }
    }
    item.connect = () => connectTerminal(button.dataset.terminalUrl,button.dataset.terminalName,button);
    item.focus = () => {controls(); fit?.fit(); view?.focus()};
    item.send = b => {send(b.dataset.terminalCmd || sequences[b.dataset.terminalKey]); view?.focus()};
    item.paste = text => {send(text); view?.focus()};
    item.getSelection = () => view?.getSelection() || "";
    item.clear = () => {view?.clear(); view?.focus()};
    item.applyFont = size => {if (view) {view.options.fontSize = size; fit?.fit();}};
    item.dumpBuffer = () => {
      if (!view?.buffer?.active) return "";
      const buf = view.buffer.active;
      const lines = [];
      for (let i = 0; i < buf.length; i++) {
        const line = buf.getLine(i);
        if (line) lines.push(line.translateToString(true));
      }
      while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
      return lines.join("\n");
    };
    item.stop = () => {terminalObserver.disconnect(); stop(); screen.remove(); status.remove(); tab.remove(); tabs.delete(item)};
    select(item);
    item.connect();
  }
  plus.onclick = () => active && add(active.button);
  closeTab.onclick = () => {
    active.stop();
    if (tabs.size) select([...tabs].at(-1));
    else terminal.close();
  };
  reconnectBtn.onclick = () => active?.connect();
  for (const button of document.querySelectorAll("[data-terminal-url]"))
    button.addEventListener("click", () => add(button));
  for (const btn of [...cmdBtns,...keys]) btn.onclick = () => active?.send(btn);
  function stop() {
    for (const item of tabs) item.stop();
    active = null;
    if (timerTick) { clearInterval(timerTick); timerTick = null; }
    refreshTimer();
  }
  function syncFullscreen() {
    const expanded = document.fullscreenElement === terminal || terminal.classList.contains("terminal-expanded");
    fullscreen.setAttribute("aria-pressed", String(expanded));
    fullscreen.textContent = expanded ? "退出全屏" : "全屏";
  }

  fullscreen.addEventListener("click", async () => {
    if (document.fullscreenElement === terminal) await document.exitFullscreen();
    else if (terminal.classList.contains("terminal-expanded")) terminal.classList.remove("terminal-expanded");
    else if (terminal.requestFullscreen) {
      try { await terminal.requestFullscreen(); }
      catch { terminal.classList.add("terminal-expanded"); }
    } else terminal.classList.add("terminal-expanded");
    syncFullscreen();
    active?.focus();
  });
  document.addEventListener("fullscreenchange", syncFullscreen);
  document.getElementById("terminal-close").addEventListener("click", () => terminal.close());
  terminal.addEventListener("close", () => {
    if (document.fullscreenElement === terminal) document.exitFullscreen().catch(() => {});
    terminal.classList.remove("terminal-expanded");
    syncFullscreen();
    stop();
    if (origin?.isConnected && !origin.disabled) origin.focus({preventScroll:true});
    origin = null;
  });
  window.addEventListener("pagehide", stop);
}
const upgradePlanner = document.querySelector(".image-upgrade-plan");
if (upgradePlanner) {
  const fetchTags = upgradePlanner.querySelector("[data-fetch-tags]");
  const status = upgradePlanner.querySelector("[data-image-status]");
  const preview = upgradePlanner.querySelector("[data-image-preview]");
  const results = upgradePlanner.querySelector("[data-image-results]");
  const apply = upgradePlanner.querySelector("[data-image-apply]");
  const choices = [...preview.querySelectorAll("[data-image-choice]")];
  let revision = 0;

  function clearPreview() {
    revision += 1;
    apply.hidden = true;
    apply.elements.image_plan.value = "";
    results.hidden = true;
    results.replaceChildren();
  }

  async function jsonResponse(response) {
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.message || "操作失败，请重试。");
    return data;
  }

  fetchTags.addEventListener("click", async () => {
    fetchTags.disabled = true;
    status.textContent = "正在查询各服务的可选标签…";
    try {
      const catalog = await jsonResponse(await fetch(upgradePlanner.dataset.tagUrl, {
        cache:"no-store", headers:{"X-Requested-With":"XMLHttpRequest"},
      }));
      let count = 0;
      for (const choice of choices) {
        const service = choice.dataset.imageChoice;
        const data = catalog[service] || {tags:[]};
        const current = preview.elements.namedItem("tag_" + service).value;
        choice.replaceChildren(new Option("保持当前", ""), ...data.tags.map(tag => new Option(tag, tag)));
        if (data.tags.includes(current)) choice.value = current;
        [...upgradePlanner.querySelectorAll("[data-tag-note]")].find(note => note.dataset.tagNote === service).textContent = data.note || "";
        count += data.tags.length;
      }
      status.textContent = count ? "已找到 " + count + " 个可选标签。" : "暂无可选标签，请查看各服务提示。";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      fetchTags.disabled = false;
    }
  });

  for (const choice of choices) choice.addEventListener("change", () => {
    preview.elements.namedItem("tag_" + choice.dataset.imageChoice).value = choice.value;
    clearPreview();
    status.textContent = "";
  });

  preview.addEventListener("input", event => {
    if (event.target.matches('input[name^="tag_"]')) {
      const choice = choices.find(item => item.dataset.imageChoice === event.target.name.slice(4));
      choice.value = [...choice.options].some(option => option.value === event.target.value) ? event.target.value : "";
    }
    clearPreview();
    status.textContent = "";
  });

  preview.addEventListener("submit", async event => {
    event.preventDefault();
    clearPreview();
    const checking = revision;
    const button = event.submitter || preview.querySelector("button");
    button.disabled = true;
    status.textContent = "正在核对所选镜像与当前平台…";
    try {
      const data = await jsonResponse(await fetch(preview.action, {
        method:"POST", headers:{"X-Requested-With":"XMLHttpRequest"},
        body:new URLSearchParams(new FormData(preview)),
      }));
      if (checking !== revision) return;
      for (const item of data.services) {
        const row = document.createElement("div");
        row.className = "image-preview-row";
        const name = document.createElement("strong");
        name.textContent = item.name;
        const from = document.createElement("code");
        from.textContent = item.current;
        const to = document.createElement("code");
        to.textContent = item.target;
        const detail = document.createElement("span");
        detail.className = "meta";
        detail.textContent = item.error || "已核对平台 · " + item.digest;
        row.append(name,from,to,detail);
        results.append(row);
      }
      results.hidden = false;
      apply.elements.image_plan.value = data.plan || "";
      apply.hidden = !data.plan;
      status.textContent = data.plan ? "请核对当前镜像与目标镜像。" : "有目标镜像无法验证，请调整标签。";
    } catch (error) {
      if (checking === revision) status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

window.addEventListener("pageshow", () => {
  for (const button of document.querySelectorAll("button[data-original]")) {
    button.disabled = false;
    button.textContent = button.dataset.original;
    button.form.removeAttribute("aria-busy");
  }
});

const editor = document.getElementById("compose-editor");
if (editor) {
  const numbers = document.getElementById("numbers");
  const highlight = document.getElementById("compose-highlight");
  const lintEl = document.getElementById("yaml-lint");
  const expand = document.getElementById("editor-expand");
  const diagnoseBtn = document.getElementById("editor-diagnose");
  const diagBox = document.getElementById("compose-diag-box");
  const pickDirBtn = document.getElementById("editor-pick-dir");
  const copyBtn = document.getElementById("editor-copy");
  const formatBtn = document.getElementById("editor-format");
  const draft = document.getElementById("draft-state");
  const apply = document.getElementById("apply-draft");
  const applyTop = document.getElementById("apply-draft-top");
  const invalid = !!document.querySelector("#panel-compose .compose-error");
  const YAML_KEYS = [
    "services", "image", "container_name", "restart", "ports", "environment",
    "volumes", "healthcheck", "depends_on", "networks", "network_mode",
    "command", "entrypoint", "labels", "devices", "privileged", "logging", "env_file"
  ];
  const BOOL_WORDS = new Set(["true", "false", "yes", "no", "null", "~", "always", "unless-stopped", "on-failure"]);
  let lines = 0;
  let lintIssues = [];
  let lintCursor = 0;
  let serverLintError = null;

  function escHtml(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function highlightVars(escaped) {
    return escaped.replace(/\$\{[^}\n]+\}|\$[A-Za-z_][A-Za-z0-9_]*/g, m => `<span class="yv">${m}</span>`);
  }

  function splitInlineComment(raw, allowLeadingComment = true) {
    let quote = "";
    for (let i = 0; i < raw.length; i++) {
      const ch = raw[i];
      if (quote) {
        if (ch === "\\" && quote === '"' && i + 1 < raw.length) { i++; continue; }
        if (ch === quote) quote = "";
        continue;
      }
      if (ch === "'" || ch === '"') { quote = ch; continue; }
      if (ch === "#" && ((allowLeadingComment && i === 0) || (i > 0 && /\s/.test(raw[i - 1])))) {
        return [raw.slice(0, i), raw.slice(i)];
      }
    }
    return [raw, ""];
  }

  function highlightScalar(val) {
    const m = val.match(/^(\s*)(.*?)(\s*)$/);
    const lead = m[1], core = m[2], trail = m[3];
    if (!core) return escHtml(val);
    if ((core.startsWith("'") && core.endsWith("'") && core.length >= 2) ||
        (core.startsWith('"') && core.endsWith('"') && core.length >= 2)) {
      const body = core.startsWith('"') ? highlightVars(escHtml(core)) : escHtml(core);
      return escHtml(lead) + `<span class="ys">${body}</span>` + escHtml(trail);
    }
    if (BOOL_WORDS.has(core.toLowerCase())) {
      return escHtml(lead) + `<span class="yb">${escHtml(core)}</span>` + escHtml(trail);
    }
    if (/^-?\d+(\.\d+)?$/.test(core) || /^(?:\d{1,3}(?:\.\d{1,3}){3}:)?\d+(?:-\d+)?:\d+(?:-\d+)?(?:\/(?:tcp|udp))?$/i.test(core)) {
      return escHtml(lead) + `<span class="yn">${escHtml(core)}</span>` + escHtml(trail);
    }
    if (/^https?:\/\/\S+$/i.test(core)) {
      return escHtml(lead) + `<span class="yurl">${highlightVars(escHtml(core))}</span>` + escHtml(trail);
    }
    if (/^[|>][+-]?\d*$/.test(core)) {
      return escHtml(lead) + `<span class="yp">${escHtml(core)}</span>` + escHtml(trail);
    }
    if (/^[\[{].*[\]}]$/.test(core)) {
      const colored = escHtml(core).replace(/([\[\]{},:])/g, '<span class="yp">$1</span>');
      return escHtml(lead) + highlightVars(colored) + escHtml(trail);
    }
    return escHtml(lead) + highlightVars(escHtml(core)) + escHtml(trail);
  }

  function highlightValue(raw, allowLeadingComment = true) {
    if (!raw) return "";
    const [valPart, commentPart] = splitInlineComment(raw, allowLeadingComment);
    return highlightScalar(valPart) + (commentPart ? `<span class="yc">${escHtml(commentPart)}</span>` : "");
  }

  function analyzeAndHighlight(text) {
    const rawLines = text.split("\n");
    const issues = [];
    const issueByLine = new Map();
    const recordIssue = (lineNo, col, level, msg) => {
      issues.push({ line: lineNo, col, level, msg });
      if (!issueByLine.has(lineNo) || level === "err") issueByLine.set(lineNo, level);
    };

    const scopes = [{ indent: -1, keys: new Map() }];
    let blockIndent = null;
    const htmlLines = [];

    for (let i = 0; i < rawLines.length; i++) {
      const line = rawLines[i];
      const lineNo = i + 1;
      const trimmed = line.trim();

      if (blockIndent !== null) {
        const leadingSpaces = (line.match(/^ */)?.[0] || "").length;
        if (!trimmed || leadingSpaces > blockIndent) {
          htmlLines.push(`<span class="ys">${highlightVars(escHtml(line))}</span>`);
          continue;
        }
        blockIndent = null;
      }

      const hasTab = /^[ \t]*\t/.test(line);
      if (hasTab) {
        recordIssue(lineNo, line.indexOf("\t") + 1, "err", `第 ${lineNo} 行包含 Tab 缩进，YAML 请使用空格`);
      }

      let rendered = "";
      if (!trimmed) {
        rendered = escHtml(line);
      } else if (trimmed.startsWith("#")) {
        rendered = `<span class="yc">${escHtml(line)}</span>`;
      } else {
        const listMatch = line.match(/^([ \t]*)(-)(\s+(.*)|)$/);
        if (listMatch) {
          const indentStr = listMatch[1], dash = listMatch[2], afterDash = listMatch[3] || "";
          const indent = indentStr.length;
          if (!hasTab) while (scopes.length > 1 && scopes.at(-1).indent >= indent) scopes.pop();
          const payloadMatch = afterDash.match(/^(\s+)(.*)$/);
          if (payloadMatch) {
            const gap = payloadMatch[1], payload = payloadMatch[2];
            const inlineMap = payload.match(/^([A-Za-z0-9_.-]+|"[^"]*"|'[^']*')(\s*:)(?=\s|$)(.*)$/);
            const envAssign = !inlineMap && payload.match(/^([A-Za-z_][A-Za-z0-9_.-]*)(=)(.*)$/);
            if (inlineMap) {
              const rawKey = inlineMap[1], colon = inlineMap[2], rest = inlineMap[3];
              const keyName = rawKey.replace(/^['"]|['"]$/g, "");
              const itemIndent = indent + 1 + gap.length;
              const fresh = new Map([[keyName, lineNo]]);
              if (!hasTab) scopes.push({ indent: itemIndent, keys: fresh });
              if (/^\s+#\S/.test(rest)) {
                recordIssue(lineNo, itemIndent + rawKey.length + colon.length + 2, "warn",
                  `第 ${lineNo} 行值以 # 开头会被 YAML 当作注释，如为实际值请用单引号 '...' 包裹`);
              }
              if (/^[|>][+-]?\d*(\s+#.*)?$/.test(rest.trim())) blockIndent = itemIndent;
              rendered = escHtml(indentStr) + `<span class="yp">${dash}</span>` + escHtml(gap) +
                `<span class="yk">${escHtml(rawKey)}</span><span class="yp">${escHtml(colon)}</span>` +
                highlightValue(rest);
            } else if (envAssign) {
              rendered = escHtml(indentStr) + `<span class="yp">${dash}</span>` + escHtml(gap) +
                `<span class="yk">${escHtml(envAssign[1])}</span><span class="yp">=</span>` +
                highlightValue(envAssign[3], false);
            } else {
              if (/^#\S/.test(payload)) {
                recordIssue(lineNo, indent + 1 + gap.length + 1, "warn",
                  `第 ${lineNo} 行列表项以 # 开头会被 YAML 当作注释，如为实际值请用单引号 '...' 包裹`);
              }
              rendered = escHtml(indentStr) + `<span class="yp">${dash}</span>` + escHtml(gap) + highlightValue(payload);
            }
          } else {
            rendered = escHtml(indentStr) + `<span class="yp">${dash}</span>`;
          }
        } else {
          const mapMatch = line.match(/^([ \t]*)([A-Za-z0-9_.-]+|"[^"]*"|'[^']*')(\s*:)(?=\s|$)(.*)$/);
          if (mapMatch) {
            const indentStr = mapMatch[1], rawKey = mapMatch[2], colon = mapMatch[3], rest = mapMatch[4];
            const indent = indentStr.length;
            if (!hasTab) {
              while (scopes.length > 1 && scopes.at(-1).indent > indent) scopes.pop();
              if (scopes.at(-1).indent < indent) scopes.push({ indent, keys: new Map() });
              const keyName = rawKey.replace(/^['"]|['"]$/g, "");
              const activeScope = scopes.at(-1);
              if (activeScope.keys.has(keyName)) {
                const prevLine = activeScope.keys.get(keyName);
                recordIssue(lineNo, indent + 1, "err", `第 ${lineNo} 行键名重复（与第 ${prevLine} 行冲突）：${keyName}`);
              } else {
                activeScope.keys.set(keyName, lineNo);
              }
            }
            if (/^\s+#\S/.test(rest)) {
              recordIssue(lineNo, indent + rawKey.length + colon.length + 2, "warn",
                `第 ${lineNo} 行值以 # 开头会被 YAML 当作注释，如为实际值请用单引号 '...' 包裹`);
            }
            if (/^[|>][+-]?\d*(\s+#.*)?$/.test(rest.trim())) blockIndent = indent;
            const keyClass = indent === 0 ? "yk-top" : "yk";
            rendered = escHtml(indentStr) + `<span class="${keyClass}">${escHtml(rawKey)}</span>` +
              `<span class="yp">${escHtml(colon)}</span>` + highlightValue(rest);
          } else {
            rendered = highlightValue(line);
          }
        }
      }

      const level = issueByLine.get(lineNo);
      if (level) {
        rendered = `<span class="${level === "err" ? "yerr" : "ywarn"}">${rendered}</span>`;
      }
      htmlLines.push(rendered);
    }

    return {
      html: htmlLines.join("\n") + (text.endsWith("\n") ? " " : ""),
      issues
    };
  }

  function renderLintStatus() {
    if (!lintEl) return;
    const all = serverLintError ? [serverLintError, ...lintIssues] : lintIssues;
    lintEl.classList.remove("is-ok", "is-warn", "is-err");
    if (!all.length) {
      lintEl.textContent = "✓ 语法检查正常";
      lintEl.classList.add("is-ok");
      lintEl.title = "未发现缩进、重复键名或注释语法风险";
      return;
    }
    const first = all[0];
    const extra = all.length > 1 ? `（共 ${all.length} 处，点击跳转）` : "（点击跳转）";
    lintEl.textContent = `⚠ ${first.msg}${extra}`;
    lintEl.classList.add(first.level === "err" ? "is-err" : "is-warn");
    lintEl.title = all.map(item => item.msg).join("\n");
  }

  function jumpToLineCol(lineNo, colNo = 1) {
    const rawLines = editor.value.split("\n");
    const targetLine = Math.max(1, Math.min(lineNo, rawLines.length));
    let offset = 0;
    for (let i = 0; i < targetLine - 1; i++) offset += rawLines[i].length + 1;
    const colOffset = Math.max(0, Math.min((colNo || 1) - 1, rawLines[targetLine - 1].length));
    const pos = offset + colOffset;
    editor.focus();
    editor.setSelectionRange(pos, pos);
    const lineHeight = parseFloat(getComputedStyle(editor).lineHeight) || 23;
    editor.scrollTop = Math.max(0, (targetLine - 4) * lineHeight);
    syncScroll();
    position();
  }

  function replaceTextPreserveUndo(text, start, end) {
    editor.focus();
    editor.setSelectionRange(start, end);
    let ok = false;
    try { ok = document.execCommand("insertText", false, text); } catch { ok = false; }
    if (!ok) {
      editor.setRangeText(text, start, end, "end");
      editor.dispatchEvent(new Event("input"));
    }
  }

  function syncScroll() {
    if (numbers) numbers.scrollTop = editor.scrollTop;
    if (highlight) {
      highlight.scrollTop = editor.scrollTop;
      highlight.scrollLeft = editor.scrollLeft;
    }
  }

  function position() {
    const before = editor.value.slice(0, editor.selectionStart).split("\n");
    document.getElementById("position").textContent = "行 " + before.length + "，列 " + (before.at(-1).length + 1);
  }

  function syncEditor() {
    serverLintError = null;
    const count = editor.value.split("\n").length;
    if (count !== lines) {
      numbers.textContent = Array.from({ length: count }, (_, i) => i + 1).join("\n");
      lines = count;
    }
    const result = analyzeAndHighlight(editor.value);
    if (highlight) highlight.innerHTML = result.html;
    lintIssues = result.issues;
    lintCursor = 0;
    renderLintStatus();
    syncScroll();
    const dirty = invalid || editor.value !== editor.defaultValue;
    draft.textContent = dirty ? "未保存 · 请先校验" : "共 " + lines + " 行";
    draft.classList.toggle("dirty", dirty);
    if (apply) apply.disabled = dirty;
    if (applyTop) applyTop.disabled = dirty;
    position();
  }

  editor.oninput = syncEditor;
  editor.onscroll = syncScroll;
  editor.onkeyup = editor.onclick = editor.onselect = position;
  editor.onkeydown = e => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      const save = document.getElementById("save-draft-only") || editor.form.querySelector("button.primary");
      if (save && !save.disabled) editor.form.requestSubmit(save);
      return;
    }
    if (e.key === "Tab") {
      e.preventDefault();
      const start = editor.selectionStart, end = editor.selectionEnd;
      const val = editor.value;
      const lineStart = start === 0 ? 0 : val.lastIndexOf("\n", start - 1) + 1;
      if (e.shiftKey) {
        const lineEnd = start === end ? (val.indexOf("\n", end) === -1 ? val.length : val.indexOf("\n", end)) : end;
        const selected = val.slice(lineStart, lineEnd);
        const updated = selected.replace(/^(?:  |\t)/gm, "");
        if (updated !== selected) {
          replaceTextPreserveUndo(updated, lineStart, lineEnd);
          if (start === end) {
            const removed = selected.length - updated.length;
            const newPos = Math.max(lineStart, start - removed);
            editor.setSelectionRange(newPos, newPos);
          } else {
            editor.setSelectionRange(lineStart, lineStart + updated.length);
          }
        }
        return;
      }
      if (start !== end && val.slice(start, end).includes("\n")) {
        const selected = val.slice(lineStart, end);
        const updated = selected.replace(/^/gm, "  ");
        replaceTextPreserveUndo(updated, lineStart, end);
        editor.setSelectionRange(lineStart, lineStart + updated.length);
        return;
      }
      const lineBefore = val.slice(lineStart, start);
      const keyPrefix = lineBefore.match(/^(?:\s*(?:-\s+)?)([a-z_]+)$/)?.[1];
      const matchedKey = keyPrefix && YAML_KEYS.find(k => k.startsWith(keyPrefix) && k !== keyPrefix);
      if (matchedKey) {
        replaceTextPreserveUndo(matchedKey.slice(keyPrefix.length) + ": ", start, end);
      } else {
        replaceTextPreserveUndo("  ", start, end);
      }
      return;
    }
    if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const start = editor.selectionStart, end = editor.selectionEnd;
      const val = editor.value;
      const lineStart = start === 0 ? 0 : val.lastIndexOf("\n", start - 1) + 1;
      const lineBefore = val.slice(lineStart, start);
      const baseIndent = lineBefore.match(/^ */)?.[0] || "";
      const trimmedBefore = lineBefore.trim();
      const extraIndent = (trimmedBefore && !trimmedBefore.startsWith("#") && trimmedBefore.endsWith(":")) ? "  " : "";
      if (baseIndent || extraIndent) {
        e.preventDefault();
        replaceTextPreserveUndo("\n" + baseIndent + extraIndent, start, end);
      }
    }
  };

  if (lintEl) {
    lintEl.onclick = () => {
      const all = serverLintError ? [serverLintError, ...lintIssues] : lintIssues;
      if (!all.length) return;
      const target = all[lintCursor % all.length];
      lintCursor = (lintCursor + 1) % all.length;
      jumpToLineCol(target.line, target.col);
    };
  }

  if (diagnoseBtn && diagBox) {
    function replacePortOnLine(lineNo, oldPort, newPort) {
      const val = editor.value;
      const split = val.split("\n");
      const idx = Math.max(0, Math.min(split.length - 1, lineNo - 1));
      const line = split[idx];
      let offset = 0;
      for (let i = 0; i < idx; i++) offset += split[i].length + 1;
      const rx = new RegExp(`(^\\s*-\\s*['"]?(?:(?:\\[[^\\]]+\\]|[^:\\s/'"]+):)?)(${oldPort})(?=(?:-\\d+)?:\\d+)`);
      const m = line.match(rx);
      if (m) {
        const start = offset + m[1].length;
        replaceTextPreserveUndo(String(newPort), start, start + String(oldPort).length);
        jumpToLineCol(lineNo, m[1].length + 1);
        return true;
      }
      const pm = line.match(new RegExp(`(published\\s*:\\s*['"]?)(${oldPort})(['"]?)`));
      if (pm) {
        const start = offset + pm.index + pm[1].length;
        replaceTextPreserveUndo(String(newPort), start, start + String(oldPort).length);
        jumpToLineCol(lineNo, pm.index + pm[1].length + 1);
        return true;
      }
      return false;
    }

    function renderDiagResult(data) {
      diagBox.replaceChildren();
      diagBox.hidden = false;
      if (!data.ok) {
        const p = document.createElement("div");
        p.className = "diag-item diag-err";
        p.textContent = `语法校验失败（第 ${data.line || 1} 行）：${data.error || "YAML 格式错误"}`;
        diagBox.append(p);
        return;
      }
      const ports = data.ports || [];
      const diff = data.runtime_diff || [];
      if (!ports.length && !diff.length) {
        const ok = document.createElement("div");
        ok.className = "diag-item diag-ok";
        ok.textContent = `✓ 已检查 ${data.checked_ports || 0} 个端口映射：无冲突或 NAS 保留端口警告，且与当前运行容器配置一致。`;
        diagBox.append(ok);
        return;
      }
      for (const item of ports) {
        const row = document.createElement("div");
        row.className = "diag-item " + (item.level === "error" ? "diag-err" : "diag-warn");
        const txt = document.createElement("span");
        txt.textContent = `${item.level === "error" ? "⛔" : "⚠️"} 第 ${item.line} 行（${item.service}）：${item.reason}`;
        const ops = document.createElement("span");
        ops.className = "diag-ops";
        const jump = document.createElement("button");
        jump.type = "button";
        jump.textContent = `定位第 ${item.line} 行`;
        jump.onclick = () => jumpToLineCol(item.line, 1);
        ops.append(jump);
        if (item.suggested_port) {
          const fix = document.createElement("button");
          fix.type = "button";
          fix.className = "diag-fix-btn";
          fix.textContent = `🎲 改为 ${item.suggested_port}`;
          fix.onclick = () => {
            if (replacePortOnLine(item.line, item.host_port, item.suggested_port)) {
              diagnoseBtn.click();
            }
          };
          ops.append(fix);
        }
        row.append(txt, ops);
        diagBox.append(row);
      }
      if (diff.length) {
        const title = document.createElement("div");
        title.className = "diag-section-title";
        title.textContent = `与当前运行容器的配置差异（${diff.length} 项）`;
        diagBox.append(title);
        for (const d of diff) {
          const row = document.createElement("div");
          row.className = "diag-item diag-diff";
          row.textContent = `• [${d.service} · ${d.field}] ${d.action}：${d.detail}`;
          diagBox.append(row);
        }
      }
    }

    diagnoseBtn.onclick = async () => {
      const url = editor.form?.dataset?.diagnoseUrl;
      if (!url) return;
      const csrf = editor.form?.querySelector('input[name="csrf"]')?.value || "";
      const body = new URLSearchParams({ compose: editor.value });
      if (csrf) body.set("csrf", csrf);
      const orig = diagnoseBtn.textContent;
      diagnoseBtn.disabled = true;
      diagnoseBtn.textContent = "检查中…";
      try {
        const res = await fetch(url, { method: "POST", body });
        const data = await res.json().catch(() => null);
        if (!data) {
          renderDiagResult({ ok: false, error: "诊断接口返回异常，请稍后重试" });
        } else {
          renderDiagResult(data);
        }
      } catch {
        renderDiagResult({ ok: false, error: "网络异常，无法执行端口与运行态检查" });
      } finally {
        diagnoseBtn.disabled = false;
        diagnoseBtn.textContent = orig;
      }
    };
  }

  if (pickDirBtn) {
    pickDirBtn.onclick = () => {
      if (typeof window.dmOpenHostFolderPicker !== "function") return;
      const val = editor.value;
      const start = editor.selectionStart;
      const end = editor.selectionEnd;
      const lineStart = start === 0 ? 0 : val.lastIndexOf("\n", start - 1) + 1;
      const nextNl = val.indexOf("\n", start);
      const lineEnd = nextNl === -1 ? val.length : nextNl;
      const lineText = val.slice(lineStart, lineEnd);
      // Detect an existing host mount path on the cursor's line (e.g. "      - /tmp/zfsv3/...:/data")
      const volMatch = lineText.match(/^(\s*-\s+)(['"]?)(\/[^:'"\s]+)(['"]?)(:.*)?$/);
      const initialPath = volMatch ? volMatch[3] : "";
      const csrf = editor.form?.querySelector('input[name="csrf"]')?.value || "";
      window.dmOpenHostFolderPicker({
        opener: pickDirBtn,
        title: volMatch ? "替换当前行宿主机挂载目录" : "选择或查找宿主机目录",
        initialPath,
        csrf,
        pickLabel: volMatch ? "替换当前行路径" : "插入到光标处",
        onPick: chosen => {
          if (volMatch && start === end) {
            const pathOffset = lineStart + volMatch[1].length + volMatch[2].length;
            replaceTextPreserveUndo(chosen, pathOffset, pathOffset + volMatch[3].length);
            return;
          }
          if (start !== end) {
            replaceTextPreserveUndo(chosen, start, end);
            return;
          }
          // Check if cursor sits on a blank/indented line right inside a `volumes:` block
          const beforeLines = val.slice(0, lineStart).split("\n");
          let inVolumes = false;
          for (let i = beforeLines.length - 1; i >= 0; i--) {
            const t = beforeLines[i].trim();
            if (!t || t.startsWith("#")) continue;
            if (t === "volumes:") { inVolumes = true; break; }
            if (t.startsWith("- ")) continue;
            break;
          }
          const lineBefore = val.slice(lineStart, start);
          if (inVolumes && /^\s*$/.test(lineBefore)) {
            replaceTextPreserveUndo((lineBefore ? "" : "      ") + `- ${chosen}:/data`, start, end);
          } else {
            replaceTextPreserveUndo(chosen, start, end);
          }
        },
      });
    };
  }

  if (copyBtn) {
    copyBtn.onclick = async () => {
      const text = editor.value;
      let copied = false;
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(text);
          copied = true;
        }
      } catch { copied = false; }
      if (!copied) {
        const tmp = document.createElement("textarea");
        tmp.value = text;
        tmp.style.cssText = "position:fixed;opacity:0;pointer-events:none";
        document.body.append(tmp);
        tmp.select();
        try { copied = document.execCommand("copy"); } catch { copied = false; }
        tmp.remove();
      }
      const orig = copyBtn.textContent;
      copyBtn.textContent = copied ? "已复制 ✓" : "复制失败";
      setTimeout(() => { copyBtn.textContent = orig; }, 1600);
    };
  }

  if (formatBtn) {
    formatBtn.onclick = async () => {
      const csrf = editor.form?.querySelector('input[name="csrf"]')?.value || "";
      const body = new URLSearchParams({ yaml: editor.value });
      if (csrf) body.set("csrf", csrf);
      const orig = formatBtn.textContent;
      formatBtn.disabled = true;
      formatBtn.textContent = "格式化中…";
      try {
        const res = await fetch("/workbench/yaml-validate", { method: "POST", body });
        const data = await res.json().catch(() => null);
        if (!res.ok || !data) {
          serverLintError = { line: 1, col: 1, level: "err", msg: "格式化校验请求失败，请重试" };
          renderLintStatus();
          return;
        }
        if (!data.valid) {
          serverLintError = {
            line: data.line || 1,
            col: data.column || 1,
            level: "err",
            msg: data.error || "YAML 语法错误"
          };
          renderLintStatus();
          jumpToLineCol(serverLintError.line, serverLintError.col);
          return;
        }
        if (data.formatted && data.formatted !== editor.value) {
          replaceTextPreserveUndo(data.formatted, 0, editor.value.length);
        } else {
          syncEditor();
        }
        formatBtn.textContent = "已格式化 ✓";
        setTimeout(() => { formatBtn.textContent = orig; }, 1400);
        return;
      } catch {
        serverLintError = { line: 1, col: 1, level: "err", msg: "网络异常，格式化失败" };
        renderLintStatus();
      } finally {
        formatBtn.disabled = false;
        if (formatBtn.textContent === "格式化中…") formatBtn.textContent = orig;
      }
    };
  }

  expand.onclick = () => {
    const wide = editor.form.classList.toggle("wide-editor");
    expand.setAttribute("aria-pressed", String(wide));
    expand.textContent = wide ? "收起编辑" : "展开编辑";
    editor.focus();
    syncScroll();
  };

  window.addEventListener("resize", syncScroll);
  syncEditor();
}

(() => {
  const panel = document.getElementById("project-access-panel");
  if (!panel) return;
  const project = panel.dataset.project;
  const summary = document.getElementById("access-ports-summary");
  const badge = document.getElementById("access-bind-badge");
  const form = document.getElementById("access-bind-form");
  const targetInput = document.getElementById("access-target-bind");
  const toggleBtn = document.getElementById("access-bind-toggle");
  const proxyBox = document.getElementById("access-proxy-box");
  const domainInput = document.getElementById("access-domain-input");
  const snippetPre = document.getElementById("access-snippet-pre");
  const copyBtn = document.getElementById("access-copy-snippet");
  const tabs = Array.from(panel.querySelectorAll("[data-proxy-kind]"));
  let currentKind = "caddy";
  let snippets = {};

  const renderSnippet = () => {
    if (snippetPre) snippetPre.textContent = snippets[currentKind] || "";
  };

  const loadInfo = async () => {
    try {
      const domain = encodeURIComponent(domainInput?.value.trim() || "app.example.com");
      const res = await fetch(`/project/${encodeURIComponent(project)}/access-info?domain=${domain}`);
      if (!res.ok) return;
      const data = await res.json();
      if (!data.managed) return;
      snippets = data.snippets || {};
      const portsText = (data.ports || []).map(p => `${p.host_ip}:${p.host_port} → ${p.container_port}`).join(" · ");
      if (summary) summary.textContent = portsText || "当前项目未发布宿主机端口";
      if (badge) {
        badge.textContent = data.bind_mode === "127.0.0.1" ? "仅本机 127.0.0.1" : data.bind_mode === "0.0.0.0" ? "全网卡 0.0.0.0" : data.bind_mode === "mixed" ? "混合绑定" : "无发布端口";
        badge.classList.toggle("on", data.bind_mode === "0.0.0.0");
      }
      if (toggleBtn && targetInput && form && (data.ports || []).length > 0) {
        toggleBtn.hidden = false;
        if (data.bind_mode === "127.0.0.1") {
          targetInput.value = "0.0.0.0";
          toggleBtn.textContent = "切换为 0.0.0.0 对外监听";
          form.dataset.composeConfirm = "切换为 0.0.0.0 后端口将在所有网卡监听，请确认云防火墙已按需限制。确认切换并重建容器？";
        } else {
          targetInput.value = "127.0.0.1";
          toggleBtn.textContent = "收紧为 127.0.0.1 仅本机";
          form.dataset.composeConfirm = "确认收紧为仅本机 127.0.0.1 监听并重建容器？";
        }
      }
      if (proxyBox && (data.ports || []).length > 0) {
        proxyBox.hidden = false;
        renderSnippet();
      }
    } catch {}
  };

  tabs.forEach(btn => {
    btn.addEventListener("click", () => {
      currentKind = btn.dataset.proxyKind;
      tabs.forEach(b => b.setAttribute("aria-pressed", String(b === btn)));
      renderSnippet();
    });
  });

  let debounce = null;
  domainInput?.addEventListener("input", () => {
    clearTimeout(debounce);
    debounce = setTimeout(loadInfo, 250);
  });

  copyBtn?.addEventListener("click", async () => {
    const text = snippetPre?.textContent || "";
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      copyBtn.textContent = "已复制 ✓";
      setTimeout(() => { copyBtn.textContent = "复制配置"; }, 1600);
    } catch {}
  });

  loadInfo();
})();

// Project Uninstall Modal
(() => {
  const modal = document.getElementById("project-uninstall-modal");
  if (!modal) return;
  const expected = modal.dataset.project || "";
  const input = document.getElementById("project-uninstall-input");
  const submit = document.getElementById("project-uninstall-submit");
  const hint = document.getElementById("project-uninstall-hint");
  const closeBtn = document.getElementById("project-uninstall-close");
  const cancelBtn = document.getElementById("project-uninstall-cancel");
  const sync = () => {
    if (submit && input) submit.disabled = input.value.trim() !== expected;
  };
  const openModal = () => {
    if (input) input.value = "";
    sync();
    modal.showModal();
    input?.focus();
  };
  document.getElementById("project-uninstall-open")?.addEventListener("click", openModal);
  document.querySelectorAll("[data-uninstall-trigger]").forEach(btn => btn.addEventListener("click", openModal));
  closeBtn?.addEventListener("click", () => modal.close());
  cancelBtn?.addEventListener("click", () => modal.close());
  input?.addEventListener("input", sync);
  hint?.addEventListener("click", () => {
    if (input) {
      input.value = expected;
      sync();
      input.focus();
    }
  });
  if (new URLSearchParams(location.search).get("uninstall") === "1") {
    openModal();
  }
})();
