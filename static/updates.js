"use strict";
const $=id=>document.getElementById(id), rows=[...document.querySelectorAll(".item")];
const box=r=>r.querySelector("input"), pick=r=>r.querySelector("select");
const adoptionPreviews=new Map();
let updatePending=false;
let view="all", busy=false, waiting=false, plans=[], previous="";
const ERROR_LABELS={
  rate_limited:"⏳ 仓库限流",
  auth_failed:"🔑 认证失败",
  timeout:"⏱️ 网络超时",
  arch_mismatch:"🧩 架构不匹配",
  not_found:"❓ 标签不存在",
  dns_error:"🌐 DNS异常",
  tls_error:"🔒 证书异常",
  unknown:"⚠️ 检测失败"
};
async function api(path,data){
  if(data&&!(data instanceof FormData)&&typeof data!=="string")data.append("csrf",document.body.dataset.csrf);
  const isJson=typeof data==="string";
  const headers={"X-Requested-With":"XMLHttpRequest"};
  if(isJson)headers["Content-Type"]="application/json";
  const response=await fetch(path,{method:data?"POST":"GET",body:data,headers,cache:"no-store"});
  const result=await response.json().catch(()=>null);
  if(!response.ok||!result)throw Error(result?.message||"请求失败，请刷新页面检查登录状态");
  return result;
}
const post=(name,obj)=>api("/update-center/"+name,new URLSearchParams(obj));
const elevated=r=>r.dataset.elevated==="1";
let privilegedReview=null;
function confirmIdentity(name,title,warning,action,change){
  const dialog=$("identity-check"), input=$("identity-input"), source=$("identity-name");
  const ok=$("identity-ok"), status=$("identity-status");
  if(dialog.open)return Promise.resolve(false);
  dialog.returnValue="";
  $("identity-title").textContent=title;
  source.value=name;
  source.onclick=()=>source.select();
  $("identity-change").hidden=!change?.before;
  $("identity-before").textContent=change?.before||"";
  $("identity-after").textContent=change?.after||"";
  $("identity-risk").textContent=warning;
  input.value=status.textContent=$("identity-match").textContent="";
  ok.textContent=action;
  ok.disabled=true;
  input.oninput=()=>{
    ok.disabled=input.value!==name;
    $("identity-match").textContent=!input.value?"":ok.disabled?"容器名称不一致，请核对":"名称匹配";
  };
  $("identity-copy").onclick=async()=>{
    source.focus();source.select();
    try{
      if(navigator.clipboard?.writeText)await navigator.clipboard.writeText(name);
      else if(!document.execCommand("copy"))throw Error();
      if(!dialog.open||source.value!==name)return;
      status.textContent="已复制，请粘贴到下方确认框";
      input.focus();
    }catch{
      if(!dialog.open||source.value!==name)return;
      source.focus();source.select();
      status.textContent="已选中名称，请按 Ctrl+C 或 ⌘C，手机请长按复制";
    }
  };
  return new Promise(resolve=>{
    dialog.addEventListener("close",()=>resolve(dialog.returnValue==="approve"&&input.value===name),{once:true});
    dialog.showModal();
    input.focus();
  });
}
async function privilegedConfirm(r,action){
  const name=r.dataset.name;
  const mode=r.dataset.managed==="1"?"使用 LyDeck 托管的 Compose。":"按当前 Docker 配置独立接管，不修改外部 Compose。";
  if(!await confirmIdentity(name,action+" · 特权容器",mode+"\n特权镜像可完全控制宿主机。只使用可信镜像。重建后需重新授权，回滚不还原数据。",action))return null;
  return {privileged_id:r.dataset.id,confirm:name};
}
for(const r of rows){
  if(!elevated(r))continue;
  // Keep the checkbox grid cell so the container name stays in column two.
  box(r).style.visibility="hidden";
  const btn=r.querySelector(".privilege-btn");
  if(btn)btn.onclick=async()=>{
    const revoke=r.dataset.granted==="1";
    const proof=revoke?{}:await privilegedConfirm(r,"授权手动管理");
    if(!proof||revoke&&!confirm("撤销 "+r.dataset.name+" 的特权管理授权？"))return;
    btn.disabled=true;
    try{await post("privilege",{id:r.dataset.id,action:revoke?"revoke":"grant",...proof});location.reload()}
    catch(e){btn.disabled=false;alert(e.message)}
  };
}
let scanning=false;
function retryable(r){
  return !r.hidden && r.dataset.failed && !r.querySelector(".check").disabled && !(Number(r.dataset.retry)>Date.now()/1000);
}
function retryStatus(){
  const failed=rows.filter(r=>!r.hidden&&r.dataset.failed);
  const ready=failed.filter(retryable);
  const count=ready.length;
  const btn=$("retry-errors");
  btn.disabled=scanning||waiting||!count;
  btn.textContent="重试异常"+(count?" ("+count+")":"");
  for(const r of failed){
    const timer=r.querySelector(".retry-time");
    if(!timer)continue;
    const left=Math.ceil(Number(r.dataset.retry)-Date.now()/1000);
    timer.textContent=left>0?" · "+(left>90?Math.ceil(left/60)+" 分钟":left+" 秒")+"后可重试":" · 可重试";
    if(r.dataset.autoRetry){
      const seconds=Math.ceil(Number(r.dataset.autoRetry)-Date.now()/1000);
      timer.textContent+=seconds>0?" · 约 "+Math.floor(seconds/60)+"分"+seconds%60+"秒后自动复查":" · 等待后台复查";
    }
  }
}
setInterval(retryStatus,1000);
function batchUpdatableRows(){
  return rows.filter(r=>!r.dataset.replaceId&&!r.dataset.adopting&&!r.dataset.updating&&!elevated(r)&&!r.hidden&&r.dataset.available==="1"&&r.dataset.locked!=="1"&&(!r.dataset.limit||r.dataset.limit==="未托管"));
}
function rowDisplayName(r){
  return r.dataset.alias||r.dataset.name||r.dataset.project||"";
}
function refresh(){
  retryStatus();
  let n=0,visible=0,selected=0;
  for(const r of rows){
    const match=(r.dataset.project+" "+r.dataset.name+" "+(r.dataset.alias||"")+" "+(r.dataset.note||"")+" "+r.dataset.ref).toLowerCase().includes($("query").value.trim().toLowerCase());
    r.hidden=!match||(view==="error"?!r.dataset.failed:view==="same"?!r.dataset.same:view==="upgrade"?!r.dataset.upgrade:view!=="all"&&r.dataset.state!==view);
    if(r.dataset.same)n++;
    if(!elevated(r)&&!r.hidden&&!box(r).disabled){visible++;if(box(r).checked)selected++;}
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
  $("preview").disabled=!selected||waiting;
  const count=adoptableRows().length;
  $("batch-adopt").disabled=!count;
  $("batch-adopt").textContent="批量接管 ("+count+")";
  const batchBtn=$("batch-update-all");
  if(batchBtn){
    const eligible=batchUpdatableRows();
    const batchCount=selected>0?selected:eligible.length;
    batchBtn.disabled=waiting||!batchCount;
    batchBtn.textContent=batchCount?(selected>0?"🚀 一键更新已选 ("+batchCount+")":"🚀 一键批量更新 ("+batchCount+")"):"🚀 一键批量更新";
  }
  const selUpdBtn=$("select-updatable");
  if(selUpdBtn){
    const readyCnt=rows.filter(r=>!elevated(r)&&!r.hidden&&r.dataset.available==="1"&&r.dataset.locked!=="1"&&!r.dataset.limit).length;
    selUpdBtn.disabled=waiting||!readyCnt;
    selUpdBtn.textContent="全选可更新"+(readyCnt?" ("+readyCnt+")":"");
  }
  for(const button of document.querySelectorAll("#jobs button"))button.disabled=waiting;
}
  const urlParams=new URLSearchParams(location.search);
  $("query").value=urlParams.get("q")||"";
  let autoSelectPending=urlParams.get("autoselect")==="1";
  let reloadTimer=null;
  let pendingRecheckProjects=[];
  function buildCleanReloadUrl(){
    const u=new URL(location.href);
    u.searchParams.delete("autoselect");
    const q=$("query").value.trim();
    if(q)u.searchParams.set("q",q);
    else u.searchParams.delete("q");
    u.hash="";
    return u.toString();
  }
  function triggerAutoReload(targetUrl){
    if(reloadTimer)return;
    const attempt=()=>{
      if(document.querySelector("dialog[open]")){
        reloadTimer=setTimeout(attempt,600);
        return;
      }
      if(targetUrl&&targetUrl!==location.href)location.replace(targetUrl);
      else location.reload();
    };
    reloadTimer=setTimeout(attempt,900);
  }
  try{
    const rawDone=sessionStorage.getItem("dm-uc-done-banner");
    if(rawDone){
      sessionStorage.removeItem("dm-uc-done-banner");
      const info=JSON.parse(rawDone);
      if(info&&Date.now()-(info.ts||0)<120000){
        if(info.message)$("notice").textContent=info.message;
        if(Array.isArray(info.projects))pendingRecheckProjects=info.projects;
      }
    }
  }catch{}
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
  refresh();
};
$("all").onchange=()=>{for(const r of rows)if(!elevated(r)&&!r.hidden&&!box(r).disabled)box(r).checked=$("all").checked;refresh()};
function fmtBytes(n){
  if(!n||n<=0)return "—";
  if(n<1024*1024)return (n/1024).toFixed(1)+" KB";
  if(n<1024*1024*1024)return (n/1024/1024).toFixed(1)+" MB";
  return (n/1024/1024/1024).toFixed(2)+" GB";
}
function display(r,payload){
  const {state,tags=[],tag_channels=[],note="",stamp,stale,next,last_good,tag_failure,retry_at,failure,error_code,error_hint}=payload;
  const button=r.querySelector(".check"),select=pick(r),prev=select.value;
  const same=state==="有更新",available=same||tags.length;
  const skipLabels={"已暂停检测":"⚪ 暂停检测","仅本地管理":"🟣 仅本地管理","本地镜像":"🔵 本地构建","来源待确认":"🟡 来源待确认"};
  const offline=Object.hasOwn(skipLabels,state);
  const failed=!offline&&!["有更新","已是当前版本","固定摘要"].includes(state);
  r.dataset.scanMode=payload.scan_mode||"auto";
  r.dataset.sourceChanged=payload.changed?"1":"0";
  r.dataset.scanNote=offline?note:"";
  r.dataset.offline=offline?"1":"";
  const tagFailed=!!tag_failure;
  const ignored=new Set((r.dataset.ignored||"").split(",").filter(Boolean));
  const channelMap=new Map((tag_channels||[]).map(x=>[x.tag,x.channel]));
  r.dataset.retry=String(retry_at||0);
  r.dataset.autoRetry=(failed||tagFailed)?String(Math.max(next||0,retry_at||0)):"";
  if(failed||tagFailed)r.dataset.failed="1";else delete r.dataset.failed;
  r.dataset.state=failed||tagFailed?"error":available?"available":offline?"local":state==="固定摘要"?"fixed":"current";
  r.dataset.checked=String(stamp);
  const ref=r.dataset.ref.split("/").pop();
  const current=ref.includes(":")?ref.split(":").pop():"latest";
  if(same)r.dataset.same=current;else delete r.dataset.same;
  if(tags.length)r.dataset.upgrade="1";else delete r.dataset.upgrade;
  select.replaceChildren(new Option(tags.length?`选择升级版本（推荐 ${tags[0]}）`:"选择目标",""));
  if(same)select.add(new Option("🟢 同标签 · "+current,current));
  for(const tag of tags){
    const ch=channelMap.get(tag)==="prerelease"?" [测试版]":"";
    const ig=ignored.has(tag)?" [已忽略]":"";
    select.add(new Option("🟠 升级 · "+tag+ch+ig,tag));
  }
  r.dataset.currentTag=current||"";
  if(available){
    r.dataset.available="1";select.disabled=false;
    if(prev&&[...select.options].some(o=>o.value===prev))select.value=prev;
    else {select.value=same&&view!=="upgrade"?current:"";box(r).checked=false}
    box(r).disabled=!!r.dataset.limit||!select.value;
    syncAdoptButton(r);
    syncRowUpdateBtn(r);
  }else{
    delete r.dataset.available;select.disabled=box(r).disabled=true;box(r).checked=false;
    syncAdoptButton(r);
    syncRowUpdateBtn(r);
    select.replaceChildren(new Option(state==="固定摘要"?"固定摘要":"—",""));
  }
  const locked=r.dataset.locked==="1";
  let badge=offline?skipLabels[state]:r.dataset.state==="error"?"🔴 检测失败":
      available?"🟠 有更新":state==="固定摘要"?"📌 固定摘要":"🟢 最新";
  if(locked)badge+=" · 🔒";
  button.textContent=badge+(offline?"":" ↻");
  button.title=next?"下次检测 "+new Date(next*1000).toLocaleString():"重新检测此容器";
  button.disabled=offline;
  if(offline)button.title=note;
  const when=new Date(stamp*1000).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"});
  const details=r.querySelector(".note");
  const cache=stale&&last_good?"上次成功 "+new Date(last_good.stamp*1000).toLocaleString()+" · "+last_good.state+(last_good.tags.length?" · "+last_good.tags[0]:""):"";
  const path=payload.inspect_routes?.length?"检测路径 "+payload.inspect_routes.join(" → "):"";
  const retryHint=(failed||tagFailed)&&next?"下次自动重试 "+new Date(next*1000).toLocaleString():"";
  details.textContent=[offline?note:"",path,retryHint,(failed||tagFailed)?ERROR_LABELS[error_code]:"",failed?(error_hint||failure||state):"",tagFailed&&note!==state?"标签 · "+note:"",tags.length?"候选 "+tags[0]:"",when,cache].filter(Boolean).join(" · ");
  if(failed||tagFailed){
    const timer=document.createElement("span");timer.className="retry-time";details.append(timer);
  }
  if(error_code==="auth_failed"||/拒绝访问|需要登录/.test([state,note].join(" "))){
    const a=document.createElement("a");a.href="/settings/advanced#auth";a.textContent=" 查看认证设置";details.append(a);
  }
  if(r.dataset.updating){
    r.dataset.prevNote=details.textContent;
    box(r).checked=false;box(r).disabled=true;select.disabled=true;button.disabled=true;
    const act=r.dataset.updatingAction||"更新";
    const prefix=r.dataset.updating==="进行中"?`🔄 正在${act}`:`🕒 排队等待${act}`;
    details.textContent=r.dataset.updatingMsg?`${prefix} · ${r.dataset.updatingMsg}`:prefix;
    syncRowUpdateBtn(r);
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
      if(!v||v.ref!==r.dataset.ref||(r.querySelector(".check").disabled&&!r.dataset.offline))continue;
      if(r.dataset.skip && v.state!==r.dataset.skip)continue;
      if(v.stamp>Number(r.dataset.checked||0))display(r,v);
      if(r.dataset.autoRetry&&v.stamp===Number(r.dataset.checked)){
        r.dataset.autoRetry=String(v.next||0);
        r.dataset.retry=String(v.retry_at||0);
        if(v.next<=Date.now()/1000+30)delay=5000;
      }
    }
    if(document.activeElement!==$("frequency"))$("frequency").value=String(data.interval/3600);
    const checked=rows.filter(r=>r.dataset.checked).length;
    $("auto").textContent="每 "+data.interval/3600+" 小时自动检测 · "+(data.active?"检测中 "+checked+" / "+rows.length:"已开启");
    const cds=Object.entries(data.registry_cooldowns||{}).filter(([,ts])=>ts>Date.now()/1000);
    if(cds.length){
      $("auto").textContent+=" · "+cds.map(([h,ts])=>`${h} 限流退避至 ${new Date(ts*1000).toLocaleTimeString()}`).join(" / ");
    }else if(data.cooldown>Date.now()/1000){
      $("auto").textContent+=" · Docker Hub 限流，暂停至 "+new Date(data.cooldown*1000).toLocaleTimeString();
    }
    if(data.active||checked<rows.length)delay=4000;
    refresh();
    if(pendingRecheckProjects.length){
      const toScan=rows.filter(r=>pendingRecheckProjects.includes(r.dataset.project)&&!r.dataset.checked&&!r.querySelector(".check").disabled);
      pendingRecheckProjects=[];
      if(toScan.length)Promise.all(toScan.map(r=>scan(r)));
    }
    if(autoSelectPending){
      const matched=rows.filter(r=>!elevated(r)&&!r.hidden&&r.dataset.available==="1");
      if(matched.length){
        autoSelectPending=false;
        for(const r of matched){
          r.classList.add("uc-focus-row");
          const sel=pick(r);
          if(!sel.value&&sel.options.length>1)sel.value=sel.options[1].value;
          if(!r.dataset.limit&&r.dataset.locked!=="1"&&sel.value){
            box(r).disabled=false;
            box(r).checked=true;
          }
          syncAdoptButton(r);
          syncRowUpdateBtn(r);
        }
        matched[0].scrollIntoView({block:"center",behavior:"smooth"});
        refresh();
      }
    }
  }catch{$("auto").textContent="暂时无法获取检测结果，正在重试"}
  setTimeout(autoResults,delay);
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
  const scanId=r.dataset.id;
  try{
    const result=await post("check",{id:scanId,ref:r.dataset.ref});
    if(scanId!==r.dataset.id)return;
    display(r,{stamp:Math.floor(Date.now()/1000),...result});
  }catch(e){
    if(scanId!==r.dataset.id)return;
    r.dataset.failed="1";r.dataset.state="error";
    delete r.dataset.same;delete r.dataset.upgrade;
    note.textContent=e.message;button.textContent="⚠️ 重试";
  }
  finally{if(scanId===r.dataset.id)button.disabled=!!r.dataset.offline;refresh()}
}
for(const r of rows){
  pick(r).onchange=()=>{
    box(r).disabled=!!r.dataset.limit||!pick(r).value;
    box(r).checked=!elevated(r)&&!box(r).disabled;
    syncAdoptButton(r);
    syncRowUpdateBtn(r);
    refresh();
  };
  box(r).onchange=refresh;
  r.querySelector(".check").onclick=()=>scan(r);
  if(r.dataset.skip){
    display(r,{state:r.dataset.skip,scan_mode:r.dataset.scanMode,note:r.dataset.scanNote,
               changed:r.dataset.sourceChanged==="1",stamp:0});
    r.querySelector(".note").textContent=r.dataset.scanNote;
  }
  const releaseBtn=r.querySelector(".release-btn");
  if(releaseBtn)releaseBtn.onclick=async()=>{
    const {project,oldId,name}=releaseBtn.dataset;
    if(!await confirmIdentity(name,"解除独立接管","解除后不再由 LyDeck 自动更新此容器。容器继续运行，镜像和挂载数据保留。","确认解除"))return;
    releaseBtn.disabled=true;
    try{
      const result=await api("/health/adoptions/release",new URLSearchParams({project,old_id:oldId,confirm:name}));
      $("notice").textContent=result.message;
      location.reload();
    }catch(err){$("notice").textContent=err.message;releaseBtn.disabled=false}
  };
  const modeBtn=r.querySelector(".scan-mode-btn");
  if(modeBtn)modeBtn.onclick=()=>{
    const dialog=$("scan-mode-dialog"), msg=$("scan-mode-msg"), save=$("scan-mode-save");
    const id=r.dataset.id, name=r.dataset.name, ref=r.dataset.ref;
    $("scan-mode-choice").value=r.dataset.scanMode||"auto";
    $("scan-mode-target").textContent=[name,ref,r.dataset.scanNote].filter(Boolean).join(" · ");
    const changed=r.dataset.sourceChanged==="1", confirmation=$("scan-confirm");
    $("scan-confirm-row").hidden=!changed;
    confirmation.checked=false;
    confirmation.required=changed;
    msg.textContent="";
    $("scan-mode-form").onsubmit=async event=>{
      event.preventDefault();
      save.disabled=true;
      try{
        const result=await post("scan-mode",{id,name,ref,mode:$("scan-mode-choice").value,
                                              confirm_ref:changed&&confirmation.checked?ref:""});
        $("notice").textContent=result.message;
        dialog.close();
        location.reload();
      }catch(err){msg.textContent=err.message}
      finally{save.disabled=false}
    };
    dialog.showModal();
  };
  const updBtn=r.querySelector(".row-update-btn");
  if(updBtn)updBtn.onclick=()=>{
    if(r.dataset.updating){$("history")?.scrollIntoView({behavior:"smooth",block:"start"});return;}
    if(waiting||r.dataset.locked==="1"||r.dataset.limit)return;
    const sel=pick(r);
    if(!sel.value&&sel.options.length>1)sel.value=sel.options[1].value;
    if(!sel.value)return;
    box(r).disabled=false;
    previewRows([r],updBtn);
  };
  const detBtn=r.querySelector(".detail-btn");
  if(detBtn)detBtn.onclick=()=>openDetail(r);
  const lockBtn=r.querySelector(".lock-btn");
  if(lockBtn)lockBtn.onclick=()=>toggleLock(r,lockBtn);
}
async function toggleLock(r,btn){
  const nextLocked=btn.dataset.locked!=="1";
  btn.disabled=true;
  try{
    const res=await post("lock",{name:r.dataset.name,locked:nextLocked?"1":"0",ref:r.dataset.ref});
    btn.dataset.locked=res.locked?"1":"0";
    btn.textContent=res.locked?"🔓 解锁":"🔒 锁定";
    r.dataset.locked=res.locked?"1":"";
    r.dataset.limit=res.locked?"已锁定":"";
    const lim=r.querySelector(".limit-tag");
    if(lim)lim.textContent=res.locked?"已锁定":"";
    if(res.locked){box(r).checked=false;box(r).disabled=true;}
    else{box(r).disabled=!pick(r).value;}
    if(elevated(r)){location.reload();return;}
    syncRowUpdateBtn(r);
    $("notice").textContent=r.dataset.name+" · "+res.message;
    refresh();
  }catch(e){$("notice").textContent=e.message}
  finally{btn.disabled=false}
}
async function openDetail(r){
  const modal=$("detail-modal"), body=$("detail-body"), link=$("detail-changelog"), igBtn=$("detail-ignore-btn");
  $("detail-title").textContent="镜像详情 · "+r.dataset.name;
  body.textContent="正在加载详情…";
  link.hidden=true;igBtn.hidden=true;
  modal.showModal();
  const target=pick(r).value||"";
  try{
    const d=await api("/update-center/details?id="+encodeURIComponent(r.dataset.id)+"&ref="+encodeURIComponent(r.dataset.ref)+"&target="+encodeURIComponent(target));
    body.replaceChildren();
    const fields=[
      ["更新类型",d.update_type+(d.target_prerelease?" (测试版)":" (稳定版)")],
      ["当前版本",d.current_tag],
      ["目标版本",d.target_tag],
      ["仓库来源",d.registry+" ("+d.registry_type+")"],
      ["主机架构",d.architecture],
      ["本地镜像大小",fmtBytes(d.local_size)],
      ["远程镜像大小",fmtBytes(d.remote_size)],
      ["体积变化",d.size_delta==null?"暂无远程体积数据":(d.size_delta===0?"无变化 (0 B)":`${d.size_delta>0?"+":"-"}${fmtBytes(Math.abs(d.size_delta))}${d.size_delta_pct!=null?` (${d.size_delta>0?"+":""}${d.size_delta_pct}%)`:""}`)],
      ["远程发布时间",d.last_updated?new Date(d.last_updated).toLocaleString("zh-CN"):"暂无公开元数据"],
      ["本地摘要",d.local_digest?d.local_digest.slice(0,26)+"…":"—"],
      ["远程摘要",d.remote_digest?d.remote_digest.slice(0,26)+"…":"—"]
    ];
    for(const [k,v] of fields){
      const row=document.createElement("div");row.className="detail-row";
      const lbl=document.createElement("span");lbl.textContent=k;
      const val=document.createElement("code");val.textContent=v;
      row.append(lbl,val);body.append(row);
    }
    if(d.detail_error){
      const warn=document.createElement("p");warn.className="bad";warn.textContent="远程元数据提示："+d.detail_error;body.append(warn);
    }
    if(d.changelog_url&&/^https?:\/\//.test(d.changelog_url)){
      link.href=d.changelog_url;link.hidden=false;
    }
    if(d.target_tag&&d.target_tag!==d.current_tag){
      const isIg=(d.ignored_tags||[]).includes(d.target_tag);
      igBtn.hidden=false;
      igBtn.textContent=isIg?"取消忽略 "+d.target_tag:"忽略版本 "+d.target_tag;
      igBtn.onclick=async()=>{
        igBtn.disabled=true;
        try{
          const res=await post("ignore",{name:r.dataset.name,tag:d.target_tag,ignore:isIg?"0":"1"});
          r.dataset.ignored=(res.ignored||[]).join(",");
          modal.close();
          $("notice").textContent=r.dataset.name+" · "+(isIg?"已取消忽略 ":"已忽略版本 ")+d.target_tag;
        }catch(err){$("notice").textContent=err.message}
        finally{igBtn.disabled=false}
      };
    }
  }catch(e){body.textContent="加载详情失败："+e.message}
}
let polTagLocks={};
const TL_LABELS={major:"锁定主版本",minor:"锁定次版本",patch:"锁定补丁",regex:"正则"};
function renderTagLocks(){
  const box=$("pol-tl-list");
  if(!box)return;
  box.replaceChildren();
  const entries=Object.entries(polTagLocks);
  if(!entries.length){
    const s=document.createElement("span");s.className="note";s.textContent="暂无标签分段锁定规则";box.append(s);return;
  }
  for(const [name,rule] of entries){
    const pill=document.createElement("span");
    pill.style.cssText="display:inline-flex;align-items:center;gap:6px;padding:4px 8px;border-radius:999px;background:var(--bg-soft,#f1f5f9);font-size:12px";
    const txt=document.createElement("span");
    txt.textContent=`${name}: ${TL_LABELS[rule.mode]||rule.mode}${rule.pattern?" ("+rule.pattern+")":""}`;
    const rm=document.createElement("button");
    rm.type="button";rm.className="ghost small-btn";rm.textContent="×";rm.style.padding="0 5px";
    rm.onclick=()=>{delete polTagLocks[name];renderTagLocks();};
    pill.append(txt,rm);box.append(pill);
  }
}
if($("pol-tl-mode"))$("pol-tl-mode").onchange=()=>{
  $("pol-tl-pattern").hidden=$("pol-tl-mode").value!=="regex";
};
if($("pol-tl-add"))$("pol-tl-add").onclick=()=>{
  const target=$("pol-tl-target").value.trim();
  const mode=$("pol-tl-mode").value;
  const pattern=$("pol-tl-pattern").value.trim();
  if(!target){$("pol-msg").textContent="请填写容器或项目名";return;}
  if(mode==="regex"&&!pattern){$("pol-msg").textContent="请输入正则表达式";return;}
  polTagLocks[target]={mode,pattern:mode==="regex"?pattern:""};
  $("pol-tl-target").value="";$("pol-tl-pattern").value="";$("pol-msg").textContent="";
  renderTagLocks();
};
let polPollTimer=null;
function stopPolPoll(){if(polPollTimer){clearTimeout(polPollTimer);polPollTimer=null;}}
function syncCronPresetHighlight(){
  const val=($("pol-cron")?.value||"").trim();
  document.querySelectorAll("#policy-modal .cron-preset").forEach(btn=>{
    btn.classList.toggle("is-active",btn.dataset.cron===val);
  });
}
function renderPolicyStatus(p){
  const sch=p.scheduler||{};
  $("pol-run-state").textContent=[sch.timezone,sch.result,"上次检查 "+(sch.last||"暂无"),"下次自动更新 "+(sch.upcoming||"未安排")].filter(Boolean).join(" · ");
  const sc=p.scope;
  if($("pol-scope-state")){
    if(sc && p.auto_update_enabled){
      $("pol-scope-state").textContent=`当前预计覆盖：托管项目 ${sc.managed||0} 个 · 独立接管 ${sc.adopted||0} 个 · 已锁定 ${sc.locked||0} 个`;
    }else if(sc){
      $("pol-scope-state").textContent=`自动更新未开启（已锁定 ${sc.locked||0} 个）`;
    }else{
      $("pol-scope-state").textContent="";
    }
  }
  if($("pol-run-now")){
    $("pol-run-now").disabled=!!sch.running;
    $("pol-run-now").textContent=sch.running?"正在执行…":"保存并立即执行";
  }
  return !!sch.running;
}
async function pollPolicyRun(){
  stopPolPoll();
  if(!$("policy-modal")?.open)return;
  try{
    const p=await api("/update-center/policies");
    const running=renderPolicyStatus(p);
    if(running){
      polPollTimer=setTimeout(pollPolicyRun,2500);
    }else{
      $("pol-msg").textContent=p.scheduler?.result||"执行已完成";
      refresh();
    }
  }catch{}
}
function collectPolicyPayload(){
  return {
    auto_update_enabled:$("pol-auto").checked?"1":"0",
    auto_managed:"1",
    observe_hours:$("pol-observe").value,
    min_free_mb:$("pol-free").value,
    scan_workers:$("pol-workers").value,
    database_images:$("pol-db-images").value,
    protect_databases:$("pol-db").checked?"1":"0",
    auto_adopted:$("pol-adopted").checked?"1":"0",
    schedule_cron:$("pol-cron").value.trim()||"0 3 * * *",
    maintenance_enabled:$("pol-mw-enabled").checked?"1":"0",
    maintenance_start:$("pol-mw-start").value||"02:00",
    maintenance_end:$("pol-mw-end").value||"05:00",
    allow_prerelease:$("pol-prerelease").checked?"1":"0",
    allowlist:$("pol-allowlist").value,
    blocklist:$("pol-blocklist").value,
    tag_locks_json:JSON.stringify(polTagLocks)
  };
}
document.querySelectorAll("#policy-modal .cron-preset").forEach(btn=>{
  btn.onclick=()=>{
    if($("pol-cron"))$("pol-cron").value=btn.dataset.cron;
    syncCronPresetHighlight();
  };
});
if($("pol-cron"))$("pol-cron").addEventListener("input",syncCronPresetHighlight);
if($("policy-modal"))$("policy-modal").addEventListener("close",stopPolPoll);
$("policy-btn").onclick=async()=>{
  stopPolPoll();
  $("pol-msg").textContent="";
  $("pol-report").textContent="";
  $("policy-modal").showModal();
  try{
    const p=await api("/update-center/policies");
    $("pol-auto").checked=!!p.auto_update_enabled;
    $("pol-observe").value=p.observe_hours??0;
    $("pol-free").value=p.min_free_mb??512;
    $("pol-workers").value=p.scan_workers??3;
    $("pol-db-images").value=(p.database_images||[]).join(", ");
    $("pol-db").checked=p.protect_databases!==false;
    $("pol-adopted").checked=!!p.auto_adopted;
    $("pol-cron").value=p.schedule_cron||"0 3 * * *";
    $("pol-mw-enabled").checked=!!(p.maintenance_window&&p.maintenance_window.enabled);
    $("pol-mw-start").value=(p.maintenance_window&&p.maintenance_window.start)||"02:00";
    $("pol-mw-end").value=(p.maintenance_window&&p.maintenance_window.end)||"05:00";
    $("pol-prerelease").checked=!!p.allow_prerelease;
    $("pol-allowlist").value=(p.allowlist||[]).join(", ");
    $("pol-blocklist").value=(p.blocklist||[]).join(", ");
    polTagLocks=Object.assign({},p.tag_locks||{});
    renderTagLocks();
    syncCronPresetHighlight();
    if(renderPolicyStatus(p))polPollTimer=setTimeout(pollPolicyRun,2500);
  }catch(e){$("pol-msg").textContent=e.message}
};
$("pol-save").onclick=async()=>{
  $("pol-save").disabled=true;$("pol-msg").textContent="正在保存…";
  try{
    const res=await post("policies",collectPolicyPayload());
    $("pol-msg").textContent=res.message;
    setTimeout(()=>$("policy-modal").close(),500);
  }catch(e){$("pol-msg").textContent=e.message}
  finally{$("pol-save").disabled=false}
};
$("policy-modal").addEventListener("input",()=>{$("pol-report").textContent=""});
$("pol-preview").onclick=async()=>{
  const report=$("pol-report"),draft=collectPolicyPayload();
  $("pol-preview").disabled=true;
  report.textContent="正在读取容器信息…";
  try{
    const {rows,identities=[]}=await post("policies/preview",draft);
    if(JSON.stringify(draft)!==JSON.stringify(collectPolicyPayload())){
      report.textContent="策略已变化，请重新预演";
      return;
    }
    const eligible=rows.filter(r=>!r.reason).length;
    report.textContent=[
      "共 "+rows.length+" 个容器，当前策略初筛通过 "+eligible+" 项，跳过 "+(rows.length-eligible)+" 项。未保存或执行。",
      "缓存显示有更新且通过初筛 "+rows.filter(r=>!r.reason&&r.status==="有更新").length+" 项。执行前重新核验。跨版本候选仅供手动选择。",
      ...rows.map(r=>[r.name,r.level+"风险",r.status,r.checked?new Date(r.checked*1000).toLocaleString():"",
        r.reason||(r.status==="有更新"?"预计重建，可能短暂中断":"符合策略"),
        ...(r.candidates||[]).map(v=>v.kind+" "+v.tag)].filter(Boolean).join(" · ")) ,
      ...(identities.length?["","需核对的接管记录 "+identities.length+" 条（含已消失的容器）"]:[]),
      ...identities.map(i=>i.name+" · "+i.drift+" · "+i.risk+"风险 · "+i.old_ref+" → "+(i.new_ref||"无同名容器")+" · "+i.reason)
    ].join("\n");
    report.scrollIntoView({block:"nearest"});
  }catch(e){report.textContent=e.message}
  finally{$("pol-preview").disabled=false}
};
if($("pol-run-now"))$("pol-run-now").onclick=async()=>{
  if(!$("pol-auto").checked){
    $("pol-msg").textContent="请先勾选「启用自动更新」后再执行";
    return;
  }
  if(!window.confirm("将保存当前策略并实际执行自动更新，符合条件的容器可能重启。确认继续？"))return;
  $("pol-run-now").disabled=true;$("pol-msg").textContent="正在保存策略并启动执行…";
  try{
    await post("policies",collectPolicyPayload());
    const res=await post("policies/run-now",{});
    $("pol-msg").textContent=res.message||"已触发自动更新检查，后台运行中…";
    $("pol-run-now").textContent="正在执行…";
    polPollTimer=setTimeout(pollPolicyRun,1500);
  }catch(e){
    $("pol-msg").textContent=e.message;
    $("pol-run-now").disabled=false;
    $("pol-run-now").textContent="保存并立即执行";
  }
};
async function loadPanelVersion(checkRemote){
  const body=$("panel-body");
  body.textContent=checkRemote?"正在查询远程仓库版本…":"正在读取面板版本…";
  try{
    const d=await api("/update-center/panel-version"+(checkRemote?"?check=1":""));
    body.replaceChildren();
    const rowsData=[
      ["当前运行版本",d.current_version+" ("+d.revision+")"],
      ["远程最新版本",d.latest_version+(d.has_update?" (有新版本)":"")],
      ["安全升级命令",d.safe_upgrade_cmd],
      ["版本回退命令",d.rollback_cmd]
    ];
    for(const [k,v] of rowsData){
      const row=document.createElement("div");row.className="detail-row";
      const lbl=document.createElement("span");lbl.textContent=k;
      const val=document.createElement("code");val.textContent=v;
      row.append(lbl,val);body.append(row);
    }
    const note=document.createElement("p");note.className="note";note.textContent=d.note+(d.check_error?" · 远程查询提示："+d.check_error:"");
    body.append(note);
  }catch(e){body.textContent="获取失败："+e.message}
}
$("panel-version-btn").onclick=()=>{
  if(typeof window.dmOpenSelfUpdateModal==="function"){window.dmOpenSelfUpdateModal();return;}
  $("panel-modal").showModal();loadPanelVersion(false);
};
$("panel-recheck").onclick=()=>loadPanelVersion(true);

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
function showVolumes(item, project, fields, single){
  if(!Object.hasOwn(item,"volumes"))return;
  const panel=document.createElement("div");
  panel.className="volume-review";
  $("plans").append(panel);
  const v=item.volumes;
  if(!v){
    text(panel,"本地暂无匹配的目标镜像。直接更新会在拉取后核对挂载，新增目录默认使用 Docker 匿名卷。");
    if(single&&item.can_fetch){
      const button=document.createElement("button");
      button.type="button";button.textContent="先拉取镜像并查看挂载";
      panel.append(button);
      button.onclick=async()=>{
        button.disabled=true;$("apply").disabled=true;
        button.textContent="正在拉取，不会停止容器…";
        try{
          const body=new URLSearchParams(fields);
          body.set("fetch_volumes","1");
          const result=await api("/projects/"+encodeURIComponent(project)+"/image-preview",body);
          const next=result.services?.[0];
          if(!result.plan||!next?.volumes||next.digest!==item.digest)throw Error("目标未匹配，请重新预览");
          if(!panel.isConnected||!$("review").open)return;
          plans=[result.plan];panel.remove();showVolumes(next,project,fields,true);
        }catch(e){button.textContent="重新拉取";button.disabled=false;text(panel,e.message,"bad")}
        finally{if(!waiting)$("apply").disabled=false}
      };
    }
    return;
  }
  if(!v.added.length&&!v.removed.length){panel.remove();return}
  if(v.added.length)text(panel,"新增声明 · "+v.added.join("、"));
  if(v.removed.length)text(panel,"取消声明 · "+v.removed.join("、")+"（保留原有挂载）");
  if(!v.pending.length)return;
  text(panel,"新增挂载默认使用 Docker 匿名卷，后续更新沿用。"+(single&&item.can_bind?"填写宿主机路径后，LyDeck 会在停机前创建缺失目录并检查读写权限。":"管理员可在非特权容器的单项预览中指定宿主机目录。"));
  if(single&&item.can_bind)for(const dest of v.pending){
    const label=document.createElement("label"),input=document.createElement("input");
    label.textContent=dest;input.placeholder="宿主机绝对路径（留空使用匿名卷）";
    input.dataset.volumeTarget=dest;input.autocomplete="off";
    label.append(input);panel.append(label);
    const suggested=item.suggestions?.[dest];
    if(suggested){
      const use=document.createElement("button");
      use.type="button";use.textContent="使用推荐路径 · "+suggested;
      use.onclick=()=>{input.value=suggested;input.focus()};
      panel.append(use);
    }
  }
}
async function previewRows(targetRows, triggerBtn){
  if(waiting||!targetRows.length)return;
  privilegedReview=targetRows.find(elevated)||null;
  if(privilegedReview&&(targetRows.length!==1||privilegedReview.dataset.granted!=="1")){
    alert("特权容器需要单独授权和更新");return;
  }
  const groups=new Map(), labels=new Map();plans=[];waiting=true;refresh();$("notice").textContent="";
  const origLabel=triggerBtn?triggerBtn.textContent:"";
  if(triggerBtn){triggerBtn.disabled=true;triggerBtn.textContent="核对中…";}
  $("preview").textContent="核对镜像…";
  try{
    for(const r of targetRows){
      const {project,service}=r.dataset;
      if(r.dataset.limit||!pick(r).value)throw Error("请先选择目标版本");
      if(!groups.has(project)){groups.set(project,new URLSearchParams({same_tag:"1"}));labels.set(project,rowDisplayName(r)||project);}
      groups.get(project).set("tag_"+service,pick(r).value);
    }
    $("plans").replaceChildren();
    const isMulti=groups.size>1;
    let failedCount=0;
    for(const [p,fields] of groups){
      const disp=labels.get(p)||p;
      try{
        const result=await api("/projects/"+encodeURIComponent(p)+"/image-preview",fields);
        text($("plans"),disp,"good");
        for(const s of result.services){
          if(s.error)throw Error(disp+" / "+s.name+" · "+s.error);
          text($("plans"),(s.target===s.current||s.target===s.current+":latest"?"同标签更新":"跨版本升级")+" · "+s.name+" · "+s.current+" → "+s.target+" ("+s.digest.slice(0,19)+")");
        }
        if(!result.plan)throw Error(disp+" 预览失败");
        showVolumes(result.services[0],p,fields,!isMulti);
        plans.push(result.plan);
      }catch(err){
        if(!isMulti)throw err;
        failedCount++;
        text($("plans"),disp+" · 跳过："+err.message,"bad");
      }
    }
    if(!plans.length)throw Error("没有可提交的更新计划");
    $("apply").textContent=plans.length>1?"🚀 全部加入后台队列 ("+plans.length+" 项)":"备份并更新";
    if(failedCount)$("notice").textContent="已生成 "+plans.length+" 项更新计划，另有 "+failedCount+" 项预览失败已跳过。";
    $("review").showModal();
  }catch(e){$("notice").textContent=e.message;$("notice").scrollIntoView()}
  finally{
    waiting=false;
    if(triggerBtn){triggerBtn.disabled=false;triggerBtn.textContent=origLabel;}
    refresh();
    $("preview").textContent="预览更新 →";
  }
}
$("preview").onclick=()=>previewRows(rows.filter(r=>box(r).checked), null);
if($("select-updatable"))$("select-updatable").onclick=()=>{
  for(const r of rows){
    if(elevated(r)||r.hidden||r.dataset.updating||r.dataset.available!=="1"||r.dataset.locked==="1"||r.dataset.limit)continue;
    const sel=pick(r);
    if(!sel.value&&sel.options.length>1)sel.value=sel.options[1].value;
    if(sel.value){box(r).disabled=false;box(r).checked=true;}
    syncRowUpdateBtn(r);
  }
  refresh();
};
async function runBatchUpdateAll(){
  if(waiting)return;
  const checked=rows.filter(r=>!elevated(r)&&!r.hidden&&box(r).checked);
  const targets=checked.length?checked:batchUpdatableRows();
  if(!targets.length)return;
  const btn=$("batch-update-all");
  const unmanaged=targets.filter(r=>r.dataset.limit==="未托管");
  if(unmanaged.length){
    await queueAdoptions(unmanaged,targets);
    return;
  }
  previewAdopted(targets,btn);
}
function previewAdopted(targets,btn){
  const ready=[];
  for(const r of targets){
    if(r.dataset.limit)continue;
    const sel=pick(r);
    if(!sel.value&&sel.options.length>1)sel.value=sel.options[1].value;
    if(!sel.value)continue;
    box(r).disabled=false;
    box(r).checked=true;
    syncRowUpdateBtn(r);
    ready.push(r);
  }
  refresh();
  if(!ready.length){
    $("notice").textContent="没有可预览的容器，请查看任务历史";
    return;
  }
  previewRows(ready, btn);
}
if($("batch-update-all"))$("batch-update-all").onclick=runBatchUpdateAll;
async function submit(data){
  if(waiting)return;
  $("notice").textContent="正在加入后台更新队列…";
  waiting=true;refresh();$("apply").disabled=true;
  try{
    let res=await post("submit",data);
    if(res.runtime_review){
      const {name,warning,stamp}=res.runtime_review;
      if(!await confirmIdentity(name,"确认启动用户变更",res.runtime_review.reminder||warning,"确认切换",res.runtime_review)){
        $("notice").textContent="已取消切换";return;
      }
      const fields=new URLSearchParams(data);
      fields.set("runtime_confirm",name);
      fields.set("runtime_stamp",stamp);
      res=await post("submit",fields);
      if(res.runtime_review)throw new Error("启动配置变化，请重新预览");
    }
    updatePending=true;busy=true;previous="";
    $("notice").classList.add("ok");
    $("notice").textContent=res&&res.appended
      ?"✅ 已追加到后台更新队列（当前有任务执行中，将按顺序自动更新，可继续接管/追加或离开页面）"
      :"✅ 已提交后台异步更新（无需停留等待，可继续接管或追加其他容器，完成后自动推送通知）";
    for(const r of rows)box(r).checked=false;
    await historyList();
  }catch(e){$("notice").classList.remove("ok");$("notice").textContent=e.message;$("notice").scrollIntoView()}
  finally{waiting=false;$("apply").disabled=false;refresh()}
}
$("apply").onclick=async()=>{
  const proof=privilegedReview?await privilegedConfirm(privilegedReview,"确认更新"):{};
  if(!proof)return;
  $("review").close();
  const mounts=Object.fromEntries([...$("plans").querySelectorAll("[data-volume-target]")]
    .filter(i=>i.value.trim()).map(i=>[i.dataset.volumeTarget,i.value.trim()]));
  if(Object.keys(mounts).length)proof.volume_paths=JSON.stringify(mounts);
  submit([...plans.map(token=>["plan",token]),...Object.entries(proof)]);
};
$("cancel-queue").onclick=async()=>{
  try{
    const res=await post("cancel",{});
    $("notice").textContent=res.message;
    previous="";await historyList();
  }catch(e){$("notice").textContent=e.message}
};
let records=[];
const filter=$("job-filter");
function matchesJob(j){
  if(!filter.value)return true;
  if(filter.value==="已取消")return j.status==="已取消";
  return j.status==="失败" && (filter.value==="failed" || j.category===filter.value);
}
function showJobs(){
  const visible=records.filter(matchesJob);
  for(const [i,row] of [...$("jobs").querySelectorAll(".job")].entries())row.hidden=!matchesJob(records[i]);
  $("job-count").textContent=visible.length+" / "+records.length+" 条";
  const targets=visible.filter(j=>j.retry && j.batch===records[0].batch);
  $("retry-batch").disabled=waiting||!targets.length;
  $("retry-batch").textContent="重试最近一批失败项 ("+targets.length+")";
  $("retry-batch").onclick=()=>retryJobs(targets);
}
filter.onchange=showJobs;
async function retryJobs(jobs){
  if(waiting||scanning)return;
  if(jobs[0]?.retry?.adopt){
    const items=jobs.map(j=>rows.find(r=>"adopt-"+r.dataset.id.slice(0,20)===j.project&&
      r.dataset.name===j.changes&&r.dataset.limit==="未托管"&&!r.dataset.adopting&&r.dataset.locked!=="1"&&!elevated(r))).filter(Boolean);
    const normal=items.filter(r=>!r.dataset.replaceId);
    if(normal.length)return queueAdoptions(normal);
    if(items.length)return items[0].querySelector(".adopt")?.click();
    $("notice").textContent="容器状态已变化，请刷新后核对接管状态";return;
  }
  privilegedReview=rows.find(r=>elevated(r)&&jobs.some(j=>j.project===r.dataset.project&&Object.hasOwn(j.retry.tags,r.dataset.service)))||null;
  if(privilegedReview&&(jobs.length!==1||privilegedReview.dataset.granted!=="1")){
    alert("特权容器请单独授权后重新预览");return;
  }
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
      showVolumes(result.services[0],j.project,fields,jobs.length===1);
      plans.push(result.plan);
    }
    $("notice").textContent=plans.length?"":"已是目标版本，无需重试";
    if(plans.length)$("review").showModal();
  }catch(e){plans=[];$("notice").textContent="重试未提交 · "+e.message}
  finally{waiting=false;refresh();showJobs()}
}
const completedProjects=new Set();
function rescanCurrent(r,id,ref){
  r.dataset.id=id;r.dataset.ref=ref;
  r.querySelector("code").textContent=ref;
  for(const key of ["offline","skip","sourceChanged","scanNote"])delete r.dataset[key];
  r.querySelector(".check").disabled=false;
  scan(r);
}
function syncFinishedRows(data){
  let snapshot;
  const prior=new Map(records.map(j=>[j.id,j.status]));
  const latest=new Set();
  for(const j of data.jobs){
    if(j.action==="接管"||latest.has(j.project))continue;
    latest.add(j.project);
    if(!["成功","无需更新"].includes(j.status))continue;
    const cid=Object.keys(data.adopted||{}).find(id=>data.adopted[id]===j.project);
    for(const r of rows.filter(r=>r.dataset.project===j.project)){
      if(!(cid&&cid!==r.dataset.id)&&(!records.length||prior.get(j.id)===j.status))continue;
      completedProjects.add(j.project);
      box(r).checked=false;box(r).disabled=true;pick(r).disabled=true;
      for(const key of ["available","same","upgrade","checked","failed","retry"])delete r.dataset[key];
      syncRowUpdateBtn(r);
      const check=r.querySelector(".check");
      check.disabled=true;check.textContent="任务已完成";
      r.querySelector(".note").textContent="正在同步容器状态…";
      if(cid&&data.adopted_refs?.[cid]&&!elevated(r)){
        rescanCurrent(r,cid,data.adopted_refs[cid]);
      }else if(r.dataset.managed==="1"&&!elevated(r)){
        snapshot??=api("/update-center?snapshot=1");
        const original=r.dataset.id;
        snapshot.then(({rows:list})=>{
          if(original!==r.dataset.id)return;
          const current=list.find(x=>x.project===j.project&&x.service===r.dataset.service&&x.name===r.dataset.name);
          if(current&&!current.locked&&!current.limit&&!current.elevated)rescanCurrent(r,current.id,current.ref);
          else r.querySelector(".note").textContent="任务已完成，待队列结束同步列表";
        }).catch(()=>{r.querySelector(".note").textContent="同步失败，请刷新页面"});
      }else r.querySelector(".note").textContent="任务已完成，待队列结束同步列表";
    }
  }
}
function syncActiveJobs(data){
  const active=new Map();
  for(const j of data.jobs||[]){
    if(j.action==="接管"||!["进行中","等待"].includes(j.status)||!j.project)continue;
    const prev=active.get(j.project);
    if(!prev||j.status==="进行中")active.set(j.project,j);
  }
  for(const r of rows){
    const job=r.dataset.project?active.get(r.dataset.project):null;
    const check=r.querySelector(".check");
    const note=r.querySelector(".note");
    if(job){
      if(!r.dataset.updating&&note)r.dataset.prevNote=note.textContent;
      r.dataset.updating=job.status;
      r.dataset.updatingAction=job.action||"更新";
      r.dataset.updatingMsg=job.message||"";
      r.classList.add("is-updating");
      box(r).checked=false;
      box(r).disabled=true;
      pick(r).disabled=true;
      if(check)check.disabled=true;
      if(note){
        const act=job.action||"更新";
        const prefix=job.status==="进行中"?`🔄 正在${act}`:`🕒 排队等待${act}`;
        note.textContent=job.message?`${prefix} · ${job.message}`:prefix;
      }
      syncRowUpdateBtn(r);
    }else if(r.dataset.updating){
      delete r.dataset.updating;
      delete r.dataset.updatingAction;
      delete r.dataset.updatingMsg;
      r.classList.remove("is-updating");
      if(!completedProjects.has(r.dataset.project)){
        const canSelect=!r.dataset.limit&&r.dataset.locked!=="1"&&r.dataset.available==="1";
        pick(r).disabled=r.dataset.available!=="1"||r.dataset.locked==="1";
        box(r).disabled=!canSelect||!pick(r).value;
        if(check)check.disabled=Boolean(r.dataset.offline);
        if(note&&"prevNote" in r.dataset)note.textContent=r.dataset.prevNote;
      }
      delete r.dataset.prevNote;
      syncRowUpdateBtn(r);
    }
  }
}
async function historyList(){
  try{
    const data=await api("/update-center/history"), key=JSON.stringify(data);
    if(previous===key&&(!updatePending||data.busy))return;
    previous=key;
    const batch=data.jobs.length?data.jobs.filter(j=>j.batch===data.jobs[0].batch):[];
    const done=batch.filter(j=>["成功","失败","无需更新","已取消"].includes(j.status));
    const failCount=done.filter(j=>j.status==="失败").length;
    reconcileAdoptions(data);
    syncFinishedRows(data);
    syncActiveJobs(data);
    if(data.jobs.some(j=>j.action!=="接管"&&["进行中","等待"].includes(j.status)))updatePending=true;
    if(updatePending&&!data.busy&&!waiting&&!document.querySelector("dialog[open]")){
      updatePending=false;
      const affected=new Set([...completedProjects,...batch.map(j=>j.project)]);
      completedProjects.clear();
      for(const r of rows.filter(r=>affected.has(r.dataset.project))){
        box(r).checked=false;box(r).disabled=true;pick(r).disabled=true;
        r.querySelector(".check").disabled=true;
        r.querySelector(".note").textContent="任务已完成，正在自动刷新…";
        delete r.dataset.available;
        delete r.dataset.same;
        delete r.dataset.upgrade;
        syncRowUpdateBtn(r);
      }
      const summary="更新任务已完成（完成 "+done.length+" / "+batch.length+" · 失败 "+failCount+"）";
      const targetUrl=buildCleanReloadUrl();
      try{
        sessionStorage.setItem("dm-uc-done-banner",JSON.stringify({
          message:summary+"，容器列表与版本状态已自动刷新。",
          projects:[...affected],
          ts:Date.now()
        }));
      }catch{}
      $("notice").textContent=summary+"，正在自动刷新页面… ";
      const link=document.createElement("a");link.href=targetUrl;link.textContent="立即刷新";$("notice").append(link);
      triggerAutoReload(targetUrl);
    }
    busy=data.busy;refresh();
    const waitingJobs=data.jobs.filter(j=>j.status==="等待");
    $("cancel-queue").hidden=!waitingJobs.length;
    if(!busy&&batch.length){
      const link=document.createElement("a");link.href=buildCleanReloadUrl();link.textContent="手动刷新 ↻";
      $("progress").parentElement.querySelector("a")?.remove();
      $("progress").after(link);
    }
    const runningCnt=typeof data.running_count==="number"?data.running_count:data.jobs.filter(j=>j.status==="进行中").length;
    const queuedCnt=typeof data.queued_count==="number"?data.queued_count:waitingJobs.length;
    $("progress").textContent=busy
      ?`🔄 后台队列执行中 · 进行中 ${runningCnt} · 排队 ${queuedCnt}（可继续接管或追加其他容器）`
      :(batch.length?"最近一批 · 完成 "+done.length+" / "+batch.length+" · 失败 "+failCount:"");
    const activeTotal=runningCnt+queuedCnt;
    const bar=document.querySelector("progress");bar.hidden=!busy;bar.max=Math.max(batch.length,activeTotal,1);bar.value=busy?done.length:batch.length;
    records=data.jobs;
    for(const category of new Set(records.map(j=>j.category).filter(Boolean))){
      if(![...filter.options].some(o=>o.value===category))filter.add(new Option(category,category));
    }
    const projectLabel=p=>{
      if(!p||!p.startsWith("adopt-"))return p;
      const matched=rows.find(r=>r.dataset.project===p);
      return matched?(matched.dataset.alias||matched.dataset.name):p;
    };
    $("jobs").replaceChildren();
    if(!data.jobs.length)text($("jobs"),"暂无更新或回滚记录","note");
    for(const j of data.jobs){
      const row=text($("jobs"),"","job"), info=text(row,(j.action==="接管"?j.changes:projectLabel(j.project))+" · "+j.action);
      text(info,new Date(j.started*1000).toLocaleString()+(j.action==="接管"?"":" · "+j.changes),"note");
      const state=text(row,j.status+" · "+j.message,j.status==="失败"?"bad":j.status==="成功"?"good":"");
      text(state,j.delivery,"note");
      if(j.diagnostic){
        const fold=document.createElement("details"), title=document.createElement("summary"), log=document.createElement("pre");
        title.textContent="失败诊断（末 50 行错误摘要）";
        log.textContent=j.diagnostic;
        log.style.cssText="white-space:pre-wrap;max-height:14rem;overflow:auto";
        fold.append(title,log);state.append(fold);
      }
      if(j.status==="等待"){
        const b=document.createElement("button");b.className="cancel-job";b.textContent="取消排队";
        b.onclick=async()=>{await post("cancel",{id:j.id});previous="";await historyList()};row.append(b);
      }
      if(j.retry){
        const b=document.createElement("button");b.textContent=j.retry.adopt?"重试接管":"重新预览";b.disabled=waiting;
        b.onclick=()=>retryJobs([j]);row.append(b);
      }
      if(j.rollback){
        const b=document.createElement("button");b.textContent="回滚镜像";b.disabled=waiting;
        b.onclick=async()=>{
          const r=rows.find(r=>elevated(r)&&r.dataset.project===j.project&&(j.rollback_services||[]).includes(r.dataset.service));
          if(r&&r.dataset.granted!=="1"){alert("请先为当前容器单独授权");return}
          const proof=r?await privilegedConfirm(r,"确认回滚"):(confirm("确认回滚 "+j.project+" 的镜像和配置？数据库和数据卷保持现状。")?{}:null);
          if(proof)submit({rollback:j.id,...proof});
        };row.append(b);
      }
    }
    showJobs();
  }catch(e){$("progress").textContent=e.message;previous=""}
}
async function poll(){await historyList();setTimeout(poll,busy?1200:6000)}
poll();refresh();
document.querySelectorAll(".close").forEach(b=>b.onclick=()=>b.closest("dialog").close());
function syncAdoptButton(r){
  const btn=r.querySelector(".adopt");
  if(!btn)return;
  if(r.dataset.locked==="1"){btn.disabled=true;btn.textContent="已锁定";return}
  btn.disabled=!!r.dataset.adopting;
  if(btn.disabled){btn.textContent="后台接管中…";return}
  const target=pick(r).value;
  btn.classList.toggle("adopt-ready",Boolean(target));
  btn.textContent=r.dataset.replaceId?"重新绑定":target?"接管并更新 →":"一键接管";
}
function syncRowUpdateBtn(r){
  const btn=r.querySelector(".row-update-btn");
  if(!btn)return;
  const upStatus=r.dataset.updating||"";
  if(upStatus){
    const act=r.dataset.updatingAction||"更新";
    const running=upStatus==="进行中";
    btn.hidden=false;
    btn.disabled=false;
    btn.classList.remove("primary");
    btn.classList.toggle("is-running",running);
    btn.classList.toggle("is-queued",!running);
    btn.textContent=running?`⏳ ${act}中…`:`🕒 排队${act}中`;
    btn.title=r.dataset.updatingMsg?`${upStatus} · ${r.dataset.updatingMsg}（点击查看下方进度）`:`${upStatus}，点击查看下方任务进度`;
    return;
  }
  btn.classList.remove("is-running","is-queued");
  btn.classList.add("primary");
  const canUpdate=r.dataset.available==="1"&&!r.dataset.limit&&r.dataset.locked!=="1";
  btn.hidden=!canUpdate;
  if(!canUpdate)return;
  const selVal=pick(r).value||"";
  const curTag=r.dataset.currentTag||"";
  const isUpgrade=(selVal&&selVal!==curTag)||(!selVal&&r.dataset.upgrade==="1"&&r.dataset.same!=="1");
  btn.textContent=isUpgrade?"⬆ 升级":"⬆ 更新";
  btn.title=isUpgrade?"一键预览并升级到推荐/所选版本":"一键预览并更新当前标签镜像";
}
function applyAdoptedRow(r, project){
  Object.assign(r.dataset,{project,replaceId:"",service:"container",limit:""});
  r.querySelector("b").dataset.caption=r.dataset.alias||"";
  r.querySelector("small").textContent="已接管 · 独立更新"+(r.dataset.note?" · "+r.dataset.note:"");
  box(r).removeAttribute("title");
  r.querySelector(".adopt-wrap")?.remove();
  if(!r.querySelector(".lock-btn")){
    const lock=document.createElement("button");
    lock.className="ghost small-btn lock-btn";
    lock.type="button";lock.textContent="🔒 锁定";lock.dataset.locked="0";
    lock.onclick=()=>toggleLock(r,lock);
    r.querySelector(".row-actions").append(lock);
  }
}
function adoptableRows(){
  return rows.filter(r=>!r.hidden&&!r.dataset.replaceId&&!r.dataset.adopting&&!elevated(r)&&r.dataset.locked!=="1"&&r.dataset.limit==="未托管");
}
function markAdopting(r,value){
  if(value)r.dataset.adopting=value;
  else delete r.dataset.adopting;
  syncAdoptButton(r);
}
async function queueAdoptions(items,preview=null,replaceId=""){
  if(items.some(r=>r.dataset.replaceId&&r.dataset.replaceId!==replaceId)){
    $("notice").textContent="同名容器已变化，请单独点击重新绑定";return;
  }
  if(!items.length||items.length>100){
    $("notice").textContent="每次请选择 1 至 100 个容器";return;
  }
  const fields=new URLSearchParams();
  if(replaceId)fields.set("replace_id",replaceId);
  for(const r of items){
    fields.append("id",r.dataset.id);fields.append("name",r.dataset.name);
    markAdopting(r,"sending");
  }
  refresh();
  try{
    const result=await post("adopt-queue",fields);
    for(const r of items)markAdopting(r,result.jobs[r.dataset.id]||"");
    if(preview&&!result.skipped)adoptionPreviews.set(result.batch,{jobs:Object.values(result.jobs),preview});
    $("notice").textContent="已提交 "+result.queued+" 个后台接管任务"+(result.skipped?"，跳过重复 "+result.skipped+" 项":"")+"。可离开页面，在任务历史查看结果。"+(preview?"留在本页可继续预览，离开后不会自动更新。":"");
    previous="";busy=true;
    historyList();
  }catch(e){
    items.forEach(r=>markAdopting(r,""));
    $("notice").textContent="接管提交失败 · "+e.message;refresh();
  }
}
function reconcileAdoptions(data){
  const byId=new Map(data.jobs.map(j=>[j.id,j]));
  const active=new Map(data.jobs.filter(j=>j.action==="接管"&&["等待","进行中"].includes(j.status)).map(j=>[j.project,j.id]));
  for(const r of rows){
    if(r.dataset.limit!=="未托管"||elevated(r))continue;
    const project=data.adopted?.[r.dataset.id];
    if(project){
      markAdopting(r,"");
      applyAdoptedRow(r,project);
      box(r).disabled=!pick(r).value;
      syncRowUpdateBtn(r);

    }else{
      const id=active.get("adopt-"+r.dataset.id.slice(0,20));
      const job=byId.get(Number(r.dataset.adopting));
      if(id)markAdopting(r,id);
      else if(job){
        markAdopting(r,"");
        r.querySelector(".note").textContent=job.message;
      }
    }
  }
  for(const [batch,{jobs,preview}] of adoptionPreviews){
    if(jobs.some(id=>["等待","进行中"].includes(byId.get(id)?.status)))continue;
    adoptionPreviews.delete(batch);
    if(waiting||document.querySelector("dialog[open]")||jobs.some(id=>byId.get(id)?.status!=="成功")){
      $("notice").textContent="接管批次已结束，请查看任务历史并手动预览更新。";
    }else previewAdopted(preview,null);
  }
}
let batchChoices=[];
function countChoices(){
  const n=batchChoices.filter(x=>x.check.checked).length;
  $("batch-adopt-count").textContent="已选 "+n+" / "+batchChoices.length+" 项 · 每批最多 100 项";
  $("batch-adopt-toggle").checked=n===batchChoices.length;
  $("batch-adopt-toggle").indeterminate=n>0&&n<batchChoices.length;
  $("batch-adopt-confirm").disabled=!n||n>100;
}
$("batch-adopt").onclick=()=>{
  const list=$("batch-adopt-list");list.replaceChildren();
  batchChoices=adoptableRows().map((r,i)=>{
    const label=document.createElement("label"),check=document.createElement("input");
    check.type="checkbox";check.checked=i<100;check.onchange=countChoices;
    label.append(check);
    const info=text(label,rowDisplayName(r));
    const detail=document.createElement("small");
    detail.textContent=(r.dataset.alias?r.dataset.name+" · ":"")+r.dataset.ref;
    info.append(detail);list.append(label);
    return {r,check};
  });
  countChoices();$("batch-adopt-modal").showModal();
};
$("batch-adopt-toggle").onchange=e=>{
  batchChoices.forEach(x=>x.check.checked=e.target.checked);countChoices();
};
$("batch-adopt-confirm").onclick=()=>{
  const items=batchChoices.filter(x=>x.check.checked&&!x.r.dataset.adopting&&x.r.dataset.limit==="未托管").map(x=>x.r);
  $("batch-adopt-modal").close();queueAdoptions(items);
};
let adoptRow=null;
function executeAdopt(andPreview){
  const r=adoptRow;
  if(!r||r.dataset.adopting||r.dataset.limit!=="未托管")return;
  $("adopt-modal").close();
  queueAdoptions([r],andPreview?[r]:null,r.dataset.replaceId);
}
if($("adopt-only-btn"))$("adopt-only-btn").onclick=()=>executeAdopt(false);
if($("adopt-preview-btn"))$("adopt-preview-btn").onclick=()=>executeAdopt(true);
for(const btn of document.querySelectorAll(".adopt")){
  const item=btn.closest(".item");
  syncAdoptButton(item);
  btn.onclick=()=>{
    const r=item;
    if(r.dataset.adopting||r.dataset.locked==="1")return;
    adoptRow=r;
    const target=pick(r).value;
    const label=r.dataset.alias?`${r.dataset.alias}（${r.dataset.name}）`:r.dataset.name;
    $("adopt-title").textContent=target?"接管并更新外部容器":"接管外部容器";
    $("adopt-desc").textContent=target?`${label}  ·  目标版本：${target}`:label;
    $("adopt-msg").textContent="";
    $("adopt-preview-btn").hidden=!target;
    $("adopt-only-btn").textContent=target?"仅接管":"确认接管";
    if(r.dataset.replaceId){
      $("adopt-title").textContent="重新绑定同名容器";
      $("adopt-desc").textContent=r.dataset.name+" · "+r.dataset.replaceId.slice(0,12)+" → "+r.dataset.id.slice(0,12);
      $("adopt-msg").textContent="保留历史记录，解除旧镜像回滚点。仅当旧容器已不存在时生效。";
      $("adopt-preview-btn").hidden=true;
      $("adopt-only-btn").textContent="确认重新绑定";
    }
    $("adopt-modal").showModal();
  };
}


