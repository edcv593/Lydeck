"use strict";
document.getElementById("reload").onclick = e => {
  e.currentTarget.disabled = true;
  e.currentTarget.textContent = "刷新中…";
  location.reload();
};
const search = document.querySelector(".dock-tools input");
const filter = document.querySelector(".dock-tools select");
if (search) {
  function display() {
    let count = 0;
    for (const row of document.querySelectorAll(".dock tbody tr")) {
      const status = row.cells[1].textContent;
      const match = !filter?.value || (filter.value === "running" ? status==="运行中" : ["已停止","dead"].includes(status));
      row.hidden = !match || !row.textContent.toLowerCase().includes(search.value.trim().toLowerCase());
      if (!row.hidden) count++;
    }
    document.getElementById("count").textContent = count+" 条";
    document.getElementById("empty").hidden = !!count;
  }
  if (filter) {
    filter.value = new URLSearchParams(location.search).get("state") || "";
    filter.onchange = display;
  }
  search.oninput = display;
  display();
}
const library = document.getElementById("library");
if (library) {
  let images = JSON.parse(library.dataset.images);
  const csrf = library.dataset.csrf || "";
  const one = s => library.querySelector(s);
  const list = one("#im-list"), panel = one("#im-side");
  const input = one("input"), sort = one("select");
  const queryParams = new URLSearchParams(location.search);
  input.value = queryParams.get("image") || "";
  const wantUnused = queryParams.get("unused") === "1";
  if (wantUnused && sort) sort.value = "size";
  const noticeEl = one("#im-notice"), pruneBtn = one("#im-prune-dangling"), aiBtn = one("#im-ai-audit");
  const keepRecentBtn = one("#im-keep-recent"), batchDelBtn = one("#im-batch-del");
  const selectAllBtn = one("#im-select-all-btn"), checkAllBox = one("#im-check-all");
  const batchModal = document.getElementById("im-batch-modal");
  const keepControls = document.getElementById("im-keep-controls");
  const keepNSelect = document.getElementById("im-keep-n");
  const keepRepoInput = document.getElementById("im-keep-repo");
  const keepPreviewBtn = document.getElementById("im-keep-preview");
  const batchDetail = document.getElementById("im-batch-detail");
  const batchStatus = document.getElementById("im-batch-status");
  const batchConfirm = document.getElementById("im-batch-confirm");
  const batchCancel = document.getElementById("im-batch-cancel");
  const batchClose = document.getElementById("im-batch-close");
  const batchTitle = document.getElementById("im-batch-title");
  let page = 1, selected, filters = [0, wantUnused ? 2 : 0, 0];
  let currentFilteredSelectable = [], currentVisibleSelectable = [];
  const checkedIds = new Set();
  const isRollbackImage = i => i.archived || (i.tags || []).some(t => t.startsWith("docker-manger-rollback/") || t.startsWith("lydeck-rollback/"));
  const isSelectable = i => !i.links.length && !isRollbackImage(i);
  function syncBatchButton() {
    if (batchDelBtn) {
      batchDelBtn.hidden = checkedIds.size === 0;
      batchDelBtn.textContent = `🗑 批量删除 (${checkedIds.size})`;
    }
    if (checkAllBox) {
      const visTotal = currentVisibleSelectable.length;
      const visChecked = currentVisibleSelectable.filter(i => checkedIds.has(i.id)).length;
      checkAllBox.disabled = visTotal === 0;
      checkAllBox.checked = visTotal > 0 && visChecked === visTotal;
      checkAllBox.indeterminate = visChecked > 0 && visChecked < visTotal;
    }
    if (selectAllBtn) {
      const allTotal = currentFilteredSelectable.length;
      selectAllBtn.hidden = allTotal === 0;
      if (allTotal > 0) {
        const allChecked = currentFilteredSelectable.every(i => checkedIds.has(i.id));
        selectAllBtn.textContent = allChecked ? `✕ 取消全选 (${allTotal})` : `☑ 全选当前未用 (${allTotal})`;
      }
    }
  }
  function syncVisibleCheckboxes() {
    for (const cb of list.querySelectorAll(".im-sel-cb")) {
      cb.checked = checkedIds.has(cb.dataset.id);
    }
    syncBatchButton();
  }
  if (checkAllBox) {
    checkAllBox.onchange = () => {
      if (checkAllBox.checked) {
        for (const i of currentVisibleSelectable) checkedIds.add(i.id);
      } else {
        for (const i of currentVisibleSelectable) checkedIds.delete(i.id);
      }
      syncVisibleCheckboxes();
    };
  }
  if (selectAllBtn) {
    selectAllBtn.onclick = () => {
      const allChecked = currentFilteredSelectable.length > 0 && currentFilteredSelectable.every(i => checkedIds.has(i.id));
      if (allChecked) {
        for (const i of currentFilteredSelectable) checkedIds.delete(i.id);
      } else {
        for (const i of currentFilteredSelectable) checkedIds.add(i.id);
      }
      syncVisibleCheckboxes();
    };
  }
  function bytes(n) {
    return n>=1073741824 ? (n/1073741824).toFixed(2)+" GiB" : (n/1048576).toFixed(1)+" MiB";
  }
  function showNotice(msg) {
    if (!noticeEl) return;
    noticeEl.textContent = msg || "";
    noticeEl.hidden = !msg;
  }
  function refreshStats() {
    const danglingCount = images.filter(i=>!i.tags.length).length;
    const stats = [images.length,images.filter(i=>i.links.length).length,images.filter(i=>i.update).length,
      bytes(images.reduce((n,i)=>n+i.size,0))];
    library.querySelectorAll(".im-summary strong").forEach((el,i)=>el.textContent=stats[i]);
    if (pruneBtn) {
      pruneBtn.textContent = danglingCount ? `🧹 清理悬空 (${danglingCount})` : "🧹 无悬空镜像";
      pruneBtn.disabled = danglingCount === 0;
    }
  }
  function add(parent,tag,text,cls) {
    const el = document.createElement(tag);
    el.textContent = text;
    if (cls) el.className = cls;
    parent.append(el);
    return el;
  }
  for (const i of images) {
    const ref = i.tags[0] || "无标签";
    const split = ref.lastIndexOf(":");
    i.name = split>ref.lastIndexOf("/") ? ref.slice(0,split) : ref;
    i.tag = split>ref.lastIndexOf("/") ? ref.slice(split+1) : "";
    i.short = i.id.replace(/^sha256:/,"").slice(0,12);
    i.state = i.update ? 1 : i.links.length && i.links.every(c=>c.status==="已是当前版本") ? 2 : 3;
    i.status = ["","有更新","已最新",i.links.length?"待确认":"未检测"][i.state];
    i.repo = i.name.split("/").pop();
    i.display = !i.tags.length ? "无标签镜像" : i.repo.replace(/[-_]+/g," ").replace(/\b[a-z]/g,c=>c.toUpperCase()).replace(/\bUi\b/g,"UI").replace(/\bRc(\d+)/g,"RC$1");
    i.search = [i.display,i.id,...i.tags,...i.digests,...i.links.map(c=>c.name),i.name].join(" ").toLowerCase();
  }
  refreshStats();
  function heading(el,i) {
    const box = add(el,"span","","im-name");
    const mark = add(box,"span",i.name,"im-mark");
    mark.dataset.instance=i.name;
    mark.dataset.owner=i.repo;
    mark.dataset.caption=i.display;
    const sub = add(box,"small",i.short);
    if(i.tag) add(sub,"em",i.tag+(i.tags.length>1?" +"+(i.tags.length-1):""));
    else if(!i.tags.length) add(sub,"span","悬空","im-dangling");
  }
  async function deleteImage(i, btn) {
    const label = i.tags[0] || i.short;
    if (!confirm(`确认删除未使用的本地镜像「${label}」？`)) return;
    btn.disabled = true;
    showNotice(`正在删除镜像 ${label}…`);
    try {
      const body = new URLSearchParams({image: i.id, csrf});
      const res = await fetch("/docker/images/delete", {method: "POST", body});
      const data = await res.json().catch(() => ({}));
      showNotice(data.message || (res.ok ? "镜像已删除" : "删除失败"));
      if (res.ok) {
        images = images.filter(x => x.id !== i.id);
        selected = null;
        refreshStats();
        render();
      } else {
        btn.disabled = false;
      }
    } catch {
      showNotice("请求异常，无法删除镜像");
      btn.disabled = false;
    }
  }
  function details(i) {
    selected=i;
    panel.replaceChildren();
    panel.hidden=!i;
    if(!i)return;
    heading(panel,i);
    const tools=add(panel,"div","","im-actions");
    add(tools,"button","创建容器","primary").onclick=()=>openLaunch(i);
    add(tools,"button","新增标签").onclick=()=>openImageAction(i,true);
    add(tools,"button","导出 TAR").onclick=()=>openImageAction(i,false);
    const copy=add(tools,"button","复制引用");
    copy.onclick=async()=>{
      const val = i.tags[0] || i.short;
      try {await navigator.clipboard.writeText(val);copy.textContent="已复制 ✓";}
      catch {copy.textContent="复制失败";}
      setTimeout(()=>copy.textContent="复制引用",1600);
    };
    if(i.links.length) {
      const targetLink = i.links.find(c=>c.update) || i.links[0];
      const ucBtn = add(tools,"a", i.update ? `⬆ 立即更新 ↗` : "更新中心 ↗", i.update ? "btn primary" : "btn");
      ucBtn.href = "/update-center?q="+encodeURIComponent(targetLink.name)+(i.update ? "&autoselect=1" : "");
      if (i.update && targetLink.candidate) ucBtn.title = `前往更新中心升级至 ${targetLink.candidate}`;
      const locked = add(tools,"button","使用中不可删","im-locked");
      locked.disabled = true;
    } else if (i.archived) {
      add(tools,"button","归档回滚点保留","im-locked").disabled = true;
    } else {
      const del = add(tools,"button","删除镜像","im-danger");
      del.onclick = () => deleteImage(i, del);
    }
    const updLink = i.links.find(c=>c.update);
    const updFact = updLink ? (updLink.candidate ? `${updLink.status} · 候选 ${updLink.candidate}` : updLink.status) : i.status;
    const grid=add(panel,"div","","im-facts");
    for(const [k,v] of [["状态",i.links.length?`使用中 (${i.links.length})`:"未使用"],["更新",updFact],["镜像大小",bytes(i.size)],["创建时间",i.created]]){
      const cell=add(grid,"div","");
      add(cell,"small",k);add(cell,"b",v);
    }
    add(panel,"h3","标签与 ID");
    for(const t of i.tags) add(panel,"code",t);
    add(panel,"code",i.id);
    if(i.digests.length){
      const dig=add(panel,"details","");
      add(dig,"summary","仓库摘要 · "+i.digests.length);
      for(const d of i.digests)add(dig,"code",d);
    }
    add(panel,"h3","关联容器 · "+i.links.length);
    if(!i.links.length)add(panel,"small","暂无容器引用，可直接安全删除或作为基础镜像保留。");
    for(const c of i.links){
      const box=add(panel,"div","","im-link");
      const linked=add(box,"a",c.name+" ↗");linked.dataset.instance=c.name;linked.dataset.owner=c.project||"";linked.href="/workbench/project/"+encodeURIComponent(c.project);
      add(box,"small",(c.state==="running"?"运行中":c.state)+" · "+c.status+(c.candidate?" · 候选 "+c.candidate:""));
      add(box,"small",c.reference+" · "+c.checked);
      const ul = add(box,"a", c.update ? "⬆ 立即更新 ↗" : "查看更新", c.update ? "im-new" : "");
      ul.href="/update-center?q="+encodeURIComponent(c.name)+(c.update ? "&autoselect=1" : "");
    }
  }
  function render() {
    const q=input.value.trim().toLowerCase();
    const rows=images.filter(i=>{
      if (!i.search.includes(q)) return false;
      if (filters[0] && filters[0]!==i.state) return false;
      if (filters[1]===1 && !i.links.length) return false;
      if (filters[1]===2 && i.links.length) return false;
      if (filters[1]===3 && i.tags.length) return false;
      return true;
    });
    if(sort.value==="size")rows.sort((a,b)=>b.size-a.size);
    if(sort.value==="name")rows.sort((a,b)=>a.name.localeCompare(b.name));
    if(sort.value==="created")rows.sort((a,b)=>b.created.localeCompare(a.created));
    const pages=Math.max(1,Math.ceil(rows.length/20));
    page=Math.min(pages,Math.max(1,page));
    const visible=rows.slice(20*(page-1),20*page);
    currentFilteredSelectable = rows.filter(isSelectable);
    currentVisibleSelectable = visible.filter(isSelectable);
    details(visible.includes(selected)?selected:visible[0]);
    list.replaceChildren();
    list.classList.toggle("im-cards",!!filters[2]);
    one(".im-head").hidden=!!filters[2];
    if(!visible.length)add(list,"p","没有匹配的镜像，请调整筛选条件。");
    for(const i of visible) {
      const row=add(list,"button","","im-row");
      row.setAttribute("aria-pressed",String(i===selected));
      heading(row,i);
      add(row,"span",i.status,i.update?"im-new":"");
      add(row,"span",bytes(i.size));
      add(row,"span",i.created.slice(0,10));
      const statusText = i.archived ? "归档回滚点保留" : i.links.length ? `● 使用中 (${i.links.length})` : (isRollbackImage(i) ? "回滚保留" : "未使用");
      const stSpan = add(row,"span",statusText,i.links.length?"im-used":"");
      if (isSelectable(i)) {
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.className = "im-sel-cb";
        cb.dataset.id = i.id;
        cb.checked = checkedIds.has(i.id);
        cb.setAttribute("aria-label", `选择镜像 ${i.tags[0] || i.short}`);
        cb.style.cssText = "margin-right:6px;vertical-align:middle;cursor:pointer;accent-color:var(--dm-accent,#0f766e)";
        cb.onclick = e => {
          e.stopPropagation();
          if (cb.checked) checkedIds.add(i.id);
          else checkedIds.delete(i.id);
          syncBatchButton();
        };
        stSpan.prepend(cb);
      }
      row.onclick=()=>{
        for(const other of list.children)other.setAttribute("aria-pressed",String(other===row));
        details(i);
        panel.scrollTop=0;
        if(matchMedia("(max-width:1100px)").matches)panel.scrollIntoView({block:"start"});
      };
    }
    one("footer small").textContent="共 "+rows.length+" 条";
    one("footer span").textContent=page+" / "+pages;
    one("#im-prev").disabled=page===1;
    one("#im-next").disabled=page===pages;
    syncBatchButton();
    list.scrollTop=0;
  }
  if (batchModal) {
    let batchToken = "", batchMode = "selected", batchBusy = false;
    async function previewBatch(mode) {
      if (batchBusy) return;
      batchBusy = true;
      batchMode = mode;
      batchToken = "";
      batchConfirm.hidden = true;
      batchDetail.textContent = "";
      batchStatus.textContent = "正在扫描并核对可安全删除的未使用镜像…";
      if (keepPreviewBtn) keepPreviewBtn.disabled = true;
      try {
        const body = new URLSearchParams({csrf, action: "preview", mode});
        if (mode === "keep_recent") {
          body.set("keep", keepNSelect ? keepNSelect.value : "2");
          if (keepRepoInput && keepRepoInput.value.trim()) body.set("repo", keepRepoInput.value.trim());
        } else {
          for (const id of checkedIds) body.append("ids", id);
        }
        const res = await fetch("/docker/images/batch-delete", {method: "POST", body, signal: AbortSignal.timeout(45000)});
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          if (data.job && data.job.state === "running") {
            window.dmCleanupMonitor?.update?.(data.job);
            window.dmCleanupMonitor?.ping?.();
            const parts = [`当前进度：${data.job.done || 0} / ${data.job.total || 0} 项`];
            if (data.job.reclaimed > 0 && data.job.reclaimed_label) parts.push(`已释放约 ${data.job.reclaimed_label}`);
            if (data.job.current) parts.push(`正在处理 ${data.job.current}`);
            throw new Error((data.message || "后台清理任务正在进行") + "（" + parts.join(" · ") + "）");
          }
          throw new Error(data.message || "预览失败");
        }
        batchToken = data.token || "";
        batchDetail.textContent =
          `预计清理 ${data.count} 个未使用镜像 · 名义体积约 ${data.estimate}\n` +
          `（自动跳过所有运行/停止容器引用及部署回滚镜像）\n\n` +
          (data.items || []).map(r => `- ${r.name}  (${r.size})`).join("\n");
        batchStatus.textContent = "预览有效期 2 分钟。提交后将在后台持久化执行（面板重启可自动恢复），进度可在右下角查看。";
        batchConfirm.textContent = `确认后台删除 ${data.count} 个镜像`;
        batchConfirm.hidden = false;
      } catch (err) {
        batchStatus.textContent = err.message || "预览失败";
      } finally {
        batchBusy = false;
        if (keepPreviewBtn) keepPreviewBtn.disabled = false;
      }
    }
    const closeBatch = () => { if (!batchBusy) batchModal.close(); };
    if (batchCancel) batchCancel.onclick = closeBatch;
    if (batchClose) batchClose.onclick = closeBatch;
    if (keepPreviewBtn) keepPreviewBtn.onclick = () => previewBatch("keep_recent");
    if (keepNSelect) keepNSelect.onchange = () => { if (batchMode === "keep_recent") previewBatch("keep_recent"); };
    if (keepRecentBtn) {
      keepRecentBtn.onclick = () => {
        if (batchTitle) batchTitle.textContent = "按仓库保留近 N 个版本 · 清理旧镜像";
        if (keepControls) keepControls.hidden = false;
        batchModal.showModal();
        previewBatch("keep_recent");
      };
    }
    if (batchDelBtn) {
      batchDelBtn.onclick = () => {
        if (!checkedIds.size) return;
        if (batchTitle) batchTitle.textContent = `批量删除已勾选镜像 (${checkedIds.size})`;
        if (keepControls) keepControls.hidden = true;
        batchModal.showModal();
        previewBatch("selected");
      };
    }
    if (batchConfirm) {
      batchConfirm.onclick = async () => {
        if (batchBusy || !batchToken) return;
        batchBusy = true;
        batchConfirm.disabled = true;
        batchStatus.textContent = "正在提交后台清理任务…";
        try {
          const body = new URLSearchParams({csrf, action: "apply", token: batchToken});
          const res = await fetch("/docker/images/batch-delete", {method: "POST", body, signal: AbortSignal.timeout(30000)});
          const data = await res.json().catch(() => ({}));
          if (!res.ok) throw new Error(data.message || "启动后台删除失败");
          checkedIds.clear();
          syncBatchButton();
          batchToken = "";
          batchModal.close();
          showNotice(`后台批量删除中：已清理 0 / ${data.total || 0} 项，完成后将自动刷新列表…`);
          window.dmToast?.(`已启动后台批量删除（${data.total || 0} 项）`, "success");
          window.dmCleanupMonitor?.update?.(data);
          window.dmCleanupMonitor?.ping?.();
          window.dmCleanupMonitor?.poll?.();
        } catch (err) {
          batchStatus.textContent = err.message || "提交失败";
        } finally {
          batchBusy = false;
          batchConfirm.disabled = false;
        }
      };
    }
  }
  if (pruneBtn) {
    pruneBtn.onclick = async () => {
      if (!confirm("确认一键清理所有无标签（悬空）且未被引用的本地镜像？")) return;
      pruneBtn.disabled = true;
      showNotice("正在清理悬空镜像…");
      try {
        const res = await fetch("/docker/images/prune-dangling", {method: "POST", body: new URLSearchParams({csrf})});
        const data = await res.json().catch(() => ({}));
        showNotice(data.message || (res.ok ? "清理完成" : "清理失败"));
        if (res.ok) setTimeout(() => location.reload(), 650);
        else refreshStats();
      } catch {
        showNotice("网络异常，清理失败");
        refreshStats();
      }
    };
  }
  if (aiBtn) {
    aiBtn.onclick = () => {
      const unused = images.filter(i=>!i.links.length).sort((a,b)=>b.size-a.size);
      const dangling = images.filter(i=>!i.tags.length);
      const topUnused = unused.slice(0, 10).map(i=>`- ${i.tags[0] || "<none> (" + i.short + ")"} | ${bytes(i.size)} | 创建: ${i.created.slice(0,10)}`);
      const prompt = [
        `请帮我体检本机 Docker 镜像占用情况并给出清理与版本治理建议：`,
        `- 镜像总数：${images.length}（使用中 ${images.length - unused.length}，未使用 ${unused.length}，悬空无标签 ${dangling.length}）`,
        `- 大小合计：${bytes(images.reduce((n,i)=>n+i.size,0))}`,
        ``,
        `占用最大的未使用镜像（前 ${topUnused.length} 项）：`,
        ...(topUnused.length ? topUnused : ["- 当前无未使用镜像"])
      ].join("\n");
      try { sessionStorage.setItem("dm-ai-prefill", prompt); } catch {}
      location.href = "/ai";
    };
  }
  input.oninput=sort.onchange=()=>{page=1;render()};
  library.querySelectorAll(".im-group").forEach((group,index)=>{
    [...group.children].forEach((btn,n)=>{
      btn.setAttribute("aria-pressed", String(filters[index] === n));
      btn.onclick=()=>{
        for(const child of group.children)child.setAttribute("aria-pressed",String(child===btn));
        filters[index]=n;
        if(index!==2)page=1;
        render();
      };
    });
  });
  one("#im-prev").onclick=()=>{page--;render()};
  one("#im-next").onclick=()=>{page++;render()};
  render();
  try {
    const doneBanner = sessionStorage.getItem("dm-images-done-banner");
    if (doneBanner) {
      sessionStorage.removeItem("dm-images-done-banner");
      showNotice(doneBanner);
    }
  } catch {}
}

