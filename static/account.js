(()=>{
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
