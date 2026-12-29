(() => {
  const id = key => document.getElementById(key);
  const modal = id("repairs"), list = id("repairs-list"), filter = id("repairs-filter");
  if (!modal) return;
  let items = [], generation = 0, timer;
  const note = text => { id("repairs-note").textContent = text; };
  function add(parent, tag, text) {
    const el = document.createElement(tag);
    el.textContent = text || "";
    parent.append(el);
    return el;
  }
  async function api(payload, url="/store/repairs") {
    const headers = {"X-Requested-With":"XMLHttpRequest","X-CSRF-Token":document.querySelector('input[name=csrf]')?.value || document.body.dataset.csrf || ''};
    const opts = {headers,cache:"no-store"};
    if (payload) {
      opts.method = "POST";
      if (payload instanceof URLSearchParams) opts.body = payload;
      else { headers["Content-Type"]="application/json"; opts.body=JSON.stringify(payload); }
    }
    const response = await fetch(url,opts);
    const result = await response.json().catch(()=>null);
    if (!response.ok || !result) throw Error(result?.message || "请求失败，请刷新重试");
    return result;
  }
  function button(parent,text,fn) {
    const b=add(parent,"button",text);
    b.type="button";
    b.onclick=async()=>{
      b.disabled=true;
      try {await fn();} catch(e){note(e.message);} finally {b.disabled=false;}
    };
    return b;
  }
  function field(parent,label,value,tag="input") {
    const el=add(add(parent,"label",label),tag);
    el.value=value;
    el.autocomplete="off";
    return el;
  }
  async function preview(item,box) {
    const identity=item.identity;
    box.replaceChildren();
    box.hidden=false;
    box.textContent="读取模板与变量名…";
    let plan;
    try {plan=await api({identity});}
    catch(e){box.textContent=e.message;return;}
    if(!box.isConnected)return;
    box.replaceChildren();
    add(box,"strong",plan.changes.length?"拟修改以下配置":"保留现有配置，转入人工检查");
    for(const line of [...plan.changes,...plan.warnings])add(box,"small",line);
    if(plan.ports.length)add(box,"small","需确认的容器端口 "+plan.ports.join(", ")+"。Host 模式会直接使用宿主机网络，请核对实际监听地址。");
    const env=plan.files.map(f=>{
      const label=f.service+" · "+f.path+(f.optional?"（可选）":"")+(f.example?" · 仅参考示例变量名":"");
      add(box,"small",label);
      if(f.keys && !f.keys.length) {
        add(box,"small","已自动适配，无需填写。");
        return ()=>"";
      }
      if(f.keys?.length) {
        const entries=f.keys.map(k=>[k,field(box,k+((f.optional||f.optional_keys?.includes(k))?"（可选）":"（必填）"),"")]);
        for(const [,input] of entries) input.type="password";
        const allowEmpty=field(box,"保留其余空值（请确认不需要对应功能） ","");
        allowEmpty.type="checkbox";
        return ()=>entries.filter(([,input])=>input.value||allowEmpty.checked).map(([k,input])=>k+"="+input.value).join("\n");
      }
      const area=field(box,"未提供变量名，请逐行填写 KEY=值（明文输入）","","textarea");
      return ()=>area.value;
    });
    if(env.length)add(box,"small","使用字面值，不加载上游密码。请核对空值，勿留空必需的凭据。请逐项核对，部署后配置会保存到项目。");
    const images=plan.builds.map(k=>[k,field(box,k+" · 预构建镜像（确认后检查架构）",plan.images?.[k]||"")]);
    const agree=field(box,"已检查以上变化，生成独立草稿 ","");
    agree.type="checkbox";
    const msg=add(box,"p");
    button(box,"检查并打开草稿",async()=>{
      if(!agree.checked){msg.textContent="请先确认拟修改的配置。";return;}
      msg.textContent="正在复核…";
      try {
        const d=await api({identity,action:"apply",digest:plan.digest,confirmed:true,
          values:Object.fromEntries(env.map((read,i)=>[i,read()])),
          images:Object.fromEntries(images.map(([key,input])=>[key,input.value]))});
        if(!box.isConnected||!modal.open)return;
        const editor=id("compose-editor-modal"), yaml=id("compose-yaml-input");
        if(yaml.value.trim()&&!confirm("替换编辑器中尚未部署的内容？")){msg.textContent="已保留编辑器内容。";return;}
        modal.close();
        id("compose-project-name").value=d.slug;
        yaml.value=d.spec;
        window.dmComposeForm?.setMode("raw");
        const warnings=id("compose-raw-warnings");
        warnings.hidden=false;
        warnings.replaceChildren();
        for(const line of [...d.risks,...d.checks.map(c=>c.item+" · "+c.detail)])add(warnings,"p",line);
        id("compose-yaml-status").textContent="草稿尚未部署。请核对变量、路径及检查结果。";
        const undo=button(warnings,"撤销草稿",async()=>{
          if(yaml.value!==d.spec&&!confirm("放弃本次草稿及后续修改？"))return;
          yaml.value="";
          id("compose-project-name").value="";
          editor.close();
          await api({identity,action:"discard"});
        });
        editor.addEventListener("close",()=>undo.remove(),{once:true});
        editor.showModal();
      } catch(e){msg.textContent=e.message;}
    });
    button(box,"取消方案",()=>{box.replaceChildren();box.hidden=true;});
  }
  const visible=()=>items.filter(x=>!filter.value||x.label===filter.value);
  async function recheck(rows) {
    if(!rows.length)return;
    const body=new URLSearchParams({recheck:"1"});
    rows.forEach(x=>body.append("identity",x.identity));
    const result=await api(body,"/store/precheck");
    note(result.message);
    if(!result.running)return;
    clearTimeout(timer);
    const poll=async()=>{
      if(!modal.open)return;
      try {
        const state=await api(null,"/store/precheck/status");
        if(!state.running){await refresh();note("预检结束，请刷新商店列表查看最新分类。");return;}
        note("重检进度 "+state.done+"/"+state.total);
        timer=setTimeout(poll,1800);
      }catch(e){note(e.message);}
    };
    timer=setTimeout(poll,1200);
  }
  function render(){
    generation++;
    list.replaceChildren();
    const rows=visible();
    note(rows.length+" 项 · 通用规则已在预检时自动运行。仅需核对剩余配置或权限，不会自动部署。");
    for(const x of rows){
      const section=add(list,"section"), header=add(section,"header");
      add(header,"strong",x.name+" · "+x.source);
      add(header,"span",x.label);
      button(header,"单项重检",()=>recheck([x]));
      const box=document.createElement("article");
      box.hidden=true;
      button(header,"查看方案",()=>preview(x,box));
      add(section,"small",new Date(x.time*1000).toLocaleString()+" · "+x.path);
      add(section,"small",x.reason);
      section.append(box);
    }
  }
  async function refresh(history=false){
    const seq=++generation;
    note("读取预检记录…");
    try {
      const d=await api();
      if(seq!==generation)return;
      items=d.items;
      const current=filter.value;
      filter.replaceChildren(new Option("全部待处理",""));
      for(const label of new Set(items.map(x=>x.label)))filter.add(new Option(label,label));
      if(items.some(x=>x.label===current))filter.value=current;
      if(!history){render();return;}
      list.replaceChildren();
      note("最近 "+d.events.length+" 条修复事件 · 不保存变量值");
      for(const [ts,n,a] of d.events)add(list,"p",new Date(ts*1000).toLocaleString()+" · "+n+" · "+a);
    }catch(e){note(e.message);}
  }
  modal.addEventListener("close",()=>{generation++;clearTimeout(timer);list.replaceChildren();});
  filter.onchange=render;
  id("repairs-reload").onclick=()=>refresh();
  id("repairs-history").onclick=()=>refresh(true);
  id("repairs-retry").onclick=()=>recheck(visible()).catch(e=>note(e.message));
  id("repairs-batch").onclick=async()=>{
    render();
    const seq=generation,rows=visible(),boxes=list.querySelectorAll("article");
    for(let i=0;i<rows.length&&seq===generation;i++){
      note("生成方案 "+(i+1)+"/"+rows.length+" · 不会部署");
      await preview(rows[i],boxes[i]);
    }
    if(seq===generation)note("方案已生成，请逐项核对后再打开草稿。");
  };
  document.addEventListener("click",e=>{
    if(e.target.closest("#repairs-open")){modal.showModal();refresh();}
  });
})();