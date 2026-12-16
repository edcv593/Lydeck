"use strict";
const root = document.getElementById("space");
const find = selector => root.querySelector(selector);
const rows = [...root.querySelectorAll(".space-item")];
const scope = find("#space-scope") || find("select"), sortBy = find("#space-sort"), clearBtn = find("#space-clear"), query = find("input");
const popup = find("dialog"), confirmButton = find("#space-confirm"), cancel = find("#space-cancel");
const detail = find("#space-detail"), statusLine = find("#space-status");
let kind = "", active, token, busy = false, rescan = false;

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
  for (const row of ordered) {
    row.hidden = (kind && row.dataset.type!==kind) || (scope.value && row.dataset.ok!==scope.value)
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
  batch = null;
  find("#space-title").textContent="清理预览";
  confirmButton.textContent="确认清理此项";
  active = button.closest(".space-item").dataset;
  token = "";
  detail.textContent = "";
  rescan = false;
  popup.showModal();
  send("preview");
};
let batch = null, timer, generation=0;
const panel=find("#sp-job"), start=find("#sp-all");
const controls=[start,...root.querySelectorAll(".space-preview")];
const refresh=panel.querySelector("button");
refresh.onclick=()=>location.reload();
function showJob(job) {
  const running=job.state==="running";
  panel.hidden=job.state==="idle";
  for(const button of controls) button.disabled=running || (button===start && !rows.some(r=>r.dataset.ok==="yes"));
  panel.querySelector("strong").textContent=({running:"后台清理中",done:"最近一次清理完成",stopped:"清理已停止"}[job.state]||"")+" · "+job.done+" / "+job.total;
  const bar=panel.querySelector("progress");
  bar.max=job.total||1;
  bar.value=job.done;
  panel.querySelector("span").textContent=job.message;
  refresh.hidden=running;
}
async function poll() {
  clearTimeout(timer);
  const current=++generation;
  try {
    const response=await fetch("/docker/cleanup/status",{cache:"no-store",signal:AbortSignal.timeout(10000)});
    const job=await response.json();
    if(current!==generation)return;
    if(!response.ok || !job.state) throw Error();
    showJob(job);
    if(job.state==="running") timer=setTimeout(poll,1800);
  } catch {
    if(current!==generation)return;
    panel.hidden=false;
    panel.querySelector("span").textContent="进度暂时无法获取，正在重连…";
    timer=setTimeout(poll,6000);
  }
}
poll();
window.addEventListener("pageshow",e=>{if(e.persisted)poll();});
async function batchRequest(action) {
  const body=new URLSearchParams({csrf:root.dataset.csrf,kind:"batch",action,token});
  const response=await fetch("/docker/cleanup",{method:"POST",body,signal:AbortSignal.timeout(100000)});
  const data=await response.json();
  if(!response.ok)throw Error(data.message||"请求失败");
  return data;
}
start.onclick=async()=>{
  if(busy)return;
  batch=true;
  token="";
  rescan=false;
  find("#space-title").textContent="一键清理 · 全部可清理资源";
  detail.textContent="";
  statusLine.textContent="正在核对可清理资源…";
  busy=cancel.disabled=confirmButton.hidden=true;
  popup.showModal();
  try {
    const data=await batchRequest("preview");
    const images=data.items.filter(r=>r.kind==="image").length;
    detail.textContent="悬空镜像 "+images+" 项 · 构建缓存 "+(data.items.length-images)+" 项\n预计回收 "+data.estimate+"\n\n"+
      data.items.map(r=>(r.kind==="image"?"镜像 ":"缓存 ")+r.id+" · "+r.estimate).join("\n");
    statusLine.textContent="包含所有分页，预览有效期 2 分钟。删除不可撤销，资源变化时停止。提交成功后可关闭页面。";
    token=data.token;
    confirmButton.textContent="后台清理 "+data.items.length+" 项";
    confirmButton.hidden=false;
  } catch(err) {
    statusLine.textContent="预览失败，未执行清理。"+err.message;
  } finally {busy=cancel.disabled=false;}
};
confirmButton.onclick=async()=>{
  if(busy||rescan||!token)return;
  if(!batch)return send("apply");
  busy=cancel.disabled=confirmButton.hidden=true;
  statusLine.textContent="正在提交后台任务…";
  try {
    const job=await batchRequest("apply");
    if(job.state!=="running")throw Error("未确认启动");
    generation++;
    showJob(job);
    popup.close();
    panel.scrollIntoView({block:"center"});
  } catch(err) {
    statusLine.textContent=err.message+" 请关闭弹窗查看任务状态，避免重复提交。";
  } finally {
    token="";
    busy=cancel.disabled=false;
    poll();
  }
};
cancel.onclick = () => popup.close();
popup.oncancel = e => { if (busy) e.preventDefault(); };
popup.onclose = () => {token=""; if (rescan) location.reload();};
