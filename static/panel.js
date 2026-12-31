"use strict";

(() => {
  const precheckBtn = document.getElementById("btn-store-precheck");
  const precheckBar = document.getElementById("store-precheck-bar");
  const precheckText = document.getElementById("store-precheck-text");
  const precheckFill = document.getElementById("store-precheck-fill");
  const precheckReload = document.getElementById("btn-store-precheck-reload");
  const precheckRecheck = document.getElementById("btn-store-precheck-recheck");
  const syncMenu = document.getElementById("catalog-sync-menu");
  if (syncMenu) {
    const enabledEl = document.getElementById("store-auto-sync-enabled");
    const hoursEl = document.getElementById("store-auto-sync-hours");
    const saveBtn = document.getElementById("store-auto-sync-save");
    const statusEl = document.getElementById("store-auto-sync-status");
    const renderSyncState = d => {
      if (!d) return;
      if (enabledEl) enabledEl.checked = d.enabled !== false;
      document.getElementById("store-deep-scan").checked=d.deep_scan===true;
      document.getElementById("store-refresh-expired").checked=d.refresh_expired!==false;
      const missing=["music","movies","photos","tv","fonts","models"].filter(k=>!d.planning?.[k]);
      document.getElementById("store-folder-guide").textContent=missing.length?
        "首次配置 · "+missing.length+" 类资源未单独指定。可展开本地安装规划，推荐目录后按实际位置修改并保存。只读目录必须已存在。":"六类公共资源路径已设置，请按需检查共享权限。";
      document.querySelectorAll("[data-store-plan]").forEach(el=>{
        if(d.planning)el.value=d.planning[el.dataset.storePlan]??el.defaultValue;
      });
      if (hoursEl && d.interval_hours) hoursEl.value = String(d.interval_hours);
      if (statusEl) {
        const last = d.last_run ? new Date(d.last_run * 1000).toLocaleString("zh-CN") : "尚未自动同步";
        statusEl.textContent = (d.last_status ? `${d.last_status} · ` : "") + (d.last_message || `上次：${last}`);
      }
    };
    const fetchSyncState = async () => {
      try {
        const r = await fetch("/store/auto-sync", { cache: "no-store" });
        if (r.ok) renderSyncState(await r.json());
      } catch {}
    };
    syncMenu.addEventListener("toggle", () => { if (syncMenu.open) fetchSyncState(); });
    if (saveBtn) {
      saveBtn.onclick = async () => {
        saveBtn.disabled = true;
        try {
          const csrf = document.querySelector('input[name="csrf"]')?.value || "";
          const r = await fetch("/store/auto-sync", {
            method: "POST",
            headers: { "X-Requested-With": "XMLHttpRequest" },
            body: new URLSearchParams({
              csrf,
              enabled: enabledEl?.checked ? "1" : "0",
              interval_hours: hoursEl?.value || "24",
              refresh_expired: document.getElementById("store-refresh-expired").checked?"1":"0",
              deep_scan: document.getElementById("store-deep-scan").checked?"1":"0",
              ...Object.fromEntries([...document.querySelectorAll("[data-store-plan]")].map(el=>["plan_"+el.dataset.storePlan,el.value])) ,
            }),
          });
          const d = await r.json().catch(() => ({}));
          if (r.ok) {
            renderSyncState(d);
            if (statusEl) statusEl.textContent = d.message || "自动同步设置已保存";
          } else if (statusEl) {
            statusEl.textContent = d.message || "保存失败";
          }
        } catch {
          if (statusEl) statusEl.textContent = "保存失败，请重试";
        } finally {
          saveBtn.disabled = false;
        }
      };
    }
  }
  if (!precheckBtn || !precheckBar) return;
  const csrfToken = document.querySelector('input[name="csrf"]')?.value || "";
  let precheckTimer = null;
  const renderPrecheck = (data, msg) => {
    if (!data || (!data.running && !data.total && !msg)) return;
    precheckBar.hidden = false;
    const pct = data.total > 0 ? Math.min(100, Math.round((data.done / data.total) * 100)) : (msg ? 100 : 0);
    if (precheckFill) precheckFill.style.width = pct + "%";
    if (data.running) {
      precheckBtn.disabled = true;
      precheckBtn.textContent = "⏳ 预检中 (" + data.done + "/" + data.total + ")";
      if (precheckReload) precheckReload.hidden = true;
      if (precheckRecheck) precheckRecheck.hidden = true;
      precheckText.textContent = (data.automatic ? "同步后自动预检适配 (" : "正在后台批量预检模板 (") + data.done + "/" + data.total + ") · 可直接安装 " + data.compatible + " 个 · 不兼容 " + data.incompatible + " 个" + (data.last_app ? " · 当前：" + data.last_app : "");
    } else {
      precheckBtn.disabled = false;
      precheckBtn.textContent = "⚡ 批量预检适配";
      if (data.total > 0) {
        precheckText.textContent = "批量预检完成（共 " + data.total + " 个）：已就绪可直接安装 " + data.compatible + " 个，高级安装 " + (data.advanced || 0) + " 个，原生 Compose " + (data.native || 0) + " 个，需处理 " + data.incompatible + " 个" + (data.skipped ? "，网络跳过 " + data.skipped + " 个" : "") + "。";
        if (precheckReload) precheckReload.hidden = !(data.compatible || data.advanced || data.native);
        if (precheckRecheck) precheckRecheck.hidden = data.incompatible === 0;
      } else if (msg) {
        precheckText.textContent = msg;
        if (precheckReload) precheckReload.hidden = true;
        if (precheckRecheck) precheckRecheck.hidden = !(data.incompatible_cached > 0);
      }
    }
  };
  let generation = 0;
  const read = async (path, options = {}) => {
    const response = await fetch(path, {...options, cache: "no-store",
      headers: {"X-Requested-With":"XMLHttpRequest","Accept":"application/json"},
      signal: AbortSignal.timeout(20000)});
    const data = await response.json().catch(() => null);
    if (!response.ok || typeof data?.running !== "boolean")
      throw Error(data?.message || ("请求异常（HTTP " + response.status + "），请刷新页面检查登录状态"));
    return data;
  };
  const fail = error => {
    renderPrecheck({running:false,total:0}, "无法获取预检结果 · " + error.message + "。可再次点击查询。");
    precheckFill.style.width = "0%";
    precheckRecheck.disabled = false;
  };
  const poll = async (id, initial = false) => {
    try {
      const data = await read("/store/precheck/status");
      if (id !== generation) return;
      if (initial && !data.running && !(data.automatic && Date.now()/1000 - data.finished < 120)) return;
      if (data.error) {
        renderPrecheck({running:false,total:0},data.error);
        return;
      }
      renderPrecheck(data, data.total ? "" : "没有正在运行的预检，请重新提交");
      if (data.running) precheckTimer = setTimeout(() => poll(id), 1200);
    } catch (error) {
      if (!initial && id === generation) fail(error);
    }
  };
  const triggerPrecheck = async (recheck = false) => {
    if (precheckBtn.disabled) return;
    clearTimeout(precheckTimer);
    const id = ++generation;
    renderPrecheck({running:true,total:0,done:0,compatible:0,incompatible:0});
    precheckText.textContent = "正在提交预检，请稍候…";
    precheckBtn.textContent = "正在提交…";
    try {
      const body = new URLSearchParams({ csrf: csrfToken, recheck: recheck ? "1" : "0" });
      const data = await read("/store/precheck", { method: "POST", body });
      renderPrecheck(data, data.message || "没有待预检的模板");
      if (data.running) precheckTimer = setTimeout(() => poll(id), 1200);
    } catch (error) { fail(error); }
  };
  precheckBtn.addEventListener("click", () => triggerPrecheck(false));
  precheckRecheck?.addEventListener("click", () => triggerPrecheck(true));
  precheckReload?.addEventListener("click", () => location.reload());
  poll(generation, true);
  setInterval(() => {
    if (!document.hidden && location.hash === "#store" && !precheckBtn.disabled) poll(generation,true);
  }, 30000);
})();



const labels = { installed: "导航页", store: "应用商店", workbench: "Compose" };
const PAGE_SIZE = 24;
const confirmations = {
  "/containers/stop": ["确认停止容器", "停止后，这个容器提供的服务会中断。"],
  "/containers/restart": ["确认重启容器", "重启期间，这个容器提供的服务会短暂中断。"],
  "/projects/upgrade": ["确认更新项目", "更新会重新创建需要变更的服务，期间访问可能短暂中断。"],
  "/projects/rollback": ["确认回滚镜像", "项目将使用上一个恢复点的镜像和配置。此操作不恢复数据库或数据卷。"],
  "/updates/upgrade": ["确认更新容器", "更新会重新创建容器，期间访问可能短暂中断。"],
  "/backups/restore": ["确认恢复数据", "选中的备份将覆盖当前数据。面板会先保存一份恢复前备份。"],
};
const pendingLabels = {
  "/store/sync-all": "正在同步全部应用商店源（1Panel / CasaOS / 飞牛 / 精选源）…",
  "/store/sync": "正在同步应用目录与官方资料…",
  "/store/sync-fnos": "正在读取飞牛社区应用目录…",
  "/store/import": "正在读取安装模板…",
  "/backups/create": "正在备份数据库和数据卷…",
  "/backups/restore": "正在校验备份和恢复数据…",
  "/backups/import": "正在上传并校验备份包…",
  "/projects/upgrade": "正在更新镜像并等待服务就绪…",
  "/projects/rollback": "正在回滚镜像…",
  "/projects/check": "正在查询镜像仓库…",
  "/updates/check": "正在查询镜像仓库…",
};

let scope = "all", favoriteGroup = "";
let layout = "grid";
try { if(localStorage.getItem("dm-layout")==="list")layout="list" }catch{}
let storePage = 1;
let storeStatus = "ready";
let workbenchFilter = "all";
let busy = false;

function byId(id) {
  return document.getElementById(id);
}

function activeView() {
  const hash = location.hash.slice(1);
  return Object.hasOwn(labels, hash) ? hash : "installed";
}

function showNotice(lines, tone, dialog = null) {
  const target = dialog
    ? dialog.querySelector(".dialog-notice") || createDialogNotice(dialog)
    : byId("page-notice");
  target.replaceChildren(...lines.map(line => {
    const item = document.createElement("div");
    item.textContent = line;
    return item;
  }));
  target.dataset.tone = tone;
  target.classList.toggle("progress", tone === "progress");
  target.hidden = false;
  if(tone==="error")target.scrollIntoView({block:"nearest"});
}

function createDialogNotice(dialog) {
  const notice = document.createElement("div");
  notice.className = "notice dialog-notice";
  notice.setAttribute("role", "status");
  notice.setAttribute("aria-live", "polite");
  dialog.firstElementChild.after(notice);
  return notice;
}

function flashFeedback(dialog = null) {
  const source = byId("server-feedback");
  const items = [...source.children];
  if (!items.length) return false;
  const tone = items.some(item => item.dataset.tone === "error") ? "error" :
    items.some(item => item.dataset.tone === "success") ? "success" : "info";
  const lines = items.map(item => item.textContent);
  showNotice(lines, tone);
  if (dialog) showNotice(lines, tone, dialog);
  source.replaceChildren();
  return true;
}

byId("library-reset").addEventListener("click", () => {
  scope = "all";
  favoriteGroup = "";
  byId("search").value = "";
  render();
  byId("search").focus();
});

