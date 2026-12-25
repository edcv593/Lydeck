(()=>{
  const STYLE_LIST=[
    {
      id:"minimal",name:"简约",badge:"秩序画布",
      desc:"瑞士极简排印，支持深青 / 静谧靛蓝 / 纯粹黑白主色与设计师微点阵画布。",
      swBg:"#f4f6f8",swRail:"#ffffff",swBar:"#0f766e",swCard:"#ffffff"
    },
    {
      id:"tech",name:"科技",badge:"机甲 HUD",defaultTheme:"dark",
      desc:"45° 切角机甲卡片 + 全息扫描线、双层霓虹网格，支持纯青 / 纯紫 / 青紫色调切换。",
      swBg:"linear-gradient(135deg,#020814,#1a0a3c 55%,#042f44)",swRail:"rgba(5,10,24,.95)",swBar:"linear-gradient(90deg,#00f0ff,#a855f7)",swCard:"rgba(10,20,42,.92)"
    },
    {
      id:"eyecare",name:"护眼",badge:"书卷纸韵",defaultTheme:"light",
      desc:"宣纸微纹 + 书脊装帧卡片，支持暖纸 / 豆沙绿 / 夜读琥珀与防蓝光暖光滤膜。",
      swBg:"#ebe4d3",swRail:"#f7f4eb",swBar:"#2d6a4f",swCard:"#f7f4eb"
    },
    {
      id:"scenic",name:"风景",badge:"液态画境",
      desc:"4 套离线日夜双色矢量自然场景（远山 / 碧海 / 樱霞 / 雾林）+ 液态高光毛玻璃。",
      swBg:"linear-gradient(160deg,#0a223a 0%,#144d63 52%,#2dd4bf 100%)",swRail:"rgba(255,255,255,.22)",swBar:"#38bdf8",swCard:"rgba(255,255,255,.26)"
    }
  ];
  const STYLE_MAP=Object.fromEntries(STYLE_LIST.map(s=>[s.id,s]));
  const toggle=document.getElementById("theme-toggle");
  const styleBtn=document.getElementById("style-picker-btn");
  const styleTag=document.getElementById("style-current-tag");
  const currentStyle=()=>STYLE_MAP[document.documentElement.dataset.style]?document.documentElement.dataset.style:"minimal";
  const syncTheme=()=>{
    const dark=document.documentElement.dataset.theme==="dark";
    if(toggle){
      toggle.setAttribute("aria-pressed",String(dark));
      toggle.setAttribute("aria-label",dark?"切换浅色模式":"切换深色模式");
      const label=toggle.querySelector(".theme-label");
      if(label)label.textContent=dark?"浅色模式":"深色模式";
    }
    if(styleTag){
      styleTag.textContent=(STYLE_MAP[currentStyle()]||STYLE_LIST[0]).name;
    }
  };
  const setColorMode=mode=>{
    const cur=currentStyle();
    if(cur==="tech"&&mode==="light"){
      delete document.documentElement.dataset.style;
      try{localStorage.setItem("dm-style","minimal")}catch{}
      delete document.documentElement.dataset.theme;
      try{localStorage.setItem("dm-theme","light")}catch{}
      syncTheme();
      if(window.dmToast)window.dmToast("「科技」为专属深色风格，已切换为「简约」浅色模式","info");
      return;
    }
    if(cur==="tech"&&mode==="system"){
      document.documentElement.dataset.theme="dark";
      try{localStorage.setItem("dm-theme","dark")}catch{}
      syncTheme();
      if(window.dmToast)window.dmToast("「科技」风格始终使用深色基底","info");
      return;
    }
    if(mode==="system"){
      try{localStorage.removeItem("dm-theme")}catch{}
      if(matchMedia("(prefers-color-scheme:dark)").matches)document.documentElement.dataset.theme="dark";
      else delete document.documentElement.dataset.theme;
    }else if(mode==="dark"){
      document.documentElement.dataset.theme="dark";
      try{localStorage.setItem("dm-theme","dark")}catch{}
    }else{
      delete document.documentElement.dataset.theme;
      try{localStorage.setItem("dm-theme","light")}catch{}
    }
    syncTheme();
  };
  const applyStyle=(styleId,autoMode=true)=>{
    const item=STYLE_MAP[styleId]||STYLE_LIST[0];
    if(item.id==="minimal")delete document.documentElement.dataset.style;
    else document.documentElement.dataset.style=item.id;
    try{localStorage.setItem("dm-style",item.id)}catch{}
    if(item.id==="tech"){
      document.documentElement.dataset.theme="dark";
      try{localStorage.setItem("dm-theme","dark")}catch{}
      syncTheme();
    }else if(autoMode&&item.defaultTheme){
      setColorMode(item.defaultTheme);
    }else{
      syncTheme();
    }
  };
  const switchTheme=()=>{
    const next=document.documentElement.dataset.theme==="dark"?"light":"dark";
    setColorMode(next);
    renderWallpaper();
    syncStyleDialog();
  };
  if(currentStyle()==="tech"&&document.documentElement.dataset.theme!=="dark"){
    document.documentElement.dataset.theme="dark";
    try{localStorage.setItem("dm-theme","dark")}catch{}
  }
  if(toggle){
    syncTheme();
    toggle.onclick=switchTheme;
  }

  let wpState={mode:"none",url:"",opacity:35,blur:14,has_upload:false,upload_url:""};
  const renderWallpaper=(wp)=>{
    if(wp&&typeof wp==="object")wpState=Object.assign({},wpState,wp);
    const active=(wpState.mode==="upload"&&wpState.upload_url)||(wpState.mode==="url"&&wpState.url);
    let bgEl=document.getElementById("dm-wp-bg");
    let scrimEl=document.getElementById("dm-wp-scrim");
    if(!active){
      delete document.documentElement.dataset.wallpaper;
      if(bgEl)bgEl.remove();
      if(scrimEl)scrimEl.remove();
      try{localStorage.removeItem("dm-wallpaper")}catch{}
      return;
    }
    const imgUrl=wpState.mode==="upload"?wpState.upload_url:wpState.url;
    const opacity=Math.max(0,Math.min(85,Number(wpState.opacity??35)));
    const blur=Math.max(0,Math.min(24,Number(wpState.blur??14)));
    document.documentElement.dataset.wallpaper="1";
    document.documentElement.style.setProperty("--dm-wp-blur",blur+"px");
    if(!bgEl){
      bgEl=document.createElement("div");
      bgEl.id="dm-wp-bg";
      bgEl.setAttribute("aria-hidden","true");
      document.body.prepend(bgEl);
    }
    if(!scrimEl){
      scrimEl=document.createElement("div");
      scrimEl.id="dm-wp-scrim";
      scrimEl.setAttribute("aria-hidden","true");
      bgEl.after(scrimEl);
    }
    bgEl.style.backgroundImage=`url("${imgUrl.replace(/"/g,"%22")}")`;
    const isDark=document.documentElement.dataset.theme==="dark"||currentStyle()==="tech";
    const alpha=(opacity/100).toFixed(2);
    scrimEl.style.background=isDark?`rgba(7,10,24,${alpha})`:`rgba(248,250,252,${alpha})`;
    try{localStorage.setItem("dm-wallpaper",JSON.stringify({mode:wpState.mode,url:wpState.url,upload_url:wpState.upload_url,opacity,blur}))}catch{}
  };
  const getRailCsrf=()=>document.querySelector("aside.rail")?.dataset?.csrf||document.body.dataset.csrf||"";
  try{
    const cachedWp=localStorage.getItem("dm-wallpaper");
    if(cachedWp)renderWallpaper(JSON.parse(cachedWp));
  }catch{}
  if(document.querySelector(".shell")){
    fetch("/system/api/wallpaper",{cache:"no-store"}).then(r=>r.ok?r.json():null).then(d=>{if(d){renderWallpaper(d);syncStyleDialog();}}).catch(()=>{});
  }

  let styleDialog=null;
  const openStylePicker=()=>{
    if(!styleDialog){
      styleDialog=document.createElement("dialog");
      styleDialog.id="dm-style-dialog";
      styleDialog.setAttribute("aria-label","选择主题风格与自定义壁纸");
      styleDialog.innerHTML=
        '<div class="dm-st-head"><div><h2>主题风格与自定义壁纸</h2><small>一键实时切换风格与全局壁纸，所有页面同步生效</small></div><button type="button" class="dm-st-close" aria-label="关闭">×</button></div>'+
        '<div class="dm-st-body">'+
          '<div class="dm-st-grid"></div>'+
          '<div class="dm-theme-opts" id="dm-minimal-opts" hidden>'+
            '<div class="dm-tech-row"><span>🎨 简约主色调</span><div class="dm-st-pills"><button type="button" data-min-accent="teal">深青默认</button><button type="button" data-min-accent="indigo">静谧靛蓝</button><button type="button" data-min-accent="mono">纯粹黑白</button></div></div>'+
            '<div class="dm-tech-row"><span>⬜ 画布肌理</span><div class="dm-st-pills"><button type="button" data-min-texture="clean">纯净画布</button><button type="button" data-min-texture="dots">极微点阵</button></div></div>'+
          '</div>'+
          '<div class="dm-tech-opts" id="dm-tech-opts" hidden>'+
            '<div class="dm-tech-row"><span>⚡ 科技主色调</span><div class="dm-st-pills" data-tech-group="tone"><button type="button" data-tech-tone="dual">青紫全息</button><button type="button" data-tech-tone="cyan">纯青霓虹</button><button type="button" data-tech-tone="violet">纯紫电弧</button></div></div>'+
            '<div class="dm-tech-row"><span>📐 霓虹网格密度</span><div class="dm-st-pills" data-tech-group="grid"><button type="button" data-tech-grid="normal">标准蓝图</button><button type="button" data-tech-grid="dense">高密矩阵</button></div></div>'+
            '<div class="dm-tech-row"><span>📡 全息扫描线纹理</span><div class="dm-st-pills" data-tech-group="scan"><button type="button" data-tech-scan="1">开启</button><button type="button" data-tech-scan="0">关闭</button></div></div>'+
          '</div>'+
          '<div class="dm-theme-opts" id="dm-eye-opts" hidden>'+
            '<div class="dm-tech-row"><span>📖 护眼纸色</span><div class="dm-st-pills"><button type="button" data-eye-tone="parchment">暖纸羊皮</button><button type="button" data-eye-tone="matcha">豆沙护眼绿</button><button type="button" data-eye-tone="amber">夜读琥珀</button></div></div>'+
            '<div class="dm-tech-row"><span>🕯️ 防蓝光暖光膜</span><div class="dm-st-pills"><button type="button" data-eye-warm="0">关闭</button><button type="button" data-eye-warm="1">开启暖光</button></div></div>'+
          '</div>'+
          '<div class="dm-theme-opts" id="dm-scenic-opts" hidden>'+
            '<div class="dm-tech-row"><span>🏔️ 自然画境</span><div class="dm-st-pills"><button type="button" data-scenic-scene="mountains">晨曦远山</button><button type="button" data-scenic-scene="ocean">晴空碧海</button><button type="button" data-scenic-scene="sakura">春樱绯霞</button><button type="button" data-scenic-scene="forest">雾林秘境</button></div></div>'+
            '<div class="dm-tech-row"><span>🪟 液态玻璃通透度</span><div class="dm-st-pills"><button type="button" data-scenic-glass="frosted">清晰磨砂</button><button type="button" data-scenic-glass="clear">晶透玻璃</button></div></div>'+
          '</div>'+
          '<div class="dm-st-mode"><span>明暗外观</span><div class="dm-st-pills"><button type="button" data-cm="light">浅色</button><button type="button" data-cm="dark">深色</button><button type="button" data-cm="system">跟随系统</button></div></div>'+
          '<div class="dm-wp-box">'+
            '<div class="dm-wp-head"><strong>🖼️ 全局自定义壁纸</strong><small id="dm-wp-badge">未设置</small></div>'+
            '<div class="dm-wp-row">'+
              '<input type="file" id="dm-wp-file" accept="image/png,image/jpeg,image/webp,image/gif" hidden>'+
              '<button type="button" class="dm-wp-btn is-primary" id="dm-wp-upload-btn">上传本地壁纸</button>'+
              '<input type="url" id="dm-wp-url" placeholder="或输入图片链接 https://…">'+
              '<button type="button" class="dm-wp-btn" id="dm-wp-apply-url">应用链接</button>'+
              '<button type="button" class="dm-wp-btn" id="dm-wp-clear">清除</button>'+
            '</div>'+
            '<div class="dm-wp-sliders">'+
              '<label class="dm-wp-slider"><span>背景遮罩浓度 <b id="dm-wp-op-val">35%</b></span><input type="range" id="dm-wp-op" min="0" max="85" value="35"></label>'+
              '<label class="dm-wp-slider"><span>卡片毛玻璃模糊 <b id="dm-wp-bl-val">14px</b></span><input type="range" id="dm-wp-bl" min="0" max="24" value="14"></label>'+
            '</div>'+
            '<div class="dm-wp-status" id="dm-wp-status" role="status"></div>'+
          '</div>'+
        '</div>';
      document.body.append(styleDialog);
      styleDialog.querySelector(".dm-st-close").onclick=()=>styleDialog.close();
      styleDialog.addEventListener("click",e=>{if(e.target===styleDialog)styleDialog.close()});
      const grid=styleDialog.querySelector(".dm-st-grid");
      for(const st of STYLE_LIST){
        const card=document.createElement("button");
        card.type="button";
        card.className="dm-st-card";
        card.dataset.styleId=st.id;
        card.innerHTML=
          `<div class="dm-st-swatch" style="background:${st.swBg}"><div class="sw-rail" style="background:${st.swRail}"></div><div class="sw-main"><div class="sw-bar" style="background:${st.swBar}"></div><div class="sw-cards"><i style="background:${st.swCard}"></i><i style="background:${st.swCard}"></i></div></div></div>`+
          `<div class="dm-st-meta"><strong>${st.name}</strong><span class="dm-st-badge">${st.badge}</span></div>`+
          `<div class="dm-st-desc">${st.desc}</div>`;
        card.onclick=()=>{
          applyStyle(st.id,true);
          renderWallpaper();
          syncStyleDialog();
          if(window.dmToast)window.dmToast(`已切换为「${st.name}」主题风格`,"success");
        };
        grid.append(card);
      }
      for(const pb of styleDialog.querySelectorAll(".dm-st-pills button[data-cm]")){
        pb.onclick=()=>{
          setColorMode(pb.dataset.cm);
          renderWallpaper();
          syncStyleDialog();
        };
      }
      const SUB_OPTS=[
        ["minAccent","data-min-accent","dm-min-accent","teal"],
        ["minTexture","data-min-texture","dm-min-texture","clean"],
        ["techTone","data-tech-tone","dm-tech-tone","dual"],
        ["techGrid","data-tech-grid","dm-tech-grid","normal"],
        ["techScan","data-tech-scan","dm-tech-scan","1"],
        ["eyeTone","data-eye-tone","dm-eye-tone","parchment"],
        ["eyeWarm","data-eye-warm","dm-eye-warm","0"],
        ["scenicScene","data-scenic-scene","dm-scenic-scene","mountains"],
        ["scenicGlass","data-scenic-glass","dm-scenic-glass","frosted"]
      ];
      for(const [dsKey,attr,lsKey] of SUB_OPTS){
        for(const b of styleDialog.querySelectorAll(`[${attr}]`)){
          b.onclick=()=>{
            const v=b.getAttribute(attr);
            document.documentElement.dataset[dsKey]=v;
            try{localStorage.setItem(lsKey,v)}catch{}
            syncStyleDialog();
          };
        }
      }

      const fileIn=styleDialog.querySelector("#dm-wp-file");
      const upBtn=styleDialog.querySelector("#dm-wp-upload-btn");
      const urlIn=styleDialog.querySelector("#dm-wp-url");
      const applyUrlBtn=styleDialog.querySelector("#dm-wp-apply-url");
      const clearBtn=styleDialog.querySelector("#dm-wp-clear");
      const opRange=styleDialog.querySelector("#dm-wp-op");
      const blRange=styleDialog.querySelector("#dm-wp-bl");
      const opVal=styleDialog.querySelector("#dm-wp-op-val");
      const blVal=styleDialog.querySelector("#dm-wp-bl-val");
      const stMsg=styleDialog.querySelector("#dm-wp-status");

      const postWp=async (fd,busyText)=>{
        stMsg.textContent=busyText||"保存中…";
        fd.set("csrf",getRailCsrf());
        try{
          const r=await fetch("/system/api/wallpaper",{method:"POST",body:fd,headers:{"X-Requested-With":"XMLHttpRequest"}});
          const d=await r.json().catch(()=>({}));
          if(!r.ok)throw Error(d.message||"保存失败");
          if(d.wallpaper)renderWallpaper(d.wallpaper);
          syncStyleDialog();
          stMsg.textContent=d.message||"已更新壁纸";
          if(window.dmToast)window.dmToast(d.message||"壁纸已更新","success");
        }catch(err){
          stMsg.textContent=err.message||"壁纸保存失败";
          if(window.dmToast)window.dmToast(err.message||"壁纸保存失败","error");
        }
      };

      upBtn.onclick=()=>fileIn.click();
      fileIn.onchange=()=>{
        const f=fileIn.files&&fileIn.files[0];
        if(!f)return;
        const fd=new FormData();
        fd.set("file",f);
        fd.set("opacity",opRange.value);
        fd.set("blur",blRange.value);
        postWp(fd,"正在上传壁纸…");
        fileIn.value="";
      };
      applyUrlBtn.onclick=()=>{
        const u=(urlIn.value||"").trim();
        if(!u){urlIn.focus();stMsg.textContent="请先输入图片链接";return}
        const fd=new FormData();
        fd.set("url",u);
        fd.set("opacity",opRange.value);
        fd.set("blur",blRange.value);
        postWp(fd,"正在应用壁纸链接…");
      };
      clearBtn.onclick=()=>{
        const fd=new FormData();
        fd.set("action","clear");
        postWp(fd,"正在清除壁纸…");
      };
      opRange.oninput=()=>{
        opVal.textContent=opRange.value+"%";
        renderWallpaper({opacity:Number(opRange.value)});
      };
      blRange.oninput=()=>{
        blVal.textContent=blRange.value+"px";
        renderWallpaper({blur:Number(blRange.value)});
      };
      const saveSliders=()=>{
        const fd=new FormData();
        fd.set("opacity",opRange.value);
        fd.set("blur",blRange.value);
        postWp(fd,"正在保存显示参数…");
      };
      opRange.onchange=saveSliders;
      blRange.onchange=saveSliders;
    }
    syncStyleDialog();
    if(!styleDialog.open)styleDialog.showModal();
  };
  const syncStyleDialog=()=>{
    if(!styleDialog)return;
    const cur=currentStyle();
    for(const c of styleDialog.querySelectorAll(".dm-st-card")){
      c.setAttribute("aria-pressed",String(c.dataset.styleId===cur));
    }
    let storedMode="";
    try{storedMode=localStorage.getItem("dm-theme")||""}catch{}
    const activeCm=storedMode==="dark"?"dark":(storedMode==="light"?"light":"system");
    for(const pb of styleDialog.querySelectorAll(".dm-st-pills button[data-cm]")){
      pb.setAttribute("aria-pressed",String(pb.dataset.cm===activeCm));
    }
    const minOpts=styleDialog.querySelector("#dm-minimal-opts");
    const techOpts=styleDialog.querySelector("#dm-tech-opts");
    const eyeOpts=styleDialog.querySelector("#dm-eye-opts");
    const scenicOpts=styleDialog.querySelector("#dm-scenic-opts");
    if(minOpts)minOpts.hidden=cur!=="minimal";
    if(techOpts)techOpts.hidden=cur!=="tech";
    if(eyeOpts)eyeOpts.hidden=cur!=="eyecare";
    if(scenicOpts)scenicOpts.hidden=cur!=="scenic";
    for(const [dsKey,attr,defVal] of [
      ["minAccent","data-min-accent","teal"],
      ["minTexture","data-min-texture","clean"],
      ["techTone","data-tech-tone","dual"],
      ["techGrid","data-tech-grid","normal"],
      ["techScan","data-tech-scan","1"],
      ["eyeTone","data-eye-tone","parchment"],
      ["eyeWarm","data-eye-warm","0"],
      ["scenicScene","data-scenic-scene","mountains"],
      ["scenicGlass","data-scenic-glass","frosted"]
    ]){
      const val=document.documentElement.dataset[dsKey]||defVal;
      for(const b of styleDialog.querySelectorAll(`[${attr}]`)){
        b.setAttribute("aria-pressed",String(b.getAttribute(attr)===val));
      }
    }
    const badge=styleDialog.querySelector("#dm-wp-badge");
    const urlIn=styleDialog.querySelector("#dm-wp-url");
    const opRange=styleDialog.querySelector("#dm-wp-op");
    const blRange=styleDialog.querySelector("#dm-wp-bl");
    const opVal=styleDialog.querySelector("#dm-wp-op-val");
    const blVal=styleDialog.querySelector("#dm-wp-bl-val");
    if(badge){
      badge.textContent=wpState.mode==="upload"?"已使用本地上传壁纸":(wpState.mode==="url"?"已使用自定义链接":"未设置（使用主题默认背景）");
    }
    if(urlIn&&document.activeElement!==urlIn)urlIn.value=wpState.url||"";
    if(opRange&&opVal){opRange.value=String(wpState.opacity??35);opVal.textContent=(wpState.opacity??35)+"%";}
    if(blRange&&blVal){blRange.value=String(wpState.blur??14);blVal.textContent=(wpState.blur??14)+"px";}
  };
  if(styleBtn){
    syncTheme();
    styleBtn.onclick=openStylePicker;
  }
  window.dmOpenStylePicker=openStylePicker;
  window.dmApplyStyle=applyStyle;
  window.addEventListener("storage",e=>{
    if(e.key==="dm-style"){
      const s=e.newValue||"minimal";
      if(STYLE_MAP[s]&&s!=="minimal")document.documentElement.dataset.style=s;
      else delete document.documentElement.dataset.style;
      if(s==="tech")document.documentElement.dataset.theme="dark";
      syncTheme();
      renderWallpaper();
      syncStyleDialog();
    }
    if(e.key==="dm-theme"){
      if(currentStyle()==="tech")document.documentElement.dataset.theme="dark";
      else if(e.newValue==="dark")document.documentElement.dataset.theme="dark";
      else if(e.newValue==="light")delete document.documentElement.dataset.theme;
      syncTheme();
      renderWallpaper();
      syncStyleDialog();
    }
    const subKeyMap={
      "dm-min-accent":"minAccent","dm-min-texture":"minTexture",
      "dm-tech-tone":"techTone","dm-tech-grid":"techGrid","dm-tech-scan":"techScan",
      "dm-eye-tone":"eyeTone","dm-eye-warm":"eyeWarm",
      "dm-scenic-scene":"scenicScene","dm-scenic-glass":"scenicGlass"
    };
    if(subKeyMap[e.key]){
      if(e.newValue)document.documentElement.dataset[subKeyMap[e.key]]=e.newValue;
      else delete document.documentElement.dataset[subKeyMap[e.key]];
      syncStyleDialog();
    }
    if(e.key==="dm-wallpaper"){
      try{renderWallpaper(e.newValue?JSON.parse(e.newValue):{mode:"none",url:"",upload_url:""})}catch{}
      syncStyleDialog();
    }
  });

  const showToast=(message,tone="info")=>window.dmToast(message,tone);

  // Click-to-copy for code snippets & [data-copy]
  const copyText=async text=>{
    const clean=(text||"").trim();
    if(!clean)return;
    try{
      if(navigator.clipboard&&window.isSecureContext){
        await navigator.clipboard.writeText(clean);
      }else{
        const ta=document.createElement("textarea");
        ta.value=clean;
        ta.style.position="fixed";
        ta.style.opacity="0";
        document.body.append(ta);
        ta.select();
        try{if(!document.execCommand("copy"))throw new Error("copy failed")}
        finally{ta.remove()}
      }
      showToast("已复制到剪贴板","success");
    }catch{
      showToast("复制失败，请手动选中复制","error");
    }
  };
  const copySelector=".ops .item code,.vol-mount code,.net-note code,#im-side code,.project-detail code,[data-copy]";
  const bindCopy=root=>{
    for(const el of root.querySelectorAll(copySelector)){
      if(el.dataset.copyBound)continue;
      el.dataset.copyBound="1";
      el.classList.add("copyable");
      if(!el.getAttribute("title"))el.setAttribute("title","点击复制");
      if(!el.hasAttribute("tabindex")&&el.tagName!=="BUTTON"&&el.tagName!=="A")el.setAttribute("tabindex","0");
      const run=()=>copyText(el.dataset.copy||el.textContent);
      el.addEventListener("click",e=>{if(el.tagName!=="A"){e.stopPropagation();run()}});
      el.addEventListener("keydown",e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();run()}});
    }
  };
  bindCopy(document);

  // Global Command Palette (Ctrl+K / Cmd+K)
  if(document.querySelector(".shell")){
    let palette=null, input=null, list=null, prevFocus=null, activeIdx=0, items=[];
    const collectItems=()=>{
      const out=[];
      for(const a of document.querySelectorAll(".rail a.nav")){
        const title=(a.getAttribute("aria-label")||a.textContent||"").trim();
        const href=a.getAttribute("href");
        if(title&&href)out.push({group:"页面",title,hint:href,run:()=>{location.href=href}});
      }
      for(const a of document.querySelectorAll(".project-detail-link,.project-card h3 a")){
        const title=(a.textContent||"").trim();
        const href=a.getAttribute("href");
        if(title&&href&&!out.some(x=>x.href===href))out.push({group:"项目",title,hint:href,href,run:()=>{location.href=href}});
      }
      out.push({
        group:"动作",
        title:"切换主题风格（简约 / 科技 / 护眼 / 风景）",
        hint:"外观",
        run:()=>{openStylePicker()}
      });
      out.push({
        group:"动作",
        title:document.documentElement.dataset.theme==="dark"?"切换到浅色模式":"切换到深色模式",
        hint:"主题",
        run:()=>{switchTheme();showToast(document.documentElement.dataset.theme==="dark"?"已切换为深色模式":"已切换为浅色模式")}
      });
      return out;
    };
    const renderPalette=()=>{
      const q=(input.value||"").trim().toLowerCase();
      const matched=items.filter(it=>!q||it.title.toLowerCase().includes(q)||(it.hint||"").toLowerCase().includes(q)||it.group.includes(q));
      if(activeIdx>=matched.length)activeIdx=0;
      list.replaceChildren();
      if(!matched.length){
        const empty=document.createElement("div");
        empty.className="cmd-empty";
        empty.textContent="没有匹配的页面或命令";
        list.append(empty);
        return;
      }
      matched.forEach((it,idx)=>{
        const btn=document.createElement("button");
        btn.type="button";
        btn.className="cmd-item"+(idx===activeIdx?" active":"");
        btn.setAttribute("role","option");
        btn.setAttribute("aria-selected",String(idx===activeIdx));
        btn.innerHTML=`<span class="cmd-group"></span><span class="cmd-title"></span><small class="cmd-hint"></small>`;
        btn.querySelector(".cmd-group").textContent=it.group;
        btn.querySelector(".cmd-title").textContent=it.title;
        btn.querySelector(".cmd-hint").textContent=it.hint||"";
        btn.onclick=()=>{closePalette();it.run()};
        list.append(btn);
      });
    };
    const closePalette=()=>{
      if(palette&&palette.open)palette.close();
      if(prevFocus&&typeof prevFocus.focus==="function")prevFocus.focus();
    };
    const openPalette=()=>{
      if(!palette){
        palette=document.createElement("dialog");
        palette.id="cmd-palette";
        palette.setAttribute("aria-label","快捷命令面板");
        palette.innerHTML=`<div class="cmd-head"><input type="search" id="cmd-input" placeholder="输入页面名称、项目或命令…" autocomplete="off"><kbd>ESC</kbd></div><div id="cmd-list" role="listbox"></div>`;
        document.body.append(palette);
        input=palette.querySelector("#cmd-input");
        list=palette.querySelector("#cmd-list");
        input.addEventListener("input",()=>{activeIdx=0;renderPalette()});
        input.addEventListener("keydown",e=>{
          if(e.isComposing)return;
          if(e.key==="Escape"){e.preventDefault();closePalette();return}
          const btns=list.querySelectorAll(".cmd-item");
          if(["ArrowDown","ArrowUp"].includes(e.key)&&btns.length){
            e.preventDefault();
            activeIdx=(activeIdx+(e.key==="ArrowDown"?1:-1)+btns.length)%btns.length;
            renderPalette();
            list.querySelector(".active")?.scrollIntoView({block:"nearest"});
          }
          else if(e.key==="Enter"&&btns[activeIdx]){e.preventDefault();btns[activeIdx].click()}
        });
        palette.addEventListener("click",e=>{if(e.target===palette)closePalette()});
        palette.addEventListener("close",()=>{if(prevFocus&&typeof prevFocus.focus==="function")prevFocus.focus()});
      }
      prevFocus=document.activeElement;
      items=collectItems();
      activeIdx=0;
      input.value="";
      renderPalette();
      if(!palette.open)palette.showModal();
      input.focus();
    };
    const trigger=document.getElementById("cmd-trigger");
    if(trigger)trigger.onclick=openPalette;
    document.addEventListener("keydown",e=>{
      if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="k"){
        e.preventDefault();
        if(palette&&palette.open)closePalette();
        else openPalette();
      }
    });
  }

  for(const button of document.querySelectorAll("[data-eye]")){
    button.onclick=()=>{
      const field=button.previousElementSibling;
      const reveal=field.type==="password";
      field.type=reveal?"text":"password";
      button.setAttribute("aria-pressed",String(reveal));
      button.setAttribute("aria-label",(reveal?"隐藏":"显示")+button.closest("label").firstChild.textContent);
    };
  }
  for(const form of document.querySelectorAll("form.identity")){
    form.onsubmit=e=>{
      if(form.hasAttribute("aria-busy")){e.preventDefault();return}
      form.setAttribute("aria-busy","true");
      const submit=form.querySelector("button:not([type=button])");
      submit.disabled=true;
      submit.textContent="请稍候…";
    };
  }
  window.addEventListener("pageshow",e=>{if(e.persisted)location.reload()});
  if(document.querySelector(".shell")){
    const original=window.fetch;
    window.fetch=async (...args)=>{
      const response=await original(...args);
      if(response.status===401&&response.url&&new URL(response.url).origin===location.origin){
        location.replace("/login?next="+encodeURIComponent(location.pathname+location.search+location.hash));
      }
      return response;
    };
  }
})();

