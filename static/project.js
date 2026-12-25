"use strict";

const picker = document.getElementById("log-container");
if (picker) {
  const toggle = document.getElementById("log-toggle");
  const output = document.getElementById("live-log");
  const status = document.getElementById("log-state");
  const search = document.getElementById("log-search");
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
    renderLogs();
    search.focus();
  };
  let lines = [];
  let loaded = false;
  let displayed = [];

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
    clearFilters.hidden = !search.value && !level.value;
    if (!loaded) return;
    const keyword = search.value.trim().toLocaleLowerCase();
    displayed = lines.filter(line => (!level.value || logLevel(line) === level.value)
      && (!keyword || line.toLocaleLowerCase().includes(keyword)));
    const atBottom = output.scrollHeight - output.clientHeight - output.scrollTop < 24;
    const fragment = document.createDocumentFragment();
    for (const line of displayed) {
      const row = document.createElement("span");
      row.className = "line-" + logLevel(line);
      const index = keyword ? line.toLocaleLowerCase().indexOf(keyword) : -1;
      if (index < 0) row.textContent = line;
      else {
        const mark = document.createElement("mark");
        mark.textContent = line.slice(index, index + keyword.length);
        row.append(line.slice(0,index), mark, line.slice(index + keyword.length));
      }
      fragment.append(row, "\n");
    }
    const offset = output.scrollTop;
    output.replaceChildren(fragment);
    if (!displayed.length) output.textContent = (lines.length ? "没有匹配的日志。" : "当前没有日志。");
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

  async function refresh() {
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch(picker.value, {cache: "no-store", signal: controller.signal});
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
    count.textContent = "最近 150 行";
    download.disabled = true;
    latest.hidden = true;
    output.textContent = active ? "正在读取新容器…" : "点击「开始刷新」查看最近日志。";
    if (active) {
      status.textContent = "正在读取";
      refresh();
    }
  });

  document.addEventListener("project-tab-change", event => { if (active && event.detail !== "logs") pause(); });
  window.addEventListener("pagehide", pause);
}

for (const form of document.querySelectorAll("[data-compose-confirm]")) {
  form.addEventListener("submit", event => {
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
    button.dataset.original = button.textContent;
    button.disabled = true;
    button.textContent = button?.dataset?.applyNow === "1" ? "正在部署…" : "处理中…";
    form.setAttribute("aria-busy", "true");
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
  const tabBar = document.getElementById("terminal-tabs");
  const keys = [...terminal.querySelectorAll("[data-terminal-key]")];
  const cmdBtns = [...terminal.querySelectorAll("[data-terminal-cmd]")];
  const tabs = new Set();
  let active, serial = 0, origin;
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
    const sequences = {tab:"\t", up:"\x1b[A", down:"\x1b[B", left:"\x1b[D", right:"\x1b[C", interrupt:"\x03"};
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
      if (session) {
        clearTimeout(session.timer);
        post(session.url, {close:"yes"}, true).catch(() => {});
      }
      view?.dispose();
      view = undefined;
      fit = undefined;
      screen.replaceChildren();
        controls();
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
        view = new window.Terminal({cursorBlink:true, lineHeight:1.25, fontSize:14, scrollback:1500,
                                    disableStdin:true, theme:{background:"#101827",foreground:"#e2ecff",cursor:"#67e8d2",selectionBackground:"#43528f",green:"#60dfba",blue:"#89adff"}});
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
          const result = await post(targetUrl, {});
          const reply = await result.json();
          if (!result.ok) throw new Error(reply.message || "终端连接失败");
          const url = "/workbench/terminal/" + reply.token;
          if (generation !== opening || !terminal.open) {
            post(url, {close:"yes"}, true).catch(() => {});
            return;
          }
          current = {url, pending:"", size:{rows:Math.min(300,view.rows),cols:Math.min(500,view.cols)}};
          status.textContent = "已连接 · 会话最长 10 分钟";
          view.options.disableStdin = false;
        controls();
          if (active === item) view.focus();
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
  const expand = document.getElementById("editor-expand");
  const draft = document.getElementById("draft-state");
  const apply = document.getElementById("apply-draft");
  const applyTop = document.getElementById("apply-draft-top");
  const invalid = !!document.querySelector("#panel-compose .compose-error");
  let lines = 0;
  function position() {
    const before = editor.value.slice(0, editor.selectionStart).split("\n");
    document.getElementById("position").textContent = "行 " + before.length + "，列 " + (before.at(-1).length+1);
  }
  function syncEditor() {
    const count = editor.value.split("\n").length;
    if (count !== lines) {
      numbers.textContent = Array.from({length:count},(_,i)=>i+1).join("\n");
      lines = count;
    }
    numbers.scrollTop = editor.scrollTop;
    const dirty = invalid || editor.value !== editor.defaultValue;
    draft.textContent = dirty ? "未保存 · 请先校验" : "共 " + lines + " 行";
    draft.classList.toggle("dirty",dirty);
    if (apply) apply.disabled = dirty;
    if (applyTop) applyTop.disabled = dirty;
    position();
  }
  editor.oninput = syncEditor;
  editor.onscroll = () => numbers.scrollTop = editor.scrollTop;
  editor.onkeyup = editor.onclick = editor.onselect = position;
  editor.onkeydown = e => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase()==="s") {
      e.preventDefault();
      const save = document.getElementById("save-draft-only") || editor.form.querySelector("button.primary");
      if (save && !save.disabled) editor.form.requestSubmit(save);
    }
  };
  expand.onclick = () => {
    const wide = editor.form.classList.toggle("wide-editor");
    expand.setAttribute("aria-pressed", String(wide));
    expand.textContent = wide ? "收起编辑" : "展开编辑";
    editor.focus();
  };
  syncEditor();
}

if(document.getElementById("compose-editor")){
  const input=document.getElementById("compose-editor");
  const box=document.createElement("details"), heading=document.createElement("summary");
  const pre=document.createElement("pre");
  heading.textContent="语法高亮预览 · 使用 Tab 补全键名";
  box.append(heading,pre);input.closest(".yaml-body").after(box);
  function previewYaml(){
    if(!box.open)return;
    pre.replaceChildren();
    for(const line of input.value.split("\n")){
      const key=document.createElement("b"), pos=line.indexOf(":")+1;
      key.textContent=line.slice(0,pos);key.style.color="#0284c7";
      pre.append(key,line.slice(pos)+"\n");
    }
  }
  box.ontoggle=previewYaml;input.addEventListener("input",previewYaml);
  input.addEventListener("keydown",e=>{
    if(e.key!=="Tab"||e.shiftKey)return;
    const prefix=input.value.slice(0,input.selectionStart).match(/[a-z_]+$/)?.[0];
    const key=prefix&&["services","image","ports","environment","volumes","healthcheck","depends_on","networks","restart"].find(k=>k.startsWith(prefix));
    if(key){e.preventDefault();input.setRangeText(key.slice(prefix.length)+": ",input.selectionStart,input.selectionEnd,"end");input.dispatchEvent(new Event("input"))}
  });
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