const pullDialog = document.getElementById("pull-window");
if (pullDialog) {
  const form = document.getElementById("pull-form");
  const submit = form.querySelector("button");
  const open = document.getElementById("pull-open");
  const status = document.getElementById("pull-state");
  const layers = document.getElementById("pull-layers");
  const refresh = document.getElementById("pull-refresh");
  let timer, pending = false;
  function lock(value) {
    submit.disabled = form.elements.repo.disabled = form.elements.tag.disabled = value;
  }
  async function sync(body) {
    if (pending) return;
    clearTimeout(timer);
    pending = true;
    lock(true);
    if (body) {
      layers.replaceChildren();
      refresh.hidden = true;
      status.textContent = "正在提交…";
    }
    try {
      const res = await fetch("/docker/images/pull",{
        method:body?"POST":"GET",body,cache:"no-store",signal:AbortSignal.timeout(10000)
      });
      if (![200,202,400,409].includes(res.status)) throw Error();
      const job = await res.json();
      const running = job.state==="running";
      const waiting = running || job.retry>0;
      if (job.ref && (waiting || !form.elements.repo.value)) {
        const pos = job.ref.lastIndexOf(":");
        form.elements.repo.value = job.ref.slice(0,pos);
        form.elements.tag.value = job.ref.slice(pos+1);
      }
      status.dataset.state = job.state;
      status.textContent = [job.ref,job.message,job.retry ? job.retry+" 秒后可重试":""].filter(Boolean).join(" · ");
      open.textContent = running ? "查看拉取进度" : "＋ 拉取镜像";
      submit.textContent = running ? "拉取中…" : job.state==="error" ? "重试拉取" : "开始拉取";
      refresh.hidden = job.state!=="done";
      const fragment = document.createDocumentFragment();
      for (const [id,layer] of Object.entries(job.layers||{})) {
        const line = document.createElement("div");
        const percent = layer.total>0 ? Math.min(100,Math.round(layer.current*100/layer.total)) : null;
        line.textContent = id+" · "+layer.label+(percent===null?"":" "+percent+"%");
        const bar = document.createElement("progress");
        bar.max=100;
        if (percent!==null) bar.value=percent;
        else if (["完成","已存在","下载完成"].includes(layer.label)) bar.value=100;
        line.append(bar);
        fragment.append(line);
      }
      layers.replaceChildren(fragment);
      lock(waiting);
      if (running) {
        window.dmCleanupMonitor?.ping?.();
        window.dmCleanupMonitor?.poll?.();
      }
      if (waiting) timer=setTimeout(()=>sync(),1000);
    } catch {
      status.dataset.state="error";
      status.textContent="无法读取任务状态，请重新打开窗口确认进度，或刷新页面重新登录。";
      lock(false);
      submit.textContent="重新查询";
      submit.onclick=e=>{e.preventDefault();submit.onclick=null;sync()};
    } finally { pending=false; }
  }
  open.onclick=()=>{pullDialog.showModal();submit.onclick=null;sync()};
  document.getElementById("pull-close").onclick=()=>pullDialog.close();
  refresh.onclick=()=>location.reload();
  form.onsubmit=e=>{e.preventDefault();if(!submit.disabled)sync(new FormData(form))};
}

