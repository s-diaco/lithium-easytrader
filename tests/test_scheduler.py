from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lithium_easytrader.adapter import (
    AttemptTiming,
    ClickTiming,
    EasyTraderAdapter,
    PrewarmResult,
    SessionCheckResult,
    SubmitOutcome,
    performance_click_targets,
)
from lithium_easytrader.auth import hash_password
from lithium_easytrader.config import OrderInput, SelectorsConfig, Settings
from lithium_easytrader.ledger import Ledger
from lithium_easytrader.outcomes import OutcomeEvidence
from lithium_easytrader.scheduler import OpenEdgeAverage, OrderScheduler
from lithium_easytrader.timeutil import (
    BrokerClockStatus,
    ClockSyncStatus,
    average_edge_samples,
    now_tehran,
)


@pytest.fixture(autouse=True)
def healthy_host_clock(monkeypatch):
    monkeypatch.setattr(
        "lithium_easytrader.scheduler.check_clock_sync",
        lambda _: ClockSyncStatus(True, 0.1, 0.0, "test-clock"),
    )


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
        self.click_times: dict[tuple[int, str], float] = {}

    async def check_session(self, page) -> SessionCheckResult:
        _ = page
        if self.session_valid:
            return SessionCheckResult(True, "valid", "ok", "https://d.easytrader.ir/")
        return SessionCheckResult(False, "expired", "login form", "https://d.easytrader.ir/login")

    async def prewarm_order(self, page, order) -> PrewarmResult:
        _ = page
        self.prewarm_calls.append((order.user_id, order.order_key))
        return PrewarmResult(
            screenshot_name=f"u{order.user_id}__{order.order_key}_prewarm.png",
            submit_selector="button#submit-btn",
            outcome_ready=True,
        )

    async def execute_prepared_order(
        self,
        page,
        order,
        *,
        effective_dry_run: bool,
        prepared: PrewarmResult | None = None,
        retry_max_attempts: int = 1,
        retry_window_ms: int = 0,
        retry_interval_ms: int = 350,
        acquire_submit_slot=None,
        should_continue=None,
        on_retry_rejection=None,
        first_dispatch_guard=None,
        initial_click_at=None,
    ) -> SubmitOutcome:
        _ = (
            page,
            prepared,
            retry_max_attempts,
            retry_window_ms,
            retry_interval_ms,
            should_continue,
            on_retry_rejection,
            initial_click_at,
        )
        if not effective_dry_run and acquire_submit_slot is not None:
            async with acquire_submit_slot():
                if first_dispatch_guard is not None and not await first_dispatch_guard():
                    return SubmitOutcome("FAILED", "dispatch_aborted", None, 0)
                if should_continue is not None and not await should_continue():
                    return SubmitOutcome("FAILED", "dispatch_aborted", None, 0)
                self.click_times[(order.user_id, order.order_key)] = time.perf_counter()
        else:
            self.click_times[(order.user_id, order.order_key)] = time.perf_counter()
        self.exec_calls.append((order.user_id, order.order_key, effective_dry_run))
        return SubmitOutcome(
            status="DRY_RUN_DONE" if effective_dry_run else "SUBMITTED",
            detail="done",
            screenshot_name=f"u{order.user_id}__{order.order_key}_res.png",
            attempts=0 if effective_dry_run else 1,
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


@pytest.mark.asyncio
async def test_scheduler_paces_same_user_same_symbol_orders_over_350ms(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=False,
        precheck_seconds=30,
        prewarm_seconds=10,
        late_grace_seconds=3.0,
        min_symbol_order_interval_ms=350,
        broker_clock_sync_enabled=False,
    )
    ledger = Ledger(settings.db_path)
    alice = ledger.create_user("alice", hash_password("AlicePass123!"))
    bob = ledger.create_user("bob", hash_password("BobPass1234!"))

    target = now_tehran() + timedelta(seconds=0.3)
    # Alice has two live orders on 'فولاد' (one with Arabic Yeh/Kaf variant or space) + one 'شستا'
    ledger.import_orders(
        alice.id,
        [
            OrderInput(
                order_id="a-foolad-1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
                dry_run=False,
            ),
            OrderInput(
                order_id="a-foolad-2",
                symbol="فولاد ",
                side="buy",
                quantity=15,
                price=1000,
                execute_at=target,
                dry_run=False,
            ),
            OrderInput(
                order_id="a-shesta-1",
                symbol="شستا",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
                dry_run=False,
            ),
        ],
        default_max_order_value=500_000_000,
    )
    # Bob also has a live order on 'فولاد' at the same target (independent customer)
    ledger.import_orders(
        bob.id,
        [
            OrderInput(
                order_id="b-foolad-1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
                dry_run=False,
            )
        ],
        default_max_order_value=500_000_000,
    )

    scheduler = OrderScheduler(
        settings, ledger, FakeBrowser(), FakeAdapter(), RecordingUserNotifier()
    )
    adapter = scheduler.adapter
    assert isinstance(adapter, FakeAdapter)
    scheduler.start()
    try:
        for _ in range(50):
            statuses = [
                ledger.get_order(alice.id, "a-foolad-1").status,  # type: ignore[union-attr]
                ledger.get_order(alice.id, "a-foolad-2").status,  # type: ignore[union-attr]
                ledger.get_order(alice.id, "a-shesta-1").status,  # type: ignore[union-attr]
                ledger.get_order(bob.id, "b-foolad-1").status,  # type: ignore[union-attr]
            ]
            if all(st == "SUBMITTED" for st in statuses):
                break
            await asyncio.sleep(0.05)

        t_f1 = adapter.click_times[(alice.id, "a-foolad-1")]
        t_f2 = adapter.click_times[(alice.id, "a-foolad-2")]
        t_sh = adapter.click_times[(alice.id, "a-shesta-1")]
        t_bob = adapter.click_times[(bob.id, "b-foolad-1")]

        # Same user + same symbol spaced >= 340ms (configured 350ms)
        assert abs(t_f2 - t_f1) >= 0.34
        # Different symbol (شستا) and different user (Bob) run near target without 350ms wait
        first_alice_foolad = min(t_f1, t_f2)
        assert abs(t_sh - first_alice_foolad) < 0.2
        assert abs(t_bob - first_alice_foolad) < 0.2
        assert any(
            log.event == "same_symbol_pacing_delay"
            for log in ledger.list_audit_logs(user_id=alice.id)
        )
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_scheduler_broker_clock_compensation_clamped(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=True,
        precheck_seconds=30,
        prewarm_seconds=10,
        late_grace_seconds=3.0,
        compensate_broker_clock_offset=True,
        max_broker_clock_compensation_ms=300,
        broker_clock_sync_enabled=False,
    )
    ledger = Ledger(settings.db_path)
    user = ledger.create_user("alice", hash_password("AlicePass123!"))
    target = now_tehran() + timedelta(seconds=0.25)
    ledger.import_orders(
        user.id,
        [
            OrderInput(
                order_id="comp-1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
            )
        ],
        default_max_order_value=500_000_000,
    )
    scheduler = OrderScheduler(
        settings, ledger, FakeBrowser(), FakeAdapter(), RecordingUserNotifier()
    )
    stored = ledger.get_order(user.id, "comp-1")
    assert stored is not None
    # Automatic average, not a ledger probe. -5000ms clamps to -300ms (fire later).
    scheduler._open_edges[stored.execute_at_dt.isoformat()] = OpenEdgeAverage(
        sampled_at=stored.execute_at_dt - timedelta(seconds=30),
        offset_ms=-5000.0,
        rtt_ms=20.0,
    )
    adapter = scheduler.adapter
    assert isinstance(adapter, FakeAdapter)
    start_mono = time.perf_counter()
    scheduler.start()
    try:
        for _ in range(40):
            rec = ledger.get_order(user.id, "comp-1")
            if rec and rec.status == "DRY_RUN_DONE":
                break
            await asyncio.sleep(0.05)
        elapsed = time.perf_counter() - start_mono
        # 0.25s target + 0.30s clamped lag => ~0.55s
        assert elapsed >= 0.48
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_scheduler_serializes_prewarm_per_user_without_blocking_other_users(
    tmp_path: Path,
) -> None:
    class _ConcurrencyTrackingAdapter(FakeAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.active_by_user: dict[int, int] = {}
            self.max_by_user: dict[int, int] = {}
            self.active_total = 0
            self.max_total = 0

        async def prewarm_order(self, page, order) -> PrewarmResult:
            uid = order.user_id
            self.active_by_user[uid] = self.active_by_user.get(uid, 0) + 1
            self.max_by_user[uid] = max(self.max_by_user.get(uid, 0), self.active_by_user[uid])
            self.active_total += 1
            self.max_total = max(self.max_total, self.active_total)
            try:
                await asyncio.sleep(0.06)
                return await super().prewarm_order(page, order)
            finally:
                self.active_by_user[uid] -= 1
                self.active_total -= 1

    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=True,
        precheck_seconds=30,
        prewarm_seconds=10,
        late_grace_seconds=3.0,
        broker_clock_sync_enabled=False,
    )
    ledger = Ledger(settings.db_path)
    alice = ledger.create_user("alice", hash_password("AlicePass123!"))
    bob = ledger.create_user("bob", hash_password("BobPass1234!"))
    target = now_tehran() + timedelta(seconds=0.3)

    ledger.import_orders(
        alice.id,
        [
            OrderInput(
                order_id="a1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
            ),
            OrderInput(
                order_id="a2",
                symbol="شستا",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
            ),
        ],
        default_max_order_value=500_000_000,
    )
    ledger.import_orders(
        bob.id,
        [
            OrderInput(
                order_id="b1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=target,
            ),
        ],
        default_max_order_value=500_000_000,
    )

    adapter = _ConcurrencyTrackingAdapter()
    scheduler = OrderScheduler(settings, ledger, FakeBrowser(), adapter, RecordingUserNotifier())
    scheduler.start()
    try:
        for _ in range(50):
            done = [
                ledger.get_order(alice.id, "a1").status,  # type: ignore[union-attr]
                ledger.get_order(alice.id, "a2").status,  # type: ignore[union-attr]
                ledger.get_order(bob.id, "b1").status,  # type: ignore[union-attr]
            ]
            if all(st == "DRY_RUN_DONE" for st in done):
                break
            await asyncio.sleep(0.05)

        assert adapter.max_by_user[alice.id] == 1
        assert adapter.max_by_user[bob.id] == 1
        assert adapter.max_total >= 2
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_diagnostics", [False, True, "logger"])
async def test_attempt_diagnostics_persist_after_finalization(
    tmp_path: Path, monkeypatch, fail_diagnostics: bool | str
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=False,
        broker_clock_sync_enabled=False,
    )
    ledger = Ledger(settings.db_path)
    user = ledger.create_user("local", hash_password("LocalPass123!"))
    target = now_tehran() + timedelta(seconds=0.2)
    ledger.import_orders(
        user.id,
        [
            OrderInput(
                order_id="timed",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=1000,
                execute_at=target,
                dry_run=False,
            )
        ],
        default_max_order_value=500_000_000,
    )
    captured_at = "2026-12-09T08:44:58.123456+03:30"
    timing = AttemptTiming(1, captured_at, 350, 5000, 5000, outcome="SUBMITTED")
    timing.phase_ms["outcome_poll"] = 5100
    timing.click_calls.append(ClickTiming(captured_at, 0.0, None, captured_at, 1.0, "RETURNED"))

    class TimedAdapter(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            result = await super().execute_prepared_order(*args, **kwargs)
            return replace(result, attempt_timings=(timing,))

    original_audit = ledger.add_audit_log
    diagnostic_statuses = []

    def record(event, **kwargs):
        if event == "order_attempt_timing":
            # Diagnostics must not run while the order is still SUBMITTING.
            diagnostic_statuses.append(ledger.get_order(user.id, "timed").status)
            if fail_diagnostics:
                raise RuntimeError("diagnostic storage unavailable")
        return original_audit(event, **kwargs)

    monkeypatch.setattr(ledger, "add_audit_log", record)
    if fail_diagnostics == "logger":

        def broken_logger(*args, **kwargs):
            raise RuntimeError("diagnostic logging unavailable")

        monkeypatch.setattr("lithium_easytrader.scheduler.logger.exception", broken_logger)
    notifier = RecordingUserNotifier()
    scheduler = OrderScheduler(settings, ledger, FakeBrowser(), TimedAdapter(), notifier)
    order = ledger.get_order(user.id, "timed")
    assert order is not None
    await scheduler._execute_order_lifecycle(order)
    result = ledger.get_order(user.id, "timed")
    assert result is not None
    assert result.status == "SUBMITTED"
    assert diagnostic_statuses == ["SUBMITTED"]
    assert result.last_error is None
    assert any("SUBMITTED" in ev[1] for ev in notifier.events)
    logs = ledger.list_audit_logs(user_id=user.id)
    diagnostics = [a for a in logs if a.event == "order_attempt_timing"]
    if fail_diagnostics:
        assert diagnostics == []
    else:
        assert len(diagnostics) == 1
        details = json.loads(diagnostics[0].details_json)
        assert details["started_at"] == captured_at
        assert details["click_calls"][0]["started_at"] == captured_at
        assert details["timestamp_kind"] == "playwright_call_not_network_send"
        assert details["outcome_poll_overrun_ms"] == 100
        final = next(a for a in logs if a.event == "order_submitted")
        assert diagnostics[0].id > final.id


@pytest.mark.asyncio
async def test_independent_order_does_not_wait_for_previous_outcome(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        force_dry_run=False,
        broker_clock_sync_enabled=False,
    )
    ledger = Ledger(settings.db_path)
    user = ledger.create_user("local", hash_password("LocalPass123!"))
    target = now_tehran() + timedelta(seconds=0.15)
    ledger.import_orders(
        user.id,
        [
            OrderInput(
                order_id=key,
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=target,
                dry_run=False,
            )
            for key in ("first", "second")
        ],
        default_max_order_value=500_000_000,
    )
    first_sent, second_sent, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class SlowOutcomeAdapter(FakeAdapter):
        async def execute_prepared_order(self, page, order, **kwargs):
            if order.order_key == "second":
                await first_sent.wait()
            result = await super().execute_prepared_order(page, order, **kwargs)
            if order.order_key == "first":
                first_sent.set()
                await release.wait()
            else:
                second_sent.set()
            return result

    adapter = SlowOutcomeAdapter()
    scheduler = OrderScheduler(settings, ledger, FakeBrowser(), adapter, RecordingUserNotifier())
    tasks = [
        asyncio.create_task(scheduler._execute_order_lifecycle(ledger.get_order(user.id, key)))
        for key in ("first", "second")
    ]
    try:
        await asyncio.wait_for(second_sent.wait(), 3)
        assert ledger.get_order(user.id, "first").status == "SUBMITTING"
        assert (
            adapter.click_times[(user.id, "second")] - adapter.click_times[(user.id, "first")]
            >= 0.34
        )
    finally:
        release.set()
        await asyncio.gather(*tasks)
        await scheduler.stop()


@pytest.mark.asyncio
async def test_pacer_retains_spacing_after_click_exception():
    from lithium_easytrader.scheduler import SymbolOrderPacer

    pacer = SymbolOrderPacer()
    with pytest.raises(RuntimeError):
        async with pacer.slot(1, "symbol", min_interval_ms=350):
            first = time.perf_counter()
            raise RuntimeError("click may have dispatched")
    async with pacer.slot(1, "symbol", min_interval_ms=350):
        assert time.perf_counter() - first >= 0.34


def first_submit_fixture(tmp_path, *, dry_run=False):
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "shots",
        force_dry_run=False,
        broker_clock_sync_enabled=False,
    )
    ledger = Ledger(settings.db_path)
    user = ledger.create_user("local-first", hash_password("LocalFirst123!"))
    ledger.import_orders(
        user.id,
        [
            OrderInput(
                order_id="first",
                symbol="LOCAL",
                side="buy",
                quantity=1,
                price=100,
                execute_at=now_tehran() - timedelta(milliseconds=1),
                dry_run=dry_run,
            )
        ],
        default_max_order_value=1_000_000,
    )
    adapter = FakeAdapter()
    scheduler = OrderScheduler(settings, ledger, FakeBrowser(), adapter, RecordingUserNotifier())
    return scheduler, ledger.get_order(user.id, "first")


@pytest.mark.parametrize(
    "offset,age,expected",
    [
        (5000, 0, -300),
        (-5000, 0, 300),
        (100, 0, -100),
        (-100, 0, 100),
        (-100, 1900, 0),
        (-100, -120, 0),
        (None, 0, 0),
    ],
)
def test_effective_target_applies_clamped_offset(tmp_path, offset, age, expected):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.compensate_broker_clock_offset = True
    scheduler.settings.max_broker_clock_compensation_ms = 300
    open_at = order.execute_at_dt
    sampled_at = open_at - timedelta(seconds=age)
    if offset is not None:
        scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
            sampled_at=sampled_at,
            offset_ms=float(offset),
            rtt_ms=10.0,
        )
    details = {}
    target, applied = scheduler._resolve_effective_target(open_at, details)
    assert target == open_at + timedelta(milliseconds=expected)
    assert applied == -expected
    assert details["applied_ms"] == applied
    if offset is None:
        assert details["source"] is None
        assert details["rtt_ms"] is None
        assert details["checked_at"] is None
    else:
        assert details["source"] == "http-date-edge"
        assert details["rtt_ms"] == 10.0
        assert details["checked_at"] == sampled_at.isoformat()
    if offset is not None and expected != 0:
        assert details["advance_suppressed"] is False
        assert details["requested_ms"] == offset
        assert details["reason"] == "applied"
        assert details["source"] == "http-date-edge"
    if offset and offset > 0 and expected != 0:
        assert applied == min(offset, 300)
        assert target < order.execute_at_dt


