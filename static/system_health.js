(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const grid = $("health-grid"), modal = $("repair-dialog"), message = $("health-message");
  const clock = stamp => stamp ? new Date(stamp * 1000).toLocaleString("zh-CN", {hour12:false}) : "暂无记录";
  const size = n => n >= 2**30 ? (n / 2**30).toFixed(1) + " GiB" : (n / 2**20).toFixed(1) + " MiB";
  const labels = {containers:"容器运行", adoptions:"接管记录", images:"镜像检测", schedule:"定时任务",
                  storage:"备份与空间", delivery:"通知投递", nodes:"多主机节点"};
  const reasons = {auth_failed:"仓库认证失败", timeout:"查询超时", rate_limited:"仓库限流", not_found:"镜像或标签不存在",
                   dns_error:"域名解析失败", tls_error:"证书校验失败", arch_mismatch:"架构不匹配"};
  const operationNames = {details:"查看配置差异",bind:"仅重新绑定",remote:"重新绑定并确认在线来源",local:"重新绑定并设为仅本地",release:"解除接管"};
  const states = {latest:"最新",update:"有更新",build:"本地构建",local:"仅本地管理",
                  paused:"暂停检测",uncertain:"来源待确认",failed:"检测失败"};
  const modes = {auto:"自动识别",remote:"远程仓库",local:"仅本地",paused:"暂停"};
  let repair = [], operation = "", busy = false;

  function node(parent, tag, cls, text) {
    const el = document.createElement(tag);
    el.className = cls;
    if (text != null) el.textContent = text;
    parent.appendChild(el);
    return el;
  }
  function notice(text, error=false) {
    message.hidden = !text;
    message.textContent = text;
    message.toggleAttribute("data-error", error);
  }
  function action(parent, title, urlOrFn) {
    if (typeof urlOrFn === "string") node(parent,"a","hc-btn",title).href = urlOrFn;
    else {
      const b = node(parent,"button","hc-btn",title);
      b.type = "button";
      b.onclick = urlOrFn;
      return b;
    }
  }
  function row(parent, name, detail) {
    const block = node(parent, "div", "hc-row");
    const info = node(block,"div","");
    node(info,"b","",name);
    node(info,"div","hc-detail",detail);
    return block;
  }
  function card(key, attention, value, description, tag) {
    const el = node(grid, "section", "hc-card" + (attention?" hc-attention":""));
    const head = node(el,"div","hc-head");
    node(head,"h2","",labels[key]);
    node(head,"span","hc-tag",tag || (attention?"需处理":"正常"));
    node(el,"div","hc-value",value);
    node(el,"div","hc-detail",description);
    const body = node(el,"div",""), buttons = node(el,"div","hc-buttons");
    return {el,body,buttons};
  }
  function filter() {
    for (const c of grid.children) c.hidden = $("issues-only").checked && !c.classList.contains("hc-attention");
  }
  function repairActions(parent, item, includeDetails) {
    if (includeDetails) action(parent, operationNames.details, ()=>review([item],"details"));
    for (const op of ["bind","remote","local","release"]) {
      if (op==="remote" && !item.online) continue;
      const btn = action(parent, operationNames[op], ()=>review([item],op));
      const release = op==="release";
      btn.disabled = release ? !item.can_release : !item.token || item.mode==="blocked";
      if (release) btn.classList.add("hc-release");
      if (btn.disabled) btn.title = item.reason || "当前记录无法执行此操作";
    }
  }
  function renderDiff(parent, item) {
    const table = node(parent,"table","hc-diff");
    const head = node(node(table,"thead",""),"tr","");
    for (const label of ["配置项","原接管记录","当前容器"]) {
      node(head,"th","",label).scope="col";
    }
    const body = node(table,"tbody","");
    for (const d of item.diff || []) {
      const line = node(body,"tr",!d.known?"hc-unknown":d.changed?"hc-changed":"");
      const label = node(line,"th","",d.label);
      label.scope="row";
      if (!d.known || d.changed) node(label,"small","",!d.known?"待核对":"已变化");
      node(line,"td","",d.before ?? "无记录");
      node(line,"td","",d.after ?? "无匹配");
    }
  }
  function review(items, op="bind") {
    repair = items;
    operation = op;
    const single = items.length === 1, first = items[0], preview = op==="details", release = op==="release";
    const typed = !preview && (release || op==="remote" || first.mode==="confirm");
    $("repair-title").textContent = single ? operationNames[op]+" · "+first.name : "重新绑定 "+items.length+" 个容器";
    $("repair-info").textContent = single ? first.reason : "仅包含已核实项，展开名称可逐项查看差异。";
    $("repair-diff").replaceChildren();
    for (const item of items) {
      const target = single ? $("repair-diff") : node($("repair-diff"),"details","hc-batch-detail");
      if (!single) node(target,"summary","",item.name);
      renderDiff(target, item);
    }
    const effects = {
      details:"请核对变化项。旧记录中的未知字段无法用于判断配置是否一致。",
      bind:"更新接管记录。后续镜像检查和自动更新将遵循检测设置与更新策略。",
      remote:"将以当前运行镜像 "+first.new_ref+" 为准，更新接管记录和检测仓库，恢复远程检测。原有自动更新策略仍然适用。",
      local:"更新接管记录，并停止该容器的远程版本检测和自动更新。可在更新中心修改。",
      release:"将取消 LyDeck 对旧记录的接管，清除关联授权和旧缓存。以后如需管理，须重新接管。"
    };
    $("repair-effect").textContent = effects[op] + (preview ? "" :
      (items.some(i=>i.has_rollback) ? " 旧回滚点将归档，不能直接恢复。" : "") +
      " 本次操作不会重启或删除容器。");
    $("repair-choices").replaceChildren();
    $("repair-choices").hidden = !preview;
    if (preview) repairActions($("repair-choices"),first,false);
    $("cancel-repair").textContent = preview?"关闭":"取消";
    $("confirm-label").hidden = !typed;
    $("confirm-name").textContent = first.name;
    $("confirm-text").value = "";
    $("confirm-repair").textContent = release?"确认解除接管":op==="remote"?"确认在线来源并绑定":op==="local"?"确认绑定并设为仅本地":"确认重新绑定";
    $("confirm-repair").classList.toggle("hc-danger",release);
    $("confirm-repair").hidden = preview;
    $("confirm-repair").disabled = typed || preview;
    if (!modal.open) modal.showModal();
    modal.scrollTop=0;
  }
  async function validateArchive(item, btn, panel) {
    btn.disabled = true;
    panel.replaceChildren();
    panel.textContent = "正在校验本机镜像和备份…";
    try {
      const body = new URLSearchParams({csrf:document.body.dataset.csrf,id:item.id});
      const data = await request("/health/adoptions/archive/check",{method:"POST",body});
      panel.replaceChildren();
      node(panel,"b",data.ok?"":"hc-warning",data.message || (data.ok?"校验通过":"校验未通过"));
      node(panel,"div","hc-detail","镜像"+(data.image_ok?"存在":"缺失或不可用")+" · "+
        (data.backup_count ? "备份 "+data.backup_count+" 份"+(data.backup_ok?"可用":"，需核对") : "未记录备份"));
      for (const b of data.backups || []) {
        node(panel,"div",b.ok?"hc-detail":"hc-warning",b.key+" · "+(b.reason || (b.ok?"通过":"不可用")));
      }
    } catch (e) { panel.textContent = e.message; }
    finally { btn.disabled = false; }
  }
  async function archives() {
    const list = $("archive-items"), status = $("archive-status");
    list.replaceChildren();
    status.textContent = "正在读取归档…";
    $("archive-dialog").showModal();
    $("show-archives").disabled = true;
    try {
      const {items} = await request("/health/adoptions/archive");
      status.textContent = items.length ? "显示 "+items.length+" 条归档" : "暂无旧回滚点归档";
      for (const item of items) {
        const block = node(list,"div","hc-archive");
        const line = row(block,item.name+" · "+item.action,clock(item.stamp)+" · 原容器 "+item.old_id.slice(0,12));
        node(block,"div","hc-detail","原镜像 "+item.ref+" · 备份 "+item.backup_count+" 份");
        node(block,"div","hc-detail","回滚镜像 "+(item.pin || item.previous || "无记录")+
          (item.pinned_id ? " · "+item.pinned_id : ""));
        const panel = node(block,"div","hc-result");
        panel.setAttribute("role","status");
        const btn = action(line,"校验镜像与备份",()=>validateArchive(item,btn,panel));
      }
    } catch (e) { status.textContent = e.message; }
    finally { $("show-archives").disabled = false; }
  }
  function renderImages(i) {
    const items = i.statuses || i.errors.map(e=>({name:e.name,state:"failed"})), groups = {};
    for (const item of items) (groups[item.state] ??= []).push(item);
    const unsure = groups.uncertain?.length || 0;
    const c = card("images", i.errors.length || i.orphans || unsure,
      i.errors.length+" 项异常 · "+unsure+" 项待确认 · "+i.updates+" 项可更新",
      "待检测 "+i.pending+" · 失效缓存 "+i.orphans+" · 点击下方状态查看容器和检测方式");
    const buttons = node(c.body,"div","hc-states");
    const detail = node(c.body,"div","hc-status-list");
    const errors = new Map(i.errors.map(e=>[e.name,e]));
    let selected = "";
    function select(state) {
      selected = selected===state ? "" : state;
      for (const btn of buttons.children) btn.setAttribute("aria-pressed",String(btn.dataset.state===selected));
      detail.replaceChildren();
      if (!selected) return;
      if (selected==="uncertain") node(detail,"p","hc-warning","无法确认镜像来源，请在更新中心指定远程仓库或仅本地管理。");
      for (const s of groups[selected]) {
        const line = row(detail,s.name+" · "+(modes[s.mode] || "自动识别"),s.ref);
        const e = errors.get(s.name);
        if (s.reason && !e) node(line.firstChild,"div","hc-detail",s.reason);
        if (e) node(line.firstChild,"div","hc-warning",(reasons[e.code]||"检查失败")+" · 最近成功 "+clock(e.good)+
            (e.retry ? " · 计划重试 "+clock(e.retry) : " · 最近检查 "+clock(e.stamp)));
        action(line,selected==="uncertain"?"确认来源":"更新中心","/update-center?q="+encodeURIComponent(s.name));
      }
    }
    for (const [key,label] of Object.entries(states)) {
      const count = groups[key]?.length || 0;
      const btn = action(buttons,label+" "+count,()=>select(key));
      btn.dataset.state = key;
      btn.setAttribute("aria-pressed","false");
      btn.disabled = !count;
    }
    if (unsure) select("uncertain");
    else if (groups.failed?.length) select("failed");
    action(c.buttons,"检测设置","/update-center");
    if (i.orphans) action(c.buttons,"清理失效缓存",()=>{
      if (confirm("仅清理已不存在的容器检测缓存。继续吗？")) change("/health/cache/cleanup",new URLSearchParams());
    });
  }
  function render(r) {
    grid.replaceChildren();
    for (const key of new Set(r.errors)) {
      card(key,true,"暂时无法读取",["containers","adoptions","images"].includes(key) ?
        "请检查 Docker 连接或运行日志，再重新体检。" : "请检查本机配置和运行日志。","未完成");
    }
    if (r.containers) {
      const {total,running,problems} = r.containers;
      const c = card("containers",problems.length,running+" / "+total+" 运行中",
        problems.length ? "异常容器 · "+problems.join("、") : "未发现健康检查失败、异常退出或正在重启的容器。");
      action(c.buttons,"容器实例","/docker/containers");
    }
    if (r.adoptions) {
      const count = r.adoptions.length, safe = r.adoptions.filter(i=>i.mode==="safe").slice(0,100);
      const c = card("adoptions", count,count?count+" 条记录需核对":"接管记录一致",
        count?"仅配置和归属均已核实的记录可批量修复。":"未发现失效的容器标识。");
      if (count) c.el.classList.add("hc-wide");
      if (r.identity) {
        const enabled=r.identity.enabled;
        action(c.buttons, enabled?"关闭自动恢复":"开启自动恢复",()=>{
          if (!enabled && !confirm("每 30 分钟检查一次。仅自动重绑身份、镜像和配置完全匹配且没有旧回滚点的运行中容器。确认开启？")) return;
          change("/health/adoptions/automatic",new URLSearchParams({enabled:enabled?"0":"1"}));
        });
        node(c.body,"p","hc-note","低风险自动恢复"+(enabled?"已开启，每 30 分钟检查一次":"已关闭")+"。更换仓库须单独确认。");
        if (r.identity.history.length) {
          const log=node(c.body,"details","hc-batch-detail");
          node(log,"summary","","身份记录 · 最近 "+r.identity.history.length+" 条");
          for (const h of r.identity.history) {
            const entry=node(log,"details","hc-batch-detail");
            node(entry,"summary","",clock(h.stamp)+" · "+h.name+" · "+h.cid.slice(0,12)+" · "+h.ref);
            for (const [key,value] of Object.entries(h.details)) row(entry,key,value);
          }
        }
      }
      for (const item of r.adoptions) {
        const line = row(c.body,item.name+" · "+item.drift+" · "+item.risk+"风险",item.reason+" · "+item.old_id.slice(0,12)+" → "+(item.new_id.slice(0,12)||"无匹配"));
        const buttons = node(line,"div","hc-actions hc-repair-actions");
        repairActions(buttons, item, true);
      }
      if (safe.length>1) action(c.buttons,"批量修复已核实项（"+safe.length+"）",()=>review(safe));
      action(c.buttons,"更新中心","/update-center");
    }
    if (r.images) renderImages(r.images);
    if (r.schedule) {
      const s=r.schedule, last=s.latest;
      const c=card("schedule",s.failed.length || last.failures || (s.enabled && !s.upcoming),
        s.active?"正在检查":s.enabled?"自动更新已开启":"自动更新已关闭",
        (s.enabled ? "下次计划 "+(s.upcoming?.replace("T"," ")||"无法计算")+" · 独立接管"+(s.adopted?"已开启":"已关闭") : "常规镜像检查仍会运行")+
        " · 自动化任务 "+s.tasks+" 项");
      row(c.body,"最近一次镜像检查",last.stamp?clock(last.stamp)+" · "+last.result:"等待首次执行");
      if (s.failed.length) row(c.body,"失败的自动化任务",s.failed.join("、"));
      action(c.buttons,"执行历史","/runtime-logs?source=schedule");
      action(c.buttons,"自动化运维","/automation");
    }
    if (r.storage) {
      const s=r.storage, used=Math.round(100*(s.total-s.free)/Math.max(s.total,1));
      const c=card("storage",used>=90 || s.failed.length || s.overdue.length,
        size(s.free)+" 可用 · 已用 "+used+"%","面板数据盘 "+size(s.total)+" · 备份目录 "+(s.exact?"":"至少 ")+size(s.size));
      const bar=node(c.body,"progress","");bar.max=100;bar.value=used;bar.setAttribute("aria-label","磁盘使用率");
      row(c.body,"项目备份 "+s.count+" 份","最近备份 "+clock(s.latest));
      if (s.failed.length) row(c.body,"备份失败",s.failed.join("、"));
      if (s.overdue.length) row(c.body,"计划已超时一小时",s.overdue.join("、"));
      action(c.buttons,"备份与保护","/docker/protection");
      action(c.buttons,"空间清理","/docker/cleanup");
    }
    if (r.delivery) {
      const sum = key=>r.delivery.reduce((n,d)=>n+d[key],0);
      const c=card("delivery",sum("failed"), "已受理 "+sum("sent")+" 次 · "+sum("failed")+" 次失败",
        "过去 24 小时，最多统计最近 100 条。策略跳过 "+sum("skipped")+" 次。",r.delivery.length?null:"暂无记录");
      for (const d of r.delivery) row(c.body,d.channel, "已受理 "+d.sent+" 次 · "+d.failed+" 次失败 · "+d.skipped+" 次跳过");
      action(c.buttons,"投递记录","/runtime-logs?source=delivery");
      action(c.buttons,"通知设置","/notifications");
    }
    if (r.nodes && r.nodes.total > 0) {
      const nd = r.nodes;
      const off = nd.offline || [];
      const c = card("nodes", off.length, nd.online+" / "+nd.total+" 在线",
        off.length ? "离线节点 · "+off.join("、") : "全部远程托管节点状态正常。");
      if (nd.pending && nd.pending.length) row(c.body,"待探测节点",nd.pending.join("、"));
      action(c.buttons,"多主机节点","/nodes");
    }
    const cards = [...grid.children], issues = cards.filter(c=>c.classList.contains("hc-attention"));
    grid.prepend(...issues);
    $("health-title").textContent = issues.length ? issues.length+" 个模块需处理" : "未发现需处理项";
    $("health-date").textContent = clock(r.stamp)+" · "+cards.length+" 个模块 · 本机快照";
    $("health-title").closest(".hc-summary").classList.toggle("hc-attention",!!issues.length);
    filter();
  }
  async function request(url,options={}) {
    const res = await fetch(url,{cache:"no-store",...options});
    const data = await res.json().catch(()=>null);
    if (!res.ok || !data || res.redirected) throw Error(data?.message || "请求失败，请检查登录状态及网络。");
    return data;
  }
  async function run(url,body) {
    if (busy) return;
    busy = true;
    $("rescan").disabled = true;
    grid.inert = true;
    notice(url?"正在处理…":"正在读取本机状态…");
    let done = "";
    try {
      if (url) done = (await request(url,{method:"POST",body})).message;
      render(await request("/health/report"));
      notice(done);
    } catch(e) {
      notice((done?done+" · ":"")+e.message+" 请重新体检以核对当前状态。",true);
    } finally {
      busy=false;
      grid.inert=false;
      $("rescan").disabled=false;
    }
  }
  function change(url,body) {
    body.set("csrf",document.body.dataset.csrf);
    run(url,body);
  }
  $("confirm-text").oninput = () => {
    $("confirm-repair").disabled = $("confirm-text").value !== repair[0]?.name;
  };
  $("repair-form").onsubmit = e => {
    e.preventDefault();
    if ($("confirm-repair").disabled || !repair.length || operation==="details") return;
    const body=new URLSearchParams();
    const release = operation==="release";
    if (release) {
      body.set("project",repair[0].project);
      body.set("old_id",repair[0].old_id);
    } else {
      for (const item of repair) body.append("token",item.token);
      if (operation==="remote") body.set("remote","1");
      if (operation==="local") body.set("local","1");
    }
    if (release || operation==="remote" || repair[0].mode==="confirm") body.set("confirm",$("confirm-text").value);
    modal.close();
    change("/health/adoptions/"+(release?"release":"repair"),body);
  };
  function renderSchedule(data) {
    if (!data || !data.config) return;
    const cfg = data.config;
    if ($("hs-enabled")) $("hs-enabled").checked = !!cfg.enabled;
    if ($("hs-interval")) $("hs-interval").value = String(cfg.interval_hours || 6);
    if ($("hs-cooldown")) $("hs-cooldown").value = String(cfg.cooldown_hours || 24);
    if ($("hs-notify")) $("hs-notify").checked = !!cfg.notify;
    if ($("hs-state-tag")) $("hs-state-tag").textContent = cfg.enabled ? `每 ${cfg.interval_hours}h 自动巡检` : "已暂停";
    if ($("hs-meta")) {
      const lastTxt = data.last_run ? clock(data.last_run) : "等待首次执行";
      const nextTxt = cfg.enabled && data.next_run ? clock(data.next_run) : (cfg.enabled ? "下次轮询触发" : "已关闭");
      $("hs-meta").textContent = `上次巡检 ${lastTxt} · 下次预计 ${nextTxt} · 异常告警冷却 ${cfg.cooldown_hours} 小时（自动发送恢复通知）`;
    }
    const hist = data.history || [];
    if ($("hs-history-summary")) $("hs-history-summary").textContent = `近 30 天体检历史（${hist.length} 条）`;
    const list = $("hs-history-list");
    if (list) {
      list.replaceChildren();
      if (!hist.length) {
        node(list, "div", "hc-detail", "暂无体检历史记录，点击「立即记录一次」即可写入首条基线。");
      } else {
        for (const h of hist) {
          const trig = h.trigger === "manual" ? "手动" : "定时";
          const st = h.issues_count ? `${h.issues_count} 项异常` : "全部正常";
          const line = row(
            list,
            `${clock(h.stamp)} · ${trig} · ${st}`,
            `${h.summary}（容器 ${h.containers_running}/${h.containers_total} · 数据盘 ${h.disk_pct}%${h.nodes_offline ? ` · 离线节点 ${h.nodes_offline}` : ""}）`
          );
          if (h.issues_count) line.firstChild.firstChild.className = "hc-warning";
        }
      }
    }
  }
  async function loadSchedule() {
    try { renderSchedule(await request("/health/schedule")); } catch (_) {}
  }
  async function saveSchedule(runNow=false) {
    const btn = runNow ? $("hs-run-now") : $("hs-save");
    if (btn) btn.disabled = true;
    try {
      const body = new URLSearchParams({
        csrf: document.body.dataset.csrf,
        enabled: $("hs-enabled")?.checked ? "1" : "0",
        interval_hours: $("hs-interval")?.value || "6",
        cooldown_hours: $("hs-cooldown")?.value || "24",
        notify: $("hs-notify")?.checked ? "1" : "0",
      });
      if (runNow) body.set("run_now", "1");
      const data = await request("/health/schedule", {method:"POST", body});
      renderSchedule(data);
      notice(data.message || "已更新");
      if (runNow) render(await request("/health/report"));
    } catch (e) {
      notice(e.message || "保存失败", true);
    } finally {
      if (btn) btn.disabled = false;
    }
  }
  if ($("hs-form")) $("hs-form").onsubmit = e => { e.preventDefault(); saveSchedule(false); };
  if ($("hs-run-now")) $("hs-run-now").onclick = () => saveSchedule(true);
  $("show-archives").onclick = archives;
  $("archive-close").onclick = ()=>$("archive-dialog").close();
  $("cancel-repair").onclick=()=>modal.close();
  $("issues-only").onchange=filter;
  $("rescan").onclick=()=>run();
  run();
  loadSchedule();
  async function recovery(fields) {
    $("rc-save").disabled=true;
    try {
      const body=fields?new URLSearchParams({...fields,csrf:document.body.dataset.csrf}):null;
      const {settings:s,events,blocks}=await request("/health/recovery",body?{method:"POST",body}:{});
      $("rc-seconds").value=s.seconds;
      $("rc-hours").value=s.quarantine_hours;
      $("rc-notify").checked=s.notify;
      $("rc-probes").value=s.probes;
      $("rc-status").textContent=(s.seconds?"观察 "+s.seconds+" 秒":"延长观察关闭")+" · 隔离 "+blocks.length+" 项";
      const list=$("rc-blocks"),history=$("rc-events");
      list.textContent=blocks.length?"":"暂无隔离";
      history.textContent=events.length?"":"暂无记录";
      for(const row of blocks) {
        const line=node(list,"p","hc-detail",[row.name,row.ref,row.digest.slice(0,19),"到期 "+clock(row.expires)].join(" · "));
        node(line,"button","hc-btn","解除隔离").onclick=()=>{
          if(confirm("允许 "+row.name+" 下次自动重试该镜像？")) recovery({release:row.id,digest:row.digest,name:row.name,expires:row.expires});
        };
      }
      for(const row of events) node(history,"p","hc-detail",[clock(row.stamp),row.name,row.reason,row.result,row.digest.slice(0,19)].filter(Boolean).join(" · "));
      if(fields) notice("恢复中心已更新");
      $("rc-save").disabled=false;
    } catch(e) { $("rc-status").textContent=e.message; if(fields) $("rc-save").disabled=false; }
  }
  if($("rc-form")){
    $("rc-form").onsubmit=e=>{
      e.preventDefault();
      recovery({seconds:$("rc-seconds").value,quarantine_hours:$("rc-hours").value,
        notify:$("rc-notify").checked?"1":"0",probes:$("rc-probes").value});
    };
    $("rc-refresh").onclick=()=>recovery();
    recovery();
  }
})();
