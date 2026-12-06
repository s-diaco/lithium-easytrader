"""Single-process precision asyncio multi-stage multi-tenant order scheduler."""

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

JobKey = tuple[int, str]


class OrderScheduler:
    """Runs multi-stage (T-10m session check, T-60s prewarm, T precision click) across users."""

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
        self._checked_keys: set[JobKey] = set()
        self._last_session_ok_mono: dict[int, float] = {}
        self._active_jobs: dict[JobKey, asyncio.Task[None]] = {}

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

        async with self.browser.page_lease(
            storage_state_path=state_path, close_immediately=True
        ) as page:
            result = await self.adapter.check_session(page)

        self.ledger.set_session_health(user.id, result.status, result.detail)
        if result.authenticated:
            self._last_session_ok_mono[user.id] = time.monotonic()
        else:
            self._last_session_ok_mono.pop(user.id, None)
        return result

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

        try:
            # Guard: missed window?
            late_by = (now_tehran() - target_dt).total_seconds()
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
                    prewarm_shot = await self.adapter.prewarm_order(page, order)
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

                self.ledger.mark_prewarmed(uid, okey, prewarm_shot)
                self.ledger.add_audit_log(
                    "order_prewarmed",
                    user_id=uid,
                    order_key=okey,
                    details={"dry_run": effective_dry_run, "screenshot": prewarm_shot},
                )
                await self._notify_user(
                    uid,
                    f"Order Pre-warmed ({okey})",
                    f"{order.side.upper()} {order.quantity:,} {order.symbol} @ {order.price:,} "
                    f"(dry_run={effective_dry_run}) ready for {order.execute_at}",
                )

                # Wait until exact T
                await self._precision_wait_until(target_dt)
                if self._stop_event.is_set():
                    return

                # Final safety checks right at T
                if self.ledger.is_kill_switch_active(uid):
                    self.ledger.cancel_order(
                        uid, okey, reason="Aborted at trigger: kill switch active"
                    )
                    await self._notify_user(
                        uid,
                        f"Order Aborted by Kill Switch ({okey})",
                        "Kill switch was active at execution timestamp.",
                        level="WARNING",
                    )
                    return

                owner = self.ledger.get_user_by_id(uid)
                if owner is None or not owner.enabled:
                    self.ledger.cancel_order(
                        uid, okey, reason="Aborted at trigger: user account disabled"
                    )
                    return

                latest = self.ledger.get_order(uid, okey)
                if latest is None or not latest.enabled:
                    self.ledger.cancel_order(uid, okey, reason="Aborted at trigger: order disabled")
                    return

                if not self.ledger.claim_for_submission(uid, okey):
                    logger.warning("Failed to atomically claim (%s, %s) for submission", uid, okey)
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
                )
                level = "INFO" if outcome.status in ("SUBMITTED", "DRY_RUN_DONE") else "ERROR"
                await self._notify_user(
                    uid,
                    f"Order {outcome.status} ({okey})",
                    f"{outcome.detail} | drift={drift_ms:+.2f}ms | duration={duration_ms:.1f}ms",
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
                    prewarm_at = target - timedelta(seconds=self.settings.prewarm_seconds)
                    precheck_at = target - timedelta(seconds=self.settings.precheck_seconds)
                    late_cutoff = target + timedelta(seconds=self.settings.late_grace_seconds)

                    if now > late_cutoff:
                        late_by = (now - target).total_seconds()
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
                    milestone = (
                        precheck_at
                        if (now < precheck_at and job_key not in self._checked_keys)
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