def test_comp_edge_only_rejects_coarse_preserves_signed(tmp_path):
    """A manual probe does not Comp. The pre-open average does, and stays signed."""
    scheduler, order = first_submit_fixture(tmp_path)
    assert order is not None
    scheduler.settings.compensate_broker_clock_offset = True
    scheduler.settings.max_broker_clock_compensation_ms = 3000
    checked = now_tehran().isoformat()
    open_at = order.execute_at_dt

    scheduler.ledger.set_broker_clock_status(
        BrokerClockStatus(-803.15, 50.0, "http-date", checked, None)
    )
    details = {}
    target, applied = scheduler._resolve_effective_target(open_at, details)
    assert applied == 0.0
    assert target == open_at
    assert details["reason"] == "missing_or_stale"
    assert details["source"] is None

    edge_offset = 40.25
    stored, wrote = scheduler.ledger.set_broker_clock_status(
        BrokerClockStatus(edge_offset, 12.0, "http-date-edge", checked, None)
    )
    assert wrote is True and stored.source == "http-date-edge"
    kept, wrote_coarse = scheduler.ledger.set_broker_clock_status(
        BrokerClockStatus(-803.15, 50.0, "http-date", now_tehran().isoformat(), None)
    )
    assert wrote_coarse is False
    assert kept.offset_ms == edge_offset
    assert kept.source == "http-date-edge"

    details = {}
    target, applied = scheduler._resolve_effective_target(open_at, details)
    assert applied == 0.0
    assert target == open_at

    def _put(offset_ms: float) -> None:
        scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
            sampled_at=open_at - timedelta(seconds=60),
            offset_ms=offset_ms,
            rtt_ms=12.0,
        )

    _put(edge_offset)
    details = {}
    target, applied = scheduler._resolve_effective_target(open_at, details)
    assert applied == edge_offset
    assert target == open_at - timedelta(milliseconds=edge_offset)
    assert details["reason"] == "applied"
    assert details["source"] == "http-date-edge"
    assert details["applied_ms"] == edge_offset

    neg = -125.5
    _put(neg)
    details = {}
    target, applied = scheduler._resolve_effective_target(open_at, details)
    assert applied == neg
    assert target == open_at - timedelta(milliseconds=neg)
    assert details["reason"] == "applied"


