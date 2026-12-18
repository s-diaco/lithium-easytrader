/* Lithium dashboard — tiny vanilla controller (no framework, no build step).
   Works with htmx for server-rendered partial swaps; CSP-safe (no eval, no inline styles). */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const root = document.documentElement;
  const S = (() => {
    try { return JSON.parse($("#ui-strings").textContent || "{}"); } catch { return {}; }
  })();
  const t = (key, vars) => {
    let s = S[key] || key;
    if (vars) for (const [k, v] of Object.entries(vars)) s = s.split(`{${k}}`).join(String(v));
    return s;
  };
  const csrf = (() => {
    try { return JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || ""; }
    catch { return ""; }
  })();
  const isApp = document.body.classList.contains("app");
  const fmtInt = new Intl.NumberFormat("en-US");

  /* ---------------------------------------------------------------- Toasts */
  const toastBox = $("#toasts");
  const ICON = { success: "check-circle", warning: "alert", error: "x-circle", info: "info" };

  function svgIcon(name) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("class", "i");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(ns, "use");
    use.setAttribute("href", `#i-${name}`);
    svg.appendChild(use);
    return svg;
  }

  function decorateToast(el) {
    if (el.dataset.ready) return;
    el.dataset.ready = "1";
    const x = document.createElement("button");
    x.type = "button";
    x.className = "ib ib-sm toast-x";
    x.setAttribute("aria-label", t("dismiss"));
    x.appendChild(svgIcon("x"));
    x.addEventListener("click", () => dismissToast(el));
    el.appendChild(x);
    const ms = el.classList.contains("toast--error") ? 12000 : 6500;
    setTimeout(() => dismissToast(el), ms);
  }

  function dismissToast(el) {
    if (!el.isConnected) return;
    el.classList.add("is-out");
    setTimeout(() => el.remove(), 220);
  }

  function toast(kind, message) {
    const el = document.createElement("div");
    el.className = `toast toast--${kind}`;
    el.setAttribute("role", kind === "error" ? "alert" : "status");
    el.appendChild(svgIcon(ICON[kind] || "info"));
    const p = document.createElement("p");
    p.textContent = message;
    el.appendChild(p);
    toastBox.appendChild(el);
  }

  if (toastBox) {
    new MutationObserver(() => $$(".toast", toastBox).forEach(decorateToast))
      .observe(toastBox, { childList: true });
  }

  /* ---------------------------------------------------------------- Tooltip */
  const tip = $("#tip");
  let tipTarget = null;
  let tipTimer = 0;

  function placeTip(el) {
    const r = el.getBoundingClientRect();
    const tw = tip.offsetWidth;
    const th = tip.offsetHeight;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const gap = 9;
    const rtl = root.dir === "rtl";
    let x;
    let y;
    if (el.dataset.tipSide === "end" && vw > 860) {
      x = rtl ? r.left - tw - gap - 4 : r.right + gap + 4;
      y = r.top + r.height / 2 - th / 2;
    } else {
      x = r.left + r.width / 2 - tw / 2;
      y = r.top - th - gap;
      if (y < 8) y = r.bottom + gap;
    }
    x = Math.max(8, Math.min(x, vw - tw - 8));
    y = Math.max(8, Math.min(y, vh - th - 8));
    tip.style.left = `${Math.round(x)}px`;
    tip.style.top = `${Math.round(y)}px`;
  }

  function showTip(el) {
    const text = el.dataset.tip;
    if (!text || !tip) return;
    tipTarget = el;
    tip.textContent = text;
    tip.hidden = false;
    placeTip(el);
    requestAnimationFrame(() => tip.classList.add("is-on"));
  }

  function hideTip() {
    clearTimeout(tipTimer);
    tipTarget = null;
    if (!tip) return;
    tip.classList.remove("is-on");
    tip.hidden = true;
  }

  document.addEventListener("pointerover", (e) => {
    if (e.pointerType === "touch") return;
    const el = e.target.closest("[data-tip]");
    if (!el || el === tipTarget) return;
    clearTimeout(tipTimer);
    if (tipTarget) { showTip(el); return; }
    tipTimer = setTimeout(() => showTip(el), 280);
  });
  document.addEventListener("pointerout", (e) => {
    const el = e.target.closest("[data-tip]");
    if (!el) return;
    if (e.relatedTarget && el.contains(e.relatedTarget)) return;
    hideTip();
  });
  document.addEventListener("focusin", (e) => {
    const el = e.target.closest("[data-tip]");
    if (el && el.matches(":focus-visible")) showTip(el);
  });
  document.addEventListener("focusout", hideTip);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideTip(); });
  window.addEventListener("scroll", hideTip, { passive: true, capture: true });

  /* ---------------------------------------------------------------- Theme */
  function syncThemeButton() {
    const btn = $("#theme-toggle");
    if (!btn) return;
    const label = root.dataset.theme === "dark" ? t("theme_to_light") : t("theme_to_dark");
    btn.dataset.tip = label;
    btn.setAttribute("aria-label", label);
  }
  $("#theme-toggle")?.addEventListener("click", () => {
    const next = root.dataset.theme === "dark" ? "light" : "dark";
    root.dataset.theme = next;
    document.cookie = `le_theme=${next}; path=/; max-age=31536000; samesite=lax`;
    const meta = $('meta[name="theme-color"]');
    if (meta) meta.content = next === "dark" ? "#0b0c14" : "#f3f4f9";
    syncThemeButton();
    if (tipTarget) showTip(tipTarget);
  });

  /* ---------------------------------------------------------------- Small helpers */
  document.addEventListener("click", (e) => {
    const reveal = e.target.closest("[data-reveal]");
    if (reveal) {
      const input = document.getElementById(reveal.dataset.reveal);
      if (input) input.type = input.type === "password" ? "text" : "password";
    }
    const refresh = e.target.closest("[data-refresh]");
    if (refresh && window.htmx) htmx.trigger(refresh.dataset.refresh, "refresh");
  });
  document.addEventListener("change", (e) => {
    const input = e.target;
    if (input.matches(".file-pick input[type=file]")) {
      const label = input.closest(".file-pick").querySelector("[data-file-label]");
      if (label) label.textContent = input.files[0] ? input.files[0].name : t("no_file");
    }
  });

  if (!isApp) return; // login page needs nothing else

  /* ---------------------------------------------------------------- Panels */
  const panels = $$(".panel");
  let current = "orders";

  function showPanel(name, { focus = false } = {}) {
    const panel = document.getElementById(`panel-${name}`);
    if (!panel) return;
    current = name;
    panels.forEach((p) => { p.hidden = p !== panel; });
    $$(".rail-btn[data-panel]").forEach((b) => {
      b.setAttribute("aria-selected", String(b.dataset.panel === name));
    });
    $("#page-title").textContent = panel.dataset.title;
    $("#page-sub").textContent = panel.dataset.sub;
    document.title = `${panel.dataset.title} · ${document.title.split(" · ").pop()}`;
    hideTip();
    if (name === "orders") refresh("#orders-region");
    if (name === "activity") refresh("#logs-region");
    if (focus) $("#main").focus({ preventScroll: true });
  }

  function fromHash() {
    const name = location.hash.slice(1);
    if (document.getElementById(`panel-${name}`)) showPanel(name, { focus: true });
  }
  window.addEventListener("hashchange", fromHash);
  if (location.hash) fromHash();

  /* ---------------------------------------------------------------- Clock & countdown */
  let offset = 0; // server_ms - client_ms
  function syncServerClock(ms) {
    const n = Number(ms);
    if (Number.isFinite(n) && n > 0) offset = n - Date.now();
  }
  syncServerClock(document.body.dataset.serverMs);

  const tehran = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Tehran", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const pad = (n) => String(n).padStart(2, "0");
  let countdownFired = false;

  function tick() {
    const now = Date.now() + offset;
    const clock = $("[data-clock]");
    if (clock) clock.textContent = tehran.format(now);
    const cd = $("[data-countdown]");
    if (cd) {
      const diff = Number(cd.dataset.countdown) - now;
      const out = $("[data-countdown-text]", cd);
      if (diff <= 0) {
        out.textContent = "00:00:00";
        if (!countdownFired) { countdownFired = true; setTimeout(() => refresh("#status-strip"), 1500); }
      } else {
        countdownFired = false;
        const s = Math.floor(diff / 1000);
        const d = Math.floor(s / 86400);
        const hms = `${pad(Math.floor((s % 86400) / 3600))}:${pad(Math.floor((s % 3600) / 60))}:${pad(s % 60)}`;
        out.textContent = d ? `${d}d ${hms}` : hms;
      }
      cd.classList.toggle("is-soon", diff > 0 && diff < 60000);
    }
  }
  tick();
  setInterval(tick, 250);

  /* ---------------------------------------------------------------- Polling (visible tab only) */
  function refresh(sel) {
    if (window.htmx && document.querySelector(sel)) htmx.trigger(sel, "refresh");
  }
  const visible = () => document.visibilityState === "visible";
  setInterval(() => { if (visible()) refresh("#status-strip"); }, 15000);
  setInterval(() => {
    if (visible() && current === "orders" && !$("#orders-region .htmx-request")) refresh("#orders-region");
  }, 10000);
  setInterval(() => {
    if (visible() && current === "activity" && !$("#logs-region.htmx-request")) refresh("#logs-region");
  }, 20000);
  document.addEventListener("visibilitychange", () => { if (visible()) refresh("#status-strip"); });

  /* ---------------------------------------------------------------- Orders filter */
  const search = $("#order-search");
  let filter = "all";
  function setFilter(next) {
    filter = next || "all";
    $$("#order-filter [data-filter]").forEach((x) => x.setAttribute("aria-checked", String(x.dataset.filter === filter)));
    $$("#orders-region [data-stat-filter]").forEach((x) => x.classList.toggle("is-active", x.dataset.statFilter === filter && filter !== "all"));
    applyFilter();
  }
  function applyFilter() {
    const q = (search?.value || "").trim().toLowerCase();
    const rows = $$("#orders-region tbody tr");
    let shown = 0;
    rows.forEach((r) => {
      const ok = (filter === "all" || r.dataset.group === filter) && (!q || r.dataset.search.includes(q));
      r.hidden = !ok;
      if (ok) shown += 1;
    });
    $$("#orders-region [data-stat-filter]").forEach((x) => x.classList.toggle("is-active", x.dataset.statFilter === filter && filter !== "all"));
    const empty = $("#orders-region .empty-filter");
    if (empty) empty.hidden = !rows.length || shown > 0;
  }
  search?.addEventListener("input", applyFilter);
  $("#order-filter")?.addEventListener("click", (e) => {
    const b = e.target.closest("[data-filter]");
    if (b) setFilter(b.dataset.filter);
  });
  document.addEventListener("click", (e) => {
    const stat = e.target.closest("[data-stat-filter]");
    if (stat) setFilter(stat.dataset.statFilter === filter ? "all" : stat.dataset.statFilter);
  });

  /* ---------------------------------------------------------------- Activity filter */
  const actSearch = $("#activity-search");
  const actUser = $("#activity-user");
  const actEvent = $("#activity-event");
  const actFrom = $("#activity-from");
  const actTo = $("#activity-to");
  const actClear = $("#activity-clear");
  const actExport = $("#activity-export");
  let actLevel = "";
  let actTimer = 0;
  let resetLogsScroll = false;

  function activityQueryParams() {
    const params = new URLSearchParams();
    const q = (actSearch?.value || "").trim();
    const userVal = actUser?.value || "";
    const eventVal = actEvent?.value || "";
    const fromVal = actFrom?.value || "";
    const toVal = actTo?.value || "";
    if (q) params.set("q", q);
    if (actLevel) params.set("level", actLevel);
    if (userVal) params.set("user", userVal);
    if (eventVal) params.set("event", eventVal);
    if (fromVal) params.set("date_from", fromVal);
    if (toVal) params.set("date_to", toVal);
    return params;
  }

  function syncActivityControls() {
    const params = activityQueryParams();
    const qs = params.toString();
    const active = qs.length > 0;
    if (actClear) actClear.hidden = !active;
    if (actExport) {
      actExport.href = active ? `/activity/export?${qs}` : "/activity/export";
      const label = t(active ? "export_activity_filtered" : "export_activity");
      actExport.dataset.tip = label;
      actExport.setAttribute("aria-label", label);
    }
  }

  function triggerActivityRefresh({ debounce = false } = {}) {
    syncActivityControls();
    clearTimeout(actTimer);
    const run = () => {
      resetLogsScroll = true;
      refresh("#logs-region");
    };
    if (debounce) actTimer = setTimeout(run, 250);
    else run();
  }

  function syncSelectOptions(selectEl, items, defaultLabel) {
    if (!selectEl) return;
    const currentOpts = Array.from(selectEl.options).slice(1).map((o) => `${o.value}\0${o.textContent}`);
    const nextOpts = items.map((it) => (typeof it === "string" ? `${it}\0${it}` : `${it.value}\0${it.label}`));
    if (currentOpts.length === nextOpts.length && currentOpts.every((v, i) => v === nextOpts[i])) return;
    const prev = selectEl.value;
    selectEl.textContent = "";
    const defOpt = document.createElement("option");
    defOpt.value = "";
    defOpt.textContent = defaultLabel;
    selectEl.appendChild(defOpt);
    for (const item of items) {
      const opt = document.createElement("option");
      if (typeof item === "string") {
        opt.value = item;
        opt.textContent = item;
      } else {
        opt.value = String(item.value);
        opt.textContent = String(item.label);
        if (item.dir) opt.setAttribute("dir", item.dir);
      }
      selectEl.appendChild(opt);
    }
    if (prev && Array.from(selectEl.options).some((o) => o.value === prev)) {
      selectEl.value = prev;
    } else {
      selectEl.value = "";
    }
  }

  function syncActivityMeta(logsRegion) {
    const partial = $('[data-partial="logs"]', logsRegion);
    if (!partial) return;
    const shown = Number(partial.dataset.shown);
    const total = Number(partial.dataset.total);
    const countEl = $("#activity-count");
    if (countEl && Number.isFinite(shown) && Number.isFinite(total)) {
      const truncated = total > shown;
      countEl.textContent = truncated ? `${fmtInt.format(shown)} / ${fmtInt.format(total)}` : fmtInt.format(total);
      if (truncated) {
        countEl.dataset.tip = t("activity_showing_tip", {
          shown: fmtInt.format(shown),
          total: fmtInt.format(total),
        });
        countEl.setAttribute("tabindex", "0");
      } else {
        delete countEl.dataset.tip;
        countEl.removeAttribute("tabindex");
      }
    }
    if (actEvent && partial.dataset.events) {
      try {
        const events = JSON.parse(partial.dataset.events);
        syncSelectOptions(actEvent, events, t("activity_all_events"));
      } catch { /* ignore malformed */ }
    }
    if (actUser && partial.dataset.users) {
      try {
        const users = JSON.parse(partial.dataset.users);
        const items = [{ value: "system", label: t("log_system") }].concat(
          users.map((u) => ({ value: String(u.id), label: u.username, dir: "ltr" }))
        );
        syncSelectOptions(actUser, items, t("activity_all_users"));
      } catch { /* ignore malformed */ }
    }
    syncActivityControls();
  }

  actSearch?.addEventListener("input", () => triggerActivityRefresh({ debounce: true }));
  $("#activity-level")?.addEventListener("click", (e) => {
    const b = e.target.closest("[data-level]");
    if (!b) return;
    actLevel = b.dataset.level || "";
    $$("#activity-level [data-level]").forEach((x) => x.setAttribute("aria-checked", String(x.dataset.level === actLevel)));
    triggerActivityRefresh();
  });
  [actUser, actEvent, actFrom, actTo].forEach((el) => {
    el?.addEventListener("change", () => triggerActivityRefresh());
  });
  actClear?.addEventListener("click", () => {
    hideTip();
    if (actSearch) actSearch.value = "";
    actLevel = "";
    $$("#activity-level [data-level]").forEach((x) => x.setAttribute("aria-checked", String(x.dataset.level === "")));
    if (actUser) actUser.value = "";
    if (actEvent) actEvent.value = "";
    if (actFrom) actFrom.value = "";
    if (actTo) actTo.value = "";
    triggerActivityRefresh();
  });
  syncActivityControls();

  /* ---------------------------------------------------------------- Order form */
  const form = $("#order-form");
  const f = (name) => form?.elements.namedItem(name);
  const defaultWhen = f("execute_at")?.value || "";
  const defaultCap = Number(document.body.dataset.cap) || 0;

  function updatePreview() {
    if (!form) return;
    const side = form.querySelector("input[name=side]:checked")?.value || "buy";
    const qty = Number(f("quantity").value) || 0;
    const price = Number(f("price").value) || 0;
    const total = qty * price;
    const cap = Number(f("max_total_value").value) || defaultCap;
    $("#pv-side").dataset.side = side;
    const lbl = $("#pv-side-label");
    lbl.textContent = lbl.dataset[side];
    $("#pv-symbol").textContent = f("symbol").value.trim() || "—";
    $("#pv-qty").textContent = fmtInt.format(qty);
    $("#pv-price").textContent = fmtInt.format(price);
    $("#pv-total").textContent = fmtInt.format(total);
    $("#pv-cap").hidden = !(cap && total > cap);
    const when = f("execute_at").value;
    $("#pv-when").textContent = when ? when.replace("T", " ") : "—";
  }

  function setFormMode(edit, id) {
    form.classList.toggle("is-edit", edit);
    $("#order-form-title").textContent = edit ? `${t("form_edit")} · ${id}` : t("form_new");
    $("#order-submit span").textContent = edit ? t("f_update") : t("f_submit");
    f("order_id").readOnly = edit;
  }

  function clearForm() {
    if (!form) return;
    form.reset();
    f("execute_at").value = defaultWhen;
    $("details.more", form).open = false;
    setFormMode(false);
    updatePreview();
  }

  function editOrder(data) {
    clearForm();
    for (const key of ["order_id", "symbol", "quantity", "price", "execute_at", "notes"]) {
      if (data[key] != null) f(key).value = data[key];
    }
    form.querySelector(`input[name=side][value=${data.side === "sell" ? "sell" : "buy"}]`).checked = true;
    f("enabled").checked = !!data.enabled;
    f("dry_run").checked = !!data.dry_run;
    const adv = { max_total_value: data.max_total_value, retry_max_attempts: data.retry_max_attempts,
      retry_window_ms: data.retry_window_ms, retry_interval_ms: data.retry_interval_ms };
    for (const [k, v] of Object.entries(adv)) if (v != null) f(k).value = v;
    $("details.more", form).open = data.retry_max_attempts > 1;
    setFormMode(true, data.order_id);
    updatePreview();
    location.hash = "#new";
    setTimeout(() => f("symbol").focus(), 50);
  }

  if (form) {
    form.addEventListener("input", updatePreview);
    form.addEventListener("change", updatePreview);
    $("#order-form-clear").addEventListener("click", clearForm);
    updatePreview();
  }
  document.addEventListener("click", (e) => {
    const edit = e.target.closest("[data-edit]");
    if (edit) {
      try { editOrder(JSON.parse(edit.dataset.edit)); } catch { /* ignore malformed */ }
    }
    if (e.target.closest("[data-new-order]") && form?.classList.contains("is-edit")) clearForm();
  });

  /* ---------------------------------------------------------------- htmx integration & scroll preservation */
  const textOf = (html) => {
    const d = document.createElement("div");
    d.innerHTML = html;
    return (d.textContent || "").trim();
  };
  const savedScroll = new WeakMap();

  function captureScroll(scroller) {
    const sr = scroller.getBoundingClientRect();
    const thead = $("thead", scroller);
    const visTop = thead ? thead.getBoundingClientRect().bottom : sr.top;
    let anchorKey = null;
    let anchorOff = 0;
    for (const tr of $$("tbody > tr", scroller)) {
      if (tr.hidden) continue;
      const r = tr.getBoundingClientRect();
      if (r.bottom > visTop + 1) {
        anchorKey = tr.dataset.rowKey || null;
        anchorOff = r.top - sr.top;
        break;
      }
    }
    return { x: scroller.scrollLeft, y: scroller.scrollTop, anchorKey, anchorOff };
  }

  document.body.addEventListener("htmx:configRequest", (e) => {
    if (e.detail.elt?.id !== "logs-region") return;
    for (const [k, v] of activityQueryParams().entries()) {
      e.detail.parameters[k] = v;
    }
  });

  document.body.addEventListener("htmx:beforeSwap", (e) => {
    hideTip();
    const xhr = e.detail.xhr;
    const target = e.detail.target;
    if (target) {
      if (target.id === "logs-region" && resetLogsScroll) {
        savedScroll.delete(target);
      } else {
        const scroller = target.classList?.contains("scroll-x") ? target : $(".scroll-x", target);
        if (scroller) savedScroll.set(target, captureScroll(scroller));
      }
    }
    if (xhr.status < 400) return;
    if (xhr.status === 401) { location.href = "/login"; return; }
    if (xhr.responseText.includes("data-partial=")) {
      e.detail.shouldSwap = true;
      e.detail.isError = false;
    } else {
      e.detail.shouldSwap = false;
      let msg = xhr.responseText;
      try { msg = JSON.parse(msg).detail; } catch { msg = textOf(msg); }
      toast("error", typeof msg === "string" && msg ? msg : t("net_error"));
    }
  });
  document.body.addEventListener("htmx:sendError", () => toast("error", t("net_error")));

  document.body.addEventListener("htmx:afterSwap", (e) => {
    const target = e.detail.target;
    if (target.id === "orders-region") applyFilter();
    if (target.id === "logs-region") {
      syncActivityMeta(target);
      if (resetLogsScroll) {
        resetLogsScroll = false;
        target.scrollTop = 0;
      }
    }
    const prev = savedScroll.get(target);
    if (prev) {
      const scroller = target.classList?.contains("scroll-x") ? target : $(".scroll-x", target);
      if (scroller) {
        scroller.scrollLeft = prev.x;
        scroller.scrollTop = prev.y;
        if (prev.anchorKey && prev.y > 0) {
          const anchor = $(`tbody > tr[data-row-key="${CSS.escape(prev.anchorKey)}"]`, scroller);
          if (anchor && !anchor.hidden) {
            const delta = (anchor.getBoundingClientRect().top - scroller.getBoundingClientRect().top) - prev.anchorOff;
            if (Math.abs(delta) > 0.5) scroller.scrollTop += delta;
          }
        }
      }
      savedScroll.delete(target);
    }
    const chips = target.id === "status-strip" && $(".chips", target);
    if (chips) syncServerClock(chips.dataset.serverMs);
    tick();
  });

  document.body.addEventListener("htmx:afterRequest", (e) => {
    const elt = e.detail.elt;
    const ok = e.detail.xhr && e.detail.xhr.status >= 200 && e.detail.xhr.status < 300;
    if (elt === form && ok) {
      const id = f("order_id").value.trim();
      clearForm();
      location.hash = "#orders";
      requestAnimationFrame(() => {
        const row = (id && $(`#orders-region tr[data-row-key="${CSS.escape(id)}"]`)) || $("#orders-region tbody tr");
        row?.classList.add("flash-row");
      });
    }
    if (elt.id === "user-form" && ok) elt.reset();
    if (elt.id === "import-form") elt.reset();
  });

  /* ---------------------------------------------------------------- Confirm dialog */
  const confirmDlg = $("#confirm-dialog");
  function askConfirm(question) {
    return new Promise((resolve) => {
      $("#confirm-text").textContent = question;
      confirmDlg.returnValue = "";
      confirmDlg.showModal();
      $("#confirm-ok").focus();
      confirmDlg.addEventListener("close", () => resolve(confirmDlg.returnValue === "ok"), { once: true });
    });
  }
  document.body.addEventListener("htmx:confirm", (e) => {
    if (!e.detail.question || !confirmDlg) return;
    e.preventDefault();
    askConfirm(e.detail.question).then((yes) => { if (yes) e.detail.issueRequest(true); });
  });

  /* ---------------------------------------------------------------- Reset password modal */
  const resetDlg = $("#reset-pw-dialog");
  const resetForm = $("#reset-pw-form");
  let resetUrl = "";
  if (resetDlg && resetForm) {
    document.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-reset-pw]");
      if (!btn) return;
      resetUrl = btn.dataset.resetPw;
      $("#reset-pw-user").textContent = btn.dataset.resetUser || "";
      resetForm.reset();
      resetDlg.showModal();
      $("#reset-pw-input").focus();
    });
    $("#reset-pw-cancel").addEventListener("click", () => resetDlg.close());
    resetForm.addEventListener("submit", (e) => {
      e.preventDefault();
      if (!resetUrl || !window.htmx) return;
      const pw = $("#reset-pw-input").value;
      if (!pw) return;
      htmx.ajax("POST", resetUrl, { target: "#users-region", values: { new_password: pw } });
      resetForm.reset();
      resetDlg.close();
    });
  }

  /* ---------------------------------------------------------------- Live EasyTrader login */
  const live = {
    dlg: $("#live-dialog"),
    canvas: $("#live-canvas"),
    ws: null,
    done: false,
    w: 1280,
    h: 800,
  };
  const ctx = live.canvas?.getContext("2d");
  const ALLOWED_KEYS = new Set(["Enter", "Backspace", "Tab", "Delete", "ArrowLeft", "ArrowRight",
    "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"]);
  const STATE_TEXT = {
    loading: "live_loading", login_page: "live_login_page", auth_callback: "live_callback",
    authenticated: "live_auth", saving: "live_saving",
  };

  function liveStatus(text) { $("#live-status").textContent = text; }
  function liveOverlay(text) {
    const o = $("#live-overlay");
    if (text == null) { o.hidden = true; return; }
    $("#live-overlay-text").textContent = text;
    o.hidden = false;
  }
  function send(msg) {
    if (live.ws && live.ws.readyState === WebSocket.OPEN) live.ws.send(JSON.stringify(msg));
  }
  function point(e) {
    const r = live.canvas.getBoundingClientRect();
    return {
      x: Math.round(((e.clientX - r.left) / r.width) * live.w),
      y: Math.round(((e.clientY - r.top) / r.height) * live.h),
    };
  }

  function finishLive(kind, message) {
    live.done = true;
    if (message) toast(kind, message);
    try { live.ws?.close(); } catch { /* ignore */ }
    live.ws = null;
    if (live.dlg.open) live.dlg.close();
    refresh("#status-strip");
  }

  async function startLive() {
    if (live.ws) return;
    live.done = false;
    liveStatus(t("live_connecting"));
    liveOverlay(t("live_connecting"));
    $("#live-timer").textContent = "--:--";
    ctx.clearRect(0, 0, live.canvas.width, live.canvas.height);
    live.dlg.showModal();
    let info;
    try {
      const res = await fetch("/session/interactive/start", {
        method: "POST",
        headers: { "X-CSRF-Token": csrf, Accept: "application/json" },
        credentials: "same-origin",
      });
      info = await res.json().catch(() => ({}));
      if (!res.ok) { finishLive("warning", info.detail || t("interactive_err_start_failed")); return; }
    } catch {
      finishLive("error", t("net_error"));
      return;
    }
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}${info.ws_path}`);
    ws.binaryType = "blob";
    live.ws = ws;

    ws.addEventListener("message", async (ev) => {
      if (typeof ev.data !== "string") {
        try {
          const bmp = await createImageBitmap(ev.data);
          ctx.drawImage(bmp, 0, 0, live.canvas.width, live.canvas.height);
          bmp.close();
          if (!$("#live-overlay").hidden && !live.done) liveOverlay(null);
        } catch { /* skip bad frame */ }
        return;
      }
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      switch (msg.type) {
        case "ready":
          live.w = msg.width || 1280;
          live.h = msg.height || 800;
          live.canvas.width = live.w;
          live.canvas.height = live.h;
          liveStatus(t("live_loading"));
          live.canvas.focus();
          break;
        case "status":
          if (STATE_TEXT[msg.state]) liveStatus(t(STATE_TEXT[msg.state]));
          if (msg.state === "saving") liveOverlay(t("live_saving"));
          if (typeof msg.remaining_seconds === "number") {
            const s = msg.remaining_seconds;
            $("#live-timer").textContent = `${pad(Math.floor(s / 60))}:${pad(s % 60)}`;
          }
          break;
        case "warning":
          toast("warning", t("live_still_login"));
          break;
        case "saved":
          finishLive("success", t("live_saved", { n: msg.cookies }));
          break;
        case "error":
          if (msg.code === "navigation_failed" || msg.code === "save_failed") {
            toast("error", t("live_error", { msg: msg.message || msg.code }));
            liveOverlay(null);
          } else {
            finishLive("error", t("live_error", { msg: msg.message || msg.code }));
          }
          break;
        case "closed": {
          const key = { timeout: "live_closed_timeout", idle_timeout: "live_closed_idle",
            preempted: "live_closed_preempted" }[msg.reason] || "live_closed";
          finishLive("warning", t(key));
          break;
        }
        default:
          break;
      }
    });
    ws.addEventListener("close", () => {
      if (!live.done) finishLive("warning", t("live_closed"));
    });
  }

  function cancelLive() {
    if (live.done) return;
    send({ type: "cancel" });
    live.done = true;
    fetch("/session/interactive/cancel", {
      method: "POST", headers: { "X-CSRF-Token": csrf, Accept: "application/json" }, credentials: "same-origin",
    }).catch(() => {});
    finishLive();
  }

  if (live.dlg && ctx) {
    $("#live-start").addEventListener("click", startLive);
    $("#live-close").addEventListener("click", cancelLive);
    $("#live-reload").addEventListener("click", () => send({ type: "reload" }));
    $("#live-save").addEventListener("click", () => send({ type: "save_now" }));
    live.dlg.addEventListener("cancel", (e) => { e.preventDefault(); cancelLive(); });

    const cv = live.canvas;
    const BTN = ["left", "middle", "right"];
    let lastMove = 0;
    cv.addEventListener("contextmenu", (e) => e.preventDefault());
    cv.addEventListener("mousedown", (e) => {
      cv.focus();
      send({ type: "mouse", action: "down", button: BTN[e.button] || "left", ...point(e) });
      e.preventDefault();
    });
    cv.addEventListener("mouseup", (e) => send({ type: "mouse", action: "up", button: BTN[e.button] || "left", ...point(e) }));
    cv.addEventListener("mousemove", (e) => {
      const now = performance.now();
      if (now - lastMove < 40) return;
      lastMove = now;
      send({ type: "mouse", action: "move", ...point(e) });
    });
    let wheelAcc = { x: 0, y: 0, timer: 0, pos: null };
    cv.addEventListener("wheel", (e) => {
      e.preventDefault();
      wheelAcc.x += e.deltaX;
      wheelAcc.y += e.deltaY;
      wheelAcc.pos = point(e);
      if (wheelAcc.timer) return;
      wheelAcc.timer = setTimeout(() => {
        send({ type: "wheel", deltaX: wheelAcc.x, deltaY: wheelAcc.y, ...wheelAcc.pos });
        wheelAcc = { x: 0, y: 0, timer: 0, pos: null };
      }, 60);
    }, { passive: false });
    cv.addEventListener("keydown", (e) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return; // let paste & shortcuts through
      if (ALLOWED_KEYS.has(e.key)) {
        send({ type: "key", key: e.key, action: "press" });
        e.preventDefault();
      } else if (e.key === " ") {
        send({ type: "key", key: " ", action: "press" });
        e.preventDefault();
      } else if (e.key.length === 1) {
        send({ type: "text", text: e.key });
        e.preventDefault();
      }
    });
    cv.addEventListener("paste", (e) => {
      const text = (e.clipboardData && e.clipboardData.getData("text")) || "";
      if (text) send({ type: "paste", text: text.slice(0, 512) });
      e.preventDefault();
    });
    document.addEventListener("paste", (e) => {
      if (!live.dlg.open || e.target === cv) return;
      const text = (e.clipboardData && e.clipboardData.getData("text")) || "";
      if (text) { send({ type: "paste", text: text.slice(0, 512) }); e.preventDefault(); }
    });
  }
})();
