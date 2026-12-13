"use strict";
(()=>{
 const get=id=>document.getElementById(id), root=get("topology");
 const nets=JSON.parse(root.dataset.networks), containers=JSON.parse(root.dataset.candidates);
 const conflicts=JSON.parse(root.dataset.conflicts);
 const live=get("map-live");
 get("map-refresh").onclick=()=>location.reload();
 try {live.checked=sessionStorage.getItem("map-live")==="yes"} catch {}
 live.onchange=()=>{try {sessionStorage.setItem("map-live",live.checked?"yes":"no")} catch {}};
 setInterval(()=>{
   if(live.checked && !document.hidden && !document.querySelector("dialog[open]") && !drag && !document.querySelector(".protect-tools input[type=search]")?.value) location.reload();
 },15000);
 const cards=[...document.querySelectorAll("article[data-network]")];
 const svg=get("net-map"), scene=svg.firstElementChild, readout=get("net-readout");
 let scale=1,x=0,y=0,drag=null,moved=false,vertices=[],edges=[];
 function shape(parent,tag,props,text){
   const node=document.createElementNS(svg.namespaceURI,tag);
   for(const [key,value] of Object.entries(props))node.setAttribute(key,value);
   if(text)node.textContent=text;
   parent.append(node);return node;
 }
 function position(){
   scene.setAttribute("transform","translate("+x+" "+y+") scale("+scale+")");
 }
 function zoom(f){
   const next=Math.min(4,Math.max(.08,scale*f)),ratio=next/scale;
   x=(1-ratio)*svg.clientWidth/2+ratio*x;y=(1-ratio)*svg.clientHeight/2+ratio*y;
   scale=next;position();
 }
 function update(){
   for(const v of vertices)v.el.setAttribute("transform","translate("+v.x+" "+v.y+")");
   for(const {a,b,line} of edges){
     const mid=(a.x+196+b.x)/2;
     line.setAttribute("d","M"+(a.x+196)+" "+(a.y+24)+" C"+mid+" "+(a.y+24)+" "+mid+" "+(b.y+24)+" "+b.x+" "+(b.y+24));
   }
   position();
 }
 function inspect(v){
   const connected=new Set([v]);
   const details=[];
   for(const e of edges){
     const active=e.a===v||e.b===v;
     e.line.classList.toggle("selected",active);
     if(active){
       const other=e.a===v?e.b:e.a;
       connected.add(other);details.push(other.name+" "+e.ip);
     }
   }
   for(const n of vertices)n.el.style.opacity=connected.has(n)?1:.38;
   readout.textContent=v.name+" · "+v.detail+" ｜ "+(details.join("　·　")||"暂无连接");
 }
 function redraw(fit=false){
   scene.replaceChildren();vertices=[];edges=[];
   const members=new Map(),active=nets.filter((_,i)=>!cards[i].hidden);
   function vertex(name,detail,right,index){
     const v={name,detail,x:right?308:6,y:6+index*60};
     vertices.push(v);return v;
   }
   active.forEach((net,i)=>{
     const a=vertex(net.name,net.subnets.map(s=>s.filter(Boolean).join(" / ")).join(", ")||net.driver,false,i);
     for(const c of net.links){
       const ip=c.addresses.join(", ");
       if(!members.has(c.id))members.set(c.id,vertex(c.name,(Object.hasOwn(conflicts,c.name)?"⚠ "+conflicts[c.name].join(", ")+" · ":"")+c.state+" "+ip,true,members.size));
       const line=shape(scene,"path",{class:"edge"});
       shape(line,"title",{},ip||"未分配地址");
       edges.push({a,b:members.get(c.id),line,ip});
     }
   });
   for(const v of vertices){
     const node=v.el=shape(scene,"g",{class:v.x>200?"member":"network",role:"button",tabindex:0,"aria-label":v.name});
     shape(node,"title",{},v.name+" · "+v.detail);
     shape(node,"rect",{width:196,height:48,rx:10});
     for(const [label,top] of [[v.name,20],[v.detail,37]]){
       shape(node,"text",{x:10,y:top,class:top===20?"label":"detail"},label.length>23?label.slice(0,21)+"…":label);
     }
     node.onkeydown=e=>{if(["Enter"," "].includes(e.key)){e.preventDefault();inspect(v)}};
     node.onclick=()=>{if(!moved)inspect(v)};
   }
   const h=Math.max(active.length,members.size,1)*60;
   scale=Math.min(1,svg.clientWidth/510,fit?svg.clientHeight/h:1);
   x=(svg.clientWidth-510*scale)/2;y=Math.max(0,(svg.clientHeight-h*scale)/2);
   readout.textContent=active.length+" 个网络 · "+members.size+" 个容器 · "+edges.length+" 条连接。拖动节点或画布，点击查看地址。";
   update();
 }
 svg.onpointerdown=e=>{
   const v=vertices.find(n=>n.el.contains(e.target));
   drag={v,startX:e.clientX,startY:e.clientY,x:v?v.x:x,y:v?v.y:y};
   moved=false;(v?.el||svg).setPointerCapture(e.pointerId);
 };
 svg.onpointermove=e=>{
   if(!drag)return;
   const dx=e.clientX-drag.startX,dy=e.clientY-drag.startY;
   if(Math.hypot(dx,dy)<4&&!moved)return;
   moved=true;
   if(drag.v){drag.v.x=drag.x+dx/scale;drag.v.y=drag.y+dy/scale;update()}
   else{x=drag.x+dx;y=drag.y+dy;position()}
 };
 svg.onpointerup=svg.onpointercancel=()=>{drag=null};
 get("map-more").onclick=()=>zoom(1.3);get("map-less").onclick=()=>zoom(1/1.3);
 get("map-fit").onclick=()=>redraw(true);
 new ResizeObserver(()=>redraw()).observe(svg);
 const observer=new MutationObserver(()=>redraw());
 cards.forEach(card=>observer.observe(card,{attributes:true,attributeFilter:["hidden"]}));
 const dialog=get("net-editor"),create=get("net-create"),change=get("net-change"),op=get("net-operation");
 let net;
 get("net-close").onclick=()=>dialog.close();
 function driver(){
   const physical=create.elements.driver.value!=="bridge";
   get("net-parent").hidden=!physical;
   create.elements.parent.required=create.elements.subnet.required=physical;
 }
 create.elements.driver.onchange=driver;
 get("net-new").onclick=()=>{
   create.reset();driver();create.hidden=false;change.hidden=true;get("net-heading").textContent="创建网络";
   dialog.showModal();create.elements.name.focus();
 };
 function choices(){
   const remove=op.value==="delete",join=op.value==="connect",select=change.elements.container;
   change.action="/docker/networks/"+op.value;
   const options=containers.filter(c=>net.links.some(m=>m.id===c.id)!==join);
   select.replaceChildren(...options.map(c=>new Option(c.name,c.id)));
   get("net-members").hidden=select.disabled=remove;
   get("net-submit").disabled=remove?net.links.length>0:!options.length;
   get("net-hint").textContent=remove?(net.links.length?"有关联容器，不能删除。":"删除后无法撤销。"):
     !options.length?"没有符合条件的运行中容器。":"仅修改当前连接，重建容器后可能重置。不会断开最后一个网络。";
 }
 op.onchange=choices;
 cards.forEach((card,i)=>{
   const b=card.querySelector(".net-manage");if(!b)return;
   b.onclick=()=>{
     net=nets[i];change.hidden=false;create.hidden=true;op.value="connect";
     get("net-heading").textContent=net.name;
     get("net-summary").textContent=net.driver+" · "+net.links.length+" 个关联容器";
     change.elements.network.value=net.id;change.elements.name.value=net.name;
     choices();dialog.showModal();op.focus();
   };
 });
 for(const form of [create,change])form.onsubmit=e=>{
   const btn=form.querySelector("button");
   if(btn.disabled||form===change&&!confirm(op.selectedOptions[0].text+" · "+net.name+" "+(change.elements.container.selectedOptions[0]?.text&&!change.elements.container.disabled?change.elements.container.selectedOptions[0].text:"")+"？"))return e.preventDefault();
   btn.disabled=true;btn.textContent="正在提交…";
 };
})();