@pytest.mark.parametrize("mode", ["exact", "backward", "oversleep", "stop", "cancel"])
async def test_precision_wait_wall_boundary(monkeypatch, mode):
    from types import SimpleNamespace

    import lithium_easytrader.scheduler as module

    scheduler = OrderScheduler.__new__(OrderScheduler)
    scheduler._stop_event = asyncio.Event()
    target = now_tehran().replace(microsecond=123456)
    wall = target - timedelta(microseconds=2500)
    sleeps = []

    async def sleep(delay):
        nonlocal wall
        sleeps.append(delay)
        if mode == "cancel":
            raise asyncio.CancelledError
        wall += timedelta(seconds=delay)
        if len(sleeps) == 1:
            if mode == "backward":
                wall -= timedelta(milliseconds=50)
            elif mode == "oversleep":
                wall += timedelta(milliseconds=20)
            elif mode == "stop":
                scheduler._stop_event.set()

    monkeypatch.setattr(module, "now_tehran", lambda: wall)
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep))
    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await scheduler._precision_wait_until(target)
    else:
        await scheduler._precision_wait_until(target)
        assert wall >= target or scheduler._stop_event.is_set()
        assert sleeps
        if mode == "backward":
            assert sum(sleeps) >= 0.0525 - 1e-6
        if mode == "exact":
            assert wall == target
            sleeps.clear()
            await scheduler._precision_wait_until(target)
            assert sleeps == []