function openImageAction(image, tagging) {
  const dialog = document.getElementById("image-action");
  const form = document.getElementById("action-form");
  const note = document.getElementById("action-note");
  const submit = document.getElementById("action-submit");
  const close = document.getElementById("action-close");
  const fields = form.elements;
  const title = tagging ? "新增标签" : "导出 TAR";
  form.reset();
  for (const [id,enabled] of [["tag-fields",tagging],["export-fields",!tagging]]) {
    const group=document.getElementById(id);
    group.hidden=group.disabled=!enabled;
  }
  document.getElementById("action-title").textContent=title;
  document.getElementById("action-source").textContent=image.name+" · "+image.short;
  fields.image.value=image.id;
  fields.repo.value=image.tags.length ? image.name : "";
  fields.ref.replaceChildren(...(image.tags.length ? image.tags : [image.id]).map(ref=>new Option(ref,ref)));
  note.textContent="";
  submit.disabled=close.disabled=false;
  submit.textContent=title;
  close.onclick=()=>dialog.close();
  dialog.oncancel=e=>{if(close.disabled)e.preventDefault()};
  form.onsubmit=e=>{
    if (!tagging) {
      note.textContent="已请求导出，请在浏览器下载列表中确认进度和结果。";
      return;
    }
    e.preventDefault();
    if (submit.disabled) return;
    const data=new FormData(form);
    submit.disabled=close.disabled=true;
    document.getElementById("tag-fields").disabled=true;
    submit.textContent="正在检查标签…";
    note.textContent="";
    fetch("/docker/images/tag",{method:"POST",body:data,signal:AbortSignal.timeout(30000)})
      .then(async res=>{
        const result=await res.json();
        note.textContent=result.message;
        if(res.ok) {
          submit.textContent="刷新镜像列表";
          form.onsubmit=event=>{event.preventDefault();location.reload()};
        } else {
          document.getElementById("tag-fields").disabled=false;
          submit.textContent="重新提交";
        }
      }).catch(()=>{
        note.textContent="未能确认操作结果，请先刷新列表核对标签。";
        document.getElementById("tag-fields").disabled=false;
        submit.textContent="重试";
      }).finally(()=>{submit.disabled=close.disabled=false});
  };
  dialog.showModal();
}



