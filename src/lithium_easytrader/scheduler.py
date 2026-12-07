"""Single-process precision asyncio multi-stage multi-tenant order scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .adapter import EasyTraderAdapter, PrewarmResult, SessionCheckResult
from .browser import BrowserManager
from .config import Settings
from .ledger import Ledger, OrderRecord
from .notifier import Notifier
from .timeutil import (
    BrokerClockStatus,
    format_tehran,
    measure_broker_clock_offset,
    normalize_symbol_key,
    now_tehran,
)

logger = logging.getLogger(__name__)

JobKey = tuple[int, str]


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
            yield
            self._last_submit_mono[key] = time.perf_counter()


class OrderScheduler:
    """Runs multi-stage (T-10m session check, T-60s prewarm, T precision click) across users."""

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

    def _user_nav_lock(self, user_id: int) -> asyncio.Lock:
        return self._user_nav_locks.setdefault(user_id, asyncio.Lock())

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
            effective_target, _ = self._resolve_effective_target(target)
            prewarm_at = effective_target - timedelta(
                seconds=self.settings.prewarm_seconds + lead_seconds
            )
            late_cutoff = effective_target + timedelta(
                seconds=self.settings.late_grace_seconds
            )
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

    def notify_changed(
        self, *, user_id: int | None = None, order_key: str | None = None
    ) -> None:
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
            self.browser.page_lease(
                storage_state_path=state_path, close_immediately=True
            ) as page,
        ):
            result = await self.adapter.check_session(page)
            if result.authenticated:
                await self._maybe_persist_user_state(state_path)

        self.ledger.set_session_health(user.id, result.status, result.detail)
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

    async def probe_broker_clock(self, *, precise: bool = False) -> BrokerClockStatus:
        """Measure local vs d.easytrader.ir HTTP Date offset and store in ledger."""
        status = await measure_broker_clock_offset(
            self.settings.broker_base_url,
            sample_second_edge=precise,
        )
        self.ledger.set_broker_clock_status(status)
        if status.offset_ms is not None:
            self._last_broker_clock_mono = time.monotonic()
        return status

    def _resolve_effective_target(self, target_dt: datetime) -> tuple[datetime, float]:
        """Apply clamped broker clock compensation if enabled and fresh."""
        if not self.settings.compensate_broker_clock_offset:
            return target_dt, 0.0
        broker_clock = self.ledger.get_broker_clock_status()
        if broker_clock.offset_ms is None or not broker_clock.checked_at:
            return target_dt, 0.0
        try:
            checked_dt = datetime.fromisoformat(broker_clock.checked_at)
            if checked_dt.tzinfo is None:
                checked_dt = checked_dt.replace(tzinfo=target_dt.tzinfo)
            age_s = (now_tehran() - checked_dt).total_seconds()
            if age_s > 1800 or age_s < -60:
                return target_dt, 0.0
        except Exception:
            return target_dt, 0.0

        max_comp = float(self.settings.max_broker_clock_compensation_ms)
        clamped_ms = max(-max_comp, min(max_comp, float(broker_clock.offset_ms)))
        effective_dt = target_dt - timedelta(milliseconds=clamped_ms)
        return effective_dt, round(clamped_ms, 2)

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
        """Sleep coarsely via asyncio, then finish with high-precision monotonic timing."""
        while not self._stop_event.is_set():
            remaining = (target_dt - now_tehran()).total_seconds()
            if remaining <= 0:
                return
            if remaining > 0.08:
                await asyncio.sleep(remaining - 0.05)
            elif remaining > 0.008:
                await asyncio.sleep(0.002)
            else:
                # Tiny sub-8ms busy-yield only right at the final millisecond edge
                end_mono = time.perf_counter() + remaining
                while time.perf_counter() < end_mono and not self._stop_event.is_set():
                    pass
                return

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
                logger.info(
                    "Order (%s, %s) no longer claimable for prewarm; skipping.", uid, okey
                )
                return

            async with self.browser.page_lease(
                storage_state_path=state_path, close_immediately=True
            ) as page:
                try:
                    async with self._user_nav_lock(uid):
                        if self._stop_event.is_set():
                            return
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

                self.ledger.mark_prewarmed(uid, okey, prewarm_shot)
                self.ledger.add_audit_log(
                    "order_prewarmed",
                    user_id=uid,
                    order_key=okey,
                    details={
                        "dry_run": effective_dry_run,
                        "screenshot": prewarm_shot,
                        "broker_offset_applied_ms": applied_offset_ms,
                    },
                )
                await self._notify_user(
                    uid,
                    f"Order Pre-warmed ({okey})",
                    f"{order.side.upper()} {order.quantity:,} {order.symbol} @ {order.price:,} "
                    f"(dry_run={effective_dry_run}) ready for {order.execute_at}",
                )

                # Re-evaluate effective target in case precheck refreshed broker offset
                effective_target_dt, applied_offset_ms = self._resolve_effective_target(target_dt)

                # Wait until exact effective T
                await self._precision_wait_until(effective_target_dt)
                if self._stop_event.is_set():
                    return

                # Single-transaction safety check & atomic claim right at T
                claimed, latest, abort_code = self.ledger.try_claim_at_trigger(uid, okey)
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

                effective_interval_ms = max(
                    latest.retry_interval_ms, self.settings.min_symbol_order_interval_ms
                )
                retries_logged = 0

                async def _on_pacing_delay(delay_ms: float) -> None:
                    if retries_logged == 0 and delay_ms >= 5.0:
                        self.ledger.add_audit_log(
                            "same_symbol_pacing_delay",
                            user_id=uid,
                            level="WARNING",
                            order_key=okey,
                            details={
                                "symbol": latest.symbol,
                                "delay_ms": delay_ms,
                                "min_interval_ms": effective_interval_ms,
                            },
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
                    if self.ledger.is_kill_switch_active(uid):
                        return False
                    cur_user = self.ledger.get_user_by_id(uid)
                    if cur_user is None or not cur_user.enabled:
                        return False
                    cur_order = self.ledger.get_order(uid, okey)
                    return cur_order is not None and cur_order.enabled

                async def _on_retry_rejection(attempt_num: int, detail: str) -> None:
                    nonlocal retries_logged
                    retries_logged += 1
                    self.ledger.add_audit_log(
                        "order_retry_attempt",
                        user_id=uid,
                        level="WARNING",
                        order_key=okey,
                        details={"attempt": attempt_num, "detail": detail},
                    )

                trigger_dt = now_tehran()
                t0 = time.perf_counter()
                drift_ms = round(
                    (trigger_dt - effective_target_dt).total_seconds() * 1000.0, 2
                )

                outcome = await self.adapter.execute_prepared_order(
                    page,
                    latest,
                    effective_dry_run=effective_dry_run,
                    prepared=prepared,
                    retry_max_attempts=latest.retry_max_attempts,
                    retry_window_ms=latest.retry_window_ms,
                    retry_interval_ms=effective_interval_ms,
                    acquire_submit_slot=_acquire_live_slot,
                    should_continue=_should_continue_retry,
                    on_retry_rejection=_on_retry_rejection,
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
                next_wake_seconds: float | None = 30.0
                kill_by_user: dict[int, bool] = {}

                for order in orders:
                    uid = order.user_id
                    okey = order.order_key
                    job_key: JobKey = (uid, okey)
                    if job_key in self._active_jobs:
                        continue

                    target = order.execute_at_dt
                    effective_target, _ = self._resolve_effective_target(target)
                    prewarm_at = effective_target - timedelta(
                        seconds=self.settings.prewarm_seconds
                    )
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

                    # Compute next earliest milestone
                    if now < precheck_at and job_key not in self._checked_keys:
                        milestone = precheck_at
                    elif now < prewarm_yield_at:
                        milestone = prewarm_yield_at
                    else:
                        milestone = prewarm_at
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
