"use strict";
(()=>{
  const by=id=>document.getElementById(id);
  const metrics=["cpu","memory","disk"];
  const fmt=(value)=>Number.isFinite(value)?value.toFixed(1)+"%":"—";
  const fmtRate=b=>!Number.isFinite(b)?"—":b>=1073741824?(b/1073741824).toFixed(2)+" GiB/s":b>=1048576?(b/1048576).toFixed(2)+" MiB/s":b>=1024?(b/1024).toFixed(1)+" KiB/s":Math.round(b)+" B/s";
  const clock=(t,day=false)=>new Date(t*1000).toLocaleString("zh-CN",day?
    {month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"}:{hour:"2-digit",minute:"2-digit",second:"2-digit"});
  let windowKey="live", request, snapshot, history, fleet=JSON.parse(by("host-alerts").dataset.fleet);
  let fleetError=false, metricError=false, fetching=false, lastHistory=0;

  function chart(node,i,data){
    const {points,seconds,step,now}=data;
    const svg=node.querySelector("svg"),tip=node.querySelector(".tip"),hint=node.querySelector(".chart-hint");
    const samples=points.filter(v=>Number.isFinite(v[i+1]));
    const first=now-seconds;
    const x=t=>400*(t-first)/seconds;
    const y=v=>107-v*1.04;
    let curve="",area="",previous;
    for(const v of samples){
      if(!previous||v[0]-previous[0]>step*1.65){
        if(previous)area+="L"+x(previous[0])+" 110Z";
        area+="M"+x(v[0])+" 110";
        curve+="M";
      }else curve+="L";
      const xy=x(v[0]).toFixed(2)+" "+y(v[i+1]).toFixed(2);
      curve+=xy;
      area+="L"+xy;
      previous=v;
    }
    if(previous)area+="L"+x(previous[0])+" 110Z";
    svg.querySelector(".curve").setAttribute("d",curve);
    svg.querySelector(".area").setAttribute("d",area);
    const circle=svg.querySelector("circle");
    function mark(v){
      circle.setAttribute("cx",v?x(v[0]):-10);
      circle.setAttribute("cy",v?y(v[i+1]):-10);
    }
    mark(previous);
    tip.hidden=true;
    hint.hidden=samples.length>1;
    hint.textContent=samples.length?"等待更多采样":data.history_error?"历史记录不可用":"暂无采样";
    const labels=node.querySelectorAll(".chart-axis small");
    labels[0].textContent=clock(first,seconds>=86400);
    labels[1].textContent=clock(now,seconds>=86400);
    node.querySelector(".chart-summary b").textContent=fmt(Math.max(...samples.map(v=>v[i+4])));
    node.querySelector(".chart-summary small").textContent=samples.length+" 个点";
    let pos=samples.length-1;
    function point(n){
      if(!samples.length)return;
      pos=Math.max(0,Math.min(samples.length-1,n));
      const v=samples[pos];
      tip.textContent=clock(v[0],seconds>=86400)+"\n"+(step>5?"均值 ":"")+fmt(v[i+1])+(step>5?" · 峰值 "+fmt(v[i+4]):"");
      tip.hidden=false;mark(v);
    }
    svg.onpointermove=e=>{
      if(!samples.length)return;
      const box=svg.getBoundingClientRect(),t=first+(e.clientX-box.left)*seconds/box.width;
      point(samples.reduce((best,v,j)=>Math.abs(t-v[0])<Math.abs(t-samples[best][0])?j:best,0));
    };
    svg.onpointerdown=svg.onpointermove;
    svg.onfocus=()=>point(samples.length-1);
    svg.onblur=svg.onpointerleave=()=>{tip.hidden=true;mark(previous)};
    svg.onkeydown=e=>{
      if(e.key==="Escape")svg.blur();
      if(["ArrowLeft","ArrowRight"].includes(e.key)){e.preventDefault();point(pos+(e.key==="ArrowLeft"?-1:1))}
    };
  }
  function alerts(){
    const panel=by("host-alerts");
    panel.replaceChildren();
    function line(msg,id,cls=""){
      const el=document.createElement(id?"a":"div");
      el.textContent=msg;el.className=cls;
      if(id)el.href="/docker/containers?event="+encodeURIComponent(id);
      panel.append(el);
    }
    if(fleetError)line("容器状态读取失败，30 秒后重试");
    else for(const v of fleet.alerts)line(v.name+" · "+v.reason+" ↗",v.id);
    if(metricError)line("主机数据未更新，5 秒后重试");
    else if(!snapshot)line("正在读取主机指标…",null,"pending");
    else if(snapshot){
      for(const msg of snapshot.alerts)line(msg);
      if(snapshot.history_error||history?.history_error)line("历史记录读写异常，请检查 /data 可用空间与权限");
      if(snapshot.percent.includes(null))line("部分指标正在采样或暂不可用",null,"pending");
    }
    const n=panel.children.length;
    by("alert-count").textContent=n?n+" 条提示":"当前";
    if(!n)line("✓  暂无资源超限或容器健康异常",null,"clear");
  }
  async function read(url,signal){
    const r=await fetch(url,{cache:"no-store",signal});
    if(!r.ok)throw Error();
    return r.json();
  }
  async function updateFleet(){
    if(document.hidden||fetching)return;
    fetching=true;
    try{
      fleet=await read("/docker/dashboard/fleet",AbortSignal.timeout(9000));
      document.querySelectorAll(".tiles strong").forEach((v,i)=>{if(i<3)v.textContent=fleet.counts[i]});
      fleetError=false;
    }catch{fleetError=true}
    finally{fetching=false;alerts()}
  }
  async function measure(force=false){
    if(document.hidden||(!force&&request))return;
    request?.abort();
    const task=request=new AbortController(), key=windowKey;
    const timeout=setTimeout(()=>task.abort(),4500);
    const draw=force||key==="live"||Date.now()-lastHistory>=60000;
    try{
      const data=await read("/docker/resources?window="+(draw?key:"live"),task.signal);
      if(request!==task)return;
      snapshot=data;
      metricError=data.now-data.time>15;
      by("sample").textContent=(metricError?"采样延迟 · ":"")+clock(data.time)+" · 5 秒刷新";
      const u=data.uptime;
      by("uptime").textContent=u==null?"—":Math.floor(u/86400)+" 天 "+Math.floor(u/3600)%24+" 小时 "+Math.floor(u/60)%60+" 分";
      by("load").textContent=data.load?.map(v=>v.toFixed(2)).join(" / ")||"—";
      if(by("net-io"))by("net-io").textContent=data.net_rate?"↓ "+fmtRate(data.net_rate[0])+" / ↑ "+fmtRate(data.net_rate[1]):"采样中";
      if(draw){history=data;lastHistory=Date.now()}
      metrics.forEach((id,i)=>{
        const el=by(id);
        const pct=data.percent[i];
        el.querySelector("output").textContent=fmt(pct);
        el.querySelector(".meter-caption").textContent=id==="cpu"?"主机全部核心":data[id]?.map(v=>(v/1073741824).toFixed(2)+" GiB").join(" / ")||"暂不可用";
        const fill=el.querySelector(".meter-fill");
        if(fill){
          const th=data.thresholds?.[id]??90;
          fill.style.width=Number.isFinite(pct)?Math.max(0,Math.min(100,pct))+"%":"0%";
          fill.className="meter-fill"+(Number.isFinite(pct)&&pct>=th?" danger":Number.isFinite(pct)&&pct>=Math.max(60,th-15)?" warn":"");
        }
        if(draw)chart(el,i,data);
      });
      by("history-note").textContent=(key==="live"?"最近 5 分钟 · 每 5 秒采样":"每 "+history.step/60+" 分钟均值 · 每分钟刷新，最后一点为未完成分钟")+
        "　曲线范围 0–100% · 主机历史保留 7 天 · 容器状态每 30 秒更新";
    }catch{
      if(request!==task)return;
      metricError=true;lastHistory=0;
      by("history-note").textContent="尚未取得最新数据，请稍后重试。";
      document.querySelectorAll(".chart-hint:not([hidden])").forEach(v=>v.textContent="暂不可用");
      by("sample").textContent="读取失败 · 5 秒后重试";
    }finally{
      clearTimeout(timeout);
      if(request===task){loading(false);request=null;alerts()}
    }
  }
  function loading(active){
    const grid=by("resources-grid");
    grid.setAttribute("aria-busy",String(active));
    grid.querySelectorAll(".chart-box").forEach(box=>box.classList.toggle("dm-skeleton",active));
  }
  for(const button of by("ranges").children)button.onclick=()=>{
    windowKey=button.dataset.window;
    for(const b of by("ranges").children)b.setAttribute("aria-pressed",String(b===button));
    by("history-note").textContent="正在读取历史记录…";
    for(const id of metrics){
      const el=by(id);
      el.querySelectorAll(".spark path").forEach(p=>p.setAttribute("d",""));
      el.querySelector("circle").setAttribute("cx",-10);
      el.querySelector(".tip").hidden=true;
      el.querySelectorAll(".chart-axis small,.chart-summary b,.chart-summary small").forEach(n=>n.textContent="—");
      const hint=el.querySelector(".chart-hint");hint.hidden=false;hint.textContent="加载中…";
    }
    loading(true); measure(true);
  };
  const issues=by("issues"),list=document.querySelector(".event-list"),entries=[...list.querySelectorAll("[data-issue]")];
  issues.disabled=!entries.length;
  const empty=document.createElement("p");empty.hidden=true;
  empty.textContent="最近记录中没有退出或内存不足事件";list.append(empty);
  issues.onclick=()=>{
    const only=issues.getAttribute("aria-pressed")!=="true";
    issues.setAttribute("aria-pressed",String(only));
    entries.forEach(row=>row.hidden=only&&row.dataset.issue==="0");
    empty.hidden=!entries.length||entries.some(row=>!row.hidden);
  };
  loading(true); measure(true);
  setInterval(()=>measure(),5000);setInterval(updateFleet,30000);
  document.addEventListener("visibilitychange",()=>{if(!document.hidden){measure(true);updateFleet()}});
})();
