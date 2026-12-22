(() => {
  document.addEventListener("click", event => {
    const opener = event.target.closest("button[data-folder]");
    if (!opener) return;
    const field = opener.closest(".mount-field").querySelector("input");
    const dialog = document.createElement("dialog");
    dialog.className = "host-picker";
    dialog.setAttribute("aria-labelledby", "host-folder-title");
    dialog.innerHTML = `
      <h2 id="host-folder-title"></h2>
      <div class="folder-nav"><button type="button">上一级</button><code></code></div>
      <input type="search" placeholder="筛选当前目录" aria-label="筛选当前目录">
      <small role="status"></small>
      <div class="folder-list"></div>
      <div class="folder-actions"><button type="button">取消</button>
        <button type="button" class="primary">选择当前目录</button></div>`;
    const [up, cancel, use] = dialog.querySelectorAll("button");
    const filter = dialog.querySelector("input");
    const status = dialog.querySelector("small");
    const list = dialog.querySelector(".folder-list");
    const current = dialog.querySelector("code");
    dialog.querySelector("h2").textContent = "选择宿主机目录 → " + opener.dataset.folder;
    let root = "", path = "", data, pending;
    function render() {
      list.replaceChildren();
      const query = filter.value.toLowerCase();
      for (const name of data.folders) {
        if (!name.toLowerCase().includes(query)) continue;
        const row = document.createElement("button");
        row.type = "button";
        row.textContent = name;
        row.onclick = () => load(root || name, root ? path + "/" + name : name);
        list.append(row);
      }
      status.textContent = !root ? "常用路径和已有挂载位置，点击查看可用目录"
        : data.truncated ? "仅列出前 2000 个目录，可手动填写其他路径"
        : !list.childElementCount ? (query ? "没有匹配的目录" : "没有可见的子目录")
        : "点击进入子目录，确认后只填入当前输入框";
    }
    async function load(base, target) {
      pending = new AbortController();
      root = base;
      path = target;
      current.textContent = path || "宿主机";
      filter.value = "";
      list.replaceChildren();
      status.textContent = "读取目录中…";
      up.disabled = use.disabled = filter.disabled = true;
      try {
        const csrf = opener.form.elements.csrf.value;
        const res = await fetch("/store/host-folders", {method:"POST", signal:pending.signal,
          headers:{"X-Requested-With":"XMLHttpRequest"},
          body:new URLSearchParams({csrf, root, path})});
        data = await res.json();
        if (!res.ok || !Array.isArray(data.folders)) throw Error();
        render();
        list.scrollTop = 0;
        filter.disabled = false;
        use.disabled = !path;
      } catch {
        status.textContent = "无法读取此位置，请返回选择其他路径，或取消后手动填写。";
      } finally {
        up.disabled = !path;
      }
    }
    up.onclick = () => path === root ? load("", "") : load(root, path.slice(0, path.lastIndexOf("/")));
    filter.oninput = render;
    cancel.onclick = () => dialog.close();
    use.onclick = () => {
      field.value = path;
      for (const type of ["input", "change"]) field.dispatchEvent(new Event(type, {bubbles:true}));
      dialog.close();
    };
    dialog.onclose = () => { pending?.abort(); dialog.remove(); opener.focus(); };
    document.body.append(dialog);
    dialog.showModal();
    load("", "");
  });
})();
