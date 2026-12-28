(() => {
  const id = key => document.getElementById("store-" + key);
  let items = [], timer, revision = 0;
  const advice = {
    "特权与设备":"请在 Compose 中检查设备路径与最小权限。",
    "网络模式":"检查 Host 网络和宿主机端口冲突。",
    "变量与健康检查":"核对环境文件、必填项和健康检查命令。",
    "目录与卷":"检查挂载目标、重复路径及卷驱动。",
    "端口映射":"检查端口协议、范围及 TCP 入口。",
    "镜像与版本":"核对镜像标签或选择预构建版本。"
  };
  function display() {
    const filter = id("reason").value;
    const list = id("findings");
    list.replaceChildren();
    const visible = items.filter(x => !filter || filter === x.category);
    id("repair").disabled = id("report").dataset.busy === "1" || !visible.some(x => x.status !== "ok");
    for (const x of visible) {
      const row = document.createElement("section");
      row.textContent = x.name + " · " + x.source + " · " + x.category;
      if (x.reason) {
        const detail = document.createElement("small");
        detail.textContent = (x.status === "ok" ? "已切换至兼容模板，先前尝试记录：" : "") +
          x.reason + (advice[x.category] ? "\n" + advice[x.category] : "");
        row.append(detail);
      }
      list.append(row);
    }
  }
  async function request(url, options) {
    const response = await fetch(url, {cache:"no-store", headers:{"X-Requested-With":"XMLHttpRequest"}, ...options});
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) throw Error(data?.message || "请求失败，请刷新登录状态后重试");
    return data;
  }
  async function load(batch="", follow=false) {
    clearTimeout(timer);
    const seq = ++revision;
    const modal = id("report"), note = id("history-note");
    id("repair").disabled = true;
    modal.dataset.busy = "1";
    try {
      const data = await request("/store/precheck/history?batch=" + encodeURIComponent(batch));
      if (revision !== seq || !modal.open) return;
      const b = data.batches.find(x => x.id === data.selected);
      const old = id("reason").value;
      id("batch").replaceChildren(...data.batches.map(x => new Option(
        new Date(x.started*1000).toLocaleString() + (x.automatic ? " · 自动" : " · 手动") + " · " + x.total + " 项", x.id)));
      id("metrics").replaceChildren();
      id("reason").replaceChildren();
      id("findings").replaceChildren();
      items = data.items;
      if (!b) {
        note.textContent = "暂无该批次记录。升级后可重新检查当前目录，生成首份报告。";
        if (!batch) {
          id("repair").textContent = "预检当前目录";
          id("repair").disabled = false;
        }
        return;
      }
      id("repair").textContent = "智能适配并重检";
      id("batch").value = b.id;
      note.textContent = (b.error || (b.running ? "预检中" : "已完成")) + " · " + items.length + "/" + b.total + " · 保留最近 30 批";
      for (const [label,value] of [["普通安装",b.compatible],["高级安装",b.advanced],["原生 Compose",b.native],["需处理",b.incompatible],["跳过",b.skipped],
          ["普通安装占比",items.length ? (100*b.compatible/items.length).toFixed(1)+"%" : "—"]]) {
        const box = document.createElement("div"), num = document.createElement("strong");
        num.textContent = value;
        box.append(label,num);
        id("metrics").append(box);
      }
      const counts = new Map();
      for (const x of items) counts.set(x.category, (counts.get(x.category)||0)+1);
      id("reason").add(new Option("全部结果",""));
      for (const [key,n] of counts) id("reason").add(new Option(key+" ("+n+")",key));
      if (batch && counts.has(old)) id("reason").value = old;
      modal.dataset.busy = data.batches.some(x => x.running) ? "1" : "0";
      display();
      if (b.running || (follow && modal.dataset.busy === "1")) timer = setTimeout(() => load(b.id,true),2500);
    } catch (e) { if (revision === seq) note.textContent = e.message; }
  }
  document.addEventListener("change", e => {
    if (e.target.id === "store-batch") load(e.target.value);
    if (e.target.id === "store-reason") display();
  });
  document.addEventListener("click", async e => {
    const key = e.target.closest("button")?.id;
    if (key === "store-report-open") { id("report").showModal(); load(); }
    if (key === "store-history-refresh") load();
    if (key !== "store-repair") return;
    id("repair").disabled = true;
    id("report").dataset.busy = "1";
    try {
      const body = new URLSearchParams({csrf:document.querySelector("[name=csrf]").value,
        batch:id("batch").value, category:id("reason").value, recheck:"1"});
      if (!id("batch").value) body.delete("batch");
      const data = await request("/store/precheck", {method:"POST",body});
      id("history-note").textContent = data.message;
      if (data.running) timer = setTimeout(() => load("",true),1000);
      else { id("report").dataset.busy = "0"; display(); }
    } catch(e) { id("history-note").textContent = e.message; id("report").dataset.busy = "0"; display(); }
  });
})();