@pytest.mark.parametrize(
    "health",
    [
        ClockSyncStatus(False, 0.1, 0, "test", "unsynchronized"),
        ClockSyncStatus(None, None, None, "unavailable", None),
        ClockSyncStatus(True, 999, 0, "test", "error threshold exceeded"),
        RuntimeError("inspection unavailable"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
async def test_clock_health_live_admission(tmp_path, monkeypatch, health, dry_run):
    scheduler, order = first_submit_fixture(tmp_path, dry_run=dry_run)

    def inspect(_):
        if isinstance(health, Exception):
            raise health
        return health

    monkeypatch.setattr("lithium_easytrader.scheduler.check_clock_sync", inspect)
    await scheduler._execute_order_lifecycle(order)
    result = scheduler.ledger.get_order(order.user_id, order.order_key)
    assert result.status == ("DRY_RUN_DONE" if dry_run else "FAILED")
    if dry_run:
        event = next(
            a
            for a in scheduler.ledger.list_audit_logs(user_id=order.user_id)
            if a.event == "order_execution_summary"
        )
        assert json.loads(event.details_json)["clock_health"]["source"] in ("test", "unavailable")
    else:
        assert result.last_error.startswith("clock_health_unverified")
        assert scheduler.adapter.exec_calls == []
        assert scheduler.browser.leased_paths == []


@pytest.mark.parametrize("change", ["kill_switch", "user", "order", "stop", "cancel"])
async def test_first_gate_rechecks_policy_after_wait(tmp_path, monkeypatch, change):
    scheduler, order = first_submit_fixture(tmp_path)
    waits = 0

    async def wait(_):
        nonlocal waits
        waits += 1
        if waits != 2:
            return
        assert scheduler.ledger.get_order(order.user_id, order.order_key).status == "SUBMITTING"
        if change == "kill_switch":
            scheduler.ledger.set_kill_switch(order.user_id, True)
        elif change == "user":
            scheduler.ledger.set_user_enabled(order.user_id, False)
        elif change == "order":
            # UI toggles intentionally lock SUBMITTING; simulate an administrative
            # flag change to exercise the final dispatch check independently.
            with scheduler.ledger._connect() as conn:
                conn.execute("UPDATE orders SET enabled = 0 WHERE id = ?", (order.id,))
        elif change == "stop":
            scheduler._stop_event.set()
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(scheduler, "_precision_wait_until", wait)
    if change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await scheduler._execute_order_lifecycle(order)
    else:
        await scheduler._execute_order_lifecycle(order)
    assert waits == 2
    assert scheduler.adapter.exec_calls == []
    assert scheduler.adapter.click_times == {}


@pytest.mark.parametrize(
    "field,value",
    [
        ("quantity", 2),
        ("price", 200),
        ("symbol", "OTHER"),
        ("side", "sell"),
        ("dry_run", True),
        ("execute_at", "2026-12-09T12:00:00+03:30"),
    ],
)
async def test_changed_claimed_ticket_is_not_submitted(tmp_path, monkeypatch, field, value):
    scheduler, order = first_submit_fixture(tmp_path)
    original = scheduler.ledger.try_claim_at_trigger

    def claim(uid, key):
        claimed, latest, code = original(uid, key)
        return claimed, replace(latest, **{field: value}), code

    monkeypatch.setattr(scheduler.ledger, "try_claim_at_trigger", claim)
    await scheduler._execute_order_lifecycle(order)
    result = scheduler.ledger.get_order(order.user_id, order.order_key)
    assert result.status == "FAILED"
    assert result.last_error.startswith("prewarmed_order_changed")
    assert scheduler.adapter.exec_calls == []


async def test_no_click_without_claim_or_preparation(tmp_path, monkeypatch):
    scheduler, order = first_submit_fixture(tmp_path)
    monkeypatch.setattr(
        scheduler.ledger, "try_claim_at_trigger", lambda *_: (False, None, "not_claimable")
    )
    await scheduler._execute_order_lifecycle(order)
    assert scheduler.adapter.exec_calls == []

    async def incomplete(*_):
        return PrewarmResult(None, "#submit", outcome_ready=False)

    # Reset locally to test incomplete preparation independently of claim failure.
    monkeypatch.setattr(scheduler.adapter, "prewarm_order", incomplete)
    scheduler.ledger.finalize_execution(order.user_id, order.order_key, status="FAILED")
    scheduler.ledger.reset_failed_or_cancelled(order.user_id, order.order_key)
    await scheduler._execute_order_lifecycle(
        scheduler.ledger.get_order(order.user_id, order.order_key)
    )
    result = scheduler.ledger.get_order(order.user_id, order.order_key)
    assert result.status == "FAILED"
    assert result.last_error.startswith("submit_preparation_incomplete")
    assert scheduler.adapter.exec_calls == []


async def test_first_submit_claim_and_audit_boundaries(tmp_path, monkeypatch):
    scheduler, order = first_submit_fixture(tmp_path)
    target = now_tehran() + timedelta(milliseconds=20)
    # Seed a fractional future time in a real ledger, not just the OrderRecord.
    with scheduler.ledger._connect() as conn:
        conn.execute(
            "UPDATE orders SET execute_at = ?, execute_at_ms = ? WHERE id = ?",
            (target.isoformat(), int(target.timestamp() * 1000), order.id),
        )
    order = scheduler.ledger.get_order(order.user_id, order.order_key)
    original = scheduler.ledger.try_claim_at_trigger

    def claim(*args):
        assert now_tehran() >= target
        return original(*args)

    monkeypatch.setattr(scheduler.ledger, "try_claim_at_trigger", claim)
    await scheduler._execute_order_lifecycle(order)
    event = next(
        a
        for a in scheduler.ledger.list_audit_logs(user_id=order.user_id)
        if a.event == "order_execution_summary"
    )
    details = json.loads(event.details_json)
    assert details["scheduled_not_before_at"] == target.isoformat()
    assert details["claim_started_at"] >= target.isoformat()
    assert details["claim_completed_at"] >= details["claim_started_at"]
    assert details["final_gate_completed_at"] >= details["claim_completed_at"]
    assert details["claim_duration_ms"] >= 0


async def test_first_gate_rewaits_if_clock_steps_back_after_claim(tmp_path, monkeypatch):
    import lithium_easytrader.scheduler as module

    scheduler, order = first_submit_fixture(tmp_path)
    target = order.execute_at_dt
    wall = target
    waits = 0
    sleeps = []
    real_sleep = asyncio.sleep
    original_wait = scheduler._precision_wait_until

    async def sleep(delay):
        nonlocal wall
        sleeps.append(delay)
        wall += timedelta(seconds=delay)
        await real_sleep(0)

    async def wait(deadline):
        nonlocal wall, waits
        waits += 1
        if waits == 2:
            assert scheduler.ledger.get_order(order.user_id, order.order_key).status == "SUBMITTING"
            wall = target - timedelta(milliseconds=50)
        await original_wait(deadline)

    monkeypatch.setattr(module, "now_tehran", lambda: wall)
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(scheduler, "_precision_wait_until", wait)
    await scheduler._execute_order_lifecycle(order)
    assert waits == 2
    assert sum(sleeps) >= 0.05 - 1e-6
    assert wall >= target
    assert len(scheduler.adapter.exec_calls) == 1
    event = next(
        a
        for a in scheduler.ledger.list_audit_logs(user_id=order.user_id)
        if a.event == "order_execution_summary"
    )
    details = json.loads(event.details_json)
    assert details["claim_started_at"] == target.isoformat()
    assert details["final_gate_completed_at"] >= target.isoformat()


async def test_retry_settings_reconciled_from_claim(tmp_path, monkeypatch):
    scheduler, order = first_submit_fixture(tmp_path)
    original = scheduler.ledger.try_claim_at_trigger
    original_execute = scheduler.adapter.execute_prepared_order
    received = {}

    def claim(*args):
        claimed, latest, code = original(*args)
        return (
            claimed,
            replace(latest, retry_max_attempts=2, retry_window_ms=2000, retry_interval_ms=500),
            code,
        )

    async def execute(*args, **kwargs):
        received.update(kwargs)
        return await original_execute(*args, **kwargs)

    monkeypatch.setattr(scheduler.ledger, "try_claim_at_trigger", claim)
    monkeypatch.setattr(scheduler.adapter, "execute_prepared_order", execute)
    await scheduler._execute_order_lifecycle(order)
    assert received["retry_max_attempts"] == 2
    assert received["retry_window_ms"] == 2000
    assert received["retry_interval_ms"] == 500


async def test_global_dry_run_cannot_turn_live_after_preparation(tmp_path, monkeypatch):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.force_dry_run = True
    original = scheduler.adapter.prewarm_order

    async def prewarm(*args):
        prepared = await original(*args)
        scheduler.settings.force_dry_run = False
        return prepared

    monkeypatch.setattr(scheduler.adapter, "prewarm_order", prewarm)
    await scheduler._execute_order_lifecycle(order)
    result = scheduler.ledger.get_order(order.user_id, order.order_key)
    assert result.status == "DRY_RUN_DONE"
    assert scheduler.adapter.exec_calls == [(order.user_id, order.order_key, True)]


def _summary(scheduler: OrderScheduler, user_id: int, order_key: str) -> dict:
    event = next(
        log
        for log in scheduler.ledger.list_audit_logs(user_id=user_id)
        if log.event == "order_execution_summary" and log.order_key == order_key
    )
    return json.loads(event.details_json)


async def test_fresh_pair_spaced_by_rtt_stale_sample_stays_single(tmp_path, monkeypatch):
    """Pre-open average sets the gap. Default 'single' and retry_max_attempts=1 stay single."""
    cluster = [(100.0, 40.0), (100.0, 42.0), (100.0, 38.0), (100.0, 41.0), (100.0, 800.0)]
    assert average_edge_samples(cluster) == (100.0, 40.25)
    assert average_edge_samples([(100.0, 40.0), (100.0, 800.0)]) is None

    scheduler, order = first_submit_fixture(tmp_path)
    assert order is not None
    scheduler.settings.open_click_mode = "pair"
    scheduler.settings.compensate_broker_clock_offset = True
    scheduler.settings.max_broker_clock_compensation_ms = 300
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="stale-open",
                symbol="STALE",
                side="buy",
                quantity=1,
                price=100,
                execute_at=order.execute_at_dt,
                dry_run=False,
                retry_max_attempts=2,
            ),
            OrderInput(
                order_id="pair-open",
                symbol="PAIR",
                side="buy",
                quantity=1,
                price=100,
                execute_at=order.execute_at_dt,
                dry_run=False,
                retry_max_attempts=2,
            ),
        ],
        default_max_order_value=1_000_000,
    )
    stale_order = scheduler.ledger.get_order(order.user_id, "stale-open")
    pair_order = scheduler.ledger.get_order(order.user_id, "pair-open")
    assert stale_order is not None and pair_order is not None
    open_at = order.execute_at_dt
    # A fresh manual Probe, including an 800ms stall, must not place the clicks.
    scheduler.ledger.set_broker_clock_status(
        BrokerClockStatus(100.0, 800.0, "http-date-edge", now_tehran().isoformat(), None)
    )
    manual = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert manual.fresh is False
    assert manual.mode == "single"
    assert manual.fallback_reason == "missing_or_stale_edge"
    assert manual.click_at == (open_at,)
    assert manual.rtt_ms is None
    assert manual.applied_offset_ms == 0.0

    samples = list(cluster)
    calls = {"n": 0}

    async def fake_measure(_url, *, sample_second_edge=False):
        assert sample_second_edge is True
        assert calls["n"] < len(samples)
        offset_ms, rtt_ms = samples[calls["n"]]
        calls["n"] += 1
        return BrokerClockStatus(
            offset_ms, rtt_ms, "http-date-edge", now_tehran().isoformat(), None
        )

    monkeypatch.setattr(
        "lithium_easytrader.scheduler.measure_broker_clock_offset",
        fake_measure,
    )
    now = now_tehran()
    await scheduler._maybe_sample_open_edge(now + timedelta(seconds=300), now)
    await scheduler._maybe_sample_open_edge(now + timedelta(seconds=10), now)
    assert calls["n"] == 0
    future = now + timedelta(seconds=90)
    await scheduler._maybe_sample_open_edge(future, now)
    assert calls["n"] == 5
    await scheduler._maybe_sample_open_edge(future, now)
    assert calls["n"] == 5
    # The manual 800ms sample is still the only ledger row, and this open has no average.
    assert scheduler.ledger.get_broker_clock_status().rtt_ms == 800.0
    assert scheduler._plan_open_clicks(open_at, retry_max_attempts=2).click_at == (open_at,)
    collected = scheduler._plan_open_clicks(future, retry_max_attempts=2)
    assert collected.fresh is True
    assert collected.mode == "pair"
    assert collected.rtt_ms == 40.25
    assert collected.click_at[1] - collected.click_at[0] == timedelta(milliseconds=40.25)
    assert collected.click_at[1] - collected.click_at[0] != timedelta(milliseconds=800)

    # Outside the pre-open window (still inside the old 30 minute window).
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=400),
        offset_ms=100.0,
        rtt_ms=40.25,
    )
    assert scheduler._plan_open_clicks(open_at, retry_max_attempts=2).click_at == (open_at,)

    sampled_at = open_at - timedelta(seconds=120)
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=sampled_at,
        offset_ms=100.0,
        rtt_ms=40.25,
    )
    center = open_at - timedelta(milliseconds=100)
    one_way = timedelta(milliseconds=20.125)

    # Default 'single' never sends a pair even with fresh edge and attempts >= 2.
    scheduler.settings.open_click_mode = "single"
    default_single = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert default_single.fresh is True
    assert default_single.mode == "single"
    assert default_single.fallback_reason is None
    assert default_single.click_at == (center,)

    # Opt-in 'pair' still respects retry_max_attempts == 1.
    scheduler.settings.open_click_mode = "pair"
    capped_single = scheduler._plan_open_clicks(open_at, retry_max_attempts=1)
    assert capped_single.fresh is True
    assert capped_single.mode == "single"
    assert capped_single.fallback_reason == "retry_max_attempts_below_two"
    assert capped_single.click_at == (center,)

    # Compensation off keeps the pair centered on the host clock.
    scheduler.settings.compensate_broker_clock_offset = False
    centered = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert centered.fresh is True
    assert centered.mode == "pair"
    assert centered.center_reason == "host_clock"
    assert centered.center_at == open_at
    assert centered.host_error_exceeds_one_way is True
    assert centered.click_at == (open_at - one_way, open_at + one_way)

    scheduler.settings.compensate_broker_clock_offset = True
    fresh_plan = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert fresh_plan.fresh is True
    assert fresh_plan.mode == "pair"
    assert fresh_plan.center_reason == "applied"
    assert fresh_plan.one_way_ms == 20.125
    assert fresh_plan.rtt_ms == 40.25
    assert fresh_plan.sample_at == sampled_at.isoformat()
    assert fresh_plan.click_at == (center - one_way, center + one_way)

    seen: list = []

    class Recording(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            seen.append(kwargs.get("initial_click_at"))
            return await super().execute_prepared_order(*args, **kwargs)

    scheduler.adapter = Recording()
    scheduler._open_edges.pop(open_at.isoformat(), None)
    await scheduler._execute_order_lifecycle(stale_order)
    assert seen[-1] is None
    stale_summary = _summary(scheduler, order.user_id, "stale-open")
    assert stale_summary["open_click_fresh"] is False
    assert stale_summary["open_click_mode"] == "single"
    assert stale_summary["open_click_fallback_reason"] == "missing_or_stale_edge"
    assert len(stale_summary["open_click_at"]) == 1
    assert stale_summary["open_click_one_way_ms"] is None
    assert stale_summary["open_click_rtt_ms"] is None
    assert stale_summary["scheduled_at"] == open_at.isoformat()

    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=sampled_at,
        offset_ms=100.0,
        rtt_ms=40.25,
    )
    scheduler.settings.open_click_mode = "single"
    await scheduler._execute_order_lifecycle(order)
    assert seen[-1] is None
    single_summary = _summary(scheduler, order.user_id, order.order_key)
    assert single_summary["open_click_fresh"] is True
    assert single_summary["open_click_mode"] == "single"
    assert single_summary["open_click_configured_mode"] == "single"

    scheduler.settings.open_click_mode = "pair"
    await scheduler._execute_order_lifecycle(pair_order)
    assert seen[-1] is not None and len(seen[-1]) == 2
    assert seen[-1][1] - seen[-1][0] == timedelta(milliseconds=40.25)
    fresh_summary = _summary(scheduler, order.user_id, "pair-open")
    fresh_clicks = [datetime.fromisoformat(item) for item in fresh_summary["open_click_at"]]
    scheduled = datetime.fromisoformat(fresh_summary["scheduled_at"])
    assert fresh_summary["open_click_fresh"] is True
    assert fresh_summary["open_click_mode"] == "pair"
    assert fresh_summary["open_click_configured_mode"] == "pair"
    assert fresh_summary["open_click_fallback_reason"] is None
    assert fresh_summary["open_click_rtt_ms"] == 40.25
    assert fresh_summary["open_click_one_way_ms"] == 20.125
    assert fresh_summary["open_click_sample_at"] == sampled_at.isoformat()
    assert fresh_summary["scheduled_at"] == open_at.isoformat()
    assert fresh_clicks[1] - fresh_clicks[0] == timedelta(milliseconds=40.25)
    assert fresh_clicks[0] == scheduled - timedelta(milliseconds=120.125)
    assert fresh_summary["open_click_center_reason"] == "applied"

    # Defense-in-depth: retry_max_attempts=1 caps an opening pair at one click,
    # retry_max_attempts=2 sends the pair, and retry_max_attempts=3 adds a 350ms retry.
    t1 = datetime.fromisoformat("2026-12-15T08:44:59.960+03:30")
    t2 = t1 + timedelta(milliseconds=80)
    late = performance_click_targets(
        (t1, t2),
        wall_now=t1 + timedelta(milliseconds=25),
        perf_now_ms=1000.0,
    )
    assert late[1] - late[0] == pytest.approx(80)
    assert late[0] == pytest.approx(1000)

    wall = {"now": t1}
    real_sleep = asyncio.sleep

    def fake_now() -> datetime:
        return wall["now"]

    async def fake_sleep(seconds: float) -> None:
        wall["now"] += timedelta(seconds=seconds)
        await real_sleep(0)

    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", fake_now)
    monkeypatch.setattr("lithium_easytrader.adapter.asyncio.sleep", fake_sleep)
    state = {"evals": 0, "clicks": 0, "gap": 0.0}

    async def page_eval(script, arg=None):
        _ = (script, arg)
        return 5_000.0

    async def loc_eval(script, delays):
        _ = script
        state["evals"] += 1
        if len(delays) >= 2:
            state["gap"] = delays[1] - delays[0]
        wall["now"] += timedelta(milliseconds=delays[-1])
        origin = 5_000.0
        return {
            "origin": origin,
            "resolved_at": origin + delays[-1],
            "events": [
                {
                    "started": origin + delay,
                    "completed": origin + delay,
                    "dispatched": True,
                    "disabled": False,
                    "connected": True,
                    "error": None,
                }
                for delay in delays
            ],
        }

    async def extra_click(**kwargs):
        _ = kwargs
        state["clicks"] += 1

    class BracketProbe(EasyTraderAdapter):
        def __init__(self, path: Path) -> None:
            super().__init__(SelectorsConfig(confirm_wait_ms=500), path)
            self.locator = SimpleNamespace(click=extra_click, evaluate=loc_eval)

        async def _resolve_submit_locator(self, *args, **kwargs):
            return self.locator

        async def _poll_submission_outcome(self, page, **kwargs):
            _ = (page, kwargs)
            return "UNKNOWN", "", ""

        async def _capture_screenshot(self, *args):
            return None

        async def _mark_visible_indicators(self, *args):
            return None

    class _Page:
        async def evaluate(self, script, arg=None):
            return await page_eval(script, arg)

    probe = BracketProbe(tmp_path)
    page = _Page()
    ticket = SimpleNamespace(user_id=1, order_key="bracket")
    prepared = PrewarmResult(None, "#send", probe.locator, outcome_ready=True)

    async def allow() -> bool:
        return True

    one = await probe.execute_prepared_order(
        page,
        ticket,
        effective_dry_run=False,
        prepared=prepared,
        first_dispatch_guard=allow,
        retry_max_attempts=1,
        retry_window_ms=5000,
        retry_interval_ms=350,
        initial_click_at=(t1, t2),
    )
    assert state["evals"] == 1
    assert state["clicks"] == 0
    assert one.attempts == 1
    one_starts = [
        datetime.fromisoformat(call.started_at)
        for timing in one.attempt_timings
        for call in timing.click_calls
    ]
    assert len(one_starts) == 1

    state["evals"] = 0
    state["clicks"] = 0
    state["gap"] = 0.0
    wall["now"] = t1
    two = await probe.execute_prepared_order(
        page,
        ticket,
        effective_dry_run=False,
        prepared=prepared,
        first_dispatch_guard=allow,
        retry_max_attempts=2,
        retry_window_ms=5000,
        retry_interval_ms=350,
        initial_click_at=(t1, t2),
    )
    assert state["evals"] == 1
    assert state["clicks"] == 0
    assert two.attempts == 2
    two_starts = [
        datetime.fromisoformat(call.started_at)
        for timing in two.attempt_timings
        for call in timing.click_calls
    ]
    assert len(two_starts) == 2
    assert two_starts[1] - two_starts[0] == timedelta(milliseconds=80)

    state["evals"] = 0
    state["clicks"] = 0
    state["gap"] = 0.0
    wall["now"] = t1
    outcome = await probe.execute_prepared_order(
        page,
        ticket,
        effective_dry_run=False,
        prepared=prepared,
        first_dispatch_guard=allow,
        retry_max_attempts=3,
        retry_window_ms=5000,
        retry_interval_ms=350,
        initial_click_at=(t1, t2),
    )
    assert state["evals"] == 1
    assert state["gap"] == pytest.approx(80)
    assert state["clicks"] == 1
    starts = [
        datetime.fromisoformat(call.started_at)
        for timing in outcome.attempt_timings
        for call in timing.click_calls
    ]
    assert len(starts) == 3
    assert starts[1] - starts[0] == timedelta(milliseconds=80)
    later_ms = (starts[2] - starts[1]).total_seconds() * 1000
    assert 300 <= later_ms <= 350


