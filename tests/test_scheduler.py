from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest

from lithium_easytrader.adapter import SessionCheckResult, SubmitOutcome
from lithium_easytrader.config import OrderInput, Settings
from lithium_easytrader.ledger import Ledger
from lithium_easytrader.scheduler import OrderScheduler
from lithium_easytrader.timeutil import now_tehran


class FakeBrowser:
    def __init__(self, has_state: bool = True) -> None:
        self._has_state = has_state
        self.is_running = False
        self.closed_count = 0

    def has_storage_state(self) -> bool:
        return self._has_state

    @asynccontextmanager
    async def page_lease(self, *, close_immediately: bool = False):
        _ = close_immediately
        self.is_running = True
        try:
            yield object()
        finally:
            self.is_running = False
            self.closed_count += 1

    async def shutdown(self) -> None:
        self.is_running = False


class FakeAdapter:
    def __init__(self, *, session_valid: bool = True) -> None:
        self.session_valid = session_valid
        self.prewarm_calls: list[str] = []
        self.exec_calls: list[tuple[str, bool]] = []

    async def check_session(self, page) -> SessionCheckResult:
        _ = page
        if self.session_valid:
            return SessionCheckResult(True, "valid", "ok", "https://d.easytrader.ir/")
        return SessionCheckResult(False, "expired", "login form", "https://d.easytrader.ir/login")

    async def prewarm_order(self, page, order) -> str | None:
        _ = page
        self.prewarm_calls.append(order.order_key)
        return f"{order.order_key}_prewarm.png"

    async def execute_prepared_order(
        self, page, order, *, effective_dry_run: bool
    ) -> SubmitOutcome:
        _ = page
        self.exec_calls.append((order.order_key, effective_dry_run))
        return SubmitOutcome(
            status="DRY_RUN_DONE" if effective_dry_run else "SUBMITTED",
            detail="done",
            screenshot_name=f"{order.order_key}_res.png",
        )


class RecordingNotifier:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    async def notify(self, title: str, message: str, level: str = "INFO") -> None:
        self.events.append((level, title, message))


@pytest.mark.asyncio
async def test_scheduler_executes_at_precision_target_and_respects_dry_run(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=True,
        precheck_seconds=30,
        prewarm_seconds=10,
        late_grace_seconds=3.0,
    )
    ledger = Ledger(settings.db_path)
    target = now_tehran() + timedelta(seconds=0.35)
    ledger.import_orders(
        [
            OrderInput(
                order_id="sched-1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
                dry_run=False,  # Global force_dry_run=True must still override this!
            )
        ],
        default_max_order_value=500_000_000,
    )

    browser = FakeBrowser()
    adapter = FakeAdapter()
    notifier = RecordingNotifier()
    scheduler = OrderScheduler(settings, ledger, browser, adapter, notifier)
    scheduler.start()
    try:
        for _ in range(40):
            rec = ledger.get_order("sched-1")
            if rec and rec.status == "DRY_RUN_DONE":
                break
            await asyncio.sleep(0.05)
        rec = ledger.get_order("sched-1")
        assert rec is not None
        assert rec.status == "DRY_RUN_DONE"
        assert adapter.exec_calls == [("sched-1", True)]
        assert rec.trigger_drift_ms is not None
        assert rec.trigger_drift_ms >= -5.0
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_scheduler_rejects_missed_window_and_respects_kill_switch(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=True,
        precheck_seconds=30,
        prewarm_seconds=10,
        late_grace_seconds=0.5,
    )
    ledger = Ledger(settings.db_path)
    past_target = now_tehran() - timedelta(seconds=5)
    future_target = now_tehran() + timedelta(seconds=0.25)

    ledger.import_orders(
        [
            OrderInput(
                order_id="missed-1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=past_target,
            ),
            OrderInput(
                order_id="killed-1",
                symbol="شستا",
                side="sell",
                quantity=10,
                price=1000,
                execute_at=future_target,
            ),
        ],
        default_max_order_value=500_000_000,
    )
    ledger.set_kill_switch(True)

    browser = FakeBrowser()
    adapter = FakeAdapter()
    notifier = RecordingNotifier()
    scheduler = OrderScheduler(settings, ledger, browser, adapter, notifier)
    scheduler.start()
    try:
        await asyncio.sleep(0.35)
        missed = ledger.get_order("missed-1")
        killed = ledger.get_order("killed-1")
        assert missed is not None and missed.status == "FAILED"
        assert killed is not None and killed.status == "PENDING"
        assert adapter.exec_calls == []
    finally:
        await scheduler.stop()
