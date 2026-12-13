"use strict";
const $=id=>document.getElementById(id), rows=[...document.querySelectorAll(".item")];
const box=r=>r.querySelector("input"), pick=r=>r.querySelector("select");
let view="all", busy=false, waiting=false, plans=[], previous="";
async function api(path,data){
  if(data)data.append("csrf",document.body.dataset.csrf);
  const response=await fetch(path,{method:data?"POST":"GET",body:data,headers:{"X-Requested-With":"XMLHttpRequest"},cache:"no-store"});
  const result=await response.json().catch(()=>null);
  if(!response.ok||!result)throw Error(result?.message||"请求失败，请刷新页面检查登录状态");
  return result;
}
const post=(name,obj)=>api("/update-center/"+name,new URLSearchParams(obj));
let scanning=false;
function retryable(r){
  return !r.hidden && r.dataset.failed && !r.querySelector(".check").disabled && !(Number(r.dataset.retry)>Date.now()/1000);
}
function retryStatus(){
  const failed=rows.filter(r=>!r.hidden&&r.dataset.failed);
  const ready=failed.filter(retryable);
  const count=ready.length;
  const btn=$("retry-errors");
  btn.disabled=scanning||busy||waiting||!count;
  btn.textContent="重试异常"+(count?" ("+count+")":"");
  for(const r of failed){
    const timer=r.querySelector(".retry-time");
    if(!timer)continue;
    const left=Math.ceil(Number(r.dataset.retry)-Date.now()/1000);
    timer.textContent=left>0?" · "+(left>90?Math.ceil(left/60)+" 分钟":left+" 秒")+"后可重试":" · 可重试";
  }
}
setInterval(retryStatus,1000);
function refresh(){
  retryStatus();
  let n=0,visible=0,selected=0;
  for(const r of rows){
    const match=(r.dataset.project+" "+r.dataset.name+" "+r.dataset.ref).toLowerCase().includes($("query").value.trim().toLowerCase());
    r.hidden=!match||(view==="error"?!r.dataset.failed:view==="same"?!r.dataset.same:view==="upgrade"?!r.dataset.upgrade:view!=="all"&&r.dataset.state!==view);
    if(r.dataset.same)n++;
    if(!r.hidden&&!box(r).disabled){visible++;if(box(r).checked)selected++;}
    if(r.hidden)box(r).checked=false;
  }
  $("count").textContent=rows.filter(r=>!r.hidden).length+" 项 · "+rows.filter(r=>r.dataset.checked).length+" 已检测";
  $("up").textContent=n;
  $("upgrade").textContent=rows.filter(r=>r.dataset.upgrade).length;
  $("current").textContent=rows.filter(r=>r.dataset.state==="current").length;
  $("error").textContent=rows.filter(r=>r.dataset.failed).length;
  $("empty").hidden=rows.some(r=>!r.hidden);
  $("selected").textContent="已选 "+selected+" 项";
  $("all").checked=visible>0&&visible===selected;
  $("all").indeterminate=selected>0&&selected<visible;
  $("preview").disabled=!selected||busy||waiting;
  for(const button of document.querySelectorAll("#jobs button"))button.disabled=busy||waiting;
}
$("query").value=new URLSearchParams(location.search).get("q")||"";
$("query").oninput=refresh;
for(const b of document.querySelectorAll("[data-view]"))b.onclick=()=>{
  for(const r of rows){
    box(r).checked=false;
    const sel=pick(r);
    if(!sel.disabled){
      sel.value=b.dataset.view==="upgrade"?"":(r.dataset.same||"");
      box(r).disabled=!!r.dataset.limit||!sel.value;
    }
  }
  view=b.dataset.view;$("view").textContent=b.firstChild.textContent;
  for(const el of document.querySelectorAll("[data-view]"))el.setAttribute("aria-pressed",el===b);
  refresh()
};
$("all").onchange=()=>{for(const r of rows)if(!r.hidden&&!box(r).disabled)box(r).checked=$("all").checked;refresh()};
function display(r,{state,tags,note,stamp,stale,next,last_good,tag_failure,retry_at,failure}){
  const button=r.querySelector(".check"),select=pick(r),prev=select.value;
  const same=state==="有更新",available=same||tags.length;
  const failed=!["有更新","已是当前版本","固定摘要","本地镜像"].includes(state);
  const tagFailed=!!tag_failure;
  r.dataset.retry=String(retry_at||0);
  if(failed||tagFailed)r.dataset.failed="1";else delete r.dataset.failed;
  r.dataset.state=available?"available":failed||tagFailed?"error":state==="本地镜像"?"local":state==="固定摘要"?"fixed":"current";
  r.dataset.checked=String(stamp);
  const ref=r.dataset.ref.split("/").pop();
  const current=ref.includes(":")?ref.split(":").pop():"latest";
  if(same)r.dataset.same=current;else delete r.dataset.same;
  if(tags.length)r.dataset.upgrade="1";else delete r.dataset.upgrade;
  select.replaceChildren(new Option(tags.length?"选择升级版本":"选择目标",""));
  if(same)select.add(new Option("同标签 · "+current,current));
  for(const tag of tags)select.add(new Option("升级 · "+tag,tag));
  if(available){
    r.dataset.available="1";select.disabled=false;
    if(prev&&[...select.options].some(o=>o.value===prev))select.value=prev;
    else {select.value=same&&view!=="upgrade"?current:"";box(r).checked=false}
    box(r).disabled=!!r.dataset.limit||!select.value;
  }else{
    delete r.dataset.available;select.disabled=box(r).disabled=true;box(r).checked=false;
    select.replaceChildren(new Option(state==="固定摘要"?"固定摘要":"—",""));
  }
  const titles={available:same?(tags.length?"同标签更新 · 跨版本升级":"同标签更新"):"跨版本升级",error:"检查异常",current:"当前标签最新",fixed:"已固定",local:"本地构建"};
  button.textContent=titles[r.dataset.state]+" ↻";
  button.title=next?"下次检测 "+new Date(next*1000).toLocaleString():"重新检测此容器";
  if(state==="本地镜像"){button.disabled=true;button.textContent="本地构建";button.title=note}
  const when=new Date(stamp*1000).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"});
  const details=r.querySelector(".note");
  const cache=stale&&last_good?"上次成功 "+new Date(last_good.stamp*1000).toLocaleString()+" · "+last_good.state+(last_good.tags.length?" · "+last_good.tags[0]:""):"";
  details.textContent=[failed?"摘要 · "+(failure||state):"",tagFailed&&note!==state?"标签 · "+note:"",tags.length?"候选 "+tags[0]:"",when,cache].filter(Boolean).join(" · ");
  if(failed||tagFailed){
    const timer=document.createElement("span");timer.className="retry-time";details.append(timer);
  }
  if(/拒绝访问|需要登录/.test([state,note].join(" "))){
    const a=document.createElement("a");a.href="/settings/advanced#auth";a.textContent=" 查看认证设置";details.append(a);
  }
}
$("frequency").onchange=async e=>{
  try{
    const result=await post("frequency",{hours:e.target.value});
    $("auto").textContent="每 "+e.target.value+" 小时自动检测 · "+result.message;
  }catch(err){$("notice").textContent=err.message}
};
async function autoResults(){
  let delay=30000;
  try{
    const data=await api("/update-center/results");
    for(const r of rows){
      const v=data.rows[r.dataset.id];
      if(v&&v.ref===r.dataset.ref&&v.stamp>Number(r.dataset.checked||0)&&!r.querySelector(".check").disabled)display(r,v);
    }
    if(document.activeElement!==$("frequency"))$("frequency").value=String(data.interval/3600);
    const checked=rows.filter(r=>r.dataset.checked).length;
    $("auto").textContent="每 "+data.interval/3600+" 小时自动检测 · "+(data.active?"检测中 "+checked+" / "+rows.length:"已开启");
    if(data.cooldown>Date.now()/1000)$("auto").textContent+=" · Docker Hub 限流，暂停至 "+new Date(data.cooldown*1000).toLocaleTimeString();
    if(data.active||checked<rows.length)delay=4000;
    refresh();
  }catch{$("auto").textContent="暂时无法获取检测结果，正在重试"}
  setTimeout(autoResults,delay)
}
autoResults();
async function scan(r){
  const button=r.querySelector(".check"), note=r.querySelector(".note"), select=pick(r);
  if(button.disabled)return;
  if(Number(r.dataset.retry)>Date.now()/1000){
    if(!scanning)$("notice").textContent="已保留当前检测结果，可在 "+new Date(Number(r.dataset.retry)*1000).toLocaleTimeString()+" 后重新查询。";
    return;
  }
  button.disabled=true;button.textContent="查询中…";note.textContent="";
  select.disabled=box(r).disabled=true;box(r).checked=false;delete r.dataset.available;refresh();
  try{
    const result=await post("check",{id:r.dataset.id,ref:r.dataset.ref});
    display(r,{stamp:Math.floor(Date.now()/1000),...result});
  }catch(e){
    r.dataset.failed="1";r.dataset.state="error";
    delete r.dataset.same;delete r.dataset.upgrade;
    note.textContent=e.message;button.textContent="重试";
  }
  finally{button.disabled=false;refresh()}
}
for(const r of rows){
  pick(r).onchange=()=>{
    box(r).disabled=!!r.dataset.limit||!pick(r).value;
    box(r).checked=!box(r).disabled;
    refresh();
  };
  box(r).onchange=refresh;r.querySelector(".check").onclick=()=>scan(r)}
