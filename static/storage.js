"use strict";
const root = document.getElementById("space");
const find = selector => root.querySelector(selector);
const rows = [...root.querySelectorAll(".space-item")];
const scope = find("#space-scope") || find("select"), sortBy = find("#space-sort"), clearBtn = find("#space-clear"), query = find("input");
const popup = find("dialog"), confirmButton = find("#space-confirm"), cancel = find("#space-cancel");
const detail = find("#space-detail"), statusLine = find("#space-status");
const modalOpts = find("#space-modal-opts"), keepLabel = find("#space-keep-label");
const keepSelect = find("#space-keep-select"), keepReload = find("#space-keep-reload");
const batchScopeBox = find("#space-batch-scope");
const optSafe = find("#sp-opt-safe"), optTagged = find("#sp-opt-tagged");
const optRollback = find("#sp-opt-rollback"), optRbKeep = find("#sp-opt-rb-keep");
let kind = "", active, token, busy = false, rescan = false;
let modalKind = "single", imageBatchParams = null, batchFlags = null;

function parseHumanSize(text) {
  const m = String(text || "").trim().match(/^([\d.]+)\s*(B|KiB|MiB|GiB|TiB|KB|MB|GB|TB)$/i);
  if (!m) return 0;
  const n = parseFloat(m[1]);
  const unit = m[2].toLowerCase();
  const map = { b: 1, kb: 1e3, mb: 1e6, gb: 1e9, tb: 1e12, kib: 1024, mib: 1024 ** 2, gib: 1024 ** 3, tib: 1024 ** 4 };
  return n * (map[unit] || 1);
}

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let v = bytes, i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return (i === 0 ? Math.round(v) : v.toFixed(2)) + " " + units[i];
}

function hydrateVisuals() {
  // 1. Storage distribution bar across the 4 category cards
  const cards = [...root.querySelectorAll(".sp-card[data-card-used]")];
  if (cards.length) {
    const vals = cards.map(c => parseHumanSize(c.dataset.cardUsed));
    const total = vals.reduce((a, b) => a + b, 0);
    const totalNode = find("#sp-dist-total");
    if (totalNode) totalNode.textContent = total > 0 ? "名义合计 " + formatBytes(total) : "暂无占用数据";
    vals.forEach((v, idx) => {
      const pct = total > 0 ? (v / total) * 100 : 0;
      const seg = find(`.sp-dist-seg[data-seg="${idx}"]`);
      if (seg) seg.style.width = (v > 0 ? Math.max(pct, 1.5) : 0) + "%";
      const pctNode = find(`[data-card-pct="${idx}"]`);
      if (pctNode && total > 0) pctNode.textContent = pct < 0.1 && v > 0 ? "<0.1%" : pct.toFixed(1) + "%";
    });
  }
  // 2. Per-row relative size bar
  const maxSize = rows.reduce((m, r) => Math.max(m, Number(r.dataset.size || 0)), 0);
  if (maxSize > 0) {
    for (const row of rows) {
      const fill = row.querySelector(".sp-size-fill");
      if (!fill) continue;
      const sz = Number(row.dataset.size || 0);
      const pct = sz > 0 ? Math.max((sz / maxSize) * 100, 3) : 0;
      fill.style.width = Math.min(pct, 100).toFixed(1) + "%";
    }
  }
}

