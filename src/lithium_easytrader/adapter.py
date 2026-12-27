"""Decoupled EasyTrader (https://d.easytrader.ir/) Playwright UI adapter."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

from .config import SelectorsConfig
from .ledger import OrderRecord
from .outcomes import OutcomeMonitor
from .timeutil import (
    average_edge_samples,
    filter_edge_samples,
    normalize_symbol_key,
    now_tehran,
)

logger = logging.getLogger(__name__)
_API_OUTCOMES: ContextVar[_ApiOutcomeBuffer | None] = ContextVar(
    "api_outcomes_buffer", default=None
)
_API_CURSOR: ContextVar[int] = ContextVar("api_outcomes_cursor", default=0)

# Opening click runs inside the page against an absolute wall-clock epoch ms
# target so Python->Chromium CDP IPC transit time does not shift dispatch late.
# Wakes setTimeout slightly early and finishes the last <= 5ms with a bounded spin.
IN_PAGE_CLICK_JS = """(btn, targetEpochMs) => new Promise((resolve) => {
    const SPIN_LEAD_MS = 5;
    const MAX_SPIN_MS = 12;
    const origin = performance.now();
    const targetNum = Number(targetEpochMs);
    const delay = Number.isFinite(targetNum) ? Math.max(0, targetNum - Date.now()) : 0;
    const target = origin + delay;
    let rearm = 0;
    const fire = () => {
        const rem = target - performance.now();
        if (rem > SPIN_LEAD_MS && rearm < 10) {
            rearm += 1;
            setTimeout(fire, Math.max(0, rem - SPIN_LEAD_MS));
            return;
        }
        const wallRem = Number.isFinite(targetNum) ? targetNum - Date.now() : 0;
        if (wallRem > SPIN_LEAD_MS && rearm < 10) {
            rearm += 1;
            setTimeout(fire, Math.max(0, wallRem - SPIN_LEAD_MS));
            return;
        }
        if (rem > 0 || wallRem > 0) {
            const spinDeadline = performance.now() + MAX_SPIN_MS;
            while (performance.now() < spinDeadline) {
                const monoDone = performance.now() >= target;
                const wallDone = !Number.isFinite(targetNum) || Date.now() >= targetNum;
                if (monoDone && wallDone) break;
            }
        }
        const started = performance.now();
        const started_epoch_ms = Date.now();
        const connected = Boolean(btn && btn.isConnected);
        const disabled = Boolean(btn && btn.disabled);
        let dispatched = false;
        let error = null;
        const onHit = () => { dispatched = true; };
        if (connected && !disabled) {
            btn.addEventListener('click', onHit, {capture: true, once: true});
        }
        try {
            if (connected && !disabled) {
                btn.click();
            }
        } catch (err) {
            error = String(err);
        } finally {
            if (btn) {
                try { btn.removeEventListener('click', onHit, {capture: true}); } catch (_) {}
            }
        }
        const disabled_after = Boolean(btn && btn.disabled);
        const completed = performance.now();
        resolve({
            origin,
            resolved_at: performance.now(),
            event: {
                started,
                started_epoch_ms,
                completed,
                dispatched,
                disabled,
                disabled_after,
                connected,
                error,
            },
        });
    };
    setTimeout(fire, Math.max(0, delay - SPIN_LEAD_MS));
})"""

# Warm authenticated OMS server-time probe + HTTP/2/SW keep-alive executed in-page.
# Avoid cache-control/pragma headers so CORS preflights are not re-triggered.
IN_PAGE_OMS_CLOCK_PROBE_JS = """async ({ baseUrl, count, intervalMs, authHeader }) => {
    const cleanBase = String(baseUrl || '').replace(/\\/+$/, '');
    const total = Math.max(1, Number(count) || 1);
    const spacing = Math.max(0, Number(intervalMs) || 0);
    const headers = { Accept: 'application/json' };
    if (typeof authHeader === 'string' && authHeader.trim()) {
        headers.Authorization = authHeader.trim();
    }
    const samples = [];
    for (let i = 0; i < total; i++) {
        if (i > 0 && spacing > 0) {
            await new Promise((r) => setTimeout(r, spacing));
        }
        const t0Wall = Date.now();
        const t0Perf = performance.now();
        let status = null;
        let rttMs = null;
        let offsetMs = null;
        let error = null;
        let fatal = false;
        try {
            const resp = await fetch(`${cleanBase}/${t0Wall}`, {
                method: 'GET',
                credentials: 'include',
                headers,
            });
            rttMs = performance.now() - t0Perf;
            status = resp.status;
            if (!resp.ok) {
                error = `http_${resp.status}`;
                if (resp.status === 401 || resp.status === 403 || resp.status === 404) {
                    fatal = true;
                }
            } else {
                const payload = await resp.json();
                const serverTs = payload && typeof payload === 'object'
                    ? Number(payload.serverTimestamp)
                    : NaN;
                if (Number.isFinite(serverTs) && serverTs > 1500000000000) {
                    offsetMs = serverTs - (t0Wall + rttMs / 2.0);
                } else {
                    error = 'invalid_server_timestamp';
                }
            }
        } catch (err) {
            rttMs = performance.now() - t0Perf;
            error = err && err.name ? String(err.name) : 'fetch_error';
            fatal = true;
        }
        const entry = {
            index: i,
            status,
            rtt_ms: Number.isFinite(rttMs) ? Number(rttMs.toFixed(2)) : null,
            offset_ms: Number.isFinite(offsetMs) ? Number(offsetMs.toFixed(2)) : null,
        };
        if (error) {
            entry.error = String(error).slice(0, 120);
        }
        samples.push(entry);
        if (fatal) {
            break;
        }
    }
    return samples;
}"""

# Pre-network capture hook installed via page.add_init_script before navigating in
# in_page_fetch mode. Intercepts EasyTrader's own POST /core/api/v2/order request
# (fetch or XHR) strictly when window.__leCaptureActive === true and returns a
# synthetic 8701 rejection locally WITHOUT transmitting anything to the network.
ORDER_CAPTURE_HOOK_INIT_JS = """(() => {
    if (window.__leOrderHookInstalled) return;
    window.__leOrderHookInstalled = true;
    window.__leCaptureActive = false;
    window.__leCapturedOrder = null;

    const ORDER_PATH_RE = /\\/core\\/api\\/v2\\/order(?:\\/|$)/i;
    const SYNTHETIC_JSON = JSON.stringify({
        isSuccessful: false,
        message: 'local_template_capture',
        omsError: [{
            code: 8701,
            name: 'OmsCustomError',
            error: 'local_template_capture',
        }],
    });

    const resolveAbsUrl = (rawUrl) => {
        try {
            return new URL(String(rawUrl || ''), location.href).href;
        } catch (_) {
            return String(rawUrl || '');
        }
    };

    const isOrderPost = (method, rawUrl) => {
        if (String(method || 'GET').toUpperCase() !== 'POST') return false;
        try {
            const parsed = new URL(String(rawUrl || ''), location.href);
            return ORDER_PATH_RE.test(parsed.pathname);
        } catch (_) {
            return false;
        }
    };

    const headersToDict = (hdrs) => {
        const out = {};
        if (!hdrs) return out;
        try {
            if (typeof Headers !== 'undefined' && hdrs instanceof Headers) {
                hdrs.forEach((v, k) => { out[String(k)] = String(v); });
            } else if (Array.isArray(hdrs)) {
                for (const pair of hdrs) {
                    if (Array.isArray(pair) && pair.length >= 2) {
                        out[String(pair[0])] = String(pair[1]);
                    }
                }
            } else if (typeof hdrs === 'object') {
                for (const [k, v] of Object.entries(hdrs)) {
                    if (v !== undefined && v !== null) {
                        out[String(k)] = String(v);
                    }
                }
            }
        } catch (_) {}
        return out;
    };

    const origFetch = typeof window.fetch === 'function' ? window.fetch : null;
    if (origFetch) {
        window.fetch = async function(input, init) {
            try {
                if (window.__leCaptureActive) {
                    const isReq = typeof Request !== 'undefined' && input instanceof Request;
                    const rawUrl = isReq ? input.url : String(input || '');
                    const method = (init && init.method) || (isReq ? input.method : 'GET');
                    if (isOrderPost(method, rawUrl)) {
                        const headers = Object.assign(
                            {},
                            isReq ? headersToDict(input.headers) : {},
                            init && init.headers ? headersToDict(init.headers) : {},
                        );
                        let bodyStr = '';
                        if (init && typeof init.body === 'string') {
                            bodyStr = init.body;
                        } else if (isReq) {
                            try { bodyStr = await input.clone().text(); } catch (_) {}
                        }
                        window.__leCapturedOrder = {
                            url: resolveAbsUrl(rawUrl),
                            method: 'POST',
                            headers,
                            body: bodyStr,
                            transport: 'fetch',
                        };
                        window.__leCaptureActive = false;
                        return new Response(SYNTHETIC_JSON, {
                            status: 200,
                            headers: { 'Content-Type': 'application/json' },
                        });
                    }
                }
            } catch (_) {}
            return origFetch.apply(this, arguments);
        };
    }

    if (typeof XMLHttpRequest !== 'undefined') {
        const origOpen = XMLHttpRequest.prototype.open;
        const origSetHeader = XMLHttpRequest.prototype.setRequestHeader;
        const origSend = XMLHttpRequest.prototype.send;

        XMLHttpRequest.prototype.open = function(method, url) {
            this.__leMethod = method;
            this.__leUrl = url;
            this.__leHeaders = {};
            return origOpen.apply(this, arguments);
        };

        XMLHttpRequest.prototype.setRequestHeader = function(k, v) {
            if (this.__leHeaders && k !== undefined && v !== undefined) {
                this.__leHeaders[String(k)] = String(v);
            }
            return origSetHeader.apply(this, arguments);
        };

        XMLHttpRequest.prototype.send = function(body) {
            if (window.__leCaptureActive && isOrderPost(this.__leMethod, this.__leUrl)) {
                const absUrl = resolveAbsUrl(this.__leUrl);
                const bodyStr = typeof body === 'string' ? body : '';
                window.__leCapturedOrder = {
                    url: absUrl,
                    method: 'POST',
                    headers: Object.assign({}, this.__leHeaders || {}),
                    body: bodyStr,
                    transport: 'xhr',
                };
                window.__leCaptureActive = false;
                const xhr = this;
                const respVal = (() => {
                    if (xhr.responseType === 'json') {
                        try { return JSON.parse(SYNTHETIC_JSON); } catch (_) { return null; }
                    }
                    return SYNTHETIC_JSON;
                })();
                const defineRO = (prop, value) => {
                    try {
                        Object.defineProperty(xhr, prop, {
                            configurable: true,
                            get: () => value,
                        });
                    } catch (_) {}
                };
                defineRO('readyState', 4);
                defineRO('status', 200);
                defineRO('statusText', 'OK');
                defineRO('responseURL', absUrl);
                defineRO('responseText', SYNTHETIC_JSON);
                defineRO('response', respVal);
                xhr.getResponseHeader = (name) => (
                    String(name || '').toLowerCase() === 'content-type'
                        ? 'application/json'
                        : null
                );
                xhr.getAllResponseHeaders = () => 'content-type: application/json\\r\\n';
                setTimeout(() => {
                    try {
                        xhr.dispatchEvent(new Event('readystatechange'));
                    } catch (_) {}
                    try {
                        xhr.dispatchEvent(new ProgressEvent('load'));
                    } catch (_) {}
                    try {
                        xhr.dispatchEvent(new ProgressEvent('loadend'));
                    } catch (_) {}
                }, 0);
                return;
            }
            return origSend.apply(this, arguments);
        };
    }
})();"""

# Direct in-page POST /core/api/v2/order dispatch using the exact same bounded
# spin-timer as IN_PAGE_CLICK_JS. Does not await the fetch Promise so Playwright's
# request/response listeners track the in-flight POST immediately.
IN_PAGE_FETCH_JS = """({ url, headers, body, targetEpochMs, createDateTimeLiteral }) =>
    new Promise((resolve) => {
        const SPIN_LEAD_MS = 5;
        const MAX_SPIN_MS = 12;
        const origin = performance.now();
        const targetNum = Number(targetEpochMs);
        const delay = Number.isFinite(targetNum) ? Math.max(0, targetNum - Date.now()) : 0;
        const target = origin + delay;
        let finalBody = String(body || '');
        let rearm = 0;
        const fire = () => {
            const rem = target - performance.now();
            if (rem > SPIN_LEAD_MS && rearm < 10) {
                rearm += 1;
                setTimeout(fire, Math.max(0, rem - SPIN_LEAD_MS));
                return;
            }
            const wallRem = Number.isFinite(targetNum) ? targetNum - Date.now() : 0;
            if (wallRem > SPIN_LEAD_MS && rearm < 10) {
                rearm += 1;
                setTimeout(fire, Math.max(0, wallRem - SPIN_LEAD_MS));
                return;
            }
            if (
                typeof createDateTimeLiteral === 'string'
                && createDateTimeLiteral
                && finalBody.includes(createDateTimeLiteral)
            ) {
                finalBody = finalBody.replace(createDateTimeLiteral, new Date().toISOString());
            }
            if (rem > 0 || wallRem > 0) {
                const spinDeadline = performance.now() + MAX_SPIN_MS;
                while (performance.now() < spinDeadline) {
                    const monoDone = performance.now() >= target;
                    const wallDone = !Number.isFinite(targetNum) || Date.now() >= targetNum;
                    if (monoDone && wallDone) break;
                }
            }
            const started = performance.now();
            const started_epoch_ms = Date.now();
            let dispatched = false;
            let error = null;
            try {
                const p = window.fetch(url, {
                    method: 'POST',
                    credentials: 'include',
                    headers: headers || {},
                    body: finalBody,
                });
                if (p && typeof p.then === 'function') {
                    p.then(() => {}, () => {});
                }
                dispatched = true;
            } catch (err) {
                error = err && err.name ? String(err.name) : 'fetch_error';
            }
            const completed = performance.now();
            resolve({
                origin,
                resolved_at: performance.now(),
                event: {
                    started,
                    started_epoch_ms,
                    completed,
                    dispatched,
                    error,
                },
            });
        };
        setTimeout(fire, Math.max(0, delay - SPIN_LEAD_MS));
    })"""


PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
AUTH_CALLBACK_PATHS = ("auth-callback", "oidc-callback", "signin-oidc", "/auth/callback")
LOGIN_PATH_RE = re.compile(r"(^|[./_-])(login|signin|sso|auth)([./_-]|$)")
ORDER_API_PATH_RE = re.compile(r"/core/api/v2/order(?:/|$)", re.IGNORECASE)
BROKER_ORDERS_API_PATH_RE = re.compile(r"/core/api/order/?$", re.IGNORECASE)
BROKER_ORDER_PLACE_API_PATH_RE = re.compile(r"/ms/api/MarketSheet/order-place/?$", re.IGNORECASE)
BROKER_READONLY_BLOCK_PATH_RE = re.compile(
    r"(?:/core/api/v2/order(?:/|$)|/(?:cancel|delete|modify)(?:/|$))", re.IGNORECASE
)
SERVER_TIME_PATH_RE = re.compile(r"/easy/api/account/server-time/", re.IGNORECASE)
_DANGEROUS_BTN_WORDS = ("delete", "cancel", "edit", "حذف", "لغو", "ویرایش")
ISO_UTC_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$", re.IGNORECASE)


def normalize_numeric_text(text: str) -> str:
    """Convert Persian/Arabic digits to ASCII and strip grouping separators."""
    translated = text.translate(PERSIAN_ARABIC_DIGITS)
    return re.sub(r"[^\d]", "", translated)


def normalize_profile_account(raw: object) -> str:
    """Collapse whitespace. Non-text and blank profile labels are empty."""
    if not isinstance(raw, str):
        return ""
    return " ".join(raw.split())


def is_auth_callback_url(url: str) -> bool:
    """Return True if URL is an OIDC/SSO callback route currently exchanging tokens."""
    path = urlparse(url).path.lower()
    return any(marker in path for marker in AUTH_CALLBACK_PATHS)


def is_login_redirect_url(url: str) -> bool:
    """Return True if URL host/path (excluding query params & auth callbacks) indicates login."""
    if is_auth_callback_url(url):
        return False
    parsed = urlparse(url)
    target = f"{parsed.netloc}{parsed.path}".lower()
    return bool(LOGIN_PATH_RE.search(target))


def _origin_key(url: str) -> str | None:
    """Return normalized scheme://host[:port] origin key for http(s) URLs."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if scheme not in ("http", "https") or not netloc:
        return None
    return f"{scheme}://{netloc}"


def _extract_auth_header(headers: object) -> str | None:
    """Extract stripped Authorization header value from a mapping, case-insensitively."""
    if not isinstance(headers, dict):
        return None
    for key, val in headers.items():
        if isinstance(key, str) and key.lower() == "authorization" and isinstance(val, str):
            cleaned = val.strip()
            if cleaned:
                return cleaned
    return None


_ALLOWED_FETCH_HEADERS = frozenset({"content-type", "accept", "authorization"})
_BLOCKED_FETCH_HEADERS = frozenset(
    {
        "cache-control",
        "pragma",
        "cookie",
        "host",
        "origin",
        "referer",
        "content-length",
        "user-agent",
    }
)


def _sanitize_fetch_headers(raw_headers: object) -> dict[str, str]:
    """Filter captured order request headers to safe values without cache/cookie/hop headers."""
    out: dict[str, str] = {}
    has_accept = False
    has_content_type = False
    if isinstance(raw_headers, dict):
        for key, val in raw_headers.items():
            if not isinstance(key, str) or not isinstance(val, str):
                continue
            low = key.strip().lower()
            cleaned_val = val.strip()
            if not low or not cleaned_val:
                continue
            if (
                low in _BLOCKED_FETCH_HEADERS
                or low.startswith("sec-")
                or low.startswith("proxy-")
            ):
                continue
            if low in _ALLOWED_FETCH_HEADERS or low.startswith("x-"):
                canonical = (
                    "Authorization"
                    if low == "authorization"
                    else "Content-Type"
                    if low == "content-type"
                    else "Accept"
                    if low == "accept"
                    else key.strip()
                )
                out[canonical] = cleaned_val
                if low == "accept":
                    has_accept = True
                elif low == "content-type":
                    has_content_type = True
    if not has_accept:
        out["Accept"] = "application/json"
    if not has_content_type:
        out["Content-Type"] = "application/json"
    return out


@dataclass(frozen=True, slots=True)
class SessionCheckResult:
    """Result of verifying EasyTrader authentication status."""

    authenticated: bool
    status: Literal["valid", "expired", "unknown"]
    detail: str
    url: str
    account: str = ""


@dataclass(frozen=True, slots=True)
class SelectorProbe:
    """Diagnostic match outcome for a selector group."""

    group: str
    matched_selector: str | None
    count: int


@dataclass(frozen=True, slots=True)
class PrewarmResult:
    """Result of pre-warming an order ticket, carrying the pre-bound submit handle."""

    screenshot_name: str | None
    submit_selector: str | None
    submit_locator: Locator | None = None
    outcome_ready: bool = False
    oms_server_time: dict[str, object] | None = None


@dataclass(slots=True)
class ClickTiming:
    """Playwright click-call boundaries, NOT network sends or broker receipt times."""

    started_at: str
    started_offset_ms: float
    gap_ms: float | None
    completed_at: str | None = None
    duration_ms: float | None = None
    result: str = "IN_PROGRESS"
    dispatch_method: str = "playwright"
    button_disabled_before: bool | None = None
    button_disabled_after: bool | None = None


@dataclass(slots=True)
class AttemptTiming:
    """In-memory diagnostics; persisted only after execution has been finalized."""

    attempt: int
    started_at: str
    retry_interval_ms: int
    retry_window_ms: int
    confirm_wait_ms: int
    outcome: str = "IN_PROGRESS"
    outcome_detected_at: str | None = None
    timestamp_kind: str = "playwright_call_not_network_send"
    phase_ms: dict[str, float] = field(default_factory=dict)
    click_calls: list[ClickTiming] = field(default_factory=list)
    reason: str = ""
    retry_stop_reason: str = ""
    evidence_source: str = ""
    matched_selector: str = ""
    browser_observed_ms: float | None = None
    browser_click_ms: float | None = None
    browser_generation: int = 0
    retry_window_remaining_ms: float | None = None
    matched_text: str = ""
    click_trusted: bool | None = None
    observed_signals: list[dict[str, object]] = field(default_factory=list)


@dataclass(slots=True)
class _ExecutionTrace:
    started_mono: float = field(default_factory=lambda: time.perf_counter())
    previous_click_mono: float | None = None
    attempts: list[AttemptTiming] = field(default_factory=list)


@contextmanager
def _timed_phase(timing: AttemptTiming, name: str) -> Iterator[None]:
    started = time.perf_counter()
    try:
        yield
    finally:
        timing.phase_ms[name] = timing.phase_ms.get(name, 0.0) + round(
            (time.perf_counter() - started) * 1000.0, 3
        )


