(() => {
  "use strict";

  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const announcer = document.getElementById("a11y-announcer");
  const getLang = () => (document.documentElement.lang === "fa" ? "fa" : "en");

  // 1. Attach CSRF token header automatically to all HTMX requests
  document.body.addEventListener("htmx:configRequest", (event) => {
    if (csrfMeta && csrfMeta.content) {
      event.detail.headers["X-CSRF-Token"] = csrfMeta.content;
    }
  });

  // 1b. Auto-submit language selector on change
  document.addEventListener("change", (event) => {
    const select = event.target;
    if (!select || !select.matches?.(".lang-select")) return;
    if (select.form) {
      if (typeof select.form.requestSubmit === "function") {
        select.form.requestSubmit();
      } else {
        select.form.submit();
      }
    }
  });

  // 2. Password show/hide toggle
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-toggle-password]");
    if (!toggle) return;
    const targetId = toggle.getAttribute("data-toggle-password");
    const input = document.getElementById(targetId);
    if (!input) return;
    const showing = input.type === "text";
    const isFa = getLang() === "fa";
    const showText = toggle.dataset.labelShow || (isFa ? "نمایش" : "Show");
    const hideText = toggle.dataset.labelHide || (isFa ? "پنهان" : "Hide");
    const showAria = toggle.dataset.ariaShow || (isFa ? "نمایش رمز عبور" : "Show password");
    const hideAria = toggle.dataset.ariaHide || (isFa ? "پنهان کردن رمز عبور" : "Hide password");
    input.type = showing ? "password" : "text";
    toggle.setAttribute("aria-pressed", String(!showing));
    toggle.setAttribute("aria-label", showing ? showAria : hideAria);
    toggle.textContent = showing ? showText : hideText;
  });

  // 3. Native <dialog> confirmation for HTMX requests & regular forms
  const confirmDialog = document.getElementById("confirm-dialog");
  const confirmMessage = document.getElementById("confirm-dialog-message");
  let pendingConfirmResolve = null;

  if (confirmDialog) {
    confirmDialog.addEventListener("close", () => {
      const value = confirmDialog.returnValue;
      confirmDialog.returnValue = "";
      if (pendingConfirmResolve) {
        const resolve = pendingConfirmResolve;
        pendingConfirmResolve = null;
        resolve(value === "confirm");
      }
    });
  }

  const askConfirm = (message) => {
    if (!confirmDialog || typeof confirmDialog.showModal !== "function") {
      return Promise.resolve(true);
    }
    confirmMessage.textContent = message;
    return new Promise((resolve) => {
      pendingConfirmResolve = resolve;
      confirmDialog.showModal();
    });
  };

  document.body.addEventListener("htmx:confirm", (event) => {
    const elt = event.detail.elt;
    const submitter = event.detail.triggeringEvent?.submitter;
    const msg =
      submitter?.getAttribute("data-confirm") || elt?.getAttribute("data-confirm");
    if (!msg) return;
    event.preventDefault();
    askConfirm(msg).then((ok) => {
      if (ok) event.detail.issueRequest(true);
    });
  });

  // 4. Screenshot preview dialog
  const screenshotDialog = document.getElementById("screenshot-dialog");
  const screenshotTitle = document.getElementById("screenshot-dialog-title");
  const screenshotImg = document.getElementById("screenshot-dialog-img");
  const screenshotCaption = document.getElementById("screenshot-dialog-caption");

  document.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-screenshot]");
    if (!btn || !screenshotDialog) return;
    const src = btn.getAttribute("data-screenshot") || "";
    const defaultTitle =
      screenshotDialog.dataset.defaultTitle ||
      (getLang() === "fa" ? "تصویر ثبت‌شده اجرا" : "Execution Artifact");
    const title = btn.getAttribute("data-screenshot-title") || defaultTitle;
    screenshotTitle.textContent = title;
    screenshotImg.src = src;
    screenshotCaption.textContent = src;
    screenshotDialog.showModal();
  });

  if (screenshotDialog) {
    screenshotDialog.addEventListener("close", () => {
      screenshotDialog.returnValue = "";
    });
  }

  // Fallback light-dismiss for closedby="any"
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const outside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return (
        e.clientX < r.left ||
        e.clientX > r.right ||
        e.clientY < r.top ||
        e.clientY > r.bottom
      );
    };
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => {
        pressedOutside = outside(e, dialog);
      });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && outside(e, dialog)) dialog.close();
      });
    }
  }

  // 5. Accessible :user-invalid ARIA synchronization & fallback
  const supportsUserInvalid = CSS.supports("selector(:user-invalid)");
  const dirtyState = new WeakMap();
  const announced = new WeakSet();
  let announceTimer;

  const linkError = (el, shown) => {
    const errorId = el.dataset.error;
    if (!errorId) return;
    const ids = (el.getAttribute("aria-describedby") || "")
      .split(/\s+/)
      .filter((id) => id && id !== errorId);
    if (shown) ids.push(errorId);
    if (ids.length) el.setAttribute("aria-describedby", ids.join(" "));
    else el.removeAttribute("aria-describedby");
  };

  const announceError = (el) => {
    if (!announcer || !el.dataset.error) return;
    const errorEl = document.getElementById(el.dataset.error);
    if (!errorEl) return;
    clearTimeout(announceTimer);
    announcer.textContent = "";
    announceTimer = setTimeout(() => {
      announcer.textContent = errorEl.textContent.replace(/\s+/g, " ").trim();
    }, 450);
  };

  const syncFieldState = (el, announce = false) => {
    if (!el || !el.matches?.("input, select:not(.lang-select), textarea")) return;
    const invalid = supportsUserInvalid
      ? el.matches(":user-invalid")
      : Boolean(dirtyState.get(el)?.hasBlurred && !el.validity.valid);

    if (!supportsUserInvalid && dirtyState.get(el)?.hasBlurred) {
      el.classList.toggle("user-invalid-fallback", !el.validity.valid);
      el.classList.toggle("user-valid-fallback", el.validity.valid);
    }

    if (invalid) {
      el.setAttribute("aria-invalid", "true");
      linkError(el, true);
      if (announce && !announced.has(el)) {
        announceError(el);
        announced.add(el);
      }
    } else {
      el.setAttribute("aria-invalid", "false");
      linkError(el, false);
      announced.delete(el);
    }
  };

  const initFields = (root = document) => {
    root.querySelectorAll("input, select:not(.lang-select), textarea").forEach((el) => {
      if (!el.hasAttribute("aria-invalid")) el.setAttribute("aria-invalid", "false");
    });
  };
  initFields(document);

  document.addEventListener(
    "blur",
    (e) => {
      const el = e.target;
      if (!el.matches?.("input, select:not(.lang-select), textarea")) return;
      const st = dirtyState.get(el) || { hasInteracted: false, hasBlurred: false };
      st.hasBlurred = true;
      dirtyState.set(el, st);
      syncFieldState(el, true);
    },
    true
  );

  document.addEventListener("input", (e) => {
    const el = e.target;
    if (!el.matches?.("input, select:not(.lang-select), textarea")) return;
    const st = dirtyState.get(el) || { hasInteracted: false, hasBlurred: false };
    st.hasInteracted = true;
    dirtyState.set(el, st);
    syncFieldState(el, false);
  });

  document.addEventListener("change", (e) => {
    const el = e.target;
    if (!el.matches?.("input, select:not(.lang-select), textarea")) return;
    const st = dirtyState.get(el) || { hasInteracted: false, hasBlurred: false };
    st.hasInteracted = true;
    st.hasBlurred = true;
    dirtyState.set(el, st);
    syncFieldState(el, true);
  });

  document.addEventListener(
    "invalid",
    (e) => {
      const el = e.target;
      dirtyState.set(el, { hasInteracted: true, hasBlurred: true });
      announced.add(el);
      syncFieldState(el, false);
    },
    true
  );

  document.addEventListener(
    "reset",
    (e) => {
      const form = e.target;
      if (!form?.elements) return;
      setTimeout(() => {
        for (const el of form.elements) {
          dirtyState.delete(el);
          announced.delete(el);
          el.classList?.remove("user-invalid-fallback", "user-valid-fallback");
          if (el.matches?.("input, select:not(.lang-select), textarea")) {
            el.setAttribute("aria-invalid", "false");
            linkError(el, false);
          }
        }
      });
    },
    true
  );

  // 6. Server-synced Asia/Tehran clock & next-order countdown
  let serverOffsetMs = 0;
  const syncServerClockOffset = () => {
    const clockEl = document.getElementById("live-tehran-clock");
    if (!clockEl) return;
    const serverMs = Number(clockEl.getAttribute("data-server-epoch-ms"));
    if (Number.isFinite(serverMs) && serverMs > 0) {
      serverOffsetMs = serverMs - Date.now();
    }
  };
  syncServerClockOffset();

  const tehranFmt = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Tehran",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });

  const updateClockAndCountdown = () => {
    const nowMs = Date.now() + serverOffsetMs;
    const clockEl = document.getElementById("live-tehran-clock");
    if (clockEl) {
      clockEl.textContent = tehranFmt.format(new Date(nowMs)).replace(",", "") + " +03:30";
    }
    const cdEl = document.getElementById("next-order-countdown");
    if (cdEl) {
      const targetMs = Number(cdEl.getAttribute("data-target-epoch-ms"));
      if (Number.isFinite(targetMs)) {
        const diffS = Math.floor((targetMs - nowMs) / 1000);
        if (diffS <= 0) {
          cdEl.textContent =
            cdEl.dataset.activeText ||
            (getLang() === "fa" ? "در حال اجرا / بازه فعال" : "Triggering / window active");
        } else {
          const hrs = Math.floor(diffS / 3600);
          const mins = Math.floor((diffS % 3600) / 60);
          const secs = diffS % 60;
          if (getLang() === "fa") {
            cdEl.textContent = `تا ${hrs} ساعت و ${String(mins).padStart(2, "0")} دقیقه و ${String(secs).padStart(2, "0")} ثانیه`;
          } else {
            cdEl.textContent = `in ${hrs}h ${String(mins).padStart(2, "0")}m ${String(secs).padStart(2, "0")}s`;
          }
        }
      }
    }
  };

  setInterval(updateClockAndCountdown, 1000);
  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const status = event.detail.xhr?.status;
    if (status === 400 || status === 403 || status === 404 || status === 409 || status === 422) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });
  document.body.addEventListener("htmx:afterRequest", (event) => {
    const elt = event.detail.elt;
    if (event.detail.successful && elt?.dataset?.resetOnSuccess === "true") {
      elt.reset();
    }
  });
  document.body.addEventListener("htmx:afterSwap", () => {
    syncServerClockOffset();
    updateClockAndCountdown();
    initFields(document);
  });
})();