async def test_open_edge_batch_does_not_block_and_retries_once(tmp_path, monkeypatch, caplog):
    import logging

    scheduler, _order = first_submit_fixture(tmp_path)
    scheduler.settings.broker_clock_sync_enabled = True
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(_url, *, sample_second_edge=False):
        assert sample_second_edge is True
        started.set()
        await release.wait()
        return BrokerClockStatus(None, None, "unavailable", now_tehran().isoformat(), None)

    monkeypatch.setattr("lithium_easytrader.scheduler.measure_broker_clock_offset", slow)
    future = now_tehran() + timedelta(seconds=90)
    scheduler._schedule_open_edge(future, now_tehran())
    await asyncio.wait_for(started.wait(), timeout=1)
    task = scheduler._open_edge_tasks[future.isoformat()]
    assert not task.done()
    release.set()
    await task

    calls = {"n": 0}

    async def fail(_url, *, sample_second_edge=False):
        calls["n"] += 1
        return BrokerClockStatus(None, None, "unavailable", now_tehran().isoformat(), None)

    monkeypatch.setattr("lithium_easytrader.scheduler.measure_broker_clock_offset", fail)
    scheduler._open_edge_attempts.clear()
    caplog.set_level(logging.WARNING, logger="lithium_easytrader.scheduler")
    other = now_tehran() + timedelta(seconds=100)
    await scheduler._maybe_sample_open_edge(other, now_tehran())
    await scheduler._maybe_sample_open_edge(other, now_tehran())
    await scheduler._maybe_sample_open_edge(other, now_tehran())
    assert calls["n"] == 10
    assert other.isoformat() not in scheduler._open_edges
    assert "Pre-open edge average unavailable" in caplog.text