@dataclass(frozen=True, slots=True)
class SubmitOutcome:
    """Result of executing or dry-running an order."""

    status: Literal["SUBMITTED", "DRY_RUN_DONE", "FAILED", "UNKNOWN"]
    detail: str
    screenshot_name: str | None
    attempts: int = 1
    attempt_timings: tuple[AttemptTiming, ...] = ()
    http_responses: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class ClickToSendMeasurement:
    """Result of pre-open click-to-send lead sampling on a prewarmed page."""

    warmup_ms: float | None = None
    warm_samples_ms: tuple[float, ...] = ()
    probe_price: int | None = None
    touched_form: bool = False
    restored_ok: bool = True
    unexpected_accept: bool = False
    abort_reason: str | None = None
    refreshed_screenshot: str | None = None
    details: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OmsClockProbeResult:
    """Result of warm authenticated in-page OMS server-time probe or keep-alive."""

    ok: bool
    keepalive_only: bool = False
    auth_header_used: bool = False
    offset_ms: float | None = None
    rtt_ms: float | None = None
    probes_attempted: int = 0
    probes_valid: int = 0
    probes_kept: int = 0
    probes_dropped: int = 0
    samples: tuple[dict[str, object], ...] = ()
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class _OrderFetchTemplate:
    """Ephemeral in-memory order POST template captured pre-network for one page."""

    url: str
    body_json: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    symbol: str
    side: str
    quantity: int
    price: int
    create_datetime_iso_utc: str | None = None
    transport: str = ""


@dataclass(frozen=True, slots=True)
class OrderFetchTemplateCapture:
    """Sanitized status of pre-network order POST template capture (never holds tokens/payload)."""

    ok: bool
    escaped_network: bool = False
    restored_ok: bool = True
    reason: str | None = None
    details: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BrokerOrderStatus:
    """Sanitized live EasyTrader order status (never holds IDs, ISINs, or tokens)."""

    symbol: str
    side: str
    quantity: int
    executed_quantity: int
    price: int
    order_state: str
    created_at: str
    queue_place: int | None = None
    volume_ahead: int | None = None


@dataclass(frozen=True, slots=True)
class BrokerOrdersSnapshot:
    """Read-only snapshot of active orders and optional queue positions from EasyTrader."""

    authenticated: bool
    checked_at: str
    orders: tuple[BrokerOrderStatus, ...] = ()
    detail: str = ""
    queue_checked: bool = False


def _parse_broker_side(raw: object) -> str:
    """Normalize EasyTrader numeric or textual order side into 'buy', 'sell', or 'unknown'."""
    if isinstance(raw, bool):
        return "unknown"
    if raw == 0:
        return "buy"
    if raw == 1:
        return "sell"
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("0", "buy"):
            return "buy"
        if cleaned in ("1", "sell"):
            return "sell"
    return "unknown"