{
  for (const board of document.querySelectorAll("#protection-board, #volume-board, #network-board")) {

    const input = board.querySelector("input");
    const buttons = board.querySelectorAll("[data-scope]");
    const clearBtn = board.querySelector(".board-clear");
    function render() {
      const scope = board.querySelector('[aria-pressed="true"]').dataset.scope;
      let total = 0;
      for (const row of board.querySelectorAll("[data-groups]")) {
        row.hidden = !row.dataset.groups.split(" ").includes(scope) ||
          !row.dataset.name.toLowerCase().includes(input.value.trim().toLowerCase());
        if (!row.hidden) total++;
      }
      board.querySelector("#protect-count").textContent = total + " " + (board.dataset.unit || "个项目");
      board.querySelector("#protect-empty").hidden = !!total;
      if (clearBtn) clearBtn.hidden = !(scope !== "all" || input.value.trim());
    }
    for (const button of buttons) button.onclick = () => {
      buttons.forEach(b => b.setAttribute("aria-pressed", String(b === button)));
      render();
    };
    input.oninput = render;
    if (clearBtn) clearBtn.onclick = () => {
      input.value = "";
      buttons.forEach(b => b.setAttribute("aria-pressed", String(b.dataset.scope === "all")));
      render();
      input.focus();
    };
  }
}

