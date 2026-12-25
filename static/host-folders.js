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
      <div class="folder-nav">
        <button type="button" data-role="up">上一级</button>
        <code></code>
        <button type="button" class="folder-new-btn" data-role="new" hidden>+ 新建目录</button>
      </div>
      <div class="folder-inline-editor" data-role="mkdir-bar" hidden>
        <input type="text" data-role="mkdir-input" placeholder="输入新目录名（如 app-data）" aria-label="新建目录名称" autocomplete="off">
        <button type="button" class="primary" data-role="mkdir-ok">创建</button>
        <button type="button" data-role="mkdir-cancel">取消</button>
      </div>
      <input type="search" data-role="filter" placeholder="筛选当前目录" aria-label="筛选当前目录">
      <small role="status"></small>
      <div class="folder-list"></div>
      <div class="folder-actions">
        <button type="button" data-role="cancel">取消</button>
        <button type="button" class="primary" data-role="use">选择当前目录</button>
      </div>`;
    const up = dialog.querySelector('[data-role="up"]');
    const newBtn = dialog.querySelector('[data-role="new"]');
    const mkdirBar = dialog.querySelector('[data-role="mkdir-bar"]');
    const mkdirInput = dialog.querySelector('[data-role="mkdir-input"]');
    const mkdirOk = dialog.querySelector('[data-role="mkdir-ok"]');
    const mkdirCancel = dialog.querySelector('[data-role="mkdir-cancel"]');
    const filter = dialog.querySelector('[data-role="filter"]');
    const status = dialog.querySelector("small");
    const list = dialog.querySelector(".folder-list");
    const current = dialog.querySelector("code");
    const cancel = dialog.querySelector('[data-role="cancel"]');
    const use = dialog.querySelector('[data-role="use"]');
    dialog.querySelector("h2").textContent = "选择宿主机目录 → " + opener.dataset.folder;
    let root = "", path = "", data = {folders: []}, pending, busy = false, renaming = "", highlight = "";

    const getCsrf = () => opener.form?.elements?.csrf?.value || document.querySelector('input[name="csrf"]')?.value || "";

    function setStatus(text, isError = false) {
      status.textContent = text;
      status.classList.toggle("folder-err", Boolean(isError));
    }

    function setBusy(flag) {
      busy = flag;
      up.disabled = flag || !path;
      use.disabled = flag || !path;
      newBtn.disabled = flag || !path;
      filter.disabled = flag;
      mkdirOk.disabled = flag;
      mkdirCancel.disabled = flag;
    }

    function closeMkdir() {
      mkdirBar.hidden = true;
      mkdirInput.value = "";
    }

    async function mutate(endpoint, payload, okMsg) {
      setBusy(true);
      setStatus("正在处理目录操作…");
      try {
        const res = await fetch(endpoint, {
          method: "POST",
          headers: {"X-Requested-With": "XMLHttpRequest"},
          body: new URLSearchParams({csrf: getCsrf(), root, path, ...payload}),
        });
        const body = await res.json().catch(() => ({}));
        if (!res.ok || !Array.isArray(body.folders)) {
          setStatus(body.message || "目录操作失败，请检查权限或目录名。", true);
          return null;
        }
        data = body;
        renaming = "";
        closeMkdir();
        render(okMsg);
        return body;
      } catch {
        setStatus("目录操作请求异常，请稍后重试。", true);
        return null;
      } finally {
        setBusy(false);
      }
    }

    function pickPath(chosen) {
      if (!chosen) return;
      field.value = chosen;
      for (const type of ["input", "change"]) field.dispatchEvent(new Event(type, {bubbles:true}));
      dialog.close();
    }

    function render(customNotice = "") {
      list.replaceChildren();
      const query = filter.value.toLowerCase();
      let highlightRow = null;
      for (const name of data.folders) {
        if (!name.toLowerCase().includes(query)) continue;
        if (!root) {
          const wrap = document.createElement("div");
          wrap.className = "folder-row";
          const row = document.createElement("button");
          row.type = "button";
          row.className = "folder-item-btn";
          row.textContent = name;
          row.onclick = () => load(name, name);
          const tools = document.createElement("div");
          tools.className = "folder-row-tools";
          const pickBtn = document.createElement("button");
          pickBtn.type = "button";
          pickBtn.className = "folder-tool-btn pick";
          pickBtn.title = "直接选定此挂载目录";
          pickBtn.setAttribute("aria-label", "选定 " + name);
          pickBtn.textContent = "选定";
          pickBtn.onclick = e => {
            e.stopPropagation();
            pickPath(name);
          };
          tools.append(pickBtn);
          wrap.append(row, tools);
          list.append(wrap);
          continue;
        }
        const wrap = document.createElement("div");
        wrap.className = "folder-row" + (highlight && name === highlight ? " is-highlight" : "");
        if (renaming === name) {
          const form = document.createElement("div");
          form.className = "folder-rename-form";
          const inp = document.createElement("input");
          inp.type = "text";
          inp.value = name;
          inp.setAttribute("aria-label", "重命名目录 " + name);
          const saveBtn = document.createElement("button");
          saveBtn.type = "button";
          saveBtn.className = "primary";
          saveBtn.textContent = "保存";
          const cancelBtn = document.createElement("button");
          cancelBtn.type = "button";
          cancelBtn.textContent = "取消";
          const submitRename = async () => {
            const nextName = inp.value.trim();
            if (!nextName || nextName === name) {
              renaming = "";
              render();
              return;
            }
            highlight = nextName;
            await mutate("/store/host-folders/rename", {old_name: name, new_name: nextName}, `已重命名为 ${nextName}`);
          };
          saveBtn.onclick = submitRename;
          cancelBtn.onclick = () => { renaming = ""; render(); };
          inp.onkeydown = e => {
            if (e.key === "Enter") { e.preventDefault(); submitRename(); }
            else if (e.key === "Escape") { e.preventDefault(); renaming = ""; render(); }
          };
          form.append(inp, saveBtn, cancelBtn);
          wrap.append(form);
          list.append(wrap);
          setTimeout(() => { inp.focus(); inp.select(); }, 0);
          continue;
        }
        const openBtn = document.createElement("button");
        openBtn.type = "button";
        openBtn.className = "folder-item-btn";
        openBtn.textContent = name;
        openBtn.onclick = () => {
          highlight = "";
          load(root, path + "/" + name);
        };
        const tools = document.createElement("div");
        tools.className = "folder-row-tools";
        const pickBtn = document.createElement("button");
        pickBtn.type = "button";
        pickBtn.className = "folder-tool-btn pick";
        pickBtn.title = "直接选定此目录";
        pickBtn.setAttribute("aria-label", "选定 " + name);
        pickBtn.textContent = "选定";
        pickBtn.onclick = e => {
          e.stopPropagation();
          if (busy) return;
          pickPath(path + "/" + name);
        };
        const renBtn = document.createElement("button");
        renBtn.type = "button";
        renBtn.className = "folder-tool-btn";
        renBtn.title = "重命名目录";
        renBtn.setAttribute("aria-label", "重命名 " + name);
        renBtn.textContent = "重命名";
        renBtn.onclick = e => {
          e.stopPropagation();
          if (busy) return;
          closeMkdir();
          renaming = name;
          render();
        };
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "folder-tool-btn danger";
        delBtn.title = "删除空目录";
        delBtn.setAttribute("aria-label", "删除空目录 " + name);
        delBtn.textContent = "删除";
        delBtn.onclick = async e => {
          e.stopPropagation();
          if (busy) return;
          if (!confirm(`确认删除空目录「${name}」？（非空或容器正在使用的目录会被安全拒绝）`)) return;
          highlight = "";
          await mutate("/store/host-folders/rmdir", {name}, `已删除空目录 ${name}`);
        };
        tools.append(pickBtn, renBtn, delBtn);
        wrap.append(openBtn, tools);
        list.append(wrap);
        if (highlight && name === highlight) highlightRow = wrap;
      }
      if (highlightRow) highlightRow.scrollIntoView({block: "nearest"});
      if (customNotice) {
        setStatus(customNotice, false);
        return;
      }
      setStatus(!root ? "点击进入目录浏览，或点右侧「选定」直接使用该挂载路径"
        : data.truncated ? "仅列出前 2000 个目录，可手动填写其他路径"
        : !list.childElementCount ? (query ? "没有匹配的目录" : "没有可见的子目录，可直接点右下角「选择当前目录」或「+ 新建目录」")
        : "点击进入子目录，或点「选定」直接填入当前输入框（支持新建/重命名/删空目录）", false);
    }

    async function load(base, target) {
      pending?.abort();
      pending = new AbortController();
      root = base;
      path = target;
      renaming = "";
      closeMkdir();
      current.textContent = path || "宿主机";
      newBtn.hidden = !path;
      filter.value = "";
      list.replaceChildren();
      setStatus("读取目录中…", false);
      up.disabled = use.disabled = filter.disabled = newBtn.disabled = true;
      try {
        const res = await fetch("/store/host-folders", {method:"POST", signal:pending.signal,
          headers:{"X-Requested-With":"XMLHttpRequest"},
          body:new URLSearchParams({csrf: getCsrf(), root, path})});
        data = await res.json();
        if (!res.ok || !Array.isArray(data.folders)) throw Error();
        render();
        list.scrollTop = 0;
        filter.disabled = false;
        use.disabled = !path;
        newBtn.disabled = !path;
      } catch (err) {
        if (err && err.name === "AbortError") return;
        setStatus(
          path
            ? "无法列出此目录的子文件夹（可能是 FUSE/网盘挂载或权限限制），仍可直接点右下角「选择当前目录」使用此路径。"
            : "无法读取此位置，请返回选择其他路径，或取消后手动填写。",
          true,
        );
        use.disabled = !path;
      } finally {
        up.disabled = !path;
      }
    }

    newBtn.onclick = () => {
      if (busy || !path) return;
      renaming = "";
      mkdirBar.hidden = false;
      mkdirInput.value = "";
      mkdirInput.focus();
    };
    mkdirCancel.onclick = closeMkdir;
    const submitMkdir = async () => {
      const name = mkdirInput.value.trim();
      if (!name) {
        setStatus("请先输入要创建的目录名称。", true);
        mkdirInput.focus();
        return;
      }
      highlight = name;
      await mutate("/store/host-folders/mkdir", {name}, `已新建目录 ${name}，点击即可进入`);
    };
    mkdirOk.onclick = submitMkdir;
    mkdirInput.onkeydown = e => {
      if (e.key === "Enter") { e.preventDefault(); submitMkdir(); }
      else if (e.key === "Escape") { e.preventDefault(); closeMkdir(); }
    };

    up.onclick = () => {
      highlight = "";
      path === root ? load("", "") : load(root, path.slice(0, path.lastIndexOf("/")));
    };
    filter.oninput = () => render();
    cancel.onclick = () => dialog.close();
    use.onclick = () => pickPath(path);
    dialog.onclose = () => { pending?.abort(); dialog.remove(); opener.focus(); };
    document.body.append(dialog);
    dialog.showModal();
    load("", "");
  });
})();
