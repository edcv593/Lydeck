(() => {
  if (window.__dmInboxInit) return;
  window.__dmInboxInit = true;

  const getCsrf = () =>
    document.querySelector("aside.rail")?.dataset.csrf ||
    document.body?.dataset.csrf ||
    document.querySelector('input[name="csrf"]')?.value ||
    "";

  const state = { items: [], unread: 0, enabled: true, filter: "all", loaded: false };
  let popover = null;
  let activeTrigger = null;

  const LEVEL_META = {
    error: { label: "告警", cls: "is-error" },
    warn: { label: "提醒", cls: "is-warn" },
    success: { label: "完成", cls: "is-success" },
    info: { label: "消息", cls: "is-info" },
  };

  const formatBadge = n => (n > 99 ? "99+" : String(n));

  const syncBadges = () => {
    const n = Number(state.unread || 0);
    for (const el of document.querySelectorAll(".dm-inbox-badge")) {
      el.textContent = formatBadge(n);
      el.hidden = n <= 0;
    }
    for (const btn of document.querySelectorAll("[data-inbox-toggle]")) {
      btn.classList.toggle("has-unread", n > 0);
    }
    const railLink = document.querySelector('aside.rail a.nav[href="/notifications"]');
    if (railLink) {
      let badge = railLink.querySelector(".dm-inbox-rail-badge");
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "dm-inbox-rail-badge";
        railLink.appendChild(badge);
      }
      badge.textContent = formatBadge(n);
      badge.hidden = n <= 0;
    }
  };

  const postAction = async (url, params = {}) => {
    const body = new URLSearchParams({ csrf: getCsrf(), ...params });
    const res = await fetch(url, { method: "POST", body, headers: { "X-Requested-With": "XMLHttpRequest" } });
    if (!res.ok) return null;
    return res.json().catch(() => null);
  };

  const buildItemRow = (item, compact = false) => {
    const meta = LEVEL_META[item.level] || LEVEL_META.info;
    const row = document.createElement("a");
    row.className = "dm-inbox-item" + (item.read ? " is-read" : " is-unread") + (compact ? " is-compact" : "");
    row.href = item.link || "/notifications";
    row.dataset.nid = String(item.id);

    const dot = document.createElement("span");
    dot.className = "dm-inbox-dot " + meta.cls;
    dot.setAttribute("aria-hidden", "true");

    const main = document.createElement("div");
    main.className = "dm-inbox-main";

    const top = document.createElement("div");
    top.className = "dm-inbox-top";
    const title = document.createElement("strong");
    title.textContent = item.title || item.event_label || "系统通知";
    const stamp = document.createElement("time");
    stamp.textContent = item.time || "";
    top.append(title, stamp);

    const body = document.createElement("p");
    body.className = "dm-inbox-msg";
    body.textContent = (item.message || "").replace(/\s+/g, " ").trim();

    main.append(top, body);
    row.append(dot, main);

    row.addEventListener("click", e => {
      if (!item.read) {
        item.read = true;
        state.unread = Math.max(0, state.unread - 1);
        syncBadges();
        row.classList.remove("is-unread");
        row.classList.add("is-read");
        const fd = new URLSearchParams({ csrf: getCsrf(), id: String(item.id) });
        if (navigator.sendBeacon) {
          navigator.sendBeacon("/notifications/inbox/read", fd);
        } else {
          fetch("/notifications/inbox/read", { method: "POST", body: fd, keepalive: true }).catch(() => {});
        }
      }
      if (item.link === location.pathname) {
        e.preventDefault();
        closePopover();
        renderDashboardCard();
      }
    });
    return row;
  };

  const renderDashboardCard = () => {
    const listEl = document.getElementById("dash-inbox-list");
    const countEl = document.getElementById("dash-inbox-count");
    const readAllBtn = document.getElementById("dash-inbox-read-all");
    if (!listEl) return;
    if (countEl) {
      countEl.textContent = state.unread > 0 ? `${state.unread} 条未读` : (state.items.length ? `近 ${state.items.length} 条` : "暂无未读");
      countEl.classList.toggle("has-unread", state.unread > 0);
    }
    if (readAllBtn) readAllBtn.hidden = state.unread <= 0;
    listEl.replaceChildren();
    const visible = state.items.slice(0, 6);
    if (!visible.length) {
      const empty = document.createElement("div");
      empty.className = "dm-inbox-empty";
      empty.innerHTML = '<span>暂无站内系统通知 · 镜像更新、空间清理、备份与主机异常告警触发后将自动显示在这里。</span><a href="/notifications">管理通知订阅 ↗</a>';
      listEl.appendChild(empty);
      return;
    }
    for (const item of visible) {
      listEl.appendChild(buildItemRow(item, true));
    }
  };

  const renderPopoverList = () => {
    if (!popover) return;
    const listEl = popover.querySelector(".dm-inbox-list");
    const subEl = popover.querySelector(".dm-inbox-sub");
    const readAllBtn = popover.querySelector('[data-inbox-action="read-all"]');
    const clearBtn = popover.querySelector('[data-inbox-action="clear-read"]');
    if (subEl) {
      subEl.textContent = state.unread > 0 ? `${state.unread} 条未读` : "全部已读";
    }
    if (readAllBtn) readAllBtn.disabled = state.unread <= 0;
    const hasRead = state.items.some(i => i.read);
    if (clearBtn) clearBtn.disabled = !hasRead;
    for (const tab of popover.querySelectorAll("[data-inbox-filter]")) {
      tab.setAttribute("aria-pressed", String(tab.dataset.inboxFilter === state.filter));
    }
    const filtered = state.filter === "unread" ? state.items.filter(i => !i.read) : state.items;
    listEl.replaceChildren();
    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.className = "dm-inbox-empty";
      empty.textContent = state.filter === "unread" ? "没有未读的系统通知" : "暂无系统通知 · 镜像更新、清理或告警将在此展示";
      listEl.appendChild(empty);
      return;
    }
    for (const item of filtered) {
      listEl.appendChild(buildItemRow(item, false));
    }
  };

  const ensurePopover = () => {
    if (popover) return popover;
    popover = document.createElement("section");
    popover.id = "dm-inbox-popover";
    popover.className = "dm-inbox-popover";
    popover.setAttribute("role", "dialog");
    popover.setAttribute("aria-label", "站内系统通知");
    popover.hidden = true;
    popover.innerHTML = `
      <header class="dm-inbox-pop-head">
        <div><strong>系统通知</strong><span class="dm-inbox-sub"></span></div>
        <div class="dm-inbox-pop-actions">
          <button type="button" data-inbox-action="read-all">全部已读</button>
          <button type="button" data-inbox-action="clear-read">清空已读</button>
        </div>
      </header>
      <div class="dm-inbox-tabs" role="group" aria-label="通知筛选">
        <button type="button" data-inbox-filter="all" aria-pressed="true">全部</button>
        <button type="button" data-inbox-filter="unread" aria-pressed="false">仅未读</button>
        <a href="/notifications" class="dm-inbox-settings-link">通知渠道设置 ⚙</a>
      </div>
      <div class="dm-inbox-list"></div>
    `;
    document.body.appendChild(popover);

    popover.addEventListener("click", async e => {
      const filterBtn = e.target.closest("[data-inbox-filter]");
      if (filterBtn) {
        state.filter = filterBtn.dataset.inboxFilter;
        renderPopoverList();
        return;
      }
      const actBtn = e.target.closest("[data-inbox-action]");
      if (!actBtn) return;
      const act = actBtn.dataset.inboxAction;
      if (act === "read-all") {
        const res = await postAction("/notifications/inbox/read");
        if (res && res.ok) {
          state.unread = 0;
          state.items.forEach(i => { i.read = true; });
          syncBadges();
          renderPopoverList();
          renderDashboardCard();
        }
      } else if (act === "clear-read") {
        const res = await postAction("/notifications/inbox/clear");
        if (res && res.ok) {
          state.items = state.items.filter(i => !i.read);
          state.unread = res.unread ?? state.items.length;
          syncBadges();
          renderPopoverList();
          renderDashboardCard();
        }
      }
    });
    return popover;
  };

  const positionPopover = trigger => {
    if (!popover || !trigger) return;
    const rect = trigger.getBoundingClientRect();
    const popW = Math.min(390, window.innerWidth - 20);
    let left = rect.right - popW;
    if (left < 10) left = 10;
    if (left + popW > window.innerWidth - 10) left = window.innerWidth - popW - 10;
    const top = Math.min(window.innerHeight - 160, rect.bottom + 8);
    popover.style.width = popW + "px";
    popover.style.left = left + "px";
    popover.style.top = top + "px";
  };

  const closePopover = () => {
    if (!popover || popover.hidden) return;
    popover.hidden = true;
    if (activeTrigger) {
      activeTrigger.setAttribute("aria-expanded", "false");
      activeTrigger = null;
    }
  };

  const fetchInbox = async () => {
    try {
      const res = await fetch("/notifications/inbox?limit=25", { headers: { "X-Requested-With": "XMLHttpRequest" } });
      if (!res.ok) return;
      const data = await res.json();
      if (!data || !data.ok) return;
      state.items = Array.isArray(data.items) ? data.items : [];
      state.unread = Number(data.unread || 0);
      state.enabled = data.enabled !== false;
      state.loaded = true;
      syncBadges();
      renderDashboardCard();
      if (popover && !popover.hidden) renderPopoverList();
    } catch {}
  };

  document.addEventListener("click", e => {
    const trigger = e.target.closest("[data-inbox-toggle]");
    if (trigger) {
      e.preventDefault();
      e.stopPropagation();
      const pop = ensurePopover();
      if (!pop.hidden && activeTrigger === trigger) {
        closePopover();
        return;
      }
      if (activeTrigger) activeTrigger.setAttribute("aria-expanded", "false");
      activeTrigger = trigger;
      trigger.setAttribute("aria-expanded", "true");
      pop.hidden = false;
      positionPopover(trigger);
      renderPopoverList();
      fetchInbox();
      return;
    }
    if (popover && !popover.hidden && !popover.contains(e.target)) {
      closePopover();
    }
  });

  document.addEventListener("keydown", e => {
    if (e.key === "Escape") closePopover();
  });
  window.addEventListener("resize", () => {
    if (popover && !popover.hidden && activeTrigger) positionPopover(activeTrigger);
  });

  document.getElementById("dash-inbox-read-all")?.addEventListener("click", async () => {
    const res = await postAction("/notifications/inbox/read");
    if (res && res.ok) {
      state.unread = 0;
      state.items.forEach(i => { i.read = true; });
      syncBadges();
      renderDashboardCard();
      if (popover && !popover.hidden) renderPopoverList();
    }
  });

  window.dmInboxRefresh = fetchInbox;
  fetchInbox();
  setInterval(() => {
    if (!document.hidden) fetchInbox();
  }, 45000);
})();