async def test_pair_poll_keeps_a_later_fill(tmp_path):
    from lithium_easytrader.adapter import _PREFER_SUBMITTED

    adapter = EasyTraderAdapter(SelectorsConfig(confirm_wait_ms=500, confirm_poll_ms=20), tmp_path)

    class _Monitor:
        def __init__(self) -> None:
            self.n = 0
            self.last = OutcomeEvidence()

        async def read(self, *, prefer_submitted: bool = False) -> OutcomeEvidence:
            _ = prefer_submitted
            self.n += 1
            if self.n == 1:
                self.last = OutcomeEvidence(
                    status="FAILED", selector=".err", text="rejected", reason="fresh_indicator"
                )
            else:
                self.last = OutcomeEvidence(
                    status="SUBMITTED", selector=".ok", text="filled", reason="fresh_indicator"
                )
            return self.last

        async def wait(self, seconds: float) -> None:
            _ = seconds

    page = object()
    adapter._monitors[page] = _Monitor()
    token = _PREFER_SUBMITTED.set(True)
    try:
        status, selector, _text = await adapter._poll_submission_outcome(page)
    finally:
        _PREFER_SUBMITTED.reset(token)
    assert status == "SUBMITTED"
    assert selector == ".ok"
    adapter._monitors[page] = _Monitor()
    status, selector, _text = await adapter._poll_submission_outcome(page)
    assert status == "FAILED"
    assert selector == ".err"


async def test_pair_first_dispatch_guard_runs_after_pacing_and_aborts_cleanly(tmp_path):
    scheduler, order = first_submit_fixture(tmp_path)
    events: list[str] = []
    allowed = {"ok": True}

    async def loc_eval(script, delays):
        raise AssertionError("PAIR_CLICK_JS must not run when guard aborts")

    class GuardAdapter(EasyTraderAdapter):
        def __init__(self, path: Path) -> None:
            super().__init__(SelectorsConfig(confirm_wait_ms=500), path)
            self.locator = SimpleNamespace(evaluate=loc_eval)

        async def check_session(self, page) -> SessionCheckResult:
            _ = page
            return SessionCheckResult(True, "valid", "ok", "https://d.easytrader.ir/")

        async def prewarm_order(self, page, order_rec) -> PrewarmResult:
            _ = (page, order_rec)
            return PrewarmResult(None, "#send", self.locator, outcome_ready=True)

        async def _resolve_submit_locator(self, *args, **kwargs):
            return self.locator

        async def _capture_screenshot(self, *args):
            return None

    scheduler.adapter = GuardAdapter(tmp_path)
    order_at = order.execute_at_dt
    scheduler._open_edges[order_at.isoformat()] = OpenEdgeAverage(
        sampled_at=order_at - timedelta(seconds=60),
        offset_ms=50.0,
        rtt_ms=40.0,
    )

    @asynccontextmanager
    async def slot():
        events.append("pacing")
        allowed["ok"] = False
        yield

    async def guard() -> bool:
        events.append("guard")
        return allowed["ok"]

    outcome = await scheduler.adapter.execute_prepared_order(
        object(),
        order,
        effective_dry_run=False,
        prepared=PrewarmResult(None, "#send", scheduler.adapter.locator, outcome_ready=True),
        acquire_submit_slot=slot,
        first_dispatch_guard=guard,
        initial_click_at=(
            order_at - timedelta(milliseconds=20),
            order_at + timedelta(milliseconds=20),
        ),
    )
    assert events == ["pacing", "guard"]
    assert outcome.status == "FAILED"
    assert outcome.attempts == 0
    assert len(outcome.attempt_timings) == 1
    assert outcome.attempt_timings[0].reason == "first_dispatch_aborted"
    assert outcome.attempt_timings[0].outcome == "FAILED"


async def test_pair_centered_preserves_unclamped_request_and_attempt_outcomes(tmp_path):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "pair"
    scheduler.settings.max_broker_clock_compensation_ms = 300
    recorded_timings: list[AttemptTiming] = []

    class PairSummaryAdapter(EasyTraderAdapter):
        def __init__(self, path: Path) -> None:
            super().__init__(SelectorsConfig(confirm_wait_ms=500), path)
            self.locator = SimpleNamespace(evaluate=self._loc_eval)

        async def _loc_eval(self, script, delays):
            _ = script
            origin = 1000.0
            return {
                "origin": origin,
                "resolved_at": origin + delays[1],
                "events": [
                    {
                        "started": origin + delays[0],
                        "completed": origin + delays[0],
                        "dispatched": True,
                        "disabled": False,
                        "connected": True,
                        "error": None,
                    },
                    {
                        "started": origin + delays[1],
                        "completed": origin + delays[1],
                        "dispatched": True,
                        "disabled": False,
                        "connected": True,
                        "error": None,
                    },
                ],
            }

        async def check_session(self, page) -> SessionCheckResult:
            _ = page
            return SessionCheckResult(True, "valid", "ok", "https://d.easytrader.ir/")

        async def prewarm_order(self, page, order_rec) -> PrewarmResult:
            _ = (page, order_rec)
            return PrewarmResult(None, "#send", self.locator, outcome_ready=True)

        async def _resolve_submit_locator(self, *args, **kwargs):
            return self.locator

        async def _poll_submission_outcome(self, page, **kwargs):
            _ = (page, kwargs)
            return "SUBMITTED", ".ok", "filled"

        async def _capture_screenshot(self, *args):
            return None

        async def execute_prepared_order(self, *args, **kwargs):
            out = await super().execute_prepared_order(*args, **kwargs)
            recorded_timings.extend(out.attempt_timings)
            return out

    scheduler.adapter = PairSummaryAdapter(tmp_path)
    open_at = order.execute_at_dt
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="pair-host",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            ),
            OrderInput(
                order_id="pair-comp",
                symbol="شستا",
                side="buy",
                quantity=1,
                price=100,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            ),
        ],
        default_max_order_value=1_000_000,
    )
    pair_host = scheduler.ledger.get_order(order.user_id, "pair-host")
    pair_comp = scheduler.ledger.get_order(order.user_id, "pair-comp")
    assert pair_host is not None and pair_comp is not None

    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=5000.0,
        rtt_ms=40.0,
    )

    scheduler.settings.compensate_broker_clock_offset = False
    await scheduler._execute_order_lifecycle(pair_host)
    summary_host = _summary(scheduler, order.user_id, "pair-host")
    assert summary_host["clock_compensation"]["reason"] == "disabled"
    assert summary_host["clock_compensation"]["applied_ms"] == 0.0
    assert summary_host["effective_target_at"] == open_at.isoformat()
    assert summary_host["open_click_center_reason"] == "host_clock"
    assert summary_host["open_click_mode"] == "pair"
    assert "opening pair stays on the host clock" in summary_host["clock_compensation"]["warning"]
    assert len(recorded_timings) == 2
    assert [t.outcome for t in recorded_timings] == ["SUBMITTED", "SUBMITTED"]

    recorded_timings.clear()
    scheduler.settings.compensate_broker_clock_offset = True
    await scheduler._execute_order_lifecycle(pair_comp)
    summary_comp = _summary(scheduler, order.user_id, "pair-comp")
    assert summary_comp["clock_compensation"]["requested_ms"] == 5000.0
    assert summary_comp["clock_compensation"]["clamped_ms"] == 300.0
    assert summary_comp["clock_compensation"]["applied_ms"] == 300.0
    assert summary_comp["clock_compensation"]["reason"] == "applied"
    assert (
        summary_comp["effective_target_at"] == (open_at - timedelta(milliseconds=300)).isoformat()
    )
    assert summary_comp["open_click_mode"] == "pair"
    assert len(recorded_timings) == 2
    assert [t.outcome for t in recorded_timings] == ["SUBMITTED", "SUBMITTED"]


