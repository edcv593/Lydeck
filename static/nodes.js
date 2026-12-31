(() => {
  const csrf = document.body.dataset.csrf || "";
  const notice = document.getElementById("node-notice");
  const show = (msg) => { notice.textContent = msg; };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
  const postForm = async (url, data) => {
    const body = new URLSearchParams({...data, csrf});
    const res = await fetch(url, {method: "POST", body});
    return {ok: res.ok, data: await res.json().catch(() => ({}))};
  };

  // Auto-fill current origin into Agent install command & templates
  const cmdBox = document.getElementById("agent-cmd-box");
  let activeCmdMode = "oneline";
  let currentTokenForCmd = "";
  let currentDeployKit = null;
  let lastCreatedNodeId = "";
  const buildAgentCmd = (origin, tok, mode, kit) => {
    if (kit && mode === "oneline" && kit.one_line_cmd) return kit.one_line_cmd;
    if (kit && mode === "offline" && kit.offline_systemd_cmd) return kit.offline_systemd_cmd;
    if (kit && mode === "docker" && kit.docker_cmd) return kit.docker_cmd;
    if (kit && mode === "selfsigned" && kit.self_signed_cmd) return kit.self_signed_cmd;
    if (mode === "oneline") {
      return `# 只需输入「节点名称」（Agent 接入地址可留空）并点击「🚀 生成一键安装命令」\n# 在目标主机执行生成的 curl | sudo bash 后，Agent 会自动启动并把主机 IP 回传给面板直接上线！\n# 若外层 Caddy/Nginx 开启了 Basic Auth 导致 curl 报 401，请切换「⚡ 离线一键 (systemd · 防 401)」`;
    }
    if (mode === "offline") {
      return `# 100% 离线自包含一键安装命令（不从面板下载脚本，彻底绕过 Caddy Basic Auth / Cloudflare Access 401）\n# 先点击上方「🚀 生成一键安装命令」即可生成可直接复制执行的命令`;
    }
    if (mode === "docker") {
      return `# 创建节点后将自动生成包含完整 Agent 脚本的离线 Docker 启动命令（支持极空间/飞牛/群晖/Linux）\n# 示例：先创建节点，再直接复制生成的命令到目标主机运行即可`;
    }
    if (mode === "selfsigned") {
      return `# 内置自签 HTTPS 直连（免安装 Caddy/Nginx，需勾选「信任自签 HTTPS 证书」）\nDM_AGENT_TOKEN="${tok}" DM_AGENT_BIND="0.0.0.0" DM_AGENT_PORT="18443" DM_AGENT_SELF_SIGNED=1 python3 dm_agent.py`;
    }
    if (mode === "caddy") {
      return `# Caddyfile（自动签发 HTTPS 证书反代至本机 Agent 18443）
agent.example.com {
  reverse_proxy 127.0.0.1:18443
}`;
    }
    if (mode === "nginx") {
      return `# Nginx HTTPS 反代片段
server {
  listen 443 ssl http2;
  server_name agent.example.com;
  ssl_certificate /etc/letsencrypt/live/agent.example.com/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/agent.example.com/privkey.pem;
  location / {
    proxy_pass http://127.0.0.1:18443;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
  }
}`;
    }
    return `# 下载轻量 Agent v1.4 并启动\nDM_AGENT_TOKEN="${tok}" DM_AGENT_BIND="0.0.0.0" DM_AGENT_PORT="18443" DM_AGENT_SELF_SIGNED=1 python3 dm_agent.py`;
  };
  const updateCmd = (tokenVal, mode, kit) => {
    if (tokenVal !== undefined) currentTokenForCmd = tokenVal;
    if (mode) activeCmdMode = mode;
    if (kit !== undefined) currentDeployKit = kit;
    const origin = location.origin || "<面板地址>";
    const tok = currentTokenForCmd || "<节点专属 Token>";
    cmdBox.textContent = buildAgentCmd(origin, tok, activeCmdMode, currentDeployKit);
  };
  document.querySelectorAll(".cmd-mode-btn").forEach(btn => btn.addEventListener("click", () => {
    document.querySelectorAll(".cmd-mode-btn").forEach(b => b.setAttribute("aria-pressed", String(b === btn)));
    updateCmd(undefined, btn.dataset.cmdMode);
  }));
  updateCmd("", "oneline", null);

  const copyText = async (txt, btn, label) => {
    try {
      await navigator.clipboard.writeText(txt);
      const old = btn.textContent;
      btn.textContent = label || "已复制 ✓";
      setTimeout(() => { btn.textContent = old; }, 1600);
    } catch { show("浏览器禁止自动复制，请手动选择复制"); }
  };

  document.getElementById("copy-cmd-btn").addEventListener("click", (e) => copyText(cmdBox.textContent, e.currentTarget, "已复制命令 ✓"));

  const addBody = document.getElementById("add-node-body");
  const collapseBtn = document.getElementById("collapse-add-node-btn");
  const setAddOpen = (open) => {
    addBody.hidden = !open;
    collapseBtn.setAttribute("aria-expanded", String(open));
    collapseBtn.textContent = open ? "收起配置 ▴" : "展开接入配置 ▾";
  };
  collapseBtn.addEventListener("click", () => setAddOpen(addBody.hidden));
  document.getElementById("toggle-add-node-btn").addEventListener("click", () => {
    setAddOpen(true);
    document.getElementById("add-node-section").scrollIntoView({behavior: "smooth", block: "nearest"});
  });

  // Filter & search nodes
  let activeFilter = "all";
  const rows = [...document.querySelectorAll("#node-table tbody tr")];
  const searchInput = document.getElementById("nd-search");
  const applyFilter = () => {
    const q = (searchInput.value || "").trim().toLowerCase();
    rows.forEach(tr => {
      const st = tr.dataset.status || "";
      const matchSt = activeFilter === "all" || (activeFilter === "online" ? st === "online" : st !== "online");
      const matchQ = !q || (tr.dataset.hay || "").includes(q);
      tr.hidden = !(matchSt && matchQ);
    });
  };
  document.querySelectorAll(".nd-chip:not(.nc-chip)").forEach(chip => chip.addEventListener("click", () => {
    activeFilter = chip.dataset.filter;
    document.querySelectorAll(".nd-chip:not(.nc-chip)").forEach(c => c.setAttribute("aria-pressed", String(c === chip)));
    applyFilter();
  }));
  searchInput.addEventListener("input", applyFilter);

  // Node Container & Image Console
  let consoleNodeId = document.body.dataset.activeNode || "local";
  let consoleContainers = [];
  let ncStateFilter = "all";
  const ncTbody = document.getElementById("nc-tbody");
  const ncLabel = document.getElementById("nc-node-label");
  const ncSummary = document.getElementById("nc-summary-text");
  const ncSearch = document.getElementById("nc-search");

  const highlightSelectedRow = (nid) => {
    rows.forEach(tr => tr.classList.toggle("is-selected", tr.dataset.nodeId === nid));
  };

  const renderNodeContainers = () => {
    const q = (ncSearch.value || "").trim().toLowerCase();
    const list = consoleContainers.filter(c => {
      const running = c.state === "running";
      const matchState = ncStateFilter === "all" || (ncStateFilter === "running" ? running : !running);
      const hay = `${c.display_name || ""} ${c.alias || ""} ${c.note || ""} ${c.name} ${c.image} ${c.ports} ${c.project} ${c.id}`.toLowerCase();
      return matchState && (!q || hay.includes(q));
    });
    if (!list.length) {
      ncTbody.innerHTML = `<tr><td colspan="5" class="nc-empty">${consoleContainers.length ? "无匹配的容器" : "该节点暂无容器"}</td></tr>`;
      return;
    }
    ncTbody.innerHTML = list.map(c => {
      const running = c.state === "running";
      const pillCls = running ? "pill-ok" : "pill-warn";
      const projTag = c.project ? `<span class="nd-tag">${esc(c.project)}</span>` : "";
      const inspectBtns = `<button type="button" class="small-btn nc-logs" data-cid="${esc(c.id)}" data-name="${esc(c.alias || c.name)}">日志</button><button type="button" class="small-btn nc-inspect" data-cid="${esc(c.id)}" data-name="${esc(c.alias || c.name)}">配置</button>`;
      const metaBtn = `<button type="button" class="small-btn nc-meta" data-name="${esc(c.name)}" data-alias="${esc(c.alias || "")}" data-note="${esc(c.note || "")}">备注</button>`;
      const actionBtns = running
        ? `${inspectBtns}${metaBtn}<button type="button" class="small-btn nc-act" data-cid="${esc(c.id)}" data-act="restart">重启</button>
           <button type="button" class="small-btn nc-act" data-cid="${esc(c.id)}" data-act="stop">停止</button>`
        : `${inspectBtns}${metaBtn}<button type="button" class="small-btn nc-act" data-cid="${esc(c.id)}" data-act="start">启动</button>`;
      const portHtml = (c.ports || "").split(",").map(s => s.trim()).filter(Boolean).map(p => `<span class="nc-port-pill">${esc(p)}</span>`).join("") || "-";
      const rbBadge = c.is_rollback ? `<span class="pill pill-warn" title="原快照标签: ${esc(c.raw_image || "")}">回滚镜像</span>` : "";
      const imgTitle = c.raw_image && c.raw_image !== c.image ? `${c.image} (快照: ${c.raw_image})` : (c.image || "-");
      return `<tr>
        <td>
          <div class="nd-name"><b data-instance="${esc(c.name)}" data-owner="${esc(c.project || "")}" data-caption="${esc(c.alias || "")}">${esc(c.alias || c.name)}</b>${projTag}${c.note ? `<span class="nd-tag" style="color:#0f766e">${esc(c.note)}</span>` : ""}</div>
          <div class="nc-sub">${c.alias ? esc(c.name) + " · " : ""}${esc(c.id)}</div>
        </td>
        <td><div class="nc-img-cell"><code class="nc-img-code" title="${esc(imgTitle)}">${esc(c.image || "-")}</code>${rbBadge}</div></td>
        <td><span class="pill ${pillCls}">${esc(c.state)}</span></td>
        <td><div class="nc-ports">${portHtml}</div></td>
        <td><div class="nd-actions">${actionBtns}</div></td>
      </tr>`;
    }).join("");
  };

  const loadNodeContainers = async (nid) => {
    consoleNodeId = nid || "local";
    highlightSelectedRow(consoleNodeId);
    ncSummary.textContent = "正在加载容器列表…";
    ncTbody.innerHTML = '<tr><td colspan="5" class="nc-empty">正在读取节点容器…</td></tr>';
    try {
      const res = await fetch(`/nodes/api/${encodeURIComponent(consoleNodeId)}/containers`);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        consoleContainers = [];
        ncLabel.textContent = consoleNodeId;
        ncSummary.textContent = data.message || "读取失败";
        ncTbody.innerHTML = `<tr><td colspan="5" class="nc-empty">${esc(data.message || "无法获取该节点容器列表")}</td></tr>`;
        return;
      }
      consoleContainers = data.containers || [];
      const running = consoleContainers.filter(c => c.state === "running").length;
      ncLabel.textContent = data.node_name || consoleNodeId;
      ncSummary.textContent = `运行 ${running} / 共 ${consoleContainers.length} 个容器`;
      renderNodeContainers();
    } catch {
      consoleContainers = [];
      ncSummary.textContent = "请求异常";
      ncTbody.innerHTML = '<tr><td colspan="5" class="nc-empty">网络异常，无法加载节点容器</td></tr>';
    }
  };

  document.querySelectorAll(".nc-chip").forEach(chip => chip.addEventListener("click", () => {
    ncStateFilter = chip.dataset.state;
    document.querySelectorAll(".nc-chip").forEach(c => c.setAttribute("aria-pressed", String(c === chip)));
    renderNodeContainers();
  }));
  ncSearch.addEventListener("input", renderNodeContainers);
  document.getElementById("nc-refresh-btn").addEventListener("click", () => loadNodeContainers(consoleNodeId));

  const ncMetaModal = document.getElementById("nc-meta-modal");
  const ncMetaForm = document.getElementById("nc-meta-form");
  const ncMetaOrig = document.getElementById("nc-meta-orig");
  const ncMetaStatus = document.getElementById("nc-meta-status");
  let ncMetaTarget = "";
  const openNcMetaModal = (cname, alias, note) => {
    ncMetaTarget = cname;
    ncMetaOrig.textContent = cname;
    ncMetaForm.elements.alias.value = alias || "";
    ncMetaForm.elements.note.value = note || "";
    ncMetaStatus.textContent = "";
    ncMetaModal.showModal();
    ncMetaForm.elements.alias.focus();
  };
  document.getElementById("nc-meta-cancel").addEventListener("click", () => ncMetaModal.close());
  document.getElementById("nc-meta-clear").addEventListener("click", () => {
    ncMetaForm.elements.alias.value = "";
    ncMetaForm.elements.note.value = "";
  });
  ncMetaForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!ncMetaTarget) return;
    ncMetaStatus.textContent = "";
    const {ok, data} = await postForm("/docker/containers/meta", {
      name: ncMetaTarget,
      alias: ncMetaForm.elements.alias.value.trim(),
      note: ncMetaForm.elements.note.value.trim(),
    });
    if (!ok) {
      ncMetaStatus.textContent = data.message || "保存失败";
      return;
    }
    ncMetaModal.close();
    show(data.message || "容器别名与备注已保存");
    loadNodeContainers(consoleNodeId);
  });

  const ncInspectModal = document.getElementById("nc-inspect-modal");
  const ncInspectTitle = document.getElementById("nc-inspect-title");
  const ncLogsPre = document.getElementById("nc-logs-pre");
  const ncInspectBody = document.getElementById("nc-inspect-body");
  const ncLogsCtrl = document.getElementById("nc-logs-ctrl");
  const ncLogsTail = document.getElementById("nc-logs-tail");
  let activeInspectCid = "";
  let activeInspectTab = "logs";

  const setInspectTab = (tab) => {
    activeInspectTab = tab;
    document.querySelectorAll(".nc-tab-btn").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.tab === tab)));
    ncLogsPre.hidden = tab !== "logs";
    ncLogsCtrl.style.display = tab === "logs" ? "flex" : "none";
    ncInspectBody.hidden = tab !== "inspect";
  };

  const loadInspectLogs = async () => {
    if (!activeInspectCid) return;
    ncLogsPre.textContent = "正在拉取容器日志…";
    try {
      const tail = ncLogsTail.value || "100";
      const res = await fetch(`/nodes/api/${encodeURIComponent(consoleNodeId)}/containers/${encodeURIComponent(activeInspectCid)}/logs?tail=${encodeURIComponent(tail)}`);
      const data = await res.json().catch(() => ({}));
      ncLogsPre.textContent = res.ok ? (data.lines || "(暂无日志输出)") : (data.message || "获取日志失败");
      ncLogsPre.scrollTop = ncLogsPre.scrollHeight;
    } catch {
      ncLogsPre.textContent = "网络异常，无法读取日志";
    }
  };

  const loadInspectConfig = async () => {
    if (!activeInspectCid) return;
    ncInspectBody.innerHTML = '<div style="color:var(--muted,#64748b)">正在读取脱敏配置…</div>';
    try {
      const res = await fetch(`/nodes/api/${encodeURIComponent(consoleNodeId)}/containers/${encodeURIComponent(activeInspectCid)}/inspect`);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        ncInspectBody.innerHTML = `<div style="color:#b91c1c">${esc(data.message || "读取失败")}</div>`;
        return;
      }
      const ins = data.inspect || {};
      const mounts = (ins.mounts || []).map(m => `<li><code>${esc(m.source || "-")}</code> → <code>${esc(m.destination || "-")}</code> (${m.rw ? "rw" : "ro"})</li>`).join("") || "<li>无挂载卷</li>";
      const envKeys = (ins.env_keys || []).map(k => `<span class="nd-tag">${esc(k)}</span>`).join(" ") || '<span style="color:var(--muted,#64748b)">无</span>';
      const ports = (ins.ports || []).map(x => `<span class="nc-port-pill">${esc(x)}</span>`).join(" ") || "-";
      const nets = (ins.networks || []).map(x => `<span class="nd-tag">${esc(x)}</span>`).join(" ") || "-";
      ncInspectBody.innerHTML = `
        <div><b>镜像</b>：<code>${esc(ins.image || "-")}</code> · <b>状态</b>：<code>${esc(ins.state || "-")}</code> · <b>重启策略</b>：<code>${esc(ins.restart_policy || "no")}</code></div>
        <div><b>启动时间</b>：<code>${esc(ins.started_at || "-")}</code></div>
        <div><b>端口映射</b>：${ports}</div>
        <div><b>网络</b>：${nets}</div>
        <div><b>环境变量键名（值已脱敏）</b>：<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:4px">${envKeys}</div></div>
        <div><b>挂载卷</b>：<ul style="margin:4px 0 0 18px;padding:0">${mounts}</ul></div>
      `;
    } catch {
      ncInspectBody.innerHTML = '<div style="color:#b91c1c">网络异常，无法读取配置</div>';
    }
  };

  const openInspectModal = (cid, name, tab) => {
    activeInspectCid = cid;
    ncInspectTitle.textContent = `${name || cid} (${cid})`;
    setInspectTab(tab);
    if (!ncInspectModal.open) ncInspectModal.showModal();
    if (tab === "logs") loadInspectLogs();
    else loadInspectConfig();
  };

  document.getElementById("nc-inspect-close").addEventListener("click", () => ncInspectModal.close());
  document.getElementById("nc-logs-refresh").addEventListener("click", loadInspectLogs);
  ncLogsTail.addEventListener("change", loadInspectLogs);
  document.querySelectorAll(".nc-tab-btn").forEach(btn => btn.addEventListener("click", () => {
    const tab = btn.dataset.tab;
    setInspectTab(tab);
    if (tab === "logs") loadInspectLogs();
    else loadInspectConfig();
  }));

  ncTbody.addEventListener("click", async (e) => {
    const logBtn = e.target.closest(".nc-logs");
    if (logBtn) {
      openInspectModal(logBtn.dataset.cid, logBtn.dataset.name, "logs");
      return;
    }
    const insBtn = e.target.closest(".nc-inspect");
    if (insBtn) {
      openInspectModal(insBtn.dataset.cid, insBtn.dataset.name, "inspect");
      return;
    }
    const metaBtn = e.target.closest(".nc-meta");
    if (metaBtn) {
      openNcMetaModal(metaBtn.dataset.name, metaBtn.dataset.alias || "", metaBtn.dataset.note || "");
      return;
    }
    const btn = e.target.closest(".nc-act");
    if (!btn) return;
    const cid = btn.dataset.cid;
    const act = btn.dataset.act;
    btn.disabled = true;
    show(`正在对节点 ${consoleNodeId} 的容器 ${cid} 执行 ${act}…`);
    const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(consoleNodeId)}/containers/${encodeURIComponent(cid)}/${encodeURIComponent(act)}`, {});
    show(data.message || (ok ? "操作完成" : "操作失败"));
    btn.disabled = false;
    if (ok) loadNodeContainers(consoleNodeId);
  });

  document.getElementById("nc-pull-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = document.getElementById("nc-pull-input");
    const btn = document.getElementById("nc-pull-btn");
    const image = (input.value || "").trim();
    if (!image) return;
    btn.disabled = true;
    show(`正在在节点 ${consoleNodeId} 拉取镜像 ${image}…`);
    const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(consoleNodeId)}/images/pull`, {image});
    show(data.message || (ok ? "拉取成功" : "拉取失败"));
    btn.disabled = false;
    if (ok) input.value = "";
  });

  document.querySelectorAll(".inspect-node").forEach(btn => btn.addEventListener("click", () => {
    loadNodeContainers(btn.dataset.id);
    document.getElementById("node-console").scrollIntoView({behavior: "smooth", block: "nearest"});
  }));

  loadNodeContainers(consoleNodeId);

  // Batch probe all nodes
  document.getElementById("probe-all-btn").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const ids = [...document.querySelectorAll(".probe-node")].map(b => b.dataset.id);
    if (!ids.length) return;
    btn.disabled = true;
    show(`正在批量探测 ${ids.length} 个节点…`);
    let okCount = 0;
    for (const id of ids) {
      try {
        const {ok} = await postForm(`/nodes/api/${id}/probe`, {});
        if (ok) okCount++;
      } catch {}
    }
    show(`批量探测完成：${okCount}/${ids.length} 个节点响应正常，正在刷新…`);
    setTimeout(() => location.reload(), 600);
  });

  // AI Cluster Inspection
  document.getElementById("nd-ai-btn").addEventListener("click", () => {
    let nodes = [];
    try { nodes = JSON.parse(document.getElementById("node-table").dataset.fleet || "[]"); } catch {}
    const lines = nodes.map(n => {
      const s = n.summary || {};
      return `- ${n.name} (${n.endpoint}) | 状态: ${n.status} | 容器: ${s.containers_running || 0}/${s.containers_total || 0} | CPU: ${s.cpu_percent || 0}% | 内存: ${s.memory_percent || 0}%`;
    });
    const prompt = [
      "请对以下多主机 Docker 集群节点状态做一次健康巡检，指出异常节点、资源瓶颈与容量均衡建议：",
      "",
      ...(lines.length ? lines : ["- 当前仅本机节点在线"])
    ].join("\n");
    try { sessionStorage.setItem("dm-ai-prefill", prompt); } catch {}
    location.href = "/ai";
  });

  // Pre-save endpoint connectivity test
  const nodeForm = document.getElementById("node-form");
  const testEpBtn = document.getElementById("test-endpoint-btn");
  const testEpMsg = document.getElementById("test-endpoint-msg");
  if (testEpBtn) {
    testEpBtn.addEventListener("click", async () => {
      const fd = new FormData(nodeForm);
      const payload = {
        endpoint: fd.get("endpoint") || "",
        token: fd.get("token") || "",
        insecure_tls: nodeForm.elements.insecure_tls?.checked ? "1" : "0",
        allow_http: nodeForm.elements.allow_http?.checked ? "1" : "0",
      };
      testEpBtn.disabled = true;
      testEpMsg.textContent = "正在探测连通性…";
      try {
        const {ok, data} = await postForm("/nodes/api/test-endpoint", payload);
        testEpMsg.textContent = data.message || (ok ? "连通成功" : "连通失败");
        testEpMsg.style.color = ok ? "#047857" : "#b91c1c";
      } finally {
        testEpBtn.disabled = false;
      }
    });
  }

  // Add remote node & auto-wait for one-line installer registration
  let lastToken = "";
  let autoWaitTimer = null;
  const startAutoWait = (nid, nodeName) => {
    if (autoWaitTimer) clearInterval(autoWaitTimer);
    let tries = 0;
    autoWaitTimer = setInterval(async () => {
      tries++;
      if (tries > 60) { clearInterval(autoWaitTimer); autoWaitTimer = null; return; }
      try {
        const res = await fetch("/nodes/api/fleet", {cache: "no-store"});
        if (!res.ok) return;
        const f = await res.json();
        const found = (f.nodes || []).find(x => x.id === nid);
        if (found && found.endpoint && found.status === "online") {
          clearInterval(autoWaitTimer);
          autoWaitTimer = null;
          show(`🎉 节点「${nodeName}」已自动回传地址（${found.endpoint}）并在线！正在刷新…`);
          setTimeout(() => location.reload(), 800);
        }
      } catch {}
    }, 4000);
  };
  nodeForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const payload = {
      name: fd.get("name") || "",
      endpoint: fd.get("endpoint") || "",
      token: fd.get("token") || "",
      tags: fd.get("tags") || "",
      insecure_tls: e.target.elements.insecure_tls?.checked ? "1" : "0",
      allow_http: e.target.elements.allow_http?.checked ? "1" : "0",
    };
    const {ok, data} = await postForm("/nodes/api", payload);
    show(data.message || (ok ? "已生成一键安装命令" : "失败"));
    if (ok && data.node) {
      lastCreatedNodeId = data.node.id;
      document.getElementById("nd-step-2")?.classList.add("active");
      document.getElementById("nd-step-3")?.classList.add("active");
      if (data.deploy_kit) {
        updateCmd(data.generated_token || payload.token || "", activeCmdMode, data.deploy_kit);
      }
      const box = document.getElementById("token-reveal");
      const autoHint = !data.node.endpoint ? " · 正在自动等待目标主机执行下方一键安装命令后回传地址上线…" : "";
      if (data.generated_token) {
        lastToken = data.generated_token;
        document.getElementById("copy-token-btn").hidden = false;
        document.getElementById("token-text").textContent = "节点已创建，复制下方一键命令在目标主机执行即可" + autoHint;
      } else {
        document.getElementById("copy-token-btn").hidden = true;
        document.getElementById("token-text").textContent = "节点已创建，请复制下方一键命令在目标主机执行" + autoHint;
      }
      box.hidden = false;
      if (!data.node.endpoint) startAutoWait(data.node.id, data.node.name);
    }
  });
  document.getElementById("copy-token-btn").addEventListener("click", (e) => {
    if (lastToken) copyText(lastToken, e.currentTarget, "已复制 Token ✓");
  });
  document.getElementById("probe-created-btn")?.addEventListener("click", async (e) => {
    if (!lastCreatedNodeId) return;
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = "正在探测…";
    try {
      const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(lastCreatedNodeId)}/probe`, {});
      show(data.message || (ok ? "节点已在线！" : "暂未连通"));
      if (ok) {
        setTimeout(() => location.reload(), 700);
      } else {
        btn.textContent = "重试探测连通性";
      }
    } finally {
      btn.disabled = false;
    }
  });

  // Edit existing remote node modal
  const editModal = document.getElementById("nd-edit-modal");
  const editForm = document.getElementById("nd-edit-form");
  const editStatus = document.getElementById("nd-edit-status");
  let fleetCache = [];
  try { fleetCache = JSON.parse(document.getElementById("node-table").dataset.fleet || "[]"); } catch {}
  document.querySelectorAll(".edit-node").forEach(btn => btn.addEventListener("click", () => {
    const n = fleetCache.find(x => x.id === btn.dataset.id);
    if (!n) return;
    editForm.elements.id.value = n.id;
    editForm.elements.name.value = n.name || "";
    editForm.elements.endpoint.value = n.endpoint || "";
    editForm.elements.token.value = "";
    editForm.elements.tags.value = (n.tags || []).join(", ");
    editForm.elements.insecure_tls.checked = Boolean(n.insecure_tls);
    editForm.elements.allow_http.checked = Boolean(n.allow_http);
    editStatus.textContent = "";
    editModal.showModal();
  }));
  document.getElementById("nd-edit-close")?.addEventListener("click", () => editModal.close());
  document.getElementById("nd-edit-cancel")?.addEventListener("click", () => editModal.close());
  document.getElementById("nd-edit-test")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    editStatus.textContent = "正在测试连通性…";
    try {
      const {ok, data} = await postForm("/nodes/api/test-endpoint", {
        id: editForm.elements.id.value,
        endpoint: editForm.elements.endpoint.value,
        token: editForm.elements.token.value,
        insecure_tls: editForm.elements.insecure_tls.checked ? "1" : "0",
        allow_http: editForm.elements.allow_http.checked ? "1" : "0",
      });
      editStatus.textContent = data.message || (ok ? "连通成功" : "连通失败");
      editStatus.style.color = ok ? "#047857" : "#b91c1c";
    } finally {
      btn.disabled = false;
    }
  });
  editForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    editStatus.textContent = "正在保存…";
    const {ok, data} = await postForm("/nodes/api", {
      id: editForm.elements.id.value,
      name: editForm.elements.name.value,
      endpoint: editForm.elements.endpoint.value,
      token: editForm.elements.token.value,
      tags: editForm.elements.tags.value,
      insecure_tls: editForm.elements.insecure_tls.checked ? "1" : "0",
      allow_http: editForm.elements.allow_http.checked ? "1" : "0",
    });
    editStatus.textContent = data.message || (ok ? "已保存" : "保存失败");
    if (ok) setTimeout(() => location.reload(), 550);
  });

  // Existing node deploy kit & token rotation modal
  const dkModal = document.getElementById("nd-deploy-modal");
  const dkCode = document.getElementById("nd-deploy-code");
  const dkStatus = document.getElementById("nd-deploy-status");
  let dkNodeId = "";
  let dkData = null;
  let dkTab = "oneline";
  const renderDkCode = () => {
    if (!dkData) return;
    dkCode.textContent = dkTab === "offline" ? (dkData.offline_systemd_cmd || dkData.one_line_cmd) : dkTab === "docker" ? dkData.docker_cmd : dkTab === "selfsigned" ? dkData.self_signed_cmd : dkData.one_line_cmd;
  };
  document.querySelectorAll(".dk-tab").forEach(b => b.addEventListener("click", () => {
    dkTab = b.dataset.dk;
    document.querySelectorAll(".dk-tab").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
    renderDkCode();
  }));
  document.getElementById("nd-deploy-close")?.addEventListener("click", () => dkModal.close());
  document.getElementById("nd-deploy-copy")?.addEventListener("click", (e) => copyText(dkCode.textContent, e.currentTarget, "已复制 ✓"));
  document.querySelectorAll(".deploy-kit-node").forEach(btn => btn.addEventListener("click", async () => {
    dkNodeId = btn.dataset.id;
    document.getElementById("nd-deploy-title").textContent = `接入命令 · ${btn.dataset.name || dkNodeId}`;
    document.getElementById("nd-deploy-sub").textContent = "含 1 小时免登录签名安装脚本与离线 Docker 启动命令";
    dkCode.textContent = "正在生成部署命令…";
    dkStatus.textContent = "";
    dkModal.showModal();
    try {
      const r = await fetch(`/nodes/api/${encodeURIComponent(dkNodeId)}/deploy-kit`, {cache: "no-store"});
      const d = await r.json();
      if (!r.ok) throw new Error(d.message || "获取失败");
      dkData = d;
      renderDkCode();
    } catch (err) {
      dkCode.textContent = err.message || "加载失败";
    }
  }));
  document.getElementById("nd-deploy-rotate")?.addEventListener("click", async () => {
    if (!dkNodeId || !confirm("确认轮换该节点的 Bearer Token？\n旧 Token 将立即失效，需在远程主机重新执行新命令或更新环境变量。")) return;
    dkStatus.textContent = "正在轮换 Token…";
    const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(dkNodeId)}/rotate-token`, {});
    dkStatus.textContent = data.message || (ok ? "Token 已轮换" : "轮换失败");
    if (ok && data.deploy_kit) {
      dkData = data.deploy_kit;
      renderDkCode();
    }
  });
  document.getElementById("nd-deploy-probe")?.addEventListener("click", async () => {
    if (!dkNodeId) return;
    dkStatus.textContent = "正在探测节点连通性…";
    const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(dkNodeId)}/probe`, {});
    dkStatus.textContent = data.message || (ok ? "连接正常" : "连接失败");
    dkStatus.style.color = ok ? "#047857" : "#b91c1c";
    if (ok) setTimeout(() => location.reload(), 700);
  });

  document.querySelectorAll(".switch-node").forEach(btn => btn.addEventListener("click", async () => {
    const {ok, data} = await postForm(`/nodes/api/${btn.dataset.id}/switch`, {});
    show(data.message || "");
    if (ok) location.reload();
  }));
  document.querySelectorAll(".probe-node").forEach(btn => btn.addEventListener("click", async () => {
    const {ok, data} = await postForm(`/nodes/api/${btn.dataset.id}/probe`, {});
    show(data.message || "");
    if (ok) location.reload();
  }));

  // Interactive Remote Update Modal (replaces crude window.prompt)
  const updModal = document.getElementById("nd-update-modal");
  const updList = document.getElementById("nd-upd-list");
  const updPreview = document.getElementById("nd-upd-preview");
  const updStatus = document.getElementById("nd-upd-status");
  const updPrevBtn = document.getElementById("nd-upd-preview-btn");
  const updApplyBtn = document.getElementById("nd-upd-apply-btn");
  let updNodeId = "";
  let updNodeName = "";
  let updGeneration = 0;
  let updBusy = false;
  let updPanel = null;
  const isCurrentUpd = (generation) => updModal.open && generation === updGeneration;
  function invalidateUpd() {
    ++updGeneration;
    updNodeId = "";
    updPanel = null;
    updBusy = false;
  }
  let updPlanToken = "";
  let updTargets = [];
  let updTargetImages = {};
  let updSupportsFastScan = true;
  const updLydeckBox = document.getElementById("nd-upd-lydeck");
  const updLydeckBadge = document.getElementById("nd-lydeck-badge");
  const updLydeckInfo = document.getElementById("nd-lydeck-info");
  const updLydeckTag = document.getElementById("nd-lydeck-tag");
  const updLydeckBtn = document.getElementById("nd-lydeck-apply-btn");
  const updOtherWrap = document.getElementById("nd-upd-other-wrap");
  const updOtherSummary = document.getElementById("nd-upd-other-summary");
  const updOtherList = document.getElementById("nd-upd-other-list");
  const updRescanBtn = document.getElementById("nd-upd-rescan-btn");
  const updateStateLabel = { accepted: "已受理", running: "执行中", succeeded: "成功", failed: "失败", unsupported: "暂不支持" };

  function syncUpdSelection() {
    if (updBusy) return;
    const checked = [...updList.querySelectorAll(".nd-upd-cb:checked")];
    if (!updSupportsFastScan) {
      updPlanToken = "";
      updPreview.hidden = true;
      updPreview.innerHTML = "";
    }
    updTargets = checked.map(x => x.value);
    updTargetImages = {};
    for (const cb of checked) {
      if (cb.dataset.targetImage && cb.dataset.targetImage !== cb.dataset.currentImage) {
        updTargetImages[cb.value] = cb.dataset.targetImage;
      }
    }
    if (updSupportsFastScan) {
      updApplyBtn.disabled = !updTargets.length;
      updApplyBtn.textContent = updTargets.length ? `确认备份并更新（${updTargets.length}）` : "确认备份并更新";
    } else {
      updApplyBtn.disabled = !updPlanToken || !updTargets.length;
    }
  }

  async function scanRemoteNode(nodeId, nodeName, focusLydeck = false) {
    const generation = ++updGeneration;
    updNodeId = nodeId;
    updNodeName = nodeName || nodeId;
    updBusy = true;
    updPanel = null;
    updLydeckBtn.disabled = true;
    updLydeckTag.disabled = true;
    updLydeckTag.value = "";
    updPrevBtn.disabled = true;
    updPlanToken = "";
    updTargets = [];
    updTargetImages = {};
    updSupportsFastScan = true;
    document.getElementById("nd-upd-title").textContent = `${focusLydeck ? "远程更新 LyDeck" : "远程容器更新"} · ${nodeName || nodeId}`;
    updList.textContent = "正在并行检测远程节点镜像更新，请稍候…";
    updLydeckBox.hidden = true;
    updOtherWrap.hidden = true;
    updOtherWrap.open = false;
    updOtherList.innerHTML = "";
    updPreview.hidden = true;
    updPreview.innerHTML = "";
    updPrevBtn.hidden = true;
    updStatus.textContent = "";
    updApplyBtn.disabled = true;
    updApplyBtn.textContent = "确认备份并更新";
    if (updRescanBtn) updRescanBtn.disabled = true;
    if (!updModal.open) updModal.showModal();
    try {
      const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(nodeId)}/update/scan`, {});
      if (!isCurrentUpd(generation)) return;
      if (ok && data.node_id !== nodeId) throw new Error("扫描结果节点不匹配，请重新检测");
      if (!ok) {
        updList.textContent = `[${updateStateLabel[data.status] || "失败"}] ${data.message || "扫描失败"}`;
        return;
      }
      updPlanToken = data.plan_token || "";
      updSupportsFastScan = !!data.supports_fast_scan;
      const lp = data.lydeck_panel;
      if (lp?.ambiguous) {
        updLydeckBox.hidden = false;
        updLydeckBadge.className = "pill pill-warn";
        updLydeckBadge.textContent = "多个面板，已禁止一键升级";
        updLydeckInfo.textContent = `${lp.reason} ${(lp.names || []).join("、")}`;
      } else if (lp && lp.found) {
        updLydeckBox.hidden = false;
        updLydeckBadge.className = `pill ${lp.has_update ? "pill-ok" : "pill-warn"}`;
        updLydeckBadge.textContent = lp.has_update ? `发现新版 ${lp.latest_version}` : (lp.status === "up_to_date" ? "已是最新" : "可远程更新");
        updLydeckInfo.textContent = `容器 ${lp.name} · 当前 ${lp.current_image}${lp.reason ? " · " + lp.reason : ""}`;
        updLydeckTag.value = lp.target_tag || lp.latest_version || "latest";
        if (lp.can_update && lp.container_id && lp.image_id && lp.name && lp.current_image) {
          updPanel = Object.freeze({
            container_id: lp.container_id, name: lp.name,
            current_image: lp.current_image, image_id: lp.image_id,
          });
          updLydeckTag.disabled = false;
          updLydeckBtn.disabled = false;
          if (focusLydeck) updLydeckTag.focus();
        } else {
          updLydeckInfo.textContent += " · 请先更新 Agent 并重新探测，启用身份绑定安全升级。";
        }
      } else if (focusLydeck) {
        updLydeckBox.hidden = false;
        updLydeckBadge.className = "pill pill-warn";
        updLydeckBadge.textContent = "未检测到";
        updLydeckInfo.textContent = "该节点未发现运行中的 LyDeck 面板容器（不含 Agent 自身）。";
        updLydeckTag.value = "";
        updLydeckBtn.disabled = true;
      }

      // Panels use the dedicated, identity-bound path only; never batch-upgrade them.
      const updatable = (data.updatable || []).filter(c => !c.is_lydeck);
      const others = [...(data.up_to_date || []), ...(data.skipped || [])];

      if (updatable.length) {
        updList.innerHTML = updatable.map(c => {
          const badge = `<span class="pill pill-ok" style="font-size:11px">发现新版本</span>`;
          const imgNote = (c.target_image && c.target_image !== c.current_image)
            ? `${esc(c.current_image)} → ${esc(c.target_image)}`
            : `${esc(c.current_image)}${c.reason ? " · " + esc(c.reason) : ""}`;
          return `<label class="nd-upd-row"><span style="display:flex;align-items:center;gap:8px;min-width:0"><input type="checkbox" class="nd-upd-cb" value="${esc(c.name)}" data-current-image="${esc(c.current_image)}" data-target-image="${esc(c.target_image || c.current_image)}" checked><b>${esc(c.alias || c.name)}</b>${badge}</span><code style="font-size:11.5px;color:var(--muted,#64748b)">${imgNote}</code></label>`;
        }).join("");
      } else if (updSupportsFastScan) {
        updList.innerHTML = `<div class="note" style="padding:10px 6px;color:#0f766e">✓ 暂无其他容器需要更新。LyDeck 请使用上方独立升级入口。</div>`;
      } else {
        // Fallback for older Agent without image_id: show unchecked containers with preview button
        const unchecked = (data.skipped || []).filter(x => x.status === "unchecked" && !x.is_lydeck);
        updPrevBtn.hidden = false;
        if (unchecked.length) {
          updList.innerHTML = `<div class="note" style="padding:4px 6px 8px;color:#b45309">当前节点 Agent 尚未返回本地镜像摘要，请升级 Agent 以开启自动筛查；您也可暂先勾选下方容器并点击「预览选中差异」。</div>` +
            unchecked.map(c =>
              `<label class="nd-upd-row"><span style="display:flex;align-items:center;gap:8px;min-width:0"><input type="checkbox" class="nd-upd-cb" value="${esc(c.name)}" data-current-image="${esc(c.current_image)}" data-target-image="${esc(c.current_image)}"><b>${esc(c.alias || c.name)}</b></span><code style="font-size:11.5px;color:var(--muted,#64748b)">${esc(c.current_image || "-")}</code></label>`
            ).join("");
        } else {
          updList.innerHTML = `<div class="note" style="padding:10px 6px">暂无可更新的运行中容器。</div>`;
        }
      }

      if (others.length) {
        updOtherWrap.hidden = false;
        updOtherSummary.textContent = `查看已最新 / 跳过容器（${others.length}）`;
        updOtherList.innerHTML = others.map(c =>
          `<div class="nd-upd-row" style="opacity:.8"><span><b>${esc(c.alias || c.name)}</b> <span class="note" style="font-size:11.5px">${esc(c.reason || (c.status === "up_to_date" ? "已是最新" : "已跳过"))}</span></span><code style="font-size:11.5px;color:var(--muted,#64748b)">${esc(c.current_image || "-")}</code></div>`
        ).join("");
      }

      updList.querySelectorAll(".nd-upd-cb").forEach(cb => cb.addEventListener("change", syncUpdSelection));
      updBusy = false;
      syncUpdSelection();
      updStatus.textContent = data.message || "";
      if (lp) updStatus.textContent += " · LyDeck 面板请使用独立安全升级入口。";
    } catch (err) {
      if (isCurrentUpd(generation)) updList.textContent = err.message || "扫描远程容器失败";
    } finally {
      if (isCurrentUpd(generation)) {
        updBusy = false;
        updPrevBtn.disabled = false;
        if (updRescanBtn) updRescanBtn.disabled = false;
      }
    }
  }

  const closeUpd = () => { invalidateUpd(); updModal.close(); };
  document.getElementById("nd-upd-close")?.addEventListener("click", closeUpd);
  document.getElementById("nd-upd-cancel")?.addEventListener("click", closeUpd);
  updModal.addEventListener("cancel", invalidateUpd);
  updModal.addEventListener("close", () => { if (!updModal.open) invalidateUpd(); });
  updRescanBtn?.addEventListener("click", () => {
    if (updNodeId && !updBusy) scanRemoteNode(updNodeId, updNodeName, false);
  });
  document.querySelectorAll(".update-node").forEach(btn => btn.addEventListener("click", () => {
    if (!btn.disabled) scanRemoteNode(btn.dataset.id, btn.dataset.name, false);
  }));
  document.querySelectorAll(".update-lydeck-node").forEach(btn => btn.addEventListener("click", () => {
    if (!btn.disabled) scanRemoteNode(btn.dataset.id, btn.dataset.name, true);
  }));
  function lockUpd() {
    updBusy = true;
    updLydeckBtn.disabled = updLydeckTag.disabled = true;
    updPrevBtn.disabled = updApplyBtn.disabled = true;
    if (updRescanBtn) updRescanBtn.disabled = true;
    updList.querySelectorAll(".nd-upd-cb").forEach(cb => cb.disabled = true);
  }
  function unlockUpd() {
    updBusy = false;
    updLydeckBtn.disabled = updLydeckTag.disabled = !updPanel;
    updPrevBtn.disabled = false;
    if (updRescanBtn) updRescanBtn.disabled = false;
    updList.querySelectorAll(".nd-upd-cb").forEach(cb => cb.disabled = false);
  }
  updLydeckBtn?.addEventListener("click", async () => {
    if (!updModal.open || !updNodeId || updBusy || !updPanel || updLydeckBtn.disabled) return;
    const generation = updGeneration, nodeId = updNodeId, nodeName = updNodeName;
    const panel = updPanel;
    const tag = (updLydeckTag?.value || "").trim();
    if (!tag) { updStatus.textContent = "请输入明确的目标版本标签"; return; }
    lockUpd();
    updStatus.textContent = `正在远程升级 LyDeck → ${tag}（含自动健康检查与回滚保护）…`;
    let succeeded = false;
    try {
      const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(nodeId)}/update/lydeck`, {
        ...panel, target_tag: tag,
        idempotency_key: `lydeck-${nodeId}-${Date.now()}`,
      });
      if (!isCurrentUpd(generation)) return;
      const label = updateStateLabel[data.status] || (ok ? "成功" : "失败");
      updStatus.textContent = `[${label}] ${data.message || ""}`;
      if (ok) {
        succeeded = true;
        show(`远程 LyDeck 升级${label}：${data.container || ""} → ${data.target_image || tag}`);
        setTimeout(() => { if (isCurrentUpd(generation)) scanRemoteNode(nodeId, nodeName, true); }, 1200);
      }
    } catch (err) {
      if (isCurrentUpd(generation)) updStatus.textContent = err.message || "请求失败，结果未确认，请重新检测";
    } finally {
      if (isCurrentUpd(generation)) {
        // Do not allow a repeat submission with a stale identity, even after timeout.
        updPanel = null;
        updPlanToken = "";
        updTargets = [];
        unlockUpd();
        updApplyBtn.disabled = true;
        updApplyBtn.textContent = "确认备份并更新";
        updList.querySelectorAll(".nd-upd-cb").forEach(cb => cb.disabled = true);
        if (!succeeded && updStatus.textContent && !updStatus.textContent.includes("重新检测")) {
          updStatus.textContent += " · 请点击「重新检测」后重试";
          updRescanBtn?.focus();
        }
      }
    }
  });
  updPrevBtn?.addEventListener("click", async () => {
    if (!updModal.open || !updNodeId || updBusy || updPrevBtn.disabled) return;
    const generation = updGeneration, nodeId = updNodeId;
    const chosen = [...updList.querySelectorAll(".nd-upd-cb:checked")].map(x => x.value);
    if (!chosen.length) {
      updStatus.textContent = "请先勾选至少一个要检查更新的容器";
      return;
    }
    lockUpd();
    updPlanToken = "";
    updTargets = [];
    updStatus.textContent = "正在拉取镜像元数据并生成更新差异预览…";
    try {
      const pv = await postForm(`/nodes/api/${encodeURIComponent(nodeId)}/update/preview`, {targets: chosen.join(",")});
      if (!isCurrentUpd(generation)) return;
      if (!pv.ok || pv.data.node_id !== nodeId) {
        updStatus.textContent = `[${updateStateLabel[pv.data.status] || "失败"}] ${pv.data.message || "预览失败或节点不匹配"}`;
        return;
      }
      updPlanToken = pv.data.plan_token || "";
      const needUpdate = (pv.data.items || []).filter(x => x.has_update && chosen.includes(x.name));
      updTargets = needUpdate.map(x => x.name);
      const lines = (pv.data.items || []).map(x =>
        `<div><b>${esc(x.name)}</b>：<code>${esc(x.current_image)}</code> · <span class="pill ${x.has_update ? "pill-ok" : "pill-warn"}">${x.has_update ? "发现新镜像" : "已是最新"}</span></div>`
      ).join("");
      updPreview.innerHTML = lines || "未返回可更新差异";
      updPreview.hidden = false;
      updStatus.textContent = needUpdate.length ? `预览完成：${needUpdate.length} 项有新镜像，可点击「确认备份并更新」` : "所选容器均已是最新镜像，无需更新";
    } catch (err) {
      if (isCurrentUpd(generation)) updStatus.textContent = err.message || "预览失败";
    } finally {
      if (isCurrentUpd(generation)) {
        unlockUpd();
        updApplyBtn.disabled = !updPlanToken || !updTargets.length;
      }
    }
  });
  updApplyBtn?.addEventListener("click", async () => {
    if (!updModal.open || !updNodeId || updBusy || updApplyBtn.disabled || !updTargets.length) return;
    const generation = updGeneration, nodeId = updNodeId;
    const payload = {
      targets: updTargets.join(","),
      plan_token: updPlanToken,
      idempotency_key: `${nodeId}-${Date.now()}`,
    };
    if (Object.keys(updTargetImages).length) payload.target_images = JSON.stringify(updTargetImages);
    lockUpd();
    updStatus.textContent = "正在执行远程安全更新（含自动回滚保护）…";
    let succeeded = false;
    try {
      const {ok, data} = await postForm(`/nodes/api/${encodeURIComponent(nodeId)}/update`, payload);
      if (!isCurrentUpd(generation)) return;
      const tag = updateStateLabel[data.status] || (ok ? "成功" : "失败");
      updStatus.textContent = `[${tag}] ${data.message || ""}`;
      if (ok) {
        succeeded = true;
        show(updStatus.textContent);
        setTimeout(() => { if (isCurrentUpd(generation)) { closeUpd(); loadNodeContainers(nodeId); } }, 900);
      }
    } catch (err) {
      if (isCurrentUpd(generation)) updStatus.textContent = err.message || "请求失败，结果未确认，请重新检测";
    } finally {
      if (isCurrentUpd(generation)) {
        updPanel = null;
        updPlanToken = "";
        updTargets = [];
        unlockUpd();
        updApplyBtn.disabled = true;
        updApplyBtn.textContent = "确认备份并更新";
        updList.querySelectorAll(".nd-upd-cb").forEach(cb => cb.disabled = true);
        if (!succeeded && updStatus.textContent && !updStatus.textContent.includes("重新检测")) {
          updStatus.textContent += " · 请点击「重新检测」后重试";
          updRescanBtn?.focus();
        }
      }
    }
  });
  document.querySelectorAll(".del-node").forEach(btn => btn.addEventListener("click", async () => {
    if (!confirm("确认移除该远程节点？")) return;
    const {ok, data} = await postForm(`/nodes/api/${btn.dataset.id}/delete`, {});
    show(data.message || "");
    if (ok) location.reload();
  }));
})();