def _parse_optional_int(raw: object) -> int | None:
    """Parse an integer from int/float/string (supporting Persian digits & commas)."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) else None
    if isinstance(raw, str):
        digits = normalize_numeric_text(raw)
        if not digits:
            return None
        try:
            return int(digits)
        except ValueError:
            return None
    return None


def _extract_order_places(payload: object) -> dict[str, tuple[int | None, int | None]]:
    """Extract orderId -> (orderPlace, volumeAhead) from MarketSheet order-place payload."""
    rows: object
    if isinstance(payload, dict):
        rows = payload.get("orderPlaces")
    elif isinstance(payload, list):
        rows = payload
    else:
        return {}
    if not isinstance(rows, list):
        return {}
    out: dict[str, tuple[int | None, int | None]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("orderId")
        if raw_id is None:
            continue
        order_id = str(raw_id).strip()
        if not order_id:
            continue
        place = _parse_optional_int(row.get("orderPlace"))
        ahead = _parse_optional_int(row.get("volumeAhead"))
        out[order_id] = (place, ahead)
    return out


def _parse_raw_broker_orders(payload: object) -> list[dict[str, object]]:
    """Parse raw /core/api/order payload into internal dicts (keeping raw_id in memory only)."""
    rows: object
    if isinstance(payload, dict):
        rows = payload.get("orders")
    elif isinstance(payload, list):
        rows = payload
    else:
        return []
    if not isinstance(rows, list):
        return []
    parsed: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_id = str(row.get("id") or "").strip()
        symbol_name = str(row.get("symbolName") or "").strip()
        qty = _parse_optional_int(row.get("quantity")) or 0
        executed = _parse_optional_int(row.get("executedQuantity")) or 0
        price = _parse_optional_int(row.get("price")) or 0
        side = _parse_broker_side(row.get("side"))
        order_state = str(row.get("orderStateStr") or row.get("orderState") or "").strip()
        created_at = str(row.get("createDateTime") or "").strip()
        parsed.append(
            {
                "raw_id": raw_id,
                "symbol": symbol_name,
                "side": side,
                "quantity": qty,
                "executed_quantity": executed,
                "price": price,
                "order_state": order_state,
                "created_at": created_at,
            }
        )
    return parsed


def _reconstruct_in_page_click_timing(
    payload: dict[str, object],
    *,
    wall_before: datetime,
    wall_after: datetime,
    mono_before: float,
    mono_after: float,
) -> tuple[datetime, datetime, float]:
    """Map IN_PAGE_CLICK_JS event timestamps onto host wall and monotonic clocks."""
    ev = payload["event"]
    assert isinstance(ev, dict)
    origin = float(payload["origin"])  # type: ignore[arg-type]
    resolved_at = float(payload["resolved_at"])  # type: ignore[arg-type]
    ev_started = float(ev["started"])
    ev_completed = float(ev.get("completed", ev_started))
    wall_before_ms = wall_before.timestamp() * 1000.0
    wall_after_ms = wall_after.timestamp() * 1000.0
    raw_started_epoch = ev.get("started_epoch_ms")
    use_browser_epoch = (
        isinstance(raw_started_epoch, (int, float))
        and not isinstance(raw_started_epoch, bool)
        and math.isfinite(float(raw_started_epoch))
        and (wall_before_ms - 5.0) <= float(raw_started_epoch) <= (wall_after_ms + 5.0)
    )
    if use_browser_epoch:
        started_epoch = float(raw_started_epoch)  # type: ignore[arg-type]
        fired = datetime.fromtimestamp(started_epoch / 1000.0, tz=wall_before.tzinfo)
        completed = fired + timedelta(milliseconds=max(0.0, ev_completed - ev_started))
        fire_mono = mono_before + (started_epoch - wall_before_ms) / 1000.0
        return fired, completed, fire_mono
    js_ms = max(0.0, resolved_at - origin)
    ipc_half_ms = max(0.0, ((mono_after - mono_before) * 1000.0 - js_ms) / 2.0)
    wall_origin = wall_before + timedelta(milliseconds=ipc_half_ms)
    mono_origin = mono_before + ipc_half_ms / 1000.0
    fired = wall_origin + timedelta(milliseconds=ev_started - origin)
    completed = wall_origin + timedelta(milliseconds=ev_completed - origin)
    fire_mono = mono_origin + (ev_started - origin) / 1000.0
    return fired, completed, fire_mono


@dataclass(frozen=True, slots=True)
class _OmsOrderParseResult:
    status: Literal["SUBMITTED", "FAILED"] | None
    selector: str
    text: str
    reason: str
    api_summary: dict[str, object]


def _clean_oms_text(raw: object, *, limit: int = 160) -> str:
    """Collapse whitespace and truncate OMS response text safely."""
    if not isinstance(raw, str):
        return ""
    collapsed = " ".join(raw.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"


def _parse_oms_order_payload(
    payload: object, *, status_code: int | None
) -> _OmsOrderParseResult:
    """Parse sanitized EasyTrader POST /core/api/v2/order JSON without keeping IDs or tokens."""
    summary: dict[str, object] = {}
    if isinstance(payload, dict):
        raw_ok = payload.get("isSuccessful")
        if isinstance(raw_ok, bool):
            summary["isSuccessful"] = raw_ok
        raw_errors = payload.get("omsError")
        sanitized_errors: list[dict[str, object]] = []
        first_err_text = ""
        first_err_code: int | str | None = None
        first_err_name = ""
        if isinstance(raw_errors, list):
            for item in raw_errors[:4]:
                if not isinstance(item, dict):
                    continue
                code = item.get("code")
                name = _clean_oms_text(item.get("name"), limit=64)
                err_msg = _clean_oms_text(item.get("error"), limit=160)
                if code is not None and not isinstance(code, (int, str)):
                    code = str(code)[:32]
                entry: dict[str, object] = {}
                if code is not None:
                    entry["code"] = code
                if name:
                    entry["name"] = name
                if entry:
                    sanitized_errors.append(entry)
                if not first_err_text and err_msg:
                    first_err_text = err_msg
                if first_err_code is None and code is not None:
                    first_err_code = code
                if not first_err_name and name:
                    first_err_name = name
        if sanitized_errors:
            summary["oms_errors"] = sanitized_errors
        msg_text = _clean_oms_text(payload.get("message"), limit=160)
        display_text = msg_text or first_err_text
        if display_text:
            summary["message"] = display_text

        rejected = (
            raw_ok is False
            or bool(sanitized_errors)
            or (status_code is not None and 400 <= status_code < 500)
        )
        if rejected:
            if first_err_name and first_err_code is not None:
                sel = f"api:order:{first_err_name}:{first_err_code}"
            elif first_err_code is not None:
                sel = f"api:order:{first_err_code}"
            elif first_err_name:
                sel = f"api:order:{first_err_name}"
            elif status_code is not None and 400 <= status_code < 500:
                sel = f"api:order:http_{status_code}"
            else:
                sel = "api:order:rejected"
            fallback_msg = display_text or (
                f"HTTP {status_code}" if status_code is not None else "isSuccessful=false"
            )
            return _OmsOrderParseResult(
                status="FAILED",
                selector=sel,
                text=fallback_msg[:200],
                reason="broker_api_rejected",
                api_summary=summary,
            )

        if raw_ok is True and (status_code is None or status_code < 400):
            return _OmsOrderParseResult(
                status="SUBMITTED",
                selector=f"api:order:http_{status_code or 200}:ok",
                text=(display_text or "isSuccessful=true")[:200],
                reason="broker_api_accepted",
                api_summary=summary,
            )

    if status_code is not None and 400 <= status_code < 500:
        summary["api_http_error"] = status_code
        return _OmsOrderParseResult(
            status="FAILED",
            selector=f"api:order:http_{status_code}",
            text=f"HTTP {status_code}",
            reason="broker_api_rejected",
            api_summary=summary,
        )

    return _OmsOrderParseResult(
        status=None,
        selector="",
        text="",
        reason="",
        api_summary=summary,
    )


def _parse_oms_server_time_payload(
    payload: object, *, status_code: int | None
) -> dict[str, object] | None:
    """Extract sanitized diff/serverTimestamp fields from EasyTrader server-time JSON."""
    if not isinstance(payload, dict):
        return None
    diff_raw = payload.get("diff")
    ts_raw = payload.get("serverTimestamp")
    result: dict[str, object] = {}
    if status_code is not None:
        result["status"] = status_code
    if isinstance(diff_raw, (int, float)) and not isinstance(diff_raw, bool):
        result["diff_ms"] = round(float(diff_raw), 2)
    if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
        result["server_timestamp_ms"] = int(ts_raw)
    if "diff_ms" not in result and "server_timestamp_ms" not in result:
        return None
    result["observed_at"] = now_tehran().isoformat()
    return result


def _summarize_oms_clock_samples(
    sanitized: list[dict[str, object]],
    *,
    keepalive_only: bool,
    auth_used: bool,
    warmup: bool,
    total_count: int,
    first_error: str | None,
) -> OmsClockProbeResult:
    """Filter and average sanitized OMS server-time probe entries."""
    if keepalive_only:
        first = sanitized[0] if sanitized else None
        if (
            first is not None
            and first.get("status") == 200
            and isinstance(first.get("rtt_ms"), (int, float))
            and float(first["rtt_ms"]) > 0
        ):
            off_raw = first.get("offset_ms")
            off_num = float(off_raw) if isinstance(off_raw, (int, float)) else None
            return OmsClockProbeResult(
                ok=True,
                keepalive_only=True,
                auth_header_used=auth_used,
                offset_ms=off_num,
                rtt_ms=float(first["rtt_ms"]),
                probes_attempted=1,
                probes_valid=1,
                samples=tuple(sanitized),
            )
        return OmsClockProbeResult(
            ok=False,
            keepalive_only=True,
            auth_header_used=auth_used,
            probes_attempted=1,
            probes_valid=0,
            samples=tuple(sanitized),
            reason=first_error or "keepalive_failed",
        )

    readings: list[tuple[float, float]] = []
    for entry in sanitized:
        if warmup and int(entry["index"]) == 0:
            continue
        off_raw = entry.get("offset_ms")
        rtt_raw = entry.get("rtt_ms")
        if (
            entry.get("status") == 200
            and isinstance(off_raw, (int, float))
            and isinstance(rtt_raw, (int, float))
            and float(rtt_raw) > 0
        ):
            readings.append((float(off_raw), float(rtt_raw)))

    kept = filter_edge_samples(readings)
    averaged = average_edge_samples(readings)
    if averaged is None or len(kept) < 2:
        return OmsClockProbeResult(
            ok=False,
            keepalive_only=False,
            auth_header_used=auth_used,
            probes_attempted=len(sanitized) or total_count,
            probes_valid=len(readings),
            probes_kept=len(kept),
            probes_dropped=max(0, len(readings) - len(kept)),
            samples=tuple(sanitized),
            reason=first_error or "insufficient_warm_samples",
        )
    return OmsClockProbeResult(
        ok=True,
        keepalive_only=False,
        auth_header_used=auth_used,
        offset_ms=round(averaged[0], 2),
        rtt_ms=round(averaged[1], 2),
        probes_attempted=len(sanitized) or total_count,
        probes_valid=len(readings),
        probes_kept=len(kept),
        probes_dropped=len(readings) - len(kept),
        samples=tuple(sanitized),
    )


def _prepare_direct_body(raw_body: str, create_dt_literal: str | None) -> bytes:
    """Refresh captured UTC createDateTime literal if present and encode UTF-8 bytes."""
    body = raw_body
    if create_dt_literal and create_dt_literal in body:
        now_utc = datetime.now(UTC)
        iso_ms = now_utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now_utc.microsecond // 1000:03d}Z"
        body = body.replace(create_dt_literal, iso_ms, 1)
    return body.encode("utf-8")


async def _wait_until_direct_target(target_dt: datetime) -> None:
    """Cooperatively sleep until T-5ms, then run a bounded spin up to 12ms."""
    spin_lead_ms = 5.0
    max_spin_ms = 12.0
    for _ in range(12):
        rem_ms = (target_dt - now_tehran()).total_seconds() * 1000.0
        if rem_ms <= spin_lead_ms:
            break
        await asyncio.sleep((rem_ms - spin_lead_ms) / 1000.0)
    rem_ms = (target_dt - now_tehran()).total_seconds() * 1000.0
    if rem_ms <= 0:
        return
    target_mono = time.perf_counter() + rem_ms / 1000.0
    spin_deadline = time.perf_counter() + max_spin_ms / 1000.0
    while time.perf_counter() < spin_deadline:
        if time.perf_counter() >= target_mono and now_tehran() >= target_dt:
            break


@dataclass(frozen=True, slots=True)
class _ApiOutcomeEntry:
    seq: int
    status: Literal["SUBMITTED", "FAILED"]
    selector: str
    text: str
    observed_ms: float


@dataclass(frozen=True, slots=True)
class _ApiOutcomeMatch:
    status: Literal["SUBMITTED", "FAILED"]
    selector: str
    text: str
    reason: str
    observed_ms: float
    signals: tuple[dict[str, object], ...] = ()


class _ApiOutcomeBuffer:
    """Attempt-scoped buffer for parsed POST /core/api/v2/order JSON responses."""

    def __init__(self, *, started_mono: float) -> None:
        self.started_mono = started_mono
        self.event = asyncio.Event()
        self.version = 0
        self.next_seq = 0
        self.first_click_cursor: int | None = None
        self.req_seq: dict[int, int] = {}
        self.inflight_seqs: set[int] = set()
        self.settled_seqs: set[int] = set()
        self.ambiguous_seqs: set[int] = set()
        self.failed_network_seqs: set[int] = set()
        self.entries: list[_ApiOutcomeEntry] = []
        self.last_match: _ApiOutcomeMatch | None = None

    def mark(self) -> int:
        return self.next_seq

    def alloc_seq(self, req_key: int | None = None, *, track_inflight: bool = False) -> int:
        self.next_seq += 1
        if req_key is not None:
            self.req_seq[req_key] = self.next_seq
        if track_inflight:
            self.inflight_seqs.add(self.next_seq)
        return self.next_seq

    def seq_for_response(self, req_key: int | None) -> int:
        if req_key is not None and req_key in self.req_seq:
            return self.req_seq[req_key]
        return self.alloc_seq(req_key)

    def has_inflight(self, after_cursor: int) -> bool:
        return any(seq > after_cursor for seq in self.inflight_seqs)

    def has_ambiguous(self, after_cursor: int) -> bool:
        return any(seq > after_cursor for seq in self.ambiguous_seqs)

    def has_network_failure(self, after_cursor: int) -> bool:
        return any(seq > after_cursor for seq in self.failed_network_seqs)

    def record(
        self,
        *,
        seq: int,
        status: Literal["SUBMITTED", "FAILED"],
        selector: str,
        text: str,
    ) -> None:
        self.inflight_seqs.discard(seq)
        self.settled_seqs.add(seq)
        observed_ms = round((time.perf_counter() - self.started_mono) * 1000.0, 2)
        self.entries.append(
            _ApiOutcomeEntry(
                seq=seq,
                status=status,
                selector=selector,
                text=text,
                observed_ms=observed_ms,
            )
        )
        if len(self.entries) > 64:
            self.entries = self.entries[-64:]
        self.version += 1
        self.event.set()

    def finish_seq(
        self,
        seq: int,
        *,
        status: Literal["SUBMITTED", "FAILED"] | None = None,
        selector: str = "",
        text: str = "",
        network_failed: bool = False,
    ) -> None:
        if status in ("SUBMITTED", "FAILED"):
            self.record(seq=seq, status=status, selector=selector, text=text)
            return
        self.inflight_seqs.discard(seq)
        self.settled_seqs.add(seq)
        if network_failed:
            self.failed_network_seqs.add(seq)
        else:
            self.ambiguous_seqs.add(seq)
        self.version += 1
        self.event.set()

    def evaluate(
        self, cursor: int
    ) -> tuple[tuple[Literal["SUBMITTED", "FAILED"], str, str], _ApiOutcomeMatch] | None:
        floor = self.first_click_cursor if self.first_click_cursor is not None else 0
        relevant_all = [entry for entry in self.entries if entry.seq > min(cursor, floor)]
        signals = tuple(
            {
                "status": entry.status,
                "selector": entry.selector,
                "text": entry.text[:200],
                "observed_ms": entry.observed_ms,
                "seq": entry.seq,
            }
            for entry in relevant_all[-8:]
        )
        any_submitted = [
            entry for entry in self.entries if entry.seq > floor and entry.status == "SUBMITTED"
        ]
        if any_submitted:
            chosen = any_submitted[-1]
            match = _ApiOutcomeMatch(
                status="SUBMITTED",
                selector=chosen.selector,
                text=chosen.text,
                reason="broker_api_accepted",
                observed_ms=chosen.observed_ms,
                signals=signals,
            )
            return (("SUBMITTED", chosen.selector, chosen.text), match)
        attempt_failed = [
            entry for entry in self.entries if entry.seq > cursor and entry.status == "FAILED"
        ]
        if attempt_failed:
            chosen = attempt_failed[-1]
            match = _ApiOutcomeMatch(
                status="FAILED",
                selector=chosen.selector,
                text=chosen.text,
                reason="broker_api_rejected",
                observed_ms=chosen.observed_ms,
                signals=signals,
            )
            return (("FAILED", chosen.selector, chosen.text), match)
        return None

    async def wait_update(self, since_version: int) -> None:
        while self.version == since_version:
            self.event.clear()
            if self.version != since_version:
                return
            await self.event.wait()


@asynccontextmanager
async def _noop_slot():
    yield


class EasyTraderAdapter:
    """Encapsulates all d.easytrader.ir page interactions using selectors.yaml."""

    def __init__(self, selectors: SelectorsConfig, artifacts_dir: Path) -> None:
        self.selectors = selectors
        self.artifacts_dir = artifacts_dir
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._monitors: dict[Page, OutcomeMonitor] = {}
        # Ephemeral per-page, per-origin Authorization headers kept only in memory
        # so the T-5s in-page OMS server-time probe stays authenticated without
        # ever logging or persisting token values.
        self._page_auth_headers: dict[Page, dict[str, str]] = {}
        # Ephemeral per-page order POST templates captured pre-network for
        # in_page_fetch mode; cleared automatically on page close.
        self._page_order_templates: dict[Page, _OrderFetchTemplate] = {}

    def _remember_order_template(self, page: Page, template: _OrderFetchTemplate) -> None:
        if page not in self._page_order_templates and callable(getattr(page, "once", None)):
            with suppress(Exception):
                page.once("close", lambda _: self._page_order_templates.pop(page, None))
        self._page_order_templates[page] = template

    def _build_order_fetch_request(
        self, page: Page, order: OrderRecord
    ) -> dict[str, object] | None:
        tpl = self._page_order_templates.get(page)
        if tpl is None:
            return None
        if (
            tpl.symbol != order.symbol
            or tpl.side != order.side
            or tpl.quantity != order.quantity
            or tpl.price != order.price
        ):
            return None
        headers = dict(tpl.headers)
        fresher_auth = self._get_page_auth_header(page, tpl.url)
        if fresher_auth:
            headers["Authorization"] = fresher_auth
        page_origin = _origin_key(str(getattr(page, "url", "") or ""))
        target_origin = _origin_key(tpl.url)
        if (
            page_origin is not None
            and target_origin is not None
            and page_origin != target_origin
            and not headers.get("Authorization")
        ):
            return None
        return {
            "url": tpl.url,
            "headers": headers,
            "body": tpl.body_json,
            "createDateTimeLiteral": tpl.create_datetime_iso_utc,
        }

    def has_order_fetch_template(self, page: Page, order: OrderRecord) -> bool:
        """Return True when a verified, matching in-memory direct-fetch template is ready."""
        return self._build_order_fetch_request(page, order) is not None

    async def build_direct_http_headers(
        self,
        page: Page,
        target_url: str,
        *,
        base_headers: dict[str, str] | None = None,
        user_agent: str = "",
    ) -> dict[str, str]:
        """Build ephemeral in-memory headers including matching-URL cookies for direct HTTP."""
        headers: dict[str, str] = (
            dict(base_headers) if base_headers is not None else {"Accept": "application/json"}
        )
        fresher_auth = self._get_page_auth_header(page, target_url)
        if fresher_auth:
            headers["Authorization"] = fresher_auth
        page_origin = _origin_key(str(getattr(page, "url", "") or ""))
        if page_origin:
            headers["Origin"] = page_origin
            headers["Referer"] = f"{page_origin}/"
        cleaned_ua = user_agent.strip()
        if cleaned_ua:
            headers["User-Agent"] = cleaned_ua
        ctx = getattr(page, "context", None)
        cookies_fn = getattr(ctx, "cookies", None) if ctx is not None else None
        if callable(cookies_fn):
            with suppress(Exception):
                raw_cookies = cookies_fn([target_url])
                cookies = await raw_cookies if inspect.isawaitable(raw_cookies) else raw_cookies
                if isinstance(cookies, list):
                    pairs: list[str] = []
                    for item in cookies:
                        if not isinstance(item, dict):
                            continue
                        name = str(item.get("name") or "").strip()
                        val = item.get("value")
                        if name and isinstance(val, str):
                            pairs.append(f"{name}={val}")
                    if pairs:
                        headers["Cookie"] = "; ".join(pairs)
        return headers

    async def build_direct_http_order_request(
        self,
        page: Page,
        order: OrderRecord,
        *,
        user_agent: str = "",
    ) -> dict[str, object] | None:
        """Build ephemeral in-memory direct HTTP POST payload and headers from cached template."""
        base = self._build_order_fetch_request(page, order)
        if base is None:
            return None
        headers = await self.build_direct_http_headers(
            page,
            str(base["url"]),
            base_headers=dict(base["headers"]),  # type: ignore[arg-type]
            user_agent=user_agent,
        )
        return {
            "url": base["url"],
            "headers": headers,
            "body": base["body"],
            "createDateTimeLiteral": base["createDateTimeLiteral"],
        }

    async def install_order_capture_hook(self, page: Page) -> bool:
        """Install pre-network fetch/XHR template capture hook before navigating."""
        add_init = getattr(page, "add_init_script", None)
        if not callable(add_init):
            return False
        try:
            await add_init(ORDER_CAPTURE_HOOK_INIT_JS)
            return True
        except Exception:
            return False

    async def capture_order_fetch_template(
        self,
        page: Page,
        order: OrderRecord,
        prepared: PrewarmResult | None,
    ) -> OrderFetchTemplateCapture:
        """Click submit once with pre-network hook armed to capture an exact order POST template."""
        if self.selectors.confirm_button:
            return OrderFetchTemplateCapture(ok=False, reason="confirm_button_configured")
        if not callable(getattr(page, "evaluate", None)):
            return OrderFetchTemplateCapture(ok=False, reason="page_evaluate_unavailable")
        try:
            hook_ok = bool(await page.evaluate("() => Boolean(window.__leOrderHookInstalled)"))
        except Exception:
            hook_ok = False
        if not hook_ok:
            return OrderFetchTemplateCapture(ok=False, reason="capture_hook_not_installed")

        submit_loc = await self._resolve_submit_locator(page, prepared, prefer_prebound=True)
        if submit_loc is None:
            return OrderFetchTemplateCapture(ok=False, reason="submit_button_missing")

        escaped_network = False
        page_listener = False
        ctx_listener = False
        ctx = getattr(page, "context", None)

        def _watch_escape(req: object) -> None:
            nonlocal escaped_network
            with suppress(Exception):
                method = str(getattr(req, "method", "") or "").upper()
                if method != "POST":
                    return
                req_url = str(getattr(req, "url", "") or "")
                if ORDER_API_PATH_RE.search(urlparse(req_url).path):
                    escaped_network = True

        if callable(getattr(page, "on", None)) and callable(
            getattr(page, "remove_listener", None)
        ):
            with suppress(Exception):
                page.on("request", _watch_escape)
                page_listener = True
        if (
            ctx is not None
            and callable(getattr(ctx, "on", None))
            and callable(getattr(ctx, "remove_listener", None))
        ):
            with suppress(Exception):
                ctx.on("request", _watch_escape)
                ctx_listener = True

        async def _rebaseline_outcome_monitor() -> None:
            old_monitor = self._monitors.pop(page, None)
            if old_monitor is not None:
                with suppress(Exception):
                    await old_monitor.close()
            await asyncio.sleep(0.05)
            await self._prepare_outcome_monitor(page)

        captured: object = None
        capture_exc: Exception | None = None
        try:
            await page.evaluate(
                "() => { window.__leCapturedOrder = null; window.__leCaptureActive = true; }"
            )
            await submit_loc.evaluate(
                "(btn) => { if (btn && btn.isConnected && !btn.disabled) btn.click(); }"
            )
            deadline = time.perf_counter() + 1.5
            while time.perf_counter() < deadline:
                if escaped_network:
                    break
                captured = await page.evaluate("() => window.__leCapturedOrder")
                if captured is not None:
                    break
                await asyncio.sleep(0.02)
        except Exception as exc:
            capture_exc = exc
        finally:
            with suppress(Exception):
                val = await page.evaluate(
                    """() => {
                        window.__leCaptureActive = false;
                        const out = window.__leCapturedOrder;
                        window.__leCapturedOrder = null;
                        return out;
                    }"""
                )
                if captured is None and val is not None:
                    captured = val
            if page_listener:
                with suppress(Exception):
                    page.remove_listener("request", _watch_escape)
            if ctx_listener and ctx is not None:
                with suppress(Exception):
                    ctx.remove_listener("request", _watch_escape)

        if escaped_network:
            self._page_order_templates.pop(page, None)
            return OrderFetchTemplateCapture(
                ok=False, escaped_network=True, reason="capture_network_escaped"
            )
        if capture_exc is not None:
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(
                ok=False, reason=f"capture_error:{type(capture_exc).__name__}"
            )
        if not isinstance(captured, dict):
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_timeout_or_empty")

        raw_url = str(captured.get("url") or "").strip()
        parsed_url = urlparse(raw_url)
        if (
            parsed_url.scheme.lower() not in ("http", "https")
            or not parsed_url.netloc
            or not ORDER_API_PATH_RE.search(parsed_url.path)
        ):
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_invalid_url")

        body_str = captured.get("body")
        if not isinstance(body_str, str) or not body_str.strip():
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_empty_body")
        try:
            body_obj = json.loads(body_str)
        except Exception:
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_invalid_json")
        if not isinstance(body_obj, dict):
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_invalid_json")
        order_obj = body_obj.get("order") if isinstance(body_obj.get("order"), dict) else body_obj
        if isinstance(order_obj.get("price"), bool) or isinstance(order_obj.get("quantity"), bool):
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_missing_price_or_qty")
        try:
            cap_price = int(order_obj["price"])
            cap_qty = int(order_obj["quantity"])
        except Exception:
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_missing_price_or_qty")
        if cap_price != order.price or cap_qty != order.quantity:
            await _rebaseline_outcome_monitor()
            return OrderFetchTemplateCapture(ok=False, reason="capture_ticket_mismatch")

        raw_dt = order_obj.get("createDateTime")
        create_dt_literal = (
            raw_dt
            if isinstance(raw_dt, str) and ISO_UTC_DATETIME_RE.match(raw_dt)
            else None
        )
        sanitized_headers = _sanitize_fetch_headers(captured.get("headers"))
        auth_val = sanitized_headers.get("Authorization")
        if auth_val:
            self._remember_page_auth_header(page, raw_url, auth_val)
        else:
            fresher_auth = self._get_page_auth_header(page, raw_url)
            if fresher_auth:
                sanitized_headers["Authorization"] = fresher_auth

        # Verify ticket form stayed intact (refill if EasyTrader cleared inputs on synthetic 8701)
        # and reinstall OutcomeMonitor so any synthetic 8701 toast is cleanly baselined.
        fill_timeout_ms = min(self.selectors.action_timeout_ms, 2000)
        try:
            _, qty_loc = await self._find_first(
                page, self.selectors.quantity_input, timeout_ms=1000
            )
            _, price_loc = await self._find_first(page, self.selectors.price_input, timeout_ms=1000)
            if qty_loc is not None and normalize_numeric_text(await qty_loc.input_value()) != str(
                order.quantity
            ):
                await qty_loc.fill(str(order.quantity), timeout=fill_timeout_ms)
            if price_loc is not None and normalize_numeric_text(
                await price_loc.input_value()
            ) != str(order.price):
                await price_loc.fill(str(order.price), timeout=fill_timeout_ms)
            if qty_loc is not None and normalize_numeric_text(await qty_loc.input_value()) != str(
                order.quantity
            ):
                return OrderFetchTemplateCapture(
                    ok=False, restored_ok=False, reason="capture_restore_mismatch"
                )
            if price_loc is not None and normalize_numeric_text(
                await price_loc.input_value()
            ) != str(order.price):
                return OrderFetchTemplateCapture(
                    ok=False, restored_ok=False, reason="capture_restore_mismatch"
                )
        except Exception:
            return OrderFetchTemplateCapture(
                ok=False, restored_ok=False, reason="capture_restore_error"
            )

        await _rebaseline_outcome_monitor()

        transport = str(captured.get("transport") or "")[:16]
        template = _OrderFetchTemplate(
            url=raw_url,
            body_json=body_str,
            headers=tuple(sanitized_headers.items()),
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            price=order.price,
            create_datetime_iso_utc=create_dt_literal,
            transport=transport,
        )
        self._remember_order_template(page, template)
        return OrderFetchTemplateCapture(
            ok=True,
            details={
                "host": parsed_url.netloc,
                "path": parsed_url.path,
                "transport": transport,
                "has_auth_header": bool(sanitized_headers.get("Authorization")),
                "has_create_datetime": create_dt_literal is not None,
                "order_keys": sorted(str(k) for k in order_obj),
            },
        )

    def _remember_page_auth_header(self, page: Page, url: str, auth_header: str) -> None:
        origin = _origin_key(url)
        cleaned = auth_header.strip()
        if not origin or not cleaned:
            return
        if page not in self._page_auth_headers:
            self._page_auth_headers[page] = {}
            if callable(getattr(page, "once", None)):
                with suppress(Exception):
                    page.once("close", lambda _: self._page_auth_headers.pop(page, None))
        self._page_auth_headers[page][origin] = cleaned

    def _get_page_auth_header(self, page: Page, url: str) -> str | None:
        origin = _origin_key(url)
        if not origin:
            return None
        return self._page_auth_headers.get(page, {}).get(origin)

    def _capture_request_auth_sync(self, page: Page, req: object, url: str) -> bool:
        auth = _extract_auth_header(getattr(req, "headers", None))
        if auth is None:
            return False
        self._remember_page_auth_header(page, url, auth)
        return True

    async def _capture_request_auth_async(self, page: Page, req: object, url: str) -> None:
        if self._capture_request_auth_sync(page, req, url):
            return
        all_headers_fn = getattr(req, "all_headers", None)
        if not callable(all_headers_fn):
            return
        with suppress(Exception):
            raw_coro = all_headers_fn()
            headers = (
                await asyncio.wait_for(raw_coro, timeout=0.2)
                if inspect.isawaitable(raw_coro)
                else raw_coro
            )
            auth = _extract_auth_header(headers)
            if auth is not None:
                self._remember_page_auth_header(page, url, auth)

    async def _find_first(
        self,
        page: Page,
        candidates: list[str],
        *,
        timeout_ms: int | None = None,
        require_visible: bool = True,
        template_vars: dict[str, str] | None = None,
    ) -> tuple[str | None, Locator | None]:
        resolved = [
            raw_selector.format(**template_vars) if template_vars else raw_selector
            for raw_selector in candidates
        ]
        # Fast non-blocking pass avoids waiting per-candidate when a later fallback matches
        for selector in resolved:
            locator = page.locator(selector).first
            try:
                if await locator.count() > 0 and (
                    not require_visible or await locator.is_visible()
                ):
                    return selector, locator
            except Exception:
                continue

        timeout = timeout_ms if timeout_ms is not None else self.selectors.action_timeout_ms
        per_candidate = max(400, min(timeout, 2500))
        state = "visible" if require_visible else "attached"

        for selector in resolved:
            locator = page.locator(selector).first
            try:
                await locator.wait_for(state=state, timeout=per_candidate)
                return selector, locator
            except Exception:
                continue
        return None, None

    async def _any_visible_now(self, page: Page, candidates: list[str]) -> str | None:
        for selector in candidates:
            try:
                loc = page.locator(selector).first
                if await loc.count() > 0 and await loc.is_visible():
                    return selector
            except Exception:
                continue
        return None

    async def _mark_visible_indicators(self, page: Page, candidates: list[str]) -> None:
        """Mark visible nodes in one browser round trip per selector, not per node."""
        js_mark = """elements => {
            const seen = (window.__leSeenIndicators ||= new WeakMap());
            for (const el of elements) seen.set(el, el.innerText.trim());
        }"""
        for selector in candidates:
            try:
                await page.locator(f"{selector} >> visible=true").evaluate_all(js_mark)
            except Exception:
                continue

    async def _find_fresh_visible_indicator(
        self, page: Page, candidates: list[str]
    ) -> tuple[str, str] | None:
        """Inspect text/freshness together, retaining native Playwright visibility rules."""
        js_find = """elements => {
            const seen = window.__leSeenIndicators;
            for (const el of elements) {
                const text = el.innerText.trim();
                if (!seen || seen.get(el) !== text) return text;
            }
            return null;
        }"""
        for selector in candidates:
            try:
                text = await page.locator(f"{selector} >> visible=true").evaluate_all(js_find)
                if text is not None:
                    return selector, text
            except Exception:
                continue
        return None

    def _is_retryable_rejection(self, error_text: str) -> bool:
        keywords = [kw.strip() for kw in self.selectors.retry_error_keywords if kw.strip()]
        if not keywords:
            return True
        lowered = error_text.lower()
        return any(kw.lower() in lowered for kw in keywords)

    async def _probe_group(
        self,
        page: Page,
        group: str,
        candidates: list[str],
        *,
        template_vars: dict[str, str] | None = None,
    ) -> SelectorProbe:
        matched_sel: str | None = None
        matched_count = 0
        for raw_sel in candidates:
            sel = raw_sel.format(**template_vars) if template_vars else raw_sel
            try:
                cnt = await page.locator(sel).count()
                if cnt > 0:
                    matched_sel = sel
                    matched_count = cnt
                    break
            except Exception:
                continue
        return SelectorProbe(group=group, matched_selector=matched_sel, count=matched_count)

    async def _goto_and_settle(self, page: Page) -> None:
        """Navigate to trade_url and wait for OIDC /auth-callback and SPA hydration to settle."""
        await page.goto(
            self.selectors.trade_url,
            wait_until="domcontentloaded",
            timeout=self.selectors.navigation_timeout_ms,
        )
        settle_seconds = max(0.5, self.selectors.navigation_timeout_ms / 1000.0)
        deadline = time.monotonic() + settle_seconds
        while True:
            if await self._any_visible_now(page, self.selectors.login_indicators):
                return
            current_url = page.url
            if (
                not is_auth_callback_url(current_url)
                and not is_login_redirect_url(current_url)
                and await self._any_visible_now(page, self.selectors.authenticated_indicators)
            ):
                return
            if time.monotonic() >= deadline:
                return
            await page.wait_for_timeout(250)

    async def _ensure_search_open(
        self, page: Page
    ) -> tuple[str | None, Locator | None, str | None]:
        """Open symbol search drawer if needed and return (input_sel, input_loc, trigger_sel)."""
        if await self._any_visible_now(page, self.selectors.symbol_search_input):
            sel, loc = await self._find_first(page, self.selectors.symbol_search_input)
            return sel, loc, None

        trigger_sel: str | None = None
        if self.selectors.symbol_search_trigger:
            trigger_sel, trigger_loc = await self._find_first(
                page, self.selectors.symbol_search_trigger, timeout_ms=3000
            )
            if trigger_loc is not None:
                await trigger_loc.click(timeout=self.selectors.action_timeout_ms)
                await page.wait_for_timeout(300)

        sel, loc = await self._find_first(page, self.selectors.symbol_search_input)
        return sel, loc, trigger_sel

    @staticmethod
    def _order_shot_prefix(order: OrderRecord, label: str) -> str:
        return f"u{order.user_id}__{order.order_key}_{label}"

    async def _capture_screenshot(self, page: Page, prefix: str) -> str | None:
        ts = now_tehran().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        safe_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", prefix)
        filename = f"{safe_prefix}_{ts}.png"
        target = self.artifacts_dir / filename
        try:
            await page.screenshot(path=str(target), full_page=False)
            return filename
        except Exception as exc:
            logger.warning("Failed to capture screenshot %s: %s", filename, exc)
            return None

    async def _check_login_or_redirect(self, page: Page) -> SessionCheckResult | None:
        current_url = page.url
        if is_login_redirect_url(current_url):
            return SessionCheckResult(
                authenticated=False,
                status="expired",
                detail=f"Redirected to login URL ({current_url})",
                url=current_url,
            )
        login_match = await self._any_visible_now(page, self.selectors.login_indicators)
        if login_match:
            return SessionCheckResult(
                authenticated=False,
                status="expired",
                detail=f"Login prompt visible (matched selector: {login_match})",
                url=current_url,
            )
        return None

    async def _read_profile_account(self, page: Page) -> str:
        """Footer account label. A miss or error returns '' and does not raise."""
        try:
            # 300ms ceiling so a stuck page cannot hold an order behind this read.
            raw = await asyncio.wait_for(
                page.evaluate(
                    """sel => {
                        const el = document.querySelector(sel);
                        if (!el) return "";
                        return el.innerText || el.textContent || "";
                    }""",
                    "desktop-footer .bottombar .font-bold > .truncate",
                ),
                timeout=0.3,
            )
        except Exception:
            return ""
        return normalize_profile_account(raw)

    async def check_session(self, page: Page) -> SessionCheckResult:
        """Navigate to trade_url and inspect whether session is authenticated."""
        await self._goto_and_settle(page)
        if expired := await self._check_login_or_redirect(page):
            return expired

        # Allow a brief bounded grace if OIDC /auth-callback is finishing token exchange
        if is_auth_callback_url(page.url):
            grace_s = min(3.0, max(0.3, self.selectors.navigation_timeout_ms / 4000.0))
            cb_deadline = time.monotonic() + grace_s
            while is_auth_callback_url(page.url) and time.monotonic() < cb_deadline:
                await page.wait_for_timeout(200)
                if expired := await self._check_login_or_redirect(page):
                    return expired
            if is_auth_callback_url(page.url):
                return SessionCheckResult(
                    authenticated=False,
                    status="expired",
                    detail=f"OIDC auth callback did not complete in time ({page.url})",
                    url=page.url,
                )

        # Poll all authenticated/login indicators concurrently within one bounded window
        poll_deadline = time.monotonic() + 3.5
        while True:
            if expired := await self._check_login_or_redirect(page):
                return expired
            auth_sel = await self._any_visible_now(page, self.selectors.authenticated_indicators)
            if auth_sel:
                return SessionCheckResult(
                    authenticated=True,
                    status="valid",
                    detail=f"Authenticated session verified (matched: {auth_sel})",
                    url=page.url,
                    account=await self._read_profile_account(page),
                )
            if time.monotonic() >= poll_deadline:
                break
            await page.wait_for_timeout(150)

        return SessionCheckResult(
            authenticated=False,
            status="unknown",
            detail=(
                "Neither authenticated nor login indicator matched; "
                "run verify-selectors against your live session"
            ),
            url=page.url,
        )

    async def inspect_selectors(
        self, page: Page, *, symbol: str | None = None
    ) -> list[SelectorProbe]:
        """Test all configured selector groups on the current page without clicking submit."""
        await self._goto_and_settle(page)
        await page.wait_for_timeout(500)

        results: list[SelectorProbe] = [
            await self._probe_group(
                page, "authenticated_indicators", self.selectors.authenticated_indicators
            ),
            await self._probe_group(page, "login_indicators", self.selectors.login_indicators),
            await self._probe_group(
                page, "symbol_search_trigger", self.selectors.symbol_search_trigger
            ),
        ]

        # Open symbol search drawer briefly if needed so search input/results can be probed
        _, search_loc, opened_by_trigger = await self._ensure_search_open(page)
        results.append(
            await self._probe_group(page, "symbol_search_input", self.selectors.symbol_search_input)
        )
        if symbol:
            if search_loc is not None:
                await search_loc.fill(symbol)
            res_sel, res_loc = await self._find_first(
                page,
                self.selectors.symbol_result_item_template,
                timeout_ms=2500,
                require_visible=False,
                template_vars={"symbol": symbol},
            )
            res_count = await page.locator(res_sel).count() if res_sel else 0
            results.append(
                SelectorProbe(
                    group="symbol_result_item_template",
                    matched_selector=res_sel,
                    count=res_count,
                )
            )
            if res_loc is not None:
                await res_loc.click()
                await page.wait_for_timeout(600)
                opened_by_trigger = None

        if opened_by_trigger is not None:
            # Close the search drawer so it doesn't intercept clicks on buy_tab
            await page.locator(opened_by_trigger).first.click()
            await page.wait_for_timeout(300)

        buy_probe = await self._probe_group(page, "buy_tab", self.selectors.buy_tab)
        sell_probe = await self._probe_group(page, "sell_tab", self.selectors.sell_tab)
        results.extend([buy_probe, sell_probe])

        # EasyTrader mounts quantity/price/submit inputs only after opening Buy/Sell ticket
        if (
            not await self._any_visible_now(page, self.selectors.quantity_input)
            and buy_probe.matched_selector
        ):
            await page.locator(buy_probe.matched_selector).first.click()
            await page.wait_for_timeout(500)

        for name, candidates in (
            ("quantity_input", self.selectors.quantity_input),
            ("price_input", self.selectors.price_input),
            ("submit_button", self.selectors.submit_button),
            ("confirm_button", self.selectors.confirm_button),
        ):
            results.append(await self._probe_group(page, name, candidates))
        return results

    async def fetch_broker_orders(
        self,
        page: Page,
        *,
        symbol: str | None = None,
        include_queue: bool = True,
        max_queue_checks: int = 10,
    ) -> BrokerOrdersSnapshot:
        """Read-only fetch of live EasyTrader open orders and optional queue positions."""
        orders_payload: object = None
        queue_by_id: dict[str, tuple[int | None, int | None]] = {}
        pending_tasks: set[asyncio.Task[None]] = set()
        page_listener_attached = False
        ctx_listener_attached = False
        route_guard_attached = False
        ctx = getattr(page, "context", None)

        async def _readonly_guard(route: object) -> None:
            req = getattr(route, "request", None)
            method = str(getattr(req, "method", "") or "").upper()
            url = str(getattr(req, "url", "") or "")
            path = urlparse(url).path
            should_abort = method in ("DELETE", "PUT", "PATCH") or (
                method == "POST" and bool(BROKER_READONLY_BLOCK_PATH_RE.search(path))
            )
            if should_abort:
                await route.abort()  # type: ignore[attr-defined]
            else:
                await route.continue_()  # type: ignore[attr-defined]

        async def _handle_response(resp: object) -> None:
            nonlocal orders_payload
            with suppress(Exception):
                status = int(getattr(resp, "status", 0) or 0)
                if status != 200:
                    return
                req = getattr(resp, "request", None)
                method = str(getattr(req, "method", "") or "").upper()
                path = urlparse(str(getattr(resp, "url", "") or "")).path
                if method == "GET" and BROKER_ORDERS_API_PATH_RE.search(path):
                    if orders_payload is None:
                        orders_payload = await resp.json()  # type: ignore[attr-defined]
                elif method == "POST" and BROKER_ORDER_PLACE_API_PATH_RE.search(path):
                    extracted = _extract_order_places(await resp.json())  # type: ignore[attr-defined]
                    if extracted:
                        queue_by_id.update(extracted)

        def _on_response(resp: object) -> None:
            with suppress(Exception):
                task = asyncio.create_task(_handle_response(resp))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)

        try:
            if callable(getattr(page, "route", None)):
                await page.route("**/*", _readonly_guard)
                route_guard_attached = True
            if callable(getattr(page, "on", None)) and callable(
                getattr(page, "remove_listener", None)
            ):
                with suppress(Exception):
                    page.on("response", _on_response)
                    page_listener_attached = True
            if (
                ctx is not None
                and callable(getattr(ctx, "on", None))
                and callable(getattr(ctx, "remove_listener", None))
            ):
                with suppress(Exception):
                    ctx.on("response", _on_response)
                    ctx_listener_attached = True

            await self._goto_and_settle(page)
            cur_url = str(getattr(page, "url", "") or "")
            auth_matched = await self._any_visible_now(
                page, self.selectors.authenticated_indicators
            )
            login_matched = await self._any_visible_now(page, self.selectors.login_indicators)
            if not auth_matched and (login_matched or is_login_redirect_url(cur_url)):
                return BrokerOrdersSnapshot(
                    authenticated=False,
                    checked_at=now_tehran().isoformat(),
                    orders=(),
                    detail="EasyTrader session expired — sign in again.",
                )

            deadline = time.perf_counter() + 4.0
            while orders_payload is None and time.perf_counter() < deadline:
                cur_url = str(getattr(page, "url", "") or "")
                if is_login_redirect_url(cur_url):
                    return BrokerOrdersSnapshot(
                        authenticated=False,
                        checked_at=now_tehran().isoformat(),
                        orders=(),
                        detail="EasyTrader session expired — sign in again.",
                    )
                await asyncio.sleep(0.15)

            if orders_payload is None:
                auth_matched = await self._any_visible_now(
                    page, self.selectors.authenticated_indicators
                )
                login_matched = await self._any_visible_now(page, self.selectors.login_indicators)
                cur_url = str(getattr(page, "url", "") or "")
                if not auth_matched and (login_matched or is_login_redirect_url(cur_url)):
                    return BrokerOrdersSnapshot(
                        authenticated=False,
                        checked_at=now_tehran().isoformat(),
                        orders=(),
                        detail="EasyTrader session expired — sign in again.",
                    )
                return BrokerOrdersSnapshot(
                    authenticated=True,
                    checked_at=now_tehran().isoformat(),
                    orders=(),
                    detail="EasyTrader order list endpoint did not respond in time.",
                    queue_checked=False,
                )

            raw_orders = _parse_raw_broker_orders(orders_payload)
            if raw_orders:
                with suppress(Exception):
                    await (
                        page.locator("[data-cy='order-list-container']")
                        .first.wait_for(state="attached", timeout=1500)
                    )

            dom_symbols: dict[str, str] = {}
            if raw_orders and callable(getattr(page, "evaluate", None)):
                with suppress(Exception):
                    raw_map = await page.evaluate(
                        """() => {
                            const out = {};
                            const sel = "[data-cy='order-list-container'] "
                                + "[data-cy^='order-list-item-container-']";
                            const rows = document.querySelectorAll(sel);
                            for (const row of rows) {
                                const rowCy = row.getAttribute('data-cy') || '';
                                const prefix = 'order-list-item-container-';
                                if (!rowCy.startsWith(prefix)) continue;
                                const id = rowCy.slice(prefix.length);
                                const symEl = row.querySelector(
                                    "[data-cy^='oms-order-list-item-']"
                                );
                                if (id && symEl) {
                                    const symCy = symEl.getAttribute('data-cy') || '';
                                    const symPrefix = 'oms-order-list-item-';
                                    if (symCy.startsWith(symPrefix)) {
                                        out[id] = symCy.slice(symPrefix.length).trim();
                                    }
                                }
                            }
                            return out;
                        }"""
                    )
                    if isinstance(raw_map, dict):
                        dom_symbols = {
                            str(k): str(v).strip() for k, v in raw_map.items() if str(k).strip()
                        }

            for entry in raw_orders:
                raw_id = str(entry["raw_id"])
                if raw_id and dom_symbols.get(raw_id):
                    entry["symbol"] = dom_symbols[raw_id]

            filter_key = normalize_symbol_key(symbol) if symbol and symbol.strip() else ""
            if filter_key:
                filtered = [
                    entry
                    for entry in raw_orders
                    if filter_key in normalize_symbol_key(str(entry["symbol"]))
                ]
            else:
                filtered = raw_orders

            queue_checked = False
            dom_queue_places: dict[str, int] = {}
            if include_queue:
                if not filtered:
                    queue_checked = True
                else:
                    for entry in filtered[: max(0, max_queue_checks)]:
                        raw_id = str(entry["raw_id"])
                        if not raw_id:
                            continue
                        row_sel = f"[data-cy={json.dumps(f'order-list-item-container-{raw_id}')}]"
                        btn = page.locator(
                            f"{row_sel} [data-cy='order-list-item-place-btn']"
                        ).first
                        with suppress(Exception):
                            if await btn.count() == 0:
                                continue
                            data_cy = str(await btn.get_attribute("data-cy") or "")
                            aria = str(await btn.get_attribute("aria-label") or "")
                            title = str(await btn.get_attribute("title") or "")
                            meta_low = f"{aria} {title}".lower()
                            if data_cy != "order-list-item-place-btn" or any(
                                word in meta_low for word in _DANGEROUS_BTN_WORDS
                            ):
                                continue
                            await btn.click(timeout=2000)
                            queue_checked = True
                            q_deadline = time.perf_counter() + 2.5
                            while raw_id not in queue_by_id and time.perf_counter() < q_deadline:
                                await asyncio.sleep(0.1)
                            q_entry = queue_by_id.get(raw_id)
                            if q_entry is None or q_entry[0] is None:
                                place_loc = page.locator(
                                    f"{row_sel} [data-cy='order-list-item-orderPlace']"
                                ).first
                                if await place_loc.count() > 0:
                                    parsed_place = _parse_optional_int(
                                        await place_loc.inner_text(timeout=1000)
                                    )
                                    if parsed_place is not None:
                                        dom_queue_places[raw_id] = parsed_place

            items: list[BrokerOrderStatus] = []
            for entry in filtered:
                raw_id = str(entry["raw_id"])
                q_place, vol_ahead = queue_by_id.get(raw_id, (None, None))
                if q_place is None and raw_id in dom_queue_places:
                    q_place = dom_queue_places[raw_id]
                items.append(
                    BrokerOrderStatus(
                        symbol=str(entry["symbol"]),
                        side=str(entry["side"]),
                        quantity=int(entry["quantity"]),  # type: ignore[arg-type]
                        executed_quantity=int(entry["executed_quantity"]),  # type: ignore[arg-type]
                        price=int(entry["price"]),  # type: ignore[arg-type]
                        order_state=str(entry["order_state"]),
                        created_at=str(entry["created_at"]),
                        queue_place=q_place,
                        volume_ahead=vol_ahead,
                    )
                )

            return BrokerOrdersSnapshot(
                authenticated=True,
                checked_at=now_tehran().isoformat(),
                orders=tuple(items),
                detail=f"Loaded {len(items)} active order(s) from EasyTrader.",
                queue_checked=queue_checked,
            )
        finally:
            if page_listener_attached:
                with suppress(Exception):
                    page.remove_listener("response", _on_response)
            if ctx_listener_attached and ctx is not None:
                with suppress(Exception):
                    ctx.remove_listener("response", _on_response)
            if pending_tasks:
                for task in list(pending_tasks):
                    task.cancel()
                with suppress(Exception):
                    await asyncio.gather(*list(pending_tasks), return_exceptions=True)
                pending_tasks.clear()
            if route_guard_attached:
                with suppress(Exception):
                    await page.unroute("**/*", _readonly_guard)

    async def _select_symbol(self, page: Page, order: OrderRecord) -> None:
        """Search and select the order's symbol using configured search selectors."""
        _, search_loc, _ = await self._ensure_search_open(page)
        if search_loc is None:
            await self._capture_screenshot(page, self._order_shot_prefix(order, "prewarm_err"))
            raise RuntimeError("Could not locate symbol_search_input using selectors.yaml")

        timeout = self.selectors.action_timeout_ms
        await search_loc.click(timeout=timeout)
        await search_loc.fill(order.symbol, timeout=timeout)
        if not self.selectors.symbol_result_item_template:
            return

        _, res_loc = await self._find_first(
            page,
            self.selectors.symbol_result_item_template,
            template_vars={"symbol": order.symbol},
        )
        if res_loc is None:
            await self._capture_screenshot(page, self._order_shot_prefix(order, "symbol_err"))
            raise RuntimeError(f"Could not find symbol search result for {order.symbol!r}")

        try:
            await res_loc.click(timeout=timeout, no_wait_after=True)
        except PlaywrightError:
            _, retry_loc = await self._find_first(
                page,
                self.selectors.symbol_result_item_template,
                template_vars={"symbol": order.symbol},
            )
            if retry_loc is None:
                raise
            await retry_loc.click(timeout=timeout, no_wait_after=True)
        await page.wait_for_timeout(400)

    async def prewarm_order(self, page: Page, order: OrderRecord) -> PrewarmResult:
        """Navigate, verify auth, select symbol & side, populate qty/price, and pre-bind submit."""
        oms_state: dict[str, dict[str, object] | None] = {"server_time": None}
        server_time_tasks: set[asyncio.Task[None]] = set()
        server_time_listener = False
        request_listener = False
        ctx_request_listener = False
        ctx = getattr(page, "context", None)

        async def _capture_server_time(resp: object, status_val: int | None) -> None:
            json_fn = getattr(resp, "json", None)
            if not callable(json_fn):
                return
            try:
                raw_coro = json_fn()
                raw_payload = (
                    await asyncio.wait_for(raw_coro, timeout=0.3)
                    if inspect.isawaitable(raw_coro)
                    else raw_coro
                )
            except Exception:
                return
            parsed = _parse_oms_server_time_payload(raw_payload, status_code=status_val)
            if parsed is not None:
                oms_state["server_time"] = parsed

        def _spawn_prewarm_task(coro: object) -> None:
            task = asyncio.create_task(coro)  # type: ignore[arg-type]
            server_time_tasks.add(task)
            task.add_done_callback(server_time_tasks.discard)

        def _on_prewarm_request(req: object) -> None:
            with suppress(Exception):
                req_url = str(getattr(req, "url", "") or "")
                if self._capture_request_auth_sync(page, req, req_url):
                    return
                req_path = urlparse(req_url).path
                if SERVER_TIME_PATH_RE.search(req_path) or ORDER_API_PATH_RE.search(req_path):
                    _spawn_prewarm_task(self._capture_request_auth_async(page, req, req_url))

        def _on_prewarm_response(resp: object) -> None:
            with suppress(Exception):
                resp_url = str(getattr(resp, "url", "") or "")
                resp_path = urlparse(resp_url).path
                raw_status = getattr(resp, "status", None)
                status_val = int(raw_status) if raw_status is not None else None
                if status_val is not None and 200 <= status_val < 300:
                    req = getattr(resp, "request", None)
                    if (
                        req is not None
                        and not self._capture_request_auth_sync(page, req, resp_url)
                        and (
                            SERVER_TIME_PATH_RE.search(resp_path)
                            or self._get_page_auth_header(page, resp_url) is None
                        )
                    ):
                        _spawn_prewarm_task(
                            self._capture_request_auth_async(page, req, resp_url)
                        )
                if not SERVER_TIME_PATH_RE.search(resp_path):
                    return
                _spawn_prewarm_task(_capture_server_time(resp, status_val))

        if callable(getattr(page, "on", None)) and callable(
            getattr(page, "remove_listener", None)
        ):
            with suppress(Exception):
                page.on("response", _on_prewarm_response)
                server_time_listener = True
            with suppress(Exception):
                page.on("request", _on_prewarm_request)
                request_listener = True
        if (
            ctx is not None
            and callable(getattr(ctx, "on", None))
            and callable(getattr(ctx, "remove_listener", None))
        ):
            with suppress(Exception):
                ctx.on("request", _on_prewarm_request)
                ctx_request_listener = True

        try:
            result = await self._prewarm_order_body(page, order)
            if server_time_tasks:
                with suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.gather(*list(server_time_tasks), return_exceptions=True),
                        timeout=0.2,
                    )
            if oms_state["server_time"] is not None:
                return replace(result, oms_server_time=oms_state["server_time"])
            return result
        finally:
            if server_time_listener:
                with suppress(Exception):
                    page.remove_listener("response", _on_prewarm_response)
            if request_listener:
                with suppress(Exception):
                    page.remove_listener("request", _on_prewarm_request)
            if ctx_request_listener and ctx is not None:
                with suppress(Exception):
                    ctx.remove_listener("request", _on_prewarm_request)
            for task in list(server_time_tasks):
                if not task.done():
                    task.cancel()
            for task in list(server_time_tasks):
                with suppress(BaseException):
                    await task

    async def _prewarm_order_body(self, page: Page, order: OrderRecord) -> PrewarmResult:
        session = await self.check_session(page)
        if not session.authenticated:
            await self._capture_screenshot(page, self._order_shot_prefix(order, "auth_fail"))
            raise RuntimeError(f"Session not authenticated: {session.detail}")

        timeout = self.selectors.action_timeout_ms
        shot_taken_on_err = False

        async def _fail_with_shot(label: str, msg: str) -> None:
            nonlocal shot_taken_on_err
            shot_taken_on_err = True
            await self._capture_screenshot(page, self._order_shot_prefix(order, label))
            raise RuntimeError(msg)

        try:
            if self.selectors.symbol_search_input:
                try:
                    await self._select_symbol(page, order)
                except RuntimeError:
                    shot_taken_on_err = True
                    raise

            # Select buy/sell side
            side_candidates = (
                self.selectors.buy_tab if order.side == "buy" else self.selectors.sell_tab
            )
            _, side_loc = await self._find_first(page, side_candidates)
            if side_loc is None:
                await _fail_with_shot("side_err", f"Could not locate {order.side}_tab selector")
            assert side_loc is not None
            await side_loc.click(timeout=timeout, no_wait_after=True)

            # Fill quantity & price
            _, qty_loc = await self._find_first(page, self.selectors.quantity_input)
            if qty_loc is None:
                await _fail_with_shot("qty_err", "Could not locate quantity_input selector")
            assert qty_loc is not None
            await qty_loc.click(timeout=timeout)
            await qty_loc.fill(str(order.quantity), timeout=timeout)

            _, price_loc = await self._find_first(page, self.selectors.price_input)
            if price_loc is None:
                await _fail_with_shot("price_err", "Could not locate price_input selector")
            assert price_loc is not None
            await price_loc.click(timeout=timeout)
            await price_loc.fill(str(order.price), timeout=timeout)

            # Safety readback verification before arming
            qty_actual = normalize_numeric_text(await qty_loc.input_value())
            price_actual = normalize_numeric_text(await price_loc.input_value())
            if qty_actual != str(order.quantity):
                await _fail_with_shot(
                    "qty_mismatch",
                    f"Quantity readback mismatch: expected {order.quantity}, got {qty_actual!r}",
                )
            if price_actual != str(order.price):
                await _fail_with_shot(
                    "price_mismatch",
                    f"Price readback mismatch: expected {order.price}, got {price_actual!r}",
                )

            # Ensure submit button is ready on screen and pre-bind locator for fast click at T
            submit_sel, submit_loc = await self._find_first(page, self.selectors.submit_button)
            if submit_loc is None:
                await _fail_with_shot(
                    "submit_missing",
                    "Could not locate submit_button during prewarm",
                )

            shot = await self._capture_screenshot(page, self._order_shot_prefix(order, "prewarm"))
            await self._prepare_outcome_monitor(page)
            return PrewarmResult(
                screenshot_name=shot,
                submit_selector=submit_sel,
                submit_locator=submit_loc,
                outcome_ready=True,
            )
        except Exception:
            if not shot_taken_on_err:
                await self._capture_screenshot(page, self._order_shot_prefix(order, "prewarm_err"))
            raise

    async def _resolve_submit_locator(
        self,
        page: Page,
        prepared: PrewarmResult | None,
        *,
        prefer_prebound: bool,
    ) -> Locator | None:
        if prefer_prebound and prepared is not None:
            if prepared.submit_locator is not None:
                return prepared.submit_locator
            if prepared.submit_selector:
                return page.locator(prepared.submit_selector).first

        if prepared is not None and prepared.submit_selector:
            loc = page.locator(prepared.submit_selector).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    return loc
            except Exception:
                pass

        _, submit_loc = await self._find_first(page, self.selectors.submit_button, timeout_ms=2000)
        return submit_loc

    async def probe_in_page_oms_clock(
        self,
        page: Page,
        server_time_url: str,
        *,
        probe_count: int = 4,
        warmup: bool = True,
        interval_ms: int = 60,
        timeout_s: float = 2.5,
        auth_header: str | None = None,
    ) -> OmsClockProbeResult:
        """Run warm authenticated in-page GET /server-time probes and keep the connection hot."""
        if not callable(getattr(page, "evaluate", None)):
            return OmsClockProbeResult(ok=False, reason="page_evaluate_unavailable")
        clean_url = server_time_url.strip().rstrip("/")
        if not clean_url:
            return OmsClockProbeResult(ok=False, reason="server_time_url_empty")

        effective_auth = (
            auth_header.strip()
            if isinstance(auth_header, str) and auth_header.strip()
            else self._get_page_auth_header(page, clean_url)
        )
        auth_used = bool(effective_auth)
        keepalive_only = (not warmup) and probe_count <= 1
        total_count = 1 if keepalive_only else (1 if warmup else 0) + max(2, probe_count)
        try:
            async with asyncio.timeout(max(0.2, timeout_s)):
                raw_samples = await page.evaluate(
                    IN_PAGE_OMS_CLOCK_PROBE_JS,
                    {
                        "baseUrl": clean_url,
                        "count": total_count,
                        "intervalMs": max(0, interval_ms),
                        "authHeader": effective_auth,
                    },
                )
        except TimeoutError:
            return OmsClockProbeResult(
                ok=False,
                keepalive_only=keepalive_only,
                auth_header_used=auth_used,
                probes_attempted=total_count,
                reason="timeout",
            )
        except Exception as exc:
            return OmsClockProbeResult(
                ok=False,
                keepalive_only=keepalive_only,
                auth_header_used=auth_used,
                probes_attempted=total_count,
                reason=f"evaluate_error:{type(exc).__name__}",
            )

        if not isinstance(raw_samples, list):
            return OmsClockProbeResult(
                ok=False,
                keepalive_only=keepalive_only,
                auth_header_used=auth_used,
                probes_attempted=total_count,
                reason="invalid_payload",
            )

        sanitized: list[dict[str, object]] = []
        first_error: str | None = None
        for idx, item in enumerate(raw_samples[:total_count]):
            if not isinstance(item, dict):
                continue
            raw_idx = item.get("index", idx)
            sample_idx = (
                int(raw_idx)
                if isinstance(raw_idx, (int, float)) and not isinstance(raw_idx, bool)
                else idx
            )
            raw_status = item.get("status")
            status_val = (
                int(raw_status)
                if isinstance(raw_status, (int, float)) and not isinstance(raw_status, bool)
                else None
            )
            raw_rtt = item.get("rtt_ms")
            rtt_val = (
                round(float(raw_rtt), 2)
                if isinstance(raw_rtt, (int, float))
                and not isinstance(raw_rtt, bool)
                and math.isfinite(float(raw_rtt))
                else None
            )
            raw_off = item.get("offset_ms")
            off_val = (
                round(float(raw_off), 2)
                if isinstance(raw_off, (int, float))
                and not isinstance(raw_off, bool)
                and math.isfinite(float(raw_off))
                else None
            )
            entry: dict[str, object] = {
                "index": sample_idx,
                "status": status_val,
                "rtt_ms": rtt_val,
                "offset_ms": off_val,
            }
            raw_err = item.get("error")
            if isinstance(raw_err, str) and raw_err.strip():
                err_clean = raw_err.strip()[:120]
                entry["error"] = err_clean
                if first_error is None:
                    first_error = err_clean
            sanitized.append(entry)

        return _summarize_oms_clock_samples(
            sanitized,
            keepalive_only=keepalive_only,
            auth_used=auth_used,
            warmup=warmup,
            total_count=total_count,
            first_error=first_error,
        )

    async def probe_direct_http_oms_clock(
        self,
        client: httpx.AsyncClient,
        server_time_url: str,
        *,
        headers: dict[str, str],
        probe_count: int = 4,
        warmup: bool = True,
        interval_ms: int = 60,
        timeout_s: float = 2.5,
    ) -> OmsClockProbeResult:
        """Run warm keep-alive GET /server-time probes directly over an httpx.AsyncClient."""
        clean_url = server_time_url.strip().rstrip("/")
        if not clean_url:
            return OmsClockProbeResult(ok=False, reason="server_time_url_empty")

        get_headers = {
            k: v
            for k, v in headers.items()
            if k.lower() != "content-type" and isinstance(v, str) and v.strip()
        }
        if not any(k.lower() == "accept" for k in get_headers):
            get_headers["Accept"] = "application/json"
        auth_used = any(
            k.lower() == "authorization" and bool(v.strip()) for k, v in get_headers.items()
        )
        keepalive_only = (not warmup) and probe_count <= 1
        total_count = 1 if keepalive_only else (1 if warmup else 0) + max(2, probe_count)
        per_req_timeout_s = max(0.2, timeout_s)
        sanitized: list[dict[str, object]] = []
        first_error: str | None = None
        try:
            async with asyncio.timeout(max(0.2, timeout_s)):
                for idx in range(total_count):
                    if idx > 0 and interval_ms > 0:
                        await asyncio.sleep(interval_ms / 1000.0)
                    t0_wall = time.time() * 1000.0
                    t0_mono = time.perf_counter()
                    status_val: int | None = None
                    rtt_val: float | None = None
                    off_val: float | None = None
                    err_clean: str | None = None
                    fatal = False
                    try:
                        resp = await client.get(
                            f"{clean_url}/{int(t0_wall)}",
                            headers=get_headers,
                            timeout=per_req_timeout_s,
                        )
                        rtt_val = round((time.perf_counter() - t0_mono) * 1000.0, 2)
                        status_val = int(resp.status_code)
                        if 200 <= status_val < 300:
                            payload = resp.json()
                            raw_ts = (
                                payload.get("serverTimestamp")
                                if isinstance(payload, dict)
                                else None
                            )
                            if (
                                isinstance(raw_ts, (int, float))
                                and not isinstance(raw_ts, bool)
                                and math.isfinite(float(raw_ts))
                                and float(raw_ts) > 1_500_000_000_000
                            ):
                                off_val = round(float(raw_ts) - (t0_wall + rtt_val / 2.0), 2)
                            else:
                                err_clean = "invalid_server_timestamp"
                        else:
                            err_clean = f"http_{status_val}"
                            if status_val in (401, 403, 404):
                                fatal = True
                    except Exception as exc:
                        rtt_val = round((time.perf_counter() - t0_mono) * 1000.0, 2)
                        err_clean = type(exc).__name__
                        fatal = True
                    entry: dict[str, object] = {
                        "index": idx,
                        "status": status_val,
                        "rtt_ms": rtt_val,
                        "offset_ms": off_val,
                    }
                    if err_clean:
                        entry["error"] = err_clean[:120]
                        if first_error is None:
                            first_error = err_clean[:120]
                    sanitized.append(entry)
                    if fatal:
                        break
        except TimeoutError:
            return OmsClockProbeResult(
                ok=False,
                keepalive_only=keepalive_only,
                auth_header_used=auth_used,
                probes_attempted=len(sanitized) or total_count,
                samples=tuple(sanitized),
                reason="timeout",
            )

        return _summarize_oms_clock_samples(
            sanitized,
            keepalive_only=keepalive_only,
            auth_used=auth_used,
            warmup=warmup,
            total_count=total_count,
            first_error=first_error,
        )

    async def measure_click_to_send(
        self,
        page: Page,
        order: OrderRecord,
        prepared: PrewarmResult | None,
        *,
        probe_price: int,
        probe_count: int = 3,
        min_interval_s: float = 1.5,
        batch_deadline_mono: float,
        should_continue: Callable[[], Awaitable[bool]] | None = None,
        acquire_submit_slot: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ) -> ClickToSendMeasurement:
        """Measure pre-open click-to-send latency safely with fail-closed ticket restore."""
        if self.selectors.confirm_button:
            return ClickToSendMeasurement(
                probe_price=probe_price,
                touched_form=False,
                restored_ok=True,
                abort_reason="confirm_button_configured",
            )
        if not callable(getattr(page, "on", None)) or not callable(
            getattr(page, "remove_listener", None)
        ):
            return ClickToSendMeasurement(
                probe_price=probe_price,
                touched_form=False,
                restored_ok=True,
                abort_reason="page_listeners_unavailable",
            )

        _, qty_loc = await self._find_first(page, self.selectors.quantity_input, timeout_ms=1500)
        _, price_loc = await self._find_first(page, self.selectors.price_input, timeout_ms=1500)
        submit_loc = await self._resolve_submit_locator(page, prepared, prefer_prebound=True)
        if qty_loc is None or price_loc is None or submit_loc is None:
            return ClickToSendMeasurement(
                probe_price=probe_price,
                touched_form=False,
                restored_ok=True,
                abort_reason="ticket_controls_missing",
            )

        slot_factory = acquire_submit_slot or _noop_slot
        fill_timeout_ms = min(2000, self.selectors.action_timeout_ms)
        pending_tasks: set[asyncio.Task[None]] = set()
        active_req_mono: list[float | None] = [None]
        active_req_id: list[int | None] = [None]
        active_parsed: list[_OmsOrderParseResult | None] = [None]
        active_done: list[asyncio.Event | None] = [None]
        unexpected_accept = False
        touched_form = False
        restored_ok = True
        abort_reason: str | None = None
        warmup_ms: float | None = None
        warm_samples: list[float] = []
        refreshed_screenshot: str | None = None
        listeners_attached = False

        async def _handle_probe_response(
            resp_obj: object, req_obj: object, status_code: int | None
        ) -> None:
            nonlocal unexpected_accept
            raw_payload: object = None
            json_fn = getattr(resp_obj, "json", None)
            if callable(json_fn):
                try:
                    raw_coro = json_fn()
                    raw_payload = (
                        await asyncio.wait_for(raw_coro, timeout=0.5)
                        if inspect.isawaitable(raw_coro)
                        else raw_coro
                    )
                except Exception:
                    raw_payload = None
            parsed = _parse_oms_order_payload(raw_payload, status_code=status_code)
            if parsed.status == "SUBMITTED" or parsed.api_summary.get("isSuccessful") is True:
                unexpected_accept = True
            done_ev = active_done[0]
            if (
                done_ev is not None
                and not done_ev.is_set()
                and (
                    unexpected_accept
                    or req_obj is None
                    or active_req_id[0] is None
                    or id(req_obj) == active_req_id[0]
                )
            ):
                active_parsed[0] = parsed
                done_ev.set()

        def _on_probe_request(req: object) -> None:
            with suppress(Exception):
                req_url = str(getattr(req, "url", "") or "")
                parsed_url = urlparse(req_url)
                if not ORDER_API_PATH_RE.search(parsed_url.path):
                    return
                if not self._capture_request_auth_sync(page, req, req_url):
                    task = asyncio.create_task(self._capture_request_auth_async(page, req, req_url))
                    pending_tasks.add(task)
                    task.add_done_callback(pending_tasks.discard)
                method = str(getattr(req, "method", "") or "").upper()
                if method != "POST":
                    return
                done_ev = active_done[0]
                if done_ev is not None and not done_ev.is_set() and active_req_mono[0] is None:
                    active_req_mono[0] = time.perf_counter()
                    active_req_id[0] = id(req)

        def _on_ctx_auth_request(req: object) -> None:
            with suppress(Exception):
                req_url = str(getattr(req, "url", "") or "")
                req_path = urlparse(req_url).path
                if not (
                    ORDER_API_PATH_RE.search(req_path) or SERVER_TIME_PATH_RE.search(req_path)
                ):
                    return
                if not self._capture_request_auth_sync(page, req, req_url):
                    task = asyncio.create_task(self._capture_request_auth_async(page, req, req_url))
                    pending_tasks.add(task)
                    task.add_done_callback(pending_tasks.discard)

        def _on_probe_response(resp: object) -> None:
            with suppress(Exception):
                req = getattr(resp, "request", None)
                method = str(
                    getattr(req, "method", None) or getattr(resp, "method", "") or ""
                ).upper()
                if method != "POST":
                    return
                resp_url = str(getattr(resp, "url", "") or getattr(req, "url", "") or "")
                if not ORDER_API_PATH_RE.search(urlparse(resp_url).path):
                    return
                raw_status = getattr(resp, "status", None)
                status_int = int(raw_status) if raw_status is not None else None
                task = asyncio.create_task(_handle_probe_response(resp, req, status_int))
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)

        ctx = getattr(page, "context", None)
        ctx_auth_listener = False
        try:
            with suppress(Exception):
                page.on("request", _on_probe_request)
                page.on("response", _on_probe_response)
                listeners_attached = True
            if (
                ctx is not None
                and callable(getattr(ctx, "on", None))
                and callable(getattr(ctx, "remove_listener", None))
            ):
                with suppress(Exception):
                    ctx.on("request", _on_ctx_auth_request)
                    ctx_auth_listener = True

            touched_form = True
            await price_loc.fill(str(probe_price), timeout=fill_timeout_ms)
            probe_actual = normalize_numeric_text(await price_loc.input_value())
            if probe_actual != str(probe_price):
                abort_reason = "probe_price_fill_failed"
            else:
                last_click_mono: float | None = None
                total_clicks = 1 + max(1, probe_count)
                for idx in range(total_clicks):
                    if unexpected_accept:
                        break
                    if idx > 0 and last_click_mono is not None:
                        wait_s = min_interval_s - (time.perf_counter() - last_click_mono)
                        if wait_s > 0:
                            if time.perf_counter() + wait_s + 0.5 >= batch_deadline_mono:
                                abort_reason = "batch_deadline_reached"
                                break
                            await asyncio.sleep(wait_s)
                    remain_s = batch_deadline_mono - time.perf_counter()
                    if remain_s <= 0.5:
                        abort_reason = "batch_deadline_reached"
                        break
                    if should_continue is not None and not await should_continue():
                        abort_reason = "aborted"
                        break

                    cur_qty = normalize_numeric_text(await qty_loc.input_value())
                    if cur_qty != str(order.quantity):
                        await qty_loc.fill(str(order.quantity), timeout=fill_timeout_ms)
                    cur_price = normalize_numeric_text(await price_loc.input_value())
                    if cur_price != str(probe_price):
                        await price_loc.fill(str(probe_price), timeout=fill_timeout_ms)

                    active_req_mono[0] = None
                    active_req_id[0] = None
                    active_parsed[0] = None
                    done_ev = asyncio.Event()
                    active_done[0] = done_ev

                    wall_before = now_tehran()
                    mono_before = time.perf_counter()
                    payload = None
                    async with slot_factory():
                        wall_before = now_tehran()
                        mono_before = time.perf_counter()
                        remain_s = batch_deadline_mono - mono_before
                        if remain_s <= 0.3:
                            abort_reason = "batch_deadline_reached"
                            break
                        try:
                            async with asyncio.timeout(min(2.5, remain_s)):
                                payload = await submit_loc.evaluate(
                                    IN_PAGE_CLICK_JS, wall_before.timestamp() * 1000.0
                                )
                        except TimeoutError:
                            abort_reason = "probe_click_timeout"
                            break
                    wall_after = now_tehran()
                    mono_after = time.perf_counter()
                    last_click_mono = mono_after

                    ev = payload.get("event") if isinstance(payload, dict) else None
                    if not isinstance(payload, dict) or not isinstance(ev, dict):
                        abort_reason = "probe_invalid_payload"
                        break
                    if ev.get("error"):
                        abort_reason = "probe_click_error"
                        break
                    if not ev.get("dispatched"):
                        abort_reason = "probe_click_not_dispatched"
                        break

                    _, _, fire_mono = _reconstruct_in_page_click_timing(
                        payload,
                        wall_before=wall_before,
                        wall_after=wall_after,
                        mono_before=mono_before,
                        mono_after=mono_after,
                    )

                    wait_resp_s = min(2.5, max(0.05, batch_deadline_mono - time.perf_counter()))
                    try:
                        await asyncio.wait_for(done_ev.wait(), timeout=wait_resp_s)
                    except TimeoutError:
                        if unexpected_accept:
                            abort_reason = "probe_unexpectedly_accepted"
                        elif active_req_mono[0] is None:
                            abort_reason = "no_order_post_observed"
                        else:
                            abort_reason = "probe_response_timeout"
                        break

                    if unexpected_accept:
                        abort_reason = "probe_unexpectedly_accepted"
                        break

                    parsed = active_parsed[0]
                    if parsed is None or parsed.status != "FAILED":
                        abort_reason = "probe_response_not_rejected"
                        break

                    req_mono = active_req_mono[0]
                    if req_mono is None:
                        abort_reason = "no_order_post_observed"
                        break

                    delta_ms = round((req_mono - fire_mono) * 1000.0, 3)
                    if delta_ms > 0:
                        if idx == 0:
                            warmup_ms = delta_ms
                        else:
                            warm_samples.append(delta_ms)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if abort_reason is None:
                abort_reason = f"probe_exception:{type(exc).__name__}"
        finally:
            active_done[0] = None
            if listeners_attached:
                with suppress(Exception):
                    page.remove_listener("request", _on_probe_request)
                with suppress(Exception):
                    page.remove_listener("response", _on_probe_response)
            if ctx_auth_listener and ctx is not None:
                with suppress(Exception):
                    ctx.remove_listener("request", _on_ctx_auth_request)
            for task in list(pending_tasks):
                if not task.done():
                    task.cancel()
            for task in list(pending_tasks):
                with suppress(BaseException):
                    await task

            if touched_form:
                restored_ok = False
                try:
                    cur_qty = normalize_numeric_text(await qty_loc.input_value())
                    if cur_qty != str(order.quantity):
                        await qty_loc.fill(str(order.quantity), timeout=fill_timeout_ms)
                    await price_loc.fill(str(order.price), timeout=fill_timeout_ms)

                    qty_verified = normalize_numeric_text(await qty_loc.input_value()) == str(
                        order.quantity
                    )
                    price_verified = normalize_numeric_text(await price_loc.input_value()) == str(
                        order.price
                    )
                    submit_visible = await submit_loc.is_visible()
                    submit_enabled = await submit_loc.is_enabled()
                    side_ok = True
                    with suppress(Exception):
                        cy_attr = await submit_loc.evaluate(
                            """el => {
                                const host = el.closest?.(
                                    '[data-cy^="oms-order-form-submit-button-"]'
                                );
                                return host ? host.getAttribute('data-cy') : '';
                            }"""
                        )
                        if isinstance(cy_attr, str) and cy_attr.endswith(("-buy", "-sell")):
                            side_ok = cy_attr.endswith(f"-{order.side}")
                    restored_ok = (
                        qty_verified
                        and price_verified
                        and submit_visible
                        and submit_enabled
                        and side_ok
                    )
                except Exception:
                    restored_ok = False

                if restored_ok and not unexpected_accept:
                    old_monitor = self._monitors.pop(page, None)
                    if old_monitor is not None:
                        with suppress(Exception):
                            await old_monitor.close()
                    if batch_deadline_mono - time.perf_counter() > 0.3:
                        await asyncio.sleep(0.1)
                    await self._prepare_outcome_monitor(page)
                    refreshed_screenshot = await self._capture_screenshot(
                        page, self._order_shot_prefix(order, "prewarm")
                    )

        return ClickToSendMeasurement(
            warmup_ms=warmup_ms,
            warm_samples_ms=tuple(warm_samples),
            probe_price=probe_price,
            touched_form=touched_form,
            restored_ok=restored_ok,
            unexpected_accept=unexpected_accept,
            abort_reason=abort_reason,
            refreshed_screenshot=refreshed_screenshot,
            details={
                "probe_price": probe_price,
                "warmup_ms": warmup_ms,
                "warm_samples_ms": warm_samples,
                "abort_reason": abort_reason,
            },
        )

    async def _dispatch_direct_fetch_attempt(
        self,
        page: Page,
        order: OrderRecord,
        *,
        acquire_slot: Callable[[], AbstractAsyncContextManager[None]],
        timing: AttemptTiming,
        trace: _ExecutionTrace,
        before_click: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """Acquire pacing slot and dispatch POST /core/api/v2/order immediately via fetch."""
        fetch_req = self._build_order_fetch_request(page, order)
        if fetch_req is None:
            timing.reason = "fetch_template_unavailable"
            return False

        slot_started = time.perf_counter()
        async with acquire_slot():
            timing.phase_ms["pacing_wait"] = timing.phase_ms.get("pacing_wait", 0.0) + round(
                (time.perf_counter() - slot_started) * 1000.0, 3
            )
            if before_click is not None and not await before_click():
                return False
            refreshed_req = self._build_order_fetch_request(page, order)
            if refreshed_req is None:
                timing.reason = "fetch_template_unavailable"
                return False
            wall_started = now_tehran().isoformat()
            started = time.perf_counter()
            call = ClickTiming(
                started_at=wall_started,
                started_offset_ms=round((started - trace.started_mono) * 1000.0, 3),
                gap_ms=(
                    round((started - trace.previous_click_mono) * 1000.0, 3)
                    if trace.previous_click_mono is not None
                    else None
                ),
                dispatch_method="in_page_fetch",
            )
            trace.previous_click_mono = started
            timing.click_calls.append(call)
            try:
                async with asyncio.timeout(self.selectors.action_timeout_ms / 1000.0):
                    payload = await page.evaluate(
                        IN_PAGE_FETCH_JS,
                        {**refreshed_req, "targetEpochMs": 0},
                    )
                ev = payload.get("event") if isinstance(payload, dict) else None
                if not isinstance(payload, dict) or not isinstance(ev, dict):
                    call.result = "RAISED"
                    raise RuntimeError("Invalid in_page_fetch payload")
                if ev.get("error") or not ev.get("dispatched"):
                    call.result = "RAISED"
                    raise RuntimeError(str(ev.get("error") or "in_page_fetch_not_dispatched"))
                call.result = "RETURNED"
            except BaseException:
                call.result = "RAISED"
                raise
            finally:
                call.duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
                call.completed_at = now_tehran().isoformat()
        return bool(timing.click_calls)

    async def _click_submit_attempt(
        self,
        page: Page,
        prepared: PrewarmResult | None,
        *,
        prefer_prebound: bool,
        acquire_slot: Callable[[], AbstractAsyncContextManager[None]],
        timing: AttemptTiming,
        trace: _ExecutionTrace,
        before_click: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """Acquire pacing slot and click; time each invocation, including fallback."""
        with _timed_phase(timing, "resolve_submit"):
            submit_loc = await self._resolve_submit_locator(
                page, prepared, prefer_prebound=prefer_prebound
            )
        if submit_loc is None:
            return False

        async def click(loc: Locator) -> None:
            slot_started = time.perf_counter()
            async with acquire_slot():
                timing.phase_ms["pacing_wait"] = timing.phase_ms.get("pacing_wait", 0.0) + round(
                    (time.perf_counter() - slot_started) * 1000.0, 3
                )
                if before_click is not None and not await before_click():
                    return
                wall_started = now_tehran().isoformat()
                started = time.perf_counter()
                call = ClickTiming(
                    started_at=wall_started,
                    started_offset_ms=round((started - trace.started_mono) * 1000.0, 3),
                    gap_ms=(
                        round((started - trace.previous_click_mono) * 1000.0, 3)
                        if trace.previous_click_mono is not None
                        else None
                    ),
                )
                trace.previous_click_mono = started
                timing.click_calls.append(call)
                try:
                    await loc.click(timeout=self.selectors.action_timeout_ms)
                    call.result = "RETURNED"
                except BaseException:
                    # A raised click call is not proof that no live click occurred.
                    call.result = "RAISED"
                    raise
                finally:
                    call.duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
                    call.completed_at = now_tehran().isoformat()

        await click(submit_loc)
        return bool(timing.click_calls)

    async def _prepare_outcome_monitor(self, page: Page) -> None:
        if page in self._monitors or not hasattr(page, "evaluate"):
            return
        try:
            self._monitors[page] = await OutcomeMonitor.install(
                page,
                self.selectors.success_indicators,
                self.selectors.error_indicators,
                self.selectors.submit_button,
            )
            page.once("close", lambda _: self._monitors.pop(page, None))
        except Exception:
            with suppress(Exception):
                await page.evaluate("() => window.__leOutcome?.stop()")
            await self._mark_visible_indicators(
                page, self.selectors.error_indicators + self.selectors.success_indicators
            )

    async def _poll_submission_outcome(
        self, page: Page
    ) -> tuple[Literal["SUBMITTED", "FAILED", "UNKNOWN"], str, str]:
        """Bound all browser inspection and sleeps by a real monotonic deadline."""
        api_buf = _API_OUTCOMES.get()
        api_cursor = _API_CURSOR.get()
        if api_buf is not None:
            api_buf.last_match = None

        def _eval_api() -> tuple[Literal["SUBMITTED", "FAILED"], str, str] | None:
            if api_buf is None:
                return None
            res = api_buf.evaluate(api_cursor)
            if res is None:
                return None
            tuple_val, match_obj = res
            api_buf.last_match = match_obj
            return tuple_val

        async def _wait_monitor_or_api(
            wait_s: float, since_ver: int | None = None
        ) -> None:
            if wait_s <= 0 or monitor is None:
                return
            if api_buf is None:
                await monitor.wait(wait_s)
                return
            ver = api_buf.version if since_ver is None else since_ver
            dom_task = asyncio.create_task(monitor.wait(wait_s))
            api_task = asyncio.create_task(api_buf.wait_update(ver))
            try:
                done, pending = await asyncio.wait(
                    (dom_task, api_task), return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                for task in pending:
                    with suppress(BaseException):
                        await task
                for task in done:
                    with suppress(asyncio.CancelledError):
                        await task
            except BaseException:
                for task in (dom_task, api_task):
                    if not task.done():
                        task.cancel()
                    with suppress(BaseException):
                        await task
                raise

        async def _wait_sleep_or_api(
            wait_s: float, since_ver: int | None = None
        ) -> None:
            if wait_s <= 0:
                return
            if api_buf is None:
                await asyncio.sleep(wait_s)
                return
            ver = api_buf.version if since_ver is None else since_ver
            with suppress(TimeoutError):
                await asyncio.wait_for(api_buf.wait_update(ver), timeout=wait_s)

        monitor = self._monitors.get(page)
        if monitor is not None:
            deadline = time.perf_counter() + self.selectors.confirm_wait_ms / 1000.0
            seen_weak_evidence = None
            try:
                async with asyncio.timeout(self.selectors.confirm_wait_ms / 1000.0):
                    while (remaining := deadline - time.perf_counter()) > 0:
                        if (api_res := _eval_api()) is not None:
                            return api_res
                        evidence = await monitor.read()
                        if time.perf_counter() >= deadline:
                            break
                        if (api_res := _eval_api()) is not None:
                            return api_res
                        since_ver = api_buf.version if api_buf is not None else 0
                        if evidence.status == "SUBMITTED":
                            return evidence.status, evidence.selector, evidence.text
                        if evidence.reason in (
                            "observer_unavailable",
                            "conflicting_or_overflowed_evidence",
                        ):
                            return "UNKNOWN", evidence.selector, evidence.text
                        if evidence.status == "FAILED":
                            return evidence.status, evidence.selector, evidence.text
                        if evidence.reason == "weak_error_indicator":
                            # Weak text-matched errors (:text(...)) must not cut off
                            # confirm_wait_ms while broker_api or strong DOM may arrive.
                            seen_weak_evidence = evidence
                        elif evidence.reason != "no_fresh_signal":
                            return evidence.status, evidence.selector, evidence.text
                        await _wait_monitor_or_api(
                            min(remaining, self.selectors.confirm_poll_ms / 1000),
                            since_ver=since_ver,
                        )
            except TimeoutError:
                pass
            if (api_res := _eval_api()) is not None:
                return api_res
            if seen_weak_evidence is not None and monitor.last.reason == "no_fresh_signal":
                monitor.last = seen_weak_evidence
            monitor.last = replace(
                monitor.last,
                status="UNKNOWN",
                reason="outcome_deadline_exceeded"
                if monitor.last.reason == "fresh_indicator"
                else monitor.last.reason,
            )
            if seen_weak_evidence is not None and monitor.last.reason == "weak_error_indicator":
                return "UNKNOWN", seen_weak_evidence.selector, ""
            return "UNKNOWN", "", ""
        deadline = time.perf_counter() + self.selectors.confirm_wait_ms / 1000.0
        step_s = self.selectors.confirm_poll_ms / 1000.0
        seen_weak_err: str | None = None
        while (remaining := deadline - time.perf_counter()) > 0:
            if (api_res := _eval_api()) is not None:
                return api_res
            try:
                # Bound even a stalled browser command; cancellation is not a rejection.
                async with asyncio.timeout(remaining):
                    err_hit = await self._find_fresh_visible_indicator(
                        page, self.selectors.error_indicators
                    )
                    ok_hit = await self._find_fresh_visible_indicator(
                        page, self.selectors.success_indicators
                    )
            except TimeoutError:
                break
            # Do not act on an indicator delivered after the response deadline.
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            if (api_res := _eval_api()) is not None:
                return api_res
            since_ver = api_buf.version if api_buf is not None else 0
            if err_hit is not None and ok_hit is not None:
                weak = err_hit[0].startswith((":text(", "text="))
                if weak:
                    return "SUBMITTED", ok_hit[0], ok_hit[1]
                return "UNKNOWN", "", ""
            if err_hit is not None:
                if err_hit[0].startswith((":text(", "text=")):
                    seen_weak_err = err_hit[0]
                else:
                    return "FAILED", err_hit[0], err_hit[1]
            elif ok_hit is not None:
                return "SUBMITTED", ok_hit[0], ok_hit[1]
            await _wait_sleep_or_api(min(step_s, remaining), since_ver=since_ver)
        if (api_res := _eval_api()) is not None:
            return api_res
        if seen_weak_err is not None:
            return "UNKNOWN", seen_weak_err, ""
        return "UNKNOWN", "", ""

    async def _execute_direct_http_order(
        self,
        page: Page,
        order: OrderRecord,
        *,
        client: httpx.AsyncClient,
        direct_req: dict[str, object],
        retry_max_attempts: int,
        retry_window_ms: int,
        retry_interval_ms: int,
        acquire_submit_slot: Callable[[], AbstractAsyncContextManager[None]] | None,
        should_continue: Callable[[], Awaitable[bool]] | None,
        on_retry_rejection: Callable[[int, str], Awaitable[None]] | None,
        first_dispatch_guard: Callable[[], Awaitable[bool]] | None,
        initial_click_at: datetime | None,
        trace: _ExecutionTrace,
        http_events: list[dict[str, object]],
    ) -> SubmitOutcome:
        """Dispatch POST /core/api/v2/order directly from Python over a warm httpx socket."""
        url = str(direct_req["url"])
        parsed_url = urlparse(url)
        raw_body = str(direct_req["body"])
        raw_dt_lit = direct_req.get("createDateTimeLiteral")
        create_dt_lit = raw_dt_lit if isinstance(raw_dt_lit, str) and raw_dt_lit else None
        base_headers: dict[str, str] = dict(direct_req["headers"])  # type: ignore[arg-type]

        slot_factory = acquire_submit_slot or _noop_slot
        max_attempts = max(1, retry_max_attempts)
        post_timeout_s = max(self.selectors.confirm_wait_ms / 1000.0, 5.0)
        retry_deadline = time.perf_counter() + retry_window_ms / 1000.0
        last_fire_mono: float | None = None
        last_err_detail = ""
        clicks_sent = 0

        async def capture(prefix: str) -> str | None:
            if page is None or not callable(getattr(page, "screenshot", None)):
                return None
            with suppress(Exception):
                if not trace.attempts:
                    return await self._capture_screenshot(page, prefix)
                with _timed_phase(trace.attempts[-1], "screenshot"):
                    return await self._capture_screenshot(page, prefix)
            return None

        for attempt in range(1, max_attempts + 1):
            timing = AttemptTiming(
                attempt=attempt,
                started_at=now_tehran().isoformat(),
                retry_interval_ms=retry_interval_ms,
                retry_window_ms=retry_window_ms,
                confirm_wait_ms=self.selectors.confirm_wait_ms,
                timestamp_kind="direct_http_request",
            )
            trace.attempts.append(timing)

            if attempt > 1:
                with _timed_phase(timing, "retry_guard"):
                    keep_going = should_continue is None or await should_continue()
                if not keep_going:
                    trace.attempts.pop()
                    shot = await capture(self._order_shot_prefix(order, "aborted"))
                    return SubmitOutcome(
                        status="FAILED",
                        detail=f"Retry aborted before attempt {attempt}: {last_err_detail}",
                        screenshot_name=shot,
                        attempts=clicks_sent,
                    )
                remaining_ms = (retry_deadline - time.perf_counter()) * 1000.0
                timing.retry_window_remaining_ms = round(remaining_ms, 3)
                if remaining_ms <= 0:
                    timing.reason = "retry_window_expired"
                    timing.outcome = "FAILED"
                    timing.outcome_detected_at = now_tehran().isoformat()
                    shot = await capture(self._order_shot_prefix(order, "failed"))
                    return SubmitOutcome(
                        status="FAILED",
                        detail=last_err_detail or "retry_window_expired",
                        screenshot_name=shot,
                        attempts=clicks_sent,
                    )
                if acquire_submit_slot is None and last_fire_mono is not None:
                    wait_s = (retry_interval_ms / 1000.0) - (time.perf_counter() - last_fire_mono)
                    if wait_s > 0:
                        with _timed_phase(timing, "interval_sleep"):
                            await asyncio.sleep(wait_s)

            post_task: asyncio.Task[httpx.Response] | None = None
            call: ClickTiming | None = None
            http_entry: dict[str, object] | None = None
            fire_mono = 0.0
            slot_started = time.perf_counter()
            async with slot_factory():
                timing.phase_ms["pacing_wait"] = timing.phase_ms.get("pacing_wait", 0.0) + round(
                    (time.perf_counter() - slot_started) * 1000.0, 3
                )
                if attempt == 1:
                    if first_dispatch_guard is not None:
                        with _timed_phase(timing, "first_dispatch_gate"):
                            allowed = await first_dispatch_guard()
                    else:
                        allowed = should_continue is None or await should_continue()
                    if not allowed:
                        timing.reason = (
                            "first_dispatch_aborted"
                            if first_dispatch_guard is not None
                            else "dispatch_aborted"
                        )
                        timing.outcome = "FAILED"
                        timing.outcome_detected_at = now_tehran().isoformat()
                        shot = await capture(self._order_shot_prefix(order, "aborted"))
                        return SubmitOutcome(
                            status="FAILED",
                            detail=timing.reason,
                            screenshot_name=shot,
                            attempts=0,
                        )
                else:
                    allowed = should_continue is None or await should_continue()
                    remaining_ms = (retry_deadline - time.perf_counter()) * 1000.0
                    timing.retry_window_remaining_ms = round(remaining_ms, 3)
                    if not allowed or remaining_ms <= 0:
                        timing.reason = "retry_aborted" if not allowed else "retry_window_expired"
                        timing.outcome = "FAILED"
                        timing.outcome_detected_at = now_tehran().isoformat()
                        shot = await capture(
                            self._order_shot_prefix(order, "aborted" if not allowed else "failed")
                        )
                        return SubmitOutcome(
                            status="FAILED",
                            detail=(
                                f"Retry aborted before attempt {attempt}: {last_err_detail}"
                                if not allowed
                                else (last_err_detail or "retry_window_expired")
                            ),
                            screenshot_name=shot,
                            attempts=clicks_sent,
                        )

                req_headers = dict(base_headers)
                fresher_auth = self._get_page_auth_header(page, url)
                if fresher_auth:
                    req_headers["Authorization"] = fresher_auth

                if attempt == 1 and initial_click_at is not None:
                    with _timed_phase(timing, "arm_wait"):
                        await _wait_until_direct_target(initial_click_at)

                body_bytes = _prepare_direct_body(raw_body, create_dt_lit)
                fire_wall = now_tehran()
                fire_mono = time.perf_counter()
                if attempt == 1:
                    retry_deadline = fire_mono + retry_window_ms / 1000.0
                call = ClickTiming(
                    started_at=fire_wall.isoformat(),
                    started_offset_ms=round((fire_mono - trace.started_mono) * 1000.0, 3),
                    gap_ms=(
                        round((fire_mono - trace.previous_click_mono) * 1000.0, 3)
                        if trace.previous_click_mono is not None
                        else None
                    ),
                    dispatch_method="direct_http",
                )
                trace.previous_click_mono = fire_mono
                last_fire_mono = fire_mono
                timing.click_calls.append(call)
                clicks_sent += 1
                if len(http_events) < 16:
                    http_entry = {
                        "method": "POST",
                        "host": parsed_url.netloc,
                        "path": parsed_url.path,
                        "sent_at": fire_wall.isoformat(),
                        "sent_offset_ms": round((fire_mono - trace.started_mono) * 1000.0, 2),
                        "status": None,
                        "date_header": None,
                        "received_at": None,
                        "response_rtt_ms": None,
                    }
                    http_events.append(http_entry)
                post_task = asyncio.create_task(
                    client.post(
                        url,
                        content=body_bytes,
                        headers=req_headers,
                        timeout=post_timeout_s,
                    )
                )
                # Let the event loop begin transmitting so SymbolOrderPacer stamps send time.
                await asyncio.sleep(0)

            assert post_task is not None and call is not None
            try:
                with _timed_phase(timing, "outcome_poll"):
                    resp = await post_task
            except asyncio.CancelledError:
                if not post_task.done():
                    post_task.cancel()
                    with suppress(BaseException):
                        await post_task
                call.result = "RAISED"
                call.completed_at = now_tehran().isoformat()
                call.duration_ms = round((time.perf_counter() - fire_mono) * 1000.0, 3)
                raise
            except httpx.TimeoutException:
                done_wall = now_tehran()
                done_mono = time.perf_counter()
                call.result = "RAISED"
                call.completed_at = done_wall.isoformat()
                call.duration_ms = round((done_mono - fire_mono) * 1000.0, 3)
                if http_entry is not None:
                    http_entry["request_failed"] = "timeout"
                timing.outcome = "UNKNOWN"
                timing.outcome_detected_at = done_wall.isoformat()
                timing.reason = "inflight_order_post_unresolved"
                timing.retry_stop_reason = "inflight_order_post_unresolved"
                shot = await capture(self._order_shot_prefix(order, "unknown"))
                return SubmitOutcome(
                    status="UNKNOWN",
                    detail=(
                        "Direct HTTP order POST timed out; stopped retries to prevent duplicates. "
                        "Check EasyTrader open orders manually."
                    ),
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )
            except Exception as exc:
                done_wall = now_tehran()
                done_mono = time.perf_counter()
                fail_kind = _clean_oms_text(type(exc).__name__, limit=120) or "request_error"
                call.result = "RAISED"
                call.completed_at = done_wall.isoformat()
                call.duration_ms = round((done_mono - fire_mono) * 1000.0, 3)
                if http_entry is not None:
                    http_entry["request_failed"] = fail_kind
                timing.outcome = "UNKNOWN"
                timing.outcome_detected_at = done_wall.isoformat()
                timing.reason = "ambiguous_order_post_response"
                timing.retry_stop_reason = "ambiguous_order_post_response"
                shot = await capture(self._order_shot_prefix(order, "unknown"))
                return SubmitOutcome(
                    status="UNKNOWN",
                    detail=(
                        f"Direct HTTP order POST failed ({fail_kind}); stopped retries to "
                        "prevent duplicates. Check EasyTrader open orders manually."
                    ),
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )

            done_wall = now_tehran()
            done_mono = time.perf_counter()
            rtt_ms = round((done_mono - fire_mono) * 1000.0, 2)
            call.result = "RETURNED"
            call.completed_at = done_wall.isoformat()
            call.duration_ms = round((done_mono - fire_mono) * 1000.0, 3)
            status_code = int(resp.status_code)
            if http_entry is not None:
                date_hdr = resp.headers.get("date")
                http_entry["status"] = status_code
                http_entry["date_header"] = str(date_hdr) if date_hdr is not None else None
                http_entry["received_at"] = done_wall.isoformat()
                http_entry["response_rtt_ms"] = rtt_ms

            raw_payload: object = None
            with suppress(Exception):
                raw_payload = resp.json()
            parsed = _parse_oms_order_payload(raw_payload, status_code=status_code)
            if http_entry is not None and parsed.api_summary:
                http_entry.update(parsed.api_summary)

            observed_ms = round((done_mono - trace.started_mono) * 1000.0, 2)
            timing.outcome_detected_at = done_wall.isoformat()
            timing.evidence_source = "broker_api"
            timing.matched_selector = parsed.selector
            timing.matched_text = parsed.text[:200]
            timing.browser_observed_ms = observed_ms
            if parsed.status is not None:
                timing.observed_signals = [
                    {
                        "status": parsed.status,
                        "selector": parsed.selector,
                        "text": parsed.text[:200],
                        "observed_ms": observed_ms,
                        "seq": attempt,
                    }
                ]

            if parsed.status == "SUBMITTED":
                timing.outcome = "SUBMITTED"
                timing.reason = parsed.reason or "broker_api_accepted"
                shot = await capture(self._order_shot_prefix(order, "submitted"))
                return SubmitOutcome(
                    status="SUBMITTED",
                    detail=f"Order submitted (matched success indicator: {parsed.selector})",
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )

            if parsed.status is None:
                timing.outcome = "UNKNOWN"
                timing.reason = "ambiguous_order_post_response"
                timing.retry_stop_reason = "ambiguous_order_post_response"
                shot = await capture(self._order_shot_prefix(order, "unknown"))
                return SubmitOutcome(
                    status="UNKNOWN",
                    detail=(
                        f"Ambiguous direct HTTP order response (HTTP {status_code}); stopped "
                        "retries to prevent duplicates. Check EasyTrader open orders manually."
                    ),
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )

            timing.outcome = "FAILED"
            timing.reason = parsed.reason or "broker_api_rejected"
            last_err_detail = (
                f"Broker rejected order on attempt {attempt} "
                f"(matched error indicator: {parsed.selector})"
            )
            if status_code in (401, 403) or not self._is_retryable_rejection(parsed.text):
                timing.retry_stop_reason = "non_retryable_rejection"
                shot = await capture(self._order_shot_prefix(order, "failed"))
                return SubmitOutcome(
                    status="FAILED",
                    detail=last_err_detail,
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )
            if on_retry_rejection is not None:
                with _timed_phase(timing, "rejection_callback"):
                    await on_retry_rejection(attempt, last_err_detail)
            if attempt >= max_attempts:
                shot = await capture(self._order_shot_prefix(order, "failed"))
                return SubmitOutcome(
                    status="FAILED",
                    detail=last_err_detail,
                    screenshot_name=shot,
                    attempts=clicks_sent,
                )

        shot = await capture(self._order_shot_prefix(order, "failed"))
        return SubmitOutcome(
            status="FAILED",
            detail=last_err_detail or "direct_http_no_attempts",
            screenshot_name=shot,
            attempts=clicks_sent,
        )

    async def execute_prepared_order(
        self,
        page: Page,
        order: OrderRecord,
        *,
        effective_dry_run: bool,
        prepared: PrewarmResult | None = None,
        retry_max_attempts: int = 1,
        retry_window_ms: int = 0,
        retry_interval_ms: int = 350,
        acquire_submit_slot: Callable[[], AbstractAsyncContextManager[None]] | None = None,
        should_continue: Callable[[], Awaitable[bool]] | None = None,
        on_retry_rejection: Callable[[int, str], Awaitable[None]] | None = None,
        first_dispatch_guard: Callable[[], Awaitable[bool]] | None = None,
        initial_click_at: datetime | None = None,
        use_direct_fetch: bool = False,
        direct_http_client: httpx.AsyncClient | None = None,
        direct_http_user_agent: str = "",
    ) -> SubmitOutcome:
        """Execute with buffered diagnostics.

        A supplied first_dispatch_guard must check should_continue after any wait,
        then revalidate its time boundary last. Direct callers without a guard
        retain the ordinary should_continue check immediately before dispatch.
        ``initial_click_at`` schedules one opening click inside the page via
        ``IN_PAGE_CLICK_JS`` (or ``IN_PAGE_FETCH_JS`` when ``use_direct_fetch=True``
        and a verified template is cached for the page). When ``direct_http_client``
        is provided and a matching template is cached, dispatch bypasses Chromium
        and posts directly over that pre-warmed ``httpx.AsyncClient``.
        """
        trace = _ExecutionTrace()
        http_events: list[dict[str, object]] = []
        if not effective_dry_run and direct_http_client is not None:
            direct_req = await self.build_direct_http_order_request(
                page, order, user_agent=direct_http_user_agent
            )
            if direct_req is not None:
                try:
                    outcome = await self._execute_direct_http_order(
                        page,
                        order,
                        client=direct_http_client,
                        direct_req=direct_req,
                        retry_max_attempts=retry_max_attempts,
                        retry_window_ms=retry_window_ms,
                        retry_interval_ms=retry_interval_ms,
                        acquire_submit_slot=acquire_submit_slot,
                        should_continue=should_continue,
                        on_retry_rejection=on_retry_rejection,
                        first_dispatch_guard=first_dispatch_guard,
                        initial_click_at=initial_click_at,
                        trace=trace,
                        http_events=http_events,
                    )
                    for attempt_timing in trace.attempts:
                        if attempt_timing.outcome == "IN_PROGRESS":
                            attempt_timing.outcome = outcome.status
                    return replace(
                        outcome,
                        attempt_timings=tuple(trace.attempts),
                        http_responses=tuple(http_events),
                    )
                except BaseException:
                    for attempt_timing in trace.attempts:
                        if attempt_timing.outcome == "IN_PROGRESS":
                            attempt_timing.outcome = "INTERRUPTED"
                    raise
                finally:
                    for timing in trace.attempts:
                        with suppress(Exception):
                            logger.info(
                                "order_attempt_timing user_id=%s order_key=%s timing=%s",
                                order.user_id,
                                order.order_key,
                                json.dumps(asdict(timing), ensure_ascii=False),
                            )
            use_direct_fetch = False
        req_map: dict[int, tuple[dict[str, object], float]] = {}
        api_buf = _ApiOutcomeBuffer(started_mono=trace.started_mono)
        pending_api_tasks: set[asyncio.Task[None]] = set()
        listeners_attached = False
        mutating_methods = ("POST", "PUT", "PATCH")

        async def _capture_order_api_response(
            resp_obj: object,
            target_entry: dict[str, object] | None,
            status_code: int | None,
            req_seq: int,
        ) -> None:
            parsed_status: Literal["SUBMITTED", "FAILED"] | None = None
            parsed_selector = ""
            parsed_text = ""
            try:
                raw_payload: object = None
                json_fn = getattr(resp_obj, "json", None)
                if callable(json_fn):
                    try:
                        raw_coro = json_fn()
                        raw_payload = (
                            await asyncio.wait_for(raw_coro, timeout=0.5)
                            if inspect.isawaitable(raw_coro)
                            else raw_coro
                        )
                    except Exception:
                        raw_payload = None
                parsed = _parse_oms_order_payload(raw_payload, status_code=status_code)
                if target_entry is not None and parsed.api_summary:
                    target_entry.update(parsed.api_summary)
                parsed_status = parsed.status
                parsed_selector = parsed.selector
                parsed_text = parsed.text
            finally:
                if parsed_status in ("SUBMITTED", "FAILED") or req_seq not in api_buf.settled_seqs:
                    api_buf.finish_seq(
                        req_seq,
                        status=parsed_status,
                        selector=parsed_selector,
                        text=parsed_text,
                    )

        def _on_request(req: object) -> None:
            with suppress(Exception):
                method = str(getattr(req, "method", "") or "").upper()
                if method not in mutating_methods:
                    return
                parsed = urlparse(str(getattr(req, "url", "") or ""))
                if method == "POST" and ORDER_API_PATH_RE.search(parsed.path):
                    api_buf.alloc_seq(id(req), track_inflight=True)
                if len(http_events) >= 16:
                    return
                now_mono = time.perf_counter()
                entry: dict[str, object] = {
                    "method": method,
                    "host": parsed.netloc,
                    "path": parsed.path,
                    "sent_at": now_tehran().isoformat(),
                    "sent_offset_ms": round((now_mono - trace.started_mono) * 1000.0, 2),
                    "status": None,
                    "date_header": None,
                    "received_at": None,
                    "response_rtt_ms": None,
                }
                http_events.append(entry)
                req_map[id(req)] = (entry, now_mono)

        def _on_request_failed(req: object) -> None:
            with suppress(Exception):
                method = str(getattr(req, "method", "") or "").upper()
                if method != "POST":
                    return
                parsed = urlparse(str(getattr(req, "url", "") or ""))
                if not ORDER_API_PATH_RE.search(parsed.path):
                    return
                raw_failure = getattr(req, "failure", None)
                fail_text = (
                    _clean_oms_text(str(raw_failure), limit=120) if raw_failure else "failed"
                )
                matched = req_map.get(id(req))
                if matched is not None:
                    matched[0]["request_failed"] = fail_text
                req_seq = api_buf.req_seq.get(id(req))
                if req_seq is not None and req_seq not in api_buf.settled_seqs:
                    api_buf.finish_seq(req_seq, network_failed=True)

        def _on_response(resp: object) -> None:
            with suppress(Exception):
                req = getattr(resp, "request", None)
                method = str(
                    getattr(req, "method", None) or getattr(resp, "method", "") or ""
                ).upper()
                if method not in mutating_methods:
                    return
                now_mono = time.perf_counter()
                matched = req_map.get(id(req)) if req is not None else None
                resp_url = str(getattr(resp, "url", "") or getattr(req, "url", "") or "")
                parsed = urlparse(resp_url)
                entry: dict[str, object] | None = None
                if matched is not None:
                    entry, sent_mono = matched
                    rtt_ms: float | None = round((now_mono - sent_mono) * 1000.0, 2)
                elif len(http_events) < 16:
                    entry = {
                        "method": method,
                        "host": parsed.netloc,
                        "path": parsed.path,
                        "sent_at": None,
                        "sent_offset_ms": None,
                        "status": None,
                        "date_header": None,
                        "received_at": None,
                        "response_rtt_ms": None,
                    }
                    http_events.append(entry)
                    rtt_ms = None
                else:
                    rtt_ms = None
                raw_status = getattr(resp, "status", None)
                status_int = int(raw_status) if raw_status is not None else None
                if entry is not None:
                    headers = getattr(resp, "headers", None)
                    date_val = None
                    if isinstance(headers, dict):
                        date_val = headers.get("date")
                        if date_val is None:
                            date_val = next(
                                (v for k, v in headers.items() if str(k).lower() == "date"),
                                None,
                            )
                    entry["status"] = status_int
                    entry["date_header"] = str(date_val) if date_val is not None else None
                    entry["received_at"] = now_tehran().isoformat()
                    entry["response_rtt_ms"] = rtt_ms
                if method == "POST" and ORDER_API_PATH_RE.search(parsed.path):
                    req_seq = api_buf.seq_for_response(id(req) if req is not None else None)
                    task = asyncio.create_task(
                        _capture_order_api_response(resp, entry, status_int, req_seq)
                    )
                    pending_api_tasks.add(task)
                    task.add_done_callback(pending_api_tasks.discard)

        api_token = _API_OUTCOMES.set(api_buf)
        try:
            scheduled_ready = (
                first_dispatch_guard is not None and prepared is not None and prepared.outcome_ready
            )
            if not effective_dry_run and not scheduled_ready:
                await self._prepare_outcome_monitor(page)
            if (
                not effective_dry_run
                and callable(getattr(page, "on", None))
                and callable(getattr(page, "remove_listener", None))
            ):
                with suppress(Exception):
                    page.on("request", _on_request)
                    page.on("requestfailed", _on_request_failed)
                    page.on("response", _on_response)
                    listeners_attached = True
            outcome = await self._execute_prepared_order(
                page,
                order,
                effective_dry_run=effective_dry_run,
                prepared=prepared,
                retry_max_attempts=retry_max_attempts,
                retry_window_ms=retry_window_ms,
                retry_interval_ms=retry_interval_ms,
                acquire_submit_slot=acquire_submit_slot,
                should_continue=should_continue,
                on_retry_rejection=on_retry_rejection,
                first_dispatch_guard=first_dispatch_guard,
                initial_click_at=initial_click_at,
                use_direct_fetch=use_direct_fetch,
                trace=trace,
            )
            if pending_api_tasks:
                with suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.gather(*list(pending_api_tasks), return_exceptions=True),
                        timeout=0.25,
                    )
            for attempt_timing in trace.attempts:
                if attempt_timing.outcome == "IN_PROGRESS":
                    attempt_timing.outcome = outcome.status
            return replace(
                outcome,
                attempt_timings=tuple(trace.attempts),
                http_responses=tuple(http_events),
            )
        except BaseException:
            for attempt_timing in trace.attempts:
                if attempt_timing.outcome == "IN_PROGRESS":
                    attempt_timing.outcome = "INTERRUPTED"
            raise
        finally:
            _API_OUTCOMES.reset(api_token)
            if listeners_attached:
                with suppress(Exception):
                    page.remove_listener("request", _on_request)
                with suppress(Exception):
                    page.remove_listener("requestfailed", _on_request_failed)
                with suppress(Exception):
                    page.remove_listener("response", _on_response)
            for task in list(pending_api_tasks):
                if not task.done():
                    task.cancel()
            for task in list(pending_api_tasks):
                with suppress(BaseException):
                    await task
            monitor = self._monitors.pop(page, None)
            if monitor is not None:
                with suppress(Exception):
                    await monitor.close()
            # This also leaves diagnostics for raised/cancelled executions with no SubmitOutcome.
            # Logging failures must never mask a trading result or execution exception.
            for timing in trace.attempts:
                with suppress(Exception):
                    logger.info(
                        "order_attempt_timing user_id=%s order_key=%s timing=%s",
                        order.user_id,
                        order.order_key,
                        json.dumps(asdict(timing), ensure_ascii=False),
                    )

    async def _execute_prepared_order(
        self,
        page: Page,
        order: OrderRecord,
        *,
        effective_dry_run: bool,
        trace: _ExecutionTrace,
        prepared: PrewarmResult | None = None,
        retry_max_attempts: int = 1,
        retry_window_ms: int = 0,
        retry_interval_ms: int = 350,
        acquire_submit_slot: Callable[[], AbstractAsyncContextManager[None]] | None = None,
        should_continue: Callable[[], Awaitable[bool]] | None = None,
        on_retry_rejection: Callable[[int, str], Awaitable[None]] | None = None,
        first_dispatch_guard: Callable[[], Awaitable[bool]] | None = None,
        initial_click_at: datetime | None = None,
        use_direct_fetch: bool = False,
    ) -> SubmitOutcome:
        """Execute final submit (or bounded SEO-compliant retries) on an already-prewarmed page.

        Retries fire on the retry interval only: never await broker poll/confirm between
        clicks. Background polls may stop further clicks on SUBMITTED or non-retryable
        FAILED, but UNKNOWN never stops the click loop — after the loop, UNKNOWN is
        returned only when no success/failure was confirmed. An in-page scheduled opening
        click fires via ``IN_PAGE_CLICK_JS``; retries still wait on ``retry_interval_ms``.
        """

        async def capture(prefix: str) -> str | None:
            if not trace.attempts:
                return await self._capture_screenshot(page, prefix)
            with _timed_phase(trace.attempts[-1], "screenshot"):
                return await self._capture_screenshot(page, prefix)

        if effective_dry_run:
            _, submit_loc = await self._find_first(
                page, self.selectors.submit_button, timeout_ms=2000
            )
            if submit_loc is None:
                shot = await capture(self._order_shot_prefix(order, "submit_missing"))
                return SubmitOutcome(
                    status="FAILED",
                    detail="Submit button disappeared before trigger",
                    screenshot_name=shot,
                    attempts=0,
                )
            shot = await capture(self._order_shot_prefix(order, "dryrun"))
            return SubmitOutcome(
                status="DRY_RUN_DONE",
                detail="Dry-run completed; order inputs verified without clicking final submit.",
                screenshot_name=shot,
                attempts=0,
            )

        slot_factory = acquire_submit_slot or _noop_slot
        max_attempts = max(1, retry_max_attempts)
        use_in_page = initial_click_at is not None
        direct_fetch_req = (
            self._build_order_fetch_request(page, order)
            if use_direct_fetch
            else None
        )
        direct_fetch_active = direct_fetch_req is not None
        loop_start_mono = time.perf_counter()
        retry_deadline = loop_start_mono + retry_window_ms / 1000.0
        last_click_mono: float | None = None
        last_err_detail = ""
        clicks_sent = 0
        all_indicators = list(self.selectors.error_indicators) + list(
            self.selectors.success_indicators
        )

        api_buf = _API_OUTCOMES.get()
        prev_attempt_api_cursor = 0
        decided_status: Literal["SUBMITTED", "FAILED"] | None = None
        decided_sel = ""
        saw_failed = False
        poll_tasks: list[asyncio.Task[None]] = []

        async def cancel_poll() -> None:
            tasks = poll_tasks[:]
            poll_tasks.clear()
            for task in tasks:
                if not task.done():
                    task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task

        async def _wait_for_inflight_order_post(
            timing: AttemptTiming, after_cursor: int
        ) -> Literal["clear", "decided", "unresolved", "ambiguous", "aborted"]:
            nonlocal decided_status, decided_sel
            if api_buf is None:
                return "clear"
            while api_buf.has_inflight(after_cursor) and decided_status is None:
                remaining_s = retry_deadline - time.perf_counter()
                if remaining_s <= 0:
                    return "unresolved"
                if should_continue is not None and not await should_continue():
                    return "aborted"
                since_ver = api_buf.version
                if not api_buf.has_inflight(after_cursor) or decided_status is not None:
                    break
                with _timed_phase(timing, "inflight_wait"), suppress(TimeoutError):
                    await asyncio.wait_for(
                        api_buf.wait_update(since_ver),
                        timeout=min(remaining_s, 0.25),
                    )
            if api_buf.evaluate(after_cursor) is not None and poll_tasks:
                active_polls = [t for t in poll_tasks if not t.done()]
                if active_polls:
                    wait_poll_s = min(0.25, max(0.05, retry_deadline - time.perf_counter()))
                    await asyncio.wait(active_polls, timeout=wait_poll_s)
            if decided_status is not None:
                return "decided"
            api_eval = api_buf.evaluate(after_cursor)
            if api_eval is not None and api_eval[0][0] == "SUBMITTED":
                decided_status = "SUBMITTED"
                decided_sel = api_eval[0][1]
                return "decided"
            if api_buf.has_inflight(after_cursor):
                return "unresolved"
            if api_buf.has_ambiguous(after_cursor) or api_buf.has_network_failure(after_cursor):
                return "ambiguous"
            return "clear"

        async def run_poll(
            click_num: int,
            timing: AttemptTiming,
            *,
            api_cursor: int = 0,
        ) -> None:
            nonlocal decided_status, decided_sel, saw_failed, last_err_detail
            cursor_token = _API_CURSOR.set(api_cursor)
            try:
                try:
                    with _timed_phase(timing, "outcome_poll"):
                        (
                            outcome_status,
                            match_sel,
                            match_text,
                        ) = await self._poll_submission_outcome(page)
                except asyncio.CancelledError:
                    if not timing.reason:
                        timing.reason = "poll_cancelled_for_next_click"
                    if timing.outcome == "IN_PROGRESS":
                        timing.outcome = "UNKNOWN"
                    raise
                except Exception as exc:
                    timing.outcome = "UNKNOWN"
                    timing.outcome_detected_at = now_tehran().isoformat()
                    timing.reason = f"poll_exception:{type(exc).__name__}"
                    return
            finally:
                _API_CURSOR.reset(cursor_token)

            timing.outcome = outcome_status
            timing.outcome_detected_at = now_tehran().isoformat()
            api_match = api_buf.last_match if api_buf is not None else None
            monitor = self._monitors.get(page)
            if (
                api_match is not None
                and api_match.status == outcome_status
                and api_match.selector == match_sel
            ):
                timing.reason = api_match.reason
                timing.evidence_source = "broker_api"
                timing.matched_selector = api_match.selector
                timing.matched_text = api_match.text[:200]
                timing.browser_observed_ms = api_match.observed_ms
                timing.observed_signals = [dict(item) for item in api_match.signals]
                if monitor is not None:
                    timing.browser_click_ms = monitor.last.click_ms
                    timing.browser_generation = monitor.last.generation
                    timing.click_trusted = monitor.last.click_trusted
            else:
                timing.reason = (
                    "no_fresh_signal" if outcome_status == "UNKNOWN" else "fresh_indicator"
                )
                timing.matched_selector = match_sel
                timing.matched_text = (match_text or "")[:200]
                timing.evidence_source = "native_locator"
                if monitor is not None:
                    evidence = monitor.last
                    timing.reason = evidence.reason
                    timing.evidence_source = evidence.source
                    timing.browser_observed_ms = evidence.observed_ms
                    timing.browser_click_ms = evidence.click_ms
                    timing.browser_generation = evidence.generation
                    timing.click_trusted = evidence.click_trusted
                    timing.observed_signals = [dict(item) for item in evidence.signals]
                    if evidence.text and not timing.matched_text:
                        timing.matched_text = evidence.text[:200]

            if outcome_status == "SUBMITTED":
                decided_status = "SUBMITTED"
                decided_sel = match_sel
                return
            if decided_status is not None:
                return
            if outcome_status == "FAILED":
                saw_failed = True
                last_err_detail = (
                    f"Broker rejected order on attempt {click_num} "
                    f"(matched error indicator: {match_sel})"
                )
                if not self._is_retryable_rejection(match_text):
                    decided_status = "FAILED"
                    decided_sel = match_sel
                    timing.retry_stop_reason = "non_retryable_rejection"
                    return
                if on_retry_rejection is not None:
                    with _timed_phase(timing, "rejection_callback"):
                        await on_retry_rejection(click_num, last_err_detail)
                return
            # UNKNOWN: never stop the click loop; reconcile after attempts/window end.

        try:
            if initial_click_at is not None:
                timing = AttemptTiming(
                    attempt=1,
                    started_at=now_tehran().isoformat(),
                    retry_interval_ms=retry_interval_ms,
                    retry_window_ms=retry_window_ms,
                    confirm_wait_ms=self.selectors.confirm_wait_ms,
                )
                trace.attempts.append(timing)

                submit_loc = None
                if not direct_fetch_active:
                    with _timed_phase(timing, "resolve_submit"):
                        submit_loc = await self._resolve_submit_locator(
                            page, prepared, prefer_prebound=True
                        )
                if not direct_fetch_active and submit_loc is None:
                    timing.reason = "Submit button disappeared before trigger"
                else:
                    slot_started = time.perf_counter()
                    payload = None
                    click_api_cursor = 0
                    wall_before = now_tehran()
                    mono_before = time.perf_counter()
                    eval_exc: BaseException | None = None
                    async with slot_factory():
                        timing.phase_ms["pacing_wait"] = timing.phase_ms.get(
                            "pacing_wait", 0.0
                        ) + round((time.perf_counter() - slot_started) * 1000.0, 3)
                        if first_dispatch_guard is not None:
                            with _timed_phase(timing, "first_dispatch_gate"):
                                allowed = await first_dispatch_guard()
                        else:
                            allowed = should_continue is None or await should_continue()
                        if not allowed:
                            timing.reason = "first_dispatch_aborted"
                        else:
                            refreshed_fetch_req = (
                                self._build_order_fetch_request(page, order)
                                if direct_fetch_active
                                else None
                            )
                            if direct_fetch_active and refreshed_fetch_req is None:
                                direct_fetch_active = False
                                with _timed_phase(timing, "resolve_submit"):
                                    submit_loc = await self._resolve_submit_locator(
                                        page, prepared, prefer_prebound=True
                                    )
                                if submit_loc is None:
                                    allowed = False
                                    timing.reason = "fetch_template_unavailable"
                            if allowed:
                                click_api_cursor = api_buf.mark() if api_buf is not None else 0
                                if api_buf is not None and api_buf.first_click_cursor is None:
                                    api_buf.first_click_cursor = click_api_cursor
                                wall_before = now_tehran()
                                mono_before = time.perf_counter()
                                target_epoch_ms = initial_click_at.timestamp() * 1000.0
                                remaining_s = max(
                                    0.0, (initial_click_at - wall_before).total_seconds()
                                )
                                placeholder = ClickTiming(
                                    started_at=wall_before.isoformat(),
                                    started_offset_ms=round(
                                        (mono_before - trace.started_mono) * 1000.0, 3
                                    ),
                                    gap_ms=None,
                                    dispatch_method=(
                                        "in_page_fetch" if direct_fetch_active else "in_page_js"
                                    ),
                                )
                                timing.click_calls.append(placeholder)
                                eval_timeout_s = max(
                                    self.selectors.action_timeout_ms / 1000.0,
                                    remaining_s + 5.0,
                                )
                                try:
                                    async with asyncio.timeout(eval_timeout_s):
                                        if direct_fetch_active and refreshed_fetch_req is not None:
                                            payload = await page.evaluate(
                                                IN_PAGE_FETCH_JS,
                                                {
                                                    **refreshed_fetch_req,
                                                    "targetEpochMs": target_epoch_ms,
                                                },
                                            )
                                        else:
                                            assert submit_loc is not None
                                            payload = await submit_loc.evaluate(
                                                IN_PAGE_CLICK_JS, target_epoch_ms
                                            )
                                except BaseException as exc:
                                    placeholder.result = "RAISED"
                                    placeholder.completed_at = now_tehran().isoformat()
                                    placeholder.duration_ms = round(
                                        (time.perf_counter() - mono_before) * 1000.0, 3
                                    )
                                    if isinstance(exc, asyncio.CancelledError):
                                        raise
                                    eval_exc = exc

                    if eval_exc is not None:
                        timing.reason = "click_call_exception"
                        timing.outcome = "UNKNOWN"
                        timing.outcome_detected_at = now_tehran().isoformat()
                        shot = await capture(self._order_shot_prefix(order, "unknown"))
                        return SubmitOutcome(
                            status="UNKNOWN",
                            detail=(
                                "click_call_exception on scheduled click "
                                f"({type(eval_exc).__name__}). "
                                "Check EasyTrader open orders manually."
                            ),
                            screenshot_name=shot,
                            attempts=max(1, clicks_sent),
                        )

                    if allowed:
                        wall_after = now_tehran()
                        mono_after = time.perf_counter()
                        ev = payload.get("event") if isinstance(payload, dict) else None
                        if not isinstance(payload, dict) or not isinstance(ev, dict):
                            placeholder.result = "RAISED"
                            placeholder.completed_at = wall_after.isoformat()
                            placeholder.duration_ms = round(
                                (mono_after - mono_before) * 1000.0, 3
                            )
                            timing.reason = "click_call_exception"
                            timing.outcome = "UNKNOWN"
                            timing.outcome_detected_at = now_tehran().isoformat()
                            shot = await capture(self._order_shot_prefix(order, "unknown"))
                            return SubmitOutcome(
                                status="UNKNOWN",
                                detail=(
                                    "click_call_exception on scheduled click (invalid payload). "
                                    "Check EasyTrader open orders manually."
                                ),
                                screenshot_name=shot,
                                attempts=1,
                            )

                        ev_started = float(ev["started"])
                        ev_completed = float(ev.get("completed", ev_started))
                        fired, completed, fire_mono = _reconstruct_in_page_click_timing(
                            payload,
                            wall_before=wall_before,
                            wall_after=wall_after,
                            mono_before=mono_before,
                            mono_after=mono_after,
                        )
                        click_timing = ClickTiming(
                            started_at=fired.isoformat(),
                            started_offset_ms=round(
                                (fire_mono - trace.started_mono) * 1000.0, 3
                            ),
                            gap_ms=None,
                            completed_at=completed.isoformat(),
                            duration_ms=round(max(0.0, ev_completed - ev_started), 3),
                            result="RAISED" if ev.get("error") else "RETURNED",
                            dispatch_method=(
                                "in_page_fetch" if direct_fetch_active else "in_page_js"
                            ),
                            button_disabled_before=(
                                None
                                if direct_fetch_active
                                else (bool(ev["disabled"]) if "disabled" in ev else None)
                            ),
                            button_disabled_after=(
                                None
                                if direct_fetch_active
                                else (
                                    bool(ev["disabled_after"]) if "disabled_after" in ev else None
                                )
                            ),
                        )

                        timing.click_calls.clear()
                        if ev.get("error"):
                            timing.click_calls.append(click_timing)
                            timing.reason = "click_call_exception"
                            timing.outcome = "UNKNOWN"
                            timing.outcome_detected_at = now_tehran().isoformat()
                            shot = await capture(self._order_shot_prefix(order, "unknown"))
                            return SubmitOutcome(
                                status="UNKNOWN",
                                detail=(
                                    "click_call_exception on scheduled click (attempts=1). "
                                    "Check EasyTrader open orders manually."
                                ),
                                screenshot_name=shot,
                                attempts=1,
                            )

                        if not ev.get("dispatched"):
                            timing.reason = (
                                "in_page_fetch_not_dispatched"
                                if direct_fetch_active
                                else (
                                    "submit_button_disconnected"
                                    if not ev.get("connected", True)
                                    else "submit_button_disabled"
                                )
                            )
                        else:
                            try:
                                timing.click_calls.append(click_timing)
                                clicks_sent += 1
                                prev_attempt_api_cursor = click_api_cursor
                                retry_deadline = fire_mono + retry_window_ms / 1000.0
                                last_click_mono = time.perf_counter()
                                trace.previous_click_mono = last_click_mono

                                with _timed_phase(timing, "confirmation"):
                                    if self.selectors.confirm_button:
                                        _, confirm_loc = await self._find_first(
                                            page,
                                            self.selectors.confirm_button,
                                            timeout_ms=2500,
                                        )
                                        if confirm_loc is not None:
                                            await confirm_loc.click(
                                                timeout=self.selectors.action_timeout_ms
                                            )
                                poll_tasks.append(
                                    asyncio.create_task(
                                        run_poll(
                                            clicks_sent,
                                            timing,
                                            api_cursor=click_api_cursor,
                                        ),
                                        name="submit-poll-1",
                                    )
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                for item in trace.attempts:
                                    if item.outcome == "IN_PROGRESS":
                                        item.outcome = "UNKNOWN"
                                    if not item.reason:
                                        item.reason = "post_click_exception"
                                timing.outcome_detected_at = now_tehran().isoformat()
                                shot = await capture(self._order_shot_prefix(order, "unknown"))
                                return SubmitOutcome(
                                    status="UNKNOWN",
                                    detail=(
                                        f"post_click_exception on click invocation {clicks_sent} "
                                        f"({type(exc).__name__}). "
                                        "Check EasyTrader open orders manually."
                                    ),
                                    screenshot_name=shot,
                                    attempts=clicks_sent,
                                )

                if clicks_sent == 0:
                    await cancel_poll()
                    shot = await capture(self._order_shot_prefix(order, "submit_missing"))
                    reason = next(
                        (item.reason for item in trace.attempts if item.reason),
                        "Submit button disappeared before trigger",
                    )
                    return SubmitOutcome(
                        status="FAILED",
                        detail=reason,
                        screenshot_name=shot,
                        attempts=0,
                    )

            for attempt in range(2 if use_in_page else 1, max_attempts + 1):
                if decided_status is not None:
                    break

                timing = AttemptTiming(
                    attempt=attempt,
                    started_at=now_tehran().isoformat(),
                    retry_interval_ms=retry_interval_ms,
                    retry_window_ms=retry_window_ms,
                    confirm_wait_ms=self.selectors.confirm_wait_ms,
                )
                trace.attempts.append(timing)
                if attempt > 1:
                    with _timed_phase(timing, "retry_guard"):
                        keep_going = should_continue is None or await should_continue()
                    if not keep_going:
                        if api_buf is not None and (
                            api_buf.has_inflight(prev_attempt_api_cursor)
                            or api_buf.has_ambiguous(prev_attempt_api_cursor)
                            or api_buf.has_network_failure(prev_attempt_api_cursor)
                        ):
                            if not timing.click_calls:
                                trace.attempts.pop()
                            if trace.attempts:
                                trace.attempts[-1].retry_stop_reason = "retry_aborted_inflight"
                            break
                        await cancel_poll()
                        shot = await capture(self._order_shot_prefix(order, "aborted"))
                        return SubmitOutcome(
                            status="FAILED",
                            detail=f"Retry aborted before attempt {attempt}: {last_err_detail}",
                            screenshot_name=shot,
                            attempts=clicks_sent,
                        )
                    if decided_status is not None:
                        if not timing.click_calls:
                            trace.attempts.pop()
                        break
                    if api_buf is not None and (
                        api_buf.has_inflight(prev_attempt_api_cursor)
                        or api_buf.has_ambiguous(prev_attempt_api_cursor)
                        or api_buf.has_network_failure(prev_attempt_api_cursor)
                    ):
                        inflight_state = await _wait_for_inflight_order_post(
                            timing, prev_attempt_api_cursor
                        )
                        if inflight_state == "decided":
                            if not timing.click_calls:
                                trace.attempts.pop()
                            break
                        if inflight_state != "clear":
                            still_uncertain = (
                                api_buf.has_inflight(prev_attempt_api_cursor)
                                or api_buf.has_ambiguous(prev_attempt_api_cursor)
                                or api_buf.has_network_failure(prev_attempt_api_cursor)
                            )
                            if inflight_state == "aborted" and not still_uncertain:
                                await cancel_poll()
                                shot = await capture(self._order_shot_prefix(order, "aborted"))
                                return SubmitOutcome(
                                    status="FAILED",
                                    detail=(
                                        f"Retry aborted before attempt {attempt}: {last_err_detail}"
                                    ),
                                    screenshot_name=shot,
                                    attempts=clicks_sent,
                                )
                            stop_map = {
                                "unresolved": "inflight_order_post_unresolved",
                                "ambiguous": "ambiguous_order_post_response",
                                "aborted": "retry_aborted_inflight",
                            }
                            if not timing.click_calls:
                                trace.attempts.pop()
                            if trace.attempts:
                                trace.attempts[-1].retry_stop_reason = stop_map[inflight_state]
                            break
                    if page not in self._monitors:
                        with _timed_phase(timing, "mark_stale_indicators"):
                            await self._mark_visible_indicators(page, all_indicators)
                    # Interval-only wait when no prior POST is in flight or ambiguous.
                    if acquire_submit_slot is None and last_click_mono is not None:
                        wait_s = (retry_interval_ms / 1000.0) - (
                            time.perf_counter() - last_click_mono
                        )
                        if wait_s > 0:
                            with _timed_phase(timing, "interval_sleep"):
                                await asyncio.sleep(wait_s)
                    if decided_status is not None:
                        if not timing.click_calls:
                            trace.attempts.pop()
                        break

                click_api_cursor = api_buf.mark() if api_buf is not None else 0
                halt_retries_for_inflight = False
                halt_reason = ""

                def _mark_click_cursor() -> None:
                    nonlocal click_api_cursor
                    if api_buf is not None:
                        click_api_cursor = api_buf.mark()
                        if api_buf.first_click_cursor is None:
                            api_buf.first_click_cursor = click_api_cursor

                async def before_click(
                    attempt=attempt,
                    timing=timing,
                    prev_cursor=prev_attempt_api_cursor,
                ) -> bool:
                    nonlocal halt_retries_for_inflight, halt_reason
                    if decided_status is not None:
                        timing.reason = "outcome_decided"
                        return False
                    if attempt == 1 and first_dispatch_guard is not None:
                        # The scheduled guard owns the post-wait policy check AND the
                        # final wall-clock check. Do not add another await after it.
                        with _timed_phase(timing, "first_dispatch_gate"):
                            allowed = await first_dispatch_guard()
                        if not allowed:
                            timing.reason = "first_dispatch_aborted"
                        else:
                            _mark_click_cursor()
                        return allowed
                    allowed = should_continue is None or await should_continue()
                    if attempt == 1:
                        if not allowed:
                            timing.reason = "dispatch_aborted"
                        else:
                            _mark_click_cursor()
                        return allowed
                    remaining = (retry_deadline - time.perf_counter()) * 1000
                    timing.retry_window_remaining_ms = round(remaining, 3)
                    timing.reason = (
                        "retry_aborted"
                        if not allowed
                        else "retry_window_expired"
                        if remaining <= 0
                        else ""
                    )
                    if not allowed or remaining <= 0:
                        if api_buf is not None and (
                            api_buf.has_inflight(prev_cursor)
                            or api_buf.has_ambiguous(prev_cursor)
                            or api_buf.has_network_failure(prev_cursor)
                        ):
                            halt_retries_for_inflight = True
                            halt_reason = (
                                "retry_aborted_inflight"
                                if not allowed
                                else (
                                    "inflight_order_post_unresolved"
                                    if api_buf.has_inflight(prev_cursor)
                                    else "ambiguous_order_post_response"
                                )
                            )
                            timing.reason = halt_reason
                        return False
                    # Let an in-flight poll observe a fast toast before we abandon it.
                    await asyncio.sleep(0)
                    if decided_status is not None:
                        timing.reason = "outcome_decided"
                        return False
                    if api_buf is not None and (
                        api_buf.has_inflight(prev_cursor)
                        or api_buf.has_ambiguous(prev_cursor)
                        or api_buf.has_network_failure(prev_cursor)
                    ):
                        inflight_state = await _wait_for_inflight_order_post(timing, prev_cursor)
                        if inflight_state == "decided":
                            timing.reason = "outcome_decided"
                            return False
                        if inflight_state != "clear":
                            stop_map = {
                                "unresolved": "inflight_order_post_unresolved",
                                "ambiguous": "ambiguous_order_post_response",
                                "aborted": "retry_aborted_inflight",
                            }
                            halt_retries_for_inflight = True
                            halt_reason = stop_map[inflight_state]
                            timing.reason = halt_reason
                            return False
                        allowed = should_continue is None or await should_continue()
                        remaining = (retry_deadline - time.perf_counter()) * 1000
                        timing.retry_window_remaining_ms = round(remaining, 3)
                        if not allowed or remaining <= 0:
                            timing.reason = (
                                "retry_aborted" if not allowed else "retry_window_expired"
                            )
                            return False
                    # Pacing is done; abandon a slow/UNKNOWN poll so it cannot block this click.
                    await cancel_poll()
                    _mark_click_cursor()
                    return True

                clicked_now = False
                try:
                    if direct_fetch_active:
                        clicked_now = await self._dispatch_direct_fetch_attempt(
                            page,
                            order,
                            acquire_slot=slot_factory,
                            timing=timing,
                            trace=trace,
                            before_click=before_click,
                        )
                    else:
                        clicked_now = await self._click_submit_attempt(
                            page,
                            prepared,
                            prefer_prebound=(attempt == 1),
                            acquire_slot=slot_factory,
                            timing=timing,
                            trace=trace,
                            before_click=before_click,
                        )
                    if not clicked_now:
                        if decided_status is not None:
                            if not timing.click_calls:
                                trace.attempts.pop()
                            break
                        if halt_retries_for_inflight:
                            if not timing.click_calls:
                                trace.attempts.pop()
                            if trace.attempts:
                                trace.attempts[-1].retry_stop_reason = halt_reason
                            break
                        await cancel_poll()
                        shot = await capture(self._order_shot_prefix(order, "submit_missing"))
                        detail = timing.reason or (
                            "Submit button disappeared before trigger"
                            if attempt == 1
                            else (
                                f"Submit button disappeared before attempt {attempt} "
                                f"({last_err_detail})"
                            )
                        )
                        return SubmitOutcome(
                            status="FAILED",
                            detail=detail,
                            screenshot_name=shot,
                            attempts=clicks_sent,
                        )

                    clicks_sent += 1
                    prev_attempt_api_cursor = click_api_cursor
                    last_click_mono = time.perf_counter()

                    with _timed_phase(timing, "confirmation"):
                        if self.selectors.confirm_button:
                            _, confirm_loc = await self._find_first(
                                page,
                                self.selectors.confirm_button,
                                timeout_ms=2500,
                            )
                            if confirm_loc is not None:
                                await confirm_loc.click(timeout=self.selectors.action_timeout_ms)

                    # Reconcile in the background — never await before the next click.
                    poll_tasks.append(
                        asyncio.create_task(
                            run_poll(clicks_sent, timing, api_cursor=click_api_cursor),
                            name=f"submit-poll-{clicks_sent}",
                        )
                    )
                except Exception as exc:
                    await cancel_poll()
                    if timing.click_calls:
                        clicks_sent = sum(len(t.click_calls) for t in trace.attempts)
                        timing.reason = (
                            "post_click_exception" if clicked_now else "click_call_exception"
                        )
                        timing.outcome_detected_at = now_tehran().isoformat()
                        shot = await capture(self._order_shot_prefix(order, "unknown"))
                        return SubmitOutcome(
                            status="UNKNOWN",
                            detail=(
                                f"{timing.reason} on click invocation {clicks_sent} "
                                f"({type(exc).__name__}). "
                                "Check EasyTrader open orders manually."
                            ),
                            screenshot_name=shot,
                            attempts=clicks_sent,
                        )
                    raise

            if poll_tasks:
                pending_polls = poll_tasks[:]
                poll_tasks.clear()
                for task in pending_polls:
                    with suppress(asyncio.CancelledError):
                        await task
        finally:
            await cancel_poll()

        if decided_status == "SUBMITTED":
            shot = await capture(self._order_shot_prefix(order, "submitted"))
            suffix = f" on attempt {clicks_sent}" if clicks_sent > 1 else ""
            return SubmitOutcome(
                status="SUBMITTED",
                detail=f"Order submitted{suffix} (matched success indicator: {decided_sel})",
                screenshot_name=shot,
                attempts=clicks_sent,
            )

        if decided_status == "FAILED" or saw_failed:
            if not any(t.retry_stop_reason for t in trace.attempts):
                if clicks_sent >= max_attempts:
                    stop_reason = "attempt_limit"
                elif retry_window_ms <= 0:
                    stop_reason = "retry_disabled"
                else:
                    stop_reason = "retry_window_expired"
                if trace.attempts:
                    trace.attempts[-1].retry_stop_reason = stop_reason
            shot = await capture(self._order_shot_prefix(order, "rejected"))
            return SubmitOutcome(
                status="FAILED",
                detail=last_err_detail or "Order submission failed after retries",
                screenshot_name=shot,
                attempts=clicks_sent,
            )

        shot = await capture(self._order_shot_prefix(order, "unknown"))
        unresolved = next(
            (t.reason for t in reversed(trace.attempts) if t.click_calls and t.reason),
            trace.attempts[-1].reason if trace.attempts else "no_fresh_signal",
        )
        return SubmitOutcome(
            status="UNKNOWN",
            detail=(
                f"Submit outcome unresolved ({unresolved}). Check EasyTrader open orders manually."
            ),
            screenshot_name=shot,
            attempts=clicks_sent,
        )