// === Rounds 39–41: Sidebar Collapse, Breadcrumbs, Progress/Toast Feedback & Mobile Drawer ===
(() => {
  const root = document.documentElement;
  const rail = document.querySelector(".rail");

  // R39: Sidebar collapse
  const collapseBtn = document.getElementById("rail-collapse");
  const syncCollapse = collapsed => {
    if (collapsed) root.dataset.rail = "collapsed";
    else delete root.dataset.rail;
    if (collapseBtn) collapseBtn.setAttribute("aria-pressed", String(collapsed));
    try { localStorage.setItem("dm-rail-collapsed", collapsed ? "1" : "0"); } catch {}
  };
  if (collapseBtn) {
    collapseBtn.setAttribute("aria-pressed", String(root.dataset.rail === "collapsed"));
    collapseBtn.addEventListener("click", () => syncCollapse(root.dataset.rail !== "collapsed"));
  }

  // R39: Collapsible sidebar groups
  if (rail) {
    let closedGroups = {};
    try { closedGroups = JSON.parse(localStorage.getItem("dm-rail-groups") || "{}") || {}; } catch {}
    const applyGroup = (name, closed) => {
      const btn = rail.querySelector(`[data-rail-group="${CSS.escape(name)}"]`);
      if (btn) btn.setAttribute("aria-expanded", String(!closed));
      for (const item of rail.querySelectorAll(`a.nav[data-group="${CSS.escape(name)}"]`)) {
        item.classList.toggle("is-group-hidden", closed && !item.classList.contains("active"));
      }
    };
    for (const btn of rail.querySelectorAll("[data-rail-group]")) {
      const name = btn.dataset.railGroup;
      applyGroup(name, !!closedGroups[name]);
      btn.addEventListener("click", () => {
        closedGroups[name] = !closedGroups[name];
        applyGroup(name, !!closedGroups[name]);
        try { localStorage.setItem("dm-rail-groups", JSON.stringify(closedGroups)); } catch {}
      });
    }
  }

  // R39: Auto Breadcrumb bar on console pages
  const main = document.querySelector("main");
  if (main && rail && !main.querySelector(".workspace-bar") && !document.getElementById("dm-breadcrumb")) {
    const active = rail.querySelector("a.nav.active");
    const groupName = active?.dataset.group || "控制台";
    const pageTitle = active?.getAttribute("aria-label") || document.title.split("·")[0].trim();
    const nav = document.createElement("nav");
    nav.id = "dm-breadcrumb";
    nav.className = "dm-breadcrumb";
    nav.setAttribute("aria-label", "面包屑导航");
    const home = document.createElement("a");
    home.href = "/#installed";
    home.textContent = "导航页";
    const sep1 = document.createElement("span");
    sep1.textContent = "/";
    const grp = document.createElement("span");
    grp.textContent = groupName;
    const sep2 = document.createElement("span");
    sep2.textContent = "/";
    const cur = document.createElement("strong");
    cur.textContent = pageTitle;
    nav.append(home, sep1, grp, sep2, cur);
    main.prepend(nav);
  }

  // R40: Global top progress bar & leveled dmToast helper
  let progressBar = document.getElementById("dm-top-progress");
  if (!progressBar) {
    progressBar = document.createElement("div");
    progressBar.id = "dm-top-progress";
    progressBar.className = "dm-top-progress";
    progressBar.setAttribute("aria-hidden", "true");
    document.body.appendChild(progressBar);
  }
  const startProgress = () => {
    progressBar.classList.remove("done");
    progressBar.classList.add("active");
  };
  const endProgress = () => {
    progressBar.classList.remove("active");
    progressBar.classList.add("done");
    setTimeout(() => progressBar.classList.remove("done"), 300);
  };
  window.addEventListener("pageshow", () => {
    endProgress();
    for (const btn of document.querySelectorAll("button.is-loading")) {
      btn.classList.remove("is-loading");
      btn.disabled = false;
    }
  });
  document.addEventListener("click", e => {
    const a = e.target.closest("a.nav, #dm-mobile-nav a");
    if (a && a.origin === location.origin && !a.hash && !e.metaKey && !e.ctrlKey) startProgress();
  });
  window.dmToast = (message, tone = "info") => {
    let toast = document.getElementById("dm-toast");
    if (!toast) {
      toast = document.createElement("div");
      toast.id = "dm-toast";
      toast.setAttribute("role", "status");
      toast.setAttribute("aria-live", "polite");
      document.body.appendChild(toast);
    }
    toast.dataset.tone = tone;
    toast.textContent = message;
    toast.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => toast.classList.remove("show"), 2600);
  };

  // R41: Mobile slide-over drawer
  const drawerBtn = document.getElementById("dm-drawer-toggle");
  const backdrop = document.getElementById("dm-drawer-backdrop");
  if (drawerBtn && rail && backdrop) {
    const setDrawer = open => {
      if (open === rail.classList.contains("is-drawer-open")) return;
      rail.classList.toggle("is-drawer-open", open);
      backdrop.hidden = !open;
      drawerBtn.setAttribute("aria-expanded", String(open));
      drawerBtn.setAttribute("aria-label", open ? "关闭菜单" : "展开全部菜单");
      if (open) rail.querySelector("a.nav.active, a.nav")?.focus();
      else if (matchMedia("(max-width:820px)").matches) drawerBtn.focus({preventScroll:true});
    };
    drawerBtn.addEventListener("click", () => setDrawer(!rail.classList.contains("is-drawer-open")));
    matchMedia("(max-width:820px)").addEventListener("change", () => setDrawer(false));
    backdrop.addEventListener("click", () => setDrawer(false));
    document.addEventListener("keydown", e => { if (e.key === "Escape") setDrawer(false); });
    for (const link of rail.querySelectorAll("a.nav")) {
      link.addEventListener("click", () => setDrawer(false));
    }
  }

  // Unified global background task progress & completion notification across all pages (cleanup, batch image delete, image pull)
  if (document.querySelector(".shell")) {
    const NOTIFIED_KEY = "dm-cleanup-notified-id";
    const RUNNING_KEY = "dm-cleanup-running-id";
    const PULL_NOTIFIED_KEY = "dm-pull-notified-id";
    const PULL_RUNNING_KEY = "dm-pull-running-id";
    const CA_NOTIFIED_KEY = "dm-ca-notified-id";
    const CA_RUNNING_KEY = "dm-ca-running-id";
    const PING_KEY = "dm-cleanup-active-ping";
    const onCleanupPage = location.pathname === "/docker/cleanup";
    const onImagesPage = location.pathname === "/docker/images";
    const onContainersPage = location.pathname === "/docker/containers";
    let pollTimer = null;
    let sawRunning = false;
    let lastState = "";
    let sawPullRunning = false;
    let lastPullState = "";
    let sawCaRunning = false;
    let lastCaState = "";

    const getStore = key => {
      try { return localStorage.getItem(key) || ""; } catch { return ""; }
    };
    const setStore = (key, val) => {
      try {
        if (val) localStorage.setItem(key, val);
        else localStorage.removeItem(key);
      } catch {}
    };

    const setNavPill = (href, text, title) => {
      const link = document.querySelector(`.rail a.nav[href="${href}"]`);
      if (!link) return;
      let pill = link.querySelector(".dm-nav-task-pill");
      if (text) {
        if (!pill) {
          pill = document.createElement("span");
          pill.className = "dm-nav-task-pill";
          link.append(pill);
        }
        pill.textContent = text;
        pill.title = title || text;
      } else if (pill) {
        pill.remove();
      }
    };

    const syncSidebarBadges = (cleanupJob, pullJob, caJob) => {
      if (cleanupJob && cleanupJob.state === "running") {
        setNavPill("/docker/cleanup", `${cleanupJob.done || 0}/${cleanupJob.total || 0}`, `后台清理中：${cleanupJob.done || 0} / ${cleanupJob.total || 0}`);
      } else {
        setNavPill("/docker/cleanup", "", "");
      }
      if (pullJob && pullJob.state === "running") {
        const pct = Number(pullJob.percent) || 0;
        setNavPill("/docker/images", pct > 0 ? `${pct}%` : "拉取中", `正在拉取镜像：${pullJob.ref || ""}`);
      } else {
        setNavPill("/docker/images", "", "");
      }
      if (caJob && caJob.state === "running") {
        const actLabel = caJob.action_label || "操作";
        setNavPill("/docker/containers", `${actLabel} ${caJob.done || 0}/${caJob.total || 0}`, `正在后台${actLabel}容器：${caJob.current || ""}`);
      } else {
        setNavPill("/docker/containers", "", "");
      }
    };

    const syncGlobalWidget = (cleanupJob, pullJob, caJob) => {
      let box = document.getElementById("dm-global-cleanup");
      const fleetModalOpen = Boolean(onContainersPage && document.getElementById("fleet-modal")?.open);
      const showCa = caJob && caJob.state === "running" && !fleetModalOpen;
      const showCleanup = !showCa && cleanupJob && cleanupJob.state === "running" && !onCleanupPage;
      const showPull = !showCa && !showCleanup && pullJob && pullJob.state === "running" && !onImagesPage;
      if (!showCa && !showCleanup && !showPull) {
        if (box) box.remove();
        return;
      }
      if (!box) {
        box = document.createElement("a");
        box.id = "dm-global-cleanup";
        box.className = "dm-global-task";
        box.setAttribute("role", "status");
        box.setAttribute("aria-live", "polite");
        box.innerHTML =
          '<div class="dm-global-task-head"><span class="dm-global-dot" aria-hidden="true"></span><strong class="dm-global-title"></strong><span class="dm-global-count"></span></div>' +
          '<div class="dm-global-bar"><i></i></div>' +
          '<div class="dm-global-sub"></div>';
        document.body.append(box);
      }
      box.onclick = null;
      if (showCa) {
        const actLabel = caJob.action_label || "操作";
        const total = Math.max(1, Number(caJob.total) || 1);
        const done = Math.max(0, Number(caJob.done) || 0);
        const pct = Math.min(100, Math.round((done * 100) / total));
        box.href = "/docker/containers";
        if (onContainersPage && typeof window.dmOpenContainerJobModal === "function") {
          box.onclick = e => { e.preventDefault(); window.dmOpenContainerJobModal(); };
        }
        box.querySelector(".dm-global-title").textContent = `后台${actLabel}容器中`;
        box.querySelector(".dm-global-count").textContent = `${done} / ${caJob.total || 0}`;
        box.querySelector(".dm-global-bar i").style.width = `${Math.max(pct, 16)}%`;
        box.querySelector(".dm-global-sub").textContent = caJob.current
          ? `正在处理 ${caJob.current} · 点击查看进度`
          : "点击查看容器执行进度";
      } else if (showCleanup) {
        box.href = "/docker/cleanup";
        const total = Math.max(1, Number(cleanupJob.total) || 1);
        const done = Math.max(0, Number(cleanupJob.done) || 0);
        const pct = Math.min(100, Math.round((done * 100) / total));
        const label = cleanupJob.resumed
          ? "重启恢复清理中"
          : (cleanupJob.mode === "image_batch" ? "后台批量删除镜像中" : "后台空间清理中");
        box.querySelector(".dm-global-title").textContent = label;
        box.querySelector(".dm-global-count").textContent = `${done} / ${cleanupJob.total || 0} (${pct}%)`;
        box.querySelector(".dm-global-bar i").style.width = `${Math.max(pct, done ? 4 : 8)}%`;
        const subText = cleanupJob.current
          ? `正在处理 ${cleanupJob.current} · 点击查看`
          : (cleanupJob.reclaimed_label && cleanupJob.reclaimed > 0 ? `已释放约 ${cleanupJob.reclaimed_label} · 点击查看进度` : "点击返回空间清理页查看进度");
        box.querySelector(".dm-global-sub").textContent = subText;
      } else if (showPull) {
        box.href = "/docker/images";
        const pct = Math.max(0, Math.min(100, Number(pullJob.percent) || 0));
        box.querySelector(".dm-global-title").textContent = "后台拉取镜像中";
        box.querySelector(".dm-global-count").textContent = pullJob.layers_total > 0 ? `${pullJob.layers_done || 0} / ${pullJob.layers_total} 层 (${pct}%)` : "连接中…";
        box.querySelector(".dm-global-bar i").style.width = `${Math.max(pct, 10)}%`;
        box.querySelector(".dm-global-sub").textContent = `${pullJob.ref || "镜像"} · 点击查看详情`;
      }
    };

    const showTaskNotice = ({ tone, title, tagText, bodyText, actionLabel, actionHref, reloadOnAction, notifTag }) => {
      const existing = document.getElementById("dm-cleanup-notice");
      if (existing) existing.remove();
      const card = document.createElement("div");
      card.id = "dm-cleanup-notice";
      card.className = "dm-cleanup-notice";
      card.dataset.tone = tone;
      card.setAttribute("role", "status");
      card.setAttribute("aria-live", "polite");

      const head = document.createElement("div");
      head.className = "dm-cleanup-notice-head";
      const strong = document.createElement("strong");
      strong.textContent = title;
      head.append(strong);
      if (tagText) {
        const tag = document.createElement("span");
        tag.className = "dm-cleanup-notice-tag";
        tag.textContent = tagText;
        head.append(tag);
      }
      const closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "dm-cleanup-notice-close";
      closeBtn.setAttribute("aria-label", "关闭通知");
      closeBtn.textContent = "×";
      closeBtn.onclick = () => card.remove();
      head.append(closeBtn);

      const body = document.createElement("p");
      body.className = "dm-cleanup-notice-body";
      body.textContent = bodyText;

      const foot = document.createElement("div");
      foot.className = "dm-cleanup-notice-actions";
      if (reloadOnAction) {
        const refreshBtn = document.createElement("button");
        refreshBtn.type = "button";
        refreshBtn.className = "dm-cleanup-notice-link";
        refreshBtn.textContent = actionLabel;
        refreshBtn.onclick = () => location.reload();
        foot.append(refreshBtn);
      } else {
        const link = document.createElement("a");
        link.className = "dm-cleanup-notice-link";
        link.href = actionHref;
        link.textContent = actionLabel;
        foot.append(link);
      }

      card.append(head, body, foot);
      document.body.append(card);

      let hideTimer = setTimeout(() => card.remove(), 12000);
      card.addEventListener("mouseenter", () => clearTimeout(hideTimer));
      card.addEventListener("mouseleave", () => {
        clearTimeout(hideTimer);
        hideTimer = setTimeout(() => card.remove(), 5000);
      });

      if (typeof Notification === "function" && Notification.permission === "granted") {
        try {
          new Notification(`LyDeck · ${title}`, { body: bodyText, tag: notifTag });
        } catch {}
      }
    };

    const handleCleanup = job => {
      if (!job || !job.state) return;
      const imNotice = onImagesPage ? document.getElementById("im-notice") : null;
      if (job.state === "running") {
        sawRunning = true;
        if (job.id) setStore(RUNNING_KEY, job.id);
        if (imNotice && job.mode === "image_batch") {
          const reclaimed = job.reclaimed > 0 && job.reclaimed_label ? ` · 已释放约 ${job.reclaimed_label}` : "";
          const cur = job.current ? `（正在处理 ${job.current}）` : "";
          imNotice.textContent = `后台批量删除中：已清理 ${job.done || 0} / ${job.total || 0} 项${reclaimed}${cur}…`;
          imNotice.hidden = false;
        }
      } else if ((job.state === "done" || job.state === "stopped") && job.id) {
        const wasTracked = sawRunning || getStore(RUNNING_KEY) === job.id || lastState === "running";
        const finishedRecently = typeof job.finished === "number" && (Date.now() / 1000 - job.finished) < 600;
        const alreadyNotified = getStore(NOTIFIED_KEY) === job.id;
        const done = job.state === "done";
        const isBatchImg = job.mode === "image_batch";
        const parts = [`已清理 ${job.done || 0} / ${job.total || 0} 项`];
        if (job.reclaimed > 0 && job.reclaimed_label) parts.push(`释放约 ${job.reclaimed_label}`);
        if (job.skipped > 0) parts.push(`跳过 ${job.skipped} 项`);
        if (!done && job.message) parts.push(job.message);
        const title = isBatchImg ? (done ? "批量镜像删除完成" : "批量镜像删除已停止") : (done ? "空间清理已完成" : "空间清理已停止");
        const bodyText = parts.join(" · ");
        const bannerStale = Boolean(imNotice && !imNotice.hidden && /后台批量删除/.test(imNotice.textContent || ""));

        if (onImagesPage && isBatchImg && (wasTracked || bannerStale)) {
          const summary = `${title}：${bodyText}`;
          if (imNotice) {
            imNotice.textContent = `${summary}，正在刷新镜像列表…`;
            imNotice.hidden = false;
          }
          try { sessionStorage.setItem("dm-images-done-banner", summary); } catch {}
          setStore(NOTIFIED_KEY, job.id);
          setStore(RUNNING_KEY, "");
          sawRunning = false;
          setTimeout(() => {
            if (!document.querySelector("dialog[open]")) location.reload();
          }, 900);
          lastState = job.state;
          return;
        }

        if (!alreadyNotified && (wasTracked || finishedRecently)) {
          setStore(NOTIFIED_KEY, job.id);
          setStore(RUNNING_KEY, "");
          showTaskNotice({
            tone: done ? "success" : "warning",
            title,
            tagText: job.resumed ? "重启恢复" : "",
            bodyText,
            actionLabel: (isBatchImg && onImagesPage) ? "刷新镜像列表" : (onCleanupPage ? "刷新资源占用" : "查看清理历史 ↗"),
            actionHref: "/docker/cleanup",
            reloadOnAction: onCleanupPage || (isBatchImg && onImagesPage),
            notifTag: "lydeck-cleanup-" + job.id,
          });
        } else if (getStore(RUNNING_KEY) === job.id) {
          setStore(RUNNING_KEY, "");
        }
        sawRunning = false;
      }
      lastState = job.state;
    };

    const handlePull = pullJob => {
      if (!pullJob || !pullJob.state) return;
      if (pullJob.state === "running") {
        sawPullRunning = true;
        if (pullJob.id) setStore(PULL_RUNNING_KEY, pullJob.id);
      } else if ((pullJob.state === "done" || pullJob.state === "error") && pullJob.id) {
        const wasTracked = sawPullRunning || getStore(PULL_RUNNING_KEY) === pullJob.id || lastPullState === "running";
        const finishedRecently = typeof pullJob.finished === "number" && (Date.now() / 1000 - pullJob.finished) < 600;
        const alreadyNotified = getStore(PULL_NOTIFIED_KEY) === pullJob.id;
        if (!alreadyNotified && (wasTracked || finishedRecently)) {
          setStore(PULL_NOTIFIED_KEY, pullJob.id);
          setStore(PULL_RUNNING_KEY, "");
          const done = pullJob.state === "done";
          showTaskNotice({
            tone: done ? "success" : "warning",
            title: done ? "镜像拉取已完成" : "镜像拉取失败",
            tagText: "拉取任务",
            bodyText: [pullJob.ref, pullJob.message].filter(Boolean).join(" · "),
            actionLabel: onImagesPage ? "刷新镜像列表" : "查看本地镜像 ↗",
            actionHref: "/docker/images",
            reloadOnAction: onImagesPage,
            notifTag: "lydeck-pull-" + pullJob.id,
          });
        } else if (getStore(PULL_RUNNING_KEY) === pullJob.id) {
          setStore(PULL_RUNNING_KEY, "");
        }
        sawPullRunning = false;
      }
      lastPullState = pullJob.state;
    };

    const handleContainerAction = caJob => {
      if (!caJob || !caJob.state) return;
      if (caJob.state === "running") {
        sawCaRunning = true;
        if (caJob.id) setStore(CA_RUNNING_KEY, caJob.id);
      } else if ((caJob.state === "done" || caJob.state === "error") && caJob.id) {
        const wasTracked = sawCaRunning || getStore(CA_RUNNING_KEY) === caJob.id || lastCaState === "running";
        const finishedRecently = typeof caJob.finished === "number" && (Date.now() / 1000 - caJob.finished) < 120;
        const alreadyNotified = getStore(CA_NOTIFIED_KEY) === caJob.id;
        if (!alreadyNotified && (wasTracked || finishedRecently)) {
          setStore(CA_NOTIFIED_KEY, caJob.id);
          setStore(CA_RUNNING_KEY, "");
          const actLabel = caJob.action_label || "操作";
          const ok = caJob.state === "done";
          const names = (caJob.items || []).map(x => x.name).filter(Boolean);
          const targetLabel = names.length <= 2 ? names.join("、") : `${names.slice(0, 2).join("、")} 等 ${names.length} 个容器`;
          window.dispatchEvent(new CustomEvent("dm-container-action-done", { detail: caJob }));
          const modalOpen = Boolean(onContainersPage && document.getElementById("fleet-modal")?.open);
          if (!modalOpen) {
            showTaskNotice({
              tone: ok ? "success" : "warning",
              title: ok ? `容器${actLabel}已完成` : `容器${actLabel}部分需核对`,
              tagText: "后台任务",
              bodyText: [targetLabel, caJob.message].filter(Boolean).join(" · "),
              actionLabel: onContainersPage ? "刷新容器列表" : "查看容器实例 ↗",
              actionHref: "/docker/containers",
              reloadOnAction: onContainersPage,
              notifTag: "lydeck-ca-" + caJob.id,
            });
          }
        } else if (getStore(CA_RUNNING_KEY) === caJob.id) {
          setStore(CA_RUNNING_KEY, "");
        }
        sawCaRunning = false;
      }
      lastCaState = caJob.state;
    };

    let lastCleanupObj = null;
    let lastPullObj = null;
    let lastCaObj = null;
    const renderAll = () => {
      syncSidebarBadges(lastCleanupObj, lastPullObj, lastCaObj);
      syncGlobalWidget(lastCleanupObj, lastPullObj, lastCaObj);
    };

    const pollGlobal = async () => {
      clearTimeout(pollTimer);
      try {
        const res = await fetch("/docker/tasks/status", { cache: "no-store", signal: AbortSignal.timeout(8000) });
        if (!res.ok) return;
        const data = await res.json();
        lastCleanupObj = data.cleanup || null;
        lastPullObj = data.pull || null;
        lastCaObj = data.container_action || null;
        handleCleanup(lastCleanupObj);
        handlePull(lastPullObj);
        handleContainerAction(lastCaObj);
        renderAll();
        if ((lastCleanupObj && lastCleanupObj.state === "running")
            || (lastPullObj && lastPullObj.state === "running")
            || (lastCaObj && lastCaObj.state === "running")) {
          pollTimer = setTimeout(pollGlobal, 1000);
        }
      } catch {
        if (sawRunning || sawPullRunning || sawCaRunning) pollTimer = setTimeout(pollGlobal, 5000);
      }
    };

    const monitorApi = {
      update(job) {
        lastCleanupObj = job;
        handleCleanup(job);
        renderAll();
      },
      updateContainerAction(job) {
        lastCaObj = job;
        handleContainerAction(job);
        renderAll();
      },
      ping() {
        setStore(PING_KEY, String(Date.now()));
      },
      poll: pollGlobal,
    };
    window.dmCleanupMonitor = monitorApi;
    window.dmTaskMonitor = monitorApi;

    pollGlobal();
    window.addEventListener("storage", e => {
      if (e.key === PING_KEY) pollGlobal();
      if ((e.key === NOTIFIED_KEY || e.key === PULL_NOTIFIED_KEY || e.key === CA_NOTIFIED_KEY) && e.newValue) {
        const card = document.getElementById("dm-cleanup-notice");
        if (card) card.remove();
      }
    });
  }
})();