let ucMetaRow=null;
for(const btn of document.querySelectorAll(".meta-btn")){
  btn.onclick=()=>{
    const r=btn.closest(".item");
    ucMetaRow=r;
    $("uc-meta-target").textContent="容器名："+r.dataset.name;
    $("uc-meta-alias").value=r.dataset.alias||"";
    $("uc-meta-note").value=r.dataset.note||"";
    $("uc-meta-msg").textContent="";
    $("uc-meta-modal").showModal();
  };
}
if($("uc-meta-form")){
  $("uc-meta-form").onsubmit=async e=>{
    e.preventDefault();
    const r=ucMetaRow;
    if(!r)return;
    const saveBtn=$("uc-meta-save"), msg=$("uc-meta-msg");
    saveBtn.disabled=true;msg.textContent="正在保存…";
    try{
      const data=await api("/docker/containers/meta",new URLSearchParams({
        name:r.dataset.name,alias:$("uc-meta-alias").value.trim(),note:$("uc-meta-note").value.trim()
      }));
      r.dataset.alias=data.alias||"";
      r.dataset.note=data.note||"";
      r.querySelector("b").dataset.caption=r.dataset.alias||"";
      const baseSub=r.querySelector("small").textContent.startsWith("已接管")?"已接管 · 独立更新":r.dataset.name;
      r.querySelector("small").textContent=baseSub+(r.dataset.note?" · "+r.dataset.note:"");
      $("uc-meta-modal").close();
      refresh();
    }catch(err){msg.textContent=err.message}
    finally{saveBtn.disabled=false}
  };
}
