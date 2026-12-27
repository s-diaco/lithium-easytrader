"""Single-process precision asyncio multi-stage multi-tenant order scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx

from .adapter import (
    ORDER_API_PATH_RE,
    AttemptTiming,
    BrokerOrdersSnapshot,
    ClickToSendMeasurement,
    EasyTraderAdapter,
    OmsClockProbeResult,
    PrewarmResult,
    SessionCheckResult,
)
from .browser import BrowserManager
from .config import OpenClickMode, Settings
from .ledger import Ledger, OrderRecord
from .notifier import Notifier
from .timeutil import (
    HIGH_PRECISION_CLOCK_SOURCES,
    BrokerClockStatus,
    ClockSyncStatus,
    average_edge_samples,
    check_clock_sync,
    compute_click_to_send_lead,
    derive_probe_price,
    filter_edge_samples,
    format_tehran,
    measure_broker_clock_offset,
    normalize_symbol_key,
    now_tehran,
    resolve_broker_server_time_url,
)

logger = logging.getLogger(__name__)

JobKey = tuple[int, str]


class BrokerOrdersBusyError(RuntimeError):
    """Raised when an order is active or imminent."""


# The scheduler measures its own edge samples a few minutes before the open.
# A dashboard Probe stays a check and does not place these clicks.
OPEN_EDGE_LEAD_S = 180
OPEN_EDGE_PROBES = 5
# Leave the last seconds for prewarm and the precision wait.
OPEN_EDGE_MIN_REMAINING_S = 20
# Claim is about 5–21ms, the dispatch gate about 1–17ms, and CDP IPC ~15–35ms.
# On contended vCPUs, 80ms still overshot planned_click_at by +19ms; arm 200ms
# early so SQLite claim, policy checks, and CDP IPC always finish first.
OPEN_CLICK_ARM_LEAD_MS = 200
# Minimum spacing between pre-open click-to-send probe clicks (seconds).
OPEN_CLICK_LEAD_INTERVAL_S = 1.5
# Warm authenticated in-page OMS server-time probe + keep-alive lead before open.
OPEN_OMS_PROBE_LEAD_S = 5.0
OPEN_OMS_PROBE_COUNT = 4
OPEN_OMS_PROBE_INTERVAL_MS = 60
# Upper bound for optional one-way network lead added to click-to-send lead.
OPEN_CLICK_ONE_WAY_LEAD_CAP_MS = 50.0


@dataclass(frozen=True, slots=True)
class OpenEdgeAverage:
    """Averaged pre-open clock/RTT checks taken before one open instant."""

    sampled_at: datetime
    offset_ms: float
    rtt_ms: float
    source: str = "http-date-edge"


@dataclass(frozen=True, slots=True)
class OpenClickLead:
    """Pre-open click-to-send lead for one (open_at, user_id)."""

    sampled_at: datetime
    lead_ms: float
    min_warm_ms: float
    safety_margin_ms: float
    median_warm_ms: float | None = None
    base_warm_ms: float | None = None
    estimator: Literal["min", "median"] = "min"


@dataclass(frozen=True, slots=True)
class OpenClickPlan:
    """Opening clicks for one order. ``open_at`` stays the scheduled instant."""

    fresh: bool
    open_at: datetime
    center_at: datetime
    click_at: tuple[datetime, ...]
    rtt_ms: float | None
    one_way_ms: float | None
    sample_at: str | None
    applied_offset_ms: float
    center_reason: str
    host_error_exceeds_one_way: bool = False
    mode: OpenClickMode = "in_page"
    fallback_reason: str | None = None
    lead_ms: float = 0.0
    lead_sample_at: str | None = None
    lead_fresh: bool = False
    lead_reason: str = "disabled"
    lead_estimator: str = "min"
    lead_one_way_ms: float = 0.0
    target_bias_ms: int = 0


class SymbolOrderPacer:
    """Enforces >=300ms click-to-click spacing for live orders per (user_id, symbol)."""

    def __init__(self) -> None:
        self._locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._last_submit_mono: dict[tuple[int, str], float] = {}

    @asynccontextmanager
    async def slot(
        self,
        user_id: int,
        symbol: str,
        *,
        min_interval_ms: int,
        on_delay: Callable[[float], Awaitable[None]] | None = None,
    ) -> AsyncIterator[None]:
        key = (user_id, normalize_symbol_key(symbol))
        lock = self._locks.setdefault(key, asyncio.Lock())
        interval_s = max(0.3, min_interval_ms / 1000.0)
        async with lock:
            last_mono = self._last_submit_mono.get(key)
            if last_mono is not None:
                wait_s = (last_mono + interval_s) - time.perf_counter()
                if wait_s > 0:
                    if on_delay is not None:
                        await on_delay(round(wait_s * 1000.0, 2))
                    await asyncio.sleep(wait_s)
            try:
                yield
            finally:
                # A raised/cancelled click may still have reached the browser.
                self._last_submit_mono[key] = time.perf_counter()


class OrderScheduler:
    """Runs T-10m session check, T-3m edge average, T-60s prewarm, then the click."""

    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        browser: BrowserManager,
        adapter: EasyTraderAdapter,
        notifier: Notifier,
        *,
        on_prewarm_starting: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.ledger = ledger
        self.browser = browser
        self.adapter = adapter
        self.notifier = notifier
        self._on_prewarm_starting = on_prewarm_starting

        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._checked_keys: set[JobKey] = set()
        self._last_session_ok_mono: dict[int, float] = {}
        self._last_broker_clock_mono: float = 0.0
        self._active_jobs: dict[JobKey, asyncio.Task[None]] = {}
        self._symbol_pacer = SymbolOrderPacer()
        self._user_nav_locks: dict[int, asyncio.Lock] = {}
        self._open_edges: dict[str, OpenEdgeAverage] = {}
        self._open_edge_attempts: dict[str, int] = {}
        self._open_edge_tasks: dict[str, asyncio.Task[None]] = {}
        self._open_edge_sem = asyncio.Semaphore(1)
        self._open_click_leads: dict[tuple[str, int], OpenClickLead] = {}
        self._open_click_lead_attempted: set[tuple[str, int]] = set()
        self._open_click_lead_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._open_oms_probed: set[tuple[str, int]] = set()
        self._open_oms_probe_locks: dict[tuple[str, int], asyncio.Lock] = {}

    def _user_nav_lock(self, user_id: int) -> asyncio.Lock:
        return self._user_nav_locks.setdefault(user_id, asyncio.Lock())

    def _click_lead_lock(self, open_key: str, user_id: int) -> asyncio.Lock:
        return self._open_click_lead_locks.setdefault((open_key, user_id), asyncio.Lock())

    def _oms_probe_lock(self, open_key: str, user_id: int) -> asyncio.Lock:
        return self._open_oms_probe_locks.setdefault((open_key, user_id), asyncio.Lock())

    async def _maybe_persist_user_state(self, state_path: Path) -> None:
        persist_fn = getattr(self.browser, "persist_storage_state", None)
        if callable(persist_fn):
            with contextlib.suppress(Exception):
                await persist_fn(state_path)

    def set_prewarm_hook(self, hook: Callable[[], Awaitable[None]] | None) -> None:
        """Register an async hook invoked just before an order enters pre-warm."""
        self._on_prewarm_starting = hook

    def has_imminent_or_active_order(self, lead_seconds: float = 15.0) -> bool:
        """Return True if scheduler is running and an order is active or near pre-warm."""
        if self._task is None or self._task.done():
            return False
        if self._active_jobs:
            return True
        now = now_tehran()
        for order in self.ledger.list_pending_enabled_orders():
            target = order.execute_at_dt
            effective_target = self._resolve_effective_target(target)[0]
            prewarm_at = effective_target - timedelta(
                seconds=self.settings.prewarm_seconds + lead_seconds
            )
            late_cutoff = effective_target + timedelta(seconds=self.settings.late_grace_seconds)
            if prewarm_at <= now <= late_cutoff and not self.ledger.is_kill_switch_active(
                order.user_id
            ):
                return True
        return False

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self.ledger.recover_stale_in_flight_orders()
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="order-scheduler")
        logger.info("Order scheduler started.")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        for task in list(self._open_edge_tasks.values()):
            task.cancel()
        if self._open_edge_tasks:
            await asyncio.gather(*self._open_edge_tasks.values(), return_exceptions=True)
        self._open_edge_tasks.clear()
        for task in list(self._active_jobs.values()):
            task.cancel()
        if self._active_jobs:
            await asyncio.gather(*self._active_jobs.values(), return_exceptions=True)
        self._active_jobs.clear()

        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self.browser.shutdown()
        logger.info("Order scheduler stopped.")

    def notify_changed(self, *, user_id: int | None = None, order_key: str | None = None) -> None:
        """Wake scheduler immediately when orders, sessions, or kill switches change."""
        if user_id is not None and order_key is not None:
            self._checked_keys.discard((user_id, order_key))
        self._wake_event.set()

    def invalidate_user_session_cache(self, user_id: int) -> None:
        """Force fresh EasyTrader session verification on next precheck for this user."""
        self._last_session_ok_mono.pop(user_id, None)
        for key in list(self._checked_keys):
            if key[0] == user_id:
                self._checked_keys.discard(key)

    async def _notify_user(
        self,
        user_id: int,
        title: str,
        message: str,
        *,
        level: str = "INFO",
    ) -> None:
        user = self.ledger.get_user_by_id(user_id)
        prefix = f"[{user.username}] " if user else f"[user:{user_id}] "
        full_title = f"{prefix}{title}"
        chat_id = user.telegram_chat_id if user else ""

        notify_user_fn = getattr(self.notifier, "notify_user", None)
        if callable(notify_user_fn):
            await notify_user_fn(full_title, message, level=level, chat_id=chat_id)
        else:
            await self.notifier.notify(full_title, message, level=level)

    async def check_session_now(self, user_id: int) -> SessionCheckResult:
        """Run an immediate on-demand session check for one user and update ledger health."""
        user = self.ledger.get_user_by_id(user_id)
        if user is None:
            return SessionCheckResult(
                authenticated=False,
                status="unknown",
                detail="User not found",
                url=self.settings.broker_base_url,
            )

        state_path = self.settings.user_storage_state_path(user.id)
        if not self.browser.has_storage_state(state_path):
            self.ledger.set_session_health(
                user.id, "missing", "storage_state.json not uploaded yet"
            )
            self._last_session_ok_mono.pop(user.id, None)
            return SessionCheckResult(
                authenticated=False,
                status="unknown",
                detail="storage_state.json not found; login locally and upload it",
                url=self.settings.broker_base_url,
            )

        async with (
            self._user_nav_lock(user.id),
            self.browser.page_lease(storage_state_path=state_path, close_immediately=True) as page,
        ):
            result = await self.adapter.check_session(page)
            if result.authenticated:
                await self._maybe_persist_user_state(state_path)

        self.ledger.set_session_health(
            user.id, result.status, result.detail, account=result.account or None
        )
        if result.authenticated:
            self._last_session_ok_mono[user.id] = time.monotonic()
        else:
            self._last_session_ok_mono.pop(user.id, None)

        if self.settings.broker_clock_sync_enabled and (
            self._last_broker_clock_mono == 0.0
            or (time.monotonic() - self._last_broker_clock_mono) >= 120
        ):
            await self.probe_broker_clock(precise=False)
        return result

    async def fetch_broker_orders_now(
        self,
        user_id: int,
        *,
        symbol: str | None = None,
        include_queue: bool = True,
    ) -> BrokerOrdersSnapshot:
        """Run a read-only live EasyTrader order & queue check coordinated with the scheduler."""
        if self.has_imminent_or_active_order(lead_seconds=15.0):
            raise BrokerOrdersBusyError(
                "A scheduled order is active or entering pre-warm. Try again shortly."
            )

        user = self.ledger.get_user_by_id(user_id)
        if user is None:
            return BrokerOrdersSnapshot(
                authenticated=False,
                checked_at=now_tehran().isoformat(),
                orders=(),
                detail="User not found",
            )

        state_path = self.settings.user_storage_state_path(user.id)
        if not self.browser.has_storage_state(state_path):
            self.ledger.set_session_health(
                user.id, "missing", "storage_state.json not uploaded yet"
            )
            self._last_session_ok_mono.pop(user.id, None)
            return BrokerOrdersSnapshot(
                authenticated=False,
                checked_at=now_tehran().isoformat(),
                orders=(),
                detail="storage_state.json not found; login locally and upload it",
            )

        async with (
            self._user_nav_lock(user.id),
            self.browser.page_lease(storage_state_path=state_path, close_immediately=True) as page,
        ):
            snapshot = await self.adapter.fetch_broker_orders(
                page, symbol=symbol, include_queue=include_queue
            )
            if snapshot.authenticated:
                await self._maybe_persist_user_state(state_path)

        if snapshot.authenticated:
            self._last_session_ok_mono[user.id] = time.monotonic()
            if user.session_status != "valid":
                self.ledger.set_session_health(user.id, "valid", "Authenticated session verified")
        else:
            self._last_session_ok_mono.pop(user.id, None)
            self.ledger.set_session_health(
                user.id, "expired", snapshot.detail or "EasyTrader session expired"
            )

        self.ledger.add_audit_log(
            "broker_orders_checked",
            user_id=user.id,
            level="INFO" if snapshot.authenticated else "WARNING",
            details={
                "authenticated": snapshot.authenticated,
                "order_count": len(snapshot.orders),
                "queue_checked": snapshot.queue_checked,
                "symbol_filter": (symbol or "").strip() or None,
            },
        )
        return snapshot

    async def probe_broker_clock(self, *, precise: bool = False) -> BrokerClockStatus:
        """Measure local vs broker server clock offset and store in ledger.

        A dashboard Probe is a check. Opening clicks use the scheduler's own
        pre-open edge average, not this stored sample. Coarse probes never
        displace a fresh high-precision sample in the ledger.
        """
        st_url = self.settings.broker_server_time_url.strip()
        if st_url:
            status = await measure_broker_clock_offset(
                self.settings.broker_base_url,
                sample_second_edge=precise,
                server_time_url=st_url,
            )
        else:
            status = await measure_broker_clock_offset(
                self.settings.broker_base_url,
                sample_second_edge=precise,
            )
        stored, _wrote = self.ledger.set_broker_clock_status(status)
        if status.offset_ms is not None:
            self._last_broker_clock_mono = time.monotonic()
        return stored

    def _fresh_open_edge(self, open_at: datetime) -> OpenEdgeAverage | None:
        """Average taken in the few minutes before this open, or nothing."""
        edge = self._open_edges.get(open_at.isoformat())
        if edge is None or edge.rtt_ms <= 0:
            return None
        lead_s = (open_at - edge.sampled_at).total_seconds()
        if lead_s < -OPEN_EDGE_MIN_REMAINING_S or lead_s > OPEN_EDGE_LEAD_S + 15:
            return None
        return edge

    def _open_edge_due(self, open_at: datetime, now: datetime) -> bool:
        if not self.settings.broker_clock_sync_enabled:
            return False
        remaining_s = (open_at - now).total_seconds()
        if now < open_at - timedelta(seconds=OPEN_EDGE_LEAD_S):
            return False
        return remaining_s > OPEN_EDGE_MIN_REMAINING_S

    def _prune_open_edges(self, now: datetime) -> None:
        cutoff = now - timedelta(seconds=max(60.0, self.settings.late_grace_seconds + 30.0))
        keys = (
            set(self._open_edges)
            | set(self._open_edge_attempts)
            | set(self._open_edge_tasks)
        )
        for key in keys:
            try:
                open_dt = datetime.fromisoformat(key)
                if open_dt.tzinfo is None:
                    open_dt = open_dt.replace(tzinfo=now.tzinfo)
            except ValueError:
                open_dt = None
            if open_dt is not None and open_dt >= cutoff:
                continue
            task = self._open_edge_tasks.get(key)
            if task is not None and not task.done():
                continue
            self._open_edge_tasks.pop(key, None)
            self._open_edges.pop(key, None)
            self._open_edge_attempts.pop(key, None)

        lead_keys = (
            set(self._open_click_leads)
            | self._open_click_lead_attempted
            | set(self._open_click_lead_locks)
            | self._open_oms_probed
            | set(self._open_oms_probe_locks)
        )
        for pair_key in lead_keys:
            open_key, _uid = pair_key
            try:
                open_dt = datetime.fromisoformat(open_key)
                if open_dt.tzinfo is None:
                    open_dt = open_dt.replace(tzinfo=now.tzinfo)
            except ValueError:
                open_dt = None
            if open_dt is not None and open_dt >= cutoff:
                continue
            lock = self._open_click_lead_locks.get(pair_key)
            oms_lock = self._open_oms_probe_locks.get(pair_key)
            if (lock is not None and lock.locked()) or (
                oms_lock is not None and oms_lock.locked()
            ):
                continue
            self._open_click_leads.pop(pair_key, None)
            self._open_click_lead_attempted.discard(pair_key)
            self._open_click_lead_locks.pop(pair_key, None)
            self._open_oms_probed.discard(pair_key)
            self._open_oms_probe_locks.pop(pair_key, None)

    def _fresh_open_click_lead(self, open_at: datetime, user_id: int) -> OpenClickLead | None:
        """Return fresh pre-open click-to-send lead for (open_at, user_id), if any."""
        lead = self._open_click_leads.get((open_at.isoformat(), user_id))
        if lead is None or lead.lead_ms < 0:
            return None
        age_s = (open_at - lead.sampled_at).total_seconds()
        if age_s < 0 or age_s > self.settings.prewarm_seconds + 30:
            return None
        return lead

    def _pre_open_lead_cutoff(self, target_dt: datetime) -> datetime | None:
        """Latest wall time allowed for pre-open sampling (strictly before 08:45 - guard)."""
        open_0845 = target_dt.replace(hour=8, minute=45, second=0, microsecond=0)
        if target_dt < open_0845:
            return None
        return min(open_0845, target_dt) - timedelta(seconds=self.settings.open_click_lead_guard_s)

    def _is_pre_open_lead_window(self, target_dt: datetime, now: datetime) -> bool:
        """True only on the morning of target_dt strictly before 08:45:00 - guard_s."""
        cutoff = self._pre_open_lead_cutoff(target_dt)
        return cutoff is not None and now.date() == target_dt.date() and now < cutoff

    async def _maybe_sample_open_edge(self, open_at: datetime, now: datetime) -> None:
        """Await one batch. The scheduler loop does not call this."""
        key = open_at.isoformat()
        if not self._open_edge_due(open_at, now) or key in self._open_edges:
            return
        if self._open_edge_attempts.get(key, 0) >= 2:
            return
        self._open_edge_attempts[key] = self._open_edge_attempts.get(key, 0) + 1
        await self._collect_open_edge(open_at)

    def _schedule_open_edge(self, open_at: datetime, now: datetime) -> None:
        """Start the batch in the background so the loop can still prewarm."""
        key = open_at.isoformat()
        if not self._open_edge_due(open_at, now) or key in self._open_edges:
            return
        if self._open_edge_attempts.get(key, 0) >= 2:
            return
        task = self._open_edge_tasks.get(key)
        if task is not None and not task.done():
            return
        self._open_edge_attempts[key] = self._open_edge_attempts.get(key, 0) + 1
        self._open_edge_tasks[key] = asyncio.create_task(
            self._collect_open_edge(open_at),
            name="open-edge",
        )

    async def _collect_open_edge(self, open_at: datetime) -> None:
        """Several edge round-trips. One stalled sample must not set the gap."""
        key = open_at.isoformat()
        readings: list[tuple[float, float]] = []
        sources: list[str] = []
        st_url = self.settings.broker_server_time_url.strip()
        try:
            async with self._open_edge_sem:
                if self._stop_event.is_set() or key in self._open_edges:
                    return
                if not self._open_edge_due(open_at, now_tehran()):
                    return
                for _ in range(OPEN_EDGE_PROBES):
                    if self._stop_event.is_set():
                        break
                    if st_url:
                        status = await measure_broker_clock_offset(
                            self.settings.broker_base_url,
                            sample_second_edge=True,
                            server_time_url=st_url,
                        )
                    else:
                        status = await measure_broker_clock_offset(
                            self.settings.broker_base_url,
                            sample_second_edge=True,
                        )
                    if (
                        status.source in HIGH_PRECISION_CLOCK_SOURCES
                        and status.offset_ms is not None
                        and status.rtt_ms is not None
                        and status.rtt_ms > 0
                    ):
                        readings.append((float(status.offset_ms), float(status.rtt_ms)))
                        sources.append(status.source)
                kept = filter_edge_samples(readings)
                raw_samples = [
                    {"offset_ms": round(o, 2), "rtt_ms": round(r, 2)} for o, r in readings
                ]
                averaged = average_edge_samples(readings)
                if averaged is None or len(kept) < 2:
                    attempt = self._open_edge_attempts.get(key, 1)
                    logger.warning(
                        "Pre-open edge average unavailable for %s (%d samples, attempt %d)",
                        key,
                        len(readings),
                        attempt,
                    )
                    self.ledger.add_audit_log(
                        "open_edge_average_unavailable",
                        level="WARNING",
                        details={
                            "open_at": key,
                            "samples": raw_samples,
                            "probes_attempted": OPEN_EDGE_PROBES,
                            "probes_valid": len(readings),
                            "attempt": attempt,
                        },
                    )
                    return
                offset_ms, rtt_ms = averaged
                edge_source = (
                    "oms-server-time"
                    if sources and sources.count("oms-server-time") * 2 >= len(sources)
                    else "http-date-edge"
                )
                sampled_at = now_tehran()
                self._open_edges[key] = OpenEdgeAverage(
                    sampled_at=sampled_at,
                    offset_ms=offset_ms,
                    rtt_ms=rtt_ms,
                    source=edge_source,
                )
                self.ledger.add_audit_log(
                    "open_edge_average_ready",
                    level="INFO",
                    details={
                        "open_at": key,
                        "sampled_at": sampled_at.isoformat(),
                        "source": edge_source,
                        "offset_ms": round(offset_ms, 2),
                        "rtt_ms": round(rtt_ms, 2),
                        "one_way_ms": round(rtt_ms / 2.0, 2),
                        "probes_attempted": OPEN_EDGE_PROBES,
                        "probes_valid": len(readings),
                        "probes_kept": len(kept),
                        "probes_dropped": len(readings) - len(kept),
                        "samples": raw_samples,
                    },
                )
                logger.info(
                    "Pre-open edge average offset_ms=%s rtt_ms=%s for %s",
                    round(offset_ms, 2),
                    round(rtt_ms, 2),
                    key,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Pre-open edge average failed for %s", key, exc_info=True)

    def _clamp_offset_ms(self, offset_ms: float) -> float:
        max_comp = float(self.settings.max_broker_clock_compensation_ms)
        return round(max(-max_comp, min(max_comp, offset_ms)), 2)

    def _resolve_effective_target(
        self, target_dt: datetime, details: dict | None = None
    ) -> tuple[datetime, float]:
        """Shift a single click by the clamped pre-open average when compensation is on."""
        raw = self._open_edges.get(target_dt.isoformat())
        fresh = self._fresh_open_edge(target_dt)
        if details is not None:
            details.update(
                requested_ms=raw.offset_ms if raw else None,
                clamped_ms=0.0,
                applied_ms=0.0,
                advance_suppressed=False,
                source=raw.source if raw else None,
                checked_at=raw.sampled_at.isoformat() if raw else None,
                rtt_ms=raw.rtt_ms if raw else None,
                reason=(
                    "disabled"
                    if not self.settings.compensate_broker_clock_offset
                    else "missing_or_stale"
                ),
            )
        if not self.settings.compensate_broker_clock_offset or fresh is None:
            return target_dt, 0.0
        applied_ms = self._clamp_offset_ms(fresh.offset_ms)
        if details is not None:
            details.update(
                requested_ms=fresh.offset_ms,
                clamped_ms=applied_ms,
                applied_ms=applied_ms,
                advance_suppressed=False,
                reason="applied",
            )
        return target_dt - timedelta(milliseconds=applied_ms), applied_ms

    def _build_direct_http_client(self) -> httpx.AsyncClient:
        """Build a dedicated per-order keep-alive HTTP/1.1 client for direct_http dispatch."""
        proxy_cfg = self.settings.playwright_proxy_settings()
        proxy: httpx.Proxy | None = None
        if proxy_cfg:
            server = proxy_cfg["server"]
            username = proxy_cfg.get("username")
            if username:
                proxy = httpx.Proxy(
                    url=server,
                    auth=(username, proxy_cfg.get("password", "")),
                )
            else:
                proxy = httpx.Proxy(url=server)
        return httpx.AsyncClient(
            http2=False,
            proxy=proxy,
            follow_redirects=False,
            limits=httpx.Limits(
                max_keepalive_connections=4,
                max_connections=8,
                keepalive_expiry=30.0,
            ),
        )

    def _plan_open_clicks(
        self,
        open_at: datetime,
        *,
        retry_max_attempts: int = 1,
        user_id: int | None = None,
        fetch_template_ready: bool = False,
        direct_http_ready: bool = False,
        direct_http_fallback_reason: str | None = None,
    ) -> OpenClickPlan:
        """Plan the opening dispatch while respecting clock comp, lead, bias, and dispatch mode.

        A dashboard Probe is only a check and never places these clicks.
        """
        _ = retry_max_attempts
        center_at, applied_ms = self._resolve_effective_target(open_at)
        center_reason = "applied" if applied_ms else "host_clock"
        configured_mode = self.settings.open_click_mode

        effective_mode = configured_mode
        fallback_reason: str | None = None
        if configured_mode == "direct_http":
            if direct_http_ready and fetch_template_ready:
                effective_mode = "direct_http"
            elif fetch_template_ready:
                effective_mode = "in_page_fetch"
                fallback_reason = direct_http_fallback_reason or "direct_http_unavailable"
            else:
                effective_mode = "in_page"
                fallback_reason = "fetch_template_unavailable"
        elif configured_mode == "in_page_fetch" and not fetch_template_ready:
            effective_mode = "in_page"
            fallback_reason = "fetch_template_unavailable"

        edge = self._fresh_open_edge(open_at)
        lead_ms = 0.0
        lead_sample_at: str | None = None
        lead_fresh = False
        lead_estimator = "min"
        lead_one_way_ms = 0.0
        if effective_mode in ("direct_http", "in_page_fetch"):
            # Direct API modes bypass Angular's click handler, so never subtract click-to-send lead.
            is_direct_http = effective_mode == "direct_http"
            lead_estimator = "direct_http" if is_direct_http else "direct_fetch"
            if (
                self.settings.open_click_lead_include_one_way
                and edge is not None
                and edge.rtt_ms > 0
            ):
                lead_one_way_ms = round(
                    min(edge.rtt_ms / 2.0, OPEN_CLICK_ONE_WAY_LEAD_CAP_MS), 2
                )
                margin_ms = float(self.settings.open_click_lead_safety_margin_ms)
                lead_ms = round(max(0.0, lead_one_way_ms - margin_ms), 2)
                lead_sample_at = edge.sampled_at.isoformat()
                lead_fresh = lead_ms > 0
                if lead_ms > 0:
                    lead_reason = "direct_http_one_way" if is_direct_http else "fetch_one_way"
                else:
                    lead_reason = (
                        "direct_http_one_way_margin_zero"
                        if is_direct_http
                        else "fetch_one_way_margin_zero"
                    )
            else:
                lead_reason = "direct_http" if is_direct_http else "fetch_direct"
        elif not self.settings.open_click_lead_enabled:
            lead_reason = "disabled"
        elif effective_mode != "in_page":
            lead_reason = "mode_not_in_page"
        else:
            lead = self._fresh_open_click_lead(open_at, user_id) if user_id is not None else None
            if lead is not None:
                lead_estimator = lead.estimator
                lead_sample_at = lead.sampled_at.isoformat()
                lead_fresh = True
                lead_reason = "applied"
                if (
                    self.settings.open_click_lead_include_one_way
                    and edge is not None
                    and edge.rtt_ms > 0
                ):
                    lead_one_way_ms = round(
                        min(edge.rtt_ms / 2.0, OPEN_CLICK_ONE_WAY_LEAD_CAP_MS), 2
                    )
                    base_ms = (
                        lead.base_warm_ms
                        if lead.base_warm_ms is not None
                        else (lead.lead_ms + lead.safety_margin_ms)
                    )
                    lead_ms = round(
                        max(0.0, base_ms + lead_one_way_ms - lead.safety_margin_ms), 2
                    )
                else:
                    lead_ms = lead.lead_ms
            else:
                lead_reason = "missing_or_stale"

        bias_ms = int(self.settings.open_target_bias_ms)
        click_moment = (
            center_at - timedelta(milliseconds=lead_ms) + timedelta(milliseconds=bias_ms)
        )
        if edge is None:
            return OpenClickPlan(
                fresh=False,
                open_at=open_at,
                center_at=center_at,
                click_at=(click_moment,),
                rtt_ms=None,
                one_way_ms=None,
                sample_at=None,
                applied_offset_ms=applied_ms,
                center_reason=center_reason,
                host_error_exceeds_one_way=False,
                mode=effective_mode,
                fallback_reason=fallback_reason,
                lead_ms=lead_ms,
                lead_sample_at=lead_sample_at,
                lead_fresh=lead_fresh,
                lead_reason=lead_reason,
                lead_estimator=lead_estimator,
                lead_one_way_ms=lead_one_way_ms,
                target_bias_ms=bias_ms,
            )

        one_way_ms = edge.rtt_ms / 2.0
        host_error_exceeds_one_way = abs(edge.offset_ms) > one_way_ms
        sample_at = edge.sampled_at.isoformat()
        return OpenClickPlan(
            fresh=True,
            open_at=open_at,
            center_at=center_at,
            click_at=(click_moment,),
            rtt_ms=edge.rtt_ms,
            one_way_ms=one_way_ms,
            sample_at=sample_at,
            applied_offset_ms=applied_ms,
            center_reason=center_reason,
            host_error_exceeds_one_way=host_error_exceeds_one_way,
            mode=effective_mode,
            fallback_reason=fallback_reason,
            lead_ms=lead_ms,
            lead_sample_at=lead_sample_at,
            lead_fresh=lead_fresh,
            lead_reason=lead_reason,
            lead_estimator=lead_estimator,
            lead_one_way_ms=lead_one_way_ms,
            target_bias_ms=bias_ms,
        )

    async def _run_precheck_if_needed(self, order: OrderRecord) -> None:
        uid = order.user_id
        okey = order.order_key
        job_key: JobKey = (uid, okey)
        if job_key in self._checked_keys:
            return

        # Reuse recent valid session check within 3 minutes for the SAME user
        last_ok = self._last_session_ok_mono.get(uid, 0.0)
        if last_ok > 0.0 and (time.monotonic() - last_ok) < 180:
            self._checked_keys.add(job_key)
            return

        self._checked_keys.add(job_key)
        try:
            res = await self.check_session_now(uid)
            if res.authenticated:
                self.ledger.add_audit_log(
                    "precheck_session_ok",
                    user_id=uid,
                    order_key=okey,
                    details={"detail": res.detail},
                )
            else:
                self.ledger.add_audit_log(
                    "precheck_session_invalid",
                    user_id=uid,
                    level="WARNING",
                    order_key=okey,
                    details={"detail": res.detail},
                )
                await self._notify_user(
                    uid,
                    f"EasyTrader Session Invalid ({okey})",
                    f"Scheduled for {order.execute_at}. {res.detail}",
                    level="WARNING",
                )
        except Exception as exc:
            self.ledger.set_session_health(uid, "expired", f"Session check failed: {exc}")
            self.ledger.add_audit_log(
                "precheck_error",
                user_id=uid,
                level="ERROR",
                order_key=okey,
                details={"error": str(exc)},
            )
            await self._notify_user(
                uid,
                f"Session Precheck Failed ({okey})",
                str(exc),
                level="ERROR",
            )

    async def _precision_wait_until(self, target_dt: datetime) -> None:
        """Cooperatively wait; revalidate wall time after every monotonic sleep.

        asyncio timers are monotonic. Never infer that wall time reached the
        deadline just because a timer elapsed (NTP may have stepped backwards).
        No busy-spin: other scheduled jobs must be able to make progress too.
        """
        while not self._stop_event.is_set():
            remaining = (target_dt - now_tehran()).total_seconds()
            if remaining <= 0:
                return
            delay = min(0.5, remaining - 0.01) if remaining > 0.02 else min(0.001, remaining)
            await asyncio.sleep(delay)

    def _record_attempt_timings(
        self, user_id: int, order_key: str, timings: tuple[AttemptTiming, ...]
    ) -> None:
        """Best-effort diagnostics after finalization; never change the order's result."""
        for timing in timings:
            try:
                details = asdict(timing)
                details["timestamp_kind"] = timing.timestamp_kind
                poll_ms = timing.phase_ms.get("outcome_poll", 0.0)
                details["outcome_poll_overrun_ms"] = round(
                    max(0.0, poll_ms - timing.confirm_wait_ms), 3
                )
                self.ledger.add_audit_log(
                    "order_attempt_timing",
                    user_id=user_id,
                    order_key=order_key,
                    details=details,
                )
                if poll_ms > timing.confirm_wait_ms:
                    logger.warning(
                        "Outcome polling exceeded configured wait user_id=%s order_key=%s "
                        "attempt=%s actual_ms=%.3f configured_ms=%s",
                        user_id,
                        order_key,
                        timing.attempt,
                        poll_ms,
                        timing.confirm_wait_ms,
                    )
            except Exception:
                with contextlib.suppress(Exception):
                    logger.exception(
                        "Could not persist attempt diagnostics user_id=%s order_key=%s",
                        user_id,
                        order_key,
                    )

    @staticmethod
    def _ticket_signature(order: OrderRecord) -> tuple:
        """Fail closed if the claimed ticket differs from the one read back at prewarm."""
        return (
            order.symbol,
            order.side,
            order.quantity,
            order.price,
            order.max_total_value,
            order.execute_at,
            order.dry_run,
        )

    async def _execute_order_lifecycle(self, order: OrderRecord) -> None:
        """Prewarm at T-prewarm_seconds, hold page, and trigger right at execute_at."""
        uid = order.user_id
        okey = order.order_key
        job_key: JobKey = (uid, okey)
        state_path = self.settings.user_storage_state_path(uid)
        effective_dry_run = self.settings.force_dry_run or order.dry_run
        target_dt = order.execute_at_dt
        effective_target_dt, applied_offset_ms = self._resolve_effective_target(target_dt)

        try:
            # Guard: missed window?
            late_by = (now_tehran() - effective_target_dt).total_seconds()
            if late_by > self.settings.late_grace_seconds:
                self.ledger.finalize_execution(
                    uid,
                    okey,
                    status="FAILED",
                    scheduled_trigger_at=format_tehran(target_dt),
                    last_error=(
                        f"Missed scheduled window by {late_by:.2f}s "
                        f"(exceeds late_grace_seconds={self.settings.late_grace_seconds}s)"
                    ),
                )
                await self._notify_user(
                    uid,
                    f"Order Missed Window ({okey})",
                    f"Missed {order.execute_at} by {late_by:.2f}s; not submitted.",
                    level="ERROR",
                )
                return

            if self.ledger.is_kill_switch_active(uid):
                self.ledger.cancel_order(
                    uid, okey, reason="Aborted: kill switch active before prewarm"
                )
                return

            if not self.browser.has_storage_state(state_path):
                self.ledger.set_session_health(
                    uid, "missing", "storage_state.json not uploaded yet"
                )
                self.ledger.finalize_execution(
                    uid,
                    okey,
                    status="FAILED",
                    scheduled_trigger_at=format_tehran(target_dt),
                    last_error="EasyTrader storage_state.json missing for user",
                )
                await self._notify_user(
                    uid,
                    f"Order Failed ({okey})",
                    "EasyTrader storage_state.json missing; upload session state in Dashboard.",
                    level="ERROR",
                )
                return

            if not self.ledger.claim_for_prewarm(uid, okey):
                logger.info("Order (%s, %s) no longer claimable for prewarm; skipping.", uid, okey)
                return

            clock_check_started_at = now_tehran().isoformat()
            try:
                clock_health = await asyncio.to_thread(
                    check_clock_sync, self.settings.max_clock_drift_ms
                )
            except Exception:
                clock_health = ClockSyncStatus(
                    None, None, None, "unavailable", "Clock health inspection failed"
                )
            clock_blocked = clock_health.synchronized is not True or bool(clock_health.warning)
            clock_details = {
                **asdict(clock_health),
                "check_started_at": clock_check_started_at,
                "checked_at": now_tehran().isoformat(),
            }
            if clock_blocked and not effective_dry_run:
                self.ledger.finalize_execution(
                    uid,
                    okey,
                    status="FAILED",
                    scheduled_trigger_at=format_tehran(target_dt),
                    last_error=(
                        "clock_health_unverified: synchronized host clock "
                        "required for live scheduling"
                    ),
                )
                with contextlib.suppress(Exception):
                    self.ledger.add_audit_log(
                        "order_clock_blocked",
                        user_id=uid,
                        order_key=okey,
                        level="ERROR",
                        details={"reason": "clock_health_unverified", **clock_details},
                    )
                return

            async with (
                self.browser.page_lease(
                    storage_state_path=state_path, close_immediately=True
                ) as page,
                contextlib.AsyncExitStack() as direct_stack,
            ):
                try:
                    async with self._user_nav_lock(uid):
                        if self._stop_event.is_set():
                            return
                        if (
                            self.settings.open_click_mode in ("in_page_fetch", "direct_http")
                            and not effective_dry_run
                            and callable(getattr(self.adapter, "install_order_capture_hook", None))
                        ):
                            await self.adapter.install_order_capture_hook(page)
                        prewarm_res = await self.adapter.prewarm_order(page, order)
                        await self._maybe_persist_user_state(state_path)
                except Exception as exc:
                    self.ledger.finalize_execution(
                        uid,
                        okey,
                        status="FAILED",
                        scheduled_trigger_at=format_tehran(target_dt),
                        last_error=f"Prewarm failed: {exc}",
                    )
                    await self._notify_user(
                        uid,
                        f"Prewarm Failed ({okey})",
                        str(exc),
                        level="ERROR",
                    )
                    return

                if isinstance(prewarm_res, PrewarmResult):
                    prepared = prewarm_res
                    prewarm_shot = prewarm_res.screenshot_name
                else:
                    prepared = None
                    prewarm_shot = prewarm_res

                if not effective_dry_run and not (
                    prepared
                    and prepared.outcome_ready
                    and (prepared.submit_locator is not None or prepared.submit_selector)
                ):
                    self.ledger.finalize_execution(
                        uid,
                        okey,
                        status="FAILED",
                        scheduled_trigger_at=format_tehran(target_dt),
                        last_error=(
                            "submit_preparation_incomplete: live ticket not ready before deadline"
                        ),
                    )
                    return

                if (
                    not effective_dry_run
                    and self.settings.open_click_mode in ("in_page_fetch", "direct_http")
                    and callable(getattr(self.adapter, "capture_order_fetch_template", None))
                ):
                    cap = await self.adapter.capture_order_fetch_template(page, order, prepared)
                    if cap.escaped_network:
                        self.ledger.add_audit_log(
                            "order_fetch_template_escaped",
                            user_id=uid,
                            order_key=okey,
                            level="ERROR",
                            details={"reason": cap.reason},
                        )
                        self.ledger.finalize_execution(
                            uid,
                            okey,
                            status="UNKNOWN",
                            scheduled_trigger_at=format_tehran(target_dt),
                            last_error=(
                                "fetch_template_capture_network_escaped: "
                                "aborted live order to prevent duplicates"
                            ),
                        )
                        await self._notify_user(
                            uid,
                            f"Template Capture Escaped ({okey})",
                            "A pre-network template capture reached the network; "
                            "aborted live order and marked UNKNOWN. Check EasyTrader manually.",
                            level="ERROR",
                        )
                        return
                    if not cap.restored_ok:
                        self.ledger.add_audit_log(
                            "order_fetch_template_restore_failed",
                            user_id=uid,
                            order_key=okey,
                            level="ERROR",
                            details={"reason": cap.reason},
                        )
                        self.ledger.finalize_execution(
                            uid,
                            okey,
                            status="FAILED",
                            scheduled_trigger_at=format_tehran(target_dt),
                            last_error=(
                                "fetch_template_restore_failed: could not verify restored "
                                "ticket after template capture; live order aborted"
                            ),
                        )
                        await self._notify_user(
                            uid,
                            f"Ticket Restore Failed ({okey})",
                            "Could not verify restored ticket after template capture; "
                            "live order aborted.",
                            level="ERROR",
                        )
                        return
                    if cap.ok:
                        self.ledger.add_audit_log(
                            "order_fetch_template_ready",
                            user_id=uid,
                            order_key=okey,
                            level="INFO",
                            details=dict(cap.details),
                        )
                    else:
                        self.ledger.add_audit_log(
                            "order_fetch_template_unavailable",
                            user_id=uid,
                            order_key=okey,
                            level="WARNING",
                            details={"reason": cap.reason},
                        )

                effective_interval_ms = max(
                    order.retry_interval_ms, self.settings.min_symbol_order_interval_ms
                )
                has_captured_template = callable(
                    getattr(self.adapter, "has_order_fetch_template", None)
                ) and bool(self.adapter.has_order_fetch_template(page, order))
                lead_needed_for_mode = self.settings.open_click_mode in (
                    "in_page",
                    "in_page_fetch",
                ) or (
                    self.settings.open_click_mode == "direct_http" and not has_captured_template
                )
                if (
                    self.settings.open_click_lead_enabled
                    and not effective_dry_run
                    and lead_needed_for_mode
                    and prepared is not None
                    and prepared.outcome_ready
                    and callable(getattr(self.adapter, "measure_click_to_send", None))
                    and self._is_pre_open_lead_window(target_dt, now_tehran())
                ):
                    open_key = target_dt.isoformat()
                    pair_key = (open_key, uid)
                    cutoff_dt = self._pre_open_lead_cutoff(target_dt)
                    pre_lead_dispatch = self._resolve_effective_target(target_dt)[0] - timedelta(
                        milliseconds=OPEN_CLICK_ARM_LEAD_MS
                    )
                    assert cutoff_dt is not None
                    batch_deadline_dt = min(cutoff_dt, pre_lead_dispatch - timedelta(seconds=2))
                    batch_window_s = max(
                        10.0,
                        (self.settings.open_click_lead_probes + 1) * OPEN_CLICK_LEAD_INTERVAL_S
                        + 5.0,
                    )
                    sample_start_dt = batch_deadline_dt - timedelta(seconds=batch_window_s)
                    if (
                        pair_key not in self._open_click_leads
                        and pair_key not in self._open_click_lead_attempted
                        and now_tehran() < sample_start_dt
                    ):
                        await self._precision_wait_until(sample_start_dt)
                        if self._stop_event.is_set():
                            return

                    async with self._click_lead_lock(open_key, uid):
                        if (
                            pair_key not in self._open_click_leads
                            and pair_key not in self._open_click_lead_attempted
                        ):
                            self._open_click_lead_attempted.add(pair_key)
                            remain_s = (batch_deadline_dt - now_tehran()).total_seconds()
                            probe_price = derive_probe_price(order.price, order.side)

                            def _should_continue_probe() -> Awaitable[bool]:
                                async def _check() -> bool:
                                    if self._stop_event.is_set():
                                        return False
                                    cur_user = self.ledger.get_user_by_id(uid)
                                    if (
                                        cur_user is None
                                        or not cur_user.enabled
                                        or cur_user.kill_switch
                                    ):
                                        return False
                                    cur_order = self.ledger.get_order(uid, okey)
                                    return (
                                        cur_order is not None
                                        and cur_order.enabled
                                        and cur_order.status in ("PREWARMING", "PREWARMED")
                                        and self._ticket_signature(cur_order)
                                        == self._ticket_signature(order)
                                    )

                                return _check()

                            if not await _should_continue_probe():
                                self.ledger.add_audit_log(
                                    "click_to_send_unavailable",
                                    user_id=uid,
                                    order_key=okey,
                                    level="WARNING",
                                    details={
                                        "open_at": open_key,
                                        "reason": "aborted",
                                    },
                                )
                            elif remain_s < 2.0:
                                self.ledger.add_audit_log(
                                    "click_to_send_unavailable",
                                    user_id=uid,
                                    order_key=okey,
                                    level="WARNING",
                                    details={
                                        "open_at": open_key,
                                        "reason": "insufficient_time_before_guard",
                                    },
                                )
                            elif probe_price is None:
                                self.ledger.add_audit_log(
                                    "click_to_send_unavailable",
                                    user_id=uid,
                                    order_key=okey,
                                    level="WARNING",
                                    details={
                                        "open_at": open_key,
                                        "reason": "invalid_probe_price",
                                    },
                                )
                            else:

                                @asynccontextmanager
                                async def _acquire_probe_slot() -> AsyncIterator[None]:
                                    async with self._symbol_pacer.slot(
                                        uid,
                                        order.symbol,
                                        min_interval_ms=effective_interval_ms,
                                    ):
                                        yield

                                batch_deadline_mono = time.perf_counter() + remain_s
                                async with self._user_nav_lock(uid):
                                    measurement: ClickToSendMeasurement = (
                                        await self.adapter.measure_click_to_send(
                                            page,
                                            order,
                                            prepared,
                                            probe_price=probe_price,
                                            probe_count=self.settings.open_click_lead_probes,
                                            min_interval_s=OPEN_CLICK_LEAD_INTERVAL_S,
                                            batch_deadline_mono=batch_deadline_mono,
                                            should_continue=_should_continue_probe,
                                            acquire_submit_slot=_acquire_probe_slot,
                                        )
                                    )

                                if measurement.unexpected_accept:
                                    self.ledger.add_audit_log(
                                        "click_to_send_unexpected_accept",
                                        user_id=uid,
                                        order_key=okey,
                                        level="ERROR",
                                        details={
                                            "open_at": open_key,
                                            "probe_price": probe_price,
                                            "restored_ok": measurement.restored_ok,
                                        },
                                    )
                                    self.ledger.finalize_execution(
                                        uid,
                                        okey,
                                        status="FAILED",
                                        scheduled_trigger_at=format_tehran(target_dt),
                                        last_error=(
                                            "probe_unexpectedly_accepted: pre-open probe click "
                                            "was accepted; live order aborted"
                                        ),
                                    )
                                    await self._notify_user(
                                        uid,
                                        f"Pre-open Probe Accepted ({okey})",
                                        "A pre-open probe click returned accepted; "
                                        "aborted live order to prevent duplicates.",
                                        level="ERROR",
                                    )
                                    return

                                if not measurement.restored_ok:
                                    self.ledger.add_audit_log(
                                        "click_to_send_restore_failed",
                                        user_id=uid,
                                        order_key=okey,
                                        level="ERROR",
                                        details={
                                            "open_at": open_key,
                                            "probe_price": probe_price,
                                            "abort_reason": measurement.abort_reason,
                                        },
                                    )
                                    self.ledger.finalize_execution(
                                        uid,
                                        okey,
                                        status="FAILED",
                                        scheduled_trigger_at=format_tehran(target_dt),
                                        last_error=(
                                            "probe_restore_failed: could not verify restored "
                                            "ticket after pre-open sampling; live order aborted"
                                        ),
                                    )
                                    await self._notify_user(
                                        uid,
                                        f"Ticket Restore Failed ({okey})",
                                        "Could not verify restored ticket after pre-open "
                                        "lead sampling; live order aborted.",
                                        level="ERROR",
                                    )
                                    return

                                if measurement.refreshed_screenshot:
                                    prewarm_shot = measurement.refreshed_screenshot

                                if not measurement.touched_form:
                                    self.ledger.add_audit_log(
                                        "click_to_send_unavailable",
                                        user_id=uid,
                                        order_key=okey,
                                        level="WARNING",
                                        details={
                                            "open_at": open_key,
                                            "reason": measurement.abort_reason or "not_sampled",
                                        },
                                    )
                                else:
                                    estimate = compute_click_to_send_lead(
                                        list(measurement.warm_samples_ms),
                                        warmup_ms=measurement.warmup_ms,
                                        safety_margin_ms=float(
                                            self.settings.open_click_lead_safety_margin_ms
                                        ),
                                        max_ms=float(self.settings.open_click_lead_max_ms),
                                        estimator=self.settings.open_click_lead_estimator,
                                    )
                                    if estimate.lead_ms is not None:
                                        sampled_at = now_tehran()
                                        self._open_click_leads[pair_key] = OpenClickLead(
                                            sampled_at=sampled_at,
                                            lead_ms=estimate.lead_ms,
                                            min_warm_ms=estimate.min_warm_ms or 0.0,
                                            safety_margin_ms=estimate.safety_margin_ms,
                                            median_warm_ms=estimate.median_warm_ms,
                                            base_warm_ms=estimate.base_warm_ms,
                                            estimator=estimate.estimator,
                                        )
                                        self.ledger.add_audit_log(
                                            "click_to_send_ready",
                                            user_id=uid,
                                            order_key=okey,
                                            level="INFO",
                                            details={
                                                "open_at": open_key,
                                                "sampled_at": sampled_at.isoformat(),
                                                "probe_price": probe_price,
                                                "warmup_ms": estimate.warmup_ms,
                                                "warm_samples_ms": list(
                                                    estimate.warm_samples_ms
                                                ),
                                                "kept_ms": list(estimate.kept_ms),
                                                "dropped_ms": list(estimate.dropped_ms),
                                                "min_warm_ms": estimate.min_warm_ms,
                                                "median_warm_ms": estimate.median_warm_ms,
                                                "base_warm_ms": estimate.base_warm_ms,
                                                "estimator": estimate.estimator,
                                                "safety_margin_ms": estimate.safety_margin_ms,
                                                "lead_ms": estimate.lead_ms,
                                                "abort_reason": measurement.abort_reason,
                                            },
                                        )
                                    else:
                                        self.ledger.add_audit_log(
                                            "click_to_send_unavailable",
                                            user_id=uid,
                                            order_key=okey,
                                            level="WARNING",
                                            details={
                                                "open_at": open_key,
                                                "probe_price": probe_price,
                                                "warmup_ms": estimate.warmup_ms,
                                                "warm_samples_ms": list(
                                                    estimate.warm_samples_ms
                                                ),
                                                "kept_ms": list(estimate.kept_ms),
                                                "dropped_ms": list(estimate.dropped_ms),
                                                "min_warm_ms": estimate.min_warm_ms,
                                                "median_warm_ms": estimate.median_warm_ms,
                                                "base_warm_ms": estimate.base_warm_ms,
                                                "estimator": estimate.estimator,
                                                "safety_margin_ms": estimate.safety_margin_ms,
                                                "reason": estimate.reason,
                                                "abort_reason": measurement.abort_reason,
                                            },
                                        )

                self.ledger.mark_prewarmed(uid, okey, prewarm_shot)
                prewarm_details: dict[str, object] = {
                    "dry_run": effective_dry_run,
                    "screenshot": prewarm_shot,
                    "broker_offset_applied_ms": applied_offset_ms,
                    "clock_health": clock_details,
                }
                if prepared is not None and prepared.oms_server_time is not None:
                    prewarm_details["oms_server_time"] = dict(prepared.oms_server_time)
                self.ledger.add_audit_log(
                    "order_prewarmed",
                    user_id=uid,
                    order_key=okey,
                    details=prewarm_details,
                )
                await self._notify_user(
                    uid,
                    f"Order Pre-warmed ({okey})",
                    f"{order.side.upper()} {order.quantity:,} {order.symbol} @ {order.price:,} "
                    f"(dry_run={effective_dry_run}) ready for {order.execute_at}",
                )

                latest = order
                gate_completed_at: str | None = None
                effective_interval_ms = max(
                    latest.retry_interval_ms, self.settings.min_symbol_order_interval_ms
                )
                retries_logged = 0
                buffered_events: list[tuple[str, dict]] = []

                async def _on_pacing_delay(delay_ms: float) -> None:
                    if retries_logged == 0 and delay_ms >= 5.0:
                        buffered_events.append(
                            (
                                "same_symbol_pacing_delay",
                                {
                                    "symbol": latest.symbol,
                                    "delay_ms": delay_ms,
                                    "min_interval_ms": effective_interval_ms,
                                    "observed_at": now_tehran().isoformat(),
                                },
                            )
                        )

                @asynccontextmanager
                async def _acquire_live_slot() -> AsyncIterator[None]:
                    async with self._symbol_pacer.slot(
                        uid,
                        latest.symbol,
                        min_interval_ms=effective_interval_ms,
                        on_delay=_on_pacing_delay,
                    ):
                        yield

                async def _should_continue_retry() -> bool:
                    if self._stop_event.is_set():
                        return False
                    cur_user = self.ledger.get_user_by_id(uid)
                    if cur_user is None or not cur_user.enabled or cur_user.kill_switch:
                        return False
                    cur_order = self.ledger.get_order(uid, okey)
                    return (
                        cur_order is not None
                        and cur_order.enabled
                        and cur_order.status == "SUBMITTING"
                        and self._ticket_signature(cur_order) == self._ticket_signature(order)
                    )

                async def _on_retry_rejection(attempt_num: int, detail: str) -> None:
                    nonlocal retries_logged
                    retries_logged += 1
                    buffered_events.append(
                        (
                            "order_retry_attempt",
                            {
                                "attempt": attempt_num,
                                "detail": detail,
                                "observed_at": now_tehran().isoformat(),
                            },
                        )
                    )

                dispatch_at = effective_target_dt

                async def _first_dispatch_guard() -> bool:
                    nonlocal gate_completed_at
                    while not self._stop_event.is_set():
                        await self._precision_wait_until(dispatch_at)
                        if not await _should_continue_retry():
                            return False
                        # Policy checks may have yielded; revalidate the wall boundary last.
                        if now_tehran() >= dispatch_at:
                            gate_completed_at = now_tehran().isoformat()
                            return True
                    return False

                if not effective_dry_run and self.settings.broker_clock_sync_enabled:
                    edge_key = target_dt.isoformat()
                    edge_wait_deadline = target_dt - timedelta(
                        milliseconds=self.settings.max_broker_clock_compensation_ms + 1500
                    )
                    if edge_key not in self._open_edges:
                        self._schedule_open_edge(target_dt, now_tehran())
                    for _ in range(2):
                        if self._fresh_open_edge(target_dt) is not None:
                            break
                        edge_task = self._open_edge_tasks.get(edge_key)
                        if edge_task is None:
                            break
                        remain_s = (edge_wait_deadline - now_tehran()).total_seconds()
                        if remain_s <= 0:
                            break
                        if not edge_task.done():
                            with contextlib.suppress(TimeoutError, Exception):
                                await asyncio.wait_for(
                                    asyncio.shield(edge_task), timeout=remain_s
                                )
                        if self._fresh_open_edge(target_dt) is not None:
                            break
                        if (
                            edge_task.done()
                            and self._open_edge_due(target_dt, now_tehran())
                            and self._open_edge_attempts.get(edge_key, 0) < 2
                        ):
                            self._schedule_open_edge(target_dt, now_tehran())
                        else:
                            break

                st_url = resolve_broker_server_time_url(
                    self.settings.broker_base_url, self.settings.broker_server_time_url
                )
                fetch_ready = (
                    not effective_dry_run
                    and self.settings.open_click_mode in ("in_page_fetch", "direct_http")
                    and callable(getattr(self.adapter, "has_order_fetch_template", None))
                    and bool(self.adapter.has_order_fetch_template(page, order))
                )
                direct_http_client: httpx.AsyncClient | None = None
                direct_http_ready = False
                direct_http_fallback_reason: str | None = None
                if (
                    not effective_dry_run
                    and self.settings.open_click_mode == "direct_http"
                    and fetch_ready
                ):
                    direct_http_client = self._build_direct_http_client()
                    direct_stack.push_async_callback(direct_http_client.aclose)
                    direct_http_ready = True

                def _record_oms_probe_result(
                    oms_res: OmsClockProbeResult,
                    *,
                    open_key: str,
                    need_clock_sync: bool,
                    transport: str,
                ) -> None:
                    if (
                        need_clock_sync
                        and oms_res.ok
                        and oms_res.offset_ms is not None
                        and oms_res.rtt_ms is not None
                        and oms_res.rtt_ms > 0
                    ):
                        sampled_at = now_tehran()
                        self._open_edges[open_key] = OpenEdgeAverage(
                            sampled_at=sampled_at,
                            offset_ms=oms_res.offset_ms,
                            rtt_ms=oms_res.rtt_ms,
                            source="oms-server-time",
                        )
                        self.ledger.set_broker_clock_status(
                            BrokerClockStatus(
                                offset_ms=oms_res.offset_ms,
                                rtt_ms=oms_res.rtt_ms,
                                source="oms-server-time",
                                checked_at=sampled_at.isoformat(),
                                warning=None,
                            )
                        )
                        self.ledger.add_audit_log(
                            "open_oms_clock_ready",
                            user_id=uid,
                            order_key=okey,
                            level="INFO",
                            details={
                                "open_at": open_key,
                                "sampled_at": sampled_at.isoformat(),
                                "source": "oms-server-time",
                                "transport": transport,
                                "offset_ms": oms_res.offset_ms,
                                "rtt_ms": oms_res.rtt_ms,
                                "one_way_ms": round(oms_res.rtt_ms / 2.0, 2),
                                "auth_header_used": oms_res.auth_header_used,
                                "probes_attempted": oms_res.probes_attempted,
                                "probes_valid": oms_res.probes_valid,
                                "probes_kept": oms_res.probes_kept,
                                "probes_dropped": oms_res.probes_dropped,
                                "samples": list(oms_res.samples),
                            },
                        )
                    elif oms_res.ok:
                        self.ledger.add_audit_log(
                            "open_oms_keepalive_ok",
                            user_id=uid,
                            order_key=okey,
                            level="INFO",
                            details={
                                "open_at": open_key,
                                "transport": transport,
                                "offset_ms": oms_res.offset_ms,
                                "rtt_ms": oms_res.rtt_ms,
                                "auth_header_used": oms_res.auth_header_used,
                                "samples": list(oms_res.samples),
                            },
                        )
                    else:
                        self.ledger.add_audit_log(
                            "open_oms_clock_unavailable",
                            user_id=uid,
                            order_key=okey,
                            level="WARNING",
                            details={
                                "open_at": open_key,
                                "transport": transport,
                                "keepalive_only": not need_clock_sync,
                                "reason": oms_res.reason,
                                "auth_header_used": oms_res.auth_header_used,
                                "probes_attempted": oms_res.probes_attempted,
                                "probes_valid": oms_res.probes_valid,
                                "probes_kept": oms_res.probes_kept,
                                "probes_dropped": oms_res.probes_dropped,
                                "samples": list(oms_res.samples),
                            },
                        )

                can_direct_probe = (
                    direct_http_ready
                    and direct_http_client is not None
                    and callable(getattr(self.adapter, "probe_direct_http_oms_clock", None))
                )
                can_in_page_probe = callable(
                    getattr(self.adapter, "probe_in_page_oms_clock", None)
                ) and callable(getattr(page, "evaluate", None))
                if (
                    not effective_dry_run
                    and self.settings.broker_clock_sync_enabled
                    and st_url is not None
                    and (can_direct_probe or can_in_page_probe)
                ):
                    base_center = self._resolve_effective_target(target_dt)[0]
                    comp_buffer_s = (
                        self.settings.max_broker_clock_compensation_ms / 1000.0
                        if self.settings.compensate_broker_clock_offset
                        else 0.0
                    )
                    oms_lead_s = max(OPEN_OMS_PROBE_LEAD_S, comp_buffer_s + 2.5)
                    oms_probe_at = min(target_dt, base_center) - timedelta(seconds=oms_lead_s)
                    oms_deadline_dt = min(target_dt, base_center) - timedelta(
                        seconds=comp_buffer_s + 1.2
                    )
                    if now_tehran() < oms_probe_at:
                        await self._precision_wait_until(oms_probe_at)
                        if self._stop_event.is_set():
                            return
                    remain_s = (oms_deadline_dt - now_tehran()).total_seconds()
                    cur_user = self.ledger.get_user_by_id(uid)
                    if (
                        remain_s >= 0.8
                        and cur_user is not None
                        and cur_user.enabled
                        and not cur_user.kill_switch
                    ):
                        open_key = target_dt.isoformat()
                        oms_pair_key = (open_key, uid)
                        if can_direct_probe and direct_http_client is not None:
                            probe_headers: dict[str, str] = {}
                            if callable(getattr(self.adapter, "build_direct_http_headers", None)):
                                probe_headers = await self.adapter.build_direct_http_headers(
                                    page,
                                    st_url,
                                    user_agent=self.settings.playwright_user_agent,
                                )
                            async with self._oms_probe_lock(open_key, uid):
                                first_for_open = oms_pair_key not in self._open_oms_probed
                                if first_for_open:
                                    self._open_oms_probed.add(oms_pair_key)
                                existing_edge = self._fresh_open_edge(target_dt)
                                need_clock_sync = first_for_open and (
                                    existing_edge is None
                                    or existing_edge.source != "oms-server-time"
                                )
                                remain_s = (oms_deadline_dt - now_tehran()).total_seconds()
                                if remain_s >= 0.5:
                                    oms_res: OmsClockProbeResult = (
                                        await self.adapter.probe_direct_http_oms_clock(
                                            direct_http_client,
                                            st_url,
                                            headers=probe_headers,
                                            probe_count=(
                                                OPEN_OMS_PROBE_COUNT if need_clock_sync else 1
                                            ),
                                            warmup=need_clock_sync,
                                            interval_ms=OPEN_OMS_PROBE_INTERVAL_MS,
                                            timeout_s=min(2.5, max(0.3, remain_s - 0.1)),
                                        )
                                    )
                                    if oms_res.ok:
                                        _record_oms_probe_result(
                                            oms_res,
                                            open_key=open_key,
                                            need_clock_sync=need_clock_sync,
                                            transport="direct_http",
                                        )
                                    else:
                                        direct_http_ready = False
                                        direct_http_fallback_reason = "direct_http_warmup_failed"
                                        self.ledger.add_audit_log(
                                            "direct_http_warmup_unavailable",
                                            user_id=uid,
                                            order_key=okey,
                                            level="WARNING",
                                            details={
                                                "open_at": open_key,
                                                "keepalive_only": not need_clock_sync,
                                                "reason": oms_res.reason,
                                                "auth_header_used": oms_res.auth_header_used,
                                                "probes_attempted": oms_res.probes_attempted,
                                                "probes_valid": oms_res.probes_valid,
                                                "probes_kept": oms_res.probes_kept,
                                                "probes_dropped": oms_res.probes_dropped,
                                                "samples": list(oms_res.samples),
                                            },
                                        )
                                        with contextlib.suppress(Exception):
                                            await direct_http_client.aclose()
                                        direct_http_client = None
                                        remain_s = (oms_deadline_dt - now_tehran()).total_seconds()
                                        if remain_s >= 0.5 and can_in_page_probe:
                                            async with self._user_nav_lock(uid):
                                                fallback_res: OmsClockProbeResult = (
                                                    await self.adapter.probe_in_page_oms_clock(
                                                        page,
                                                        st_url,
                                                        probe_count=(
                                                            OPEN_OMS_PROBE_COUNT
                                                            if need_clock_sync
                                                            else 1
                                                        ),
                                                        warmup=need_clock_sync,
                                                        interval_ms=OPEN_OMS_PROBE_INTERVAL_MS,
                                                        timeout_s=min(
                                                            2.5, max(0.3, remain_s - 0.1)
                                                        ),
                                                    )
                                                )
                                            _record_oms_probe_result(
                                                fallback_res,
                                                open_key=open_key,
                                                need_clock_sync=need_clock_sync,
                                                transport="in_page",
                                            )
                        elif can_in_page_probe:
                            async with self._oms_probe_lock(open_key, uid):
                                if oms_pair_key not in self._open_oms_probed:
                                    self._open_oms_probed.add(oms_pair_key)
                                    existing_edge = self._fresh_open_edge(target_dt)
                                    need_clock_sync = (
                                        existing_edge is None
                                        or existing_edge.source != "oms-server-time"
                                    )
                                    remain_s = (oms_deadline_dt - now_tehran()).total_seconds()
                                    if remain_s >= 0.5:
                                        async with self._user_nav_lock(uid):
                                            oms_res = await self.adapter.probe_in_page_oms_clock(
                                                page,
                                                st_url,
                                                probe_count=(
                                                    OPEN_OMS_PROBE_COUNT if need_clock_sync else 1
                                                ),
                                                warmup=need_clock_sync,
                                                interval_ms=OPEN_OMS_PROBE_INTERVAL_MS,
                                                timeout_s=min(2.5, max(0.3, remain_s - 0.1)),
                                            )
                                        _record_oms_probe_result(
                                            oms_res,
                                            open_key=open_key,
                                            need_clock_sync=need_clock_sync,
                                            transport="in_page",
                                        )

                compensation_details: dict = {}
                effective_target_dt, applied_offset_ms = self._resolve_effective_target(
                    target_dt, compensation_details
                )
                click_plan = self._plan_open_clicks(
                    target_dt,
                    retry_max_attempts=order.retry_max_attempts,
                    user_id=uid,
                    fetch_template_ready=fetch_ready,
                    direct_http_ready=(direct_http_ready and direct_http_client is not None),
                    direct_http_fallback_reason=direct_http_fallback_reason,
                )
                arm_in_page = (not effective_dry_run) and click_plan.mode in (
                    "in_page",
                    "in_page_fetch",
                    "direct_http",
                )
                # Claim and the gate run before the click so they do not delay
                # in-page or direct_http dispatch.
                dispatch_at = (
                    click_plan.click_at[0] - timedelta(milliseconds=OPEN_CLICK_ARM_LEAD_MS)
                    if arm_in_page
                    else (effective_target_dt if effective_dry_run else click_plan.click_at[0])
                )

                def _apply_plan_warnings(plan: OpenClickPlan) -> None:
                    compensation_details.pop("warning", None)
                    warnings: list[str] = []
                    if (
                        not effective_dry_run
                        and plan.center_reason == "host_clock"
                        and plan.host_error_exceeds_one_way
                    ):
                        host_warn = (
                            "host offset exceeds one-way; this single click "
                            "stays on the host clock"
                        )
                        warnings.append(host_warn)
                        logger.warning(
                            "Host offset exceeds one-way for %s; compensation is off "
                            "so the single click stays on the host clock",
                            okey,
                        )
                    if (
                        not effective_dry_run
                        and plan.lead_fresh
                        and plan.lead_ms > 0
                        and order.retry_max_attempts < 2
                    ):
                        warnings.append("open_click_lead_with_single_attempt")
                        logger.warning(
                            "Click-to-send lead %.2f ms applied for %s with "
                            "retry_max_attempts=%s; early 8701 rejection cannot retry",
                            plan.lead_ms,
                            okey,
                            order.retry_max_attempts,
                        )
                    if (
                        not effective_dry_run
                        and plan.target_bias_ms < 0
                        and order.retry_max_attempts < 2
                    ):
                        warnings.append("open_target_bias_with_single_attempt")
                        logger.warning(
                            "Negative open_target_bias_ms=%d ms applied for %s with "
                            "retry_max_attempts=%s; early 8701 rejection cannot retry",
                            plan.target_bias_ms,
                            okey,
                            order.retry_max_attempts,
                        )
                    if warnings:
                        compensation_details["warning"] = ": ".join(warnings)

                _apply_plan_warnings(click_plan)
                await self._precision_wait_until(dispatch_at)
                if self._stop_event.is_set():
                    return

                # Durable safety check/claim must remain at or after the not-before deadline.
                claim_started_at = now_tehran()
                claim_started_mono = time.perf_counter()
                claimed, latest, abort_code = self.ledger.try_claim_at_trigger(uid, okey)
                claim_completed_at = now_tehran()
                claim_duration_ms = round((time.perf_counter() - claim_started_mono) * 1000, 3)
                if not claimed or latest is None:
                    if abort_code == "kill_switch":
                        await self._notify_user(
                            uid,
                            f"Order Aborted by Kill Switch ({okey})",
                            "Kill switch was active at execution timestamp.",
                            level="WARNING",
                        )
                    elif abort_code == "not_claimable":
                        logger.warning(
                            "Failed to atomically claim (%s, %s) for submission", uid, okey
                        )
                    return
                if self._ticket_signature(latest) != self._ticket_signature(order):
                    self.ledger.finalize_execution(
                        uid,
                        okey,
                        status="FAILED",
                        scheduled_trigger_at=format_tehran(target_dt),
                        last_error=(
                            "prewarmed_order_changed: ticket must be prepared again; not submitted"
                        ),
                    )
                    return
                effective_dry_run = (
                    effective_dry_run or self.settings.force_dry_run or latest.dry_run
                )
                effective_interval_ms = max(
                    latest.retry_interval_ms, self.settings.min_symbol_order_interval_ms
                )

                trigger_dt = now_tehran()
                t0 = time.perf_counter()
                drift_ms = round((trigger_dt - effective_target_dt).total_seconds() * 1000.0, 2)

                exec_kwargs: dict[str, object] = {
                    "effective_dry_run": effective_dry_run,
                    "prepared": prepared,
                    "retry_max_attempts": latest.retry_max_attempts,
                    "retry_window_ms": latest.retry_window_ms,
                    "retry_interval_ms": effective_interval_ms,
                    "acquire_submit_slot": _acquire_live_slot,
                    "should_continue": _should_continue_retry,
                    "on_retry_rejection": _on_retry_rejection,
                    "first_dispatch_guard": _first_dispatch_guard,
                    "initial_click_at": (
                        click_plan.click_at[0]
                        if (not effective_dry_run and arm_in_page)
                        else None
                    ),
                }
                if not effective_dry_run and click_plan.mode == "in_page_fetch":
                    exec_kwargs["use_direct_fetch"] = True
                elif (
                    not effective_dry_run
                    and click_plan.mode == "direct_http"
                    and direct_http_client is not None
                ):
                    exec_kwargs["direct_http_client"] = direct_http_client
                    exec_kwargs["direct_http_user_agent"] = self.settings.playwright_user_agent
                outcome = await self.adapter.execute_prepared_order(
                    page,
                    latest,
                    **exec_kwargs,
                )
                completed_dt = now_tehran()
                duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)

                is_ok = outcome.status in ("SUBMITTED", "DRY_RUN_DONE")
                self.ledger.finalize_execution(
                    uid,
                    okey,
                    status=outcome.status,
                    scheduled_trigger_at=format_tehran(target_dt),
                    actual_trigger_at=format_tehran(trigger_dt),
                    completed_at=format_tehran(completed_dt),
                    trigger_drift_ms=drift_ms,
                    exec_duration_ms=duration_ms,
                    last_error=None if is_ok else outcome.detail,
                    result_screenshot=outcome.screenshot_name,
                    submit_attempts=outcome.attempts,
                )
                self._record_attempt_timings(uid, okey, outcome.attempt_timings)
                for event, details in buffered_events:
                    with contextlib.suppress(Exception):
                        self.ledger.add_audit_log(
                            event, user_id=uid, order_key=okey, level="WARNING", details=details
                        )
                with contextlib.suppress(Exception):
                    first_call = next(
                        (call for timing in outcome.attempt_timings for call in timing.click_calls),
                        None,
                    )
                    summary_open_fresh = False if effective_dry_run else click_plan.fresh
                    summary_open_mode = "single" if effective_dry_run else click_plan.mode
                    summary_fallback_reason = (
                        None if effective_dry_run else click_plan.fallback_reason
                    )
                    summary_open_at = (
                        [effective_target_dt.isoformat()]
                        if effective_dry_run
                        else [moment.isoformat() for moment in click_plan.click_at]
                    )
                    summary_center_reason = (
                        ("applied" if applied_offset_ms else "host_clock")
                        if effective_dry_run
                        else click_plan.center_reason
                    )
                    planned_click_dt = (
                        click_plan.click_at[0]
                        if (not effective_dry_run and arm_in_page)
                        else None
                    )
                    planned_click_drift_ms = (
                        round(
                            (
                                datetime.fromisoformat(first_call.started_at) - planned_click_dt
                            ).total_seconds()
                            * 1000.0,
                            3,
                        )
                        if first_call is not None and planned_click_dt is not None
                        else None
                    )
                    first_order_post = next(
                        (
                            ev
                            for ev in outcome.http_responses
                            if str(ev.get("method", "")).upper() == "POST"
                            and ORDER_API_PATH_RE.search(str(ev.get("path", "")))
                        ),
                        None,
                    )
                    raw_post_sent_offset = (
                        first_order_post.get("sent_offset_ms")
                        if first_order_post is not None
                        else None
                    )
                    observed_click_to_send_ms = (
                        round(
                            float(raw_post_sent_offset) - float(first_call.started_offset_ms),
                            3,
                        )
                        if first_call is not None
                        and isinstance(raw_post_sent_offset, (int, float))
                        and not isinstance(raw_post_sent_offset, bool)
                        else None
                    )
                    self.ledger.add_audit_log(
                        "order_execution_summary",
                        user_id=uid,
                        order_key=okey,
                        level="INFO",
                        details={
                            "status": outcome.status,
                            "symbol": latest.symbol,
                            "side": latest.side,
                            "quantity": latest.quantity,
                            "price": latest.price,
                            "dry_run": effective_dry_run,
                            "retry_max_attempts": latest.retry_max_attempts,
                            "retry_window_ms": latest.retry_window_ms,
                            "retry_interval_ms": effective_interval_ms,
                            "submit_attempts": outcome.attempts,
                            "trigger_drift_ms": drift_ms,
                            "exec_duration_ms": duration_ms,
                            "result_screenshot": outcome.screenshot_name,
                            "detail": outcome.detail,
                            "scheduled_at": target_dt.isoformat(),
                            "effective_target_at": effective_target_dt.isoformat(),
                            "claimed_at": claim_completed_at.isoformat(),
                            "claim_started_at": claim_started_at.isoformat(),
                            "claim_completed_at": claim_completed_at.isoformat(),
                            "claim_duration_ms": claim_duration_ms,
                            "final_gate_completed_at": gate_completed_at,
                            "clock_health": clock_details,
                            "clock_compensation": compensation_details,
                            "open_click_fresh": summary_open_fresh,
                            "open_click_mode": summary_open_mode,
                            "open_click_configured_mode": self.settings.open_click_mode,
                            "open_click_fallback_reason": summary_fallback_reason,
                            "open_click_at": summary_open_at,
                            "open_click_rtt_ms": click_plan.rtt_ms,
                            "open_click_one_way_ms": click_plan.one_way_ms,
                            "open_click_sample_at": click_plan.sample_at,
                            "open_click_center_reason": summary_center_reason,
                            "open_click_host_error_exceeds_one_way": (
                                click_plan.host_error_exceeds_one_way
                            ),
                            "open_click_lead_ms": (
                                0.0 if effective_dry_run else click_plan.lead_ms
                            ),
                            "open_click_lead_sample_at": (
                                None if effective_dry_run else click_plan.lead_sample_at
                            ),
                            "open_click_lead_fresh": (
                                False if effective_dry_run else click_plan.lead_fresh
                            ),
                            "open_click_lead_reason": (
                                "dry_run" if effective_dry_run else click_plan.lead_reason
                            ),
                            "open_click_lead_estimator": (
                                "min" if effective_dry_run else click_plan.lead_estimator
                            ),
                            "open_click_lead_one_way_ms": (
                                0.0 if effective_dry_run else click_plan.lead_one_way_ms
                            ),
                            "open_target_bias_ms": (
                                0 if effective_dry_run else click_plan.target_bias_ms
                            ),
                            "planned_click_at": (
                                planned_click_dt.isoformat()
                                if planned_click_dt is not None
                                else None
                            ),
                            "planned_click_drift_ms": planned_click_drift_ms,
                            "observed_order_post_sent_at": (
                                first_order_post.get("sent_at")
                                if first_order_post is not None
                                else None
                            ),
                            "observed_click_to_send_ms": observed_click_to_send_ms,
                            "scheduled_not_before_at": target_dt.isoformat(),
                            "first_browser_event_ms": next(
                                (
                                    t.browser_click_ms
                                    for t in outcome.attempt_timings
                                    if t.browser_click_ms is not None
                                ),
                                None,
                            ),
                            "browser_timestamp_kind": "performance.now_relative_to_page",
                            "click_started_at": first_call.started_at if first_call else None,
                            "click_starts_at": [
                                call.started_at
                                for t in outcome.attempt_timings
                                for call in t.click_calls
                            ],
                            "click_gaps_ms": [
                                call.gap_ms
                                for t in outcome.attempt_timings
                                for call in t.click_calls
                                if call.gap_ms is not None
                            ],
                            "click_start_drift_ms": round(
                                (
                                    datetime.fromisoformat(first_call.started_at) - target_dt
                                ).total_seconds()
                                * 1000,
                                3,
                            )
                            if first_call
                            else None,
                            "click_invocations": sum(
                                len(t.click_calls) for t in outcome.attempt_timings
                            ),
                            "http_responses": list(outcome.http_responses),
                            "reason": outcome.attempt_timings[-1].reason
                            if outcome.attempt_timings
                            else "dry_run_or_no_diagnostics",
                            "timestamp_kind": (
                                "direct_http_request"
                                if summary_open_mode == "direct_http"
                                else "playwright_call_not_network_send"
                            ),
                        },
                    )
                level = "INFO" if outcome.status in ("SUBMITTED", "DRY_RUN_DONE") else "ERROR"
                await self._notify_user(
                    uid,
                    f"Order {outcome.status} ({okey})",
                    (
                        f"{outcome.detail} | attempts={outcome.attempts} | "
                        f"drift={drift_ms:+.2f}ms | duration={duration_ms:.1f}ms"
                    ),
                    level=level,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Unhandled error during order lifecycle (%s, %s)", uid, okey)
            self.ledger.finalize_execution(
                uid,
                okey,
                status="FAILED",
                scheduled_trigger_at=format_tehran(target_dt),
                last_error=str(exc),
            )
        finally:
            self._active_jobs.pop(job_key, None)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                orders = self.ledger.list_pending_enabled_orders()
                now = now_tehran()
                self._prune_open_edges(now)
                next_wake_seconds: float | None = 30.0
                kill_by_user: dict[int, bool] = {}

                for order in orders:
                    uid = order.user_id
                    okey = order.order_key
                    job_key: JobKey = (uid, okey)
                    if job_key in self._active_jobs:
                        continue

                    target = order.execute_at_dt
                    effective_target = self._resolve_effective_target(target)[0]
                    prewarm_at = effective_target - timedelta(seconds=self.settings.prewarm_seconds)
                    precheck_at = effective_target - timedelta(
                        seconds=self.settings.precheck_seconds
                    )
                    late_cutoff = effective_target + timedelta(
                        seconds=self.settings.late_grace_seconds
                    )

                    if now > late_cutoff:
                        late_by = (now - effective_target).total_seconds()
                        self.ledger.finalize_execution(
                            uid,
                            okey,
                            status="FAILED",
                            scheduled_trigger_at=format_tehran(target),
                            last_error=f"Expired before execution (late by {late_by:.2f}s)",
                        )
                        continue

                    if uid not in kill_by_user:
                        kill_by_user[uid] = self.ledger.is_kill_switch_active(uid)
                    if kill_by_user[uid]:
                        continue

                    self._schedule_open_edge(target, now)

                    prewarm_yield_at = prewarm_at - timedelta(seconds=10)
                    if now >= prewarm_yield_at and self._on_prewarm_starting is not None:
                        with contextlib.suppress(Exception):
                            await self._on_prewarm_starting()

                    if now >= prewarm_at:
                        task = asyncio.create_task(
                            self._execute_order_lifecycle(order),
                            name=f"order-u{uid}-{okey}",
                        )
                        self._active_jobs[job_key] = task
                        continue

                    if now >= precheck_at and job_key not in self._checked_keys:
                        await self._run_precheck_if_needed(order)

                    # Compute next earliest milestone. The edge batch is between
                    # precheck and prewarm; waking only at prewarm could skip it.
                    milestones = [prewarm_at]
                    if now < precheck_at and job_key not in self._checked_keys:
                        milestones.append(precheck_at)
                    edge_at = target - timedelta(seconds=OPEN_EDGE_LEAD_S)
                    edge_key = target.isoformat()
                    if (
                        self.settings.broker_clock_sync_enabled
                        and edge_key not in self._open_edges
                        and self._open_edge_attempts.get(edge_key, 0) < 2
                        and now < edge_at
                    ):
                        milestones.append(edge_at)
                    if now < prewarm_yield_at:
                        milestones.append(prewarm_yield_at)
                    milestone = min(milestones)
                    wait_s = max(0.05, (milestone - now).total_seconds())
                    if next_wake_seconds is None or wait_s < next_wake_seconds:
                        next_wake_seconds = wait_s

                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake_event.wait(), timeout=next_wake_seconds)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Error in scheduler loop; retrying in 2s")
                await asyncio.sleep(2.0)
