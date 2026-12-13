"use strict";
(()=>{
  const root=document.getElementById("fleet");
  const el=id=>document.getElementById("fleet-"+id);
  const input=root.querySelector("input"), group=root.querySelector("select"), trait=el("trait"), clearBtn=el("clear");
  const labels={running:"运行中",paused:"暂停中",exited:"已停止",dead:"失效",created:"已创建",restarting:"重启中",removing:"移除中"};
  const actions={start:"启动",stop:"停止",restart:"重启"};
  const selected=new Set(), modal=el("modal");
  let items=JSON.parse(root.dataset.rows), current, visible=[], pending=[], action, busy=false;
  let state=new URLSearchParams(location.search).get("state")||"";
  const eventId=new URLSearchParams(location.search).get("event");
  if(eventId){
    const match=items.find(c=>c.id===eventId);
    input.value=eventId;
    if(!match)el("message").textContent="原事件容器已不存在或不可见，请清空搜索查看其他容器。";
  }
  const tabs=[...root.querySelectorAll("[data-status]")];
  if(!tabs.some(t=>t.dataset.status===state))state="";
  function make(parent,tag,text,cls) {
    const node=document.createElement(tag);
    node.textContent=text;
    if(cls) node.className=cls;
    parent.append(node);
    return node;
  }
  const category=c=>c.state==="running"?"running":["dead","exited"].includes(c.state)?"stopped":"other";
  const allowed=(c,act)=>!c.protected&&(act==="start"?["created","exited"].includes(c.state):c.state==="running");
  const base=c=>"/workbench/project/"+encodeURIComponent(c.project);
  const endpoint=c=>base(c)+"/containers/"+encodeURIComponent(c.id);
  function refreshSelection(){
    const eligible=visible.filter(c=>allowed(c,"start")||allowed(c,"stop"));
    el("all").checked=!!eligible.length&&eligible.every(c=>selected.has(c.id));
    el("all").indeterminate=!!selected.size&&!el("all").checked;
    el("all").disabled=!eligible.length;
    el("count").textContent=visible.length+" 项 · 已选 "+selected.size;
    for(const b of el("batch").querySelectorAll("button"))b.disabled=!eligible.some(c=>selected.has(c.id)&&allowed(c,b.dataset.act));
  }
  function render(){
    const previous=group.value;
    group.replaceChildren(new Option("全部项目",""));
    for(const project of [...new Set(items.map(c=>c.project))].sort())group.add(new Option(project,project));
    group.value=previous;
    const q=input.value.trim().toLowerCase();
    const tv=trait?trait.value:"";
    const matchTrait=c=>!tv||(tv==="unhealthy"?(c.health==="unhealthy"||c.health==="starting"||c.state==="restarting"||c.state==="dead"):tv==="ports"?(c.ports&&c.ports.length>0):tv==="protected"?!!c.protected:true);
    const subset=items.filter(c=>(!group.value||group.value===c.project)&&matchTrait(c)&&[c.name,c.id,c.image,c.project,...c.ports].join(" ").toLowerCase().includes(q));
    if(clearBtn)clearBtn.hidden=!(q||group.value||tv||state);
    for(const t of tabs){
      t.setAttribute("aria-pressed",String(t.dataset.status===state));
      t.querySelector("strong").textContent=subset.filter(c=>!t.dataset.status||category(c)===t.dataset.status).length;
    }
    visible=subset.filter(c=>!state||category(c)===state);
    const list=el("list");
    list.replaceChildren();
    if(!visible.length)make(list,"p","暂无匹配容器");
    for(const c of visible){
      const row=make(list,"div","","fleet-row");
      const check=make(row,"input","");
      check.type="checkbox";
      check.setAttribute("aria-label","选择 "+c.name);
      check.disabled=!allowed(c,"start")&&!allowed(c,"stop");
      check.checked=selected.has(c.id);
      check.onchange=()=>{if(check.checked)selected.add(c.id);else selected.delete(c.id);refreshSelection()};
      const btn=make(row,"button","");
      make(btn,"b",c.name);
      make(btn,"small",c.image);
      make(btn,"span",labels[c.state]||c.state,"fleet-pill "+category(c));
      if(c.health==="unhealthy"||c.health==="starting")make(btn,"span",c.health==="unhealthy"?"健康异常":"启动检查","fleet-health "+c.health);
      make(btn,"small",c.protected?"面板自身 · 已保护":c.ports[0]||c.project);
      btn.onclick=()=>{show(c);if(matchMedia("(max-width:980px)").matches){
        el("back").focus({preventScroll:true});
        el("detail").scrollIntoView({block:"start"});
      }};
    }
    refreshSelection();
    show(visible.find(c=>c.id===current?.id)||visible[0]);
  }
  el("back").onclick=()=>{
    const trigger=el("list").querySelector('button[aria-pressed="true"]')||input;
    trigger.focus({preventScroll:true});
    trigger.scrollIntoView({block:"center"});
  };
  function show(c){
    const changed=c?.id!==current?.id||c?.state!==current?.state;
    current=c;
    [...el("list").querySelectorAll("button")].forEach((b,i)=>b.setAttribute("aria-pressed",String(visible[i]===c)));
    el("detail").hidden=!c;
    if(changed){last=null;history=[];el("metrics").replaceChildren()}
    if(!c)return;
    const head=el("head"),info=el("info");
    head.replaceChildren();info.replaceChildren();
    make(head,"h2",c.name);make(head,"small",c.id.slice(0,12)+" · "+(labels[c.state]||c.state)+(c.health?" · "+c.health:""));
    el("project").href=base(c);
    el("logs").href=base(c)+"?tab=logs&container="+encodeURIComponent(c.name);
    if(el("export-logs")){el("export-logs").href="/docker/containers/"+encodeURIComponent(c.id)+"/logs/export?tail=500";el("export-logs").setAttribute("download",c.name+"-logs.txt");}
    const terminal=el("terminal");
    terminal.disabled=!allowed(c,"stop");
    terminal.dataset.terminalUrl=endpoint(c)+"/terminal";
    terminal.dataset.terminalName=c.name;
    for(const b of el("single").querySelectorAll("button")) b.disabled=!allowed(c,b.dataset.act);
    if(c.protected)make(info,"p","当前面板由宿主机管理，已禁用启停和终端。");
    for(const [k,v] of [["镜像",[c.image]],["项目",[c.project]],["创建时间",[c.created]],["端口映射",c.ports],["网络",c.networks],["挂载目录",c.mounts]]){
      make(info,"small",k);make(info,"div",v.join("\n")||"—");
    }
    el("metrics").hidden=c.state!=="running";
    if(changed&&c.state==="running")measure();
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
    const all=el("all").checked; selected.clear(); if(all) for(const c of visible)if(allowed(c,"start")||allowed(c,"stop"))selected.add(c.id); render();
  };
  for(const b of root.querySelectorAll("[data-act]"))b.onclick=()=>{
    action=b.dataset.act;
    const chosen=b.closest("#fleet-single")?[current]:visible.filter(c=>selected.has(c.id));
    pending=chosen.filter(c=>allowed(c,action));
    if(!pending.length)return;
    el("title").textContent=actions[action]+" "+pending.length+" 个容器";
    el("warn").textContent=(action==="start"?"将依次启动以下容器。":"操作会中断以下容器的服务。")+(pending.length<chosen.length?" 已排除 "+(chosen.length-pending.length)+" 个状态不适用的容器。":"");
    el("progress").replaceChildren();
    for(const c of pending)make(el("progress"),"div",c.name+" · 等待确认");
    el("result").textContent="";
    el("cancel").textContent="取消";
    el("go").hidden=false;
    modal.showModal();
  };
  el("cancel").onclick=()=>modal.close();
  modal.addEventListener("close",()=>{
    if(document.activeElement===document.body){
      (el("list").querySelector('button[aria-pressed="true"]')||input).focus();
    }
  });
  modal.oncancel=e=>{if(busy)e.preventDefault()};
  el("go").onclick=async()=>{
    if(busy)return;
    busy=true;el("cancel").disabled=true;el("go").hidden=true;
    el("result").textContent="正在执行 "+actions[action]+" · 0 / "+pending.length;
    el("result").tabIndex=-1;
    el("result").focus();
    let ok=0;
    for(const [index,c] of pending.entries()){
      const row=el("progress").children[index];
      row.textContent=c.name+" · 执行中…";
      row.scrollIntoView({block:"nearest"});
      try{
        const r=await fetch("/containers/"+action,{method:"POST",headers:{"X-Requested-With":"XMLHttpRequest"},signal:AbortSignal.timeout(60000),
          body:new URLSearchParams({csrf:root.dataset.csrf,name:c.name,expected_id:c.id,expected_state:c.state})});
        const data=await r.json();
        if(!r.ok||data.id!==c.id)throw Error(data.message||"请核对状态");
        c.state=data.state;
        if(c.state!==(action==="stop"?"exited":"running"))throw Error("当前状态 "+(labels[c.state]||c.state)+"，请查看日志");
        ok++;row.textContent=c.name+" · "+actions[action]+"成功";
      }catch(err){row.textContent=c.name+" · "+(err.name==="Error"?err.message:"结果未知，请刷新核对");row.className="fleet-error"}
      el("result").textContent="完成 "+(index+1)+" / "+pending.length+" · 成功 "+ok+" · 需核对 "+(index+1-ok);
    }
    try{
      const r=await fetch("/docker/containers/list",{cache:"no-store",signal:AbortSignal.timeout(10000)});
      if(!r.ok)throw Error();
      items=await r.json();
      el("message").textContent="";
    }catch{el("message").textContent="容器列表未能刷新，请手动刷新。"}
    finally{
      busy=false;
      el("cancel").disabled=false;
      el("cancel").textContent="完成";
      // Keep the selected container but restart sampling after a lifecycle change.
      if(current) current={id:current.id};
      reset();
      el("cancel").focus();
    }
  };
  render();
})();

