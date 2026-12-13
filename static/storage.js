"use strict";
const root = document.getElementById("space");
const find = selector => root.querySelector(selector);
const rows = [...root.querySelectorAll(".space-item")];
const scope = find("#space-scope") || find("select"), sortBy = find("#space-sort"), clearBtn = find("#space-clear"), query = find("input");
const popup = find("dialog"), confirmButton = find("#space-confirm"), cancel = find("#space-cancel");
const detail = find("#space-detail"), statusLine = find("#space-status");
let kind = "", active, token, busy = false, rescan = false;

function filterRows() {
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
    if(!row.hidden) count++;
  }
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
  active = button.closest(".space-item").dataset;
  token = "";
  detail.textContent = "";
  rescan = false;
  popup.showModal();
  send("preview");
};
confirmButton.onclick = () => { if (token && !rescan) send("apply"); };
cancel.onclick = () => popup.close();
popup.oncancel = e => { if (busy) e.preventDefault(); };
popup.onclose = () => {token=""; if (rescan) location.reload();};

