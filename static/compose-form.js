"use strict";
(() => {
  const modal = document.getElementById("compose-editor-modal");
  const yamlBox = document.getElementById("compose-yaml-input");
  const statusBox = document.getElementById("compose-yaml-status");
  const visualWrap = document.getElementById("compose-visual-editor");
  const rawWrap = document.getElementById("compose-raw-editor");
  const modeBtns = modal ? [...modal.querySelectorAll("[data-compose-mode]")] : [];
  if (!modal || !yamlBox || !visualWrap || !rawWrap) return;

  const isAdmin = modal.dataset.isAdmin === "1";
  const getCsrf = () => document.querySelector('input[name="csrf"]')?.value || "";

  let mode = "visual";
  let dirty = false;
  let lastParsed = { services: [], placeholders: [] };
  let portStatus = { used: {}, nas_reserved: {}, browser_unsafe: new Set() };

  async function refreshPortStatus() {
    try {
      const res = await fetch("/api/ports/status", { cache: "no-store" });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.ok) {
        portStatus = {
          used: data.used || {},
          nas_reserved: data.nas_reserved || {},
          browser_unsafe: new Set((data.browser_unsafe || []).map(Number)),
        };
      }
    } catch {}
  }

  function portAdvisory(rawHost) {
    const s = String(rawHost || "").trim();
    if (!s || s.includes("$")) return null;
    if (!/^\d+$/.test(s)) return null;
    const n = Number(s);
    if (n < 1 || n > 65535) return { level: "error", text: "端口须在 1–65535 之间" };
    if (portStatus.used[String(n)]) return { level: "error", text: `端口 ${n} 已被 ${portStatus.used[String(n)]} 占用，建议点 🎲 换空闲端口` };
    if (portStatus.browser_unsafe.has(n)) return { level: "warn", text: `端口 ${n} 会被浏览器安全策略拦截（ERR_UNSAFE_PORT），建议换端口` };
    if (portStatus.nas_reserved[String(n)]) return { level: "warn", text: `端口 ${n} 为 ${portStatus.nas_reserved[String(n)]}，在对应 NAS 易冲突` };
    if (n < 1024) return { level: "warn", text: `端口 ${n} 属于系统特权端口（<1024），部分 NAS 远程访问受限` };
    if (n >= 32768) return { level: "warn", text: `端口 ${n} 位于系统临时段（≥32768），极空间等 NAS 远程访问可能拦截，建议点 🎲 换 10000–29999` };
    return null;
  }

  function currentFormHostPorts(exceptEl = null) {
    const out = [];
    visualWrap.querySelectorAll('.cf-port-row input[data-f="host"], .cf-ph-item input[type="number"]').forEach(inp => {
      if (inp === exceptEl) return;
      const v = String(inp.value || "").trim();
      if (/^\d+$/.test(v)) out.push(v);
    });
    return out;
  }

  async function requestRandomPorts(count = 1, excludeList = []) {
    const res = await fetch("/api/ports/random", {
      method: "POST",
      headers: { "X-Requested-With": "XMLHttpRequest" },
      body: new URLSearchParams({ csrf: getCsrf(), count: String(count), exclude: excludeList.join(",") }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok || !Array.isArray(data.ports)) {
      throw new Error(data.message || "随机分配端口失败");
    }
    return data.ports;
  }

  function randomSecret(bytes = 24) {
    const arr = new Uint8Array(bytes);
    if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(arr);
    else for (let i = 0; i < arr.length; i++) arr[i] = Math.floor(Math.random() * 256);
    return Array.from(arr, b => b.toString(16).padStart(2, "0")).join("");
  }

  function setModeUI(next) {
    mode = next === "raw" ? "raw" : "visual";
    visualWrap.hidden = mode !== "visual";
    rawWrap.hidden = mode !== "raw";
    modeBtns.forEach(b => b.setAttribute("aria-selected", String(b.dataset.composeMode === mode)));
  }

  function makeEl(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function makePortRow(p = {}) {
    const wrap = makeEl("div", "cf-port-wrap");
    const row = makeEl("div", "cf-row cf-port-row");
    const hostIn = makeEl("input");
    hostIn.type = "text";
    hostIn.dataset.f = "host";
    hostIn.placeholder = "宿主机端口 (如 18080)";
    hostIn.value = p.host || "";
    const randBtn = makeEl("button", "cf-icon-btn", "🎲");
    randBtn.type = "button";
    randBtn.title = "从空闲安全端口随机分配（避开已用端口与各 NAS 保留端口）";
    const sep = makeEl("span", "cf-sep", "→");
    const contIn = makeEl("input");
    contIn.type = "text";
    contIn.dataset.f = "container";
    contIn.placeholder = "容器端口 (如 80)";
    contIn.value = p.container || "";
    const protoSel = makeEl("select");
    protoSel.dataset.f = "proto";
    for (const pr of ["tcp", "udp"]) {
      const opt = makeEl("option", "", pr.toUpperCase());
      opt.value = pr;
      if ((p.proto || "tcp").toLowerCase() === pr) opt.selected = true;
      protoSel.append(opt);
    }
    const delBtn = makeEl("button", "cf-icon-btn danger", "×");
    delBtn.type = "button";
    delBtn.title = "删除此端口";
    delBtn.onclick = () => { wrap.remove(); dirty = true; };
    const ipIn = makeEl("input");
    ipIn.type = "hidden";
    ipIn.dataset.f = "host_ip";
    ipIn.value = p.host_ip || "";
    const hint = makeEl("div", "cf-port-hint");
    hint.hidden = true;
    const syncHint = () => {
      const adv = portAdvisory(hostIn.value);
      if (adv) {
        hint.textContent = (adv.level === "error" ? "⛔ " : "⚠️ ") + adv.text;
        hint.dataset.level = adv.level;
        hint.hidden = false;
      } else {
        hint.hidden = true;
        hint.textContent = "";
      }
    };
    randBtn.onclick = async () => {
      randBtn.disabled = true;
      try {
        const [picked] = await requestRandomPorts(1, currentFormHostPorts(hostIn));
        hostIn.value = String(picked);
        dirty = true;
        syncHint();
      } catch (err) {
        if (statusBox) statusBox.textContent = err.message || "随机端口分配失败";
      } finally {
        randBtn.disabled = false;
      }
    };
    row.append(hostIn, randBtn, sep, contIn, protoSel, ipIn, delBtn);
    wrap.append(row, hint);
    hostIn.addEventListener("input", syncHint);
    row.addEventListener("input", () => { dirty = true; });
    row.addEventListener("change", () => { dirty = true; });
    syncHint();
    return wrap;
  }

  function makeVolRow(v = {}) {
    const row = makeEl("div", "cf-row cf-vol-row");
    const srcWrap = makeEl("div", "mount-field cf-vol-src");
    const srcIn = makeEl("input");
    srcIn.type = "text";
    srcIn.dataset.f = "source";
    srcIn.placeholder = "宿主机路径或卷名 (如 /srv/docker/app/data)";
    srcIn.value = v.source || "";
    srcWrap.append(srcIn);
    if (isAdmin) {
      const pickBtn = makeEl("button", "cf-pick-btn", "选择目录");
      pickBtn.type = "button";
      pickBtn.dataset.folder = v.target || "挂载目录";
      srcWrap.append(pickBtn);
    }
    const sep = makeEl("span", "cf-sep", "→");
    const tgtIn = makeEl("input");
    tgtIn.type = "text";
    tgtIn.dataset.f = "target";
    tgtIn.placeholder = "容器内路径 (如 /app/data)";
    tgtIn.value = v.target || "";
    tgtIn.addEventListener("input", () => {
      const pb = srcWrap.querySelector("button[data-folder]");
      if (pb) pb.dataset.folder = tgtIn.value.trim() || "挂载目录";
    });
    const modeSel = makeEl("select");
    modeSel.dataset.f = "mode";
    for (const [mv, ml] of [["rw", "读写"], ["ro", "只读"]]) {
      const opt = makeEl("option", "", ml);
      opt.value = mv;
      if ((v.mode || "rw") === mv) opt.selected = true;
      modeSel.append(opt);
    }
    const delBtn = makeEl("button", "cf-icon-btn danger", "×");
    delBtn.type = "button";
    delBtn.title = "删除此挂载";
    delBtn.onclick = () => { row.remove(); dirty = true; };
    row.append(srcWrap, sep, tgtIn, modeSel, delBtn);
    row.addEventListener("input", () => { dirty = true; });
    row.addEventListener("change", () => { dirty = true; });
    return row;
  }

  function makeEnvRow(e = {}) {
    const row = makeEl("div", "cf-row cf-env-row");
    const keyIn = makeEl("input");
    keyIn.type = "text";
    keyIn.dataset.f = "key";
    keyIn.placeholder = "变量名 (如 TZ)";
    keyIn.value = e.key || "";
    const sep = makeEl("span", "cf-sep", "=");
    const valIn = makeEl("input");
    const looksSecret = Boolean(e.is_secret || /(SECRET|PASS|PWD|TOKEN|API[_-]?KEY|PRIVATE[_-]?KEY|ENCRYPT|JWT)/i.test(e.key || ""));
    valIn.type = looksSecret ? "password" : "text";
    valIn.dataset.f = "value";
    valIn.autocomplete = "off";
    valIn.placeholder = looksSecret ? "敏感密钥（点击查看全文）" : "变量值";
    valIn.value = e.value ?? "";
    const delBtn = makeEl("button", "cf-icon-btn danger", "×");
    delBtn.type = "button";
    delBtn.title = "删除此变量";
    delBtn.onclick = () => { row.remove(); dirty = true; };
    row.append(keyIn, sep, valIn);
    if (looksSecret) {
      const genBtn = makeEl("button", "cf-icon-btn", "🎲");
      genBtn.type = "button";
      genBtn.title = "随机生成安全密钥";
      genBtn.onclick = () => {
        valIn.value = randomSecret(24);
        valIn.dispatchEvent(new Event("input", { bubbles: true }));
        valIn.dispatchEvent(new Event("change", { bubbles: true }));
        dirty = true;
      };
      row.append(genBtn);
    }
    row.append(delBtn);
    row.addEventListener("input", () => { dirty = true; });
    row.addEventListener("change", () => { dirty = true; });
    return row;
  }

  function renderVisual(parsed) {
    lastParsed = parsed || { services: [], placeholders: [] };
    dirty = false;
    visualWrap.replaceChildren();

    const placeholders = lastParsed.placeholders || [];
    const services = lastParsed.services || [];

    if (!services.length) {
      const empty = makeEl("div", "cf-empty");
      empty.textContent = "当前尚未加载或解析到服务配置。可点击上方「导入 GitHub」、从应用商店打开，或切换到「📝 YAML 源码」粘贴配置。";
      visualWrap.append(empty);
      return;
    }

    // 1. Highlighted Unresolved Placeholders Card
    if (placeholders.length) {
      const phCard = makeEl("section", "cf-card cf-ph-card");
      const head = makeEl("div", "cf-card-head");
      const titleBox = makeEl("div");
      titleBox.append(makeEl("strong", "", `⚡ 待替换占位变量（${placeholders.length} 项）`));
      titleBox.append(makeEl("small", "", "模板中检测到尚未赋值的 ${变量}，填好后点击「应用变量」或直接部署将自动替换到对应位置"));
      const applyPhBtn = makeEl("button", "cf-mini-btn primary", "应用变量");
      applyPhBtn.type = "button";
      applyPhBtn.onclick = async () => {
        applyPhBtn.disabled = true;
        try {
          const ok = await syncToYaml(true);
          if (ok && statusBox) statusBox.textContent = "已将占位变量替换并同步到配置。";
        } finally {
          applyPhBtn.disabled = false;
        }
      };
      head.append(titleBox, applyPhBtn);
      const grid = makeEl("div", "cf-ph-grid");
      for (const ph of placeholders) {
        const item = makeEl("div", "cf-ph-item");
        item.dataset.phName = ph.name;
        const lbl = makeEl("label", "cf-ph-label", ph.name + (ph.kind === "port" ? "（端口）" : ph.kind === "secret" ? "（密钥）" : ""));
        const ctrl = makeEl("div", "cf-ph-ctrl");
        const inp = makeEl("input");
        inp.type = ph.kind === "port" ? "number" : (ph.kind === "secret" ? "password" : "text");
        inp.autocomplete = "off";
        inp.value = ph.default || "";
        inp.placeholder = ph.kind === "port" ? "例如 3552 / 8080" : (ph.kind === "secret" ? "留空或点右侧一键生成随机密钥" : "填写实际值");
        if (ph.kind === "port") { inp.min = "1"; inp.max = "65535"; }
        inp.addEventListener("input", () => { dirty = true; });
        ctrl.append(inp);
        if (ph.kind === "port") {
          const genPort = makeEl("button", "cf-mini-btn", "🎲 随机端口");
          genPort.type = "button";
          genPort.onclick = async () => {
            genPort.disabled = true;
            try {
              const [picked] = await requestRandomPorts(1, currentFormHostPorts(inp));
              inp.value = String(picked);
              inp.dispatchEvent(new Event("input", { bubbles: true }));
              dirty = true;
            } catch (err) {
              if (statusBox) statusBox.textContent = err.message || "随机端口分配失败";
            } finally {
              genPort.disabled = false;
            }
          };
          ctrl.append(genPort);
        } else if (ph.kind === "secret") {
          const gen = makeEl("button", "cf-mini-btn", "🎲 随机密钥");
          gen.type = "button";
          gen.onclick = () => {
            inp.value = randomSecret(24);
            inp.dispatchEvent(new Event("input", { bubbles: true }));
            inp.dispatchEvent(new Event("change", { bubbles: true }));
            dirty = true;
          };
          ctrl.append(gen);
        }
        item.append(lbl, ctrl);
        grid.append(item);
      }
      phCard.append(head, grid);
      visualWrap.append(phCard);
    }

    // 2. Per-Service Modular Cards
    for (const svc of services) {
      const card = makeEl("details", "cf-card cf-svc-card");
      card.open = true;
      card.dataset.svcName = svc.name;

      const summary = makeEl("summary", "cf-svc-summary");
      const sLeft = makeEl("span", "cf-svc-title");
      sLeft.append(makeEl("b", "", "📦 " + svc.name));
      sLeft.append(makeEl("code", "", svc.image || "未指定镜像"));
      const sMeta = makeEl("span", "cf-svc-badges");
      if (svc.ports?.length) sMeta.append(makeEl("span", "cf-badge", `端口 ${svc.ports.length}`));
      if (svc.volumes?.length) sMeta.append(makeEl("span", "cf-badge", `挂载 ${svc.volumes.length}`));
      if (svc.environment?.length) sMeta.append(makeEl("span", "cf-badge", `变量 ${svc.environment.length}`));
      summary.append(sLeft, sMeta);
      card.append(summary);

      const body = makeEl("div", "cf-svc-body");

      // Module A: Base Settings
      const baseGrid = makeEl("div", "cf-base-grid");
      const addField = (labelTxt, inputEl) => {
        const l = makeEl("label", "cf-field");
        l.append(makeEl("span", "", labelTxt), inputEl);
        baseGrid.append(l);
      };
      const imgIn = makeEl("input");
      imgIn.type = "text"; imgIn.dataset.sf = "image"; imgIn.value = svc.image || ""; imgIn.placeholder = "例如 nginx:alpine";
      addField("容器镜像 (image)", imgIn);

      const cnameIn = makeEl("input");
      cnameIn.type = "text"; cnameIn.dataset.sf = "container_name"; cnameIn.value = svc.container_name || ""; cnameIn.placeholder = "留空由 Compose 自动命名";
      addField("容器名称 (container_name)", cnameIn);

      const restartSel = makeEl("select");
      restartSel.dataset.sf = "restart";
      const restartOpts = [["", "默认（不指定）"], ["unless-stopped", "unless-stopped（推荐）"], ["always", "always（始终重启）"], ["on-failure", "on-failure（仅异常重启）"], ["no", "no（不自动重启）"]];
      if (svc.restart && !restartOpts.some(x => x[0] === svc.restart)) restartOpts.push([svc.restart, svc.restart]);
      for (const [rv, rl] of restartOpts) {
        const o = makeEl("option", "", rl); o.value = rv;
        if ((svc.restart || "") === rv) o.selected = true;
        restartSel.append(o);
      }
      addField("重启策略 (restart)", restartSel);

      const netSel = makeEl("select");
      netSel.dataset.sf = "network_mode";
      const netOpts = [["", "默认项目桥接网络"], ["host", "host（宿主机网络）"], ["bridge", "bridge"], ["none", "none（无网络）"]];
      if (svc.network_mode && !netOpts.some(x => x[0] === svc.network_mode)) netOpts.push([svc.network_mode, svc.network_mode]);
      for (const [nv, nl] of netOpts) {
        const o = makeEl("option", "", nl); o.value = nv;
        if ((svc.network_mode || "") === nv) o.selected = true;
        netSel.append(o);
      }
      addField("网络模式 (network_mode)", netSel);
      baseGrid.addEventListener("input", () => { dirty = true; });
      baseGrid.addEventListener("change", () => { dirty = true; });
      body.append(baseGrid);

      // Module B: Ports
      const portSec = makeEl("div", "cf-module");
      const portHead = makeEl("div", "cf-mod-head");
      portHead.append(makeEl("strong", "", "🔌 端口映射（自动检测已用与各 NAS 保留端口）"));
      const portOps = makeEl("div", "cf-mod-ops");
      const randAllBtn = makeEl("button", "cf-mini-btn", "🎲 全部随机空闲");
      randAllBtn.type = "button";
      randAllBtn.title = "为当前服务的所有端口批量分配安全空闲端口（10000–29999）";
      const addPortBtn = makeEl("button", "cf-mini-btn", "+ 添加端口");
      addPortBtn.type = "button";
      const portList = makeEl("div", "cf-rows");
      portList.dataset.list = "ports";
      (svc.ports || []).forEach(p => portList.append(makePortRow(p)));
      addPortBtn.onclick = () => { portList.append(makePortRow()); dirty = true; };
      randAllBtn.onclick = async () => {
        const inputs = [...portList.querySelectorAll('.cf-port-row input[data-f="host"]')];
        if (!inputs.length) return;
        randAllBtn.disabled = true;
        try {
          const excl = currentFormHostPorts().filter(v => !inputs.some(i => i.value.trim() === v));
          const picked = await requestRandomPorts(inputs.length, excl);
          inputs.forEach((inp, idx) => {
            if (picked[idx] !== undefined) {
              inp.value = String(picked[idx]);
              inp.dispatchEvent(new Event("input", { bubbles: true }));
            }
          });
          dirty = true;
          if (statusBox) statusBox.textContent = `已随机分配 ${picked.length} 个安全空闲端口（已避开已用端口与各 NAS 保留端口）。`;
        } catch (err) {
          if (statusBox) statusBox.textContent = err.message || "随机分配端口失败";
        } finally {
          randAllBtn.disabled = false;
        }
      };
      portOps.append(randAllBtn, addPortBtn);
      portHead.append(portOps);
      portSec.append(portHead, portList);
      body.append(portSec);

      // Module C: Volumes
      const volSec = makeEl("div", "cf-module");
      const volHead = makeEl("div", "cf-mod-head");
      volHead.append(makeEl("strong", "", "📁 目录挂载与数据卷"));
      const addVolBtn = makeEl("button", "cf-mini-btn", "+ 添加挂载");
      addVolBtn.type = "button";
      const volList = makeEl("div", "cf-rows");
      volList.dataset.list = "volumes";
      (svc.volumes || []).forEach(v => volList.append(makeVolRow(v)));
      addVolBtn.onclick = () => { volList.append(makeVolRow()); dirty = true; };
      volHead.append(addVolBtn);
      volSec.append(volHead, volList);
      body.append(volSec);

      // Module D: Environment Variables
      const envSec = makeEl("div", "cf-module");
      const envHead = makeEl("div", "cf-mod-head");
      envHead.append(makeEl("strong", "", "🔑 环境变量（密钥自动局部隐藏，点击查看全文）"));
      const addEnvBtn = makeEl("button", "cf-mini-btn", "+ 添加变量");
      addEnvBtn.type = "button";
      const envList = makeEl("div", "cf-rows");
      envList.dataset.list = "environment";
      (svc.environment || []).forEach(e => envList.append(makeEnvRow(e)));
      addEnvBtn.onclick = () => { envList.append(makeEnvRow()); dirty = true; };
      envHead.append(addEnvBtn);
      envSec.append(envHead, envList);
      body.append(envSec);

      card.append(body);
      visualWrap.append(card);
    }

    if (typeof window.dmEnhanceSecretInputs === "function") {
      window.dmEnhanceSecretInputs(visualWrap);
    }
  }

  function collectPayload() {
    const placeholders = [];
    visualWrap.querySelectorAll(".cf-ph-item").forEach(el => {
      const val = el.querySelector("input")?.value?.trim() || "";
      if (val) placeholders.push({ name: el.dataset.phName, value: val });
    });
    const services = [];
    visualWrap.querySelectorAll(".cf-svc-card").forEach(card => {
      const name = card.dataset.svcName;
      const getSf = f => card.querySelector(`[data-sf="${f}"]`)?.value ?? "";
      const ports = [];
      card.querySelectorAll('[data-list="ports"] .cf-port-row').forEach(r => {
        const container = r.querySelector('[data-f="container"]')?.value?.trim() || "";
        if (!container) return;
        ports.push({
          host_ip: r.querySelector('[data-f="host_ip"]')?.value?.trim() || "",
          host: r.querySelector('[data-f="host"]')?.value?.trim() || "",
          container,
          proto: r.querySelector('[data-f="proto"]')?.value || "tcp",
        });
      });
      const volumes = [];
      card.querySelectorAll('[data-list="volumes"] .cf-vol-row').forEach(r => {
        const target = r.querySelector('[data-f="target"]')?.value?.trim() || "";
        if (!target) return;
        volumes.push({
          source: r.querySelector('[data-f="source"]')?.value?.trim() || "",
          target,
          mode: r.querySelector('[data-f="mode"]')?.value || "rw",
        });
      });
      const environment = [];
      card.querySelectorAll('[data-list="environment"] .cf-env-row').forEach(r => {
        const key = r.querySelector('[data-f="key"]')?.value?.trim() || "";
        if (!key) return;
        environment.push({
          key,
          value: r.querySelector('[data-f="value"]')?.value ?? "",
        });
      });
      services.push({
        name,
        image: getSf("image").trim(),
        container_name: getSf("container_name").trim(),
        restart: getSf("restart").trim(),
        network_mode: getSf("network_mode").trim(),
        ports,
        volumes,
        environment,
      });
    });
    return { placeholders, services };
  }

  async function loadFromYaml(preferVisual = true) {
    const raw = yamlBox.value.trim();
    if (!raw) {
      renderVisual({ services: [], placeholders: [] });
      setModeUI(preferVisual ? "visual" : "raw");
      return true;
    }
    try {
      const [res] = await Promise.all([
        fetch("/workbench/compose-parse", {
          method: "POST",
          headers: { "X-Requested-With": "XMLHttpRequest" },
          body: new URLSearchParams({ csrf: getCsrf(), yaml: raw }),
        }),
        refreshPortStatus(),
      ]);
      const data = await res.json().catch(() => ({}));
      if (yamlBox.value.trim() !== raw) return false;
      if (!res.ok || !data.ok) {
        if (statusBox) statusBox.textContent = data.error || "YAML 语法有误，已保持在源码模式以便修正。";
        setModeUI("raw");
        return false;
      }
      renderVisual(data);
      if (preferVisual) setModeUI("visual");
      return true;
    } catch {
      setModeUI("raw");
      return false;
    }
  }

  async function syncToYaml(rerenderAfter = false) {
    if (mode !== "visual") return true;
    if (!lastParsed.services?.length) return true;
    const payload = collectPayload();
    if (!dirty && !payload.placeholders.length) return true;
    try {
      const res = await fetch("/workbench/compose-apply-form", {
        method: "POST",
        headers: { "X-Requested-With": "XMLHttpRequest" },
        body: new URLSearchParams({
          csrf: getCsrf(),
          yaml: yamlBox.value,
          payload: JSON.stringify(payload),
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        if (statusBox) statusBox.textContent = data.error || "同步模块化配置到 YAML 失败，请核对输入项。";
        return false;
      }
      yamlBox.value = data.yaml;
      dirty = false;
      if (rerenderAfter) renderVisual(data);
      return true;
    } catch {
      if (statusBox) statusBox.textContent = "同步配置请求失败，请重试。";
      return false;
    }
  }

  modeBtns.forEach(btn => {
    btn.addEventListener("click", async () => {
      const target = btn.dataset.composeMode;
      if (target === mode) return;
      if (target === "raw") {
        const ok = await syncToYaml(false);
        if (ok) setModeUI("raw");
      } else {
        await loadFromYaml(true);
      }
    });
  });

  window.dmComposeForm = {
    loadFromYaml,
    syncToYaml,
    setMode: setModeUI,
    getMode: () => mode,
  };
})();
