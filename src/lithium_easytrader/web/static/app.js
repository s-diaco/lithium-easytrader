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

  // 1c. Explicit Light/Dark theme toggle (cookie le_theme; no System mode)
  const themeMeta = document.querySelector('meta[name="color-scheme"]');
  const updateThemeToggle = (theme) => {
    document.querySelectorAll("[data-theme-toggle]").forEach((toggle) => {
      const target = theme === "dark" ? "light" : "dark";
      const label = target === "dark" ? toggle.dataset.labelDark : toggle.dataset.labelLight;
      toggle.dataset.themeTarget = target;
      toggle.setAttribute("aria-pressed", String(theme === "dark"));
      if (label) {
        toggle.setAttribute("aria-label", label);
        toggle.setAttribute("data-tooltip", label);
        const labelEl = toggle.querySelector("[data-theme-toggle-label]");
        if (labelEl) labelEl.textContent = label;
      }
      toggle.querySelectorAll("[data-theme-icon]").forEach((icon) => {
        icon.hidden = icon.getAttribute("data-theme-icon") !== target;
      });
    });
  };
  const setTheme = (theme) => {
    const next = theme === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    if (themeMeta) themeMeta.setAttribute("content", next);
    const secure = window.location.protocol === "https:" ? "; Secure" : "";
    document.cookie = `le_theme=${next}; Path=/; Max-Age=31536000; SameSite=Lax${secure}`;
    updateThemeToggle(next);
  };
  document.addEventListener("click", (event) => {
    const btn = event.target.closest?.("[data-theme-toggle]");
    if (!btn) return;
    setTheme(btn.dataset.themeTarget);
  });

  // 1d. Shared top-layer tooltip controller (WCAG 1.4.13 compliant, zero DOM bloat)
  const tooltipEl = document.getElementById("ui-tooltip");
  if (tooltipEl) {
    const hasPopover = typeof tooltipEl.showPopover === "function";
    if (!hasPopover) tooltipEl.hidden = true;
    let activeTrigger = null;
    let showTimer = null;
    let hideTimer = null;

    const positionTooltip = (trigger) => {
      const rect = trigger.getBoundingClientRect();
      const tipRect = tooltipEl.getBoundingClientRect();
      const gap = 8;
      const pad = 8;
      let top = rect.top - tipRect.height - gap;
      if (top < pad) {
        top = rect.bottom + gap;
      }
      let left = rect.left + (rect.width - tipRect.width) / 2;
      left = Math.max(pad, Math.min(left, window.innerWidth - tipRect.width - pad));
      tooltipEl.style.top = `${Math.round(top)}px`;
      tooltipEl.style.left = `${Math.round(left)}px`;
    };

    const hideTooltip = () => {
      clearTimeout(showTimer);
      clearTimeout(hideTimer);
      activeTrigger = null;
      if (hasPopover) {
        try {
          if (tooltipEl.matches(":popover-open")) tooltipEl.hidePopover();
        } catch (_err) {
          /* ignore */
        }
      } else {
        tooltipEl.hidden = true;
      }
    };

    const showTooltip = (trigger) => {
      const text = trigger?.getAttribute("data-tooltip");
      if (!text || !trigger.isConnected) return;
      clearTimeout(hideTimer);
      activeTrigger = trigger;
      tooltipEl.textContent = text;
      if (hasPopover) {
        try {
          if (!tooltipEl.matches(":popover-open")) tooltipEl.showPopover();
        } catch (_err) {
          /* ignore */
        }
      } else {
        tooltipEl.hidden = false;
      }
      positionTooltip(trigger);
    };

    const scheduleHide = () => {
      clearTimeout(showTimer);
      clearTimeout(hideTimer);
      hideTimer = setTimeout(hideTooltip, 120);
    };

    document.addEventListener(
      "pointerenter",
      (event) => {
        const trigger = event.target?.closest?.("[data-tooltip]");
        if (!trigger) return;
        clearTimeout(hideTimer);
        clearTimeout(showTimer);
        showTimer = setTimeout(() => showTooltip(trigger), 180);
      },
      true
    );

    document.addEventListener(
      "pointerleave",
      (event) => {
        const trigger = event.target?.closest?.("[data-tooltip]");
        if (trigger && trigger === activeTrigger) {
          scheduleHide();
        } else if (trigger) {
          clearTimeout(showTimer);
        }
      },
      true
    );

    tooltipEl.addEventListener("pointerenter", () => clearTimeout(hideTimer));
    tooltipEl.addEventListener("pointerleave", scheduleHide);

    document.addEventListener("focusin", (event) => {
      const trigger = event.target?.closest?.("[data-tooltip]");
      if (!trigger) return;
      if (trigger.matches(":focus-visible")) {
        showTooltip(trigger);
      }
    });

    document.addEventListener("focusout", (event) => {
      if (activeTrigger && event.target === activeTrigger) {
        hideTooltip();
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && activeTrigger) {
        hideTooltip();
      }
    });

    document.addEventListener("click", (event) => {
      if (activeTrigger && event.target?.closest?.("[data-tooltip]") === activeTrigger) {
        // Update text if button toggled its tooltip (e.g., theme/password toggle)
        requestAnimationFrame(() => {
          if (activeTrigger && activeTrigger.isConnected) {
            const nextText = activeTrigger.getAttribute("data-tooltip");
            if (nextText) {
              tooltipEl.textContent = nextText;
              positionTooltip(activeTrigger);
            }
          } else {
            hideTooltip();
          }
        });
      }
    });

    window.addEventListener("scroll", hideTooltip, true);
    document.body.addEventListener("htmx:beforeSwap", hideTooltip);
  }

  // 2. Password show/hide toggle (supports both icon and text buttons)
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-toggle-password]");
    if (!toggle) return;
    const targetId = toggle.getAttribute("data-toggle-password");
    const input = document.getElementById(targetId);
    if (!input) return;
    const showing = input.type === "text";
    const isFa = getLang() === "fa";
    const showAria = toggle.dataset.ariaShow || (isFa ? "نمایش رمز عبور" : "Show password");
    const hideAria = toggle.dataset.ariaHide || (isFa ? "پنهان کردن رمز عبور" : "Hide password");
    const nextAria = showing ? showAria : hideAria;
    input.type = showing ? "password" : "text";
    toggle.setAttribute("aria-pressed", String(!showing));
    toggle.setAttribute("aria-label", nextAria);
    toggle.setAttribute("data-tooltip", nextAria);
    const showIcon = toggle.querySelector('[data-pw-icon="show"]');
    const hideIcon = toggle.querySelector('[data-pw-icon="hide"]');
    if (showIcon && hideIcon) {
      showIcon.hidden = !showing;
      hideIcon.hidden = showing;
    } else {
      const showText = toggle.dataset.labelShow || (isFa ? "نمایش" : "Show");
      const hideText = toggle.dataset.labelHide || (isFa ? "مخفی" : "Hide");
      toggle.textContent = showing ? showText : hideText;
    }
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
  const FIELD_SELECTOR = "input:not([type=\"hidden\"]), select:not(.lang-select), textarea";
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
    if (!el || !el.matches?.(FIELD_SELECTOR)) return;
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
    root.querySelectorAll(FIELD_SELECTOR).forEach((el) => {
      if (!el.hasAttribute("aria-invalid")) el.setAttribute("aria-invalid", "false");
    });
  };
  initFields(document);

  document.addEventListener(
    "blur",
    (e) => {
      const el = e.target;
      if (!el.matches?.(FIELD_SELECTOR)) return;
      const st = dirtyState.get(el) || { hasInteracted: false, hasBlurred: false };
      st.hasBlurred = true;
      dirtyState.set(el, st);
      syncFieldState(el, true);
    },
    true
  );

  document.addEventListener("input", (e) => {
    const el = e.target;
    if (!el.matches?.(FIELD_SELECTOR)) return;
    const st = dirtyState.get(el) || { hasInteracted: false, hasBlurred: false };
    st.hasInteracted = true;
    dirtyState.set(el, st);
    syncFieldState(el, false);
  });

  document.addEventListener("change", (e) => {
    const el = e.target;
    if (!el.matches?.(FIELD_SELECTOR)) return;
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
          if (el.matches?.(FIELD_SELECTOR)) {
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

  // 6b. Scroll-preserving table reconciliation and active-scroll deferral for HTMX updates
  const scrollingWrappers = new WeakSet();
  const scrollFallbackTimers = new WeakMap();
  const pendingPollSwaps = new WeakMap();
  const supportsScrollEnd = "onscrollend" in window;

  const getPreserveWrapper = (target) => {
    if (!(target instanceof Element)) return null;
    if (!target.classList.contains("table-wrapper")) return null;
    return target.closest('[data-preserve-scroll="true"]') ? target : null;
  };

  const finishWrapperScroll = (wrapper) => {
    const timer = scrollFallbackTimers.get(wrapper);
    if (timer) {
      clearTimeout(timer);
      scrollFallbackTimers.delete(wrapper);
    }
    if (!scrollingWrappers.has(wrapper)) return;
    scrollingWrappers.delete(wrapper);
    const region = wrapper.closest('[data-preserve-scroll="true"]');
    const pending = region && pendingPollSwaps.get(region);
    if (pending && region.isConnected && window.htmx) {
      pendingPollSwaps.delete(region);
      window.htmx.swap(region, pending.html, pending.swapSpec, {
        contextElement: region,
      });
    }
  };

  document.addEventListener(
    "scroll",
    (event) => {
      const wrapper = getPreserveWrapper(event.target);
      if (!wrapper) return;
      scrollingWrappers.add(wrapper);
      if (!supportsScrollEnd) {
        const prevTimer = scrollFallbackTimers.get(wrapper);
        if (prevTimer) clearTimeout(prevTimer);
        scrollFallbackTimers.set(
          wrapper,
          setTimeout(() => finishWrapperScroll(wrapper), 150)
        );
      }
    },
    true
  );

  if (supportsScrollEnd) {
    document.addEventListener(
      "scrollend",
      (event) => {
        const wrapper = getPreserveWrapper(event.target);
        if (wrapper) finishWrapperScroll(wrapper);
      },
      true
    );
  }

  const moveNodeBefore = (parent, node, ref) => {
    if ("moveBefore" in Element.prototype && typeof parent.moveBefore === "function") {
      parent.moveBefore(node, ref);
    } else {
      parent.insertBefore(node, ref);
    }
  };

  const normalizeRowHtml = (row) => {
    const hasTransient =
      row.querySelector('input[name="csrf_token"], [aria-invalid="false"]') !== null ||
      row.classList.contains("htmx-added") ||
      row.classList.contains("htmx-settling") ||
      row.querySelector(".htmx-request, .htmx-added, .htmx-settling") !== null;
    if (!hasTransient) return row.outerHTML;
    const clone = row.cloneNode(true);
    for (const cls of ["htmx-added", "htmx-settling", "htmx-request"]) {
      clone.classList.remove(cls);
      for (const el of clone.querySelectorAll(`.${cls}`)) {
        el.classList.remove(cls);
        if (el.classList.length === 0) el.removeAttribute("class");
      }
    }
    if (clone.classList.length === 0) clone.removeAttribute("class");
    for (const field of clone.querySelectorAll('[aria-invalid="false"]')) {
      field.removeAttribute("aria-invalid");
    }
    for (const inp of clone.querySelectorAll('input[name="csrf_token"]')) {
      inp.setAttribute("value", "__CSRF__");
    }
    return clone.outerHTML;
  };

  const syncCsrfTokens = (existingRow, newRow) => {
    const oldInputs = existingRow.querySelectorAll('input[name="csrf_token"]');
    const newInputs = newRow.querySelectorAll('input[name="csrf_token"]');
    const count = Math.min(oldInputs.length, newInputs.length);
    for (let i = 0; i < count; i += 1) {
      const nextVal = newInputs[i].value;
      if (oldInputs[i].value !== nextVal) {
        oldInputs[i].value = nextVal;
        oldInputs[i].setAttribute("value", nextVal);
      }
    }
  };

  const buildRowKeyMap = (tbody) => {
    const map = new Map();
    for (const row of tbody.children) {
      const key = row.getAttribute("data-row-key");
      if (!key || map.has(key)) return null;
      map.set(key, row);
    }
    return map;
  };

  const captureRowFocus = (oldTbody) => {
    const active = document.activeElement;
    if (!active || !oldTbody.contains(active)) return null;
    const row = active.closest("tr[data-row-key]");
    if (!row || !oldTbody.contains(row)) return null;
    const key = row.getAttribute("data-row-key");
    const form = active.closest("form[action]");
    const action = form ? form.getAttribute("action") : null;
    const shot = active.getAttribute("data-screenshot");
    const focusables = Array.from(row.querySelectorAll("button, a[href], input, summary"));
    return { key, action, shot, index: focusables.indexOf(active) };
  };

  const restoreRowFocus = (oldWrapper, oldTbody, focusInfo) => {
    if (!focusInfo || oldWrapper.contains(document.activeElement)) return;
    let targetRow = null;
    for (const row of oldTbody.children) {
      if (row.getAttribute("data-row-key") === focusInfo.key) {
        targetRow = row;
        break;
      }
    }
    let targetEl = null;
    if (targetRow) {
      if (focusInfo.action) {
        for (const form of targetRow.querySelectorAll("form[action]")) {
          if (form.getAttribute("action") === focusInfo.action) {
            targetEl = form.querySelector("button, input[type='submit']");
            break;
          }
        }
      }
      if (!targetEl && focusInfo.shot) {
        for (const btn of targetRow.querySelectorAll("[data-screenshot]")) {
          if (btn.getAttribute("data-screenshot") === focusInfo.shot) {
            targetEl = btn;
            break;
          }
        }
      }
      if (!targetEl) {
        const focusables = targetRow.querySelectorAll("button, a[href], input, summary");
        if (focusInfo.index >= 0 && focusInfo.index < focusables.length) {
          targetEl = focusables[focusInfo.index];
        } else if (focusables.length > 0) {
          targetEl = focusables[0];
        }
      }
    }
    (targetEl || oldWrapper).focus({ preventScroll: true });
  };

  const captureScrollAnchor = (oldWrapper, oldTable, oldTbody, validKeys) => {
    const wrapperRect = oldWrapper.getBoundingClientRect();
    const oldThead = oldTable.querySelector(":scope > thead");
    const theadRect = oldThead ? oldThead.getBoundingClientRect() : null;
    const visibleTop =
      theadRect && theadRect.height > 0 && theadRect.top <= wrapperRect.top + 2
        ? theadRect.bottom
        : wrapperRect.top;
    for (const row of oldTbody.children) {
      const key = row.getAttribute("data-row-key");
      if (!key || !validKeys.has(key)) continue;
      const rect = row.getBoundingClientRect();
      if (rect.bottom > visibleTop + 1) {
        return { key, offsetTop: rect.top - wrapperRect.top };
      }
    }
    return null;
  };

  const restoreScrollPosition = (
    oldWrapper,
    oldTbody,
    savedScrollTop,
    savedScrollLeft,
    anchor
  ) => {
    if (oldWrapper.scrollLeft !== savedScrollLeft) {
      oldWrapper.scrollLeft = savedScrollLeft;
    }
    if (savedScrollTop > 0) {
      let anchorRow = null;
      if (anchor) {
        for (const row of oldTbody.children) {
          if (row.getAttribute("data-row-key") === anchor.key) {
            anchorRow = row;
            break;
          }
        }
      }
      if (anchorRow) {
        const currentOffset =
          anchorRow.getBoundingClientRect().top - oldWrapper.getBoundingClientRect().top;
        const delta = currentOffset - anchor.offsetTop;
        if (Math.abs(delta) >= 1) {
          oldWrapper.scrollTop = Math.max(0, oldWrapper.scrollTop + delta);
        }
      } else if (oldWrapper.scrollTop === 0) {
        oldWrapper.scrollTop = savedScrollTop;
      }
    } else if (oldWrapper.scrollTop !== 0) {
      oldWrapper.scrollTop = 0;
    }
  };

  const syncRegionChrome = (target, fragment, oldWrapper, newWrapper, processed) => {
    const newChildren = Array.from(fragment.children);
    const newIdx = newChildren.indexOf(newWrapper);
    const beforeNew = newChildren.slice(0, newIdx);
    const afterNew = newChildren.slice(newIdx + 1);

    const beforeOld = [];
    const afterOld = [];
    let seenWrapper = false;
    for (const child of Array.from(target.children)) {
      if (child === oldWrapper) {
        seenWrapper = true;
      } else if (!seenWrapper) {
        beforeOld.push(child);
      } else {
        afterOld.push(child);
      }
    }

    const sameList = (a, b) =>
      a.length === b.length && a.every((el, idx) => el.outerHTML === b[idx].outerHTML);

    if (!sameList(beforeOld, beforeNew)) {
      const oldHeader = beforeOld.find((el) => el.classList.contains("section-header"));
      const newHeader = beforeNew.find((el) => el.classList.contains("section-header"));
      const keepHeader =
        Boolean(oldHeader && newHeader && oldHeader.outerHTML === newHeader.outerHTML);
      for (const el of beforeOld) {
        if (keepHeader && el === oldHeader) continue;
        el.remove();
      }
      let headerPassed = false;
      for (const el of beforeNew) {
        if (keepHeader && el === newHeader) {
          headerPassed = true;
          continue;
        }
        const ref = keepHeader && !headerPassed ? oldHeader : oldWrapper;
        target.insertBefore(el, ref);
        processed.push(el);
      }
    }

    if (!sameList(afterOld, afterNew)) {
      for (const el of afterOld) el.remove();
      for (const el of afterNew) {
        target.appendChild(el);
        processed.push(el);
      }
    }
  };

  const reconcileTableWrapper = (oldWrapper, newWrapper, processed) => {
    const oldTable = oldWrapper.querySelector(":scope > table");
    const newTable = newWrapper.querySelector(":scope > table");
    const oldTbody = oldTable?.querySelector(":scope > tbody");
    const newTbody = newTable?.querySelector(":scope > tbody");

    for (const attr of ["class", "aria-label", "aria-labelledby"]) {
      const nextVal = newWrapper.getAttribute(attr);
      if (nextVal === null) oldWrapper.removeAttribute(attr);
      else if (oldWrapper.getAttribute(attr) !== nextVal) oldWrapper.setAttribute(attr, nextVal);
    }

    const oldThead = oldTable.querySelector(":scope > thead");
    const newThead = newTable.querySelector(":scope > thead");
    if (oldThead && newThead && oldThead.outerHTML !== newThead.outerHTML) {
      oldThead.replaceWith(newThead);
    }

    const savedScrollTop = oldWrapper.scrollTop;
    const savedScrollLeft = oldWrapper.scrollLeft;
    const focusInfo = captureRowFocus(oldTbody);

    const oldByKey = buildRowKeyMap(oldTbody);
    const newByKey = buildRowKeyMap(newTbody);
    if (!oldByKey || !newByKey) {
      const newRows = Array.from(newTbody.children);
      oldTbody.replaceChildren(...newRows);
      restoreScrollPosition(oldWrapper, oldTbody, savedScrollTop, savedScrollLeft, null);
      restoreRowFocus(oldWrapper, oldTbody, focusInfo);
      processed.push(...newRows);
      return;
    }

    const newRows = Array.from(newTbody.children);
    const newKeySet = new Set(newByKey.keys());
    let anchor = null;
    let mutated = false;
    const markMutated = () => {
      if (mutated) return;
      if (savedScrollTop > 0) {
        anchor = captureScrollAnchor(oldWrapper, oldTable, oldTbody, newKeySet);
      }
      mutated = true;
    };

    for (const [key, oldRow] of oldByKey) {
      if (!newKeySet.has(key)) {
        markMutated();
        oldRow.remove();
      }
    }

    let cursor = oldTbody.firstElementChild;
    for (const newRow of newRows) {
      const key = newRow.getAttribute("data-row-key");
      const existing = oldByKey.get(key);
      if (existing) {
        if (normalizeRowHtml(existing) === normalizeRowHtml(newRow)) {
          syncCsrfTokens(existing, newRow);
          if (existing !== cursor) {
            markMutated();
            moveNodeBefore(oldTbody, existing, cursor);
          } else {
            cursor = cursor.nextElementSibling;
          }
        } else {
          markMutated();
          if (existing === cursor) {
            cursor = existing.nextElementSibling;
            existing.replaceWith(newRow);
          } else {
            oldTbody.insertBefore(newRow, cursor);
            existing.remove();
          }
          processed.push(newRow);
        }
      } else {
        markMutated();
        oldTbody.insertBefore(newRow, cursor);
        processed.push(newRow);
      }
    }

    if (mutated) {
      restoreScrollPosition(oldWrapper, oldTbody, savedScrollTop, savedScrollLeft, anchor);
      restoreRowFocus(oldWrapper, oldTbody, focusInfo);
    }
  };

  const findDirectChild = (parent, className) => {
    for (const child of parent.children) {
      if (child.classList.contains(className)) return child;
    }
    return null;
  };

  if (window.htmx) {
    window.htmx.defineExtension("preserve-scroll", {
      handleSwap(swapStyle, target, fragment) {
        if (swapStyle !== "innerHTML" || target?.dataset?.preserveScroll !== "true") {
          return false;
        }
        const oldWrapper = findDirectChild(target, "table-wrapper");
        const newWrapper = findDirectChild(fragment, "table-wrapper");
        if (
          !oldWrapper ||
          !newWrapper ||
          !oldWrapper.querySelector(":scope > table > tbody") ||
          !newWrapper.querySelector(":scope > table > tbody")
        ) {
          return false;
        }

        const processed = [];
        syncRegionChrome(target, fragment, oldWrapper, newWrapper, processed);
        reconcileTableWrapper(oldWrapper, newWrapper, processed);
        return processed;
      },
    });
  }

  document.body.addEventListener("htmx:beforeSwap", (event) => {
    const status = event.detail.xhr?.status;
    if (status === 400 || status === 403 || status === 404 || status === 409 || status === 422) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
    const target = event.detail.target;
    if (!target || target.dataset?.preserveScroll !== "true") return;
    const isBackgroundPoll =
      event.detail.elt === target && !event.detail.requestConfig?.triggeringEvent;
    if (!isBackgroundPoll) {
      pendingPollSwaps.delete(target);
      return;
    }
    if (!event.detail.shouldSwap || event.detail.isError) return;
    const wrapper = target.querySelector(":scope > .table-wrapper");
    if (wrapper && scrollingWrappers.has(wrapper) && wrapper.isConnected) {
      pendingPollSwaps.set(target, {
        html: event.detail.serverResponse,
        swapSpec: { swapStyle: "innerHTML", swapDelay: 0, settleDelay: 20 },
      });
      event.detail.shouldSwap = false;
    }
  });
  document.body.addEventListener("htmx:afterRequest", (event) => {
    const elt = event.detail.elt;
    if (event.detail.successful && elt?.dataset?.resetOnSuccess === "true") {
      elt.reset();
    }

    const formId = elt?.id;
    if (formId !== "create-order-form" && formId !== "import-orders-form") return;

    const feedback = document.getElementById("order-form-feedback");
    if (feedback) feedback.replaceChildren();

    const status = event.detail.xhr?.status;
    const ok = Boolean(event.detail.successful) && status >= 200 && status < 300;
    if (ok) {
      if (typeof selectWorkspaceTab === "function") selectWorkspaceTab("orders");
      if (formId === "create-order-form" && typeof elt.reset === "function") {
        elt.reset();
      }
      return;
    }
    if (status === 422 || status === 409) {
      if (typeof selectWorkspaceTab === "function") selectWorkspaceTab("sending");
      const banner = document.querySelector("#orders-table-region .banner");
      if (feedback && banner) {
        feedback.appendChild(banner.cloneNode(true));
      }
    }
  });
  document.body.addEventListener("htmx:afterSwap", () => {
    syncServerClockOffset();
    updateClockAndCountdown();
    initFields(document);
    if (typeof syncOrdersTabCount === "function") syncOrdersTabCount();
    if (typeof applyOrderFilters === "function") applyOrderFilters();
    if (typeof applyLogFilters === "function") applyLogFilters();
  });

  // 6c. Workspace tabs, client filters, and order notional preview
  const TAB_STORAGE_KEY = "le_active_tab";
  const QUEUED_STATUSES = new Set(["PENDING", "PREWARMING", "PREWARMED", "SUBMITTING"]);
  const DONE_STATUSES = new Set(["SUBMITTED", "DRY_RUN_DONE"]);
  const ISSUE_STATUSES = new Set(["FAILED", "CANCELLED", "UNKNOWN"]);

  let selectWorkspaceTab = () => {};
  let syncOrdersTabCount = () => {};
  let applyOrderFilters = () => {};
  let applyLogFilters = () => {};

  const formatGrouped = (n) =>
    new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 }).format(n);

  const initTabs = () => {
    const tablist = document.querySelector('.workspace-tabs [role="tablist"]');
    if (!tablist) return;
    const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
    const panels = Array.from(document.querySelectorAll(".tab-panels [role='tabpanel']"));
    if (!tabs.length || !panels.length) return;

    const tabById = new Map(tabs.map((tab) => [tab.dataset.tab, tab]));
    const panelById = new Map(panels.map((panel) => [panel.dataset.tab, panel]));

    selectWorkspaceTab = (tabId, { focus = false, updateHash = true } = {}) => {
      let nextId = tabId;
      if (!tabById.has(nextId)) nextId = "orders";
      tabs.forEach((tab) => {
        const selected = tab.dataset.tab === nextId;
        tab.setAttribute("aria-selected", String(selected));
        tab.tabIndex = selected ? 0 : -1;
        if (selected && focus) {
          tab.focus();
          tab.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
      });
      panels.forEach((panel) => {
        const selected = panel.dataset.tab === nextId;
        if (selected) {
          panel.removeAttribute("hidden");
        } else {
          panel.setAttribute("hidden", "until-found");
        }
      });
      try {
        sessionStorage.setItem(TAB_STORAGE_KEY, nextId);
      } catch (_err) {
        /* ignore quota / private mode */
      }
      if (updateHash) {
        const url = new URL(window.location.href);
        url.hash = nextId === "orders" ? "" : nextId;
        history.replaceState(null, "", url);
      }
    };

    tablist.addEventListener("click", (event) => {
      const tab = event.target.closest?.('[role="tab"]');
      if (!tab || !tablist.contains(tab)) return;
      selectWorkspaceTab(tab.dataset.tab, { focus: true });
    });

    tablist.addEventListener("keydown", (event) => {
      const current = event.target.closest?.('[role="tab"]');
      if (!current || !tablist.contains(current)) return;
      const rtl = document.documentElement.dir === "rtl";
      const idx = tabs.indexOf(current);
      if (idx < 0) return;
      let nextIdx = idx;
      if (event.key === "ArrowRight") nextIdx = rtl ? idx - 1 : idx + 1;
      else if (event.key === "ArrowLeft") nextIdx = rtl ? idx + 1 : idx - 1;
      else if (event.key === "Home") nextIdx = 0;
      else if (event.key === "End") nextIdx = tabs.length - 1;
      else return;
      event.preventDefault();
      nextIdx = (nextIdx + tabs.length) % tabs.length;
      selectWorkspaceTab(tabs[nextIdx].dataset.tab, { focus: true });
    });

    document.addEventListener("click", (event) => {
      const switcher = event.target.closest?.("[data-switch-tab]");
      if (!switcher) return;
      selectWorkspaceTab(switcher.getAttribute("data-switch-tab"), { focus: true });
    });

    const panelsRoot = document.querySelector(".tab-panels");
    if (panelsRoot) {
      panelsRoot.addEventListener("beforematch", (event) => {
        const panel = event.target.closest?.('[role="tabpanel"]');
        if (!panel?.dataset?.tab) return;
        selectWorkspaceTab(panel.dataset.tab, { focus: false });
      });
    }

    const hash = (window.location.hash || "").replace(/^#/, "");
    let initial = hash;
    if (!tabById.has(initial)) {
      try {
        initial = sessionStorage.getItem(TAB_STORAGE_KEY) || "orders";
      } catch (_err) {
        initial = "orders";
      }
    }
    if (!tabById.has(initial)) initial = "orders";
    selectWorkspaceTab(initial, { updateHash: Boolean(hash && tabById.has(hash)) });
  };

  syncOrdersTabCount = () => {
    const countEl = document.querySelector("#orders-table-region [data-orders-count]");
    if (!countEl) return;
    const count = countEl.getAttribute("data-orders-count") || "0";
    const badge = document.getElementById("orders-tab-count");
    if (badge) badge.textContent = count;
    const visibleCount = document.getElementById("orders-visible-count");
    const template = visibleCount?.dataset.ordersTotalTemplate;
    if (visibleCount && template) visibleCount.textContent = template.replace("{count}", count);
  };

  applyOrderFilters = () => {
    const activePill = document.querySelector(
      '[data-order-filter-group] .filter-pill[aria-pressed="true"]'
    );
    const filter = activePill?.getAttribute("data-order-filter") || "all";
    const query = (document.getElementById("orders-search")?.value || "")
      .trim()
      .toLowerCase();
    const rows = document.querySelectorAll("#orders-table-region tbody tr[data-order-status]");
    let visible = 0;
    rows.forEach((row) => {
      const status = row.getAttribute("data-order-status") || "";
      const search = (row.getAttribute("data-order-search") || "").toLowerCase();
      let statusOk = true;
      if (filter === "queued") statusOk = QUEUED_STATUSES.has(status);
      else if (filter === "done") statusOk = DONE_STATUSES.has(status);
      else if (filter === "issues") statusOk = ISSUE_STATUSES.has(status);
      const searchOk = !query || search.includes(query);
      const show = statusOk && searchOk;
      if (show) {
        row.removeAttribute("hidden");
        visible += 1;
      } else {
        row.setAttribute("hidden", "");
      }
    });
    const empty = document.getElementById("orders-filter-empty");
    if (empty) {
      const hasRows = rows.length > 0;
      empty.hidden = !(hasRows && visible === 0);
    }
  };

  applyLogFilters = () => {
    const activePill = document.querySelector(
      '[data-log-filter-group] .filter-pill[aria-pressed="true"]'
    );
    const filter = activePill?.getAttribute("data-log-filter") || "all";
    document.querySelectorAll("#logs-table-region tbody tr[data-log-level]").forEach((row) => {
      const level = row.getAttribute("data-log-level") || "";
      const show = filter === "all" || level === filter;
      if (show) row.removeAttribute("hidden");
      else row.setAttribute("hidden", "");
    });
  };

  document.addEventListener("click", (event) => {
    const orderPill = event.target.closest?.("[data-order-filter]");
    if (orderPill) {
      const group = orderPill.closest("[data-order-filter-group]");
      group?.querySelectorAll(".filter-pill").forEach((pill) => {
        pill.setAttribute("aria-pressed", String(pill === orderPill));
      });
      applyOrderFilters();
      return;
    }
    const logPill = event.target.closest?.("[data-log-filter]");
    if (logPill) {
      const group = logPill.closest("[data-log-filter-group]");
      group?.querySelectorAll(".filter-pill").forEach((pill) => {
        pill.setAttribute("aria-pressed", String(pill === logPill));
      });
      applyLogFilters();
    }
  });

  document.addEventListener("input", (event) => {
    if (event.target?.id === "orders-search") applyOrderFilters();
  });

  const updateOrderPreview = () => {
    const form = document.getElementById("create-order-form");
    const totalEl = document.getElementById("order-preview-total");
    const previewBox = totalEl?.closest(".order-preview");
    if (!form || !totalEl || !previewBox) return;

    const qty = Number(document.getElementById("order-qty")?.value);
    const price = Number(document.getElementById("order-price")?.value);
    const capRaw = document.getElementById("order-cap")?.value;
    const capInput = Number(capRaw);
    const defaultCap = Number(form.dataset.defaultCap);
    const cap = Number.isFinite(capInput) && capInput > 0
      ? capInput
      : Number.isFinite(defaultCap) && defaultCap > 0
        ? defaultCap
        : null;
    const dryRun = Boolean(document.getElementById("order-dry-run")?.checked);

    if (!Number.isFinite(qty) || qty <= 0 || !Number.isFinite(price) || price <= 0) {
      totalEl.innerHTML = `<span class="muted">${form.dataset.previewEnter || ""}</span>`;
      previewBox.removeAttribute("data-cap-state");
      return;
    }

    const total = qty * price;
    const toman = total / 10;
    let capState = "";
    let capLabel = "";
    if (cap != null) {
      if (total > cap) {
        capState = "exceeded";
        capLabel = form.dataset.previewCapExceeded || "";
      } else {
        capState = "ok";
        capLabel = form.dataset.previewCapOk || "";
      }
    }
    if (capState) previewBox.setAttribute("data-cap-state", capState);
    else previewBox.removeAttribute("data-cap-state");

    const modeLabel = dryRun
      ? form.dataset.previewModeDry || "Dry-run"
      : form.dataset.previewModeLive || "Live";

    totalEl.innerHTML = `
      <div class="order-preview-metric">
        <span class="muted">${form.dataset.previewIrr || ""}</span>
        <strong class="ltr-isolate">${formatGrouped(total)}</strong>
      </div>
      <div class="order-preview-metric">
        <span class="muted">${form.dataset.previewToman || ""}</span>
        <strong class="ltr-isolate">${formatGrouped(toman)}</strong>
      </div>
      <div class="order-preview-metric">
        <span class="badge ${dryRun ? "badge-warning" : "badge-danger"}">${modeLabel}</span>
        ${capLabel ? `<span class="badge ${capState === "exceeded" ? "badge-danger" : "badge-success"}">${capLabel}</span>` : ""}
      </div>
    `;
  };

  document.addEventListener("input", (event) => {
    const id = event.target?.id;
    if (id === "order-qty" || id === "order-price" || id === "order-cap") {
      updateOrderPreview();
    }
  });
  document.addEventListener("change", (event) => {
    if (event.target?.id === "order-dry-run") updateOrderPreview();
  });

  initTabs();
  syncOrdersTabCount();
  applyOrderFilters();
  applyLogFilters();
  updateOrderPreview();

  // 7. In-dashboard interactive EasyTrader login modal (WebSocket + CDP JPEG canvas)
  const openLoginBtn = document.getElementById("open-interactive-login-btn");
  const loginDialog = document.getElementById("easytrader-login-dialog");
  const loginCanvas = document.getElementById("easytrader-login-canvas");
  const loginStatus = document.getElementById("interactive-login-status");
  const loginTimer = document.getElementById("interactive-login-timer");
  const loginAlert = document.getElementById("interactive-login-alert");
  const loginFeedback = document.getElementById("interactive-login-feedback");
  const textForm = document.getElementById("interactive-text-form");
  const textInput = document.getElementById("interactive-text-input");
  const maskBtn = document.getElementById("interactive-mask-btn");
  const reloadBtn = document.getElementById("interactive-reload-btn");
  const saveNowBtn = document.getElementById("interactive-save-now-btn");

  if (openLoginBtn && loginDialog && loginCanvas) {
    const ctx = loginCanvas.getContext("2d");
    const VIEW_W = 1280;
    const VIEW_H = 800;
    const CONTROL_KEYS = new Set([
      "Enter",
      "Backspace",
      "Tab",
      "Delete",
      "ArrowLeft",
      "ArrowRight",
      "ArrowUp",
      "ArrowDown",
      "Home",
      "End",
      "PageUp",
      "PageDown",
    ]);

    let ws = null;
    let countdownHandle = null;
    let remainingSec = 0;
    let lastMoveSent = 0;
    let isDrawingFrame = false;
    let pendingFrameBlob = null;

    const showFeedback = (kind, message) => {
      if (!loginFeedback) return;
      loginFeedback.innerHTML = "";
      if (!message) return;
      const div = document.createElement("div");
      div.className = `banner banner-${kind}`;
      div.setAttribute("role", "alert");
      div.textContent = message;
      loginFeedback.appendChild(div);
    };

    const showModalAlert = (kind, message) => {
      if (!loginAlert) return;
      if (!message) {
        loginAlert.hidden = true;
        loginAlert.textContent = "";
        loginAlert.className = "banner";
        return;
      }
      loginAlert.hidden = false;
      loginAlert.className = `banner banner-${kind}`;
      loginAlert.textContent = message;
    };

    const setStatusBadge = (stateKey) => {
      if (!loginStatus) return;
      const map = {
        connecting: loginDialog.dataset.connecting,
        loading: loginDialog.dataset.stateLoading,
        login_page: loginDialog.dataset.stateLoginPage,
        auth_callback: loginDialog.dataset.stateAuthCallback,
        authenticated: loginDialog.dataset.stateAuthenticated,
        saving: loginDialog.dataset.stateSaving,
      };
      loginStatus.textContent = map[stateKey] || map.loading || "";
    };

    const renderTimer = () => {
      if (!loginTimer) return;
      if (remainingSec <= 0) {
        loginTimer.textContent = "";
        return;
      }
      const mins = Math.floor(remainingSec / 60);
      const secs = remainingSec % 60;
      const prefix = loginDialog.dataset.timerLabel || "";
      loginTimer.textContent = `${prefix} ${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
    };

    const stopTimer = () => {
      if (countdownHandle) {
        clearInterval(countdownHandle);
        countdownHandle = null;
      }
    };

    const startTimer = (seconds) => {
      stopTimer();
      remainingSec = Math.max(0, Number(seconds) || 0);
      renderTimer();
      countdownHandle = setInterval(() => {
        if (remainingSec > 0) remainingSec -= 1;
        renderTimer();
      }, 1000);
    };

    const sendWsJson = (payload) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify(payload));
      }
    };

    const drawFrameBlob = async (blob) => {
      if (!ctx) return;
      if (isDrawingFrame) {
        pendingFrameBlob = blob;
        return;
      }
      isDrawingFrame = true;
      try {
        if (typeof createImageBitmap === "function") {
          const bitmap = await createImageBitmap(blob);
          ctx.drawImage(bitmap, 0, 0, loginCanvas.width, loginCanvas.height);
          bitmap.close();
        }
      } catch (_err) {
        // Ignore transient decode errors for partial frames
      } finally {
        isDrawingFrame = false;
        if (pendingFrameBlob) {
          const next = pendingFrameBlob;
          pendingFrameBlob = null;
          drawFrameBlob(next);
        }
      }
    };

    const mapCanvasCoords = (clientX, clientY) => {
      const rect = loginCanvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return { x: 0, y: 0 };
      const x = Math.max(0, Math.min(VIEW_W, ((clientX - rect.left) / rect.width) * VIEW_W));
      const y = Math.max(0, Math.min(VIEW_H, ((clientY - rect.top) / rect.height) * VIEW_H));
      return { x: Math.round(x), y: Math.round(y) };
    };

    const closeSocket = (sendCancel) => {
      stopTimer();
      if (!ws) return;
      const activeWs = ws;
      ws = null;
      if (sendCancel && activeWs.readyState === WebSocket.OPEN) {
        try {
          activeWs.send(JSON.stringify({ type: "cancel" }));
        } catch (_err) {
          // Ignore send error during close
        }
      }
      if (
        activeWs.readyState === WebSocket.OPEN ||
        activeWs.readyState === WebSocket.CONNECTING
      ) {
        activeWs.close();
      }
    };

    const refreshDashboardPanels = () => {
      if (window.htmx) {
        window.htmx.ajax("GET", "/partials/status", {
          target: "#status-bar-region",
          swap: "innerHTML",
        });
        window.htmx.ajax("GET", "/partials/logs", {
          target: "#logs-table-region",
          swap: "innerHTML",
        });
      }
    };

    const reasonMessage = (reason) => {
      const map = {
        timeout: loginDialog.dataset.closedTimeout,
        idle_timeout: loginDialog.dataset.closedIdle,
        preempted: loginDialog.dataset.closedPreempted,
        replaced: loginDialog.dataset.closedReplaced,
      };
      return map[reason] || loginDialog.dataset.closedDisconnected || "";
    };

    loginCanvas.addEventListener("pointerdown", (e) => {
      loginCanvas.focus({ preventScroll: true });
      const pt = mapCanvasCoords(e.clientX, e.clientY);
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      sendWsJson({ type: "mouse", action: "down", x: pt.x, y: pt.y, button: btn });
    });

    loginCanvas.addEventListener("pointerup", (e) => {
      const pt = mapCanvasCoords(e.clientX, e.clientY);
      const btn = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
      sendWsJson({ type: "mouse", action: "up", x: pt.x, y: pt.y, button: btn });
    });

    loginCanvas.addEventListener("pointermove", (e) => {
      const now = performance.now();
      if (now - lastMoveSent < 45) return;
      lastMoveSent = now;
      const pt = mapCanvasCoords(e.clientX, e.clientY);
      sendWsJson({ type: "mouse", action: "move", x: pt.x, y: pt.y });
    });

    loginCanvas.addEventListener("contextmenu", (e) => e.preventDefault());

    loginCanvas.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        const pt = mapCanvasCoords(e.clientX, e.clientY);
        sendWsJson({
          type: "wheel",
          x: pt.x,
          y: pt.y,
          deltaX: Math.round(e.deltaX),
          deltaY: Math.round(e.deltaY),
        });
      },
      { passive: false }
    );

    loginCanvas.addEventListener("keydown", (e) => {
      if (e.key === "Escape") return;
      if (CONTROL_KEYS.has(e.key)) {
        e.preventDefault();
        sendWsJson({ type: "key", action: "press", key: e.key });
        return;
      }
      if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        sendWsJson({ type: "text", text: e.key });
      }
    });

    loginCanvas.addEventListener("paste", (e) => {
      const pasted = e.clipboardData?.getData("text");
      if (!pasted) return;
      e.preventDefault();
      sendWsJson({ type: "text", text: pasted });
    });

    if (textForm && textInput) {
      textForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const value = textInput.value;
        if (!value) return;
        sendWsJson({ type: "text", text: value });
        textInput.value = "";
      });
    }

    if (maskBtn && textInput) {
      maskBtn.addEventListener("click", () => {
        const masked = textInput.type === "password";
        textInput.type = masked ? "text" : "password";
        maskBtn.setAttribute("aria-pressed", String(!masked));
        maskBtn.textContent = masked
          ? maskBtn.dataset.labelMask || "Mask"
          : maskBtn.dataset.labelUnmask || "Unmask";
      });
    }

    for (const btn of loginDialog.querySelectorAll("[data-interactive-key]")) {
      btn.addEventListener("click", () => {
        const key = btn.getAttribute("data-interactive-key");
        if (key) sendWsJson({ type: "key", action: "press", key });
      });
    }

    reloadBtn?.addEventListener("click", () => sendWsJson({ type: "reload" }));
    saveNowBtn?.addEventListener("click", () => sendWsJson({ type: "save_now" }));

    loginDialog.addEventListener("close", () => {
      loginDialog.returnValue = "";
      closeSocket(true);
    });

    openLoginBtn.addEventListener("click", async () => {
      openLoginBtn.disabled = true;
      showFeedback("", "");
      showModalAlert("", "");
      try {
        const resp = await fetch("/session/interactive/start", {
          method: "POST",
          headers: {
            "X-CSRF-Token": csrfMeta?.content || "",
            Accept: "application/json",
          },
        });
        if (resp.status === 401) {
          window.location.assign("/login");
          return;
        }
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.ws_path) {
          showFeedback(
            "warning",
            data.detail || loginDialog.dataset.errStart || "Failed to start interactive login."
          );
          return;
        }

        if (ctx) {
          ctx.fillStyle = "#111827";
          ctx.fillRect(0, 0, loginCanvas.width, loginCanvas.height);
        }
        setStatusBadge("connecting");
        startTimer(data.timeout_seconds || 300);
        if (textInput) textInput.value = "";
        loginDialog.showModal();

        const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
        const wsUrl = `${wsProto}//${window.location.host}${data.ws_path}`;
        let finishedCleanly = false;

        ws = new WebSocket(wsUrl);
        ws.binaryType = "arraybuffer";

        ws.addEventListener("message", (evt) => {
          if (evt.data instanceof ArrayBuffer) {
            drawFrameBlob(new Blob([evt.data], { type: "image/jpeg" }));
            return;
          }
          let msg;
          try {
            msg = JSON.parse(evt.data);
          } catch (_err) {
            return;
          }
          if (msg.type === "ready") {
            setStatusBadge("loading");
            startTimer(msg.timeout_seconds || data.timeout_seconds || 300);
          } else if (msg.type === "status") {
            setStatusBadge(msg.state);
            if (Number.isFinite(msg.remaining_seconds)) {
              remainingSec = Math.max(0, Number(msg.remaining_seconds));
              renderTimer();
            }
          } else if (msg.type === "warning" && msg.code === "still_on_login") {
            showModalAlert("warning", loginDialog.dataset.warnStillLogin || "");
          } else if (msg.type === "error") {
            showModalAlert("error", msg.message || loginDialog.dataset.errStart || "");
          } else if (msg.type === "saved") {
            finishedCleanly = true;
            closeSocket(false);
            if (loginDialog.open) loginDialog.close();
            const tpl =
              loginDialog.dataset.savedBanner ||
              "EasyTrader session saved automatically ({cookies} cookies).";
            showFeedback("success", tpl.replace("{cookies}", String(msg.cookies ?? 0)));
            refreshDashboardPanels();
          } else if (msg.type === "closed") {
            finishedCleanly = true;
            const msgText = reasonMessage(msg.reason);
            closeSocket(false);
            if (loginDialog.open) loginDialog.close();
            if (msg.reason !== "cancelled" && msgText) {
              showFeedback("warning", msgText);
            }
          }
        });

        ws.addEventListener("close", () => {
          stopTimer();
          if (!finishedCleanly && loginDialog.open) {
            showModalAlert("warning", loginDialog.dataset.closedDisconnected || "");
          }
        });
      } catch (_err) {
        showFeedback(
          "error",
          loginDialog.dataset.errStart || "Could not start interactive login session."
        );
      } finally {
        openLoginBtn.disabled = false;
      }
    });
  }
})();
