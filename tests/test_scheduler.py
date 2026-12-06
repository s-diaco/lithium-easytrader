from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest

from lithium_easytrader.adapter import SessionCheckResult, SubmitOutcome
from lithium_easytrader.auth import hash_password
from lithium_easytrader.config import OrderInput, Settings
from lithium_easytrader.ledger import Ledger
from lithium_easytrader.scheduler import OrderScheduler
from lithium_easytrader.timeutil import now_tehran


class FakeBrowser:
    def __init__(
        self,
        has_state: bool = True,
        *,
        missing_paths: set[Path] | None = None,
    ) -> None:
        self._has_state = has_state
        self._missing_paths = {p.resolve() for p in (missing_paths or set())}
        self.is_running = False
        self.closed_count = 0
        self.leased_paths: list[Path | None] = []

    def has_storage_state(self, storage_state_path: Path | None = None) -> bool:
        if storage_state_path is not None and storage_state_path.resolve() in self._missing_paths:
            return False
        return self._has_state

    @asynccontextmanager
    async def page_lease(
        self,
        storage_state_path: Path | None = None,
        *,
        close_immediately: bool = False,
    ):
        _ = close_immediately
        self.leased_paths.append(storage_state_path)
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
        self.prewarm_calls: list[tuple[int, str]] = []
        self.exec_calls: list[tuple[int, str, bool]] = []

    async def check_session(self, page) -> SessionCheckResult:
        _ = page
        if self.session_valid:
            return SessionCheckResult(True, "valid", "ok", "https://d.easytrader.ir/")
        return SessionCheckResult(False, "expired", "login form", "https://d.easytrader.ir/login")

    async def prewarm_order(self, page, order) -> str | None:
        _ = page
        self.prewarm_calls.append((order.user_id, order.order_key))
        return f"u{order.user_id}__{order.order_key}_prewarm.png"

    async def execute_prepared_order(
        self, page, order, *, effective_dry_run: bool
    ) -> SubmitOutcome:
        _ = page
        self.exec_calls.append((order.user_id, order.order_key, effective_dry_run))
        return SubmitOutcome(
            status="DRY_RUN_DONE" if effective_dry_run else "SUBMITTED",
            detail="done",
            screenshot_name=f"u{order.user_id}__{order.order_key}_res.png",
        )


class RecordingUserNotifier:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, str]] = []

    async def notify(self, title: str, message: str, level: str = "INFO") -> None:
        self.events.append((level, title, message, ""))

    async def notify_user(
        self, title: str, message: str, *, level: str = "INFO", chat_id: str = ""
    ) -> None:
        self.events.append((level, title, message, chat_id))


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
    user = ledger.create_user("alice", hash_password("AlicePass123!"), telegram_chat_id="999001")
    target = now_tehran() + timedelta(seconds=0.35)
    ledger.import_orders(
        user.id,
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
    notifier = RecordingUserNotifier()
    scheduler = OrderScheduler(settings, ledger, browser, adapter, notifier)
    scheduler.start()
    try:
        for _ in range(40):
            rec = ledger.get_order(user.id, "sched-1")
            if rec and rec.status == "DRY_RUN_DONE":
                break
            await asyncio.sleep(0.05)
        rec = ledger.get_order(user.id, "sched-1")
        assert rec is not None
        assert rec.status == "DRY_RUN_DONE"
        assert adapter.exec_calls == [(user.id, "sched-1", True)]
        assert rec.trigger_drift_ms is not None
        assert rec.trigger_drift_ms >= -5.0
        assert browser.leased_paths == [settings.user_storage_state_path(user.id)]
        assert any(ev[3] == "999001" and "[alice]" in ev[1] for ev in notifier.events)
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_scheduler_per_user_kill_switch_and_concurrent_same_keys(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=True,
        precheck_seconds=30,
        prewarm_seconds=10,
        late_grace_seconds=3.0,
    )
    ledger = Ledger(settings.db_path)
    alice = ledger.create_user("alice", hash_password("AlicePass123!"), telegram_chat_id="11111")
    bob = ledger.create_user("bob", hash_password("BobPass1234!"), telegram_chat_id="22222")

    past_target = now_tehran() - timedelta(seconds=5)
    future_target = now_tehran() + timedelta(seconds=0.35)

    ledger.import_orders(
        alice.id,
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
                order_id="open-1",
                symbol="شستا",
                side="sell",
                quantity=10,
                price=1000,
                execute_at=future_target,
            ),
        ],
        default_max_order_value=500_000_000,
    )
    ledger.import_orders(
        bob.id,
        [
            OrderInput(
                order_id="open-1",
                symbol="فولاد",
                side="buy",
                quantity=20,
                price=2000,
                execute_at=future_target,
            )
        ],
        default_max_order_value=500_000_000,
    )

    # Activate kill switch ONLY for Alice; Bob's 'open-1' must still run cleanly!
    ledger.set_kill_switch(alice.id, True)

    browser = FakeBrowser()
    adapter = FakeAdapter()
    notifier = RecordingUserNotifier()
    scheduler = OrderScheduler(settings, ledger, browser, adapter, notifier)
    scheduler.start()
    try:
        for _ in range(40):
            bob_rec = ledger.get_order(bob.id, "open-1")
            if bob_rec and bob_rec.status == "DRY_RUN_DONE":
                break
            await asyncio.sleep(0.05)

        missed = ledger.get_order(alice.id, "missed-1")
        alice_open = ledger.get_order(alice.id, "open-1")
        bob_open = ledger.get_order(bob.id, "open-1")

        assert missed is not None and missed.status == "FAILED"
        assert alice_open is not None and alice_open.status == "PENDING"
        assert bob_open is not None and bob_open.status == "DRY_RUN_DONE"
        assert adapter.exec_calls == [(bob.id, "open-1", True)]
        assert browser.leased_paths == [settings.user_storage_state_path(bob.id)]
        assert all(ev[3] == "22222" and "[bob]" in ev[1] for ev in notifier.events)
    finally:
        await scheduler.stop()
