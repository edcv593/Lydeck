(() => {
  const id = key => document.getElementById("store-" + key);
  let items = [], timer, revision = 0;
  const advice = {
    "特权与设备":"请在 Compose 中检查设备路径与最小权限。",
    "网络模式":"检查 Host 网络和宿主机端口冲突。",
    "变量与健康检查":"核对环境文件、必填项和健康检查命令。",
    "目录与卷":"检查挂载目标、重复路径及卷驱动。",
    "端口映射":"检查端口协议、范围及 TCP 入口。",
    "镜像与版本":"核对镜像标签或选择预构建版本。"
  };
  const labels = {ok:"普通安装",advanced:"高级安装",native:"原生 Compose",bad:"需处理",skip:"暂时跳过",pending:"待检测"};
  let routes = [];
  async function updateCache(button,identity=""){
    button.disabled=true;
    const note=id("cache-result");
    note.textContent=identity?"正在核对选中应用的镜像…":"正在清理过期结果…";
    try{
      const body=new URLSearchParams({csrf:document.querySelector("[name=csrf]").value,
        action:identity?"refresh":"clear",identity});
      const data=await request("/store/architecture-cache",{method:"POST",body});
      note.textContent=data.message;
      await load(id("batch").value);
    }catch(error){note.textContent=error.message;}
    finally{button.disabled=false;}
  }
  id("cache-clear")?.addEventListener("click",event=>updateCache(event.currentTarget));
  document.getElementById("store-suggest-folders")?.addEventListener("click",()=>{
    const field=k=>document.querySelector('[data-store-plan="'+k+'"]');
    const root=field("root").value.trim().replace(/\/+$/,"");
    if(!root.startsWith("/"))return;
    const media=field("media").value.trim().replace(/\/+$/,"")||root+"/shared/media";
    for(const k of ["music","movies","tv","photos","fonts","models"]){
      const input=field(k);
      if(!input.value.trim()){
        input.value=(["fonts","models"].includes(k)?root+"/shared":media)+"/"+k;
        input.dispatchEvent(new Event("input",{bubbles:true}));
      }
    }
    document.getElementById("store-suggest-note").textContent="已按根目录推荐，尚未保存。请核对实际路径和共享权限。";
  });
  document.addEventListener("click",event=>{
    const button=event.target.closest("[data-image-config]");
    if(!button)return;
    const input=button.closest(".mount-field").querySelector("input");
    input.value="@image";
    input.dispatchEvent(new Event("input",{bubbles:true}));
  });
  function showRoutes() {
    const query = id("route-search").value.trim().toLowerCase();
    const filter = id("route-filter").value;
    const list = id("routes");
    list.replaceChildren();
    for (const item of routes) {
      if(filter==="history"){
        if(item.architecture!=="stale_mismatch")continue;
      } else if(filter==="lost" || filter==="gained"){
        if(item.trend!==filter)continue;
      } else if(filter==="issues"){
        if(!item.issues?.length)continue;
      } else if (filter.startsWith("grade:")) {
        if(item.grade!==filter.slice(6))continue;
      } else if (filter==="direct" || filter==="tips" || filter==="mismatch") {
        if (!(filter==="direct" ? item.direct : filter==="tips" ? item.recommendations?.length : item.architecture==="mismatch")) continue;
      } else if (filter.startsWith("host-") ? item.environment!==filter.slice(5) : filter && !(filter==="fallback" ? item.fallback : filter==="adapted" ? item.adapted && ["ok","advanced","native"].includes(item.status) : item.status===filter)) continue;
      if (![item.name,item.path,item.source].join(" ").toLowerCase().includes(query)) continue;
      const row=document.createElement("div"), path=document.createElement("small");
      row.textContent=item.name+" · "+(item.grade||"等待检测")+" · "+labels[item.status]+(item.fallback?" · 另有受阻版本":"");
      path.textContent=item.source+" / "+item.path+(item.reason?"\n"+item.reason:"");
      const check=document.createElement("small");
      const health={deferred:"安装前复核",ok:"基础检查通过",warn:"需复核",error:"环境冲突",unknown:"未验证"};
      check.textContent=(health[item.environment]||"未验证")+" · "+(item.inspection||"等待检查");
      check.dataset.health=item.environment;
      row.append(path,check);
      if(item.change){
        const change=document.createElement("small");
        change.textContent=(item.trend==="lost"?"需复核 · ":"新增可安装 · ")+item.change;
        row.append(change);
      }
      if(item.plan) {
        const plan=document.createElement("small");
        plan.textContent=item.plan;
        row.append(plan);
      }
      if(item.cache?.length){
        const box=document.createElement("details"),heading=document.createElement("summary");
        heading.textContent="架构缓存 · "+item.cache.length+" 个镜像";
        box.append(heading);
        for(const entry of item.cache){
          const line=document.createElement("small");
          line.textContent=entry.image+" · "+entry.state+
            (entry.previous?" · 上次验证 "+entry.previous+"（"+new Date(entry.previous_at*1000).toLocaleString()+"）":"")+(entry.platforms?" · "+entry.platforms:"")+
            (entry.checked?" · "+entry.origin+" · 查询 "+new Date(entry.checked*1000).toLocaleString()+
             (entry.platforms?" · 到期 ":" · 可重试 ")+new Date(entry.expires*1000).toLocaleString():"");
          box.append(line);
        }
        if(id("cache-clear")){
          const button=document.createElement("button");
          button.type="button";button.textContent="重新验证此应用";
          button.onclick=()=>updateCache(button,item.identity);
          box.append(button);
        }
        row.append(box);
      }
      for(const issue of item.issues||[]){
        const warning=document.createElement("small");
        warning.textContent=issue.image+" · "+issue.reason+" · 最早重试 "+new Date(issue.retry*1000).toLocaleString();
        row.append(warning);
      }
      for(const tip of item.recommendations||[]){
        const advice=document.createElement("small");
        advice.textContent=tip;
        row.append(advice);
      }
      list.append(row);
    }
    if (!list.childElementCount) list.textContent="没有符合条件的应用";
  }
  function outcome(data) {
    if(!data || !id("outcome"))return;
    routes=data.items;
    id("coverage").textContent=data.total ? data.available+" / "+data.total+" 有安装路径 · "+(100*data.available/data.total).toFixed(1)+"%" : "暂无目录";
    id("summary").textContent="当前在线目录按应用去重，自动适配后可用 "+data.adapted+" 项，存在受阻版本但另有可用路径 "+data.fallback+" 项。两项可重叠。预检不代表部署成功。";
    const h=data.environment||{};
    id("host-summary").textContent="旧缓存已验证 "+(data.legacy||0)+" 项 · 主机基础检查通过 "+(h.ok||0)+" · 安装前复核 "+(h.deferred||0)+" · 需处理提醒 "+(h.warn||0)+" · 环境冲突 "+(h.error||0)+" · 未验证 "+(h.unknown||0);
    const q=data.queue||{}, limits=Object.entries(q.cooling||{}).map(([r,t])=>r+" 暂停至 "+new Date(t*1000).toLocaleString());
    const bar=id("arch-progress");
    if(id("cache-clear"))id("cache-clear").textContent="清理过期架构缓存（"+(q.expired||0)+"）";
    bar.hidden=!q.deep && !q.smart;
    bar.value=(q.smart?q.smart_percent:q.percent)||0;
    const eta=q.eta?" · 预计约 "+Math.ceil(q.eta/60)+" 分钟":"";
    const mode=q.deep?"后台深度检测 "+bar.value+"% · 排队 "+(q.pending||0)+" · 待重试 "+(q.failed||0)+eta:q.smart?"智能复核 · 镜像队列完成 "+bar.value+"% · 本轮待复核 "+q.todo+" / "+q.smart_total+" · 待重试 "+(q.failed||0)+eta:"本地规划 · 安装时按需验证";
    id("arch-summary").textContent=mode+" · 摘要复用 "+(q.reused||0)+" · 可自动安装 "+(data.automatic||0)+" · 已缓存架构 "+(q.verified||0)+" / "+(q.total||0)+" 个镜像 · 可直接部署 "+(data.direct||0)+" 个应用"+(limits.length?" · "+limits.join("，"):"");
    const arch=data.architecture||{};
    id("arch-summary").textContent+=" · 应用架构已确认 "+(arch.verified||0)+" · 历史不兼容待复核 "+(arch.stale_mismatch||0)+" · 规划通过待验架构 "+(data.grades?.["规划通过待验架构"]||0);
    const failures=Object.entries(q.reasons||{}).map(([reason,count])=>reason+" "+count);
    if(failures.length)id("arch-summary").textContent+=" · "+failures.join("，");
    const select=id("route-filter"), old=select.value;
    select.replaceChildren(new Option("全部应用",""),new Option("自动适配后可用","adapted"),new Option("另有可用路径","fallback"));
    id("distribution").replaceChildren();
    id("counts").replaceChildren();
    for(const [key,label] of Object.entries(labels)){
      const count=data.counts[key]||0;
      select.add(new Option(label,key));
      const segment=document.createElement("span"), cell=document.createElement("span");
      segment.dataset.kind=cell.dataset.kind=key;
      segment.style.flex=String(count);
      cell.textContent=label+" "+count;
      id("distribution").append(segment);
      id("counts").append(cell);
    }
    for(const grade of ["可直接部署","可自动安装","规划通过待验架构","历史不兼容待复核","需填写参数","高级安装","当前不兼容"])
      select.add(new Option(grade+" ("+(data.grades?.[grade]||0)+")","grade:"+grade));
    const lost=routes.filter(x=>x.trend==="lost").length, gained=routes.filter(x=>x.trend==="gained").length;
    id("summary").textContent+=" 最近两次有效预检 · 新增可安装 "+gained+" · 退化 "+lost+"（首批建立基线）。";
    select.add(new Option("安装退化 ("+lost+")","lost"));
    select.add(new Option("新增可安装 ("+gained+")","gained"));
    select.add(new Option("历史架构冲突（所有分级）","history"));
    select.add(new Option("架构不匹配","mismatch"));
    select.add(new Option("镜像检测异常","issues"));
    select.add(new Option("替代方案与建议","tips"));
    for(const [key,label] of Object.entries({deferred:"安装前复核",error:"环境冲突",warn:"需处理提醒",unknown:"环境未验证",ok:"基础检查通过"}))
      select.add(new Option(label,"host-"+key));
    select.value=old;
    select.onchange=id("route-search").oninput=showRoutes;
    showRoutes();
  }
  function display() {
    const filter = id("reason").value;
    const list = id("findings");
    list.replaceChildren();
    const visible = items.filter(x => !filter || filter === x.category);
    id("repair").disabled = id("report").dataset.busy === "1" || !visible.some(x => x.status !== "ok");
    for (const x of visible) {
      const row = document.createElement("section");
      row.textContent = x.name + " · " + x.source + " · " + x.category;
      if (x.reason) {
        const detail = document.createElement("small");
        detail.textContent = (x.status === "ok" ? "已切换至兼容模板，先前尝试记录：" : "") +
          x.reason + (advice[x.category] ? "\n" + advice[x.category] : "");
        row.append(detail);
      }
      list.append(row);
    }
  }
  async function request(url, options) {
    const response = await fetch(url, {cache:"no-store", headers:{"X-Requested-With":"XMLHttpRequest"}, ...options});
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) throw Error(data?.message || "请求失败，请刷新登录状态后重试");
    return data;
  }
  async function load(batch="", follow=false) {
    clearTimeout(timer);
    const seq = ++revision;
    const modal = id("report"), note = id("history-note");
    id("repair").disabled = true;
    modal.dataset.busy = "1";
    try {
      const data = await request("/store/precheck/history?batch=" + encodeURIComponent(batch));
      if (revision !== seq || !modal.open) return;
      outcome(data.current);
      const b = data.batches.find(x => x.id === data.selected);
      const old = id("reason").value;
      id("batch").replaceChildren(...data.batches.map(x => new Option(
        new Date(x.started*1000).toLocaleString() + (x.automatic ? " · 自动" : " · 手动") + " · " + x.total + " 项", x.id)));
      id("metrics").replaceChildren();
      id("reason").replaceChildren();
      id("findings").replaceChildren();
      items = data.items;
      if (!b) {
        note.textContent = "暂无该批次记录。升级后可重新检查当前目录，生成首份报告。";
        if (!batch) {
          id("repair").textContent = "预检当前目录";
          id("repair").disabled = false;
        }
        return;
      }
      id("repair").textContent = "智能适配并重检";
      id("batch").value = b.id;
      note.textContent = (b.error || (b.running ? "预检中" : "已完成")) + " · " + items.length + "/" + b.total + " · 保留最近 30 批";
      for (const [label,value] of [["普通安装",b.compatible],["高级安装",b.advanced],["原生 Compose",b.native],["需处理",b.incompatible],["跳过",b.skipped],
          ["普通安装占比",items.length ? (100*b.compatible/items.length).toFixed(1)+"%" : "—"]]) {
        const box = document.createElement("div"), num = document.createElement("strong");
        num.textContent = value;
        box.append(label,num);
        id("metrics").append(box);
      }
      const counts = new Map();
      for (const x of items) counts.set(x.category, (counts.get(x.category)||0)+1);
      id("reason").add(new Option("全部结果",""));
      for (const [key,n] of counts) id("reason").add(new Option(key+" ("+n+")",key));
      if (batch && counts.has(old)) id("reason").value = old;
      modal.dataset.busy = data.batches.some(x => x.running) ? "1" : "0";
      display();
      if (b.running || (follow && modal.dataset.busy === "1")) timer = setTimeout(() => load(b.id,true),2500);
      else if(data.current?.queue?.smart || (data.current?.queue?.deep && (data.current.queue.pending || data.current.queue.failed)))
        timer=setTimeout(()=>{if(modal.open && revision===seq)load(b.id,true);},30000);
    } catch (e) { if (revision === seq) note.textContent = e.message; }
  }
  document.addEventListener("change", e => {
    if (e.target.id === "store-batch") load(e.target.value);
    if (e.target.id === "store-reason") display();
  });
  document.addEventListener("click", async e => {
    const key = e.target.closest("button")?.id;
    if (key === "store-report-open") { id("report").showModal(); load(); }
    if (key === "store-history-refresh") load();
    if (key !== "store-repair") return;
    id("repair").disabled = true;
    id("report").dataset.busy = "1";
    try {
      const body = new URLSearchParams({csrf:document.querySelector("[name=csrf]").value,
        batch:id("batch").value, category:id("reason").value, recheck:"1"});
      if (!id("batch").value) body.delete("batch");
      const data = await request("/store/precheck", {method:"POST",body});
      id("history-note").textContent = data.message;
      if (data.running) timer = setTimeout(() => load("",true),1000);
      else { id("report").dataset.busy = "0"; display(); }
    } catch(e) { id("history-note").textContent = e.message; id("report").dataset.busy = "0"; display(); }
  });
})();