async def test_open_edge_high_rtt_falls_back_to_single_click(tmp_path):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "pair"
    open_at = order.execute_at_dt
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="high-rtt",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    high_rtt_order = scheduler.ledger.get_order(order.user_id, "high-rtt")
    assert high_rtt_order is not None
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=400.0,
        rtt_ms=650.0,
    )
    scheduler.settings.compensate_broker_clock_offset = False
    plan_off = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert plan_off.fresh is True
    assert plan_off.mode == "single"
    assert plan_off.fallback_reason == "open_edge_rtt_too_high"
    assert plan_off.click_at == (open_at,)
    assert plan_off.center_reason == "host_clock"
    assert plan_off.host_error_exceeds_one_way is True

    seen: list = []

    class Recording(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            seen.append(kwargs.get("initial_click_at"))
            return await super().execute_prepared_order(*args, **kwargs)

    scheduler.adapter = Recording()
    await scheduler._execute_order_lifecycle(high_rtt_order)
    assert seen[-1] is None
    summary = _summary(scheduler, order.user_id, "high-rtt")
    assert summary["open_click_fresh"] is True
    assert summary["open_click_mode"] == "single"
    assert summary["open_click_fallback_reason"] == "open_edge_rtt_too_high"
    assert "open_edge_rtt_too_high" in summary["clock_compensation"]["warning"]
    assert "host offset exceeds one-way" in summary["clock_compensation"]["warning"]

    scheduler.settings.compensate_broker_clock_offset = True
    plan_on = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert plan_on.fresh is True
    assert plan_on.mode == "single"
    assert plan_on.fallback_reason == "open_edge_rtt_too_high"
    assert plan_on.click_at == (open_at - timedelta(milliseconds=400),)
    assert plan_on.center_reason == "applied"


async def test_execute_lifecycle_awaits_inflight_open_edge_task(tmp_path, monkeypatch):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "pair"
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.max_broker_clock_compensation_ms = 500
    now = now_tehran()
    open_at = now + timedelta(seconds=25)
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="inflight-edge",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    live_order = scheduler.ledger.get_order(order.user_id, "inflight-edge")
    assert live_order is not None

    ready = asyncio.Event()

    async def fake_measure(_url, *, sample_second_edge=False):
        _ = sample_second_edge
        await ready.wait()
        return BrokerClockStatus(60.0, 40.0, "http-date-edge", now_tehran().isoformat(), None)

    monkeypatch.setattr("lithium_easytrader.scheduler.measure_broker_clock_offset", fake_measure)
    seen: list = []

    class Recording(FakeAdapter):
        async def prewarm_order(self, page, order_rec):
            ready.set()
            return await super().prewarm_order(page, order_rec)

        async def execute_prepared_order(self, *args, **kwargs):
            seen.append(kwargs.get("initial_click_at"))
            return await super().execute_prepared_order(*args, **kwargs)

    scheduler.adapter = Recording()
    # Keep pre-dispatch wait short by stopping just before trigger after checking click_at;
    # wait only ~0.05s by replacing _precision_wait_until once dispatch_at is reached.
    monkeypatch.setattr(scheduler, "_precision_wait_until", lambda _dt: asyncio.sleep(0))
    scheduler._schedule_open_edge(live_order.execute_at_dt, now)
    await scheduler._execute_order_lifecycle(live_order)
    assert seen[-1] is not None and len(seen[-1]) == 2



async def test_run_loop_skips_open_edge_for_kill_switch_and_prunes_stale_edges(
    tmp_path, monkeypatch
):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.prewarm_seconds = 10
    scheduler.settings.precheck_seconds = 30
    calls = {"n": 0}

    async def fake_measure(_url, *, sample_second_edge=False):
        _ = sample_second_edge
        calls["n"] += 1
        return BrokerClockStatus(0.0, 20.0, "http-date-edge", now_tehran().isoformat(), None)

    monkeypatch.setattr("lithium_easytrader.scheduler.measure_broker_clock_offset", fake_measure)
    scheduler.ledger.set_kill_switch(order.user_id, True)
    future = now_tehran() + timedelta(seconds=90)
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="killed-order",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=future,
                dry_run=False,
            )
        ],
        default_max_order_value=1_000_000,
    )
    scheduler.start()
    try:
        await asyncio.sleep(0.15)
        assert calls["n"] == 0
        assert scheduler._open_edge_tasks == {}
    finally:
        await scheduler.stop()

    now = now_tehran()
    stale_key = (now - timedelta(seconds=120)).isoformat()
    fresh_key = (now + timedelta(seconds=120)).isoformat()
    running_key = (now - timedelta(seconds=120, microseconds=1)).isoformat()

    done_task = asyncio.create_task(asyncio.sleep(0))
    await done_task
    gate = asyncio.Event()
    running_task = asyncio.create_task(gate.wait())
    try:
        scheduler._open_edges[stale_key] = OpenEdgeAverage(now, 10.0, 20.0)
        scheduler._open_edge_attempts[stale_key] = 1
        scheduler._open_edge_tasks[stale_key] = done_task
        scheduler._open_edges[fresh_key] = OpenEdgeAverage(now, 10.0, 20.0)
        scheduler._open_edge_attempts[fresh_key] = 1
        scheduler._open_edge_tasks[running_key] = running_task

        scheduler._prune_open_edges(now)
        assert stale_key not in scheduler._open_edges
        assert stale_key not in scheduler._open_edge_attempts
        assert stale_key not in scheduler._open_edge_tasks
        assert fresh_key in scheduler._open_edges
        assert running_key in scheduler._open_edge_tasks
    finally:
        gate.set()
        await running_task


def test_average_edge_samples_filters_offset_and_invalid_rtts():
    assert average_edge_samples([(100.0, 0.0), (100.0, -5.0), (100.0, float("nan"))]) is None
    assert average_edge_samples([(100.0, 40.0), (100.0, float("inf"))]) is None
    assert average_edge_samples(
        [(100.0, 40.0), (102.0, 42.0), (98.0, 38.0), (700.0, 41.0)]
    ) == (100.0, 40.0)


async def test_open_click_mode_in_page_arms_single_click_and_respects_compensation(
    tmp_path, monkeypatch
):
    """in_page mode arms a single in-page click and still respects compensation."""
    from lithium_easytrader.scheduler import OPEN_CLICK_ARM_LEAD_MS

    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.max_broker_clock_compensation_ms = 500

    open_at = order.execute_at_dt
    no_edge_plan = scheduler._plan_open_clicks(open_at, retry_max_attempts=1)
    assert no_edge_plan.fresh is False
    assert no_edge_plan.mode == "in_page"
    assert no_edge_plan.click_at == (open_at,)
    assert no_edge_plan.fallback_reason is None

    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=100.0,
        rtt_ms=40.0,
    )

    seen_clicks: list = []
    waited: list[datetime] = []

    class Recording(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            seen_clicks.append(kwargs.get("initial_click_at"))
            return await super().execute_prepared_order(*args, **kwargs)

    async def record_wait(dt: datetime) -> None:
        waited.append(dt)

    scheduler.adapter = Recording()
    monkeypatch.setattr(scheduler, "_precision_wait_until", record_wait)

    # With compensation off, single in-page click stays on host clock.
    scheduler.settings.compensate_broker_clock_offset = False
    plan_off = scheduler._plan_open_clicks(open_at, retry_max_attempts=1)
    assert plan_off.fresh is True
    assert plan_off.mode == "in_page"
    assert plan_off.center_reason == "host_clock"
    assert plan_off.click_at == (open_at,)
    await scheduler._execute_order_lifecycle(order)
    assert seen_clicks[-1] == (open_at,)
    assert waited[0] == open_at - timedelta(milliseconds=OPEN_CLICK_ARM_LEAD_MS)
    sum_off = _summary(scheduler, order.user_id, order.order_key)
    assert sum_off["open_click_mode"] == "in_page"
    assert sum_off["open_click_configured_mode"] == "in_page"
    assert sum_off["open_click_fallback_reason"] is None
    assert sum_off["effective_target_at"] == open_at.isoformat()

    # With compensation on, single in-page click shifts by clamped offset.
    waited.clear()
    scheduler.settings.compensate_broker_clock_offset = True
    shifted = open_at - timedelta(milliseconds=100)
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="in-page-comp",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=open_at,
                dry_run=False,
            )
        ],
        default_max_order_value=1_000_000,
    )
    comp_order = scheduler.ledger.get_order(order.user_id, "in-page-comp")
    assert comp_order is not None
    await scheduler._execute_order_lifecycle(comp_order)
    assert seen_clicks[-1] == (shifted,)
    assert waited[0] == shifted - timedelta(milliseconds=OPEN_CLICK_ARM_LEAD_MS)
    sum_on = _summary(scheduler, order.user_id, "in-page-comp")
    assert sum_on["open_click_mode"] == "in_page"
    assert sum_on["open_click_center_reason"] == "applied"
    assert sum_on["effective_target_at"] == shifted.isoformat()


