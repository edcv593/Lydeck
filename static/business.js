(()=>{
 const el=id=>document.getElementById("biz-"+id), root=el("panel"), form=el("form");
 if(!root)return;
 const add=(p,t,s,cls="")=>{const n=document.createElement(t);n.textContent=s;n.className=cls;p.append(n);return n};
 const pct=(x,n)=>n?Math.min(100,x/n*100).toFixed(1)+"%":"—";
 const time=t=>new Date(t*1000).toLocaleString("zh-CN",{hour12:false});
 let loading=false,init=false;
 async function refresh(data){
   if(loading)return;
   loading=true;
   try{
    const res=await fetch("/health/business",data?{method:"POST",body:new URLSearchParams({...data,csrf:root.dataset.token})}:{cache:"no-store"});
    const {rows,events,windows,config,rate,message}=await res.json();
    if(!res.ok)throw Error(message||"加载失败");
    el("stamp").textContent=(config.enabled?(rows.length?"最近巡检 "+time(rows[0].stamp):"等待首次巡检"):"已暂停 · 上次结果")+(data?" · 已保存":"");
    const listeners=rows.filter(r=>r.level==="监听"),checked=rows.filter(r=>r.ok!==null&&r.method!=="仅进程"&&r.level!=="监听"),bad=rows.filter(r=>r.alarm), box=el("metrics");
    box.replaceChildren();
    for(const [name,value,cls] of [["分级监测覆盖",pct(checked.length+listeners.length,rows.length)],["业务健康率",pct(checked.filter(r=>r.ok).length,checked.length),checked.some(r=>!r.ok)?"bad":"good"],["端口监听正常",listeners.filter(r=>r.ok).length+" / "+listeners.length],["业务探测覆盖",checked.length+" / "+rows.length],["进程在线率",rows.some(r=>"running" in r)?pct(rows.filter(r=>r.running).length,rows.length):"—"],["仅进程",rows.filter(r=>r.method==="仅进程").length],["持续异常",bad.length,bad.length?"bad":"good"],["24 小时业务可用率",rate==null?"—":pct(rate,1)],["30 天重启后恢复",pct(windows[2].verified,windows[2].closed)]]){
      const tile=add(box,"div","");add(tile,"small",name);add(tile,"b",value,cls);
    }
    if(!form)return;
    const stats=el("stats");stats.replaceChildren();
    for(const w of windows){
      const line=add(stats,"div",""), r=w.results;
      add(line,"strong",w.days===1?"24 小时":w.days+" 天");
      add(line,"span","业务可用率 "+(w.rate==null?"—":pct(w.rate,1))+" · "+w.samples+" 次采样");
      add(line,"span","恢复验证通过 "+w.verified+"/"+w.closed+" · "+pct(w.verified,w.closed));
      add(line,"small","待验证 "+(r.pending||0)+" · 超时 "+(r.timeout||0)+" · 执行失败 "+(r.error||0)+" · 容器消失 "+(r.replaced||0));
    }
    if(!init||data?.interval){
      for(const [k,v] of Object.entries(config)){const n=form.elements.namedItem(k);if(k==="enabled")n.checked=v;else n.value=v}
      init=true;form.querySelector("button").disabled=false;
    }
    const list=el("list");list.replaceChildren();
    for(const r of rows.sort((a,b)=>Number(b.alarm)-Number(a.alarm))){
      const line=add(list,"div","");add(line,"strong",r.name);add(line,"span",[r.method,r.route].filter(Boolean).join(" · "));
      add(line,"span",(r.alarm?"告警 · ":"")+(r.note||"未验证")+(r.retry?" · "+time(r.retry)+" 后复查":"")+[r.cause,r.hold,r.deadline?"复查截止 "+time(r.deadline):r.attempted?"本次不再重启":""].filter(Boolean).map(t=>" · "+t).join(""),r.alarm||r.ok===false?"bad":r.ok?"good":"");
      if(r.can||r.allowed)add(line,"button",r.allowed?"撤销重启":"授权重启").onclick=()=>{
        if(r.allowed||confirm("允许 "+r.name+" 持续不健康时自动重启一次？服务会短暂中断。"))refresh({cid:r.cid,allow:r.allowed?"0":"1"});
      };else add(line,"small","仅监测");
    }
    const history=el("events");history.textContent=events.length?"":"暂无事件";
    for(const e of events)add(history,"div",[time(e.stamp),e.name,({failure:"告警",recovered:"恢复",restart:"重启",verified:"验证通过",timeout:"复查超时"})[e.action],e.detail].join(" · "));
   }catch(e){el("stamp").textContent=e.message}finally{loading=false}
 }
 if(form){form.onsubmit=e=>{e.preventDefault();refresh({...Object.fromEntries(new FormData(form)),enabled:form.elements.enabled.checked?"1":"0"})};if(location.hash==="#biz-panel")el("details").open=true}
 refresh();setInterval(()=>{if(!document.hidden)refresh()},60000);
})();