function render() {
  const view = activeView();
  if (view === "store" || view === "workbench") document.documentElement.dataset.view = view;
  else delete document.documentElement.dataset.view;
  const groups = [...document.querySelectorAll("[data-fav-group]")];
  if (!groups.some(b=>b.dataset.favGroup===favoriteGroup)) favoriteGroup="";
  document.querySelector(".fav-groups").hidden=scope!=="favorite";
  groups.forEach(b=>b.setAttribute("aria-pressed", String(b.dataset.favGroup===favoriteGroup)));
  document.querySelector(".installed-list").dataset.layout=layout;
  for(const b of document.querySelectorAll("[data-layout]"))b.setAttribute("aria-pressed",b.dataset.layout===layout);
  for(const b of document.querySelectorAll("[data-scope]"))b.setAttribute("aria-pressed",b.dataset.scope===scope);
  for(const el of document.querySelectorAll("[data-symbol]:not([data-drawn])"))drawMark(el);
  for(const img of document.querySelectorAll("img.store-icon,img.bench-icon")){
    if(img.complete&&!img.naturalWidth)replaceIcon(img);
  }
  byId("view-title").textContent = labels[view];
  for (const link of document.querySelectorAll(".nav")) {
    const current = link.hash === "#" + view;
    link.classList.toggle("active", current);
    if (current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  for (const section of document.querySelectorAll("main > section")) {
    section.hidden = section.id !== view;
    if (section.hidden) continue;
    const search = byId("search").value.trim().toLocaleLowerCase();
    const category = byId("category").value;
    if (view === "store") {
      byId("store-category-title").textContent = category || "全部应用";
      for (const tab of section.querySelectorAll("[data-category-choice]")) {
        tab.setAttribute("aria-pressed", String(tab.dataset.categoryChoice === category));
      }
    }
    if (view === "workbench") {
      for (const button of section.querySelectorAll("[data-workbench-filter]")) {
        button.setAttribute("aria-pressed", String(button.dataset.workbenchFilter === workbenchFilter));
      }
    }
    const cards = [...section.querySelectorAll(".card")];
    const counts = { automatic: 0, direct: 0, ready: 0, advanced: 0, native: 0, installed: 0, pending: 0, blocked: 0, all: 0 };
    const source = byId("store-source-filter")?.value || "all";
    const matches = cards.filter(card => {
      if (view === "installed" && card.dataset.navHidden === "1") return false;
      if (search) {
        const hay = (card.textContent + " " + (card.dataset.keywords || "")).toLocaleLowerCase();
        if (!hay.includes(search)) return false;
      }
      if (view === "installed" && scope === "bookmarks") return false;
      if (view === "installed" && scope === "apps") return true;
      if(view==="installed" && scope==="favorite" && favoriteGroup && card.dataset.group!==favoriteGroup)return false;
      if (view === "installed" && scope!=="all" && !Number(card.dataset[scope]))return false;
      if (view === "workbench" && workbenchFilter === "draft" && card.dataset.draft !== "True") return false;
      if (view === "workbench" && workbenchFilter === "attention" && card.dataset.attention !== "True") return false;
      if (view !== "store") return true;
      const catOk = !category || JSON.parse(card.dataset.category).includes(category);
      if (!catOk) return false;
      if (source !== "all" && card.dataset.source !== source) return false;
      counts.all++;
      counts[card.dataset.storeState]++;
      if (card.dataset.direct==="1") counts.direct++;
      if (card.dataset.automatic==="1") counts.automatic++;
      if (storeStatus==="automatic") return card.dataset.automatic==="1";
      if (storeStatus==="direct") return card.dataset.direct==="1";
      return storeStatus === "all" || card.dataset.storeState === storeStatus;
    });
    for (const card of cards) card.hidden = true;
    if (view === "store") {
      const count = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
      storePage = Math.min(storePage, count);
      matches.slice((storePage - 1) * PAGE_SIZE, storePage * PAGE_SIZE).forEach(card => { card.hidden = false; });
      for (const tab of section.querySelectorAll("[data-store-status]")) {
        tab.setAttribute("aria-pressed", String(tab.dataset.storeStatus === storeStatus));
        tab.querySelector("span").textContent = counts[tab.dataset.storeStatus];
      }
      byId("store-count").textContent = matches.length + " 个应用";
      byId("page-count").textContent = storePage + " / " + count;
      const navigation = byId("store-pages");
      navigation.hidden = count < 2;
      navigation.querySelector('[data-page="-1"]').disabled = storePage <= 1;
      navigation.querySelector('[data-page="1"]').disabled = storePage >= count;
    } else {
      matches.forEach(card => { card.hidden = false; });
      if (view === "workbench") byId("workbench-count").textContent = matches.length + " 个项目";
    }
    let bmVisibleCount = 0;
    let bmTotalCount = 0;
    if (view === "installed") {
      const navP = window._dmNavPrefs || {};
      const showBmPref = navP.show_bookmarks !== false;
      const showAppsPref = navP.show_apps !== false;
      const bmSecEl = byId("nav-bookmarks-section");
      const bmStats = (showBmPref && typeof window._dmRenderBookmarks === "function")
        ? window._dmRenderBookmarks(search, scope)
        : { visible: 0, total: 0, sectionVisible: false };
      if (!showBmPref && bmSecEl) bmSecEl.hidden = true;
      bmVisibleCount = bmStats.visible || 0;
      bmTotalCount = bmStats.total || 0;
      const appsWrap = byId("nav-apps-wrap");
      if (appsWrap) {
        appsWrap.hidden = !showAppsPref || scope === "bookmarks" || (matches.length === 0 && bmVisibleCount > 0 && Boolean(search));
      }
      const visibleAppsCount = showAppsPref ? matches.length : 0;
      const appsBadge = byId("nav-apps-badge");
      if (appsBadge) {
        const unhiddenTotal = cards.filter(c => c.dataset.navHidden !== "1").length;
        appsBadge.textContent = String(unhiddenTotal);
      }
      byId("library-result").hidden = !search && scope === "all";
      byId("library-count").textContent = scope === "bookmarks"
        ? `匹配 ${bmVisibleCount} / ${bmTotalCount} 条网址`
        : (bmTotalCount
          ? `匹配 ${bmVisibleCount} 条网址 · ${visibleAppsCount} / ${cards.length} 个应用`
          : `匹配 ${visibleAppsCount} / ${cards.length} 个应用`);
    }
    const empty=section.querySelector(".empty");
    empty.setAttribute("role","status");
    const showAppsNow = view !== "installed" || (window._dmNavPrefs || {}).show_apps !== false;
    const totalVisible = view === "installed" ? ((showAppsNow ? matches.length : 0) + bmVisibleCount) : matches.length;
    empty.hidden = view === "installed" && scope === "bookmarks" && bmTotalCount === 0 && !search ? true : totalVisible > 0;
    if(!empty.hidden){
      empty.textContent=search?"没有匹配结果，请更换关键词或清空搜索。":
        view==="installed"&&scope==="favorite"?"暂无收藏，点击网址或应用卡片的 ☆ 添加。":
        !cards.length && !bmTotalCount?(view==="store"?"商店暂无应用，请同步目录。":view==="installed"?"尚未添加网址或发现应用，点击上方「＋ 添加网址」开始打造你的导航页。":"暂无容器项目。"):
        "当前筛选没有结果，请切换到全部。";
    }
    if (view === "store") {
      const quickBox = byId("store-quick-deploy");
      const quickQuery = byId("store-quick-query");
      const rawQuery = byId("search").value.trim();
      const otherMatches = !matches.length && counts.all > 0;
      byId("store-show-all").hidden = !otherMatches;
      if (otherMatches) empty.textContent = "当前状态下没有应用，其他状态有 " + counts.all + " 个匹配结果。";
      if (quickBox) {
        const showQuick = Boolean(rawQuery) && !counts.all && !category && source === "all";
        quickBox.hidden = !showQuick;
        if (showQuick && quickQuery) quickQuery.textContent = rawQuery;
      }
    }
  }
}

function confirmAction(path) {
  if (!confirmations[path]) return Promise.resolve(true);
  const modal = byId("confirmation");
  const [title, message] = confirmations[path];
  byId("confirm-title").textContent = title;
  byId("confirm-text").textContent = message;
  byId("confirm-apply").textContent = title.replace("确认", "");
  modal.returnValue = "cancel";
  modal.showModal();
  return new Promise(resolve => {
    modal.addEventListener("close", () => resolve(modal.returnValue === "proceed"), { once: true });
  });
}

function openRequestedDialog(address) {
  const key = address.searchParams.get("configure");
  if (!key) return false;
  const dialog = [...document.querySelectorAll("dialog[data-app-key]")].find(node => node.dataset.appKey === key);
  if (!dialog) return false;
  dialog.showModal();
  return true;
}

function resultingView(path, current) {
  if (path.startsWith("/backups/") || path.startsWith("/projects/")) return "workbench";
  if (path.startsWith("/store/")) return "store";
  return current;
}

// Generate only on explicit request. Never replace a submitted or existing credential.
for(const form of document.querySelectorAll("dialog[data-app-key] form")){
  const passwords=[...form.querySelectorAll("input[name]")].filter(el=>
    /(?:^|_)env_(?:MYSQL_PASSWORD|POSTGRES_PASSWORD|MARIADB_PASSWORD|DB_PASSWORD|DATABASE_PASSWORD)$/.test(el.name));
  if(!passwords.length || passwords.some(el=>el.value))continue;
  const generate=document.createElement("button");
  generate.type="button";
  generate.textContent="生成数据库密码（同步填入本表 "+passwords.length+" 个空密码字段）";
  generate.onclick=()=>{
    if(passwords.some(el=>el.value))return;
    const value=Array.from(crypto.getRandomValues(new Uint8Array(24)),b=>b.toString(16).padStart(2,"0")).join("");
    for(const el of passwords){el.type="password";el.value=value;}
    generate.disabled=true;
    resetInstall(form);
  };
  passwords[0].closest("label").after(generate);
}

function resetInstall(form) {
  form.elements.preview_id.value = "";
  form.querySelector("button.primary").disabled = true;
  const plan = form.querySelector(".store-plan");
  plan.textContent = "参数已更改，请重新检查。";
  delete plan.dataset.state;
  form.checkSequence = (form.checkSequence || 0) + 1;
}

for (const type of ["input", "change"]) {
  document.addEventListener(type, event => {
    const form = event.target.form;
    if (form?.querySelector("[data-install-check]")) resetInstall(form);
  });
}

document.addEventListener("click", async event => {
  const button = event.target.closest("[data-install-check]");
  if (!button || !button.form.reportValidity()) return;
  const form = button.form;
  resetInstall(form);
  const seq = form.checkSequence;
  const plan = form.querySelector(".store-plan");
  button.disabled = true;
  plan.textContent = "正在核对端口、镜像平台、目录和磁盘空间…";
  try {
    const body = new URLSearchParams(new FormData(form));
    body.set("preview_only", "1");
    const response = await fetch(form.action, {method:"POST", body, headers:{"X-Requested-With":"XMLHttpRequest"}});
    const result = await response.json().catch(() => ({}));
    if (seq !== form.checkSequence) return;
    if (!response.ok || !result.checks) throw Error(result.message || "检查失败，请核对登录状态和 Docker 连接");
    const warnings = result.checks.filter(c => c.status === "warn").length;
    plan.dataset.state = !result.ready ? "error" : warnings ? "warn" : "ok";
    plan.textContent = [!result.ready ? "请处理以下错误后重试" : warnings ? "有 " + warnings + " 项提醒，请核对后部署" : "检查通过",
      ...result.checks.map(c => ({ok:"✓ ",warn:"△ ",error:"× "}[c.status] + c.item + " · " + c.detail))
    ].join("\n");
    if (!result.ready || !result.preview_id) return;
    const toggle = form.elements.auto_ports;
    if (toggle.checked) {
      toggle.checked = false;
      switchPorts(toggle);
    }
    result.ports.forEach((port,i) => { form.elements[i ? "port_"+i : "port"].value = port; });
    for (const el of form.querySelectorAll("[data-port-mapping]")) {
      el.textContent = el.dataset.portMapping.replaceAll("$"+"{APP_PORT}", result.ports[0]);
    }
    form.elements.preview_id.value = result.preview_id;
    form.querySelector("button.primary").disabled = false;
  } catch (error) {
    if (seq === form.checkSequence) {
      plan.dataset.state = "error";
      plan.textContent = error.message;
    }
  } finally { button.disabled = false; }
});

async function submit(event) {
  const form = event.target;
  if (form.method.toLowerCase() !== "post" || form.hasAttribute("data-restore-preview")) return;
  event.preventDefault();
  if (form.querySelector("[data-install-check]") && !form.elements.preview_id.value) return;
  if (busy) return;
  busy = true;
  const button = event.submitter;
  const address = new URL(button?.getAttribute("formaction") || form.getAttribute("action") || location.href, location.href);
  const path = address.pathname;
  let dialog = form.closest("dialog");
  const current = activeView();
  const filters = Object.fromEntries(["search", "category"].map(id => [id, byId(id).value]));
  if (!await confirmAction(path)) {
    busy = false;
    return;
  }
  const originalLabel = button?.textContent;
  const focus = document.activeElement;
  try {
    const data = new FormData(form, button || undefined);
    if (button) {
      button.disabled = true;
      button.textContent = "处理中…";
    }
    form.setAttribute("aria-busy", "true");
    showNotice([pendingLabels[path] || "正在提交，请稍候…"], "progress", dialog);
    const response = await fetch(address, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Requested-With": "XMLHttpRequest" },
      body: form.enctype === "multipart/form-data" ? data : new URLSearchParams(data),
    });
    if (!response.ok) {
      const json = response.headers.get("Content-Type")?.includes("application/json") ? await response.json() : null;
      const message = json?.message || "服务未能完成操作，请重试。";
      showNotice([message], "error", dialog);
      return;
    }
    const incoming = new DOMParser().parseFromString(await response.text(), "text/html");
    const shell = incoming.querySelector(".shell");
    if (!shell) throw new Error("Unexpected response");
    const responseURL = new URL(response.url);
    const configuring = responseURL.searchParams.has("configure");
    const route = responseURL.searchParams.get("store_mode");
    if (["advanced","native"].includes(route)) {
      storeStatus = route;
      storePage = 1;
    }
    if(path==="/favorites") favoriteGroup="";
    const dialogId = path!=="/favorites" && dialog && !configuring && !path.startsWith("/install/") ? dialog.id : null;
    const targetView = configuring ? "store" : resultingView(path, current);
    const expandedProjects = new Set(
      [...document.querySelectorAll(".workbench-services[open]")].map(details => details.dataset.project)
    );
    document.querySelector(".shell").replaceWith(shell);
    shell.querySelectorAll('[name="auto_ports"]').forEach(toggle=>switchPorts(toggle));
    for (const details of document.querySelectorAll(".workbench-services")) {
      details.open = expandedProjects.has(details.dataset.project);
    }
    history.replaceState(null, "", location.pathname + "#" + targetView);
    for (const [id,value] of Object.entries(filters)) byId(id).value = value;
    render();
    dialog = dialogId ? byId(dialogId) : null;
    if (dialog) dialog.showModal();
    else openRequestedDialog(responseURL);
    if (!flashFeedback(dialog) && !responseURL.searchParams.has("configure")) {
      showNotice(["操作已完成。"], "success", dialog);
    }
  } catch {
    showNotice(["连接中断，结果暂未确认。请刷新页面核对状态后再重试。"], "error", dialog?.isConnected ? dialog : null);
  } finally {
    if (button?.isConnected) {
      button.disabled = false;
      button.textContent = originalLabel;
      focus?.focus();
    }
    form.removeAttribute("aria-busy");
    busy = false;
  }
}

document.addEventListener("keydown",event=>{
  if(event.key==="Escape"&&event.target===byId("search")){
    event.preventDefault();
    event.target.value="";storePage=1;render();
    return;
  }
  if(event.key==="/"&&!event.ctrlKey&&!event.altKey&&!event.metaKey&&!document.querySelector("dialog[open]")&&!event.target.closest("input,textarea,select,[contenteditable]")){
    event.preventDefault();byId("search").focus()
  }
});
document.addEventListener("submit", submit);
document.addEventListener("cancel", event => {
  if (busy && event.target.tagName==="DIALOG" && event.target.id !== "confirmation") event.preventDefault();
}, true);
document.addEventListener("click", event => {
  const button = event.target.closest("button");
  if (!button || button.closest("#confirmation") || busy) return;
  if(button.hasAttribute("data-fav-group")){favoriteGroup=button.dataset.favGroup;render()}
  if(button.dataset.scope){scope=button.dataset.scope;render()}
  if(button.dataset.layout){
    layout=button.dataset.layout;
    try{localStorage.setItem("dm-layout",layout)}catch{}
    render();
  }
  if (button.dataset.manage) {
    [...document.querySelectorAll("dialog[data-container]")]
      .find(node => node.dataset.container === button.dataset.manage)?.showModal();
  }
  if (button.dataset.open) byId(button.dataset.open)?.showModal();
  if (button.hasAttribute("data-close")) button.closest("dialog")?.close();
  if (button.hasAttribute("data-category-choice")) {
    byId("category").value = button.dataset.categoryChoice;
    storePage = 1;
    render();
  }
  if (button.dataset.storeStatus || button.id === "store-show-all") {
    storeStatus = button.dataset.storeStatus || "all";
    storePage = 1;
    render();
  }
  if (button.dataset.workbenchFilter) {
    workbenchFilter = button.dataset.workbenchFilter;
    render();
  }
  if (button.dataset.page) {
    storePage += Number(button.dataset.page);
    render();
    byId("store-count").scrollIntoView({ block: "nearest" });
  }
});
document.addEventListener("input", event => {
  const input = event.target;
  if (input.id === "search") {
    storePage = 1;
    render();
  }
  if (input.name !== "port") return;
  const dialog = input.closest("dialog");
  if (!dialog) return;
  for (const mapping of dialog.querySelectorAll("[data-port-mapping]")) {
    mapping.textContent = mapping.dataset.portMapping.replaceAll("$" + "{APP_PORT}", input.validity.valid ? input.value : "待填写");
  }
});
document.addEventListener("change", event => {
  if (event.target.id === "category" || event.target.id === "store-source-filter") {
    storePage = 1;
    render();
  }
});
window.addEventListener("hashchange", () => {
  byId("page-notice").hidden = true;
  byId("search").value = "";
  storePage = 1;
  render();
});
render();
flashFeedback();
const initialURL = new URL(location.href);
if (openRequestedDialog(initialURL)) history.replaceState(null, "", location.pathname + "#store");

function switchPorts(toggle){
  const form=toggle.form;
  for(const input of form.querySelectorAll('input[name="port"],input[name^="port_"]')){
    input.disabled=toggle.checked;
    if(toggle.checked){input.dataset.prev=input.value;input.value="";input.placeholder="随机空闲端口"}
    else input.value=input.dataset.prev||input.defaultValue;
  }
  for(const el of form.querySelectorAll("[data-port-mapping]")){
    el.textContent=el.dataset.portMapping.replaceAll("$"+"{APP_PORT}",toggle.checked?"自动":form.elements.port.value);
  }
}
document.querySelectorAll('[name="auto_ports"]').forEach(toggle=>switchPorts(toggle));
document.addEventListener("change",e=>{if(e.target.name==="auto_ports")switchPorts(e.target)});
document.addEventListener("click",async e=>{
  const btn=e.target.closest("button[data-random-port]");
  if(!btn)return;
  const form=btn.closest("form");
  const targetName=btn.dataset.randomPort||"port";
  const input=form?.elements?.[targetName];
  if(!input)return;
  const toggle=form.elements.auto_ports;
  if(toggle&&toggle.checked){toggle.checked=false;switchPorts(toggle);}
  const excl=[...form.querySelectorAll('input[name="port"],input[name^="port_"]')]
    .filter(el=>el!==input&&/^\d+$/.test(el.value.trim())).map(el=>el.value.trim());
  const csrf=form.elements.csrf?.value||document.querySelector('input[name="csrf"]')?.value||"";
  btn.disabled=true;
  try{
    const res=await fetch("/api/ports/random",{method:"POST",headers:{"X-Requested-With":"XMLHttpRequest"},
      body:new URLSearchParams({csrf,count:"1",exclude:excl.join(",")})});
    const data=await res.json().catch(()=>({}));
    if(res.ok&&data.ok&&data.ports?.length){
      input.value=String(data.ports[0]);
      input.dataset.prev=input.value;
      input.dispatchEvent(new Event("input",{bubbles:true}));
      for(const el of form.querySelectorAll("[data-port-mapping]")){
        el.textContent=el.dataset.portMapping.replaceAll("$"+"{APP_PORT}",form.elements.port.value);
      }
      window.dmToast?.(`已分配安全空闲端口 ${data.ports[0]}`,"success");
    }else{
      window.dmToast?.(data.message||"随机端口分配失败","error");
    }
  }catch{
    window.dmToast?.("随机端口分配请求失败","error");
  }finally{
    btn.disabled=false;
  }
});

function drawMark(el){
  const name=el.dataset.symbol;
  const choices=[
    [/zabbix/i,"#e34b57","M6 5h12L6 19h12"],
    [/uptime|status/i,"#12b89d","M2 13h5l3-9 4 16 3-7h5"],
    [/budget|finance/i,"#6550d9","M4 8h16v12H4zM4 8l12-5v5m4 4h-6v4h6"],
    [/tools|code/i,"#287bfd","M7 7l-5 5 5 5M17 7l5 5-5 5M14 4l-4 16"],
    [/redis/i,"#e95044","M2 8l10-5 10 5-10 5zM2 12l10 5 10-5M2 16l10 5 10-5"],
    [/docker|stack/i,"#4864f4","M2 8l10-5 10 5-10 5zM2 12l10 5 10-5M2 16l10 5 10-5"],
    [/tv|video|media|影视/i,"#f17a3a","M3 6h18v13H3zM10 10l5 3-5 3zM8 3l4 3 4-3"],
    [/whoami|user/i,"#108bcd","M5 21a7 7 0 0 1 14 0M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0"],
    [/mysql|db|sql/i,"#168bab","M4 7a8 3 0 1 0 16 0 8 3 0 1 0-16 0M4 7v10a8 3 0 1 0 16 0V7M4 12a8 3 0 1 0 16 0"],
    [/search|pansou/i,"#0aabc5","M16 10a6 6 0 1 1-12 0 6 6 0 1 1 12 0M15 15l6 6"],
    [/api|hook/i,"#8850cb","M4 12l13-7M4 12l13 7M7 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0M21 5a3 3 0 1 1-6 0 3 3 0 1 1 6 0M21 19a3 3 0 1 1-6 0 3 3 0 1 1 6 0"]
  ];
  const index=Array.from(name).reduce((s,c)=>s+c.codePointAt(0),0);
  const [,color,d]=choices.find(([pattern])=>pattern.test(name))||[null,["#3682eb","#a055d7","#119988","#df6375","#5c68df"][index%5],"M12 2l9 5v10l-9 5-9-5V7zM3 7l9 5 9-5m-9 5v10"];
  el.style.setProperty("--mark",color);
  el.insertAdjacentHTML("afterbegin",'<svg aria-hidden="true" viewBox="0 0 24 24"><path d="'+d+'"/></svg>');
  el.dataset.drawn="1";
  const img=el.querySelector("img");
  if(img?.complete&&!img.naturalWidth)img.remove();
}
function replaceIcon(img){
  if(img.matches(".project-icon")){img.remove();return}
  if(!img.matches(".store-icon,.bench-icon"))return;
  const el=document.createElement("span");el.className=img.className+" app-mark";
  el.dataset.symbol=img.parentElement.querySelector("h2,h3")?.textContent||"";
  img.replaceWith(el);drawMark(el);
}
document.addEventListener("error",e=>{if(e.target instanceof HTMLImageElement)replaceIcon(e.target)},true);

// === Round 38: Navigation Page Drag-Sort, Background Mode & LAN/WAN Switch ===
(() => {
  const installedSec = document.getElementById("installed");
  const list = document.querySelector(".installed-list");
  if (!installedSec || !list) return;

  // 1. Background style persistence
  const bgSelect = document.getElementById("nav-bg-mode");
  const applyBg = mode => {
    const val = ["clean", "grid", "glow"].includes(mode) ? mode : "clean";
    installedSec.dataset.navBg = val;
    if (bgSelect) bgSelect.value = val;
    try { localStorage.setItem("dm-nav-bg", val); } catch {}
  };
  try { applyBg(localStorage.getItem("dm-nav-bg") || "clean"); } catch { applyBg("clean"); }
  if (bgSelect) bgSelect.addEventListener("change", () => applyBg(bgSelect.value));

  // 2. LAN / WAN entry rewrite
  const netGroup = document.getElementById("nav-net-mode");
  const netDialog = document.getElementById("nav-net-dialog");
  const lanInput = document.getElementById("nav-lan-host");
  const wanInput = document.getElementById("nav-wan-host");
  const getHosts = () => {
    try { return JSON.parse(localStorage.getItem("dm-nav-hosts") || "{}") || {}; } catch { return {}; }
  };
  const applyNetMode = mode => {
    const m = ["auto", "lan", "wan"].includes(mode) ? mode : "auto";
    try { localStorage.setItem("dm-nav-net", m); } catch {}
    if (netGroup) {
      for (const b of netGroup.querySelectorAll("[data-net-mode]")) {
        b.setAttribute("aria-pressed", String(b.dataset.netMode === m));
      }
    }
    const hosts = getHosts();
    const rewriteHost = (rawUrl, host) => {
      if (!rawUrl || !host) return rawUrl;
      try {
        const u = new URL(rawUrl, location.origin);
        u.hostname = host.replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
        return u.toString();
      } catch { return rawUrl; }
    };
    for (const a of installedSec.querySelectorAll("a.project-open[data-default-url], a.nav-bm-link[data-default-url]")) {
      const def = (a.dataset.defaultUrl || "").trim();
      const lan = (a.dataset.lan || "").trim();
      const wan = (a.dataset.wan || "").trim();
      const isBm = a.classList.contains("nav-bm-link");
      let resolved = def;
      if (m === "lan") {
        const base = lan || def;
        resolved = (!isBm && hosts.lan) ? rewriteHost(base, hosts.lan.trim()) : base;
      } else if (m === "wan") {
        if (wan) {
          resolved = wan;
        } else if (!isBm && hosts.wan && (def || lan)) {
          resolved = rewriteHost(def || lan, hosts.wan.trim());
        } else {
          resolved = isBm ? def : "";
        }
      }
      if (resolved) {
        a.href = resolved;
        if (!isBm) a.hidden = false;
      } else if (!isBm) {
        a.hidden = true;
      }
    }
  };
  window._dmApplyNavNetMode = () => {
    let cur = "auto";
    try { cur = localStorage.getItem("dm-nav-net") || "auto"; } catch {}
    applyNetMode(cur);
  };
  if (netGroup) {
    for (const b of netGroup.querySelectorAll("[data-net-mode]")) {
      b.addEventListener("click", () => {
        const m = b.dataset.netMode;
        const hosts = getHosts();
        const hasAutoLan = [...list.querySelectorAll("a.project-open")].some(a => (a.dataset.lan || "").trim());
        const hasAutoWan = [...list.querySelectorAll("a.project-open")].some(a => (a.dataset.wan || "").trim());
        if ((m === "lan" && !hosts.lan && !hasAutoLan) || (m === "wan" && !hosts.wan && !hasAutoWan)) {
          if (netDialog) {
            lanInput.value = hosts.lan || "";
            wanInput.value = hosts.wan || "";
            netDialog.showModal();
          }
        }
        applyNetMode(m);
      });
    }
    const cfgBtn = document.getElementById("nav-net-config");
    const proxyPathsInput = document.getElementById("nav-proxy-paths");
    const diagBox = document.getElementById("nav-discovery-diag");
    const loadDiscoveryDiag = async () => {
      if (!diagBox) return;
      diagBox.textContent = "正在扫描反代配置路由…";
      try {
        const res = await fetch("/nav/discovery", { headers: { "X-Requested-With": "XMLHttpRequest" } });
        if (!res.ok) return;
        const d = await res.json();
        if (proxyPathsInput) proxyPathsInput.value = (d.proxy_paths || []).join("\n");
        if (d.route_count > 0) {
          const srcs = (d.sources || []).join(" · ");
          const sample = (d.routes || []).slice(0, 4).map(r => `${r.url} → ${r.upstream_host || "127.0.0.1"}:${r.upstream_port || 80}`).join("；");
          diagBox.textContent = `已自动识别 ${d.route_count} 条反代外网路由${srcs ? `（${srcs}）` : ""}。示例：${sample}`;
        } else {
          diagBox.textContent = "当前识别到 0 条反代路由。若 Caddy / Nginx 运行在宿主机而非 Docker 容器内，请将配置目录只读挂载进 LyDeck（如 - /etc/caddy:/etc/caddy:ro）或在上方填写容器内路径；若反代在容器内运行则自动读取。";
        }
      } catch {
        diagBox.textContent = "无法读取反代诊断信息";
      }
    };
    if (cfgBtn && netDialog) {
      cfgBtn.addEventListener("click", () => {
        const hosts = getHosts();
        lanInput.value = hosts.lan || "";
        wanInput.value = hosts.wan || "";
        netDialog.showModal();
        loadDiscoveryDiag();
      });
      document.getElementById("nav-net-cancel")?.addEventListener("click", () => netDialog.close());
      document.getElementById("nav-net-form")?.addEventListener("submit", async () => {
        try {
          localStorage.setItem("dm-nav-hosts", JSON.stringify({
            lan: lanInput.value.trim(),
            wan: wanInput.value.trim(),
          }));
        } catch {}
        let current = "auto";
        try { current = localStorage.getItem("dm-nav-net") || "auto"; } catch {}
        applyNetMode(current);
        if (proxyPathsInput) {
          const csrf = document.querySelector('input[name="csrf"]')?.value || "";
          const body = new URLSearchParams({ csrf, proxy_paths: proxyPathsInput.value });
          try {
            const res = await fetch("/nav/discovery", { method: "POST", body, headers: { "X-Requested-With": "XMLHttpRequest" } });
            const d = await res.json().catch(() => ({}));
            if (res.ok && d.ok) {
              window.dmToast?.(d.message || "反代识别配置已保存", "success");
              setTimeout(() => location.reload(), 450);
            } else if (d.message) {
              window.dmToast?.(d.message, "error");
            }
          } catch {}
        }
      });
    }
    try { applyNetMode(localStorage.getItem("dm-nav-net") || "auto"); } catch { applyNetMode("auto"); }
  }

  // 2b. Navigation page multi-engine search bar
  (() => {
    const form = document.getElementById("nav-web-search");
    const pills = document.getElementById("nav-engine-pills");
    const input = document.getElementById("nav-web-q");
    const customBtn = document.getElementById("nav-engine-custom-btn");
    const cfgBtn = document.getElementById("nav-engine-cfg");
    const dlg = document.getElementById("nav-engine-dialog");
    const ceName = document.getElementById("nav-ce-name");
    const ceUrl = document.getElementById("nav-ce-url");
    if (!form || !pills || !input) return;

    const ENGINES = {
      google: { name: "Google", url: "https://www.google.com/search?q={q}" },
      bing: { name: "必应", url: "https://www.bing.com/search?q={q}" },
      baidu: { name: "百度", url: "https://www.baidu.com/s?wd={q}" },
      github: { name: "GitHub", url: "https://github.com/search?q={q}" },
      docker: { name: "Docker Hub", url: "https://hub.docker.com/search?q={q}" },
      local: { name: "站内检索", url: "" },
    };
    const loadCustom = () => {
      try {
        const raw = JSON.parse(localStorage.getItem("dm-nav-custom-engine") || "null");
        if (raw && raw.url && /^https?:\/\//i.test(raw.url)) return raw;
      } catch {}
      return null;
    };
    const syncCustomBtn = () => {
      const c = loadCustom();
      if (customBtn) {
        customBtn.hidden = !c;
        if (c) customBtn.textContent = c.name || "自定义";
      }
      return c;
    };
    let active = "google";
    const selectEngine = key => {
      const c = syncCustomBtn();
      if (key === "custom" && !c) key = "google";
      if (key !== "custom" && !ENGINES[key]) key = "google";
      active = key;
      try { localStorage.setItem("dm-nav-search-engine", key); } catch {}
      for (const b of pills.querySelectorAll("[data-engine]")) {
        b.setAttribute("aria-pressed", String(b.dataset.engine === key));
      }
      const label = key === "custom" ? (c?.name || "自定义") : ENGINES[key].name;
      input.placeholder = key === "local"
        ? "输入网址名称、分组、容器名或镜像实时筛选导航…"
        : `使用 ${label} 搜索，按回车直达…`;
      const goBtn = form.querySelector(".nav-search-go");
      if (goBtn) goBtn.textContent = key === "local" ? "筛选" : "搜索";
    };
    pills.addEventListener("click", e => {
      const btn = e.target.closest("[data-engine]");
      if (btn) {
        selectEngine(btn.dataset.engine);
        input.focus();
      }
    });
    const globalSearch = document.getElementById("search");
    input.addEventListener("input", () => {
      if (active === "local" && globalSearch) {
        globalSearch.value = input.value;
        globalSearch.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });
    form.addEventListener("submit", e => {
      e.preventDefault();
      const q = input.value.trim();
      if (active === "local") {
        if (globalSearch) {
          globalSearch.value = q;
          globalSearch.dispatchEvent(new Event("input", { bubbles: true }));
        }
        return;
      }
      if (!q) { input.focus(); return; }
      const c = loadCustom();
      const tpl = active === "custom" ? (c?.url || "") : (ENGINES[active]?.url || "");
      if (!tpl) return;
      const target = tpl.includes("{q}") ? tpl.replace("{q}", encodeURIComponent(q)) : (tpl + encodeURIComponent(q));
      window.open(target, "_blank", "noopener,noreferrer");
    });
    if (cfgBtn && dlg) {
      cfgBtn.addEventListener("click", () => {
        const c = loadCustom();
        if (ceName) ceName.value = c?.name || "";
        if (ceUrl) ceUrl.value = c?.url || "";
        dlg.showModal();
      });
      document.getElementById("nav-ce-cancel")?.addEventListener("click", () => dlg.close());
      document.getElementById("nav-ce-clear")?.addEventListener("click", () => {
        try { localStorage.removeItem("dm-nav-custom-engine"); } catch {}
        selectEngine("google");
        dlg.close();
      });
      document.getElementById("nav-engine-form")?.addEventListener("submit", () => {
        const u = (ceUrl?.value || "").trim();
        const n = (ceName?.value || "").trim() || "自定义";
        if (u && /^https?:\/\//i.test(u)) {
          try { localStorage.setItem("dm-nav-custom-engine", JSON.stringify({ name: n.slice(0, 20), url: u })); } catch {}
          selectEngine("custom");
        }
      });
    }
    let saved = "google";
    try { saved = localStorage.getItem("dm-nav-search-engine") || "google"; } catch {}
    selectEngine(saved);
  })();

  // 2c. Live startpage clock + greeting & custom website bookmarks portal
  (() => {
    const clockEl = document.getElementById("nav-live-clock");
    const dateEl = document.getElementById("nav-live-date");
    const updateClock = () => {
      if (!clockEl) return;
      const now = new Date();
      const hh = String(now.getHours()).padStart(2, "0");
      const mm = String(now.getMinutes()).padStart(2, "0");
      clockEl.textContent = `${hh}:${mm}`;
      if (dateEl) {
        const days = ["星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"];
        const h = now.getHours();
        const greet = h < 6 ? "夜深了" : h < 11 ? "上午好" : h < 14 ? "中午好" : h < 18 ? "下午好" : "晚上好";
        dateEl.textContent = `${now.getMonth() + 1}月${now.getDate()}日 ${days[now.getDay()]} · ${greet}`;
      }
    };
    updateClock();
    setInterval(updateClock, 15000);

    const sec = document.getElementById("nav-bookmarks-section");
    const bodyEl = document.getElementById("nav-bm-body");
    const starterEl = document.getElementById("nav-bm-starter");
    const groupPillsEl = document.getElementById("nav-bm-group-pills");
    const countEl = document.getElementById("nav-bm-count");
    const totalEl = document.getElementById("nav-bm-total");
    const dlg = document.getElementById("nav-bookmark-dialog");
    const form = document.getElementById("nav-bookmark-form");
    const impDlg = document.getElementById("nav-bm-import-dialog");
    const impForm = document.getElementById("nav-bm-import-form");
    if (!sec || !bodyEl) return;

    let bookmarks = [];
    let presets = [];
    let activeBmGroup = "";
    try { bookmarks = JSON.parse(sec.dataset.bookmarks || "[]"); } catch { bookmarks = []; }
    try { presets = JSON.parse(sec.dataset.presets || "[]"); } catch { presets = []; }

    const getCsrf = () => document.querySelector('input[name="csrf"]')?.value || "";
    const esc = s => String(s ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
    const colorFor = name => {
      const palette = ["#0f766e", "#2563eb", "#7c3aed", "#d97706", "#059669", "#db2777", "#0284c7", "#4f46e5"];
      let h = 0;
      for (const ch of String(name || "L")) h = ((h << 5) - h + ch.charCodeAt(0)) | 0;
      return palette[Math.abs(h) % palette.length];
    };

    const syncGroupPills = () => {
      const groups = [];
      for (const bm of bookmarks) {
        const g = (bm.group_name || "常用导航").trim();
        if (g && !groups.includes(g)) groups.push(g);
      }
      if (activeBmGroup && !groups.includes(activeBmGroup)) activeBmGroup = "";
      if (groupPillsEl) {
        groupPillsEl.hidden = groups.length === 0;
        groupPillsEl.innerHTML = `<button type="button" data-bm-group="" aria-pressed="${activeBmGroup === ""}">全部分组</button>` +
          groups.map(g => `<button type="button" data-bm-group="${esc(g)}" aria-pressed="${activeBmGroup === g}">${esc(g)}</button>`).join("");
      }
      const dl = document.getElementById("nav-bm-group-datalist");
      if (dl) {
        const base = ["常用导航", "网络设备", "云与运维", "影音娱乐", "AI 与开发"];
        const all = [...base, ...groups.filter(g => !base.includes(g))];
        dl.innerHTML = all.map(g => `<option value="${esc(g)}"></option>`).join("");
      }
      if (countEl) countEl.textContent = String(bookmarks.length);
      if (totalEl) totalEl.textContent = String(bookmarks.length);
    };

    const buildCardHtml = bm => {
      const letter = esc((bm.title || "?").trim().slice(0, 1).toUpperCase());
      const bg = colorFor(bm.title);
      let iconHtml = "";
      if (bm.icon && bm.icon_is_url) {
        iconHtml = `<img class="nav-bm-ico-img" src="${esc(bm.icon)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="nav-bm-ico-fallback" style="background:${bg}" hidden>${letter}</span>`;
      } else if (bm.icon) {
        iconHtml = `<span class="nav-bm-ico-emoji" aria-hidden="true">${esc(bm.icon)}</span>`;
      } else if (bm.favicon) {
        iconHtml = `<img class="nav-bm-ico-img" src="${esc(bm.favicon)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="nav-bm-ico-fallback" style="background:${bg}" hidden>${letter}</span>`;
      } else {
        iconHtml = `<span class="nav-bm-ico-fallback" style="background:${bg}">${letter}</span>`;
      }
      const sub = bm.description || bm.host || bm.url;
      const dualBadge = bm.lan_url ? `<span class="nav-bm-dual" title="已配置内外网双地址">内/外</span>` : "";
      return `<div class="nav-bm-card" data-bm-id="${bm.id}" data-bm-group="${esc(bm.group_name || "常用导航")}" data-bm-fav="${bm.favorite ? 1 : 0}">
        <a class="nav-bm-link" href="${esc(bm.url)}" data-default-url="${esc(bm.url)}" data-lan="${esc(bm.lan_url || "")}" data-wan="${esc(bm.url)}" target="_blank" rel="noopener noreferrer">
          <div class="nav-bm-icon">${iconHtml}</div>
          <div class="nav-bm-info">
            <div class="nav-bm-title-row"><strong>${esc(bm.title)}</strong>${dualBadge}</div>
            <small title="${esc(sub)}">${esc(sub)}</small>
          </div>
        </a>
        <div class="nav-bm-actions">
          <button type="button" class="nav-bm-act-fav${bm.favorite ? " is-fav" : ""}" data-bm-fav-id="${bm.id}" title="${bm.favorite ? "取消收藏" : "标星收藏"}" aria-label="收藏">${bm.favorite ? "★" : "☆"}</button>
          <button type="button" class="nav-bm-act-edit" data-bm-edit-id="${bm.id}" title="编辑网址" aria-label="编辑">✎</button>
          <button type="button" class="nav-bm-act-del" data-bm-del-id="${bm.id}" title="删除网址" aria-label="删除">×</button>
        </div>
      </div>`;
    };

    const renderBookmarks = (search = "", currentScope = "all") => {
      syncGroupPills();
      const hideSection = currentScope === "apps" || currentScope === "updates" || currentScope === "offline";
      if (hideSection) {
        sec.hidden = true;
        return { visible: 0, total: bookmarks.length, sectionVisible: false };
      }
      const q = (search || "").trim().toLocaleLowerCase();
      const filtered = bookmarks.filter(bm => {
        if (currentScope === "favorite" && !bm.favorite) return false;
        if (activeBmGroup && (bm.group_name || "常用导航") !== activeBmGroup) return false;
        if (q) {
          const hay = `${bm.title} ${bm.description} ${bm.group_name} ${bm.url} ${bm.lan_url} ${bm.host}`.toLocaleLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      if (bookmarks.length === 0) {
        bodyEl.innerHTML = "";
        const showStarter = (currentScope === "all" || currentScope === "bookmarks") && !q;
        sec.hidden = !showStarter;
        if (starterEl) starterEl.hidden = !showStarter;
        return { visible: 0, total: 0, sectionVisible: showStarter };
      }

      if (starterEl) starterEl.hidden = true;
      if (filtered.length === 0) {
        bodyEl.innerHTML = "";
        sec.hidden = currentScope !== "bookmarks";
        if (currentScope === "bookmarks") {
          bodyEl.innerHTML = `<p class="nav-bm-empty-inline">当前筛选下暂无匹配的网址书签。</p>`;
        }
        return { visible: 0, total: bookmarks.length, sectionVisible: !sec.hidden };
      }

      sec.hidden = false;
      const grouped = new Map();
      for (const bm of filtered) {
        const g = (bm.group_name || "常用导航").trim();
        if (!grouped.has(g)) grouped.set(g, []);
        grouped.get(g).push(bm);
      }
      const showGroupHeaders = !activeBmGroup && grouped.size > 1;
      let html = "";
      for (const [gName, items] of grouped.entries()) {
        html += `<div class="nav-bm-group-block">`;
        if (showGroupHeaders) {
          html += `<div class="nav-bm-group-label"><span>${esc(gName)}</span><small>${items.length}</small></div>`;
        }
        html += `<div class="nav-bm-grid">${items.map(buildCardHtml).join("")}</div></div>`;
      }
      bodyEl.innerHTML = html;
      if (typeof window._dmApplyNavNetMode === "function") window._dmApplyNavNetMode();
      return { visible: filtered.length, total: bookmarks.length, sectionVisible: true };
    };
    window._dmRenderBookmarks = renderBookmarks;

    const openBookmarkModal = (bm = null, preset = null) => {
      if (!dlg || !form) return;
      const src = bm || preset || {};
      document.getElementById("nav-bm-dlg-title").textContent = bm ? `编辑网址 · ${bm.title}` : "添加网址导航";
      document.getElementById("nav-bm-id").value = bm ? String(bm.id) : "";
      document.getElementById("nav-bm-title").value = src.title || "";
      document.getElementById("nav-bm-group").value = src.group_name || activeBmGroup || "常用导航";
      document.getElementById("nav-bm-url").value = src.url || "";
      document.getElementById("nav-bm-lan").value = src.lan_url || "";
      document.getElementById("nav-bm-icon").value = src.icon || "";
      document.getElementById("nav-bm-desc").value = src.description || "";
      document.getElementById("nav-bm-fav").checked = Boolean(bm ? bm.favorite : false);
      document.getElementById("nav-bm-form-status").textContent = "";
      const delBtn = document.getElementById("nav-bm-delete-btn");
      if (delBtn) delBtn.hidden = !bm;
      const presetWrap = document.getElementById("nav-bm-dlg-presets");
      if (presetWrap) presetWrap.hidden = Boolean(bm);
      dlg.showModal();
      document.getElementById("nav-bm-title").focus();
    };

    const triggerAdd = () => openBookmarkModal(null, null);
    document.getElementById("nav-add-bookmark-btn")?.addEventListener("click", triggerAdd);
    document.getElementById("nav-add-bm-float")?.addEventListener("click", triggerAdd);
    document.getElementById("nav-bm-add-inline")?.addEventListener("click", triggerAdd);
    document.getElementById("nav-bm-starter-add")?.addEventListener("click", triggerAdd);
    document.getElementById("nav-bm-dlg-close")?.addEventListener("click", () => dlg.close());
    document.getElementById("nav-bm-cancel-btn")?.addEventListener("click", () => dlg.close());

    sec.addEventListener("click", e => {
      const presetBtn = e.target.closest("[data-preset-idx]");
      if (presetBtn) {
        const p = presets[Number(presetBtn.dataset.presetIdx)];
        if (p) openBookmarkModal(null, p);
        return;
      }
      const gBtn = e.target.closest("[data-bm-group]");
      if (gBtn && groupPillsEl?.contains(gBtn)) {
        activeBmGroup = gBtn.dataset.bmGroup || "";
        render();
        return;
      }
      const favBtn = e.target.closest("[data-bm-fav-id]");
      if (favBtn) {
        e.preventDefault();
        e.stopPropagation();
        const bid = Number(favBtn.dataset.bmFavId);
        fetch(`/nav/bookmarks/${bid}/favorite`, {
          method: "POST",
          body: new URLSearchParams({ csrf: getCsrf() }),
          headers: { "X-Requested-With": "XMLHttpRequest" },
        }).then(r => r.json()).then(d => {
          if (d.ok) {
            const target = bookmarks.find(x => x.id === bid);
            if (target) target.favorite = Boolean(d.favorite);
            render();
            window.dmToast?.(d.message, "success");
          }
        }).catch(() => {});
        return;
      }
      const editBtn = e.target.closest("[data-bm-edit-id]");
      if (editBtn) {
        e.preventDefault();
        e.stopPropagation();
        const target = bookmarks.find(x => x.id === Number(editBtn.dataset.bmEditId));
        if (target) openBookmarkModal(target, null);
        return;
      }
      const delBtn = e.target.closest("[data-bm-del-id]");
      if (delBtn) {
        e.preventDefault();
        e.stopPropagation();
        const bid = Number(delBtn.dataset.bmDelId);
        const target = bookmarks.find(x => x.id === bid);
        if (!target || !confirm(`确认删除网址「${target.title}」吗？`)) return;
        fetch(`/nav/bookmarks/${bid}/delete`, {
          method: "POST",
          body: new URLSearchParams({ csrf: getCsrf() }),
          headers: { "X-Requested-With": "XMLHttpRequest" },
        }).then(r => r.json()).then(d => {
          if (d.ok) {
            bookmarks = d.bookmarks || bookmarks.filter(x => x.id !== bid);
            render();
            window.dmToast?.("已删除网址书签", "success");
          }
        }).catch(() => {});
      }
    });

    dlg?.addEventListener("click", e => {
      const pBtn = e.target.closest("[data-preset-idx]");
      if (pBtn) {
        const p = presets[Number(pBtn.dataset.presetIdx)];
        if (p) {
          document.getElementById("nav-bm-title").value = p.title || "";
          document.getElementById("nav-bm-group").value = p.group_name || "常用导航";
          document.getElementById("nav-bm-url").value = p.url || "";
          document.getElementById("nav-bm-lan").value = p.lan_url || "";
          document.getElementById("nav-bm-icon").value = p.icon || "";
          document.getElementById("nav-bm-desc").value = p.description || "";
        }
        return;
      }
      const emoBtn = e.target.closest("[data-emoji]");
      if (emoBtn) {
        document.getElementById("nav-bm-icon").value = emoBtn.dataset.emoji || "";
      }
    });

    form?.addEventListener("submit", async e => {
      e.preventDefault();
      const status = document.getElementById("nav-bm-form-status");
      status.textContent = "正在保存…";
      const body = new URLSearchParams({
        csrf: getCsrf(),
        id: document.getElementById("nav-bm-id").value,
        title: document.getElementById("nav-bm-title").value.trim(),
        group_name: document.getElementById("nav-bm-group").value.trim() || "常用导航",
        url: document.getElementById("nav-bm-url").value.trim(),
        lan_url: document.getElementById("nav-bm-lan").value.trim(),
        icon: document.getElementById("nav-bm-icon").value.trim(),
        description: document.getElementById("nav-bm-desc").value.trim(),
        favorite: document.getElementById("nav-bm-fav").checked ? "1" : "0",
      });
      try {
        const res = await fetch("/nav/bookmarks", { method: "POST", body, headers: { "X-Requested-With": "XMLHttpRequest" } });
        const d = await res.json().catch(() => ({}));
        if (!res.ok || !d.ok) {
          status.textContent = d.message || "保存失败";
          return;
        }
        bookmarks = d.bookmarks || bookmarks;
        dlg.close();
        render();
        window.dmToast?.(d.message || "已保存网址书签", "success");
      } catch {
        status.textContent = "网络异常，保存失败";
      }
    });

    document.getElementById("nav-bm-delete-btn")?.addEventListener("click", async () => {
      const bid = Number(document.getElementById("nav-bm-id").value || 0);
      if (!bid || !confirm("确认删除这条网址书签吗？")) return;
      const res = await fetch(`/nav/bookmarks/${bid}/delete`, {
        method: "POST",
        body: new URLSearchParams({ csrf: getCsrf() }),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const d = await res.json().catch(() => ({}));
      if (res.ok && d.ok) {
        bookmarks = d.bookmarks || bookmarks.filter(x => x.id !== bid);
        dlg.close();
        render();
        window.dmToast?.("已删除网址书签", "success");
      }
    });

    // Export / Import JSON
    document.getElementById("nav-bm-export-btn")?.addEventListener("click", () => {
      if (!bookmarks.length) {
        window.dmToast?.("当前暂无可导出的自定义网址", "info");
        return;
      }
      const clean = bookmarks.map(({ title, url, lan_url, group_name, icon, description, favorite }) => ({
        title, url, lan_url, group_name, icon, description, favorite,
      }));
      const blob = new Blob([JSON.stringify(clean, null, 2)], { type: "application/json;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "lydeck-bookmarks.json";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1500);
    });
    document.getElementById("nav-bm-import-btn")?.addEventListener("click", () => {
      if (!impDlg) return;
      document.getElementById("nav-bm-imp-text").value = "";
      document.getElementById("nav-bm-imp-status").textContent = "";
      impDlg.showModal();
    });
    document.getElementById("nav-bm-imp-close")?.addEventListener("click", () => impDlg?.close());
    document.getElementById("nav-bm-imp-cancel")?.addEventListener("click", () => impDlg?.close());
    document.getElementById("nav-bm-imp-file")?.addEventListener("change", async e => {
      const f = e.target.files?.[0];
      if (!f) return;
      document.getElementById("nav-bm-imp-text").value = await f.text();
    });
    impForm?.addEventListener("submit", async e => {
      e.preventDefault();
      const st = document.getElementById("nav-bm-imp-status");
      const raw = (document.getElementById("nav-bm-imp-text").value || "").trim();
      if (!raw) { st.textContent = "请先粘贴 JSON 内容或选择文件"; return; }
      st.textContent = "正在导入…";
      const res = await fetch("/nav/bookmarks/import", {
        method: "POST",
        body: new URLSearchParams({ csrf: getCsrf(), payload: raw }),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || !d.ok) {
        st.textContent = d.message || "导入失败";
        return;
      }
      bookmarks = d.bookmarks || bookmarks;
      impDlg.close();
      render();
      window.dmToast?.(d.message || "导入成功", "success");
    });

    // Initial render
    render();
  })();

  // 2d. Customizable Navigation Portal Preferences & Per-App Card Overrides
  (() => {
    const DEFAULT_PREFS = {
      hero_mode: "minimal",
      custom_title: "",
      show_stats: true,
      show_search: true,
      show_tools: true,
      show_bookmarks: true,
      show_apps: true,
      hide_no_url_apps: false,
      section_order: "bookmarks_first",
      card_style: "tile",
      columns: "auto",
      show_status: true,
      show_subtitle: true,
      click_card_open: true,
      hidden_apps: [],
      app_overrides: {},
    };
    const STORAGE_KEY = "dm-nav-prefs";
    const getCsrf = () => document.querySelector('input[name="csrf"]')?.value || "";
    const escHtml = s => String(s ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));

    let prefs = Object.assign({}, DEFAULT_PREFS);
    try {
      const cached = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
      if (cached && typeof cached === "object") prefs = Object.assign({}, DEFAULT_PREFS, cached);
    } catch {}
    window._dmNavPrefs = prefs;

    // Snapshot original DOM state of every container card so overrides can be reverted cleanly
    const origCardState = new Map();
    const snapshotCards = () => {
      for (const card of list.querySelectorAll(".project-card")) {
        const key = card.dataset.key || "";
        if (!key || origCardState.has(key)) continue;
        const mark = card.querySelector(".app-mark");
        const titleLink = card.querySelector(".project-name h3 a");
        const subP = card.querySelector(".project-name p");
        const metaSpan = card.querySelector(".card-meta > span");
        const openA = card.querySelector("a.project-open");
        origCardState.set(key, {
          title: card.dataset.origTitle || titleLink?.textContent || key,
          subP: subP?.textContent || key,
          metaText: card.dataset.origSub || metaSpan?.textContent || "",
          markHtml: mark ? mark.innerHTML : "",
          markBg: mark ? mark.style.getPropertyValue("--mark") : "",
          hasOpen: Boolean(openA),
          openHref: openA?.getAttribute("href") || "",
          openDefault: openA?.dataset.defaultUrl || "",
          openLan: openA?.dataset.lan || "",
          openWan: openA?.dataset.wan || "",
          openHidden: openA ? openA.hidden : true,
        });
      }
    };

    const applyNavPrefs = (nextPrefs) => {
      if (nextPrefs && typeof nextPrefs === "object") {
        prefs = Object.assign({}, DEFAULT_PREFS, nextPrefs);
        if (!Array.isArray(prefs.hidden_apps)) prefs.hidden_apps = [];
        if (!prefs.app_overrides || typeof prefs.app_overrides !== "object") prefs.app_overrides = {};
      }
      window._dmNavPrefs = prefs;
      try { localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs)); } catch {}
      snapshotCards();

      installedSec.dataset.navHero = prefs.hero_mode || "minimal";
      installedSec.dataset.navCard = prefs.card_style || "tile";
      installedSec.dataset.navOrder = prefs.section_order || "bookmarks_first";
      installedSec.dataset.navCols = prefs.columns || "auto";
      installedSec.dataset.navStats = prefs.show_stats ? "1" : "0";
      installedSec.dataset.navStatus = prefs.show_status ? "1" : "0";
      installedSec.dataset.navSub = prefs.show_subtitle ? "1" : "0";
      if (prefs.columns && prefs.columns !== "auto") {
        installedSec.style.setProperty("--nav-cols", String(prefs.columns));
      } else {
        installedSec.style.removeProperty("--nav-cols");
      }

      const searchEl = document.getElementById("nav-web-search");
      const toolsEl = installedSec.querySelector(".library-tools");
      const floatOps = document.getElementById("nav-float-ops");
      if (searchEl) searchEl.hidden = !prefs.show_search;
      if (toolsEl) toolsEl.hidden = !prefs.show_tools;
      if (floatOps) floatOps.hidden = !(prefs.hero_mode === "hidden" && !prefs.show_tools);

      const greetEl = document.getElementById("nav-custom-greeting");
      if (greetEl) {
        const ct = (prefs.custom_title || "").trim();
        greetEl.textContent = ct;
        greetEl.hidden = !ct;
      }

      for (const b of document.querySelectorAll("#nav-card-style-switch [data-nav-card-btn]")) {
        b.setAttribute("aria-pressed", String(b.dataset.navCardBtn === (prefs.card_style || "tile")));
      }

      const hiddenSet = new Set(prefs.hidden_apps || []);
      let hiddenCount = 0;
      for (const card of list.querySelectorAll(".project-card")) {
        const key = card.dataset.key || "";
        const orig = origCardState.get(key);
        if (!orig) continue;
        const ov = (prefs.app_overrides && prefs.app_overrides[key]) || {};

        const titleLink = card.querySelector(".project-name h3 a");
        const subP = card.querySelector(".project-name p");
        const metaSpan = card.querySelector(".card-meta > span");
        const mark = card.querySelector(".app-mark");
        const actions = card.querySelector(".card-actions");

        const displayTitle = (ov.title || "").trim() || orig.title;
        if (titleLink) {
          titleLink.textContent = displayTitle;
          titleLink.title = displayTitle;
        }
        const displayDesc = (ov.desc || "").trim();
        if (subP) {
          subP.textContent = displayDesc || orig.subP;
          subP.title = displayDesc || orig.metaText || orig.subP;
        }
        if (metaSpan) {
          metaSpan.textContent = displayDesc || orig.metaText;
          metaSpan.title = displayDesc || orig.metaText;
        }
        if (mark) {
          const ico = (ov.icon || "").trim();
          if (ico) {
            mark.classList.add("has-custom-icon");
            if (/^https?:\/\//i.test(ico) || ico.startsWith("/")) {
              mark.innerHTML = `<img class="project-icon nav-custom-ico-img" src="${escHtml(ico)}" alt="" loading="lazy" referrerpolicy="no-referrer">`;
            } else {
              mark.innerHTML = `<span class="nav-custom-ico-emoji" aria-hidden="true">${escHtml(ico)}</span>`;
            }
          } else {
            mark.classList.remove("has-custom-icon");
            mark.innerHTML = orig.markHtml;
            if (orig.markBg) mark.style.setProperty("--mark", orig.markBg);
          }
        }

        let openA = card.querySelector("a.project-open");
        const customUrl = (ov.url || "").trim();
        const customLan = (ov.lan_url || "").trim();
        if (customUrl || customLan) {
          if (!openA && actions) {
            openA = document.createElement("a");
            openA.className = "btn project-open";
            openA.target = "_blank";
            openA.rel = "noopener noreferrer";
            openA.textContent = "打开 ↗";
            actions.append(openA);
          }
          if (openA) {
            const effDefault = customUrl || customLan || orig.openDefault;
            openA.dataset.defaultUrl = effDefault;
            openA.dataset.lan = customLan || orig.openLan;
            openA.dataset.wan = customUrl || orig.openWan;
            openA.href = effDefault;
            openA.hidden = false;
          }
        } else if (openA) {
          if (!orig.hasOpen) {
            openA.remove();
            openA = null;
          } else {
            openA.dataset.defaultUrl = orig.openDefault;
            openA.dataset.lan = orig.openLan;
            openA.dataset.wan = orig.openWan;
            openA.href = orig.openHref || orig.openDefault;
            openA.hidden = orig.openHidden;
          }
        }

        const hasAnyUrl = Boolean(openA && ((openA.dataset.defaultUrl || "").trim() || (openA.dataset.lan || "").trim() || (openA.dataset.wan || "").trim()));
        const isHidden = hiddenSet.has(key) || (Boolean(prefs.hide_no_url_apps) && !hasAnyUrl);
        card.dataset.navHidden = isHidden ? "1" : "0";
        if (isHidden) hiddenCount += 1;
        card.dataset.clickable = prefs.click_card_open ? "1" : "0";
      }

      const hidHint = document.getElementById("nav-apps-hidden-hint");
      if (hidHint) {
        hidHint.textContent = hiddenCount > 0 ? `已隐藏 ${hiddenCount} 个容器` : "";
        hidHint.hidden = hiddenCount === 0;
      }

      if (typeof window._dmApplyNavNetMode === "function") window._dmApplyNavNetMode();
      render();
    };

    const persistNavPrefs = async (nextPrefs, toastMsg = "") => {
      applyNavPrefs(nextPrefs);
      try {
        const body = new URLSearchParams({ csrf: getCsrf(), payload: JSON.stringify(prefs) });
        const r = await fetch("/system/api/nav-prefs", {
          method: "POST",
          body,
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok && d.prefs) {
          applyNavPrefs(d.prefs);
          if (toastMsg) window.dmToast?.(toastMsg, "success");
          return true;
        }
        window.dmToast?.(d.message || "导航配置保存失败", "error");
        return false;
      } catch {
        window.dmToast?.("网络异常，配置仅保存在本地", "error");
        return false;
      }
    };

    // Quick card style switch in toolbar
    document.getElementById("nav-card-style-switch")?.addEventListener("click", e => {
      const btn = e.target.closest("[data-nav-card-btn]");
      if (!btn) return;
      const next = btn.dataset.navCardBtn;
      if (!next || next === prefs.card_style) return;
      const labelsMap = { tile: "导航磁贴", icon: "极简图标墙", standard: "运维详情卡" };
      persistNavPrefs({ ...prefs, card_style: next }, `已切换为「${labelsMap[next] || next}」`);
    });

    // Whole-card click-to-open in tile / icon / clickable mode
    list.addEventListener("click", e => {
      if (!prefs.click_card_open) return;
      const card = e.target.closest(".project-card");
      if (!card) return;
      if (e.target.closest("a, button, summary, details, dialog, input, select, .drag-handle")) return;
      const openA = card.querySelector("a.project-open");
      if (openA && !openA.hidden && openA.href) {
        window.open(openA.href, "_blank", "noopener,noreferrer");
        return;
      }
      const detailA = card.querySelector("a.manage-project, .project-name h3 a");
      if (detailA && detailA.href) {
        location.href = detailA.href;
      }
    });

    // Customize Dialog
    const customDlg = document.getElementById("nav-custom-dialog");
    const customForm = document.getElementById("nav-custom-form");
    const appVisList = document.getElementById("nc-app-vis-list");
    let draftPrefs = null;

    const renderAppVisList = () => {
      if (!appVisList || !draftPrefs) return;
      snapshotCards();
      const hiddenSet = new Set(draftPrefs.hidden_apps || []);
      const rows = [];
      for (const card of list.querySelectorAll(".project-card")) {
        const key = card.dataset.key || "";
        const orig = origCardState.get(key);
        if (!orig) continue;
        const ov = (draftPrefs.app_overrides && draftPrefs.app_overrides[key]) || {};
        const name = (ov.title || "").trim() || orig.title;
        const isHidden = hiddenSet.has(key);
        const hasOv = Boolean(ov.title || ov.desc || ov.icon || ov.url || ov.lan_url);
        rows.push(
          `<div class="nav-app-vis-row${isHidden ? " is-hidden" : ""}" data-vis-key="${escHtml(key)}">` +
            `<label class="nav-app-vis-toggle"><input type="checkbox" data-vis-check="${escHtml(key)}"${isHidden ? "" : " checked"}>` +
            `<span class="nav-app-vis-name"><strong>${escHtml(name)}</strong><small>${escHtml(key)}${hasOv ? " · 已自定义" : ""}</small></span></label>` +
            `<button type="button" class="nav-mini-btn" data-vis-edit="${escHtml(key)}">✎ 自定义</button>` +
          `</div>`
        );
      }
      appVisList.innerHTML = rows.length ? rows.join("") : `<p class="meta">当前未发现本机 Docker 容器。</p>`;
    };

    const syncCustomDialog = () => {
      if (!customDlg || !draftPrefs) return;
      for (const grp of customDlg.querySelectorAll("[data-nc-group]")) {
        const key = grp.dataset.ncGroup;
        const val = String(draftPrefs[key] ?? "");
        for (const b of grp.querySelectorAll("[data-nc-val]")) {
          b.setAttribute("aria-pressed", String(b.dataset.ncVal === val));
        }
      }
      const setVal = (id, v) => { const el = document.getElementById(id); if (el) el.value = v || ""; };
      const setChk = (id, v) => { const el = document.getElementById(id); if (el) el.checked = Boolean(v); };
      setVal("nc-custom-title", draftPrefs.custom_title);
      setChk("nc-show-stats", draftPrefs.show_stats);
      setChk("nc-show-search", draftPrefs.show_search);
      setChk("nc-show-tools", draftPrefs.show_tools);
      setChk("nc-show-bookmarks", draftPrefs.show_bookmarks);
      setChk("nc-show-apps", draftPrefs.show_apps);
      setChk("nc-hide-no-url", draftPrefs.hide_no_url_apps);
      setChk("nc-click-open", draftPrefs.click_card_open);
      setChk("nc-show-status", draftPrefs.show_status);
      setChk("nc-show-subtitle", draftPrefs.show_subtitle);
      renderAppVisList();
    };

    const openCustomDialog = () => {
      if (!customDlg) return;
      draftPrefs = JSON.parse(JSON.stringify(prefs));
      const st = document.getElementById("nc-status");
      if (st) st.textContent = "";
      syncCustomDialog();
      if (!customDlg.open) customDlg.showModal();
    };

    for (const btnId of ["nav-custom-btn", "nav-custom-btn-bar", "nav-custom-btn-float", "nav-manage-apps-btn"]) {
      document.getElementById(btnId)?.addEventListener("click", openCustomDialog);
    }
    document.getElementById("nav-custom-close")?.addEventListener("click", () => customDlg?.close());
    document.getElementById("nc-cancel-btn")?.addEventListener("click", () => customDlg?.close());

    customDlg?.addEventListener("click", e => {
      const pill = e.target.closest("[data-nc-val]");
      if (pill && draftPrefs) {
        const grp = pill.closest("[data-nc-group]");
        if (grp) {
          draftPrefs[grp.dataset.ncGroup] = pill.dataset.ncVal;
          syncCustomDialog();
          applyNavPrefs(draftPrefs);
        }
        return;
      }
      const editBtn = e.target.closest("[data-vis-edit]");
      if (editBtn) {
        openAppOverrideModal(editBtn.dataset.visEdit);
      }
    });

    const bindDraftCheck = (id, field) => {
      document.getElementById(id)?.addEventListener("change", e => {
        if (!draftPrefs) return;
        draftPrefs[field] = Boolean(e.target.checked);
        applyNavPrefs(draftPrefs);
      });
    };
    bindDraftCheck("nc-show-stats", "show_stats");
    bindDraftCheck("nc-show-search", "show_search");
    bindDraftCheck("nc-show-tools", "show_tools");
    bindDraftCheck("nc-show-bookmarks", "show_bookmarks");
    bindDraftCheck("nc-show-apps", "show_apps");
    bindDraftCheck("nc-hide-no-url", "hide_no_url_apps");
    bindDraftCheck("nc-click-open", "click_card_open");
    bindDraftCheck("nc-show-status", "show_status");
    bindDraftCheck("nc-show-subtitle", "show_subtitle");
    document.getElementById("nc-custom-title")?.addEventListener("input", e => {
      if (!draftPrefs) return;
      draftPrefs.custom_title = e.target.value;
      applyNavPrefs(draftPrefs);
    });
    appVisList?.addEventListener("change", e => {
      const cb = e.target.closest("[data-vis-check]");
      if (!cb || !draftPrefs) return;
      const k = cb.dataset.visCheck;
      const set = new Set(draftPrefs.hidden_apps || []);
      if (cb.checked) set.delete(k);
      else set.add(k);
      draftPrefs.hidden_apps = [...set];
      cb.closest(".nav-app-vis-row")?.classList.toggle("is-hidden", !cb.checked);
      applyNavPrefs(draftPrefs);
    });
    document.getElementById("nc-show-all-apps")?.addEventListener("click", () => {
      if (!draftPrefs) return;
      draftPrefs.hidden_apps = [];
      draftPrefs.hide_no_url_apps = false;
      syncCustomDialog();
      applyNavPrefs(draftPrefs);
    });
    document.getElementById("nc-reset-btn")?.addEventListener("click", async () => {
      if (!confirm("确认恢复导航页默认布局与卡片设置吗？")) return;
      const body = new URLSearchParams({ csrf: getCsrf(), action: "reset" });
      try {
        const r = await fetch("/system/api/nav-prefs", { method: "POST", body, headers: { "X-Requested-With": "XMLHttpRequest" } });
        const d = await r.json().catch(() => ({}));
        if (r.ok && d.ok && d.prefs) {
          draftPrefs = JSON.parse(JSON.stringify(d.prefs));
          applyNavPrefs(d.prefs);
          syncCustomDialog();
          window.dmToast?.("已恢复导航页默认设置", "success");
        }
      } catch {}
    });
    customForm?.addEventListener("submit", async e => {
      e.preventDefault();
      if (!draftPrefs) return;
      const st = document.getElementById("nc-status");
      if (st) st.textContent = "正在保存…";
      const ok = await persistNavPrefs(draftPrefs, "导航页设置已保存");
      if (ok) customDlg.close();
      else if (st) st.textContent = "保存失败，请重试";
    });

    // Per-App Override Dialog
    const ovDlg = document.getElementById("nav-app-override-dialog");
    const ovForm = document.getElementById("nav-app-override-form");
    const openAppOverrideModal = key => {
      if (!ovDlg || !key) return;
      snapshotCards();
      const orig = origCardState.get(key) || { title: key };
      const ov = (prefs.app_overrides && prefs.app_overrides[key]) || {};
      const isHidden = (prefs.hidden_apps || []).includes(key);
      document.getElementById("nao-dlg-title").textContent = `自定义容器 · ${orig.title}`;
      document.getElementById("nao-key").value = key;
      document.getElementById("nao-title").value = ov.title || "";
      document.getElementById("nao-desc").value = ov.desc || "";
      document.getElementById("nao-icon").value = ov.icon || "";
      document.getElementById("nao-url").value = ov.url || "";
      document.getElementById("nao-lan").value = ov.lan_url || "";
      document.getElementById("nao-hidden").checked = isHidden;
      if (!ovDlg.open) ovDlg.showModal();
      document.getElementById("nao-title").focus();
    };
    list.addEventListener("click", e => {
      const btn = e.target.closest("[data-app-edit]");
      if (!btn) return;
      e.preventDefault();
      e.stopPropagation();
      openAppOverrideModal(btn.dataset.appEdit);
    });
    document.getElementById("nao-close")?.addEventListener("click", () => ovDlg?.close());
    document.getElementById("nao-cancel")?.addEventListener("click", () => ovDlg?.close());
    document.getElementById("nao-emoji-bar")?.addEventListener("click", e => {
      const b = e.target.closest("[data-nao-emoji]");
      if (b) document.getElementById("nao-icon").value = b.dataset.naoEmoji || "";
    });
    document.getElementById("nao-reset")?.addEventListener("click", async () => {
      const key = document.getElementById("nao-key").value;
      if (!key) return;
      const next = JSON.parse(JSON.stringify(prefs));
      delete next.app_overrides[key];
      next.hidden_apps = (next.hidden_apps || []).filter(x => x !== key);
      await persistNavPrefs(next, "已清除该容器的自定义设置");
      if (draftPrefs) { draftPrefs = JSON.parse(JSON.stringify(prefs)); syncCustomDialog(); }
      ovDlg?.close();
    });
    ovForm?.addEventListener("submit", async e => {
      e.preventDefault();
      const key = document.getElementById("nao-key").value;
      if (!key) return;
      const next = JSON.parse(JSON.stringify(prefs));
      const entry = {
        title: document.getElementById("nao-title").value.trim(),
        desc: document.getElementById("nao-desc").value.trim(),
        icon: document.getElementById("nao-icon").value.trim(),
        url: document.getElementById("nao-url").value.trim(),
        lan_url: document.getElementById("nao-lan").value.trim(),
      };
      if (Object.values(entry).some(Boolean)) next.app_overrides[key] = entry;
      else delete next.app_overrides[key];
      const set = new Set(next.hidden_apps || []);
      if (document.getElementById("nao-hidden").checked) set.add(key);
      else set.delete(key);
      next.hidden_apps = [...set];
      const ok = await persistNavPrefs(next, "容器卡片设置已保存");
      if (draftPrefs) { draftPrefs = JSON.parse(JSON.stringify(prefs)); syncCustomDialog(); }
      if (ok) ovDlg?.close();
    });

    // Apply immediately from cache, then hydrate from server
    applyNavPrefs(prefs);
    fetch("/system/api/nav-prefs", { cache: "no-store" })
      .then(r => r.ok ? r.json() : null)
      .then(d => { if (d && d.ok && d.prefs) applyNavPrefs(d.prefs); })
      .catch(() => {});
  })();

  // 3. Drag-and-drop card ordering
  const resetOrderBtn = document.getElementById("nav-order-reset");
  const defaultOrder = [...list.querySelectorAll(".project-card")].map(c => c.dataset.key);
  const saveOrder = () => {
    const keys = [...list.querySelectorAll(".project-card")].map(c => c.dataset.key);
    try { localStorage.setItem("dm-nav-order", JSON.stringify(keys)); } catch {}
    if (resetOrderBtn) resetOrderBtn.hidden = false;
  };
  const restoreOrder = () => {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem("dm-nav-order") || "null"); } catch {}
    if (!Array.isArray(saved) || !saved.length) return;
    const byKey = new Map([...list.querySelectorAll(".project-card")].map(c => [c.dataset.key, c]));
    let moved = false;
    for (const key of saved) {
      const node = byKey.get(key);
      if (node) { list.appendChild(node); moved = true; }
    }
    if (moved && resetOrderBtn) resetOrderBtn.hidden = false;
  };
  restoreOrder();
  let dragged = null;
  list.addEventListener("dragstart", e => {
    const card = e.target.closest(".project-card");
    if (!card) return;
    dragged = card;
    card.classList.add("is-dragging");
    e.dataTransfer.effectAllowed = "move";
    try { e.dataTransfer.setData("text/plain", card.dataset.key || ""); } catch {}
  });
  list.addEventListener("dragover", e => {
    if (!dragged) return;
    e.preventDefault();
    const target = e.target.closest(".project-card");
    if (!target || target === dragged) return;
    const rect = target.getBoundingClientRect();
    const after = (e.clientY - rect.top) > rect.height / 2;
    list.insertBefore(dragged, after ? target.nextSibling : target);
  });
  list.addEventListener("dragend", () => {
    if (!dragged) return;
    dragged.classList.remove("is-dragging");
    dragged = null;
    saveOrder();
  });
  if (resetOrderBtn) {
    resetOrderBtn.addEventListener("click", () => {
      try { localStorage.removeItem("dm-nav-order"); } catch {}
      const byKey = new Map([...list.querySelectorAll(".project-card")].map(c => [c.dataset.key, c]));
      for (const key of defaultOrder) {
        const node = byKey.get(key);
        if (node) list.appendChild(node);
      }
      resetOrderBtn.hidden = true;
    });
  }
})();

/* === Round 60-67: Store Custom Templates & Compose Editor === */
(() => {
  const csrfToken = document.querySelector('input[name="csrf"]')?.value || "";
  const editorModal = document.getElementById("compose-editor-modal");
  const openEditor = document.getElementById("open-compose-editor");
  if (openEditor && editorModal) {
    const projectInput = document.getElementById("compose-project-name");
    const warningsBox = document.getElementById("compose-raw-warnings");
    const yamlBox = document.getElementById("compose-yaml-input");
    const statusBox = document.getElementById("compose-yaml-status");
    const deployBtn = document.getElementById("compose-yaml-deploy");
    function approveDeployment(data) {
      const modal = byId("compose-approval"), field = byId("approval-name"), ok = byId("approval-ok");
      const projEl = byId("approval-project");
      projEl.textContent = data.project;
      projEl.title = "点击填入项目名";
      projEl.style.cursor = "pointer";
      projEl.onclick = () => { field.value = data.project; sync(); field.focus(); };
      byId("approval-risks").replaceChildren(...data.risks.map(risk => {
        const item = document.createElement("li");
        item.textContent = risk;
        return item;
      }));
      field.value = "";
      ok.disabled = true;
      const sync = () => { ok.disabled = field.value.trim() !== data.project; };
      field.oninput = sync;
      field.onchange = sync;
      field.onkeydown = e => {
        if (e.key === "Enter" && !ok.disabled) {
          e.preventDefault();
          modal.close("approved");
        }
      };
      modal.returnValue = "";
      ok.onclick = () => modal.close("approved");
      return new Promise(resolve => {
        modal.addEventListener("close", () => resolve(modal.returnValue === "approved" ? field.value.trim() : ""), {once:true});
        modal.showModal();
        field.focus();
      });
    }
    const renderWarnings = list => {
      if (!warningsBox) return;
      if (!list || !list.length) {
        warningsBox.hidden = true;
        warningsBox.replaceChildren();
        return;
      }
      warningsBox.replaceChildren();
      const title = document.createElement("strong");
      title.textContent = "配置提示（可按需修改后再部署）：";
      warningsBox.append(title);
      const ul = document.createElement("ul");
      for (const w of list) {
        const li = document.createElement("li");
        li.textContent = w;
        ul.append(li);
      }
      warningsBox.append(ul);
      warningsBox.hidden = false;
    };
    editorModal.addEventListener("close", () => {
      delete editorModal.dataset.storeMode;
      editorModal.dataset.loadId = String(Number(editorModal.dataset.loadId || 0) + 1);
      deployBtn.disabled = false;
    });
    openEditor.onclick = () => {
      renderWarnings([]);
      editorModal.showModal();
      if (yamlBox.value.trim()) window.dmComposeForm?.loadFromYaml(true);
      else window.dmComposeForm?.setMode("raw");
    };
    editorModal.querySelectorAll("[data-close]").forEach(b => b.onclick = () => editorModal.close());
    editorModal.querySelectorAll(".btn-snippet").forEach(btn => {
      btn.onclick = () => {
        const snippet = btn.dataset.snippet.replace(/\\n/g, "\n");
        yamlBox.value = (yamlBox.value ? yamlBox.value.replace(/\s*$/, "\n") : "") + snippet + "\n";
        yamlBox.focus();
      };
    });
    const rawPickDir = document.getElementById("compose-yaml-pick-dir");
    if (rawPickDir) {
      rawPickDir.onclick = () => {
        if (typeof window.dmOpenHostFolderPicker !== "function") return;
        const start = yamlBox.selectionStart ?? yamlBox.value.length;
        const end = yamlBox.selectionEnd ?? yamlBox.value.length;
        window.dmOpenHostFolderPicker({
          opener: rawPickDir,
          title: "选择或查找宿主机目录",
          csrf: csrfToken,
          pickLabel: "插入到光标处",
          onPick: chosen => {
            yamlBox.focus();
            yamlBox.setRangeText(chosen, start, end, "end");
            yamlBox.dispatchEvent(new Event("input", {bubbles: true}));
          },
        });
      };
    }
    async function composeRequest(button, path, fields, done) {
      const original = yamlBox.value;
      button.disabled = true;
      try {
        const body = new URLSearchParams({...fields, csrf: csrfToken});
        const res = await fetch(path,{method:"POST",body,signal:AbortSignal.timeout(95000)});
        const data = await res.json().catch(()=>null);
        if (!res.ok || !data || res.redirected) {
          statusBox.textContent = data?.message || ([401,403].includes(res.status)||res.redirected ?
            "登录已过期，请保存草稿后重新登录。" : "请求失败（HTTP "+res.status+"），请检查服务和网络。");
          return;
        }
        if (yamlBox.value!==original) {
          statusBox.textContent="编辑内容已变化，保留当前草稿。";
          return;
        }
        done(data);
      } catch {
        statusBox.textContent="请求超时或响应异常，已保留编辑内容，请重试。";
      } finally {button.disabled=false;}
    }
    document.getElementById("compose-yaml-check")?.addEventListener("click", async e=>{
      const btn = e.currentTarget;
      statusBox.textContent="正在校验语法…";
      if (window.dmComposeForm) {
        const synced = await window.dmComposeForm.syncToYaml(false);
        if (!synced) return;
      }
      composeRequest(btn,"/workbench/yaml-validate",{yaml:yamlBox.value},data=>{
        if (!data.valid) {statusBox.textContent=data.error||"格式错误";return;}
        yamlBox.value=data.formatted;
        if (window.dmComposeForm?.getMode() === "visual") window.dmComposeForm.loadFromYaml(true);
        statusBox.textContent="语法校验通过，包含服务："+data.services.join(", ");
      });
    });
    document.getElementById("gh-compose-fetch")?.addEventListener("click", e=>{
      const url=document.getElementById("gh-compose-url").value.trim();
      if (!url) {statusBox.textContent="请填写 GitHub 仓库或 Compose 文件地址。";return;}
      statusBox.textContent="正在从 GitHub 拉取并校验…";
      composeRequest(e.currentTarget,"/workbench/import-github",{url},data=>{
        if (!data.spec) {statusBox.textContent=data.message||"导入失败";return;}
        yamlBox.value=data.spec;
        if (projectInput && !projectInput.value.trim()) projectInput.value=(data.project||data.repo||"").slice(0,56);
        window.dmComposeForm?.loadFromYaml(true);
        statusBox.textContent="导入成功："+data.owner+"/"+data.repo+" ("+data.services.join(", ")+")";
      });
    });
    if (deployBtn) {
      deployBtn.addEventListener("click", async () => {
        if (window.dmComposeForm) {
          const synced = await window.dmComposeForm.syncToYaml(true);
          if (!synced) return;
        }
        const project = (projectInput?.value || "").trim();
        if (!project) {
          statusBox.textContent = "请先填写项目名称（如 jellyfin / cloudflared）。";
          projectInput?.focus();
          return;
        }
        if (!yamlBox.value.trim()) {
          statusBox.textContent = "请先填写或拉取 Compose YAML 配置。";
          yamlBox.focus();
          return;
        }
        deployBtn.disabled = true;
        const prevText = deployBtn.textContent;
        deployBtn.textContent = "正在拉取镜像并部署…";
        statusBox.textContent = "正在通过 Docker Compose 校验、拉取镜像并启动服务（首次拉取可能需要 10–60 秒）…";
        try {
          const body = new URLSearchParams({ project, spec: yamlBox.value, csrf: csrfToken });
          if(editorModal.dataset.storeMode)body.set("store_mode",editorModal.dataset.storeMode);
          const send = () => fetch("/workbench/compose-deploy", { method: "POST", body, signal: AbortSignal.timeout(330000) });
          let res = await send();
          let data = await res.json().catch(() => ({}));
          if (res.status === 409 && data.approval) {
            statusBox.textContent = "等待授权，尚未部署。";
            const name = await approveDeployment(data);
            if (!name) { statusBox.textContent = "已取消授权，尚未部署。"; return; }
            body.set("approval", data.approval);
            body.set("confirm_project", name);
            statusBox.textContent = "正在部署已授权的配置…";
            res = await send();
            data = await res.json().catch(() => ({}));
          }
          if (!res.ok || !data.ok) {
            statusBox.textContent = data.message || "部署失败，请检查 YAML 配置与端口占用。";
            return;
          }
          statusBox.textContent = data.message || "部署成功，正在跳转项目详情…";
          window.dmToast?.(data.message || "Compose 部署成功", "success");
          setTimeout(() => { location.href = data.url || ("/workbench/project/" + encodeURIComponent(data.project)); }, 650);
        } catch (err) {
          statusBox.textContent = "部署请求超时或连接中断，请到「Compose 编排」或「容器实例」核对状态。";
        } finally {
          deployBtn.disabled = false;
          deployBtn.textContent = prevText;
        }
      });
    }
    document.addEventListener("click", async e => {
      const trigger = e.target.closest("[data-compose-source]");
      if (!trigger) return;
      const source = trigger.dataset.composeSource || "";
      const path = trigger.dataset.composePath || "";
      const name = trigger.dataset.composeName || "";
      if (!source || !path) return;
      const parentDialog = trigger.closest("dialog");
      if (parentDialog && parentDialog !== editorModal) parentDialog.close();
      if (projectInput) projectInput.value = name.toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-|-$/g, "");
      yamlBox.value = "";
      window.dmComposeForm?.setMode("raw");
      const loadId = editorModal.dataset.loadId = String(Number(editorModal.dataset.loadId || 0) + 1);
      deployBtn.disabled = true;
      renderWarnings([]);
      statusBox.textContent = `正在从 ${source} 拉取「${name || path}」的原始 Compose YAML 并自动适配…`;
      editorModal.showModal();
      try {
        const mode = trigger.dataset.installMethod || "advanced";
        editorModal.dataset.storeMode=mode;
        const body = new URLSearchParams({ source, path, mode, csrf: csrfToken });
        const res = await fetch("/store/raw-compose", { method: "POST", body, signal: AbortSignal.timeout(30000) });
        const data = await res.json().catch(() => ({}));
        if (editorModal.dataset.loadId !== loadId) return;
        if (!res.ok || !data.ok) {
          statusBox.textContent = data.message || "拉取原始 Compose 失败，请重试。";
          return;
        }
        if (projectInput && data.project) projectInput.value = data.project;
        yamlBox.value = data.yaml || "";
        const warns = [...(data.warnings || [])];
        for (const chk of (data.preflight?.checks || [])) {
          if (chk.status === "error" || chk.status === "warn") {
            warns.push(`${chk.item}：${chk.detail}`);
          }
        }
        renderWarnings([...new Set(warns)]);
        if (mode === "native") {
          window.dmComposeForm?.setMode("raw");
          statusBox.textContent = "原生 Compose · 已加载上游原文。请核对变量、路径及权限后再部署。";
          return;
        }
        if (!await window.dmComposeForm?.loadFromYaml(true) || editorModal.dataset.loadId !== loadId) return;
        statusBox.textContent = "已拉取并解析为模块化表单，你可以直接修改端口、挂载目录、密钥与环境变量，或切换到「YAML 源码」微调，确认后点击「🚀 校验并直接部署」。";
        yamlBox.dispatchEvent(new Event("input"));
      } catch {
        if (editorModal.dataset.loadId === loadId) statusBox.textContent = "拉取上游 Compose 超时，请检查网络连接后重试。";
      } finally {
        if (editorModal.dataset.loadId === loadId) deployBtn.disabled = false;
      }
    });
    const quickImgBtn = document.getElementById("btn-store-quick-image");
    const quickCustomBtn = document.getElementById("btn-store-quick-custom");
    if (quickImgBtn) {
      quickImgBtn.addEventListener("click", async () => {
        const raw = (document.getElementById("search")?.value || "").trim();
        const isImg = /^[a-zA-Z0-9][a-zA-Z0-9./_:@-]*$/.test(raw);
        let imageRef = isImg ? raw : "nginx:alpine";
        if (isImg) {
          const leaf = imageRef.split("/").pop() || "";
          if (!leaf.includes(":") && !imageRef.includes("@")) imageRef += ":latest";
        }
        const repoLeaf = imageRef.split("@")[0].split("/").pop().split(":")[0];
        const slug = (repoLeaf || "custom-app").toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-|-$/g, "") || "custom-app";
        if (projectInput) projectInput.value = slug;
        yamlBox.value = [
          "services:",
          `  ${slug}:`,
          `    image: ${imageRef}`,
          "    restart: unless-stopped",
          "    ports:",
          '      - "8080:8080"',
          "    environment:",
          "      - TZ=Asia/Shanghai",
          "    volumes:",
          `      - /srv/docker/${slug}/config:/config`,
          "",
        ].join("\n");
        renderWarnings([
          isImg
            ? `已根据镜像 ${imageRef} 生成基础模板，请按该镜像文档核对容器端口（默认 8080）与挂载路径后再部署`
            : "搜索词包含非镜像字符，已生成基础模板，请将 image 字段替换为目标镜像名后部署",
        ]);
        editorModal.showModal();
        await window.dmComposeForm?.loadFromYaml(true);
        statusBox.textContent = "已生成可视化模块化配置，请核对端口与挂载目录后点击「🚀 校验并直接部署」。";
        yamlBox.dispatchEvent(new Event("input"));
      });
    }
    if (quickCustomBtn) {
      quickCustomBtn.addEventListener("click", () => {
        renderWarnings([]);
        editorModal.showModal();
        window.dmComposeForm?.loadFromYaml(true);
      });
    }
  }
  const customModal = document.getElementById("custom-store-modal");
  const openCustom = document.getElementById("open-custom-store");
  if (openCustom && customModal) {
    openCustom.onclick = () => customModal.showModal();
    customModal.querySelectorAll("[data-close]").forEach(b => b.onclick = () => customModal.close());
    document.getElementById("custom-store-form")?.addEventListener("submit", async e => {
      e.preventDefault();
      const form = e.target;
      const body = new URLSearchParams(new FormData(form));
      body.set("csrf", csrfToken);
      const res = await fetch("/store/custom", { method: "POST", body });
      const data = await res.json();
      document.getElementById("custom-store-status").textContent = data.message || "已保存";
      if (res.ok) setTimeout(() => customModal.close(), 500);
    });
  }
})();

/* === Navigation One-Click LAN Port Sniffer === */
(() => {
  const csrfToken = document.querySelector('input[name="csrf"]')?.value || "";
  const notice = document.getElementById("page-notice");
  const getPreferredLanHost = () => {
    try {
      const saved = JSON.parse(localStorage.getItem("dm-nav-hosts") || "{}");
      if (saved && saved.lan) return String(saved.lan).trim();
    } catch {}
    return "";
  };
  const showBanner = (msg, tone = "success") => {
    if (notice) {
      notice.dataset.tone = tone;
      notice.textContent = msg;
      notice.hidden = false;
    }
    window.dmToast?.(msg, tone);
  };
  const runSniff = async (btn, params = {}, lanInput = null, wanInput = null) => {
    if (!btn || btn.disabled) return;
    const prev = btn.textContent;
    btn.disabled = true;
    btn.textContent = "识别中…";
    try {
      const body = new URLSearchParams({ csrf: csrfToken, ...params });
      const lanHost = getPreferredLanHost();
      if (lanHost) body.set("lan_host", lanHost);
      const res = await fetch("/nav/sniff-lan", { method: "POST", body, signal: AbortSignal.timeout(30000) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        showBanner(data.message || "自动识别失败，请稍后重试。", "error");
        return;
      }
      if ((lanInput || wanInput) && data.updated && data.updated.length) {
        const item = data.updated[0];
        if (lanInput && item.lan) lanInput.value = item.lan;
        if (wanInput && item.wan) wanInput.value = item.wan;
        const parts = [];
        if (item.lan) parts.push(`内网 ${item.lan}`);
        if (item.wan) parts.push(`外网 ${item.wan}`);
        const suffix = (!item.wan && data.wan_hint) ? `（${data.wan_hint}）` : "";
        showBanner(parts.length ? `已自动识别：${parts.join(" · ")}${suffix}` : (data.message || "已更新"), (!item.wan && data.wan_hint) ? "info" : "success");
        return;
      }
      showBanner(data.message || "未发现新的可用内外网地址", "info");
    } catch {
      showBanner("自动识别超时或连接异常，请稍后重试。", "error");
    } finally {
      btn.disabled = false;
      btn.textContent = prev;
    }
  };

  document.addEventListener("click", e => {
    const modalBtn = e.target.closest("[data-sniff-modal]");
    if (modalBtn) {
      const form = modalBtn.closest("form");
      const lanInput = form?.querySelector('input[name="lan"]') || null;
      const wanInput = form?.querySelector('input[name="wan"]') || null;
      runSniff(modalBtn, { container: modalBtn.dataset.sniffModal, overwrite: "1" }, lanInput, wanInput);
    }
  });
})();