let pageIndex = 0;
const limit = 20;
function filterRows(change = 0) {
  pageIndex = typeof change === "number" ? change : 0;
  const q = query.value.trim().toLowerCase();
  const mode = sortBy ? sortBy.value : "default";
  const ordered = rows.slice();
  if (mode === "size") ordered.sort((a, b) => Number(b.dataset.size || 0) - Number(a.dataset.size || 0));
  else if (mode === "recover") ordered.sort((a, b) => Number(b.dataset.recover || 0) - Number(a.dataset.recover || 0));
  const emptyNode = find("#space-empty");
  if (emptyNode && emptyNode.parentNode) {
    for (const row of ordered) emptyNode.parentNode.insertBefore(row, emptyNode);
  }
  let count = 0;
  const sc = scope.value;
  for (const row of ordered) {
    const ucat = row.dataset.unused || "";
    const batchOk = row.dataset.batchOk === "yes" || row.dataset.ok === "yes";
    const matchScope = !sc
      || (sc === "yes" && batchOk)
      || (sc === "no" && !batchOk)
      || (sc === "unused" && (ucat === "unused_tagged" || ucat === "unused_rollback"))
      || (sc === "unused_tagged" && ucat === "unused_tagged")
      || (sc === "unused_rollback" && ucat === "unused_rollback");
    row.hidden = (kind && row.dataset.type!==kind) || !matchScope
      || !(row.dataset.id+" "+row.textContent).toLowerCase().includes(q);
    if(!row.hidden) row.hidden = Math.floor(count++ / limit) !== pageIndex;
  }
  const pages = Math.ceil(count / limit);
  find("#sp-pages").hidden = pages < 2;
  find("#sp-pages span").textContent = (pageIndex+1)+" / "+pages;
  find("#sp-prev").disabled = pageIndex===0;
  find("#sp-next").disabled = pageIndex+1>=pages;
  find("#space-count").textContent = count+" 项";
  if (emptyNode) emptyNode.hidden = count>0;
  if (clearBtn) clearBtn.hidden = !(kind || scope.value || q || (sortBy && sortBy.value !== "default"));
}
for (const tab of root.querySelectorAll("[data-kind]")) {
  tab.onclick = () => {
    kind = tab.dataset.kind;
    for (const other of root.querySelectorAll("[data-kind]")) other.setAttribute("aria-pressed",String(other===tab));
    filterRows();
  };
}
for (const [id,step] of [["#sp-prev",-1],["#sp-next",1]]) {
  find(id).onclick = () => {
    filterRows(pageIndex+step);
    scope.scrollIntoView({block:"center"});
  };
}
scope.onchange = query.oninput = filterRows;
if (sortBy) sortBy.onchange = filterRows;
if (clearBtn) clearBtn.onclick = () => {
  kind = "";
  scope.value = "";
  if (sortBy) sortBy.value = "default";
  query.value = "";
  for (const tab of root.querySelectorAll("[data-kind]")) tab.setAttribute("aria-pressed", String(tab.dataset.kind === ""));
  filterRows();
  query.focus();
};
hydrateVisuals();
filterRows();

async function send(action) {
  if (busy) return;
  busy = true;
  const applying = action==="apply";
  cancel.disabled = true;
  confirmButton.hidden = true;
  statusLine.textContent = applying ? "正在核对引用并清理…" : "正在重新扫描资源…";
  try {
    const body = new URLSearchParams({csrf:root.dataset.csrf,kind:active.type,id:active.id,action,token});
    const response = await fetch("/docker/cleanup",{method:"POST",body,signal:AbortSignal.timeout(100000)});
    const data = await response.json();
    if (!response.ok || applying) {
      statusLine.textContent = data.message || "操作未完成，请重新扫描。";
      rescan = true;
      return;
    }
    if (!data.token || data.row.id!==active.id || data.row.kind!==active.type) throw Error();
    token = data.token;
    const image = active.type==="image";
    detail.textContent = (image?"悬空镜像":"构建缓存")+"\n"+active.id+"\n\n"+data.row.detail+"\n预计回收 "+data.row.estimate;
    statusLine.textContent = (image?"删除后需重新拉取或构建。":"下次构建可能耗时更长。")+"只清理以上一项，操作不可撤销。预览有效期 2 分钟。";
    confirmButton.hidden = false;
  } catch {
    statusLine.textContent = applying ? "清理结果未知，请重新扫描后核对。" : "未获取有效预览，没有执行清理。";
    rescan = true;
  } finally {
    busy = cancel.disabled = false;
    cancel.textContent = rescan ? "重新扫描" : "取消";
  }
}
for (const button of root.querySelectorAll(".space-preview")) button.onclick = () => {
  modalKind = "single";
  imageBatchParams = null;
  batchFlags = null;
  if (modalOpts) modalOpts.hidden = true;
  if (batchScopeBox) batchScopeBox.hidden = true;
  find("#space-title").textContent="清理预览";
  confirmButton.textContent="确认清理此项";
  active = button.closest(".space-item").dataset;
  token = "";
  detail.textContent = "";
  rescan = false;
  popup.showModal();
  send("preview");
};
let timer, generation=0, lastJobState="", sawRunningInPage=false, dismissedJobId="";
const panel=find("#sp-job"), start=find("#sp-all");
const hubSafeBtn=find("#sp-hub-safe"), cleanAllUnusedBtn=find("#sp-clean-all-unused");
const cleanKeepBtn=find("#sp-clean-keep-recent"), cleanRollbackBtn=find("#sp-clean-rollback");
const metaEl=find("#sp-job-meta"), historyBox=find("#sp-history"), historyList=find("#sp-history-list"), historyTitle=find("#sp-history-title");
const unusedDelBtns=[...root.querySelectorAll(".space-unused-del")];
const controls=[start,hubSafeBtn,cleanAllUnusedBtn,cleanKeepBtn,cleanRollbackBtn,...root.querySelectorAll(".space-preview"),...unusedDelBtns].filter(Boolean);
for (const btn of controls) {
  btn.dataset.initDisabled = btn.disabled ? "1" : "0";
}
const refresh=find("#sp-job-refresh") || panel.querySelector(".sp-job-foot button");
const closeJobBtn=find("#sp-job-close");
refresh.onclick=()=>location.reload();
if (closeJobBtn) closeJobBtn.onclick=()=>{
  panel.hidden=true;
  if (panel.dataset.jobId) dismissedJobId=panel.dataset.jobId;
  sawRunningInPage=false;
};

