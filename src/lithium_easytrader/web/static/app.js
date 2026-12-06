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
