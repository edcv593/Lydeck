"use strict";
(()=>{
  const root=document.getElementById("fleet");
  const el=id=>document.getElementById("fleet-"+id);
  const input=root.querySelector("input"), group=root.querySelector("select"), trait=el("trait"), clearBtn=el("clear");
  const labels={running:"运行中",paused:"暂停中",exited:"已停止",dead:"失效",created:"已创建",restarting:"重启中",removing:"移除中"};
  const actions={start:"启动",stop:"停止",restart:"重启",remove:"删除"};
  const selected=new Set(), modal=el("modal");
  let items=JSON.parse(root.dataset.rows), current, visible=[], pending=[], action, busy=false;
  let state=new URLSearchParams(location.search).get("state")||"";
  const projParam=new URLSearchParams(location.search).get("project");
  if(projParam&&group){
    if(items.some(c=>c.project===projParam)){group.add(new Option(projParam,projParam));group.value=projParam;}
    else{input.value=projParam;}
  }
  const eventId=new URLSearchParams(location.search).get("event");
  if(eventId){
    const match=items.find(c=>c.id===eventId);
    input.value=eventId;
    if(!match)el("message").textContent="原事件容器已不存在或不可见，请清空搜索查看其他容器。";
  }
  const tabs=[...root.querySelectorAll("[data-status]")];
  const viewSwitch=el("view-mode"), colsBox=el("cols");
  let viewMode="list";
  try{if(localStorage.getItem("dm-fleet-view")==="cards")viewMode="cards";}catch{}
  let colPrefs={image:true,meta:true,health:true};
  try{Object.assign(colPrefs,JSON.parse(localStorage.getItem("dm-fleet-cols")||"{}"));}catch{}
  function applyViewAndCols(){
    const list=el("list");
    list.dataset.view=viewMode;
    const body=list.closest(".fleet-body");
    body.dataset.mode=viewMode;
    body.style.setProperty("--image-col",colPrefs.image?"minmax(0,1.1fr)":" ");
    body.style.setProperty("--meta-col",colPrefs.meta?"minmax(0,1fr)":" ");
    for(const col of ["image","meta"])body.querySelector(".instance-columns .col-"+col).hidden=!colPrefs[col];
    list.classList.toggle("hide-col-image",!colPrefs.image);
    list.classList.toggle("hide-col-meta",!colPrefs.meta);
    list.classList.toggle("hide-col-health",!colPrefs.health);
    if(viewSwitch)for(const b of viewSwitch.querySelectorAll("[data-view]"))b.setAttribute("aria-pressed",String(b.dataset.view===viewMode));
    if(colsBox)for(const cb of colsBox.querySelectorAll("[data-col]"))cb.checked=colPrefs[cb.dataset.col]!==false;
  }
  if(viewSwitch)for(const b of viewSwitch.querySelectorAll("[data-view]"))b.onclick=()=>{
    viewMode=b.dataset.view;
    try{localStorage.setItem("dm-fleet-view",viewMode);}catch{}
    applyViewAndCols();
  };
  if(colsBox){
    for(const cb of colsBox.querySelectorAll("[data-col]"))cb.onchange=()=>{
      colPrefs[cb.dataset.col]=cb.checked;
      try{localStorage.setItem("dm-fleet-cols",JSON.stringify(colPrefs));}catch{}
      applyViewAndCols();
    };
    document.addEventListener("click",e=>{if(colsBox.open&&!colsBox.contains(e.target))colsBox.open=false;});
  }
  if(!tabs.some(t=>t.dataset.status===state))state="";
  function make(parent,tag,text,cls) {
    const node=document.createElement(tag);
    node.textContent=text;
    if(cls) node.className=cls;
    parent.append(node);
    return node;
  }
  const category=c=>c.state==="running"?"running":["dead","exited"].includes(c.state)?"stopped":"other";
  const allowed=(c,act)=>!c.protected&&(act==="start"?["created","exited"].includes(c.state):act==="remove"?["created","exited","dead"].includes(c.state):c.state==="running");
  const base=c=>"/workbench/project/"+encodeURIComponent(c.project);
  const endpoint=c=>base(c)+"/containers/"+encodeURIComponent(c.id);
  function refreshSelection(){
    const eligible=visible.filter(c=>allowed(c,"start")||allowed(c,"stop")||allowed(c,"remove"));
    el("all").checked=!!eligible.length&&eligible.every(c=>selected.has(c.id));
    el("all").indeterminate=!!selected.size&&!el("all").checked;
    el("all").disabled=!eligible.length;
    el("count").textContent=visible.length+" 项 · 已选 "+selected.size;
    for(const b of el("batch").querySelectorAll("button")){
      const n=eligible.filter(c=>selected.has(c.id)&&allowed(c,b.dataset.act)).length;
      b.disabled=!n;
      b.textContent="批量"+actions[b.dataset.act]+(n?" ("+n+")":"");
    }
  }
  function render(){
    const previous=group.value;
    group.replaceChildren(new Option("全部项目",""));
    for(const project of [...new Set(items.map(c=>c.project))].sort())group.add(new Option(project,project));
    group.value=previous;
    const q=input.value.trim().toLowerCase();
    const tv=trait?trait.value:"";
    const matchTrait=c=>!tv||(tv==="updatable"?!!c.has_update:tv==="unhealthy"?(c.health==="unhealthy"||c.health==="starting"||c.state==="restarting"||c.state==="dead"):tv==="ports"?(c.ports&&c.ports.length>0):tv==="protected"?!!c.protected:true);
    const subset=items.filter(c=>(!group.value||group.value===c.project)&&matchTrait(c)&&[c.alias||"",c.note||"",c.name,c.id,c.image,c.project,...c.ports].join(" ").toLowerCase().includes(q));
    if(clearBtn)clearBtn.hidden=!(q||group.value||tv||state);
    for(const t of tabs){
      t.setAttribute("aria-pressed",String(t.dataset.status===state));
      t.querySelector("strong").textContent=subset.filter(c=>!t.dataset.status||category(c)===t.dataset.status).length;
    }
    visible=subset.filter(c=>!state||category(c)===state);
    const list=el("list");
    list.after(el("detail"));
    list.replaceChildren();
    if(!visible.length)make(list,"p","暂无匹配容器");
    for(const c of visible){
      const row=make(list,"div","","fleet-row");
      const check=make(row,"input","");
      check.type="checkbox";
      check.setAttribute("aria-label","选择 "+c.name);
      check.disabled=!allowed(c,"start")&&!allowed(c,"stop")&&!allowed(c,"remove");
      check.checked=selected.has(c.id);
      check.onchange=()=>{if(check.checked)selected.add(c.id);else selected.delete(c.id);refreshSelection()};
      const btn=make(row,"button","","instance-trigger");
      btn.type="button";
      btn.setAttribute("aria-controls","fleet-detail");
      const title=make(btn,"span","","instance-name");
      title.dataset.instance=c.name;
      title.dataset.owner=c.project||"";
      title.dataset.caption=c.alias||"";
      title.dataset.image=c.image;
      title.textContent=c.alias||c.name;
      const status=make(btn,"span","","instance-state");
      make(status,"span",labels[c.state]||c.state,"fleet-pill "+category(c));
      if(c.health&&c.health!=="none")make(status,"small",({unhealthy:"健康异常",starting:"启动检查",healthy:"健康正常"})[c.health]||c.health,"col-health "+c.health);
      const imgCell=make(btn,"span","","col-image");
      imgCell.title=c.image+(c.has_update?` (${c.update_label}${c.update_candidate?" · "+c.update_candidate:""})`:"");
      make(imgCell,"span",c.image,"col-image-text");
      if(c.has_update){
        const upTag=make(imgCell,"span",c.update_candidate?`⬆ ${c.update_candidate}`:`⬆ ${c.update_label||"有更新"}`,"fleet-update-pill");
        upTag.title="有可用更新，点击查看详情或前往更新中心";
      }
      const info=c.note||(c.protected?"面板自身 · 已保护":c.ports[0]||"—");
      make(btn,"span",info,"col-meta").title=c.note||c.ports.join(", ");
      make(btn,"span","详情","instance-more");
      if(c.has_update){
        const updLink=make(row,"a","更新","instance-update-link");
        updLink.href="/update-center?q="+encodeURIComponent(c.name)+"&autoselect=1";
        updLink.title=c.update_candidate?`前往更新中心升级至 ${c.update_candidate}`:"前往更新中心更新此容器";
      }
      const logs=make(row,"a","日志","instance-log");
      logs.href=base(c)+"?tab=logs&from=containers&container="+encodeURIComponent(c.name);
      logs.setAttribute("aria-label",c.name+" 日志");
      btn.onclick=()=>{
        show(current?.id===c.id?null:c);
        if(current)btn.scrollIntoView({block:"start"});
      };
    }
    applyViewAndCols();
    refreshSelection();
    show(visible.find(c=>c.id===current?.id)||(!current&&eventId&&input.value===eventId?visible.find(c=>c.id===eventId):null));
  }
  el("back").onclick=()=>{
    const trigger=el("list").querySelector('.instance-trigger[aria-expanded="true"]')||input;
    show(null);
    trigger.focus({preventScroll:true});
    trigger.scrollIntoView({block:"nearest"});
  };
  function show(c){
    const changed=c?.id!==current?.id||c?.state!==current?.state;
    current=c;
    const detail=el("detail");
    detail.hidden=!c;
    [...el("list").querySelectorAll(".instance-trigger")].forEach((b,i)=>{
      const expanded=visible[i]===c;
      b.setAttribute("aria-expanded",String(expanded));
      b.setAttribute("aria-pressed",String(expanded));
      b.querySelector(".instance-more").textContent=expanded?"收起":"详情";
      if(expanded)b.parentNode.after(detail);
    });
    if(!c){clearTimeout(timer);controller?.abort();controller=null;detailCtrl?.abort();depsCtrl?.abort();}
    if(changed){last=null;history=[];el("metrics").replaceChildren()}
    if(!c)return;
    const head=el("head"),info=el("info");
    head.replaceChildren();info.replaceChildren();
    const titleLine=make(head,"div","","fleet-head-row");
    titleLine.style.cssText="display:flex;align-items:center;gap:10px;flex-wrap:wrap";
    make(titleLine,"h2",c.alias||c.name);
    if(!c.protected){
      const quickRename=make(titleLine,"button","✎ 重命名","cf-mini-btn");
      quickRename.type="button";
      quickRename.title="修改真实 Docker 容器名（无需重启）";
      quickRename.onclick=()=>openRenameModal();
    }
    make(head,"small",(c.alias?c.name+" · ":"")+c.id.slice(0,12)+" · "+(labels[c.state]||c.state)+(c.health?" · "+c.health:"")+(c.note?" · 备注："+c.note:""));
    const updBtn=el("update");
    if(updBtn){
      updBtn.hidden=!c.has_update;
      if(c.has_update){
        updBtn.href="/update-center?q="+encodeURIComponent(c.name)+"&autoselect=1";
        updBtn.textContent=c.update_candidate?`⬆ 升级至 ${c.update_candidate} ↗`:"⬆ 立即更新镜像 ↗";
      }
    }
    el("project").href=base(c)+"?from=containers";
    el("logs").href=base(c)+"?tab=logs&from=containers&container="+encodeURIComponent(c.name);
    if(el("export-logs")){el("export-logs").href="/docker/containers/"+encodeURIComponent(c.id)+"/logs/export?tail=500";el("export-logs").setAttribute("download",c.name+"-logs.txt");}
    const terminal=el("terminal");
    terminal.disabled=!allowed(c,"stop");
    if(el("edit"))el("edit").disabled=!!c.protected;
    if(el("files"))el("files").disabled=!!c.protected;
    if(el("rename"))el("rename").disabled=!!c.protected;
    terminal.dataset.terminalUrl=endpoint(c)+"/terminal";
    terminal.dataset.terminalName=c.name;
    for(const b of el("single").querySelectorAll("button")) b.disabled=!allowed(c,b.dataset.act);
    if(c.protected)make(info,"p","当前面板由宿主机管理，已禁用启停和终端。");
    const updSummary = c.has_update
      ? `${c.update_label||"有更新"}${c.update_candidate?" · 推荐 "+c.update_candidate:""}`
      : (c.update_label||"未检测");
    for(const [k,v] of [["镜像",[c.image]],["镜像更新",[updSummary]],["项目",[c.project]],["创建时间",[c.created]],["端口映射",c.ports],["网络",c.networks],["挂载目录",c.mounts]]){
      make(info,"small",k);make(info,"div",v.join("\n")||"—");
    }
    el("metrics").hidden=c.state!=="running";
    if(changed&&c.state==="running")measure();
    loadDetails(c);
    loadDependencies(c);
  }
  let detailCtrl, depsCtrl;
  function jumpToContainer(targetId, targetName){
    let found=items.find(x=>x.id===targetId||x.name===targetName);
    if(!found)return;
    if(!visible.some(x=>x.id===found.id)){
      input.value="";group.value="";if(trait)trait.value="";state="";
      render();
      found=items.find(x=>x.id===targetId||x.name===targetName)||found;
    }
    show(found);
    el("detail")?.scrollIntoView({block:"nearest",behavior:"smooth"});
  }
  async function loadDependencies(c){
    depsCtrl?.abort();
    const ctrl=depsCtrl=new AbortController();
    const info=el("info");
    const box=make(info,"div","","fleet-deps-box");
    make(box,"small","正在分析容器依赖关系…");
    try{
      const r=await fetch("/docker/containers/"+encodeURIComponent(c.id)+"/dependencies",{cache:"no-store",signal:ctrl.signal});
      if(!r.ok)throw Error();
      const d=await r.json();
      if(ctrl!==depsCtrl||current?.id!==c.id)return;
      box.replaceChildren();
      make(box,"small","依赖与关联拓扑");
      const sum=d.summary||{};
      const statLine=make(box,"div","","fleet-deps-summary");
      make(statLine,"span",`上游 ${sum.upstream_count||0}`,"fleet-deps-pill");
      make(statLine,"span",`下游 ${sum.downstream_count||0}`,"fleet-deps-pill");
      make(statLine,"span",`关联 ${sum.peer_count||0}`,"fleet-deps-pill");
      if(sum.missing_count){
        make(statLine,"span",`失效 ${sum.missing_count}`,"fleet-deps-pill is-warn");
      }
      if(d.start_order_hint){
        make(box,"p",d.start_order_hint,"fleet-deps-hint");
      }
      const addGroup=(label,list,isPeer=false)=>{
        if(!list||!list.length)return;
        const sec=make(box,"div","","fleet-deps-group");
        make(sec,"div",label,"fleet-deps-title");
        const chips=make(sec,"div","","fleet-deps-chips");
        for(const item of list){
          const chip=make(chips,"button","","fleet-deps-chip"+(item.state==="running"?" is-running":" is-stopped"));
          chip.type="button";
          const desc=isPeer
            ? [...(item.relations||[]),...(item.shared_networks||[]).map(n=>"网络:"+n),...(item.shared_volumes||[]).map(v=>"卷:"+v)].join(" · ")
            : `${item.label}${item.detail?" · "+item.detail:""}`;
          chip.title=`${item.name}（${labels[item.state]||item.state}）· ${desc}`;
          make(chip,"b",item.name);
          make(chip,"span",desc||labels[item.state]||item.state);
          chip.onclick=()=>jumpToContainer(item.id,item.name);
        }
      };
      addGroup("上游依赖（本容器依赖）",d.upstream,false);
      addGroup("下游被依赖（依赖本容器）",d.downstream,false);
      addGroup("同项目 / 同网络 / 共享卷关联",d.peers,true);
      if(d.missing_refs&&d.missing_refs.length){
        const sec=make(box,"div","","fleet-deps-group");
        make(sec,"div","失效依赖引用","fleet-deps-title is-warn");
        const list=make(sec,"div","","fleet-deps-missing");
        for(const m of d.missing_refs){
          make(list,"div",`${m.label} → ${m.target}（${m.detail}）`);
        }
      }
      if(!(sum.upstream_count||sum.downstream_count||sum.peer_count||sum.missing_count)){
        make(box,"div","独立运行，未检测到显式依赖或共享网络/数据卷。","fleet-deps-empty");
      }
    }catch{
      if(ctrl===depsCtrl&&current?.id===c.id)box.replaceChildren();
    }
  }
  async function loadDetails(c){
    detailCtrl?.abort();
    const ctrl=detailCtrl=new AbortController();
    const info=el("info");
    const box=make(info,"div","","fleet-extra-details");
    make(box,"small","正在加载运行参数、资源限制与环境变量…");
    try{
      const r=await fetch("/docker/containers/"+encodeURIComponent(c.id)+"/details",{cache:"no-store",signal:ctrl.signal});
      if(!r.ok)throw Error();
      const d=await r.json();
      if(ctrl!==detailCtrl||current?.id!==c.id)return;
      box.replaceChildren();
      const fmtMem=b=>!b?"不限":b>=1073741824?(b/1073741824).toFixed(2)+" GiB":(b/1048576).toFixed(0)+" MiB";
      const lim=d.limits||{};
      const limStr=[
        "CPU: "+(lim.cpu_cores?lim.cpu_cores+" 核":"不限"),
        "内存: "+fmtMem(lim.memory_bytes),
        "重启策略: "+(d.restart_policy||"no"),
        "网络模式: "+(d.network_mode||"default"),
      ].join(" · ");
      make(box,"small","资源限制与重启策略");
      make(box,"div",limStr);
      if(d.entrypoint||d.cmd){
        make(box,"small","启动命令");
        make(box,"code",[d.entrypoint,d.cmd].filter(Boolean).join(" "));
      }
      if(d.networks&&d.networks.length){
        make(box,"small","网络与 IP 分配");
        const nl=make(box,"div","","fleet-kv-list");
        for(const n of d.networks)make(nl,"div",`${n.name} · IP ${n.ip} · 网关 ${n.gateway}`);
      }
      if(d.env&&d.env.length){
        const det=make(box,"details","","fleet-env-box");
        make(det,"summary",`环境变量（${d.env.length} 项，敏感值已脱敏）`);
        const elist=make(det,"div","","fleet-env-list");
        for(const e of d.env){
          const row=make(elist,"div","","fleet-env-row");
          make(row,"code",e.key);
          make(row,"span",e.value,e.masked?"is-masked":"");
        }
      }
    }catch{
      if(ctrl===detailCtrl&&current?.id===c.id)box.replaceChildren();
    }
  }
  let last=null,history=[],controller,timer;
  async function measure(){
    clearTimeout(timer);
    controller?.abort();
    const c=current;
    if(!c||c.state!=="running")return;
    if(document.hidden){timer=setTimeout(measure,4000);return}
    const request=controller=new AbortController();
    const timeout=setTimeout(()=>request.abort(),9000);
    const metrics=el("metrics");
    if(!last)metrics.textContent="正在采样…";
    try{
      const r=await fetch(endpoint(c)+"/stats",{cache:"no-store",signal:request.signal});
      if(!r.ok)throw Error();
      const s=await r.json();
      if(controller!==request||current?.id!==c.id||current.state!=="running")return;
      if(!s.running)throw Error();
      s.time=Date.now();
      const delta=k=>last&&s.time-last.time<15000&&Number.isFinite(s[k])&&Number.isFinite(last[k])&&s[k]>=last[k]?s[k]-last[k]:null;
      const rate=k=>delta(k)!==null&&s.time>last.time?formatRate(delta(k)*1000/(s.time-last.time)):"—";
      const cpu=delta("system")>0&&delta("cpu")!==null?delta("cpu")*s.cpus*100/delta("system"):null;
      const point={time:s.time,cpu,memory:s.memory};
      for(const k of ["rx","tx","read","write"])point[k]=delta(k)!==null&&s.time>last.time?delta(k)*1000/(s.time-last.time):null;
      history=history.filter(p=>p.time>=s.time-240000).concat(point);
      metrics.replaceChildren();
      const values=[["CPU",cpu===null?"采样中":cpu.toFixed(1)+"%"],["内存",Number.isFinite(s.memory)?formatMemory(s.memory):"—"],["接收 / 发送",rate("rx")+" / "+rate("tx")],["读取 / 写入",rate("read")+" / "+rate("write")]];
      values.forEach(([title,value],i)=>{
        const card=make(metrics,"div","");
        make(card,"small",title);make(card,"b",value);
        const canvas=make(card,"canvas","");
        const scale=make(card,"small","");
        const [,series,min,format]=trends[i];
        const top=drawTrend(canvas,history,series,min);
        if(top)scale.textContent="刻度 0–"+format(top);
      });
      last=s;
    }catch{
      if(request===controller&&current?.id===c.id){metrics.textContent="监控暂不可用，4 秒后重试";last=null}
    }finally{
      clearTimeout(timeout);
      if(controller===request)timer=setTimeout(measure,4000);
    }
  }
  function reset(){selected.clear();render()}
  input.oninput=group.onchange=reset;
  if(trait)trait.onchange=reset;
  if(clearBtn)clearBtn.onclick=()=>{input.value="";group.value="";if(trait)trait.value="";state="";el("message").textContent="";reset();input.focus();};
  for(const tab of tabs)tab.onclick=()=>{state=tab.dataset.status;reset()};
  el("all").onchange=()=>{
    const all=el("all").checked; selected.clear(); if(all) for(const c of visible)if(allowed(c,"start")||allowed(c,"stop")||allowed(c,"remove"))selected.add(c.id); render();
  };
  for(const b of root.querySelectorAll("[data-act]"))b.onclick=()=>{
    action=b.dataset.act;
    const chosen=b.closest("#fleet-single")?[current]:visible.filter(c=>selected.has(c.id));
    pending=chosen.filter(c=>allowed(c,action));
    if(!pending.length)return;
    el("title").textContent=actions[action]+" "+pending.length+" 个容器";
    el("warn").textContent=(action==="start"?"将依次启动以下容器。":action==="remove"?"将永久移除以下已停止的容器（数据卷与宿主机挂载目录均会保留；运行中容器需先停止）。":"操作会中断以下容器的服务。")+(pending.length<chosen.length?" 已排除 "+(chosen.length-pending.length)+" 个状态不适用的容器。":"");
    el("progress").replaceChildren();
    for(const c of pending)make(el("progress"),"div",c.name+" · 等待确认");
    el("result").textContent="";
    el("cancel").textContent="取消";
    el("go").hidden=false;
    modal.showModal();
  };
  const aiDiagBtn=document.getElementById("fleet-ai-diag");
  if(aiDiagBtn)aiDiagBtn.onclick=()=>{
    if(!current)return;
    const ports=(current.ports||[]).join(", ")||"无";
    const prompt=[
      `请协助排查容器 ${current.name} 的运行状态与潜在风险，并给出针对性检查命令：`,
      "",
      `- 容器名称：${current.name}`,
      `- 镜像版本：${current.image||"未知"}`,
      `- 运行状态：${current.state||"未知"} (${current.status||""})`,
      `- 健康检查：${current.health||"未配置"}`,
      `- 所属项目：${current.project||"独立容器"}`,
      `- 端口映射：${ports}`,
      "",
      "请结合上述信息评估常见问题并给出排查步骤或配置优化建议。"
    ].join("\n");
    try{sessionStorage.setItem("dm-ai-prefill",prompt)}catch{}
    location.href="/ai";
  };
  let batchPollTimer=null;
  let activeJobId="";
  let submitting=false;
  const refreshFleetList=async()=>{
    try{
      const r=await fetch("/docker/containers/list",{cache:"no-store",signal:AbortSignal.timeout(10000)});
      if(!r.ok)throw Error();
      items=await r.json();
      el("message").textContent="";
    }catch{el("message").textContent="容器列表未能刷新，请手动刷新。"}
    finally{
      if(current) current={id:current.id};
      reset();
    }
  };
  const renderBatchJob=job=>{
    if(!job||!job.id)return;
    activeJobId=job.id;
    const actLabel=job.action_label||actions[job.action]||actions[action]||"操作";
    el("title").textContent=actLabel+" "+(job.total||0)+" 个容器";
    el("go").hidden=true;
    el("progress").replaceChildren();
    for(const it of (job.items||[])){
      const row=make(el("progress"),"div",it.name+" · "+(it.message||"等待中"));
      if(it.status==="error")row.className="fleet-error";
    }
    if(job.state==="running"){
      busy=true;
      el("result").textContent="正在后台执行 "+actLabel+" · "+(job.done||0)+" / "+(job.total||0)+"（可关闭窗口，进度将保留在右下角）";
      el("cancel").disabled=false;
      el("cancel").textContent="后台运行";
    }else{
      busy=false;
      el("result").textContent="完成 "+(job.done||0)+" / "+(job.total||0)+" · 成功 "+(job.ok||0)+" · 需核对 "+(job.failed||0);
      el("cancel").disabled=false;
      el("cancel").textContent="完成";
    }
  };
  const stopBatchPoll=()=>{if(batchPollTimer){clearTimeout(batchPollTimer);batchPollTimer=null;}};
  const pollBatchModal=async()=>{
    stopBatchPoll();
    try{
      const r=await fetch("/docker/containers/batch/status",{cache:"no-store",signal:AbortSignal.timeout(8000)});
      if(!r.ok)return;
      const job=await r.json();
      if(!job||!job.id)return;
      if(modal.open)renderBatchJob(job);
      if(window.dmTaskMonitor&&window.dmTaskMonitor.updateContainerAction)window.dmTaskMonitor.updateContainerAction(job);
      if(job.state==="running"){
        if(modal.open)batchPollTimer=setTimeout(pollBatchModal,700);
      }else{
        busy=false;
        if(job.action==="remove"&&current&&(job.items||[]).some(it=>it.id===current.id&&it.status==="ok"))current=null;
        await refreshFleetList();
      }
    }catch{
      if(modal.open&&busy)batchPollTimer=setTimeout(pollBatchModal,2000);
    }
  };
  window.dmOpenContainerJobModal=async()=>{
    try{
      const r=await fetch("/docker/containers/batch/status",{cache:"no-store",signal:AbortSignal.timeout(8000)});
      if(!r.ok)return;
      const job=await r.json();
      if(!job||!job.id)return;
      el("warn").textContent="后台任务正在运行，关闭弹窗不会中断执行。";
      renderBatchJob(job);
      if(!modal.open)modal.showModal();
      if(job.state==="running")pollBatchModal();
    }catch{}
  };
  window.addEventListener("dm-container-action-done",e=>{
    const job=e.detail;
    if(!job||job.state!=="running")busy=false;
    if(job&&job.action==="remove"&&current&&(job.items||[]).some(it=>it.id===current.id&&it.status==="ok"))current=null;
    if(modal.open&&job&&job.id===activeJobId)renderBatchJob(job);
    refreshFleetList();
  });
  el("cancel").onclick=()=>{
    stopBatchPoll();
    modal.close();
    if(busy&&window.dmTaskMonitor&&window.dmTaskMonitor.poll)window.dmTaskMonitor.poll();
  };
  modal.addEventListener("close",()=>{
    stopBatchPoll();
    if(busy&&window.dmTaskMonitor&&window.dmTaskMonitor.poll)window.dmTaskMonitor.poll();
    if(document.activeElement===document.body){
      (el("list").querySelector('.instance-trigger[aria-pressed="true"]')||input).focus();
    }
  });
  el("go").onclick=async()=>{
    if(submitting)return;
    submitting=true;
    busy=true;el("go").hidden=true;
    el("cancel").disabled=false;
    el("cancel").textContent="后台运行";
    el("result").textContent="正在提交后台 "+actions[action]+" 任务…";
    el("result").tabIndex=-1;
    el("result").focus();
    try{
      const payload=pending.map(c=>({id:c.id,name:c.name,state:c.state}));
      const r=await fetch("/docker/containers/batch/"+action,{
        method:"POST",
        headers:{"X-Requested-With":"XMLHttpRequest"},
        signal:AbortSignal.timeout(15000),
        body:new URLSearchParams({csrf:root.dataset.csrf,items:JSON.stringify(payload)}),
      });
      const data=await r.json().catch(()=>({}));
      if(!r.ok){
        if(r.status===409&&data.job){
          renderBatchJob(data.job);
          pollBatchModal();
          return;
        }
        throw Error(data.message||"提交失败");
      }
      renderBatchJob(data);
      if(window.dmTaskMonitor){
        if(window.dmTaskMonitor.updateContainerAction)window.dmTaskMonitor.updateContainerAction(data);
        if(window.dmTaskMonitor.ping)window.dmTaskMonitor.ping();
      }
      pollBatchModal();
    }catch(err){
      busy=false;
      el("go").hidden=false;
      el("result").textContent="提交失败："+(err.message||"请稍后重试");
      el("cancel").disabled=false;
      el("cancel").textContent="关闭";
    }finally{
      submitting=false;
    }
  };

  // === Rounds 45–46: Container Edit/Diff/Rollback, Clone & Compose Export ===
  const editModal=el("edit-modal"), editForm=el("edit-form"), editDiff=el("edit-diff"), editStatus=el("edit-status"), editApply=el("edit-apply");
  const editPreview=el("edit-preview"), editComposeBanner=el("edit-compose-banner"), editComposeName=el("edit-compose-name"), editComposeLink=el("edit-compose-link");
  let editToken="";
  const setEditDisabled=disabled=>{
    if(!editForm)return;
    for(const ctrl of editForm.querySelectorAll("input,select,textarea,#fleet-edit-rand-ports")) ctrl.disabled=disabled;
  };
  if(el("edit")&&editModal&&editForm){
    el("edit").onclick=async()=>{
      if(!current||current.protected)return;
      editToken=""; editDiff.hidden=true; editDiff.replaceChildren(); editApply.hidden=true;
      if(editComposeBanner) editComposeBanner.hidden=true;
      if(editPreview) editPreview.hidden=false;
      setEditDisabled(false);
      editStatus.textContent="正在读取当前配置…";
      editModal.showModal();
      try{
        const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/edit",{cache:"no-store"});
        const d=await r.json();
        if(!r.ok)throw Error(d.message||"读取失败");
        const s=d.spec;
        editForm.elements.image.value=s.image||"";
        editForm.elements.network_mode.value=s.network_mode||"";
        editForm.elements.restart_policy.value=s.restart_policy||"no";
        editForm.elements.cpu_cores.value=s.cpu_cores??"";
        editForm.elements.memory_mb.value=s.memory_mb??"";
        editForm.elements.cmd.value=s.cmd||"";
        editForm.elements.ports.value=(s.ports||[]).join("\n");
        editForm.elements.mounts.value=(s.mounts||[]).join("\n");
        editForm.elements.env.value=(s.env||[]).join("\n");
        if(d.compose_project){
          if(editComposeName) editComposeName.textContent=d.compose_project;
          if(editComposeLink) editComposeLink.href=d.compose_url||("/workbench/project/"+encodeURIComponent(d.compose_project)+"?tab=compose");
          if(editComposeBanner) editComposeBanner.hidden=false;
          if(editPreview) editPreview.hidden=true;
          setEditDisabled(true);
          editStatus.textContent="该容器由 Compose 项目托管，请点击上方按钮前往 Compose 页面修改并一键重新部署。";
        }else{
          editStatus.textContent="修改后请先点击「预览差异」。";
        }
      }catch(err){editStatus.textContent=err.message||"暂时无法读取配置";}
    };
    el("edit-cancel").onclick=()=>editModal.close();
    const randPortsBtn=el("edit-rand-ports");
    if(randPortsBtn){
      randPortsBtn.onclick=async()=>{
        const lines=editForm.elements.ports.value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
        if(!lines.length){editStatus.textContent="当前没有可替换的端口映射行。";return;}
        randPortsBtn.disabled=true;
        try{
          const r=await fetch("/api/ports/random",{
            method:"POST",
            headers:{"Content-Type":"application/json","X-Requested-With":"XMLHttpRequest","X-CSRF-Token":root.dataset.csrf},
            body:JSON.stringify({csrf:root.dataset.csrf,count:lines.length}),
          });
          const d=await r.json().catch(()=>({}));
          if(!r.ok||!d.ok||!Array.isArray(d.ports))throw Error(d.message||"随机分配失败");
          const parsePortLine=line=>{
            let m=line.match(/^(\[[^\]]+\]):(\d+):([^:\s]+)$/);
            if(m)return {hip:m[1],hp:m[2],cp:m[3]};
            m=line.match(/^:::(\d+):([^:\s]+)$/);
            if(m)return {hip:"[::]",hp:m[1],cp:m[2]};
            const parts=line.split(":");
            if(parts.length===2&&/^\d+$/.test(parts[0]))return {hip:"",hp:parts[0],cp:parts[1]};
            if(parts.length===3&&/^\d+$/.test(parts[1]))return {hip:parts[0],hp:parts[1],cp:parts[2]};
            return null;
          };
          const parsed=lines.map(parsePortLine);
          const pairMap=new Map();
          let nextIdx=0;
          const updated=lines.map((line,idx)=>{
            const info=parsed[idx];
            if(!info)return line;
            const pairKey=info.hp+"|"+info.cp;
            let newHp=pairMap.get(pairKey);
            if(!newHp){
              newHp=String(d.ports[nextIdx++]||"");
              if(!newHp)return line;
              pairMap.set(pairKey,newHp);
            }
            return info.hip?(info.hip+":"+newHp+":"+info.cp):(newHp+":"+info.cp);
          });
          editForm.elements.ports.value=updated.join("\n");
          editToken=""; editApply.hidden=true;
          editStatus.textContent="已从空闲安全端口随机替换宿主机端口，请点击「预览差异」确认。";
        }catch(err){editStatus.textContent=err.message||"随机端口分配失败";}
        finally{randPortsBtn.disabled=false;}
      };
    }
    const collectPayload=()=>({
      csrf:root.dataset.csrf,
      image:editForm.elements.image.value,
      network_mode:editForm.elements.network_mode.value,
      restart_policy:editForm.elements.restart_policy.value,
      cpu_cores:editForm.elements.cpu_cores.value,
      memory_mb:editForm.elements.memory_mb.value,
      cmd:editForm.elements.cmd.value,
      ports:editForm.elements.ports.value,
      mounts:editForm.elements.mounts.value,
      env:editForm.elements.env.value,
    });
    editForm.onsubmit=async e=>{
      e.preventDefault();
      editToken=""; editApply.hidden=true; editDiff.hidden=true; editStatus.textContent="正在校验并生成变更差异…";
      try{
        const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/edit/preview",{
          method:"POST",headers:{"Content-Type":"application/json","X-Requested-With":"XMLHttpRequest","X-CSRF-Token":root.dataset.csrf},
          body:JSON.stringify(collectPayload()),
        });
        const d=await r.json();
        if(!r.ok)throw Error(d.message||"预览失败");
        editToken=d.token;
        editDiff.replaceChildren();
        if(!d.changes.length){make(editDiff,"p","未检测到配置变化。");}
        else{
          for(const ch of d.changes){
            const row=make(editDiff,"div","","fleet-diff-row");
            make(row,"b",ch.field);
            make(row,"span",ch.before+" → "+ch.after);
          }
        }
        editDiff.hidden=false;
        editApply.hidden=false;
        editStatus.textContent="预览就绪（15 分钟内有效）。确认后将备份原容器再重建。";
      }catch(err){editStatus.textContent=err.message||"预览失败";}
    };
    editApply.onclick=async()=>{
      if(!editToken||!current)return;
      editApply.disabled=true; editStatus.textContent="正在备份并重建容器（失败将自动回滚）…";
      try{
        const body=Object.assign(collectPayload(),{token:editToken});
        const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/edit/apply",{
          method:"POST",headers:{"Content-Type":"application/json","X-Requested-With":"XMLHttpRequest","X-CSRF-Token":root.dataset.csrf},
          body:JSON.stringify(body),
        });
        const d=await r.json();
        if(!r.ok)throw Error(d.message||"重建失败");
        editStatus.textContent=d.message;
        window.dmToast?.(d.message,"success");
        setTimeout(()=>location.reload(),900);
      }catch(err){editStatus.textContent=err.message||"重建失败";}
      finally{editApply.disabled=false;}
    };
  }
  const cloneModal=el("clone-modal"), cloneForm=el("clone-form"), cloneStatus=el("fleet-clone-status")||document.getElementById("fleet-clone-status");
  if(el("clone")&&cloneModal&&cloneForm){
    el("clone").onclick=()=>{
      if(!current)return;
      cloneForm.reset();
      cloneForm.elements.name.value=current.name+"-copy";
      cloneStatus.textContent="";
      cloneModal.showModal();
    };
    el("clone-cancel").onclick=()=>cloneModal.close();
    cloneForm.onsubmit=async e=>{
      e.preventDefault();
      cloneStatus.textContent="正在克隆容器…";
      try{
        const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/clone",{
          method:"POST",headers:{"Content-Type":"application/json","X-Requested-With":"XMLHttpRequest","X-CSRF-Token":root.dataset.csrf},
          body:JSON.stringify({csrf:root.dataset.csrf,name:cloneForm.elements.name.value,keep_ports:cloneForm.elements.keep_ports.checked}),
        });
        const d=await r.json();
        if(!r.ok)throw Error(d.message||"克隆失败");
        cloneStatus.textContent=d.message;
        window.dmToast?.(d.message,"success");
        setTimeout(()=>location.reload(),900);
      }catch(err){cloneStatus.textContent=err.message||"克隆失败";}
    };
  }
  const composeModal=el("compose-modal");
  if(el("compose")&&composeModal){
    el("compose").onclick=async()=>{
      if(!current)return;
      const pre=el("compose-yaml"), dl=el("compose-dl");
      pre.textContent="正在生成 Compose YAML…";
      dl.href="/docker/containers/"+encodeURIComponent(current.id)+"/compose?download=1";
      composeModal.showModal();
      try{
        const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/compose",{cache:"no-store"});
        const d=await r.json();
        pre.textContent=r.ok?d.yaml:(d.message||"导出失败");
      }catch{pre.textContent="导出失败";}
    };
    el("fleet-compose-copy")?.addEventListener("click",async()=>{});
    el("compose-copy").onclick=async()=>{
      try{await navigator.clipboard.writeText(el("compose-yaml").textContent);window.dmToast?.("已复制 Compose YAML","success");}
      catch{window.dmToast?.("复制失败，请手动复制","error");}
    };
    el("compose-close").onclick=()=>composeModal.close();
  }

  render();

  const renameModal=el("rename-modal"), renameForm=el("rename-form"), renameStatus=el("rename-status"), renameOrig=el("rename-orig");
  const renameComposeHint=el("rename-compose-hint"), renameSuggestWrap=el("rename-suggest-wrap"), renameSuggestBtn=el("rename-suggest");
  function suggestCleanName(name){
    if(!name)return "";
    let m=name.match(/^center-([a-zA-Z0-9_.-]+)-\1-\d+$/);
    if(m&&m[1]!==name)return m[1];
    m=name.match(/^center-[a-zA-Z0-9_.-]+-([a-zA-Z0-9_.-]+)-\d+$/);
    if(m&&m[1]!==name)return m[1];
    m=name.match(/^([a-zA-Z0-9_.-]+)-\d+$/);
    if(m&&m[1]!==name)return m[1];
    return "";
  }
  function openRenameModal(){
    if(!current||current.protected||!renameModal||!renameForm)return;
    renameForm.reset();
    if(renameOrig)renameOrig.textContent=current.name;
    if(renameComposeHint)renameComposeHint.hidden=!current.project;
    renameForm.elements.name.value=current.name;
    if(renameStatus)renameStatus.textContent="";
    const sug=suggestCleanName(current.name);
    if(renameSuggestWrap&&renameSuggestBtn){
      if(sug){
        renameSuggestBtn.textContent="一键简化为："+sug;
        renameSuggestBtn.onclick=()=>{renameForm.elements.name.value=sug;renameForm.elements.name.focus();};
        renameSuggestWrap.hidden=false;
      }else{
        renameSuggestWrap.hidden=true;
      }
    }
    renameModal.showModal();
    setTimeout(()=>{renameForm.elements.name.focus();renameForm.elements.name.select();},0);
  }
  if(el("rename"))el("rename").onclick=openRenameModal;
  if(renameModal&&renameForm){
    el("rename-cancel").onclick=()=>renameModal.close();
    renameForm.onsubmit=async e=>{
      e.preventDefault();
      if(!current)return;
      const nextName=renameForm.elements.name.value.trim();
      const btn=el("rename-submit");
      if(btn)btn.disabled=true;
      if(renameStatus)renameStatus.textContent="正在重命名容器…";
      try{
        const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/rename",{
          method:"POST",headers:{"Content-Type":"application/json","X-Requested-With":"XMLHttpRequest","X-CSRF-Token":root.dataset.csrf},
          body:JSON.stringify({csrf:root.dataset.csrf,name:nextName}),
        });
        const d=await r.json().catch(()=>({}));
        if(!r.ok)throw Error(d.message||"重命名失败");
        current.name=d.name;
        current.display_name=current.alias||d.name;
        const found=items.find(x=>x.id===current.id);
        if(found){found.name=d.name;found.display_name=found.alias||d.name;}
        window.dmToast?.(d.message||("已重命名为 "+d.name),"success");
        renameModal.close();
        render();
        show(found||current);
      }catch(err){if(renameStatus)renameStatus.textContent=err.message||"重命名失败";}
      finally{if(btn)btn.disabled=false;}
    };
  }

  const metaModal=el("meta-modal"), metaForm=el("meta-form"), metaStatus=el("meta-status"), metaOrig=el("meta-orig");
  if(el("meta-btn")&&metaModal&&metaForm){
    el("meta-btn").onclick=()=>{
      if(!current)return;
      metaOrig.textContent=current.name;
      metaForm.elements.alias.value=current.alias||"";
      metaForm.elements.note.value=current.note||"";
      metaStatus.textContent="";
      metaModal.showModal();
      metaForm.elements.alias.focus();
    };
    el("meta-cancel").onclick=()=>metaModal.close();
    el("meta-clear").onclick=()=>{metaForm.elements.alias.value="";metaForm.elements.note.value="";};
    metaForm.onsubmit=async e=>{
      e.preventDefault();
      if(!current)return;
      metaStatus.textContent="正在保存…";
      const body=new URLSearchParams({
        csrf:root.dataset.csrf||"",
        name:current.name,
        alias:metaForm.elements.alias.value.trim(),
        note:metaForm.elements.note.value.trim(),
      });
      try{
        const res=await fetch("/docker/containers/meta",{method:"POST",body});
        const d=await res.json().catch(()=>({}));
        if(!res.ok){metaStatus.textContent=d.message||("保存失败 (HTTP "+res.status+")");return;}
        current.alias=d.alias||"";
        current.note=d.note||"";
        current.display_name=current.alias||current.name;
        metaModal.close();
        el("message").textContent=d.message||"容器别名与备注已保存";
        render();
      }catch{
        metaStatus.textContent="网络异常，保存失败";
      }
    };
  }

  // === v2.37.0 M1: Guarded Container File Browser ===
  const filesModal=el("files-modal"), filesNav=el("files-nav"), filesPath=el("files-path");
  const filesUp=el("files-up"), filesRefresh=el("files-refresh"), filesList=el("files-list");
  const filesStatus=el("files-status"), filesUpload=el("files-upload"), filesInput=el("files-input");
  const filesUploadName=el("files-upload-name"), filesUploadBtn=el("files-upload-btn");
  const filesPreview=el("files-preview"), filesPreviewName=el("files-preview-name");
  const filesPreviewNote=el("files-preview-note"), filesCode=el("files-code"), filesDl=el("files-dl");
  let filesDir="/", filesParent="", filesCtrl=null;
  const fmtFileSize=n=>{
    const num=Number(n||0);
    if(num>=1048576)return (num/1048576).toFixed(2)+" MiB";
    if(num>=1024)return (num/1024).toFixed(1)+" KiB";
    return num+" B";
  };
  async function previewContainerFile(path){
    if(!current)return;
    filesPreview.hidden=false;
    filesPreviewName.textContent=path;
    filesPreviewNote.hidden=true;
    filesCode.textContent="正在读取文件预览…";
    filesDl.href="/docker/containers/"+encodeURIComponent(current.id)+"/files/download?path="+encodeURIComponent(path);
    try{
      const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/files/preview?path="+encodeURIComponent(path),{cache:"no-store"});
      const d=await r.json().catch(()=>({}));
      if(!r.ok)throw Error(d.message||"预览失败");
      if(d.message){
        filesPreviewNote.textContent=d.message;
        filesPreviewNote.hidden=false;
      }
      filesCode.textContent=d.binary?"（二进制文件，请点击右上角「下载文件」）":(d.content||"（空文件）");
    }catch(err){
      filesCode.textContent="无法预览："+(err.message||"读取失败");
    }
  }
  async function loadContainerDir(path, allowFileFallback=false){
    if(!current)return;
    filesCtrl?.abort();
    const ctrl=filesCtrl=new AbortController();
    filesStatus.textContent="正在读取 "+path+" …";
    filesList.replaceChildren();
    try{
      const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/files?path="+encodeURIComponent(path),{cache:"no-store",signal:ctrl.signal});
      const d=await r.json().catch(()=>({}));
      if(!r.ok){
        if(allowFileFallback&&r.status===400&&String(d.message||"").includes("不是目录")){
          filesStatus.textContent="目标为文件，已打开只读预览。";
          await previewContainerFile(path);
          return;
        }
        throw Error(d.message||"无法读取目录");
      }
      if(ctrl!==filesCtrl)return;
      filesDir=d.path||"/";
      filesParent=d.parent||"";
      filesPath.value=filesDir;
      filesUp.disabled=!filesParent;
      if(filesUpload){
        filesUpload.hidden=!d.can_upload;
      }
      const entries=d.entries||[];
      if(!entries.length){
        make(filesList,"p",d.message||(d.running?"此目录为空。":"容器未运行，请输入已知绝对路径直接预览或下载文件。"),"fleet-files-empty");
      }else{
        for(const item of entries){
          const row=make(filesList,"div","","fleet-files-row");
          const nameWrap=make(row,"div","","fleet-files-name");
          const icon=item.type==="dir"?"📁":item.type==="symlink"?"🔗":item.type==="file"?"📄":"⚙️";
          make(nameWrap,"span",icon,"fleet-files-icon");
          if(item.blocked){
            make(nameWrap,"span",item.name,"is-blocked").title="受保护路径，禁止访问";
          }else if(item.type==="dir"){
            const btn=make(nameWrap,"button",item.name,"fleet-files-link");
            btn.type="button";
            btn.onclick=()=>loadContainerDir(item.path,false);
          }else if(item.type==="file"){
            const btn=make(nameWrap,"button",item.name,"fleet-files-link");
            btn.type="button";
            btn.onclick=()=>previewContainerFile(item.path);
          }else{
            const span=make(nameWrap,"span",item.name+(item.link_target?" → "+item.link_target:""),"is-symlink");
            span.title="不自动跟随符号链接或特殊设备文件";
          }
          make(row,"span",item.type==="file"?fmtFileSize(item.size):item.type,"fleet-files-meta");
          make(row,"span",item.mode||"—","fleet-files-meta");
          make(row,"span",item.mtime||"—","fleet-files-meta");
          const acts=make(row,"div","","fleet-files-acts");
          if(!item.blocked&&item.type==="file"){
            const pbtn=make(acts,"button","预览");
            pbtn.type="button";
            pbtn.onclick=()=>previewContainerFile(item.path);
            const dl=make(acts,"a","下载","btn");
            dl.href="/docker/containers/"+encodeURIComponent(current.id)+"/files/download?path="+encodeURIComponent(item.path);
            dl.setAttribute("download",item.name);
          }else if(item.blocked){
            make(acts,"small","受保护");
          }
        }
      }
      const parts=[`当前目录：${filesDir}`,`共 ${entries.length} 项`];
      if(d.truncated)parts.push("已截断前 500 项");
      if(d.readonly_rootfs)parts.push("只读根文件系统");
      if(d.message)parts.push(d.message);
      filesStatus.textContent=parts.join(" · ");
    }catch(err){
      if(ctrl===filesCtrl)filesStatus.textContent=err.message||"读取失败";
    }
  }
  if(el("files")&&filesModal){
    el("files").onclick=()=>{
      if(!current||current.protected)return;
      el("files-title").textContent="容器文件浏览 · "+current.name;
      filesPreview.hidden=true;
      filesCode.textContent="";
      filesUpload?.reset();
      filesDir="/";
      filesPath.value="/";
      filesModal.showModal();
      loadContainerDir("/",false);
    };
    el("files-close").onclick=()=>{filesCtrl?.abort();filesModal.close();};
    el("files-preview-close").onclick=()=>{filesPreview.hidden=true;};
    filesUp.onclick=()=>{if(filesParent)loadContainerDir(filesParent,false);};
    filesRefresh.onclick=()=>loadContainerDir(filesDir,false);
    filesNav.onsubmit=e=>{
      e.preventDefault();
      const target=filesPath.value.trim()||"/";
      loadContainerDir(target,true);
    };
    filesUpload?.addEventListener("submit",async e=>{
      e.preventDefault();
      if(!current||!filesInput.files?.length)return;
      const fd=new FormData();
      fd.append("csrf",root.dataset.csrf||"");
      fd.append("dir",filesDir);
      fd.append("file",filesInput.files[0]);
      if(filesUploadName.value.trim())fd.append("filename",filesUploadName.value.trim());
      filesUploadBtn.disabled=true;
      filesStatus.textContent="正在上传文件…";
      try{
        const r=await fetch("/docker/containers/"+encodeURIComponent(current.id)+"/files/upload",{
          method:"POST",
          headers:{"X-Requested-With":"XMLHttpRequest","X-CSRF-Token":root.dataset.csrf||""},
          body:fd,
        });
        const d=await r.json().catch(()=>({}));
        if(!r.ok)throw Error(d.message||"上传失败");
        window.dmToast?.(d.message||"上传成功","success");
        filesUpload.reset();
        await loadContainerDir(filesDir,false);
      }catch(err){
        filesStatus.textContent=err.message||"上传失败";
      }finally{
        filesUploadBtn.disabled=false;
      }
    });
  }
})();

