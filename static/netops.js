"use strict";
(()=>{
 const get=id=>document.getElementById(id), root=get("topology");
 if(!root)return;
 const nets=JSON.parse(root.dataset.networks||"[]"), containers=JSON.parse(root.dataset.candidates||"[]");
 const cards=[...document.querySelectorAll("article[data-network]")];
 const svg=get("net-map"), scene=svg&&svg.firstElementChild, readout=get("net-readout");
 const resetBtn=get("map-reset"), expandBtn=get("map-expand");
 if(!svg||!scene||!readout)return;

 const NODE_W=220, NODE_H=46, ROW_GAP=54, COL_RIGHT=360;
 let scale=1,x=0,y=0,drag=null,moved=false,vertices=[],edges=[],focused=null;

 function shape(parent,tag,props,text){
   const node=document.createElementNS(svg.namespaceURI,tag);
   for(const [key,value] of Object.entries(props))node.setAttribute(key,value);
   if(text)node.textContent=text;
   parent.append(node);return node;
 }
 function canvasSize(){
   const rect=svg.getBoundingClientRect();
   return {
     w: svg.clientWidth || rect.width || 820,
     h: svg.clientHeight || rect.height || 420,
   };
 }
 function position(){
   scene.setAttribute("transform","translate("+x.toFixed(1)+" "+y.toFixed(1)+") scale("+scale.toFixed(4)+")");
 }
 function fitBox(nodes, pad=28, maxScale=1.15){
   if(!nodes.length)return;
   let minX=Infinity,minY=Infinity,maxX=-Infinity,maxY=-Infinity;
   for(const v of nodes){
     minX=Math.min(minX,v.x);
     minY=Math.min(minY,v.y);
     maxX=Math.max(maxX,v.x+NODE_W);
     maxY=Math.max(maxY,v.y+NODE_H);
   }
   const bw=Math.max(maxX-minX, NODE_W);
   const bh=Math.max(maxY-minY, NODE_H);
   const {w,h}=canvasSize();
   scale=Math.min(maxScale, Math.max(0.14, Math.min((w-pad*2)/bw, (h-pad*2)/bh)));
   x=(w-bw*scale)/2 - minX*scale;
   y=(h-bh*scale)/2 - minY*scale;
   position();
 }
 function zoomAt(factor, cx, cy){
   const next=Math.min(3.5, Math.max(0.14, scale*factor));
   const ratio=next/scale;
   x=cx-(cx-x)*ratio;
   y=cy-(cy-y)*ratio;
   scale=next;
   position();
 }
 function zoomCenter(factor){
   const {w,h}=canvasSize();
   zoomAt(factor, w/2, h/2);
 }
 function update(){
   for(const v of vertices)v.el.setAttribute("transform","translate("+v.x+" "+v.y+")");
   for(const e of edges){
     const x1=e.a.x+NODE_W, y1=e.a.y+NODE_H/2;
     const x2=e.b.x, y2=e.b.y+NODE_H/2;
     const mid=(x1+x2)/2;
     e.line.setAttribute("d","M"+x1+" "+y1+" C"+mid+" "+y1+" "+mid+" "+y2+" "+x2+" "+y2);
     if(e.tag){
       e.tag.setAttribute("x", mid.toFixed(1));
       e.tag.setAttribute("y", ((y1+y2)/2 - 5).toFixed(1));
     }
   }
   position();
 }
 function summaryText(){
   const activeCount=vertices.filter(v=>!v.right).length;
   const ctrCount=vertices.filter(v=>v.right).length;
   return activeCount+" 个网络 · "+ctrCount+" 个容器 · "+edges.length+" 条连接（滚轮缩放 · 拖动平移 · 点击节点自动聚焦）";
 }
 function resetHighlight(refit=false){
   focused=null;
   for(const e of edges){
     e.line.classList.remove("selected");
     e.line.style.opacity="";
     if(e.tag)e.tag.setAttribute("visibility","hidden");
   }
   for(const n of vertices){
     n.el.style.opacity=1;
     n.el.classList.remove("is-focused");
   }
   if(resetBtn)resetBtn.hidden=true;
   readout.textContent=summaryText();
   if(refit)fitBox(vertices);
 }
 function inspect(v){
   focused=v;
   const connected=new Set([v]);
   const details=[];
   for(const e of edges){
     const active=e.a===v||e.b===v;
     e.line.classList.toggle("selected",active);
     e.line.style.opacity=active?"1":"0.12";
     if(e.tag)e.tag.setAttribute("visibility", active && e.ip ? "visible" : "hidden");
     if(active){
       const other=e.a===v?e.b:e.a;
       connected.add(other);
       details.push(other.name+(e.ip?" ("+e.ip+")":""));
     }
   }
   for(const n of vertices){
     const hit=connected.has(n);
     n.el.style.opacity=hit?1:.18;
     n.el.classList.toggle("is-focused", n===v);
   }
   if(resetBtn)resetBtn.hidden=false;
   readout.textContent=v.name+" · "+v.detail+" ｜ "+(details.join("　·　")||"暂无关联连接");
   // Auto-focus camera onto the clicked node + all its connected peers
   fitBox([...connected], 36, 1.12);
 }
 function redraw(fit=true){
   scene.replaceChildren();vertices=[];edges=[];focused=null;
   if(resetBtn)resetBtn.hidden=true;
   const members=new Map();
   const visibleNets=nets.filter((_,i)=>!cards[i]||!cards[i].hidden);
   // Place connected networks first, idle networks below to minimize edge crossings
   const sortedNets=visibleNets.slice().sort((a,b)=>(b.links?.length||0)-(a.links?.length||0));

   function vertex(name,detail,right,index){
     const v={name,detail,right,x:right?COL_RIGHT:16,y:16+index*ROW_GAP};
     vertices.push(v);return v;
   }
   const edgeLayer=shape(scene,"g",{class:"edge-layer"});
   const nodeLayer=shape(scene,"g",{class:"node-layer"});
   const labelLayer=shape(scene,"g",{class:"label-layer"});

   sortedNets.forEach((net,i)=>{
     const sub=(Array.isArray(net.subnets)?net.subnets:[]).map(s=>Array.isArray(s)?s.filter(Boolean).join(" / "):String(s||"")).filter(Boolean).join(", ");
     const a=vertex(net.name,sub||net.driver||"bridge",false,i);
     for(const c of (net.links||[])){
       const ip=(c.addresses||[]).join(", ");
       if(!members.has(c.id))members.set(c.id,vertex(c.name,c.state||"",true,members.size));
       const line=shape(edgeLayer,"path",{class:"edge"});
       shape(line,"title",{},net.name+" → "+c.name+(ip?" ("+ip+")":""));
       const tag=ip?shape(labelLayer,"text",{class:"edge-ip","text-anchor":"middle",visibility:"hidden"},ip):null;
       const edgeObj={a,b:members.get(c.id),line,tag,ip};
       line.onclick=ev=>{ev.stopPropagation();if(!moved)inspect(a);};
       edges.push(edgeObj);
     }
   });
   for(const v of vertices){
     const node=v.el=shape(nodeLayer,"g",{class:v.right?"member":"network",role:"button",tabindex:0,"aria-label":v.name});
     shape(node,"title",{},v.name+" · "+v.detail);
     shape(node,"rect",{width:NODE_W,height:NODE_H,rx:10});
     for(const [label,top] of [[v.name,20],[v.detail,37]]){
       const txt=String(label||"");
       shape(node,"text",{x:12,y:top,class:top===20?"label":"detail"},txt.length>25?txt.slice(0,23)+"…":txt);
     }
     node.onkeydown=e=>{if(["Enter"," "].includes(e.key)){e.preventDefault();inspect(v);}};
     node.onclick=e=>{e.stopPropagation();if(!moved)inspect(v);};
   }
   readout.textContent=summaryText();
   update();
   if(fit)fitBox(vertices);
 }

 // Wheel zoom around cursor
 svg.addEventListener("wheel", e=>{
   e.preventDefault();
   const rect=svg.getBoundingClientRect();
   const factor=e.deltaY<0?1.16:1/1.16;
   zoomAt(factor, e.clientX-rect.left, e.clientY-rect.top);
 }, {passive:false});

 svg.ondblclick=()=>resetHighlight(true);
 svg.onclick=()=>{if(!moved && focused)resetHighlight(true);};
 svg.onpointerdown=e=>{
   const v=vertices.find(n=>n.el&&n.el.contains(e.target));
   drag={v,startX:e.clientX,startY:e.clientY,x:v?v.x:x,y:v?v.y:y};
   moved=false;
   try{(v?.el||svg).setPointerCapture(e.pointerId);}catch{}
 };
 svg.onpointermove=e=>{
   if(!drag)return;
   const dx=e.clientX-drag.startX,dy=e.clientY-drag.startY;
   if(Math.hypot(dx,dy)<4&&!moved)return;
   moved=true;
   if(drag.v){drag.v.x=drag.x+dx/scale;drag.v.y=drag.y+dy/scale;update();}
   else{x=drag.x+dx;y=drag.y+dy;position();}
 };
 svg.onpointerup=svg.onpointercancel=()=>{drag=null;};

 if(get("map-more"))get("map-more").onclick=()=>zoomCenter(1.28);
 if(get("map-less"))get("map-less").onclick=()=>zoomCenter(1/1.28);
 if(get("map-fit"))get("map-fit").onclick=()=>{if(focused)resetHighlight(true); else fitBox(vertices);};
 if(resetBtn)resetBtn.onclick=()=>resetHighlight(true);

 function setExpanded(on){
   root.classList.toggle("is-expanded", on);
   document.body.classList.toggle("net-map-fullscreen", on);
   if(expandBtn){
     expandBtn.setAttribute("aria-pressed", String(on));
     expandBtn.textContent = on ? "✕ 退出全屏" : "⛶ 全屏";
   }
   requestAnimationFrame(()=>{
     if(focused)inspect(focused);
     else fitBox(vertices);
   });
 }
 if(expandBtn)expandBtn.onclick=()=>setExpanded(!root.classList.contains("is-expanded"));
 document.addEventListener("keydown", e=>{
   if(e.key==="Escape" && root.classList.contains("is-expanded"))setExpanded(false);
 });

 redraw(true);
 if(typeof ResizeObserver!=="undefined")new ResizeObserver(()=>{
   if(focused)inspect(focused);
   else fitBox(vertices);
 }).observe(svg);
 const observer=new MutationObserver(()=>redraw(true));
 cards.forEach(card=>observer.observe(card,{attributes:true,attributeFilter:["hidden"]}));

 const dialog=get("net-editor"),create=get("net-create"),change=get("net-change"),op=get("net-operation");
 if(!dialog||!create||!change||!op)return;
 let net;
 if(get("net-close"))get("net-close").onclick=()=>dialog.close();
 function driver(){
   const physical=create.elements.driver.value!=="bridge";
   if(get("net-parent"))get("net-parent").hidden=!physical;
   create.elements.parent.required=create.elements.subnet.required=physical;
 }
 create.elements.driver.onchange=driver;
 if(get("net-new"))get("net-new").onclick=()=>{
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
   const btn=form.querySelector("button[type='submit'],button");
   if(btn.disabled||form===change&&!confirm(op.selectedOptions[0].text+" · "+net.name+" "+(change.elements.container.selectedOptions[0]?.text&&!change.elements.container.disabled?change.elements.container.selectedOptions[0].text:"")+"？"))return e.preventDefault();
   btn.disabled=true;btn.textContent="正在提交…";
 };
})();