async function batchScan(retry){
  if(scanning)return;
  const queue=retry?rows.filter(retryable):rows.slice();
  const targets=queue.filter(r=>!r.querySelector(".check").disabled&&!(Number(r.dataset.retry)>Date.now()/1000));
  const count=targets.length;
  scanning=true;$("scan").disabled=true;retryStatus();
  $("notice").textContent="正在检测 "+count+" 项…";
  try{
    await Promise.all([1,2,3].map(async()=>{while(targets.length)await scan(targets.shift())}));
    $("notice").textContent="检测结束 · 查询 "+count+" 项 · 跳过 "+(queue.length-count)+" 项（缓存、冷却或不可检测）";
  }finally{scanning=false;$("scan").disabled=false;refresh()}
}
$("scan").onclick=()=>batchScan(false);
$("retry-errors").onclick=()=>batchScan(true);
function text(parent,str,cls=""){
  const node=document.createElement("div");node.className=cls;node.textContent=str;parent.append(node);return node;
}
$("preview").onclick=async()=>{
  const groups=new Map();plans=[];waiting=true;refresh();$("notice").textContent="";$("preview").textContent="核对镜像…";
  try{
    for(const r of rows.filter(r=>box(r).checked)){
      const {project,service}=r.dataset;
      if(box(r).disabled||!pick(r).value)throw Error("请先选择目标版本");
      if(!groups.has(project))groups.set(project,new URLSearchParams({same_tag:"1"}));
      groups.get(project).set("tag_"+service,pick(r).value);
    }
    $("plans").replaceChildren();
    for(const [p,fields] of groups){
      const result=await api("/projects/"+encodeURIComponent(p)+"/image-preview",fields);
      text($("plans"),p,"good");
      for(const s of result.services){
        if(s.error)throw Error(p+" / "+s.name+" · "+s.error);
        text($("plans"),(s.target===s.current||s.target===s.current+":latest"?"同标签更新":"跨版本升级")+" · "+s.name+" · "+s.current+" → "+s.target+" ("+s.digest.slice(0,19)+")");
      }
      if(!result.plan)throw Error("预览失败");
      plans.push(result.plan);
    }
    $("review").showModal();
  }catch(e){$("notice").textContent=e.message;$("notice").scrollIntoView()}
  finally{waiting=false;refresh();$("preview").textContent="预览更新 →"}
};
async function submit(data){
  if(waiting||busy)return;
  $("notice").textContent="正在提交任务，请勿重复操作…";
  waiting=true;refresh();$("apply").disabled=true;
  try{
    await post("submit",data);busy=true;previous="";$("notice").textContent="";
    for(const r of rows)box(r).checked=false;
    await historyList();$("history").scrollIntoView();
  }catch(e){$("notice").textContent=e.message;$("notice").scrollIntoView()}
  finally{waiting=false;$("apply").disabled=false;refresh()}
}
$("apply").onclick=()=>{$("review").close();submit(plans.map(token=>["plan",token]))};
let records=[];
const filter=$("job-filter");
function matchesJob(j){
  return !filter.value || (j.status==="失败" && (filter.value==="failed" || j.category===filter.value));
}
function showJobs(){
  const visible=records.filter(matchesJob);
  for(const [i,row] of [...$("jobs").querySelectorAll(".job")].entries())row.hidden=!matchesJob(records[i]);
  $("job-count").textContent=visible.length+" / "+records.length+" 条";
  const targets=visible.filter(j=>j.retry && j.batch===records[0].batch);
  $("retry-batch").disabled=busy||waiting||!targets.length;
  $("retry-batch").textContent="重试最近一批失败项 ("+targets.length+")";
  $("retry-batch").onclick=()=>retryJobs(targets);
}
filter.onchange=showJobs;
async function retryJobs(jobs){
  if(waiting||busy||scanning)return;
  waiting=true;plans=[];refresh();showJobs();
  $("plans").replaceChildren();
  $("notice").textContent="正在重新核对目标标签与镜像摘要…";
  $("notice").scrollIntoView();
  try{
    for(const j of jobs){
      const fields=new URLSearchParams({same_tag:"1",retry_base:j.retry.base});
      for(const [s,t] of Object.entries(j.retry.tags))fields.set("tag_"+s,t);
      const result=await api("/projects/"+encodeURIComponent(j.project)+"/image-preview",fields);
      if(result.current){text($("plans"),j.project+" · 已是目标版本，跳过");continue}
      text($("plans"),j.project+" · 重试 #"+j.id,"good");
      for(const s of result.services){
        if(s.error)throw Error(j.project+" / "+s.name+" · "+s.error);
        text($("plans"),s.name+" · "+s.current+" → "+s.target+" ("+s.digest.slice(0,19)+")");
      }
      if(!result.plan)throw Error(j.project+" · 预览失败");
      plans.push(result.plan);
    }
    $("notice").textContent=plans.length?"":"已是目标版本，无需重试";
    if(plans.length)$("review").showModal();
  }catch(e){plans=[];$("notice").textContent="重试未提交 · "+e.message}
  finally{waiting=false;refresh();showJobs()}
}
async function historyList(){
  try{
    const data=await api("/update-center/history"), key=JSON.stringify(data);
    if(previous===key)return;
    previous=key;
    if(busy&&!data.busy){
      const affected=new Set(data.jobs.filter(j=>j.batch===data.jobs[0]?.batch).map(j=>j.project));
      for(const r of rows.filter(r=>affected.has(r.dataset.project))){
        box(r).checked=false;box(r).disabled=true;pick(r).disabled=true;
        r.querySelector(".check").disabled=true;r.querySelector(".note").textContent="任务结束 · 请刷新";
        delete r.dataset.available;
      }
      $("notice").textContent="任务已结束，刷新页面查看最新容器和版本。";
      const link=document.createElement("a");link.href="/update-center#history";link.textContent="刷新页面";$("notice").append(link);
    }
    busy=data.busy;refresh();
    const batch=data.jobs.filter(j=>j.batch===data.jobs[0].batch), done=batch.filter(j=>["成功","失败","无需更新"].includes(j.status));
    if(!busy&&batch.length){
      const link=document.createElement("a");link.href="/update-center";link.textContent="刷新容器列表 ↻";
      $("progress").parentElement.querySelector("a")?.remove();
      $("progress").after(link);
    }
    $("progress").textContent=batch.length?"最近一批 · 完成 "+done.length+" / "+batch.length+" · 失败 "+done.filter(j=>j.status==="失败").length:"";
    const bar=document.querySelector("progress");bar.hidden=!busy;bar.max=batch.length||1;bar.value=done.length;
    records=data.jobs;
    for(const category of new Set(records.map(j=>j.category).filter(Boolean))){
      if(![...filter.options].some(o=>o.value===category))filter.add(new Option(category,category));
    }
    $("jobs").replaceChildren();
    if(!data.jobs.length)text($("jobs"),"暂无更新或回滚记录","note");
    for(const j of data.jobs){
      const row=text($("jobs"),"","job"), info=text(row,j.project+" · "+j.action);
      text(info,new Date(j.started*1000).toLocaleString()+" · "+j.changes,"note");
      const state=text(row,j.status+" · "+j.message,j.status==="失败"?"bad":j.status==="成功"?"good":"");
      text(state,j.delivery,"note");
      if(j.retry){
        const b=document.createElement("button");b.textContent="重新预览";b.disabled=busy;
        b.onclick=()=>retryJobs([j]);row.append(b);
      }
      if(j.rollback){
        const b=document.createElement("button");b.textContent="回滚镜像";b.disabled=busy||waiting;
        b.onclick=()=>{if(confirm("确认回滚 "+j.project+" 的镜像和配置？数据库和数据卷保持现状。"))submit({rollback:j.id})};row.append(b);
      }
    }
    showJobs();
  }catch(e){$("progress").textContent=e.message;previous=""}
}
async function poll(){await historyList();setTimeout(poll,busy?1200:6000)}
poll();refresh();
document.querySelectorAll(".close").forEach(b=>b.onclick=()=>b.closest("dialog").close());
for(const btn of document.querySelectorAll(".adopt")){
  btn.onclick=async()=>{
    const r=btn.closest(".item");
    if(!confirm("接管 "+r.querySelector("small").textContent+"？接管不会停机。后续更新会重建容器，请将重要文件放在挂载卷中。外部 Compose 文件不会同步改写。"))return;
    btn.disabled=true;
    try{
      const {project}=await post("adopt",{id:r.dataset.id});
      Object.assign(r.dataset,{project,service:"container",limit:""});
      r.querySelector("b").textContent=r.querySelector("small").textContent;
      r.querySelector("small").textContent="已接管 · 独立更新";
      btn.remove();await scan(r);
    }catch(e){btn.disabled=false;r.querySelector(".note").textContent=e.message}
  };
}
