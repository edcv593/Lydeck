(() => {
  const favs=new Set(JSON.parse(document.currentScript.dataset.favs));
  const id=x=>document.getElementById(x);
  const csrf=document.querySelector('[name=csrf]').value;
  const add=(parent,tag,text)=>{
    const node=document.createElement(tag);
    node.textContent=text;parent.append(node);return node;
  };
  function button(parent,label,fn){
    const b=add(parent,"button",label);b.type="button";
    b.onclick=async()=>{b.disabled=true;try{await fn(b)}catch(e){alert(e.message)}finally{b.disabled=false}};
    return b;
  }
  async function post(path,data){
    const res=await fetch(path,{method:"POST",headers:{"X-Requested-With":"XMLHttpRequest"},body:new URLSearchParams({...data,csrf})});
    const value=await res.json().catch(()=>({}));
    if(!res.ok)throw Error(value.message||"操作失败，请核对输入和登录状态");
    return value;
  }
  const dialog=add(document.body,"dialog","");
  window.bindStoreTools=()=>{
  id("only-favs").onchange=()=>render();
  for(const card of document.querySelectorAll("[data-store-id]")){
    const key=card.dataset.storeId;
    const title=card.querySelector("h3");
    card.dataset.starred=favs.has(key)?"yes":"no";
    title.tabIndex=0;title.role="button";title.style.cursor="pointer";title.title="详情与收藏";
    title.onkeydown=e=>{if(e.key==="Enter")title.click()};
    title.onclick=()=>{
      dialog.replaceChildren();
      button(dialog,"关闭",()=>dialog.close());
      add(dialog,"h2",title.textContent);
      add(dialog,"p",card.querySelector("p")?.textContent||"暂无简介");
      add(dialog,"p","版本 "+card.dataset.version+" · "+JSON.parse(card.dataset.category).join(" / "));
      for(const [label,url] of [["官网",card.dataset.home],["项目",card.dataset.repo]]){
        if(/^https:\/\//i.test(url)){const a=add(dialog,"a",label+" ↗ ");a.href=url;a.target="_blank";a.rel="noopener noreferrer"}
        else add(dialog,"small",label+"未提供　");
      }
      const shot=card.dataset.shot;
      if(/^https:\/\//i.test(shot)){const img=add(dialog,"img","");img.referrerPolicy="no-referrer";img.alt="截图无法加载";img.style.maxWidth="100%";img.src=shot}
      else add(dialog,"p","暂无截图");
      const target=id(card.querySelector(".store-action")?.dataset.open);
      add(dialog,"p",target?.querySelector(".store-audit")?.innerText||"请先检查模板兼容性，安装时复核架构、依赖与端口。");
      button(dialog,favs.has(key)?"取消收藏":"收藏",async b=>{
        const result=await post("/store/favorite",{key});
        if(result.favorites.includes(key))favs.add(key);else favs.delete(key);
        b.textContent=favs.has(key)?"取消收藏":"收藏";
        card.dataset.starred=favs.has(key)?"yes":"no";render();
        title.style.color=favs.has(key)?"var(--accent)":"";
      });
      dialog.showModal();
    };
  }
  for(const b of document.querySelectorAll("[data-precheck]")){
    const form=b.form, report=form.querySelector(".plan-result"),submit=form.querySelector("button.primary");
    let seq=0;
    function invalidate(){seq++;submit.disabled=true;form.elements.preview_id.value="";report.textContent=""}
    form.addEventListener("input",invalidate);form.addEventListener("change",invalidate);
    form.addEventListener("submit",e=>{if(!form.elements.preview_id.value){e.preventDefault();e.stopPropagation()}});
    form.querySelectorAll("input[name*='mount_']").forEach((field,i)=>field.placeholder="/srv/docker/"+form.closest("dialog").dataset.appKey+"/data"+i);
    form.querySelectorAll("input[name*='env_']").forEach(field=>field.title=(field.type==="password"||field.dataset.secretMask==="1")?"敏感变量，默认局部隐藏，点击输入框可查看或修改全部内容":"容器启动环境变量，可覆盖模板默认值");
    b.onclick=async()=>{
      if(!form.reportValidity())return;
      invalidate();const current=seq;b.disabled=true;report.textContent="正在核对镜像和端口…";
      try{
        const result=await post(form.action,{...Object.fromEntries(new FormData(form)),preview_only:"1"});
        if(current!==seq)return;
        report.textContent=result.checks.map(c=>({ok:"✓ ",warn:"△ ",error:"× "}[c.status]+c.item+" · "+c.detail)).join("\n")+"\n宿主机端口 "+result.ports.join(", ");
        if(result.ready){
          const toggle=form.elements.auto_ports;
          if(toggle.checked){toggle.checked=false;switchPorts(toggle)}
          result.ports.forEach((value,i)=>form.elements[i?"port_"+i:"port"].value=value);
          form.elements.preview_id.value=result.preview_id;submit.disabled=false;
        }
      }catch(e){report.textContent=e.message}finally{b.disabled=false}
    };
  }
  const custom=id("custom-store-modal"), saved=id("saved-templates"), editor=id("compose-yaml-input");
  async function list(){
    saved.replaceChildren();
    const store=await (await fetch("/store/custom",{cache:"no-store"})).json();
    for(const item of store.custom_apps){
      const row=add(saved,"section","");add(row,"strong",item.title+" ");
      button(row,"管理",async()=>{
        const call=(action,extra={})=>post("/store/template/"+action,{name:item.name,base,...extra});
        const {base,item:current}=await post("/store/template/read",{name:item.name});
        row.replaceChildren();add(row,"h3",item.title);
        const box=add(row,"textarea","");box.value=current.spec;box.rows=9;
        const url=add(row,"input","");url.value=current.url||"";url.placeholder="GitHub blob 链接（含分支或版本）";
        const diff=add(row,"pre","");
        button(row,"保存修改",async()=>{await call("edit",{spec:box.value});location.reload()});
        button(row,"预览上游差异",async()=>{
          if(box.value!==current.spec)throw Error("请先保存本地改动");
          const link=url.value,plan=await call("preview",{url:link});
          diff.textContent=plan.diff.join("\n")||"配置一致";
          button(diff,"确认同步模板",async()=>{
            if(link!==url.value||box.value!==current.spec)throw Error("请重新预览");
            await call("sync",{url:link,target:plan.target});location.reload()
          });
        });
        button(row,"删除模板",async()=>{if(confirm("仅删除模板，保留已安装应用？")){await call("delete");location.reload()}});
      });
    }
  }
  id("open-custom-store").addEventListener("click",()=>list().catch(e=>saved.textContent=e.message));
  id("open-custom-store").onclick=()=>custom.showModal();
  id("open-compose-editor").onclick=()=>id("compose-editor-modal").showModal();
  };
  window.bindStoreTools();
  const editor=id("compose-yaml-input");
  id("save-as-template").onclick=()=>{
    id("custom-store-form").elements.spec.value=editor.value;
    id("compose-editor-modal").close();id("open-custom-store").click()
  };
  const highlight=()=>{
    const pre=id("yaml-colors");pre.replaceChildren();
    for(const line of editor.value.split("\n")){
      const pos=line.indexOf(":")+1;
      add(pre,"b",line.slice(0,pos)).style.color="#0284c7";
      pre.append(line.slice(pos)+"\n");
    }
  };
  editor.addEventListener("input",highlight);
  editor.onkeydown=e=>{
    if(e.key!=="Tab"||e.shiftKey)return;
    const prefix=editor.value.slice(0,editor.selectionStart).match(/[\w_]+$/)?.[0];
    const word=prefix&&["services","image","volumes","ports","restart","environment","depends_on","healthcheck"].find(x=>x.startsWith(prefix));
    if(word){e.preventDefault();editor.setRangeText(word.slice(prefix.length)+": ",editor.selectionStart,editor.selectionEnd,"end");highlight()}
  };
})();