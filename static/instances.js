"use strict";
(()=>{
  const catalog=JSON.parse(document.getElementById("instance-catalog")?.textContent||"{}");
  const keys=Object.keys(catalog).sort((a,b)=>b.length-a.length);
  const choices=[
    [/^build-cache$/,"#db8415","M3 7l9-5 9 5-9 5zM3 12l9 5 9-5M3 17l9 5 9-5"],
    [/docker-manger/i,"#088b88","M3 6h18v5H3zM3 14h18v5H3zM6 8h2M6 16h2"],
    [/tools|code/i,"#287bfd","M7 7l-5 5 5 5M17 7l5 5-5 5M14 4l-4 16"],
    [/whoami/i,"#1698cc","M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21a8 8 0 0 1 16 0"],
    [/uptime|monitor/i,"#0ba481","M2 12h5l3-8 4 16 3-8h5"],
    [/zabbix/i,"#df394a","M6 5h12L6 19h12"],
    [/mysql|maria|postgres|redis|mongo/i,"#3478ba","M4 6a8 3 0 1 0 16 0 8 3 0 0 0-16 0v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0"],
    [/actual|budget/i,"#8352c6","M4 20 12 4l8 16M6 15h12"]
  ];
  function identity(el){
    const {instance:name,owner,caption,service}=el.dataset;
    if(!name)return;
    const isAdopt=!!owner&&owner.startsWith("adopt-");
    const project=owner&&owner!=="None"&&!isAdopt?owner:"";
    const key=(project&&Object.hasOwn(catalog,project)?project:keys.find(k=>name===k||name.startsWith(k+"-")))||project||name;
    const [title,icon]=Object.hasOwn(catalog,key)?catalog[key]:[];
    let raw=key.replace(/^center-/,"").replace(/^(1panel|fnos|casaos)-/,"");
    if(isAdopt&&!title){
      const stripped=raw.replace(/-\d+$/,"");
      const m=stripped.match(/^(.+?)-\1$/);
      raw=m?m[1]:stripped;
    }
    const nice=({"it-tools":"IT Tools",whoami:"Whoami","actual-budget":"Actual Budget","uptime-kuma":"Uptime Kuma","zabbix-server":"Zabbix Server"})[raw]||
      raw.replace(/[-_]+/g," ").replace(/\b[a-z]/g,c=>c.toUpperCase());
    const label=caption||title||((key.startsWith("docker-manger-")||key.startsWith("lydeck-"))?"LyDeck":nice);
    const effectiveService=isAdopt&&service==="container"?"":service;
    const suffix=effectiveService||(name.startsWith(key+"-")?name.slice(key.length+1).replace(/-\d+$/,""):"");
    const text=caption||!suffix||["app","web",key,raw].includes(suffix)?label:label+" · "+suffix;
    const mark=document.createElement("span");
    mark.className="ci-icon";
    mark.setAttribute("aria-hidden","true");
    const [,color,path]=choices.find(([rx])=>rx.test(raw))||[null,["#367de2","#9755d6","#159480","#d2586a","#5263cd"][Array.from(key).reduce((s,c)=>s+c.codePointAt(0),0)%5],"M3 7l9-5 9 5v10l-9 5-9-5zM3 7l9 5 9-5M12 12v10"];
    mark.style.setProperty("--ci",color);
    mark.innerHTML='<svg viewBox="0 0 24 24"><path d="'+path+'"/></svg>';
    if(typeof icon==="string"&&/^(https?:\/\/|\/[^/]|data:image\/)/i.test(icon)){
      const img=new Image();
      img.alt="";img.loading="lazy";img.referrerPolicy="no-referrer";
      img.onload=()=>mark.classList.add("loaded");
      img.onerror=()=>img.remove();
      mark.append(img);img.src=icon;
    }
    const copy=document.createElement("span");
    copy.className="ci-copy";
    const main=document.createElement("span");
    main.textContent=text;
    copy.append(main);
    if(!el.closest(".service-row")&&(!el.closest(".line.item")||el.nextElementSibling?.textContent.startsWith("已接管"))){
      const sub=document.createElement("span");
      sub.textContent=name;copy.append(sub);
    }
    el.title=text+" · "+name;
    el.classList.add("ci-identity");
    el.replaceChildren(mark,copy);
  }
  function scan(node){
    if(node.nodeType!==1)return;
    if(node.matches("[data-instance]"))identity(node);
    node.querySelectorAll("[data-instance]").forEach(identity);
  }
  scan(document.body);
  new MutationObserver(records=>{
    for(const r of records){
      if(r.type==="attributes")identity(r.target);
      else for(const node of r.addedNodes)scan(node);
    }
  }).observe(document.body,{subtree:true,childList:true,attributes:true,attributeFilter:["data-caption"]});
})();
