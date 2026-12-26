(() => {
  "use strict";
  const el = id => document.getElementById("jl-" + id);
  const sources = Object.fromEntries([...el("source").options].map(o => [o.value, o.textContent]));
  const levels = {error:"错误", warn:"提醒", ok:"正常"};
  const params = new URLSearchParams(location.search);
  for (const key of ["source", "level"]) {
    if ([...el(key).options].some(o => o.value === params.get(key))) el(key).value = params.get(key);
  }
  const pageSize = 30;
  let all = [], filtered = [], page = 0, warning = "";
  const format = stamp => new Date(stamp * 1000).toLocaleString("sv-SE");

  async function copy(text) {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
      else {
        const box = document.createElement("textarea");
        box.value = text;
        document.body.append(box);
        try {
          box.select();
          if (!document.execCommand("copy")) throw Error();
        } finally { box.remove(); }
      }
      el("notice").textContent = "已复制脱敏详情";
    } catch { el("notice").textContent = "复制失败，请选中详情手动复制"; }
  }

  function make(tag, text, className = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = className;
    return node;
  }
  function render() {
    const list = el("entries");
    list.replaceChildren();
    const total = filtered.length, offset = page * pageSize;
    for (const r of filtered.slice(offset, offset + pageSize)) {
      const row = make("div", "", "jl-row");
      const detail = make("div", "");
      detail.append(make("b", r.title), make("small", r.detail));
      const btn = make("button", "复制");
      btn.onclick = () => copy([format(r.stamp), sources[r.source], levels[r.level], r.title, r.detail].join(" · "));
      row.append(make("time", format(r.stamp)), make("span", sources[r.source]),
        make("span", levels[r.level], "jl-badge jl-" + r.level), detail, btn);
      list.append(row);
    }
    if (!total) list.append(make("div", all.length ? "当前条件下没有记录" : "暂无运行记录", "jl-empty"));
    el("prev").disabled = page === 0;
    el("next").disabled = offset + pageSize >= total;
    el("export").disabled = !total;
    el("summary").textContent = "共 " + total + " 条 · 错误 " + filtered.filter(r => r.level === "error").length +
      " · 提醒 " + filtered.filter(r => r.level === "warn").length;
    el("count").textContent = total ? "第 " + (page + 1) + " / " + Math.ceil(total / pageSize) + " 页" : "";
    el("notice").textContent = warning;
  }
  function filter() {
    const source = el("source").value, level = el("level").value;
    const query = el("search").value.trim().toLowerCase();
    const since = el("time").value ? Date.now() / 1000 - Number(el("time").value) * 86400 : 0;
    filtered = all.filter(r => (!source || r.source === source) && (!level || r.level === level) &&
      r.stamp >= since && (r.title + " " + r.detail).toLowerCase().includes(query));
    page = 0;
    render();
  }
  async function request(path, options) {
    const response = await fetch("/runtime-logs/" + path, options);
    const data = await response.json().catch(() => null);
    if (!data || !response.ok) throw Error(data?.message || "请求失败，请检查登录状态和管理员权限");
    return data;
  }
  async function load(note = "") {
    el("refresh").disabled = true;
    el("notice").textContent = "正在刷新…";
    try {
      const data = await request("entries");
      all = data.rows;
      warning = data.unavailable.length ? data.unavailable.join("、") + "暂不可用" : note;
      filter();
    } catch (e) {
      warning = e.message;
      all = [];
      filter();
    } finally { el("refresh").disabled = false; }
  }
  for (const key of ["source", "level", "time", "search"]) el(key).oninput = filter;
  el("refresh").onclick = () => load();
  el("prev").onclick = () => { page--; render(); };
  el("next").onclick = () => { page++; render(); };
  el("export").onclick = () => {
    const blob = new Blob([JSON.stringify(filtered, null, 2)], {type:"application/json"});
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "lydeck-logs-" + Date.now() + ".json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  };
  el("clean").onclick = () => el("dialog").showModal();
  el("cancel").onclick = () => el("dialog").close();
  el("confirm").onclick = async () => {
    el("dialog").close();
    el("clean").disabled = true;
    try {
      const body = new URLSearchParams({csrf:document.body.dataset.csrf, days:el("days").value, confirm:"cleanup"});
      const data = await request("cleanup", {method:"POST", body});
      await load(data.message);
    } catch (e) { el("notice").textContent = e.message; }
    finally { el("clean").disabled = false; }
  };
  load();
})();
