/* ==========================================================================
   lithium-easytrader — Lightweight Zero-Dependency UI Controller
   ========================================================================== */
(() => {
  "use strict";

  const csrfToken = () =>
    document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  /* ------------------------------------------------------------------------
     1. Theme Toggle (Light / Dark)
     ------------------------------------------------------------------------ */
  function setTheme(nextTheme) {
    const clean = nextTheme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", clean);
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.setAttribute("content", clean);
    document.cookie = `le_theme=${clean}; path=/; max-age=31536000; samesite=lax`;

    document.querySelectorAll("[data-theme-toggle]").forEach((btn) => {
      const target = clean === "dark" ? "light" : "dark";
      const label =
        target === "light"
          ? btn.getAttribute("data-label-to-light") || "Switch to light theme"
          : btn.getAttribute("data-label-to-dark") || "Switch to dark theme";
      btn.setAttribute("data-theme-target", target);
      btn.setAttribute("aria-label", label);
      btn.setAttribute("data-tooltip", label);
    });
  }

  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-theme-toggle]");
    if (!btn) return;
    const target = btn.getAttribute("data-theme-target") || "dark";
    setTheme(target);
    hideTooltip();
  });

  /* ------------------------------------------------------------------------
     2. Language Auto-Submit
     ------------------------------------------------------------------------ */
  document.addEventListener("change", (e) => {
    const sel = e.target.closest("#lang-select");
    if (sel && sel.form) {
      sel.form.submit();
    }
  });

  /* ------------------------------------------------------------------------
     3. Accessible Floating Tooltip (#ui-tooltip)
     ------------------------------------------------------------------------ */
  const tooltipEl = document.getElementById("ui-tooltip");
  let tooltipTarget = null;

  function showTooltip(target) {
    if (!tooltipEl || !target) return;
    const text = (target.getAttribute("data-tooltip") || "").trim();
    if (!text) return;
    tooltipTarget = target;
    tooltipEl.textContent = text;
    tooltipEl.hidden = false;

    const tr = target.getBoundingClientRect();
    const tipRect = tooltipEl.getBoundingClientRect();
    const margin = 8;

    let top = tr.top - tipRect.height - margin;
    if (top < 6) {
      top = tr.bottom + margin;
    }
    let left = tr.left + tr.width / 2 - tipRect.width / 2;
    left = Math.max(8, Math.min(window.innerWidth - tipRect.width - 8, left));

    tooltipEl.style.top = `${Math.round(top)}px`;
    tooltipEl.style.left = `${Math.round(left)}px`;
  }

  function hideTooltip() {
    if (!tooltipEl) return;
    tooltipEl.hidden = true;
    tooltipTarget = null;
  }

  document.addEventListener("pointerover", (e) => {
    const el = e.target.closest("[data-tooltip]");
    if (el) showTooltip(el);
  });

  document.addEventListener("pointerout", (e) => {
    if (!tooltipTarget) return;
    const related = e.relatedTarget;
    if (!related || !tooltipTarget.contains(related)) {
      hideTooltip();
    }
  });

  document.addEventListener("focusin", (e) => {
    const el = e.target.closest("[data-tooltip]");
    if (el) showTooltip(el);
  });

  document.addEventListener("focusout", () => hideTooltip());
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") hideTooltip();
  });
  window.addEventListener("scroll", hideTooltip, { passive: true, capture: true });

  /* ------------------------------------------------------------------------
     4. Password Visibility Toggle
     ------------------------------------------------------------------------ */
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-password-toggle]");
    if (!btn) return;
    const input = document.getElementById(btn.getAttribute("data-password-toggle"));
    if (!input) return;
    const showing = input.type === "password";
    input.type = showing ? "text" : "password";
    btn.setAttribute("aria-pressed", showing ? "true" : "false");
    const nextLabel = showing
      ? btn.getAttribute("data-hide-label") || "Hide password"
      : btn.getAttribute("data-show-label") || "Show password";
    btn.setAttribute("aria-label", nextLabel);
    btn.setAttribute("data-tooltip", nextLabel);
    hideTooltip();
  });

  /* ------------------------------------------------------------------------
     5. Pill-Rail Tabs (with hidden="until-found" & beforematch)
     ------------------------------------------------------------------------ */
  const tabButtons = Array.from(document.querySelectorAll('[role="tab"][data-tab]'));

  function activateTab(tabName, { focus = false } = {}) {
    if (!tabButtons.length) return;
    let matched = false;
    tabButtons.forEach((btn) => {
      const isTarget = btn.getAttribute("data-tab") === tabName;
      if (isTarget) matched = true;
      btn.setAttribute("aria-selected", isTarget ? "true" : "false");
      btn.tabIndex = isTarget ? 0 : -1;
      const panelId = btn.getAttribute("aria-controls");
      const panel = panelId ? document.getElementById(panelId) : null;
      if (panel) {
        if (isTarget) {
          panel.removeAttribute("hidden");
        } else {
          panel.setAttribute("hidden", "until-found");
        }
      }
      if (isTarget && focus) btn.focus();
    });
    if (matched) {
      hideTooltip();
    }
  }

  document.addEventListener("click", (e) => {
    const tabBtn = e.target.closest('[role="tab"][data-tab]');
    if (tabBtn) {
      activateTab(tabBtn.getAttribute("data-tab"));
      return;
    }
    const switchBtn = e.target.closest("[data-switch-tab]");
    if (switchBtn) {
      activateTab(switchBtn.getAttribute("data-switch-tab"), { focus: true });
    }
  });

  document.addEventListener("keydown", (e) => {
    const current = e.target.closest('[role="tab"][data-tab]');
    if (!current || !tabButtons.length) return;
    const idx = tabButtons.indexOf(current);
    if (idx < 0) return;
    const isRtl = document.documentElement.dir === "rtl";
    let nextIdx = idx;
    if (e.key === "ArrowRight") nextIdx = (idx + (isRtl ? -1 : 1) + tabButtons.length) % tabButtons.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx + (isRtl ? 1 : -1) + tabButtons.length) % tabButtons.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = tabButtons.length - 1;
    else return;
    e.preventDefault();
    activateTab(tabButtons[nextIdx].getAttribute("data-tab"), { focus: true });
  });

  document.querySelectorAll('[role="tabpanel"]').forEach((panel) => {
    panel.addEventListener("beforematch", () => {
      const tabId = panel.getAttribute("aria-labelledby");
      const tab = tabId ? document.getElementById(tabId) : null;
      if (tab) activateTab(tab.getAttribute("data-tab"));
    });
  });

  /* ------------------------------------------------------------------------
     6. Live Tehran / UTC Clock & Next Order Countdown
     ------------------------------------------------------------------------ */
  let clockOffsetMs = 0;
  let nextOrderEpochMs = null;
  let countdownActiveText = "Triggering / window active";

  function syncTelemetryClock() {
    const grid = document.querySelector("#status-bar-region .telemetry-grid");
    if (!grid) return;
    const srvMs = Number(grid.getAttribute("data-server-epoch-ms"));
    if (Number.isFinite(srvMs) && srvMs > 0) {
      clockOffsetMs = srvMs - Date.now();
    }
    const nextAttr = grid.getAttribute("data-next-order-ms");
    nextOrderEpochMs = nextAttr ? Number(nextAttr) : null;
    countdownActiveText = grid.getAttribute("data-countdown-active") || countdownActiveText;
  }

  function formatTehranTime(epochMs) {
    // Asia/Tehran is permanently UTC+03:30
    const d = new Date(epochMs + 210 * 60 * 1000);
    const pad = (n, w = 2) => String(n).padStart(w, "0");
    return (
      `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
      `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}` +
      `.${pad(d.getUTCMilliseconds(), 3)} +03:30`
    );
  }

  function formatUtcTime(epochMs) {
    const d = new Date(epochMs);
    const pad = (n) => String(n).padStart(2, "0");
    return (
      `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
      `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())} UTC`
    );
  }

  function tickClocks() {
    const nowMs = Date.now() + clockOffsetMs;
    const tehranEl = document.getElementById("live-tehran-clock");
    const utcEl = document.getElementById("live-utc-clock");
    if (tehranEl) tehranEl.textContent = formatTehranTime(nowMs);
    if (utcEl) utcEl.textContent = formatUtcTime(nowMs);

    const cdEl = document.getElementById("next-order-countdown");
    if (cdEl && nextOrderEpochMs !== null && Number.isFinite(nextOrderEpochMs)) {
      const diff = nextOrderEpochMs - nowMs;
      if (diff <= 0) {
        cdEl.textContent = countdownActiveText;
      } else {
        const totalSec = Math.floor(diff / 1000);
        const h = Math.floor(totalSec / 3600);
        const m = Math.floor((totalSec % 3600) / 60);
        const s = totalSec % 60;
        const tenths = Math.floor((diff % 1000) / 100);
        const pad = (n) => String(n).padStart(2, "0");
        cdEl.textContent = `${pad(h)}:${pad(m)}:${pad(s)}.${tenths}`;
      }
    }
  }

  syncTelemetryClock();
  tickClocks();
  if (document.getElementById("status-bar-region")) {
    window.setInterval(tickClocks, 250);
  }

  /* ------------------------------------------------------------------------
     7. Orders Search & Filter Pills
     ------------------------------------------------------------------------ */
  let activeOrderFilter = "all";

  function applyOrderFilters() {
    const region = document.getElementById("orders-table-region");
    if (!region) return;
    const searchInput = document.getElementById("orders-search");
    const query = (searchInput?.value || "").trim().toLowerCase();
    const rows = Array.from(region.querySelectorAll("tbody > tr[data-row-key]"));
    let visible = 0;

    rows.forEach((tr) => {
      const group = tr.getAttribute("data-order-group") || "queued";
      const hay = tr.getAttribute("data-search-text") || tr.textContent.toLowerCase();
      const matchGroup = activeOrderFilter === "all" || group === activeOrderFilter;
      const matchQuery = !query || hay.includes(query);
      const show = matchGroup && matchQuery;
      tr.hidden = !show;
      if (show) visible += 1;
    });

    const emptyBox = document.getElementById("orders-filter-empty");
    if (emptyBox) {
      emptyBox.hidden = !(rows.length > 0 && visible === 0);
    }

    const countEl = document.getElementById("orders-visible-count");
    if (countEl) {
      const tpl = countEl.getAttribute("data-total-template") || "{count} total";
      countEl.textContent = tpl.replace("{count}", String(visible));
    }
  }

  document.addEventListener("input", (e) => {
    if (e.target.id === "orders-search") {
      applyOrderFilters();
    }
  });

  document.addEventListener("click", (e) => {
    const pill = e.target.closest("[data-order-filter]");
    if (!pill) return;
    activeOrderFilter = pill.getAttribute("data-order-filter") || "all";
    document.querySelectorAll("[data-order-filter]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn === pill ? "true" : "false");
    });
    applyOrderFilters();
  });

  /* ------------------------------------------------------------------------
     8. Audit Logs Severity Filter
     ------------------------------------------------------------------------ */
  let activeLogFilter = "all";

  function applyLogFilters() {
    const region = document.getElementById("logs-table-region");
    if (!region) return;
    region.querySelectorAll("tbody > tr[data-row-key]").forEach((tr) => {
      const lvl = tr.getAttribute("data-log-level") || "info";
      tr.hidden = !(activeLogFilter === "all" || lvl === activeLogFilter);
    });
  }

  document.addEventListener("click", (e) => {
    const pill = e.target.closest("[data-log-filter]");
    if (!pill) return;
    activeLogFilter = pill.getAttribute("data-log-filter") || "all";
    document.querySelectorAll("[data-log-filter]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn === pill ? "true" : "false");
    });
    applyLogFilters();
  });

  /* ------------------------------------------------------------------------
     9. Live Notional Preview (#create-order-form)
     ------------------------------------------------------------------------ */
  function updateOrderPreview() {
    const form = document.getElementById("create-order-form");
    if (!form) return;
    const qty = Number(document.getElementById("order-qty")?.value || 0);
    const price = Number(document.getElementById("order-price")?.value || 0);
    const customCap = Number(document.getElementById("order-cap")?.value || 0);
    const defaultCap = Number(form.getAttribute("data-default-cap") || 0);
    const cap = customCap > 0 ? customCap : defaultCap;
    const dryRun = Boolean(document.getElementById("order-dry-run")?.checked);

    const totalEl = document.getElementById("order-preview-total");
    const tomanEl = document.getElementById("order-preview-toman");
    const capEl = document.getElementById("order-preview-cap-status");
    const modePill = document.getElementById("preview-mode-pill");

    if (modePill) {
      modePill.textContent = dryRun
        ? form.getAttribute("data-mode-dry") || "Dry-run"
        : form.getAttribute("data-mode-live") || "Live";
      modePill.className = `pill pill-xs ${dryRun ? "pill-warning" : "pill-indigo"}`;
    }

    if (qty > 0 && price > 0) {
      const total = qty * price;
      const toman = Math.floor(total / 10);
      const currency = form.getAttribute("data-currency") || "IRR";
      if (totalEl) totalEl.textContent = `${total.toLocaleString()} ${currency}`;
      if (tomanEl) tomanEl.textContent = toman.toLocaleString();
      if (capEl) {
        const exceeded = cap > 0 && total > cap;
        capEl.textContent = exceeded
          ? form.getAttribute("data-cap-exceeded") || "Exceeds cap"
          : form.getAttribute("data-cap-ok") || "Within cap";
        capEl.className = `preview-cap-msg ${exceeded ? "is-exceeded" : "is-ok"}`;
      }
    } else {
      if (totalEl) totalEl.textContent = "—";
      if (tomanEl) tomanEl.textContent = "—";
      if (capEl) {
        capEl.textContent = form.getAttribute("data-empty-preview") || "";
        capEl.className = "preview-cap-msg";
      }
    }
  }

  document.addEventListener("input", (e) => {
    if (e.target.closest("#create-order-form")) updateOrderPreview();
  });
  document.addEventListener("change", (e) => {
    if (e.target.closest("#create-order-form")) updateOrderPreview();
  });
  updateOrderPreview();

  /* ------------------------------------------------------------------------
     10. Custom HTMX preserve-scroll Extension (In-Place Row Diffing)
     ------------------------------------------------------------------------ */
  function syncAttributes(targetEl, sourceEl) {
    const newNames = new Set(sourceEl.getAttributeNames());
    for (const name of targetEl.getAttributeNames()) {
      if (name === "hidden") continue;
      if (!newNames.has(name)) targetEl.removeAttribute(name);
    }
    for (const name of newNames) {
      if (name === "hidden") continue;
      const val = sourceEl.getAttribute(name);
      if (targetEl.getAttribute(name) !== val) {
        targetEl.setAttribute(name, val);
      }
    }
  }

  function diffTableRegion(region, incomingHtml) {
    const existingWrapper = region.querySelector(".table-wrapper");
    const existingTbody = existingWrapper?.querySelector("tbody");
    if (!existingWrapper || !existingTbody) return false;

    const parser = document.createElement("template");
    parser.innerHTML = incomingHtml;
    const frag = parser.content;
    const incomingWrapper = frag.querySelector(".table-wrapper");
    const incomingTbody = incomingWrapper?.querySelector("tbody");
    if (!incomingWrapper || !incomingTbody) return false;

    // 1. Capture visible anchor row & pixel offset before DOM mutation
    const wr = existingWrapper.getBoundingClientRect();
    const thead = existingWrapper.querySelector("thead");
    const visTop = thead ? thead.getBoundingClientRect().bottom : wr.top;
    let anchorRow = null;
    let anchorOffset = 0;
    for (const tr of existingTbody.querySelectorAll(":scope > tr[data-row-key]")) {
      if (tr.hidden) continue;
      const r = tr.getBoundingClientRect();
      if (r.bottom > visTop + 1) {
        anchorRow = tr;
        anchorOffset = r.top - wr.top;
        break;
      }
    }
    const prevScrollTop = existingWrapper.scrollTop;

    // 2. Sync flash banners above .table-wrapper
    region.querySelectorAll(":scope > .banner").forEach((b) => b.remove());
    const incomingBanners = Array.from(frag.querySelectorAll(":scope > .banner"));
    incomingBanners.forEach((b) => region.insertBefore(b, existingWrapper));

    // 3. Index existing rows by data-row-key
    const existingMap = new Map();
    existingTbody.querySelectorAll(":scope > tr[data-row-key]").forEach((tr) => {
      existingMap.set(tr.getAttribute("data-row-key"), tr);
    });

    const incomingRows = Array.from(incomingTbody.querySelectorAll(":scope > tr[data-row-key]"));
    const keepKeys = new Set(incomingRows.map((r) => r.getAttribute("data-row-key")));

    // Remove deleted rows
    for (const [key, row] of existingMap.entries()) {
      if (!keepKeys.has(key)) {
        row.remove();
        existingMap.delete(key);
      }
    }

    // Reorder / update / insert rows in-place
    let cursor = existingTbody.firstElementChild;
    const toProcess = [];
    for (const incRow of incomingRows) {
      const key = incRow.getAttribute("data-row-key");
      let node = existingMap.get(key);
      if (node) {
        syncAttributes(node, incRow);
        if (node.innerHTML !== incRow.innerHTML) {
          node.innerHTML = incRow.innerHTML;
          toProcess.push(node);
        }
      } else {
        node = incRow;
        toProcess.push(node);
      }
      if (node !== cursor) {
        existingTbody.insertBefore(node, cursor);
      } else {
        cursor = cursor.nextElementSibling;
      }
    }

    // Process HTMX attributes on new/updated rows
    if (window.htmx) {
      toProcess.forEach((n) => window.htmx.process(n));
    }

    // Re-apply client-side filters
    if (region.id === "orders-table-region") applyOrderFilters();
    if (region.id === "logs-table-region") applyLogFilters();

    // 4. Restore anchor row scroll position precisely
    if (anchorRow && existingTbody.contains(anchorRow) && !anchorRow.hidden) {
      const newOffset = anchorRow.getBoundingClientRect().top - existingWrapper.getBoundingClientRect().top;
      const delta = newOffset - anchorOffset;
      if (Math.abs(delta) > 0.5) {
        existingWrapper.scrollTop = existingWrapper.scrollTop + delta;
      }
    } else {
      existingWrapper.scrollTop = prevScrollTop;
    }

    return true;
  }

  function registerHtmxExtension() {
    if (!window.htmx) return;
    window.htmx.defineExtension("preserve-scroll", {
      onEvent(name, evt) {
        if (name === "htmx:beforeSwap") {
          const target = evt.detail?.target;
          if (target && target.getAttribute("data-preserve-scroll") === "true") {
            const html = evt.detail.serverResponse || "";
            if (diffTableRegion(target, html)) {
              evt.detail.shouldSwap = false;
            }
          }
        }
      },
    });
  }

  registerHtmxExtension();

  document.addEventListener("htmx:afterSwap", (e) => {
    const target = e.detail?.target;
    if (!target) return;
    if (target.id === "status-bar-region") {
      syncTelemetryClock();
      tickClocks();
    } else if (target.id === "orders-table-region") {
      applyOrderFilters();
    } else if (target.id === "logs-table-region") {
      applyLogFilters();
    }
  });

  // Also show feedback banner in Sending Orders tab if order creation fails or succeeds
  document.addEventListener("htmx:afterRequest", (e) => {
    const form = e.detail?.elt;
    if (!form || form.id !== "create-order-form") return;
    const fb = document.getElementById("order-form-feedback");
    if (!fb) return;
    const region = document.getElementById("orders-table-region");
    const banner = region?.querySelector(":scope > .banner");
    fb.innerHTML = banner ? banner.outerHTML : "";
    if (e.detail.successful) {
      form.reset();
      updateOrderPreview();
    }
  });

  /* ------------------------------------------------------------------------
     11. Native <dialog> Modals (Confirm & Screenshot Lightbox)
     ------------------------------------------------------------------------ */
  const confirmDialog = document.getElementById("confirm-dialog");
  const confirmMsg = document.getElementById("confirm-dialog-message");
  let pendingConfirmResolve = null;

  function askConfirm(message) {
    if (!confirmDialog || !confirmMsg) {
      return Promise.resolve(window.confirm(message));
    }
    return new Promise((resolve) => {
      pendingConfirmResolve = resolve;
      confirmMsg.textContent = message;
      confirmDialog.returnValue = "";
      confirmDialog.showModal();
    });
  }

  if (confirmDialog) {
    confirmDialog.addEventListener("close", () => {
      const ok = confirmDialog.returnValue === "confirm";
      confirmDialog.returnValue = "";
      if (pendingConfirmResolve) {
        const res = pendingConfirmResolve;
        pendingConfirmResolve = null;
        res(ok);
      }
    });
  }

  // Intercept HTMX confirmation on forms with data-confirm
  document.addEventListener("htmx:confirm", (e) => {
    const form = e.target.closest("[data-confirm]");
    if (!form) return;
    const msg = form.getAttribute("data-confirm");
    if (!msg) return;
    e.preventDefault();
    askConfirm(msg).then((ok) => {
      if (ok) e.detail.issueRequest(true);
    });
  });

  // Screenshot Lightbox
  const shotDialog = document.getElementById("shot-dialog");
  const shotTitle = document.getElementById("shot-dialog-title");
  const shotImg = document.getElementById("shot-dialog-img");

  document.addEventListener("click", (e) => {
    const trigger = e.target.closest("[data-shot-src]");
    if (trigger && shotDialog && shotImg) {
      shotImg.src = trigger.getAttribute("data-shot-src") || "";
      if (shotTitle) shotTitle.textContent = trigger.getAttribute("data-shot-title") || "";
      shotDialog.showModal();
      return;
    }

    const closeBtn = e.target.closest("[data-dialog-close]");
    if (closeBtn) {
      const dlg = closeBtn.closest("dialog");
      if (dlg && dlg.open) dlg.close("cancel");
    }
  });

  // Fallback click-outside light-dismiss for closedby="any" where unsupported
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutside = (e, dlg) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    document.querySelectorAll('dialog[closedby="any"]').forEach((dlg) => {
      let downOutside = false;
      dlg.addEventListener("pointerdown", (e) => {
        downOutside = isOutside(e, dlg);
      });
      dlg.addEventListener("pointerup", (e) => {
        if (downOutside && isOutside(e, dlg)) dlg.close();
      });
    });
  }

  /* ------------------------------------------------------------------------
     12. Interactive EasyTrader Login WebSocket + Canvas Client
     ------------------------------------------------------------------------ */
  const ilBtn = document.getElementById("open-interactive-login-btn");
  const ilDialog = document.getElementById("easytrader-login-dialog");
  const ilCanvas = document.getElementById("easytrader-login-canvas");
  const ilStatus = document.getElementById("il-status-pill");
  const ilTimer = document.getElementById("il-timer-val");
  const ilBanner = document.getElementById("il-banner");
  const ilInlineMsg = document.getElementById("interactive-login-inline-msg");
  const ilCloseBtn = document.getElementById("il-close-btn");
  const ilTextForm = document.getElementById("il-text-form");
  const ilTextInput = document.getElementById("il-text-input");
  const ilMaskBtn = document.getElementById("il-mask-btn");
  const ilReloadBtn = document.getElementById("il-reload-btn");
  const ilSaveNowBtn = document.getElementById("il-save-now-btn");

  let ilWs = null;
  let ilRemoteWidth = 1280;
  let ilRemoteHeight = 800;

  function setIlBanner(kind, text) {
    if (!ilBanner) return;
    if (!text) {
      ilBanner.hidden = true;
      ilBanner.innerHTML = "";
      return;
    }
    ilBanner.hidden = false;
    ilBanner.innerHTML = `<div class="banner banner-${kind}" role="alert"><span></span></div>`;
    ilBanner.querySelector("span").textContent = text;
  }

  function sendIlJson(payload) {
    if (ilWs && ilWs.readyState === WebSocket.OPEN) {
      ilWs.send(JSON.stringify(payload));
    }
  }

  function closeIlSession(sendCancel = true) {
    if (sendCancel) sendIlJson({ type: "cancel" });
    if (ilWs) {
      try {
        ilWs.close();
      } catch (_err) {
        // ignore
      }
      ilWs = null;
    }
    if (ilDialog && ilDialog.open) ilDialog.close();
  }

  function formatMmSs(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    return `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
  }

  async function startInteractiveLogin() {
    if (!ilDialog || !ilCanvas) return;
    if (ilInlineMsg) ilInlineMsg.innerHTML = "";
    setIlBanner("", "");
    if (ilStatus) ilStatus.textContent = ilDialog.getAttribute("data-msg-connecting") || "Connecting…";
    if (ilTimer) ilTimer.textContent = "--:--";

    let data;
    try {
      const resp = await fetch("/session/interactive/start", {
        method: "POST",
        headers: { "X-CSRF-Token": csrfToken() },
      });
      data = await resp.json();
      if (!resp.ok) {
        const errText = data.detail || ilDialog.getAttribute("data-msg-start-failed") || "Failed";
        if (ilInlineMsg) {
          ilInlineMsg.innerHTML = `<div class="banner banner-warning" role="alert"><span></span></div>`;
          ilInlineMsg.querySelector("span").textContent = errText;
        }
        return;
      }
    } catch (_err) {
      if (ilInlineMsg) {
        ilInlineMsg.innerHTML = `<div class="banner banner-error" role="alert"><span>${
          ilDialog.getAttribute("data-msg-start-failed") || "Failed"
        }</span></div>`;
      }
      return;
    }

    ilDialog.showModal();
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}${data.ws_path}`);
    ws.binaryType = "blob";
    ilWs = ws;

    const ctx = ilCanvas.getContext("2d");

    ws.onmessage = async (ev) => {
      if (ev.data instanceof Blob) {
        try {
          const bmp = await createImageBitmap(ev.data);
          if (ctx) ctx.drawImage(bmp, 0, 0, ilCanvas.width, ilCanvas.height);
          bmp.close();
        } catch (_err) {
          // ignore dropped frame
        }
        return;
      }
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch (_err) {
        return;
      }
      if (msg.type === "ready") {
        ilRemoteWidth = Number(msg.width) || 1280;
        ilRemoteHeight = Number(msg.height) || 800;
        ilCanvas.width = ilRemoteWidth;
        ilCanvas.height = ilRemoteHeight;
      } else if (msg.type === "status") {
        const keyMap = {
          loading: "data-msg-loading",
          login_page: "data-msg-login-page",
          auth_callback: "data-msg-auth-callback",
          authenticated: "data-msg-authenticated",
          saving: "data-msg-saving",
        };
        const attr = keyMap[msg.state];
        if (ilStatus && attr) {
          ilStatus.textContent = ilDialog.getAttribute(attr) || msg.state;
        }
        if (ilTimer && msg.remaining_seconds !== undefined) {
          ilTimer.textContent = formatMmSs(msg.remaining_seconds);
        }
      } else if (msg.type === "warning" && msg.code === "still_on_login") {
        setIlBanner("warning", ilDialog.getAttribute("data-msg-warn-still-login") || "");
      } else if (msg.type === "saved") {
        const tpl = ilDialog.getAttribute("data-msg-saved") || "Saved ({cookies} cookies)";
        const text = tpl.replace("{cookies}", String(msg.cookies ?? 0));
        closeIlSession(false);
        if (ilInlineMsg) {
          ilInlineMsg.innerHTML = `<div class="banner banner-success" role="alert"><span></span></div>`;
          ilInlineMsg.querySelector("span").textContent = text;
        }
        if (window.htmx) {
          window.htmx.ajax("GET", "/partials/status", { target: "#status-bar-region", swap: "innerHTML" });
        }
      } else if (msg.type === "closed") {
        const reasonMap = {
          timeout: "data-msg-timeout",
          idle_timeout: "data-msg-idle",
          preempted: "data-msg-preempted",
          replaced: "data-msg-replaced",
        };
        const attr = reasonMap[msg.reason];
        if (attr) setIlBanner("warning", ilDialog.getAttribute(attr) || msg.reason);
      } else if (msg.type === "error") {
        setIlBanner("error", msg.message || "Error");
      }
    };

    ws.onclose = () => {
      if (ilWs === ws) ilWs = null;
    };
  }

  if (ilBtn) ilBtn.addEventListener("click", startInteractiveLogin);
  if (ilCloseBtn) ilCloseBtn.addEventListener("click", () => closeIlSession(true));
  if (ilDialog) {
    ilDialog.addEventListener("cancel", (e) => {
      e.preventDefault();
      closeIlSession(true);
    });
  }

  if (ilCanvas) {
    const mapPoint = (e) => {
      const r = ilCanvas.getBoundingClientRect();
      return {
        x: ((e.clientX - r.left) / r.width) * ilRemoteWidth,
        y: ((e.clientY - r.top) / r.height) * ilRemoteHeight,
      };
    };
    ilCanvas.addEventListener("click", (e) => {
      ilCanvas.focus();
      const pt = mapPoint(e);
      sendIlJson({ type: "mouse", action: "click", x: pt.x, y: pt.y, button: "left" });
    });
    ilCanvas.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        const pt = mapPoint(e);
        sendIlJson({ type: "wheel", x: pt.x, y: pt.y, deltaX: e.deltaX, deltaY: e.deltaY });
      },
      { passive: false }
    );
    ilCanvas.addEventListener("keydown", (e) => {
      if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        sendIlJson({ type: "text", text: e.key });
      } else if (
        ["Enter", "Backspace", "Tab", "Delete", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)
      ) {
        e.preventDefault();
        sendIlJson({ type: "key", key: e.key, action: "press" });
      }
    });
  }

  if (ilTextForm && ilTextInput) {
    ilTextForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const val = ilTextInput.value;
      if (!val) return;
      sendIlJson({ type: "text", text: val });
      ilTextInput.value = "";
    });
  }

  if (ilMaskBtn && ilTextInput && ilDialog) {
    ilMaskBtn.addEventListener("click", () => {
      const masked = ilTextInput.type === "text";
      ilTextInput.type = masked ? "password" : "text";
      const lbl = masked
        ? ilDialog.getAttribute("data-label-unmask") || "Unmask"
        : ilDialog.getAttribute("data-label-mask") || "Mask";
      ilMaskBtn.setAttribute("aria-label", lbl);
      ilMaskBtn.setAttribute("data-tooltip", lbl);
    });
  }

  document.addEventListener("click", (e) => {
    const keyBtn = e.target.closest("[data-il-key]");
    if (keyBtn) {
      sendIlJson({ type: "key", key: keyBtn.getAttribute("data-il-key"), action: "press" });
    }
  });
  if (ilReloadBtn) ilReloadBtn.addEventListener("click", () => sendIlJson({ type: "reload" }));
  if (ilSaveNowBtn) ilSaveNowBtn.addEventListener("click", () => sendIlJson({ type: "save_now" }));
})();
