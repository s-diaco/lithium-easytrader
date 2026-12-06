"""Single-process precision asyncio multi-stage order scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timedelta

from .adapter import EasyTraderAdapter, SessionCheckResult
from .browser import BrowserManager
from .config import Settings
from .ledger import Ledger, OrderRecord
from .notifier import Notifier
from .timeutil import format_tehran, now_tehran

logger = logging.getLogger(__name__)


class OrderScheduler:
    """Runs multi-stage (T-10m session check, T-60s prewarm, T precision click) in one loop."""

    def __init__(
        self,
        settings: Settings,
        ledger: Ledger,
        browser: BrowserManager,
        adapter: EasyTraderAdapter,
        notifier: Notifier,
    ) -> None:
        self.settings = settings
        self.ledger = ledger
        self.browser = browser
        self.adapter = adapter
        self.notifier = notifier

        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._checked_keys: set[str] = set()
        self._last_session_ok_mono: float = 0.0
        self._active_jobs: dict[str, asyncio.Task[None]] = {}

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

    def notify_changed(self) -> None:
        """Wake scheduler immediately when orders or kill switch change."""
        self._wake_event.set()

    async def check_session_now(self) -> SessionCheckResult:
        """Run an immediate on-demand session check and update ledger health."""
        if not self.browser.has_storage_state():
            self.ledger.set_session_health("missing", "storage_state.json not uploaded yet")
            return SessionCheckResult(
                authenticated=False,
                status="unknown",
                detail="storage_state.json not found; login locally and upload it",
                url=self.settings.broker_base_url,
            )

        async with self.browser.page_lease(close_immediately=True) as page:
            result = await self.adapter.check_session(page)

        self.ledger.set_session_health(result.status, result.detail)
        if result.authenticated:
            self._last_session_ok_mono = time.monotonic()
        return result

    async def _run_precheck_if_needed(self, order: OrderRecord) -> None:
        if order.order_key in self._checked_keys:
            return
        # Reuse recent valid session check within 3 minutes to avoid redundant browser launches
        if (time.monotonic() - self._last_session_ok_mono) < 180:
            self._checked_keys.add(order.order_key)
            return

        self._checked_keys.add(order.order_key)
        try:
            res = await self.check_session_now()
            if res.authenticated:
                self.ledger.add_audit_log(
                    "precheck_session_ok",
                    order_key=order.order_key,
                    details={"detail": res.detail},
                )
            else:
                self.ledger.add_audit_log(
                    "precheck_session_invalid",
                    level="WARNING",
                    order_key=order.order_key,
                    details={"detail": res.detail},
                )
                await self.notifier.notify(
                    f"EasyTrader Session Invalid ({order.order_key})",
                    f"Scheduled for {order.execute_at}. {res.detail}",
                    level="WARNING",
                )
        except Exception as exc:
            self.ledger.set_session_health("expired", f"Session check failed: {exc}")
            self.ledger.add_audit_log(
                "precheck_error",
                level="ERROR",
                order_key=order.order_key,
                details={"error": str(exc)},
            )
            await self.notifier.notify(
                f"Session Precheck Failed ({order.order_key})",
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
        okey = order.order_key
        effective_dry_run = self.settings.force_dry_run or order.dry_run
        target_dt = order.execute_at_dt

        try:
            # Guard: missed window?
            late_by = (now_tehran() - target_dt).total_seconds()
            if late_by > self.settings.late_grace_seconds:
                self.ledger.finalize_execution(
                    okey,
                    status="FAILED",
                    scheduled_trigger_at=format_tehran(target_dt),
                    last_error=(
                        f"Missed scheduled window by {late_by:.2f}s "
                        f"(exceeds late_grace_seconds={self.settings.late_grace_seconds}s)"
                    ),
                )
                await self.notifier.notify(
                    f"Order Missed Window ({okey})",
                    f"Missed {order.execute_at} by {late_by:.2f}s; not submitted.",
                    level="ERROR",
                )
                return

            if self.ledger.is_kill_switch_active():
                self.ledger.cancel_order(okey, reason="Aborted: kill switch active before prewarm")
                return

            if not self.ledger.claim_for_prewarm(okey):
                logger.info("Order %s no longer claimable for prewarm; skipping.", okey)
                return

            async with self.browser.page_lease(close_immediately=True) as page:
                try:
                    prewarm_shot = await self.adapter.prewarm_order(page, order)
                except Exception as exc:
                    self.ledger.finalize_execution(
                        okey,
                        status="FAILED",
                        scheduled_trigger_at=format_tehran(target_dt),
                        last_error=f"Prewarm failed: {exc}",
                    )
                    await self.notifier.notify(
                        f"Prewarm Failed ({okey})",
                        str(exc),
                        level="ERROR",
                    )
                    return

                self.ledger.mark_prewarmed(okey, prewarm_shot)
                self.ledger.add_audit_log(
                    "order_prewarmed",
                    order_key=okey,
                    details={"dry_run": effective_dry_run, "screenshot": prewarm_shot},
                )
                await self.notifier.notify(
                    f"Order Pre-warmed ({okey})",
                    f"{order.side.upper()} {order.quantity:,} {order.symbol} @ {order.price:,} "
                    f"(dry_run={effective_dry_run}) ready for {order.execute_at}",
                )

                # Wait until exact T
                await self._precision_wait_until(target_dt)
                if self._stop_event.is_set():
                    return

                # Final safety checks right at T
                if self.ledger.is_kill_switch_active():
                    self.ledger.cancel_order(okey, reason="Aborted at trigger: kill switch active")
                    await self.notifier.notify(
                        f"Order Aborted by Kill Switch ({okey})",
                        "Kill switch was active at execution timestamp.",
                        level="WARNING",
                    )
                    return

                latest = self.ledger.get_order(okey)
                if latest is None or not latest.enabled:
                    self.ledger.cancel_order(okey, reason="Aborted at trigger: order disabled")
                    return

                if not self.ledger.claim_for_submission(okey):
                    logger.warning("Failed to atomically claim %s for submission", okey)
                    return

                trigger_dt = now_tehran()
                t0 = time.perf_counter()
                drift_ms = round((trigger_dt - target_dt).total_seconds() * 1000.0, 2)

                outcome = await self.adapter.execute_prepared_order(
                    page,
                    latest,
                    effective_dry_run=effective_dry_run,
                )
                completed_dt = now_tehran()
                duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)

                is_ok = outcome.status in ("SUBMITTED", "DRY_RUN_DONE")
                self.ledger.finalize_execution(
                    okey,
                    status=outcome.status,
                    scheduled_trigger_at=format_tehran(target_dt),
                    actual_trigger_at=format_tehran(trigger_dt),
                    completed_at=format_tehran(completed_dt),
                    trigger_drift_ms=drift_ms,
                    exec_duration_ms=duration_ms,
                    last_error=None if is_ok else outcome.detail,
                    result_screenshot=outcome.screenshot_name,
                )
                level = "INFO" if outcome.status in ("SUBMITTED", "DRY_RUN_DONE") else "ERROR"
                await self.notifier.notify(
                    f"Order {outcome.status} ({okey})",
                    f"{outcome.detail} | drift={drift_ms:+.2f}ms | duration={duration_ms:.1f}ms",
                    level=level,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Unhandled error during order lifecycle %s", okey)
            self.ledger.finalize_execution(
                okey,
                status="FAILED",
                scheduled_trigger_at=format_tehran(target_dt),
                last_error=str(exc),
            )
        finally:
            self._active_jobs.pop(okey, None)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                orders = self.ledger.list_pending_enabled_orders()
                now = now_tehran()
                next_wake_seconds: float | None = 30.0
                kill_active = self.ledger.is_kill_switch_active()

                for order in orders:
                    okey = order.order_key
                    if okey in self._active_jobs:
                        continue

                    target = order.execute_at_dt
                    prewarm_at = target - timedelta(seconds=self.settings.prewarm_seconds)
                    precheck_at = target - timedelta(seconds=self.settings.precheck_seconds)
                    late_cutoff = target + timedelta(seconds=self.settings.late_grace_seconds)

                    if now > late_cutoff:
                        late_by = (now - target).total_seconds()
                        self.ledger.finalize_execution(
                            okey,
                            status="FAILED",
                            scheduled_trigger_at=format_tehran(target),
                            last_error=f"Expired before execution (late by {late_by:.2f}s)",
                        )
                        continue

                    if kill_active:
                        continue

                    if now >= prewarm_at:
                        task = asyncio.create_task(
                            self._execute_order_lifecycle(order),
                            name=f"order-{okey}",
                        )
                        self._active_jobs[okey] = task
                        continue

                    if now >= precheck_at and okey not in self._checked_keys:
                        await self._run_precheck_if_needed(order)

                    # Compute next earliest milestone
                    milestone = (
                        precheck_at
                        if (now < precheck_at and okey not in self._checked_keys)
                        else prewarm_at
                    )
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
