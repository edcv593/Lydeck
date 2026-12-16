(()=>{
  const toggle=document.getElementById("theme-toggle");
  const syncTheme=()=>{
    if(!toggle)return;
    const dark=document.documentElement.dataset.theme==="dark";
    toggle.setAttribute("aria-pressed",String(dark));
    toggle.setAttribute("aria-label",dark?"切换浅色模式":"切换深色模式");
    const label=toggle.querySelector(".theme-label");
    if(label)label.textContent=dark?"浅色模式":"深色模式";
  };
  const switchTheme=()=>{
    const next=document.documentElement.dataset.theme==="dark"?"light":"dark";
    if(next==="dark")document.documentElement.dataset.theme="dark";
    else delete document.documentElement.dataset.theme;
    try{localStorage.setItem("dm-theme",next)}catch{}
    syncTheme();
  };
  if(toggle){
    syncTheme();
    toggle.onclick=switchTheme;
  }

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
})();