// === Partial-mask click-to-reveal for secret / API key / env password inputs ===
(() => {
  if (!document.querySelector(".shell")) return;

  const SKIP_IDS = new Set(["recovery-password", "edit-u-pass", "admin-new-pw", "admin-new-pw2"]);

  function maskSecret(val) {
    const s = String(val || "");
    const len = s.length;
    if (!len) return "";
    if (len <= 4) return "*".repeat(len);
    if (len <= 8) return s.slice(0, 1) + "*".repeat(len - 2) + s.slice(-1);
    if (len <= 14) return s.slice(0, 2) + "*".repeat(len - 4) + s.slice(-2);
    if (len <= 24) return s.slice(0, 4) + "*".repeat(len - 8) + s.slice(-4);
    const head = Math.min(8, Math.max(4, Math.floor(len * 0.14)));
    const tail = Math.min(8, Math.max(4, Math.floor(len * 0.14)));
    const stars = Math.min(48, Math.max(6, len - head - tail));
    return s.slice(0, head) + "*".repeat(stars) + s.slice(-tail);
  }

  function shouldEnhance(input) {
    if (!input || input.tagName !== "INPUT" || input.dataset.secretMask === "1") return false;
    if (input.type !== "password") return false;
    if (input.hasAttribute("data-no-secret-mask")) return false;
    if (SKIP_IDS.has(input.id)) return false;
    if (input.autocomplete === "current-password") return false;
    if (input.closest("form.identity, .pass-box, #tab-users, #user-modal, #admin-pw-form")) return false;
    if (input.nextElementSibling && input.nextElementSibling.hasAttribute("data-eye")) return false;
    return true;
  }

  function enhanceOne(input) {
    if (!shouldEnhance(input)) return;
    input.dataset.secretMask = "1";
    input.type = "text";
    input.setAttribute("autocomplete", "off");
    input.setAttribute("spellcheck", "false");
    if (!input.title) input.title = "默认局部隐藏，点击输入框可查看或编辑全部内容";

    const wrap = document.createElement("span");
    wrap.className = "dm-secret-wrap";
    const overlay = document.createElement("span");
    overlay.className = "dm-secret-mask";
    overlay.setAttribute("aria-hidden", "true");
    input.parentNode.insertBefore(wrap, input);
    wrap.append(input, overlay);

    const sync = () => {
      const focused = document.activeElement === input;
      const val = input.value || "";
      if (!focused && val.length > 0) {
        overlay.textContent = maskSecret(val);
        const cs = getComputedStyle(input);
        if (parseFloat(cs.paddingLeft) > 0) overlay.style.paddingLeft = cs.paddingLeft;
        if (parseFloat(cs.paddingRight) > 0) overlay.style.paddingRight = cs.paddingRight;
        if (parseFloat(cs.fontSize) > 0) overlay.style.fontSize = cs.fontSize;
        wrap.classList.add("is-masked");
      } else {
        overlay.textContent = "";
        wrap.classList.remove("is-masked");
      }
    };

    input.addEventListener("focus", sync);
    input.addEventListener("blur", sync);
    input.addEventListener("input", sync);
    input.addEventListener("change", sync);
    if (input.form) {
      input.form.addEventListener("reset", () => setTimeout(sync, 0));
    }
    sync();
  }

  function enhanceAll(root = document) {
    if (!root || !root.querySelectorAll) return;
    if (root.nodeType === 1 && root.matches && root.matches('input[type="password"]')) {
      enhanceOne(root);
    }
    root.querySelectorAll('input[type="password"]').forEach(enhanceOne);
  }

  window.dmMaskSecret = maskSecret;
  window.dmEnhanceSecretInputs = enhanceAll;

  enhanceAll(document);
  const obs = new MutationObserver(muts => {
    for (const m of muts) {
      for (const node of m.addedNodes) {
        if (node.nodeType === 1) enhanceAll(node);
      }
    }
  });
  if (document.body) obs.observe(document.body, { childList: true, subtree: true });
})();