// === Rounds 49 & 51: Volume Create/Inspect ===
(() => {
  const volBoard = document.getElementById("volume-board");
  if (volBoard) {
    const createModal = document.getElementById("vol-create-modal");
    const createForm = document.getElementById("vol-create-form");
    const createStatus = document.getElementById("vol-create-status");
    const openBtn = document.getElementById("vol-create-open");
    const submitBtn = document.getElementById("vol-create-submit");
    if (openBtn && createModal && createForm && submitBtn) {
      openBtn.onclick = () => {
        createForm.querySelector('input[name="name"]').value = "";
        createForm.querySelector('input[name="driver"]').value = "local";
        createStatus.textContent = "";
        createModal.showModal();
      };
      document.getElementById("vol-create-cancel").onclick = () => createModal.close();
      submitBtn.onclick = async () => {
        const name = createForm.querySelector('input[name="name"]').value.trim();
        const driver = createForm.querySelector('input[name="driver"]').value.trim() || "local";
        const csrf = createForm.querySelector('input[name="csrf"]').value;
        createStatus.textContent = "正在创建数据卷…";
        try {
          const r = await fetch("/docker/volumes/create", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest" },
            body: JSON.stringify({ csrf, name, driver }),
          });
          const d = await r.json();
          if (!r.ok) throw new Error(d.message || "创建失败");
          createStatus.textContent = d.message;
          window.dmToast?.(d.message, "success");
          setTimeout(() => location.reload(), 700);
        } catch (err) { createStatus.textContent = err.message || "创建失败"; }
      };
    }
    const inspModal = document.getElementById("vol-inspect-modal");
    const inspBody = document.getElementById("vol-inspect-body");
    if (inspModal && inspBody) {
      document.getElementById("vol-inspect-close").onclick = () => inspModal.close();
      for (const btn of volBoard.querySelectorAll(".vol-inspect")) {
        btn.onclick = async () => {
          document.getElementById("vol-inspect-title").textContent = "数据卷 · " + btn.dataset.vol;
          inspBody.textContent = "正在读取挂载点与引用信息…";
          inspModal.showModal();
          try {
            const r = await fetch("/docker/volumes/" + encodeURIComponent(btn.dataset.vol) + "/inspect", { cache: "no-store" });
            const d = await r.json();
            if (!r.ok) throw new Error(d.message || "读取失败");
            inspBody.replaceChildren();
            const add = (k, v) => {
              const row = document.createElement("div");
              row.className = "fleet-diff-row";
              const b = document.createElement("b"); b.textContent = k;
              const s = document.createElement("code"); s.textContent = v;
              row.append(b, s);
              inspBody.append(row);
            };
            add("驱动", d.driver);
            add("宿主机路径", d.mountpoint);
            add("创建时间", d.created);
            add("关联容器", d.refs?.length ? d.refs.map(x => `${x.container} (${x.destination})`).join("、") : "无");
          } catch (err) { inspBody.textContent = err.message || "读取失败"; }
        };
      }
    }

    // Volume delete, batch select/delete, and one-click prune unused
    const volCsrf = volBoard.dataset.csrf || document.querySelector('input[name="csrf"]')?.value || "";
    const volNotice = document.getElementById("vol-notice");
    const showVolNotice = (msg, tone = "ok") => {
      if (!volNotice) return;
      volNotice.textContent = msg;
      volNotice.dataset.tone = tone;
      volNotice.hidden = !msg;
    };
    try {
      const doneBanner = sessionStorage.getItem("dm-vol-done-banner");
      if (doneBanner) {
        sessionStorage.removeItem("dm-vol-done-banner");
        showVolNotice(doneBanner, "ok");
      }
    } catch {}

    const volSelectAll = document.getElementById("vol-select-all");
    const volBatchBtn = document.getElementById("vol-batch-delete");
    const volSelInfo = document.getElementById("vol-selected-info");
    const visibleUnusedChecks = () =>
      [...volBoard.querySelectorAll(".volume-list article")]
        .filter(a => !a.hidden)
        .map(a => a.querySelector(".vol-check"))
        .filter(cb => cb && !cb.disabled);

    const syncVolSelection = () => {
      const checks = visibleUnusedChecks();
      const chosen = checks.filter(cb => cb.checked);
      if (volSelInfo) volSelInfo.textContent = `已选 ${chosen.length} 个`;
      if (volBatchBtn) {
        volBatchBtn.disabled = chosen.length === 0;
        volBatchBtn.textContent = `删除已选 (${chosen.length})`;
      }
      if (volSelectAll) {
        volSelectAll.disabled = checks.length === 0;
        volSelectAll.checked = checks.length > 0 && chosen.length === checks.length;
        volSelectAll.indeterminate = chosen.length > 0 && chosen.length < checks.length;
      }
    };

    volBoard.addEventListener("change", e => {
      if (e.target.classList?.contains("vol-check")) syncVolSelection();
    });
    if (volSelectAll) {
      volSelectAll.onchange = () => {
        for (const cb of visibleUnusedChecks()) cb.checked = volSelectAll.checked;
        syncVolSelection();
      };
    }
    // Resync select-all whenever scope filter or search changes
    volBoard.querySelectorAll("[data-scope], .board-clear").forEach(b => b.addEventListener("click", () => setTimeout(syncVolSelection, 0)));
    volBoard.querySelector('input[type="search"]')?.addEventListener("input", () => setTimeout(syncVolSelection, 0));
    syncVolSelection();

    const deleteVolumes = async names => {
      const fd = new URLSearchParams();
      fd.set("csrf", volCsrf);
      for (const n of names) fd.append("name", n);
      const r = await fetch("/docker/volumes/delete", {
        method: "POST",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body: fd,
      });
      const d = await r.json().catch(() => null);
      if (!r.ok || !d) throw new Error(d?.message || "删除数据卷失败");
      return d;
    };

    for (const delBtn of volBoard.querySelectorAll(".vol-del")) {
      delBtn.onclick = async () => {
        const name = delBtn.dataset.vol;
        if (!name) return;
        if (!confirm(`确认删除未使用的数据卷？\n\n${name}\n\n删除后数据无法恢复。`)) return;
        delBtn.disabled = true;
        delBtn.textContent = "删除中…";
        try {
          const d = await deleteVolumes([name]);
          window.dmToast?.(d.message, d.ok ? "success" : "warning");
          try { sessionStorage.setItem("dm-vol-done-banner", d.message); } catch {}
          setTimeout(() => location.reload(), 550);
        } catch (err) {
          showVolNotice(err.message || "删除失败", "error");
          window.dmToast?.(err.message || "删除失败", "error");
          delBtn.disabled = false;
          delBtn.textContent = "删除";
        }
      };
    }

    if (volBatchBtn) {
      volBatchBtn.onclick = async () => {
        const chosen = visibleUnusedChecks().filter(cb => cb.checked).map(cb => cb.value);
        if (!chosen.length) return;
        const preview = chosen.slice(0, 6).join("\n") + (chosen.length > 6 ? `\n…等共 ${chosen.length} 个数据卷` : "");
        if (!confirm(`确认批量删除以下 ${chosen.length} 个未使用数据卷？\n\n${preview}\n\n删除后数据无法恢复。`)) return;
        volBatchBtn.disabled = true;
        volBatchBtn.textContent = "正在删除…";
        try {
          const d = await deleteVolumes(chosen);
          window.dmToast?.(d.message, d.ok ? "success" : "warning");
          try { sessionStorage.setItem("dm-vol-done-banner", d.message); } catch {}
          setTimeout(() => location.reload(), 650);
        } catch (err) {
          showVolNotice(err.message || "批量删除失败", "error");
          window.dmToast?.(err.message || "批量删除失败", "error");
          syncVolSelection();
        }
      };
    }

    const pruneOpen = document.getElementById("vol-prune-open");
    const pruneModal = document.getElementById("vol-prune-modal");
    const pruneSummary = document.getElementById("vol-prune-summary");
    const pruneAnonOnly = document.getElementById("vol-prune-anon-only");
    const pruneList = document.getElementById("vol-prune-list");
    const pruneStatus = document.getElementById("vol-prune-status");
    const pruneConfirm = document.getElementById("vol-prune-confirm");
    if (pruneOpen && pruneModal && pruneConfirm) {
      let lastPreview = null;
      const renderPrunePreview = () => {
        if (!lastPreview) return;
        const anonOnly = Boolean(pruneAnonOnly?.checked);
        const items = (lastPreview.targets || []).filter(t => !anonOnly || t.anonymous);
        pruneSummary.textContent = `未引用数据卷共 ${lastPreview.total_unused || 0} 个（匿名哈希卷 ${lastPreview.anonymous_count || 0} 个，具名卷 ${lastPreview.named_count || 0} 个）；本次将清理 ${items.length} 个。`;
        pruneList.replaceChildren();
        if (!items.length) {
          pruneList.textContent = "当前筛选条件下没有需要清理的数据卷。";
        } else {
          for (const it of items) {
            const row = document.createElement("div");
            row.className = "vol-prune-item";
            const nm = document.createElement("span");
            nm.textContent = it.name;
            const tag = document.createElement("span");
            tag.className = "vol-pill";
            tag.textContent = it.anonymous ? "匿名哈希卷" : "具名卷";
            row.append(nm, tag);
            pruneList.append(row);
          }
        }
        pruneConfirm.disabled = items.length === 0;
        pruneConfirm.textContent = items.length ? `确认清理 (${items.length} 个)` : "无可清理卷";
      };

      const loadPrunePreview = async () => {
        pruneSummary.textContent = "正在扫描未使用的数据卷…";
        pruneList.textContent = "";
        pruneStatus.textContent = "";
        pruneConfirm.disabled = true;
        const fd = new URLSearchParams({ csrf: volCsrf, dry_run: "1", anonymous_only: "0" });
        const r = await fetch("/docker/volumes/prune-unused", {
          method: "POST",
          headers: { "X-Requested-With": "XMLHttpRequest" },
          body: fd,
        });
        const d = await r.json().catch(() => null);
        if (!r.ok || !d) throw new Error(d?.message || "扫描失败");
        lastPreview = d;
        if (pruneAnonOnly) pruneAnonOnly.checked = d.anonymous_count > 0 && d.named_count > 0;
        renderPrunePreview();
      };

      pruneOpen.onclick = async () => {
        pruneModal.showModal();
        try {
          await loadPrunePreview();
        } catch (err) {
          pruneSummary.textContent = err.message || "扫描失败";
        }
      };
      if (pruneAnonOnly) pruneAnonOnly.onchange = renderPrunePreview;
      document.getElementById("vol-prune-cancel").onclick = () => pruneModal.close();
      pruneConfirm.onclick = async () => {
        pruneConfirm.disabled = true;
        pruneStatus.textContent = "正在清理未引用的数据卷…";
        try {
          const fd = new URLSearchParams({
            csrf: volCsrf,
            dry_run: "0",
            anonymous_only: pruneAnonOnly?.checked ? "1" : "0",
          });
          const r = await fetch("/docker/volumes/prune-unused", {
            method: "POST",
            headers: { "X-Requested-With": "XMLHttpRequest" },
            body: fd,
          });
          const d = await r.json().catch(() => null);
          if (!r.ok || !d) throw new Error(d?.message || "清理失败");
          pruneStatus.textContent = d.message;
          window.dmToast?.(d.message, d.ok ? "success" : "warning");
          try { sessionStorage.setItem("dm-vol-done-banner", d.message); } catch {}
          setTimeout(() => location.reload(), 700);
        } catch (err) {
          pruneStatus.textContent = err.message || "清理失败";
          pruneConfirm.disabled = false;
        }
      };
    }
  }
})();