async def test_open_click_pair_reconciles_retry_max_attempts_at_claim(tmp_path, monkeypatch):
    """If retry_max_attempts drops to 1 at claim, collapse pair and wait for center_at."""
    from lithium_easytrader.scheduler import OPEN_CLICK_ARM_LEAD_MS

    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "pair"
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.compensate_broker_clock_offset = True
    scheduler.settings.max_broker_clock_compensation_ms = 500

    open_at = order.execute_at_dt
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="pair-reconcile",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    pair_order = scheduler.ledger.get_order(order.user_id, "pair-reconcile")
    assert pair_order is not None
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=100.0,
        rtt_ms=40.0,
    )
    center_at = open_at - timedelta(milliseconds=100)

    original_claim = scheduler.ledger.try_claim_at_trigger

    def claim_downgrade(uid, okey):
        claimed, latest, code = original_claim(uid, okey)
        return claimed, replace(latest, retry_max_attempts=1), code

    monkeypatch.setattr(scheduler.ledger, "try_claim_at_trigger", claim_downgrade)

    waited: list[datetime] = []

    async def record_wait(dt: datetime) -> None:
        waited.append(dt)

    monkeypatch.setattr(scheduler, "_precision_wait_until", record_wait)
    wall_now = center_at
    monkeypatch.setattr("lithium_easytrader.scheduler.now_tehran", lambda: wall_now)

    captured: dict = {}

    class Recording(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            captured["initial_click_at"] = kwargs.get("initial_click_at")
            captured["retry_max_attempts"] = kwargs.get("retry_max_attempts")
            return await super().execute_prepared_order(*args, **kwargs)

    scheduler.adapter = Recording()
    await scheduler._execute_order_lifecycle(pair_order)

    assert waited[0] == center_at - timedelta(milliseconds=20 + OPEN_CLICK_ARM_LEAD_MS)
    assert waited[1] == center_at
    assert captured["initial_click_at"] is None
    assert captured["retry_max_attempts"] == 1
    summary = _summary(scheduler, pair_order.user_id, "pair-reconcile")
    assert summary["open_click_mode"] == "single"
    assert summary["open_click_configured_mode"] == "pair"
    assert summary["open_click_fallback_reason"] == "retry_max_attempts_below_two"
    assert summary["open_click_at"] == [center_at.isoformat()]
    assert "open_click_pair_requires_two_attempts" in summary["clock_compensation"]["warning"]


async def test_audit_logs_include_edge_average_and_enriched_summary(tmp_path, monkeypatch):
    """Pre-open edge averages and summary logs include full self-contained diagnostics."""
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "pair"
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.compensate_broker_clock_offset = True
    scheduler.settings.max_broker_clock_compensation_ms = 500

    readings = [(100.0, 40.0), (102.0, 42.0), (98.0, 38.0), (100.0, 40.0), (100.0, 900.0)]
    idx = {"n": 0}

    async def fake_measure(_url, *, sample_second_edge=False):
        _ = sample_second_edge
        offset_ms, rtt_ms = readings[idx["n"]]
        idx["n"] += 1
        return BrokerClockStatus(
            offset_ms, rtt_ms, "http-date-edge", now_tehran().isoformat(), None
        )

    monkeypatch.setattr("lithium_easytrader.scheduler.measure_broker_clock_offset", fake_measure)
    now = now_tehran()
    future = now + timedelta(seconds=90)
    await scheduler._maybe_sample_open_edge(future, now)

    edge_log = next(
        a for a in scheduler.ledger.list_audit_logs() if a.event == "open_edge_average_ready"
    )
    edge_details = json.loads(edge_log.details_json)
    assert edge_details["probes_attempted"] == 5
    assert edge_details["probes_valid"] == 5
    assert edge_details["probes_kept"] == 4
    assert edge_details["probes_dropped"] == 1
    assert len(edge_details["samples"]) == 5
    assert edge_details["offset_ms"] == 100.0
    assert edge_details["rtt_ms"] == 40.0
    assert edge_details["one_way_ms"] == 20.0

    # Schedule an immediately runnable order sharing pre-warmed timing metadata.
    open_at = order.execute_at_dt
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=50.0,
        rtt_ms=40.0,
    )
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="summary-enriched",
                symbol="فولاد",
                side="buy",
                quantity=25,
                price=4500,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    enriched_order = scheduler.ledger.get_order(order.user_id, "summary-enriched")
    assert enriched_order is not None

    class EnrichedAdapter(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            _ = (args, kwargs)
            t1_iso = open_at.isoformat()
            t2_iso = (open_at + timedelta(milliseconds=40)).isoformat()
            return SubmitOutcome(
                status="SUBMITTED",
                detail="Order submitted",
                screenshot_name="shot.png",
                attempts=2,
                attempt_timings=(
                    AttemptTiming(
                        1,
                        t1_iso,
                        350,
                        0,
                        500,
                        outcome="SUBMITTED",
                        click_calls=[
                            ClickTiming(
                                t1_iso, 0.0, None, t1_iso, 1.0, "RETURNED", "in_page_js", False
                            )
                        ],
                    ),
                    AttemptTiming(
                        2,
                        t2_iso,
                        350,
                        0,
                        500,
                        outcome="SUBMITTED",
                        click_calls=[
                            ClickTiming(
                                t2_iso, 40.0, 40.0, t2_iso, 1.0, "RETURNED", "in_page_js", False
                            )
                        ],
                    ),
                ),
                http_responses=({"method": "POST", "path": "/api/orders", "status": 200},),
            )

    scheduler.adapter = EnrichedAdapter()
    await scheduler._execute_order_lifecycle(enriched_order)
    summary = _summary(scheduler, order.user_id, "summary-enriched")
    assert summary["symbol"] == "فولاد"
    assert summary["side"] == "buy"
    assert summary["quantity"] == 25
    assert summary["price"] == 4500
    assert summary["dry_run"] is False
    assert summary["retry_max_attempts"] == 2
    assert summary["submit_attempts"] == 2
    assert summary["result_screenshot"] == "shot.png"
    assert isinstance(summary["trigger_drift_ms"], float)
    assert isinstance(summary["exec_duration_ms"], float)
    assert len(summary["click_starts_at"]) == 2
    assert summary["click_gaps_ms"] == [40.0]
    assert summary["http_responses"] == [{"method": "POST", "path": "/api/orders", "status": 200}]


async def test_scheduler_oms_server_time_open_edge_and_prewarm_audit(tmp_path, monkeypatch):
    """Pre-open OMS server-time samples propagate source='oms-server-time' & prewarm logs."""
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.broker_server_time_url = "https://mock-st.local/easy/api/account/server-time"
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.compensate_broker_clock_offset = True
    scheduler.settings.max_broker_clock_compensation_ms = 500

    readings = [(110.0, 18.0), (114.0, 20.0), (112.0, 19.0), (114.0, 19.0), (110.0, 900.0)]
    calls: list[dict] = []

    async def fake_measure(url, *, sample_second_edge=False, server_time_url=None):
        calls.append({"url": url, "edge": sample_second_edge, "st_url": server_time_url})
        offset_ms, rtt_ms = readings[len(calls) - 1]
        return BrokerClockStatus(
            offset_ms, rtt_ms, "oms-server-time", now_tehran().isoformat(), None
        )

    monkeypatch.setattr("lithium_easytrader.scheduler.measure_broker_clock_offset", fake_measure)
    now = now_tehran()
    future = now + timedelta(seconds=90)
    await scheduler._maybe_sample_open_edge(future, now)

    assert len(calls) == 5
    assert all(c["st_url"] == scheduler.settings.broker_server_time_url for c in calls)
    edge = scheduler._open_edges[future.isoformat()]
    assert edge.source == "oms-server-time"

    edge_log = next(
        a for a in scheduler.ledger.list_audit_logs() if a.event == "open_edge_average_ready"
    )
    edge_details = json.loads(edge_log.details_json)
    assert edge_details["source"] == "oms-server-time"
    assert edge_details["offset_ms"] == 112.5

    resolved_details: dict = {}
    scheduler._resolve_effective_target(future, resolved_details)
    assert resolved_details["source"] == "oms-server-time"
    assert resolved_details["applied_ms"] == 112.5

    class PrewarmTimeAdapter(FakeAdapter):
        async def prewarm_order(self, page, order_arg):
            _ = (page, order_arg)
            return PrewarmResult(
                screenshot_name="pw.png",
                submit_selector="#send",
                outcome_ready=True,
                oms_server_time={"status": 200, "diff_ms": 112.0, "server_timestamp_ms": 123456789},
            )

    scheduler.adapter = PrewarmTimeAdapter()
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="prewarm-st",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=now + timedelta(seconds=1),
                dry_run=True,
            )
        ],
        default_max_order_value=1_000_000,
    )
    pw_order = scheduler.ledger.get_order(order.user_id, "prewarm-st")
    assert pw_order is not None
    await scheduler._execute_order_lifecycle(pw_order)
    pw_log = next(
        a
        for a in scheduler.ledger.list_audit_logs()
        if a.order_key == "prewarm-st" and a.event == "order_prewarmed"
    )
    pw_details = json.loads(pw_log.details_json)
    assert pw_details["oms_server_time"] == {
        "status": 200,
        "diff_ms": 112.0,
        "server_timestamp_ms": 123456789,
    }