for (const jumpBtn of root.querySelectorAll("[data-jump-scope]")) {
  jumpBtn.onclick = () => {
    const targetScope = jumpBtn.dataset.jumpScope || "";
    scope.value = targetScope;
    kind = targetScope === "yes" ? "" : "image";
    for (const tab of root.querySelectorAll("[data-kind]")) {
      tab.setAttribute("aria-pressed", String(tab.dataset.kind === kind));
    }
    if (sortBy && targetScope !== "yes") sortBy.value = "size";
    filterRows(0);
    const panelEl = find(".sp-panel");
    if (panelEl) panelEl.scrollIntoView({ behavior: "smooth", block: "start" });
  };
}

function formatStamp(ts) {
  if (!ts) return "—";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatDuration(started, finished) {
  if (!started) return "";
  const end = finished || (Date.now() / 1000);
  const sec = Math.max(0, Math.round(end - started));
  if (sec < 60) return `${sec} 秒`;
  const min = Math.floor(sec / 60);
  const rem = sec % 60;
  return `${min} 分 ${String(rem).padStart(2, "0")} 秒`;
}

function renderHistory(items) {
  if (!historyList) return;
  const records = Array.isArray(items) ? items : [];
  if (historyTitle) {
    historyTitle.textContent = records.length ? `后台清理历史 · 共 ${records.length} 条记录` : "后台清理历史 · 暂无记录";
  }
  historyList.replaceChildren();
  if (!records.length) {
    const empty = document.createElement("p");
    empty.className = "sp-hist-empty";
    empty.textContent = "暂无清理历史记录，执行一键清理或单项清理后将自动持久化保存。";
    historyList.append(empty);
    return;
  }
  const stateMap = { running: "进行中", done: "已完成", stopped: "已停止" };
  for (const item of records) {
    const row = document.createElement("div");
    row.className = "sp-hist-item";

    const badges = document.createElement("div");
    badges.className = "sp-hist-badges";
    const st = document.createElement("span");
    st.className = "sp-hist-pill " + (item.state || "stopped");
    st.textContent = stateMap[item.state] || item.state || "未知";
    badges.append(st);

    const mode = document.createElement("span");
    mode.className = "sp-hist-pill meta";
    const modeLabel = { single: "单项清理", image_batch: "批量删镜像", batch: "一键批量" }[item.mode] || "一键批量";
    mode.textContent = modeLabel;
    badges.append(mode);

    if (item.resumed) {
      const res = document.createElement("span");
      res.className = "sp-hist-pill meta";
      res.textContent = item.resumed_count > 1 ? `重启恢复 ×${item.resumed_count}` : "重启恢复";
      badges.append(res);
    }

    const main = document.createElement("div");
    main.className = "sp-hist-main";
    const headline = document.createElement("strong");
    const parts = [`${item.done || 0} / ${item.total || 0} 项`];
    if (item.reclaimed > 0 && item.reclaimed_label) parts.push(`释放约 ${item.reclaimed_label}`);
    if (item.skipped > 0) parts.push(`跳过 ${item.skipped} 项`);
    if (item.target) parts.push(item.target);
    headline.textContent = parts.join(" · ");
    const sub = document.createElement("small");
    sub.textContent = item.message || "—";
    main.append(headline, sub);

    const stamp = document.createElement("div");
    stamp.className = "sp-hist-time";
    const dur = formatDuration(item.started, item.finished);
    stamp.textContent = formatStamp(item.finished || item.started) + (dur ? ` · ${dur}` : "");

    row.append(badges, main, stamp);
    historyList.append(row);
  }
}

function showJob(job) {
  const running=job.state==="running";
  if (running) {
    sawRunningInPage=true;
    dismissedJobId="";
  }
  const jid=String(job.id||"");
  panel.dataset.jobId=jid;
  const shouldShow=running || (sawRunningInPage && job.state!=="idle" && jid!==dismissedJobId);
  panel.hidden=!shouldShow;
  for(const button of controls) {
    button.disabled = running || button.dataset.initDisabled === "1";
  }
  const stateTitle = ({running: job.resumed ? "面板重启后恢复清理中" : "后台清理中", done:"本次清理已完成", stopped:"清理已停止"}[job.state]||"");
  panel.querySelector("strong").textContent=stateTitle+" · "+job.done+" / "+job.total;
  if (metaEl) {
    const metaParts = [];
    if (job.total > 0) metaParts.push(Math.min(100, Math.round((job.done * 100) / job.total)) + "%");
    if (job.reclaimed > 0 && job.reclaimed_label) metaParts.push("已释放约 " + job.reclaimed_label);
    if (job.current && running) metaParts.push("当前: " + job.current);
    else if (job.finished) metaParts.push(formatStamp(job.finished));
    metaEl.textContent = metaParts.join(" · ");
  }
  const bar=panel.querySelector("progress");
  bar.max=job.total||1;
  bar.value=job.done;
  panel.querySelector(".sp-job-foot span").textContent=job.message;
  refresh.hidden=running;
  if (closeJobBtn) closeJobBtn.hidden=running;
  window.dmCleanupMonitor?.update(job);
}

const DONE_BANNER_KEY = "dm-storage-done-banner";
let autoReloadPending = false;

function restorePostReloadBanner() {
  try {
    const raw = sessionStorage.getItem(DONE_BANNER_KEY);
    if (!raw) return;
    sessionStorage.removeItem(DONE_BANNER_KEY);
    const info = JSON.parse(raw);
    if (!info || !info.ts || (Date.now() - info.ts) > 30000) return;
    panel.dataset.jobId = String(info.id || "");
    panel.hidden = false;
    panel.querySelector("strong").textContent = info.title || "本次清理已完成";
    if (metaEl) metaEl.textContent = info.meta || "已自动刷新最新占用";
    const bar = panel.querySelector("progress");
    bar.max = Math.max(1, Number(info.total || 1));
    bar.value = Math.min(bar.max, Number(info.done || bar.max));
    panel.querySelector(".sp-job-foot span").textContent = info.message || "页面已自动刷新最新空间占用。";
    refresh.hidden = true;
    if (closeJobBtn) closeJobBtn.hidden = false;
    sawRunningInPage = true;
    window.dmToast?.(info.toast || info.message || "清理已完成，已刷新最新占用", info.state === "done" ? "success" : "warning");
  } catch {}
}

function scheduleAutoReload(job) {
  if (autoReloadPending) return;
  autoReloadPending = true;
  const done = job.state === "done";
  const title = (done ? "本次清理已完成" : "清理已停止") + ` · ${job.done || 0} / ${job.total || 0}`;
  const metaParts = [];
  if (job.reclaimed > 0 && job.reclaimed_label) metaParts.push("释放约 " + job.reclaimed_label);
  metaParts.push("已自动刷新");
  const summaryMsg = done
    ? `清理已完成（${job.done || 0} / ${job.total || 0} 项${job.reclaimed > 0 && job.reclaimed_label ? "，释放约 " + job.reclaimed_label : ""}），已自动刷新最新空间占用。`
    : `${job.message || "清理已停止"}（已刷新当前剩余占用）`;
  try {
    sessionStorage.setItem(DONE_BANNER_KEY, JSON.stringify({
      id: job.id || "",
      state: job.state,
      done: job.done || 0,
      total: job.total || 0,
      title,
      meta: metaParts.join(" · "),
      message: summaryMsg,
      toast: summaryMsg,
      ts: Date.now(),
    }));
  } catch {}
  panel.querySelector(".sp-job-foot span").textContent = done
    ? "清理完成，正在自动刷新最新占用…"
    : `${job.message || "清理已停止"}，正在刷新最新占用…`;
  setTimeout(() => {
    if (!document.querySelector("dialog[open]")) location.reload();
    else rescan = true;
  }, done ? 900 : 1400);
}

restorePostReloadBanner();

async function poll(withHistory = false) {
  clearTimeout(timer);
  const current=++generation;
  try {
    const url = withHistory ? "/docker/cleanup/status?history=1" : "/docker/cleanup/status";
    const response=await fetch(url,{cache:"no-store",signal:AbortSignal.timeout(10000)});
    const job=await response.json();
    if(current!==generation)return;
    if(!response.ok || !job.state) throw Error();
    const justFinished = lastJobState === "running" && job.state !== "running";
    lastJobState = job.state;
    if (!autoReloadPending) showJob(job);
    if (Array.isArray(job.history)) {
      renderHistory(job.history);
    }
    if (justFinished && (job.state === "done" || (job.state === "stopped" && (job.done || 0) > 0))) {
      scheduleAutoReload(job);
      return;
    }
    if (justFinished && !Array.isArray(job.history)) {
      poll(true);
      return;
    }
    if(job.state==="running") timer=setTimeout(()=>poll(false),1500);
  } catch {
    if(current!==generation)return;
    if (sawRunningInPage) {
      panel.hidden=false;
      panel.querySelector(".sp-job-foot span").textContent="进度暂时无法获取，正在重连…";
    }
    timer=setTimeout(()=>poll(withHistory),6000);
  }
}
if (historyBox) {
  historyBox.addEventListener("toggle", () => {
    if (historyBox.open) poll(true);
  });
}
poll(true);
window.addEventListener("pageshow",e=>{if(e.persisted)poll(true);});
async function batchRequest(action, flags) {
  const body=new URLSearchParams({csrf:root.dataset.csrf,kind:"batch",action,token});
  if(action==="preview" && flags){
    body.set("include_safe", flags.safe ? "1" : "0");
    body.set("include_unused_tagged", flags.tagged ? "1" : "0");
    body.set("include_rollback", flags.rollback ? "1" : "0");
    if(flags.rollback) body.set("rollback_keep", String(flags.rollbackKeep ?? 0));
  }
  const response=await fetch("/docker/cleanup",{method:"POST",body,signal:AbortSignal.timeout(100000)});
  const data=await response.json().catch(()=>({}));
  if(!response.ok){
    const err=Error(data.message||"请求失败");
    if(data.job)err.job=data.job;
    throw err;
  }
  return data;
}
async function imageBatchRequest(action, extra) {
  const body=new URLSearchParams({csrf:root.dataset.csrf,action});
  if(action==="apply") body.set("token", token);
  else if(extra){
    for(const [k,v] of Object.entries(extra)){
      if(v!==undefined && v!==null && v!=="") body.set(k, String(v));
    }
  }
  const response=await fetch("/docker/images/batch-delete",{method:"POST",body,signal:AbortSignal.timeout(100000)});
  const data=await response.json().catch(()=>({}));
  if(!response.ok){
    const err=Error(data.message||"请求失败");
    if(data.job)err.job=data.job;
    throw err;
  }
  return data;
}
function formatRunningJobHint(j) {
  if(!j || j.state!=="running") return "";
  const parts=[`当前进度：${j.done||0} / ${j.total||0} 项`];
  if(j.reclaimed>0 && j.reclaimed_label) parts.push(`已释放约 ${j.reclaimed_label}`);
  if(j.current) parts.push(`正在处理 ${j.current}`);
  return "（" + parts.join(" · ") + "）";
}
async function runUnifiedBatchPreview(title, showScope) {
  if(busy)return;
  modalKind="batch";
  imageBatchParams=null;
  if(modalOpts) modalOpts.hidden=true;
  if(batchScopeBox) batchScopeBox.hidden=!showScope;
  token="";
  rescan=false;
  find("#space-title").textContent=title;
  detail.textContent="";
  const flags = showScope ? {
    safe: optSafe ? optSafe.checked : true,
    tagged: optTagged ? optTagged.checked : true,
    rollback: optRollback ? optRollback.checked : true,
    rollbackKeep: optRbKeep ? Number(optRbKeep.value || 0) : 0,
  } : { safe: true, tagged: false, rollback: false, rollbackKeep: 0 };
  batchFlags = flags;
  if (!flags.safe && !flags.tagged && !flags.rollback) {
    statusLine.textContent="请至少勾选一项要清理的资源类别。";
    confirmButton.hidden=true;
    if(!popup.open) popup.showModal();
    return;
  }
  statusLine.textContent="正在核对所选范围的可清理资源…";
  busy=cancel.disabled=confirmButton.hidden=true;
  if(!popup.open) popup.showModal();
  try {
    const data=await batchRequest("preview", flags);
    const bd=data.breakdown||{};
    const summaryParts=[];
    if(bd.dangling) summaryParts.push(`悬空镜像 ${bd.dangling} 个`);
    if(bd.cache) summaryParts.push(`构建缓存 ${bd.cache} 项`);
    if(bd.unused_tagged) summaryParts.push(`未使用镜像 ${bd.unused_tagged} 个`);
    if(bd.rollback) summaryParts.push(`历史回滚镜像 ${bd.rollback} 个`);
    const labelOf=r=>{
      if(r.kind==="cache") return "缓存 " + (r.name || r.id);
      if(r.kind==="tagged_image") return (r.is_rollback ? "回滚 " : "未用 ") + (r.name || r.id);
      return "悬空 " + (r.name || r.id);
    };
    detail.textContent=
      (summaryParts.length ? summaryParts.join(" · ") : `共 ${data.items.length} 项`) +
      `\n预计释放上限 ${data.estimate}（含镜像共享层名义体积，已排除运行/停止容器、已归档回滚点及部署清单引用）\n\n` +
      data.items.map(r=>`- ${labelOf(r)}  (${r.estimate || r.size})`).join("\n");
    statusLine.textContent="预览有效期 2 分钟。删除不可撤销，提交后将在后台按顺序一次清完，完成后自动刷新最新空间占用。";
    token=data.token;
    confirmButton.textContent="后台清理 "+data.items.length+" 项";
    confirmButton.hidden=false;
  } catch(err) {
    if(err.job){ sawRunningInPage=true; showJob(err.job); }
    statusLine.textContent="预览失败，未执行清理。"+err.message+formatRunningJobHint(err.job);
  } finally {busy=cancel.disabled=false;}
}
function openUnifiedBatch() {
  const hero = find(".sp-hero");
  const safeN = Number(hero?.dataset.safeCount || 0);
  const taggedN = Number(hero?.dataset.taggedCount || 0);
  const rbN = Number(hero?.dataset.rollbackCount || 0);
  if (optSafe) optSafe.checked = safeN > 0;
  if (optTagged) optTagged.checked = taggedN > 0;
  if (optRollback) optRollback.checked = rbN > 0;
  if (optRbKeep) optRbKeep.value = "0";
  runUnifiedBatchPreview("一键清理 · 汇总全部可清理资源", true);
}
function openSafeOnlyBatch() {
  runUnifiedBatchPreview("清理悬空镜像与超 24h 构建缓存", false);
}
async function previewImageBatch(title, params, keepOptions) {
  if(busy)return;
  modalKind="image_batch";
  imageBatchParams=Object.assign({}, params);
  batchFlags=null;
  if(batchScopeBox) batchScopeBox.hidden=true;
  token="";
  rescan=false;
  find("#space-title").textContent=title;
  if(modalOpts && keepSelect && keepLabel){
    if(keepOptions && keepOptions.length){
      keepLabel.textContent=params.mode==="rollback_prune" ? "每类回滚保留最近" : "每仓库保留最近";
      const curVal=String(params.keep ?? keepOptions[0].value);
      keepSelect.replaceChildren();
      for(const opt of keepOptions){
        const el=document.createElement("option");
        el.value=String(opt.value);
        el.textContent=opt.label;
        if(el.value===curVal) el.selected=true;
        keepSelect.append(el);
      }
      modalOpts.hidden=false;
    } else {
      modalOpts.hidden=true;
    }
  }
  detail.textContent="";
  statusLine.textContent="正在核对未使用镜像引用并生成预览…";
  busy=cancel.disabled=confirmButton.hidden=true;
  if(!popup.open) popup.showModal();
  try {
    const data=await imageBatchRequest("preview", imageBatchParams);
    const note=imageBatchParams.mode==="rollback_prune"
      ? "（已自动保护归档回滚点、运行/停止容器及当前部署清单引用）"
      : "（已自动保护运行/停止容器、部署清单及历史回滚镜像）";
    detail.textContent=
      `预计清理 ${data.count} 个未使用镜像 · 名义体积约 ${data.estimate}\n${note}\n\n` +
      (data.items||[]).map(r=>`- ${r.name}  (${r.size})`).join("\n");
    statusLine.textContent="预览有效期 2 分钟。提交后将在后台持久化执行（面板重启可自动恢复），进度可在右下角查看。";
    token=data.token;
    confirmButton.textContent=`确认后台删除 ${data.count} 个镜像`;
    confirmButton.hidden=false;
  } catch(err) {
    if(err.job){ sawRunningInPage=true; showJob(err.job); }
    statusLine.textContent=err.message+formatRunningJobHint(err.job);
  } finally {
    busy=cancel.disabled=false;
  }
}
start.onclick=openUnifiedBatch;
if(hubSafeBtn) hubSafeBtn.onclick=openSafeOnlyBatch;
for (const el of [optSafe, optTagged, optRollback, optRbKeep].filter(Boolean)) {
  el.onchange = () => {
    if (modalKind === "batch" && batchScopeBox && !batchScopeBox.hidden) {
      runUnifiedBatchPreview("一键清理 · 汇总全部可清理资源", true);
    }
  };
}
if(cleanAllUnusedBtn) cleanAllUnusedBtn.onclick=()=>previewImageBatch("清理全部未使用镜像（带标签）", {mode:"all_unused"});
if(cleanKeepBtn) cleanKeepBtn.onclick=()=>previewImageBatch(
  "按仓库保留近 N 版 · 清理旧镜像",
  {mode:"keep_recent", keep:"2"},
  [{value:"1",label:"1 个标签"},{value:"2",label:"2 个标签"},{value:"3",label:"3 个标签"},{value:"5",label:"5 个标签"}]
);
if(cleanRollbackBtn) cleanRollbackBtn.onclick=()=>previewImageBatch(
  "清理历史回滚镜像",
  {mode:"rollback_prune", keep:"1"},
  [{value:"0",label:"0 个（清理全部未引用回滚）"},{value:"1",label:"1 个（推荐）"},{value:"2",label:"2 个"},{value:"3",label:"3 个"}]
);
if(keepReload && keepSelect){
  const rePreview=()=>{
    if(modalKind!=="image_batch" || !imageBatchParams) return;
    imageBatchParams.keep=keepSelect.value;
    const opts=imageBatchParams.mode==="rollback_prune"
      ? [{value:"0",label:"0 个（清理全部未引用回滚）"},{value:"1",label:"1 个（推荐）"},{value:"2",label:"2 个"},{value:"3",label:"3 个"}]
      : [{value:"1",label:"1 个标签"},{value:"2",label:"2 个标签"},{value:"3",label:"3 个标签"},{value:"5",label:"5 个标签"}];
    previewImageBatch(find("#space-title").textContent, imageBatchParams, opts);
  };
  keepReload.onclick=rePreview;
  keepSelect.onchange=rePreview;
}
for(const delBtn of unusedDelBtns){
  delBtn.onclick=()=>{
    const id=delBtn.dataset.id||"";
    const isRb=delBtn.dataset.rb==="1";
    const name=delBtn.dataset.name||id.slice(0,19);
    previewImageBatch(
      isRb ? `删除历史回滚镜像 · ${name}` : `删除未使用镜像 · ${name}`,
      {mode:"selected", ids:id, include_rollback:isRb?"1":"0"}
    );
  };
}
confirmButton.onclick=async()=>{
  if(busy||rescan||!token)return;
  if(modalKind==="single")return send("apply");
  busy=cancel.disabled=confirmButton.hidden=true;
  statusLine.textContent="正在提交后台任务…";
  try {
    const job=modalKind==="image_batch" ? await imageBatchRequest("apply") : await batchRequest("apply");
    if(job.state!=="running")throw Error("未确认启动");
    generation++;
    lastJobState="running";
    sawRunningInPage=true;
    showJob(job);
    window.dmCleanupMonitor?.ping();
    popup.close();
  } catch(err) {
    if(err.job){ sawRunningInPage=true; showJob(err.job); }
    statusLine.textContent=err.message+formatRunningJobHint(err.job)+" 请关闭弹窗查看任务状态，避免重复提交。";
  } finally {
    token="";
    busy=cancel.disabled=false;
    poll(true);
  }
};
cancel.onclick = () => popup.close();
popup.oncancel = e => { if (busy) e.preventDefault(); };
popup.onclose = () => {token=""; if (rescan) location.reload();};
