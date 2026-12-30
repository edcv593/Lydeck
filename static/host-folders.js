(() => {
  async function copyPathInside(dialog, text) {
    if (!text) return false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch {}
    try {
      const tmp = document.createElement("textarea");
      tmp.value = text;
      tmp.setAttribute("readonly", "");
      tmp.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
      (dialog || document.body).append(tmp);
      tmp.select();
      const ok = document.execCommand("copy");
      tmp.remove();
      return Boolean(ok);
    } catch {
      return false;
    }
  }

  function openHostFolderPicker(options = {}) {
    const opener = options.opener || null;
    const field = options.field || null;
    const onPick = typeof options.onPick === "function" ? options.onPick : null;
    const dialog = document.createElement("dialog");
    dialog.className = "host-picker";
    dialog.setAttribute("aria-labelledby", "host-folder-title");
    dialog.innerHTML = `
      <h2 id="host-folder-title"></h2>
      <div class="folder-nav">
        <button type="button" data-role="up">上一级</button>
        <div class="folder-crumbs" data-role="crumbs" aria-label="当前路径"></div>
        <button type="button" class="folder-new-btn" data-role="new" hidden>+ 新建目录</button>
      </div>
      <div class="folder-path-bar" data-role="path-bar" hidden>
        <code data-role="cur-path"></code>
        <button type="button" class="folder-tool-btn copy" data-role="copy-cur">复制路径</button>
      </div>
      <div class="folder-inline-editor" data-role="mkdir-bar" hidden>
        <input type="text" data-role="mkdir-input" placeholder="输入新目录名（如 app-data）" aria-label="新建目录名称" autocomplete="off">
        <button type="button" class="primary" data-role="mkdir-ok">创建</button>
        <button type="button" data-role="mkdir-cancel">取消</button>
      </div>
      <div class="folder-search-row">
        <input type="search" data-role="filter" placeholder="筛选当前目录，或按回车递归查找子目录…" aria-label="筛选或查找目录">
        <button type="button" data-role="deep-search" title="在当前目录（或全部存储池）下递归查找匹配的子目录">🔍 查找目录</button>
        <button type="button" data-role="clear-search" hidden>返回浏览</button>
      </div>
      <small role="status"></small>
      <div class="folder-list"></div>
      <div class="folder-actions">
        <button type="button" data-role="cancel">取消</button>
        <button type="button" class="primary" data-role="use"></button>
      </div>`;
    const up = dialog.querySelector('[data-role="up"]');
    const newBtn = dialog.querySelector('[data-role="new"]');
    const pathBar = dialog.querySelector('[data-role="path-bar"]');
    const curPathEl = dialog.querySelector('[data-role="cur-path"]');
    const copyCurBtn = dialog.querySelector('[data-role="copy-cur"]');
    const mkdirBar = dialog.querySelector('[data-role="mkdir-bar"]');
    const mkdirInput = dialog.querySelector('[data-role="mkdir-input"]');
    const mkdirOk = dialog.querySelector('[data-role="mkdir-ok"]');
    const mkdirCancel = dialog.querySelector('[data-role="mkdir-cancel"]');
    const filter = dialog.querySelector('[data-role="filter"]');
    const deepSearchBtn = dialog.querySelector('[data-role="deep-search"]');
    const clearSearchBtn = dialog.querySelector('[data-role="clear-search"]');
    const status = dialog.querySelector("small");
    const list = dialog.querySelector(".folder-list");
    const crumbs = dialog.querySelector('[data-role="crumbs"]');
    const cancel = dialog.querySelector('[data-role="cancel"]');
    const use = dialog.querySelector('[data-role="use"]');
    dialog.querySelector("h2").textContent = options.title || "选择宿主机目录";
    use.textContent = options.pickLabel || "选择当前目录";
    let root = "", path = "", data = {folders: [], items: []}, rootMeta = new Map(), pending, busy = false, renaming = "", highlight = "";
    let searchMode = false, searchResults = [], searchQuery = "", searchTruncated = false;

    const getCsrf = () =>
      options.csrf ||
      opener?.form?.elements?.csrf?.value ||
      document.querySelector('input[name="csrf"]')?.value ||
      document.body?.dataset?.csrf ||
      "";

    function setStatus(text, isError = false) {
      status.textContent = text;
      status.classList.toggle("folder-err", Boolean(isError));
    }

    function updatePathBar() {
      pathBar.hidden = !path;
      curPathEl.textContent = path || "";
      curPathEl.title = path || "";
    }

    function setBusy(flag) {
      busy = flag;
      up.disabled = flag || (!path && !searchMode);
      use.disabled = flag || !path;
      newBtn.disabled = flag || !path;
      filter.disabled = flag;
      deepSearchBtn.disabled = flag;
      clearSearchBtn.disabled = flag;
      mkdirOk.disabled = flag;
      mkdirCancel.disabled = flag;
    }

    function closeMkdir() {
      mkdirBar.hidden = true;
      mkdirInput.value = "";
    }

    function exitSearch() {
      searchMode = false;
      searchResults = [];
      searchQuery = "";
      searchTruncated = false;
      clearSearchBtn.hidden = true;
    }

    function makeCopyBtn(targetPath) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "folder-tool-btn copy";
      btn.title = "复制完整路径：" + targetPath;
      btn.setAttribute("aria-label", "复制路径 " + targetPath);
      btn.textContent = "复制";
      btn.onclick = async e => {
        e.stopPropagation();
        const ok = await copyPathInside(dialog, targetPath);
        const orig = btn.textContent;
        btn.textContent = ok ? "已复制" : "失败";
        setStatus(ok ? `已复制路径：${targetPath}` : "复制失败，请手动选中上方路径复制", !ok);
        setTimeout(() => { btn.textContent = orig; }, 1400);
      };
      return btn;
    }

    function renderCrumbs() {
      crumbs.replaceChildren();
      const homeBtn = document.createElement("button");
      homeBtn.type = "button";
      homeBtn.className = "folder-crumb" + (!path ? " is-current" : "");
      homeBtn.textContent = "宿主机";
      homeBtn.disabled = !path && !searchMode;
      homeBtn.onclick = () => { highlight = ""; exitSearch(); load("", ""); };
      crumbs.append(homeBtn);
      updatePathBar();
      if (!path) return;

      const meta = rootMeta.get(root);
      const rootLabel = (meta && meta.title && meta.title !== root) ? meta.title : root;
      const sep0 = document.createElement("span");
      sep0.className = "folder-crumb-sep";
      sep0.textContent = "/";
      const rootBtn = document.createElement("button");
      rootBtn.type = "button";
      rootBtn.className = "folder-crumb" + (path === root ? " is-current" : "");
      rootBtn.textContent = rootLabel;
      rootBtn.title = root;
      rootBtn.disabled = path === root && !searchMode;
      rootBtn.onclick = () => { highlight = ""; exitSearch(); load(root, root); };
      crumbs.append(sep0, rootBtn);

      if (path.length > root.length && path.startsWith(root + "/")) {
        const rel = path.slice(root.length + 1).split("/").filter(Boolean);
        let acc = root;
        rel.forEach((seg, idx) => {
          acc += "/" + seg;
          const target = acc;
          const isLast = idx === rel.length - 1;
          const sep = document.createElement("span");
          sep.className = "folder-crumb-sep";
          sep.textContent = "/";
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "folder-crumb" + (isLast ? " is-current" : "");
          btn.textContent = seg;
          btn.title = target;
          btn.disabled = isLast && !searchMode;
          btn.onclick = () => { highlight = ""; exitSearch(); load(root, target); };
          crumbs.append(sep, btn);
        });
      }
      crumbs.scrollLeft = crumbs.scrollWidth;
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
        exitSearch();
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
      if (onPick) {
        onPick(chosen);
      } else if (field) {
        field.value = chosen;
        for (const type of ["input", "change"]) field.dispatchEvent(new Event(type, {bubbles:true}));
      }
      dialog.close();
    }

    function renderSearchResults() {
      list.replaceChildren();
      const hdr = document.createElement("div");
      hdr.className = "folder-group-hd";
      hdr.textContent = `递归查找「${searchQuery}」的结果（${searchResults.length}${searchTruncated ? "+" : ""} 条）`;
      list.append(hdr);
      for (const item of searchResults) {
        const wrap = document.createElement("div");
        wrap.className = "folder-row";
        const row = document.createElement("button");
        row.type = "button";
        row.className = "folder-item-btn is-root";
        row.title = item.path;
        const textWrap = document.createElement("span");
        textWrap.className = "folder-item-meta";
        const titleEl = document.createElement("span");
        titleEl.className = "folder-item-title";
        titleEl.textContent = item.name || item.path;
        const sub = document.createElement("span");
        sub.className = "folder-item-path";
        sub.textContent = item.path;
        textWrap.append(titleEl, sub);
        row.append(textWrap);
        row.onclick = () => {
          exitSearch();
          load(item.root || root, item.path);
        };
        const tools = document.createElement("div");
        tools.className = "folder-row-tools";
        const copyBtn = makeCopyBtn(item.path);
        const pickBtn = document.createElement("button");
        pickBtn.type = "button";
        pickBtn.className = "folder-tool-btn pick";
        pickBtn.title = "直接选定此目录";
        pickBtn.setAttribute("aria-label", "选定 " + item.path);
        pickBtn.textContent = "选定";
        pickBtn.onclick = e => {
          e.stopPropagation();
          pickPath(item.path);
        };
        tools.append(copyBtn, pickBtn);
        wrap.append(row, tools);
        list.append(wrap);
      }
      setStatus(
        !searchResults.length
          ? `未找到包含「${searchQuery}」的子目录，可换关键词或点击「返回浏览」逐级进入。`
          : `点击目录项可进入继续浏览，或点右侧「复制 / 选定」直接使用完整路径${searchTruncated ? "（结果较多，仅展示前 80 条）" : ""}。`,
        false,
      );
    }

    async function runDeepSearch() {
      const q = filter.value.trim();
      if (!q) {
        setStatus("请先在上方输入框填写要查找的目录关键词（如 Docker、avdb、media）。", true);
        filter.focus();
        return;
      }
      pending?.abort();
      pending = new AbortController();
      setBusy(true);
      setStatus(path ? `正在「${path}」下递归查找「${q}」…` : `正在各存储池中递归查找「${q}」…`, false);
      try {
        const res = await fetch("/store/host-folders/search", {
          method: "POST",
          signal: pending.signal,
          headers: {"X-Requested-With": "XMLHttpRequest"},
          body: new URLSearchParams({csrf: getCsrf(), root, path, q}),
        });
        const body = await res.json().catch(() => ({}));
        if (!res.ok || !Array.isArray(body.results)) {
          setStatus(body.message || "查找目录失败，请重试。", true);
          return;
        }
        searchMode = true;
        searchQuery = q;
        searchResults = body.results;
        searchTruncated = Boolean(body.truncated);
        clearSearchBtn.hidden = false;
        renderCrumbs();
        renderSearchResults();
        list.scrollTop = 0;
      } catch (err) {
        if (err && err.name === "AbortError") return;
        setStatus("目录查找请求异常，请稍后重试。", true);
      } finally {
        setBusy(false);
      }
    }

    function renderRootList(query) {
      const items = Array.isArray(data.items) && data.items.length
        ? data.items
        : (data.folders || []).map(p => ({path: p, title: p, badge: "", group: "storage", group_label: "宿主机入口"}));
      let lastGroup = "";
      let count = 0;
      for (const item of items) {
        const hay = `${item.title || ""} ${item.path || ""} ${item.badge || ""}`.toLowerCase();
        if (query && !hay.includes(query)) continue;
        const grp = item.group_label || "宿主机入口";
        if (grp !== lastGroup) {
          lastGroup = grp;
          const hdr = document.createElement("div");
          hdr.className = "folder-group-hd";
          hdr.textContent = grp;
          list.append(hdr);
        }
        count += 1;
        const wrap = document.createElement("div");
        wrap.className = "folder-row";
        const row = document.createElement("button");
        row.type = "button";
        row.className = "folder-item-btn is-root";
        row.title = item.path;
        const textWrap = document.createElement("span");
        textWrap.className = "folder-item-meta";
        const titleRow = document.createElement("span");
        titleRow.className = "folder-item-title-row";
        const titleEl = document.createElement("span");
        titleEl.className = "folder-item-title";
        titleEl.textContent = item.title || item.path;
        titleRow.append(titleEl);
        if (item.badge) {
          const badge = document.createElement("span");
          badge.className = "folder-item-badge";
          badge.textContent = item.badge;
          titleRow.append(badge);
        }
        textWrap.append(titleRow);
        if (item.title && item.title !== item.path) {
          const sub = document.createElement("span");
          sub.className = "folder-item-path";
          sub.textContent = item.path;
          textWrap.append(sub);
        }
        row.append(textWrap);
        row.onclick = () => load(item.path, item.path);

        const tools = document.createElement("div");
        tools.className = "folder-row-tools";
        const copyBtn = makeCopyBtn(item.path);
        const pickBtn = document.createElement("button");
        pickBtn.type = "button";
        pickBtn.className = "folder-tool-btn pick";
        pickBtn.title = "直接选定此挂载目录";
        pickBtn.setAttribute("aria-label", "选定 " + item.path);
        pickBtn.textContent = "选定";
        pickBtn.onclick = e => {
          e.stopPropagation();
          pickPath(item.path);
        };
        tools.append(copyBtn, pickBtn);
        wrap.append(row, tools);
        list.append(wrap);
      }
      return count;
    }

    function render(customNotice = "") {
      if (searchMode) {
        renderSearchResults();
        return;
      }
      list.replaceChildren();
      const query = filter.value.trim().toLowerCase();
      let highlightRow = null;
      if (!root) {
        const count = renderRootList(query);
        if (customNotice) { setStatus(customNotice, false); return; }
        setStatus(
          !count ? "没有匹配的存储入口，可按回车或点「🔍 查找目录」跨存储池递归查找子目录"
            : "点击存储池进入逐级浏览，点右侧「复制 / 选定」快速使用，或输入关键词点「🔍 查找目录」",
          false,
        );
        return;
      }
      for (const name of data.folders) {
        if (query && !name.toLowerCase().includes(query)) continue;
        const fullItemPath = path + "/" + name;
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
            else if (e.key === "Escape") { renaming = ""; render(); }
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
        openBtn.title = fullItemPath;
        const label = document.createElement("span");
        label.className = "folder-item-title";
        label.textContent = name;
        openBtn.append(label);
        openBtn.onclick = () => {
          highlight = "";
          load(root, fullItemPath);
        };
        const tools = document.createElement("div");
        tools.className = "folder-row-tools";
        const copyBtn = makeCopyBtn(fullItemPath);
        const pickBtn = document.createElement("button");
        pickBtn.type = "button";
        pickBtn.className = "folder-tool-btn pick";
        pickBtn.title = "直接选定此目录";
        pickBtn.setAttribute("aria-label", "选定 " + name);
        pickBtn.textContent = "选定";
        pickBtn.onclick = e => {
          e.stopPropagation();
          if (busy) return;
          pickPath(fullItemPath);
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
        tools.append(copyBtn, pickBtn, renBtn, delBtn);
        wrap.append(openBtn, tools);
        list.append(wrap);
        if (highlight && name === highlight) highlightRow = wrap;
      }
      if (highlightRow) highlightRow.scrollIntoView({block: "nearest"});
      if (customNotice) {
        setStatus(customNotice, false);
        return;
      }
      setStatus(data.truncated ? "仅列出前 2000 个目录，可使用「🔍 查找目录」定位"
        : !list.childElementCount ? (query ? "当前层级无匹配项，可按回车或点「🔍 查找目录」递归查找子目录" : "没有可见的子目录，可直接点「复制路径」「选择当前目录」或「+ 新建目录」")
        : "点击进入子目录，点「复制 / 选定」快速使用，或按回车递归查找深层目录", false);
    }

    async function fetchFolder(base, target) {
      pending?.abort();
      pending = new AbortController();
      const res = await fetch("/store/host-folders", {method:"POST", signal:pending.signal,
        headers:{"X-Requested-With":"XMLHttpRequest"},
        body:new URLSearchParams({csrf: getCsrf(), root: base, path: target})});
      const body = await res.json().catch(() => ({}));
      if (!res.ok || !Array.isArray(body.folders)) throw Error(body.message || "读取失败");
      return body;
    }

    async function load(base, target, {silentFallback = false} = {}) {
      root = base;
      path = target;
      renaming = "";
      exitSearch();
      closeMkdir();
      renderCrumbs();
      newBtn.hidden = !path;
      filter.value = "";
      list.replaceChildren();
      setStatus("读取目录中…", false);
      up.disabled = use.disabled = filter.disabled = deepSearchBtn.disabled = newBtn.disabled = true;
      try {
        data = await fetchFolder(base, target);
        if (!base && Array.isArray(data.items)) {
          rootMeta = new Map(data.items.map(it => [it.path, it]));
        }
        render();
        list.scrollTop = 0;
        filter.disabled = false;
        deepSearchBtn.disabled = false;
        use.disabled = !path;
        newBtn.disabled = !path;
        return true;
      } catch (err) {
        if (err && err.name === "AbortError") return false;
        if (silentFallback) return false;
        setStatus(
          path
            ? "无法列出此目录的子文件夹（可能是 FUSE/网盘挂载或权限限制），仍可直接点「复制路径」或「选择当前目录」使用此路径。"
            : "无法读取此位置，请返回选择其他路径，或取消后手动填写。",
          true,
        );
        filter.disabled = false;
        deepSearchBtn.disabled = false;
        use.disabled = !path;
        return false;
      } finally {
        up.disabled = !path;
      }
    }

    async function openInitial() {
      const ok = await load("", "");
      if (!ok) return;
      const existing = String(options.initialPath ?? field?.value ?? "").trim().replace(/\/+$/, "");
      if (!existing.startsWith("/") || existing === "/") return;
      const rootsList = [...(data.folders || [])].sort((a, b) => b.length - a.length);
      const matchedRoot = rootsList.find(r => existing === r || existing.startsWith(r + "/"));
      if (!matchedRoot) return;
      const okExact = await load(matchedRoot, existing, {silentFallback: true});
      if (okExact) return;
      const parentDir = existing.slice(0, existing.lastIndexOf("/"));
      if (parentDir && (parentDir === matchedRoot || parentDir.startsWith(matchedRoot + "/"))) {
        const okParent = await load(matchedRoot, parentDir, {silentFallback: true});
        if (okParent) return;
      }
      await load("", "");
    }

    copyCurBtn.onclick = async () => {
      if (!path) return;
      const ok = await copyPathInside(dialog, path);
      const orig = copyCurBtn.textContent;
      copyCurBtn.textContent = ok ? "已复制 ✓" : "复制失败";
      setStatus(ok ? `已复制当前路径：${path}` : "复制失败，请手动选中上方路径复制", !ok);
      setTimeout(() => { copyCurBtn.textContent = orig; }, 1500);
    };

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
      else if (e.key === "Escape") { closeMkdir(); }
    };

    deepSearchBtn.onclick = runDeepSearch;
    clearSearchBtn.onclick = () => {
      exitSearch();
      filter.value = "";
      renderCrumbs();
      render();
      up.disabled = !path;
    };
    filter.oninput = () => {
      if (searchMode) {
        if (!filter.value.trim()) {
          exitSearch();
          renderCrumbs();
          render();
        }
        return;
      }
      render();
    };
    filter.onkeydown = e => {
      if (e.key === "Enter") {
        e.preventDefault();
        runDeepSearch();
      }
    };

    up.onclick = () => {
      highlight = "";
      if (searchMode) {
        exitSearch();
        filter.value = "";
        renderCrumbs();
        render();
        up.disabled = !path;
        return;
      }
      path === root ? load("", "") : load(root, path.slice(0, path.lastIndexOf("/")));
    };
    cancel.onclick = () => dialog.close();
    use.onclick = () => pickPath(path);
    dialog.onclose = () => { pending?.abort(); dialog.remove(); opener?.focus?.(); };
    document.body.append(dialog);
    dialog.showModal();
    openInitial();
  }

  window.dmOpenHostFolderPicker = openHostFolderPicker;

  document.addEventListener("click", event => {
    const opener = event.target.closest("button[data-folder]");
    if (!opener) return;
    const field = opener.closest(".mount-field")?.querySelector("input");
    openHostFolderPicker({
      opener,
      field,
      title: "选择宿主机目录 → " + opener.dataset.folder,
      initialPath: field?.value || "",
    });
  });
})();
