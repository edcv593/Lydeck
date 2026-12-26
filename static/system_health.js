(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const grid = $("health-grid"), modal = $("repair-dialog"), message = $("health-message");
  const clock = stamp => stamp ? new Date(stamp * 1000).toLocaleString("zh-CN", {hour12:false}) : "暂无记录";
  const size = n => n >= 2**30 ? (n / 2**30).toFixed(1) + " GiB" : (n / 2**20).toFixed(1) + " MiB";
  const labels = {containers:"容器运行", adoptions:"接管记录", images:"镜像检测", schedule:"定时任务",
                  storage:"备份与空间", delivery:"通知投递"};
  const reasons = {auth_failed:"仓库认证失败", timeout:"查询超时", rate_limited:"仓库限流", not_found:"镜像或标签不存在",
                   dns_error:"域名解析失败", tls_error:"证书校验失败", arch_mismatch:"架构不匹配"};
  let repair = [], busy = false;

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
  function review(items) {
    repair = items;
    const single = items.length === 1, first = items[0], typed = first.mode === "confirm";
    $("repair-title").textContent = single ? "重新绑定 " + first.name : "重新绑定 " + items.length + " 个容器";
    $("repair-info").textContent = (single ? first.old_ref+" → "+first.new_ref+"\n"+first.reason :
      items.map(i=>i.name).join("、")) + "\n\n将更新接管记录并解除旧回滚点，保留历史。不重启容器。";
    $("confirm-label").hidden = !typed;
    $("confirm-name").textContent = first.name;
    $("confirm-text").value = "";
    $("confirm-repair").disabled = typed;
    modal.showModal();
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
      for (const item of r.adoptions) {
        const line = row(c.body,item.name,item.reason+" · "+item.old_id.slice(0,12)+" → "+(item.new_id.slice(0,12)||"无匹配"));
        if (item.mode!=="blocked") action(line, item.mode==="safe"?"重新绑定":"核对并绑定",()=>review([item]));
      }
      if (safe.length>1) action(c.buttons,"批量修复已核实项（"+safe.length+"）",()=>review(safe));
      action(c.buttons,"更新中心","/update-center");
    }
    if (r.images) {
      const i = r.images;
      const c = card("images", i.errors.length || i.orphans,i.errors.length+" 项异常 · "+i.updates+" 项可更新",
        "本地 "+i.local+" · 已暂停 "+i.paused+" · 待检测 "+i.pending+" · 失效缓存 "+i.orphans);
      for (const e of i.errors) {
        row(c.body,e.name+" · "+(reasons[e.code]||"检查失败"),"最近成功 "+clock(e.good)+
          (e.retry ? " · 计划重试 "+clock(e.retry) : " · 最近检查 "+clock(e.stamp)));
      }
      action(c.buttons,"检测设置","/update-center");
      if (i.orphans) action(c.buttons,"清理失效缓存",()=>{
        if (confirm("仅清理已不存在的容器检测缓存。继续吗？")) change("/health/cache/cleanup",new URLSearchParams());
      });
    }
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
    if ($("confirm-repair").disabled || !repair.length) return;
    const body=new URLSearchParams();
    for (const item of repair) body.append("token",item.token);
    if (repair[0].mode==="confirm") body.set("confirm",$("confirm-text").value);
    modal.close();
    change("/health/adoptions/repair",body);
  };
  $("cancel-repair").onclick=()=>modal.close();
  $("issues-only").onchange=filter;
  $("rescan").onclick=()=>run();
  run();
})();
