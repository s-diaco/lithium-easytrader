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
)
from lithium_easytrader.auth import hash_password
from lithium_easytrader.config import OrderInput, SelectorsConfig, Settings
from lithium_easytrader.ledger import Ledger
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
        use_direct_fetch: bool = False,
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
            use_direct_fetch,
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

    target = now_tehran() + timedelta(seconds=0.6)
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
    scheduler.settings.open_click_mode = "single"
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
    scheduler.settings.open_click_mode = "single"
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


async def test_open_click_planning_and_in_page_retry_cadence(tmp_path, monkeypatch):
    """Pre-open average sets clock compensation; single in_page click retries on 350ms cadence."""
    cluster = [(100.0, 40.0), (100.0, 42.0), (100.0, 38.0), (100.0, 41.0), (100.0, 800.0)]
    assert average_edge_samples(cluster) == (100.0, 40.25)
    assert average_edge_samples([(100.0, 40.0), (100.0, 800.0)]) is None

    scheduler, order = first_submit_fixture(tmp_path)
    assert order is not None
    scheduler.settings.open_click_mode = "in_page"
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
                order_id="in-page-open",
                symbol="INPAGE",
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
    in_page_order = scheduler.ledger.get_order(order.user_id, "in-page-open")
    assert stale_order is not None and in_page_order is not None
    open_at = order.execute_at_dt
    # A fresh manual Probe must not shift opening clicks.
    scheduler.ledger.set_broker_clock_status(
        BrokerClockStatus(100.0, 800.0, "http-date-edge", now_tehran().isoformat(), None)
    )
    manual = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert manual.fresh is False
    assert manual.mode == "in_page"
    assert manual.fallback_reason is None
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
    assert collected.mode == "in_page"
    assert collected.rtt_ms == 40.25
    assert collected.click_at == (future - timedelta(milliseconds=100),)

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

    scheduler.settings.open_click_mode = "single"
    single_plan = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert single_plan.fresh is True
    assert single_plan.mode == "single"
    assert single_plan.fallback_reason is None
    assert single_plan.click_at == (center,)

    # Compensation off keeps the single click on the host clock.
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.compensate_broker_clock_offset = False
    host_plan = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert host_plan.fresh is True
    assert host_plan.mode == "in_page"
    assert host_plan.center_reason == "host_clock"
    assert host_plan.center_at == open_at
    assert host_plan.host_error_exceeds_one_way is True
    assert host_plan.click_at == (open_at,)

    scheduler.settings.compensate_broker_clock_offset = True
    fresh_plan = scheduler._plan_open_clicks(open_at, retry_max_attempts=2)
    assert fresh_plan.fresh is True
    assert fresh_plan.mode == "in_page"
    assert fresh_plan.center_reason == "applied"
    assert fresh_plan.one_way_ms == 20.125
    assert fresh_plan.rtt_ms == 40.25
    assert fresh_plan.sample_at == sampled_at.isoformat()
    assert fresh_plan.click_at == (center,)

    seen: list = []

    class Recording(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            seen.append(kwargs.get("initial_click_at"))
            return await super().execute_prepared_order(*args, **kwargs)

    scheduler.adapter = Recording()
    scheduler._open_edges.pop(open_at.isoformat(), None)
    await scheduler._execute_order_lifecycle(stale_order)
    assert seen[-1] == open_at
    stale_summary = _summary(scheduler, order.user_id, "stale-open")
    assert stale_summary["open_click_fresh"] is False
    assert stale_summary["open_click_mode"] == "in_page"
    assert stale_summary["open_click_fallback_reason"] is None
    assert stale_summary["open_click_at"] == [open_at.isoformat()]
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

    scheduler.settings.open_click_mode = "in_page"
    await scheduler._execute_order_lifecycle(in_page_order)
    assert seen[-1] == center
    fresh_summary = _summary(scheduler, order.user_id, "in-page-open")
    fresh_clicks = [datetime.fromisoformat(item) for item in fresh_summary["open_click_at"]]
    scheduled = datetime.fromisoformat(fresh_summary["scheduled_at"])
    assert fresh_summary["open_click_fresh"] is True
    assert fresh_summary["open_click_mode"] == "in_page"
    assert fresh_summary["open_click_configured_mode"] == "in_page"
    assert fresh_summary["open_click_fallback_reason"] is None
    assert fresh_summary["open_click_rtt_ms"] == 40.25
    assert fresh_summary["open_click_one_way_ms"] == 20.125
    assert fresh_summary["open_click_sample_at"] == sampled_at.isoformat()
    assert fresh_summary["scheduled_at"] == open_at.isoformat()
    assert fresh_clicks == [scheduled - timedelta(milliseconds=100)]
    assert fresh_summary["open_click_center_reason"] == "applied"

    # retry_max_attempts=1 fires once in-page; retry_max_attempts=2 adds a 350ms retry.
    t1 = datetime.fromisoformat("2026-12-15T08:44:59.960+03:30")
    wall = {"now": t1 - timedelta(milliseconds=20)}
    real_sleep = asyncio.sleep

    def fake_now() -> datetime:
        return wall["now"]

    async def fake_sleep(seconds: float) -> None:
        wall["now"] += timedelta(seconds=seconds)
        await real_sleep(0)

    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", fake_now)
    monkeypatch.setattr("lithium_easytrader.adapter.asyncio.sleep", fake_sleep)
    state = {"evals": 0, "clicks": 0, "target_epoch_ms": None}

    async def loc_eval(script, target_epoch_ms):
        _ = script
        state["evals"] += 1
        state["target_epoch_ms"] = target_epoch_ms
        delay_ms = max(0.0, target_epoch_ms - wall["now"].timestamp() * 1000.0)
        wall["now"] += timedelta(milliseconds=delay_ms)
        origin = 5_000.0
        return {
            "origin": origin,
            "resolved_at": origin + delay_ms,
            "event": {
                "started": origin + delay_ms,
                "completed": origin + delay_ms,
                "dispatched": True,
                "disabled": False,
                "connected": True,
                "error": None,
            },
        }

    async def extra_click(**kwargs):
        _ = kwargs
        state["clicks"] += 1

    class SingleInPageProbe(EasyTraderAdapter):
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

    probe = SingleInPageProbe(tmp_path)
    page = object()
    ticket = SimpleNamespace(user_id=1, order_key="single-in-page-retry")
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
        initial_click_at=t1,
    )
    assert state["evals"] == 1
    assert state["clicks"] == 0
    assert state["target_epoch_ms"] == pytest.approx(t1.timestamp() * 1000.0)
    assert one.attempts == 1

    state["evals"] = 0
    state["clicks"] = 0
    wall["now"] = t1 - timedelta(milliseconds=20)
    two = await probe.execute_prepared_order(
        page,
        ticket,
        effective_dry_run=False,
        prepared=prepared,
        first_dispatch_guard=allow,
        retry_max_attempts=2,
        retry_window_ms=5000,
        retry_interval_ms=350,
        initial_click_at=t1,
    )
    assert state["evals"] == 1
    assert state["clicks"] == 1
    assert two.attempts == 2
    starts = [
        datetime.fromisoformat(call.started_at)
        for timing in two.attempt_timings
        for call in timing.click_calls
    ]
    assert len(starts) == 2
    later_ms = (starts[1] - starts[0]).total_seconds() * 1000
    assert 340 <= later_ms <= 360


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


async def test_in_page_first_dispatch_guard_runs_after_pacing_and_aborts_cleanly(tmp_path):
    scheduler, order = first_submit_fixture(tmp_path)
    events: list[str] = []
    allowed = {"ok": True}

    async def loc_eval(script, target_epoch_ms):
        raise AssertionError("IN_PAGE_CLICK_JS must not run when guard aborts")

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
        initial_click_at=order_at,
    )
    assert events == ["pacing", "guard"]
    assert outcome.status == "FAILED"
    assert outcome.attempts == 0
    assert len(outcome.attempt_timings) == 1
    assert outcome.attempt_timings[0].reason == "first_dispatch_aborted"
    assert outcome.attempt_timings[0].outcome == "FAILED"


async def test_in_page_clock_comp_preserves_unclamped_request_and_attempt_outcomes(tmp_path):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.max_broker_clock_compensation_ms = 300
    recorded_timings: list[AttemptTiming] = []

    class InPageSummaryAdapter(EasyTraderAdapter):
        def __init__(self, path: Path) -> None:
            super().__init__(SelectorsConfig(confirm_wait_ms=500), path)
            self.locator = SimpleNamespace(evaluate=self._loc_eval)

        async def _loc_eval(self, script, target_epoch_ms):
            _ = (script, target_epoch_ms)
            origin = 1000.0
            return {
                "origin": origin,
                "resolved_at": origin,
                "event": {
                    "started": origin,
                    "completed": origin,
                    "dispatched": True,
                    "disabled": False,
                    "connected": True,
                    "error": None,
                },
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

    scheduler.adapter = InPageSummaryAdapter(tmp_path)
    open_at = order.execute_at_dt
    scheduler.ledger.import_orders(
        order.user_id,
        [
            OrderInput(
                order_id="inpage-host",
                symbol="فولاد",
                side="buy",
                quantity=1,
                price=100,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            ),
            OrderInput(
                order_id="inpage-comp",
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
    inpage_host = scheduler.ledger.get_order(order.user_id, "inpage-host")
    inpage_comp = scheduler.ledger.get_order(order.user_id, "inpage-comp")
    assert inpage_host is not None and inpage_comp is not None

    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=5000.0,
        rtt_ms=40.0,
    )

    scheduler.settings.compensate_broker_clock_offset = False
    await scheduler._execute_order_lifecycle(inpage_host)
    summary_host = _summary(scheduler, order.user_id, "inpage-host")
    assert summary_host["clock_compensation"]["reason"] == "disabled"
    assert summary_host["clock_compensation"]["applied_ms"] == 0.0
    assert summary_host["effective_target_at"] == open_at.isoformat()
    assert summary_host["open_click_center_reason"] == "host_clock"
    assert summary_host["open_click_mode"] == "in_page"
    assert "single click stays on the host clock" in summary_host["clock_compensation"]["warning"]
    assert len(recorded_timings) == 1
    assert recorded_timings[0].outcome == "SUBMITTED"

    recorded_timings.clear()
    scheduler.settings.compensate_broker_clock_offset = True
    await scheduler._execute_order_lifecycle(inpage_comp)
    summary_comp = _summary(scheduler, order.user_id, "inpage-comp")
    assert summary_comp["clock_compensation"]["requested_ms"] == 5000.0
    assert summary_comp["clock_compensation"]["clamped_ms"] == 300.0
    assert summary_comp["clock_compensation"]["applied_ms"] == 300.0
    assert summary_comp["clock_compensation"]["reason"] == "applied"
    assert (
        summary_comp["effective_target_at"] == (open_at - timedelta(milliseconds=300)).isoformat()
    )
    assert summary_comp["open_click_mode"] == "in_page"
    assert len(recorded_timings) == 1
    assert recorded_timings[0].outcome == "SUBMITTED"


async def test_execute_lifecycle_awaits_inflight_open_edge_task(tmp_path, monkeypatch):
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.compensate_broker_clock_offset = True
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
    monkeypatch.setattr(scheduler, "_precision_wait_until", lambda _dt: asyncio.sleep(0))
    scheduler._schedule_open_edge(live_order.execute_at_dt, now)
    await scheduler._execute_order_lifecycle(live_order)
    assert seen[-1] == open_at - timedelta(milliseconds=60)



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

    assert OPEN_CLICK_ARM_LEAD_MS == 200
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
    assert seen_clicks[-1] == open_at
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
    assert seen_clicks[-1] == shifted
    assert waited[0] == shifted - timedelta(milliseconds=OPEN_CLICK_ARM_LEAD_MS)
    sum_on = _summary(scheduler, order.user_id, "in-page-comp")
    assert sum_on["open_click_mode"] == "in_page"
    assert sum_on["open_click_center_reason"] == "applied"
    assert sum_on["effective_target_at"] == shifted.isoformat()


async def test_audit_logs_include_edge_average_and_enriched_summary(tmp_path, monkeypatch):
    """Pre-open edge averages and summary logs include full self-contained diagnostics."""
    scheduler, order = first_submit_fixture(tmp_path)
    scheduler.settings.open_click_mode = "in_page"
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

    planned_dt = open_at - timedelta(milliseconds=50)
    click_dt = planned_dt + timedelta(milliseconds=1.5)
    rum_sent_iso = (click_dt + timedelta(milliseconds=5)).isoformat()
    order_post_sent_iso = (click_dt + timedelta(milliseconds=63.25)).isoformat()

    class EnrichedAdapter(FakeAdapter):
        async def execute_prepared_order(self, *args, **kwargs):
            _ = (args, kwargs)
            t1_iso = click_dt.isoformat()
            t2_iso = (click_dt + timedelta(milliseconds=350)).isoformat()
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
                                t1_iso, 10.0, None, t1_iso, 1.0, "RETURNED", "in_page_js", False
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
                                t2_iso, 360.0, 350.0, t2_iso, 1.0, "RETURNED", "playwright", False
                            )
                        ],
                    ),
                ),
                http_responses=(
                    {
                        "method": "POST",
                        "host": "apm.easytrader.ir",
                        "path": "/intake/v2/rum/events",
                        "sent_at": rum_sent_iso,
                        "sent_offset_ms": 15.0,
                        "status": 202,
                    },
                    {
                        "method": "POST",
                        "host": "api-mts.orbis.easytrader.ir",
                        "path": "/core/api/v2/order",
                        "sent_at": order_post_sent_iso,
                        "sent_offset_ms": 73.25,
                        "status": 200,
                    },
                ),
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
    assert summary["click_gaps_ms"] == [350.0]
    assert summary["planned_click_at"] == planned_dt.isoformat()
    assert summary["planned_click_drift_ms"] == 1.5
    assert summary["observed_order_post_sent_at"] == order_post_sent_iso
    assert summary["observed_click_to_send_ms"] == 63.25
    assert len(summary["http_responses"]) == 2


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


async def test_click_lead_planning_matrix_and_single_attempt_warning(tmp_path):
    """Lead planning applies only to in_page, composes with clock comp, and warns on 1 attempt."""
    from lithium_easytrader.scheduler import OpenClickLead

    scheduler, order = first_submit_fixture(tmp_path)
    open_at = datetime.fromisoformat("2026-12-18T08:45:00+03:30")
    scheduler.settings.open_click_lead_enabled = True
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.max_broker_clock_compensation_ms = 300
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=50.0,
        rtt_ms=10.0,
    )
    scheduler._open_click_leads[(open_at.isoformat(), order.user_id)] = OpenClickLead(
        sampled_at=open_at - timedelta(seconds=45),
        lead_ms=55.0,
        min_warm_ms=70.0,
        safety_margin_ms=15.0,
    )

    # in_page + comp off -> open_at - 55ms
    scheduler.settings.compensate_broker_clock_offset = False
    p_off = scheduler._plan_open_clicks(open_at, user_id=order.user_id)
    assert p_off.lead_fresh is True
    assert p_off.lead_ms == 55.0
    assert p_off.lead_reason == "applied"
    assert p_off.click_at == (open_at - timedelta(milliseconds=55.0),)

    # in_page + comp on (+50ms) -> open_at - 50ms - 55ms = open_at - 105ms
    scheduler.settings.compensate_broker_clock_offset = True
    p_on = scheduler._plan_open_clicks(open_at, user_id=order.user_id)
    assert p_on.click_at == (open_at - timedelta(milliseconds=105.0),)

    # single mode ignores lead
    scheduler.settings.open_click_mode = "single"
    p_single = scheduler._plan_open_clicks(open_at, user_id=order.user_id)
    assert p_single.lead_fresh is False
    assert p_single.lead_ms == 0.0
    assert p_single.lead_reason == "mode_not_in_page"
    assert p_single.click_at == (open_at - timedelta(milliseconds=50.0),)

    # Other user does not inherit user 1's cached lead
    scheduler.settings.open_click_mode = "in_page"
    p_other = scheduler._plan_open_clicks(open_at, user_id=order.user_id + 1)
    assert p_other.lead_fresh is False
    assert p_other.lead_reason == "missing_or_stale"

    # Prune removes expired click leads alongside open edges
    scheduler._prune_open_edges(open_at + timedelta(seconds=120))
    assert (open_at.isoformat(), order.user_id) not in scheduler._open_click_leads


async def test_click_lead_pre0845_gate_fail_closed_and_per_user_dedupe(tmp_path, monkeypatch):
    """Pre-08:45 sampling gates intraday orders, fails closed on bad restore/accept, and dedupes."""
    from lithium_easytrader.adapter import ClickToSendMeasurement

    scheduler, _ = first_submit_fixture(tmp_path)
    uid1 = 1
    user2 = scheduler.ledger.create_user("user2", hash_password("UserTwo123!"))
    uid2 = user2.id
    state2 = scheduler.settings.user_storage_state_path(uid2)
    state2.parent.mkdir(parents=True, exist_ok=True)
    state2.write_text('{"cookies": [], "origins": []}')

    scheduler.settings.open_click_lead_enabled = True
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.open_click_lead_safety_margin_ms = 15
    scheduler.settings.open_click_lead_max_ms = 500
    scheduler.settings.open_click_lead_guard_s = 15

    # 1) Intraday order (09:31) must never sample
    intraday_at = datetime.fromisoformat("2026-12-18T09:31:00+03:30")
    wall = {"now": intraday_at - timedelta(seconds=55)}

    async def fake_wait(dt: datetime) -> None:
        while wall["now"] < dt:
            wall["now"] = min(dt, wall["now"] + timedelta(seconds=2))
            await asyncio.sleep(0)
        await asyncio.sleep(0)

    monkeypatch.setattr("lithium_easytrader.scheduler.now_tehran", lambda: wall["now"])
    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", lambda: wall["now"])
    monkeypatch.setattr(scheduler, "_precision_wait_until", fake_wait)

    probe_calls: list[tuple[int, str, int]] = []
    exec_clicks: list[tuple[str, datetime | None]] = []

    class ProbeStubAdapter(FakeAdapter):
        def __init__(self, mode: str = "ok") -> None:
            super().__init__()
            self.mode = mode

        async def measure_click_to_send(
            self,
            page,
            order_rec,
            prepared,
            *,
            probe_price,
            **kwargs,
        ):
            _ = (page, prepared, kwargs)
            await asyncio.sleep(0)
            probe_calls.append((order_rec.user_id, order_rec.order_key, probe_price))
            if self.mode == "restore_fail":
                return ClickToSendMeasurement(
                    probe_price=probe_price,
                    touched_form=True,
                    restored_ok=False,
                    abort_reason="restore_mismatch",
                )
            if self.mode == "unexpected_accept":
                return ClickToSendMeasurement(
                    probe_price=probe_price,
                    touched_form=True,
                    restored_ok=True,
                    unexpected_accept=True,
                    abort_reason="probe_unexpectedly_accepted",
                )
            if self.mode == "too_slow":
                return ClickToSendMeasurement(
                    warmup_ms=650.0,
                    warm_samples_ms=(540.0, 560.0, 550.0),
                    probe_price=probe_price,
                    touched_form=True,
                    restored_ok=True,
                    refreshed_screenshot="refreshed.png",
                )
            return ClickToSendMeasurement(
                warmup_ms=220.0,
                warm_samples_ms=(75.0, 210.0, 70.0, 74.0),
                probe_price=probe_price,
                touched_form=True,
                restored_ok=True,
                refreshed_screenshot="refreshed.png",
            )

        async def execute_prepared_order(self, page, order_rec, **kwargs):
            exec_clicks.append((order_rec.order_key, kwargs.get("initial_click_at")))
            return await super().execute_prepared_order(page, order_rec, **kwargs)

    scheduler.adapter = ProbeStubAdapter("ok")
    scheduler.ledger.import_orders(
        uid1,
        [
            OrderInput(
                order_id="intraday-skip",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=6800,
                execute_at=intraday_at,
                dry_run=False,
            )
        ],
        default_max_order_value=1_000_000,
    )
    intraday_order = scheduler.ledger.get_order(uid1, "intraday-skip")
    assert intraday_order is not None
    await scheduler._execute_order_lifecycle(intraday_order)
    assert probe_calls == []
    assert exec_clicks[-1] == ("intraday-skip", intraday_at)

    # 2) Pre-08:45 concurrent orders for uid1 dedupe to 1 probe batch, while uid2 isolates
    open_at = datetime.fromisoformat("2026-12-18T08:45:00+03:30")
    wall["now"] = open_at - timedelta(seconds=55)

    scheduler.ledger.import_orders(
        uid1,
        [
            OrderInput(
                order_id="u1-a",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=6800,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=1,
            ),
            OrderInput(
                order_id="u1-b",
                symbol="شستا",
                side="sell",
                quantity=10,
                price=6800,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            ),
        ],
        default_max_order_value=1_000_000,
    )
    scheduler.ledger.import_orders(
        uid2,
        [
            OrderInput(
                order_id="u2-a",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=6800,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    o1a = scheduler.ledger.get_order(uid1, "u1-a")
    o1b = scheduler.ledger.get_order(uid1, "u1-b")
    o2a = scheduler.ledger.get_order(uid2, "u2-a")
    assert o1a is not None and o1b is not None and o2a is not None
    await asyncio.gather(
        scheduler._execute_order_lifecycle(o1a),
        scheduler._execute_order_lifecycle(o1b),
        scheduler._execute_order_lifecycle(o2a),
    )
    assert len([c for c in probe_calls if c[0] == uid1]) == 1
    assert len([c for c in probe_calls if c[0] == uid2]) == 1
    # Lead = min(75, 70, 74) - 15 = 55ms -> click at 08:44:59.945
    expected_click = open_at - timedelta(milliseconds=55.0)
    assert dict(exec_clicks)["u1-a"] == expected_click
    assert dict(exec_clicks)["u1-b"] == expected_click
    assert dict(exec_clicks)["u2-a"] == expected_click
    sum_u1a = _summary(scheduler, uid1, "u1-a")
    assert sum_u1a["open_click_lead_ms"] == 55.0
    assert sum_u1a["open_click_lead_fresh"] is True
    assert sum_u1a["open_click_lead_reason"] == "applied"
    assert "open_click_lead_with_single_attempt" in sum_u1a["clock_compensation"]["warning"]
    u1_probed_key = next(c[1] for c in probe_calls if c[0] == uid1)
    u1_other_key = "u1-b" if u1_probed_key == "u1-a" else "u1-a"
    assert scheduler.ledger.get_order(uid1, u1_probed_key).prewarm_screenshot == "refreshed.png"
    assert (
        scheduler.ledger.get_order(uid1, u1_other_key).prewarm_screenshot
        == f"u1__{u1_other_key}_prewarm.png"
    )
    assert scheduler.ledger.get_order(uid2, "u2-a").prewarm_screenshot == "refreshed.png"

    # 3) Measurement exceeding max_ms falls back cleanly to 0ms lead
    wall["now"] = open_at - timedelta(seconds=55)
    scheduler._open_click_leads.clear()
    scheduler._open_click_lead_attempted.clear()
    scheduler.adapter = ProbeStubAdapter("too_slow")
    scheduler.ledger.import_orders(
        uid1,
        [
            OrderInput(
                order_id="u1-slow",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=6800,
                execute_at=open_at,
                dry_run=False,
            )
        ],
        default_max_order_value=1_000_000,
    )
    oslow = scheduler.ledger.get_order(uid1, "u1-slow")
    assert oslow is not None
    await scheduler._execute_order_lifecycle(oslow)
    assert dict(exec_clicks)["u1-slow"] == open_at
    assert _summary(scheduler, uid1, "u1-slow")["open_click_lead_ms"] == 0.0
    assert any(a.event == "click_to_send_unavailable" for a in scheduler.ledger.list_audit_logs())

    # 4) Restore failure fails closed and never submits at T
    wall["now"] = open_at - timedelta(seconds=55)
    scheduler._open_click_leads.clear()
    scheduler._open_click_lead_attempted.clear()
    exec_clicks.clear()
    scheduler.adapter = ProbeStubAdapter("restore_fail")
    scheduler.ledger.import_orders(
        uid1,
        [
            OrderInput(
                order_id="u1-restore-fail",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=6800,
                execute_at=open_at,
                dry_run=False,
            )
        ],
        default_max_order_value=1_000_000,
    )
    orf = scheduler.ledger.get_order(uid1, "u1-restore-fail")
    assert orf is not None
    await scheduler._execute_order_lifecycle(orf)
    res_rf = scheduler.ledger.get_order(uid1, "u1-restore-fail")
    assert res_rf is not None and res_rf.status == "FAILED"
    assert "probe_restore_failed" in (res_rf.last_error or "")
    assert exec_clicks == []

    # 5) Unexpected accept fails closed and never submits at T
    wall["now"] = open_at - timedelta(seconds=55)
    scheduler._open_click_leads.clear()
    scheduler._open_click_lead_attempted.clear()
    scheduler.adapter = ProbeStubAdapter("unexpected_accept")
    scheduler.ledger.import_orders(
        uid1,
        [
            OrderInput(
                order_id="u1-accept-fail",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=6800,
                execute_at=open_at,
                dry_run=False,
            )
        ],
        default_max_order_value=1_000_000,
    )
    oaf = scheduler.ledger.get_order(uid1, "u1-accept-fail")
    assert oaf is not None
    await scheduler._execute_order_lifecycle(oaf)
    res_af = scheduler.ledger.get_order(uid1, "u1-accept-fail")
    assert res_af is not None and res_af.status == "FAILED"
    assert "probe_unexpectedly_accepted" in (res_af.last_error or "")
    assert exec_clicks == []


async def test_scheduler_in_page_oms_clock_probe_upgrade_keepalive_and_fallback(
    tmp_path, monkeypatch
):
    """T-5s in-page OMS clock probe upgrades edge, runs keepalive for user 2, and falls back."""
    from unittest.mock import AsyncMock

    from lithium_easytrader.adapter import OmsClockProbeResult

    scheduler, _ = first_submit_fixture(tmp_path)
    uid1 = 1
    user2 = scheduler.ledger.create_user("user2", hash_password("UserTwo123!"))
    uid2 = user2.id
    state2 = scheduler.settings.user_storage_state_path(uid2)
    state2.parent.mkdir(parents=True, exist_ok=True)
    state2.write_text('{"cookies": [], "origins": []}')

    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.compensate_broker_clock_offset = True
    scheduler.settings.max_broker_clock_compensation_ms = 500
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.broker_server_time_url = "https://mock-st.local/easy/api/account/server-time"

    class _EvalBrowser(FakeBrowser):
        @asynccontextmanager
        async def page_lease(self, **kwargs):
            _ = kwargs
            yield SimpleNamespace(evaluate=AsyncMock())

    scheduler.browser = _EvalBrowser()

    open_at = datetime.fromisoformat("2026-12-19T08:45:00+03:30")
    wall = {"now": open_at - timedelta(seconds=30)}

    async def fake_wait(dt: datetime) -> None:
        if wall["now"] < dt:
            wall["now"] = dt
        await asyncio.sleep(0)

    monkeypatch.setattr("lithium_easytrader.scheduler.now_tehran", lambda: wall["now"])
    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", lambda: wall["now"])
    monkeypatch.setattr(scheduler, "_precision_wait_until", fake_wait)

    probe_calls: list[dict] = []
    exec_clicks: list[tuple[int, str, datetime | None]] = []

    class OmsStubAdapter(FakeAdapter):
        def __init__(self, fail: bool = False) -> None:
            super().__init__()
            self.fail = fail

        async def probe_in_page_oms_clock(
            self, page, server_time_url, *, probe_count, warmup, interval_ms, timeout_s
        ):
            _ = page
            probe_calls.append(
                {
                    "url": server_time_url,
                    "probe_count": probe_count,
                    "warmup": warmup,
                    "interval_ms": interval_ms,
                    "timeout_s": timeout_s,
                }
            )
            if self.fail:
                return OmsClockProbeResult(
                    ok=False,
                    keepalive_only=not warmup and probe_count <= 1,
                    auth_header_used=False,
                    probes_attempted=probe_count,
                    reason="http_401",
                )
            if not warmup and probe_count <= 1:
                return OmsClockProbeResult(
                    ok=True,
                    keepalive_only=True,
                    auth_header_used=True,
                    offset_ms=144.0,
                    rtt_ms=7.5,
                    probes_attempted=1,
                    probes_valid=1,
                    samples=({"index": 0, "status": 200, "rtt_ms": 7.5, "offset_ms": 144.0},),
                )
            return OmsClockProbeResult(
                ok=True,
                keepalive_only=False,
                auth_header_used=True,
                offset_ms=145.0,
                rtt_ms=8.0,
                probes_attempted=5,
                probes_valid=4,
                probes_kept=4,
                probes_dropped=0,
                samples=({"index": 1, "status": 200, "rtt_ms": 8.0, "offset_ms": 145.0},),
            )

        async def execute_prepared_order(self, page, order_rec, **kwargs):
            exec_clicks.append(
                (order_rec.user_id, order_rec.order_key, kwargs.get("initial_click_at"))
            )
            return await super().execute_prepared_order(page, order_rec, **kwargs)

    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=120),
        offset_ms=10.0,
        rtt_ms=12.0,
        source="http-date-edge",
    )
    scheduler.adapter = OmsStubAdapter(fail=False)
    for uid, key in ((uid1, "oms-u1"), (uid2, "oms-u2")):
        scheduler.ledger.import_orders(
            uid,
            [
                OrderInput(
                    order_id=key,
                    symbol="فولاد",
                    side="buy",
                    quantity=10,
                    price=5000,
                    execute_at=open_at,
                    dry_run=False,
                )
            ],
            default_max_order_value=1_000_000,
        )

    o1 = scheduler.ledger.get_order(uid1, "oms-u1")
    o2 = scheduler.ledger.get_order(uid2, "oms-u2")
    assert o1 is not None and o2 is not None
    await scheduler._execute_order_lifecycle(o1)
    assert scheduler._open_edges[open_at.isoformat()].source == "oms-server-time"
    assert scheduler._open_edges[open_at.isoformat()].offset_ms == 145.0
    assert scheduler._open_edges[open_at.isoformat()].rtt_ms == 8.0
    assert scheduler.ledger.get_broker_clock_status().source == "oms-server-time"
    ready_logs = [
        a for a in scheduler.ledger.list_audit_logs() if a.event == "open_oms_clock_ready"
    ]
    assert len(ready_logs) == 1
    assert json.loads(ready_logs[0].details_json)["auth_header_used"] is True
    assert exec_clicks[-1] == (uid1, "oms-u1", open_at - timedelta(milliseconds=145.0))

    wall["now"] = open_at - timedelta(seconds=30)
    await scheduler._execute_order_lifecycle(o2)
    assert len(probe_calls) == 2
    assert probe_calls[0]["warmup"] is True
    assert probe_calls[0]["probe_count"] == 4
    assert probe_calls[1]["warmup"] is False
    assert probe_calls[1]["probe_count"] == 1
    ka_logs = [
        a for a in scheduler.ledger.list_audit_logs() if a.event == "open_oms_keepalive_ok"
    ]
    assert len(ka_logs) == 1
    assert json.loads(ka_logs[0].details_json)["auth_header_used"] is True

    # Unavailable probe preserves existing http-date-edge fallback cleanly
    open_at2 = datetime.fromisoformat("2026-12-20T08:45:00+03:30")
    wall["now"] = open_at2 - timedelta(seconds=30)
    scheduler._open_edges[open_at2.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at2 - timedelta(seconds=120),
        offset_ms=12.0,
        rtt_ms=14.0,
        source="http-date-edge",
    )
    scheduler.adapter = OmsStubAdapter(fail=True)
    scheduler.ledger.import_orders(
        uid1,
        [
            OrderInput(
                order_id="oms-fail",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at2,
                dry_run=False,
            )
        ],
        default_max_order_value=1_000_000,
    )
    ofail = scheduler.ledger.get_order(uid1, "oms-fail")
    assert ofail is not None
    await scheduler._execute_order_lifecycle(ofail)
    edge2 = scheduler._open_edges[open_at2.isoformat()]
    assert edge2.source == "http-date-edge"
    assert edge2.offset_ms == 12.0
    unavail_logs = [
        a for a in scheduler.ledger.list_audit_logs() if a.event == "open_oms_clock_unavailable"
    ]
    assert len(unavail_logs) == 1
    assert json.loads(unavail_logs[0].details_json)["auth_header_used"] is False
    assert exec_clicks[-1] == (uid1, "oms-fail", open_at2 - timedelta(milliseconds=12.0))


async def test_scheduler_click_lead_delayed_window_median_and_one_way_cap(tmp_path, monkeypatch):
    """Pre-open lead sampling waits until sample_start_dt and applies median + capped one-way."""
    from lithium_easytrader.adapter import ClickToSendMeasurement

    scheduler, _ = first_submit_fixture(tmp_path)
    uid = 1
    open_at = datetime.fromisoformat("2026-12-19T08:45:00+03:30")
    wall = {"now": open_at - timedelta(seconds=55)}

    scheduler.settings.open_click_lead_enabled = True
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.open_click_lead_estimator = "median"
    scheduler.settings.open_click_lead_safety_margin_ms = 5
    scheduler.settings.open_click_lead_include_one_way = True
    scheduler.settings.open_click_lead_guard_s = 15
    scheduler.settings.open_click_lead_probes = 3
    scheduler.settings.compensate_broker_clock_offset = False
    scheduler.settings.broker_clock_sync_enabled = True

    async def fake_wait(dt: datetime) -> None:
        if wall["now"] < dt:
            wall["now"] = dt
        await asyncio.sleep(0)

    monkeypatch.setattr("lithium_easytrader.scheduler.now_tehran", lambda: wall["now"])
    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", lambda: wall["now"])
    monkeypatch.setattr(scheduler, "_precision_wait_until", fake_wait)

    probe_times: list[datetime] = []
    exec_clicks: list[tuple[str, datetime | None]] = []

    class DelayedProbeAdapter(FakeAdapter):
        async def measure_click_to_send(self, page, order_rec, prepared, *, probe_price, **kwargs):
            _ = (page, order_rec, prepared, kwargs)
            probe_times.append(wall["now"])
            return ClickToSendMeasurement(
                warmup_ms=31.23,
                warm_samples_ms=(27.61, 43.49, 34.02),
                probe_price=probe_price,
                touched_form=True,
                restored_ok=True,
                refreshed_screenshot="refreshed.png",
            )

        async def execute_prepared_order(self, page, order_rec, **kwargs):
            exec_clicks.append((order_rec.order_key, kwargs.get("initial_click_at")))
            return await super().execute_prepared_order(page, order_rec, **kwargs)

    scheduler.adapter = DelayedProbeAdapter()
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=0.0,
        rtt_ms=12.0,
        source="oms-server-time",
    )
    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="med-one-way",
                symbol="ختوسعه",
                side="buy",
                quantity=10,
                price=6810,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    ord1 = scheduler.ledger.get_order(uid, "med-one-way")
    assert ord1 is not None
    await scheduler._execute_order_lifecycle(ord1)

    # cutoff = 08:44:45, batch_window_s = max(10, (3+1)*1.5+5) = 11s -> sample_start = 08:44:34
    assert probe_times == [datetime.fromisoformat("2026-12-19T08:44:34+03:30")]
    # median=34.02, one_way=6.0, margin=5.0 -> lead_ms = 35.02ms
    assert exec_clicks[-1] == ("med-one-way", open_at - timedelta(milliseconds=35.02))
    summary = _summary(scheduler, uid, "med-one-way")
    assert summary["open_click_lead_estimator"] == "median"
    assert summary["open_click_lead_one_way_ms"] == 6.0
    assert summary["open_click_lead_ms"] == 35.02

    # High RTT (200ms -> 100ms one-way) is capped at 50.0ms -> 34.02 + 50.0 - 5.0 = 79.02ms
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=0.0,
        rtt_ms=200.0,
        source="oms-server-time",
    )
    capped_plan = scheduler._plan_open_clicks(open_at, user_id=uid)
    assert capped_plan.lead_estimator == "median"
    assert capped_plan.lead_one_way_ms == 50.0
    assert capped_plan.lead_ms == 79.02
    assert capped_plan.click_at == (open_at - timedelta(milliseconds=79.02),)


async def test_scheduler_in_page_fetch_planning_fallback_and_escape_fail_closed(
    tmp_path, monkeypatch
):
    """in_page_fetch installs hook pre-prewarm, skips click lead, falls back, and fails closed."""
    from lithium_easytrader.adapter import OrderFetchTemplateCapture
    from lithium_easytrader.scheduler import OpenClickLead

    scheduler, _ = first_submit_fixture(tmp_path)
    uid = 1
    open_at = datetime.fromisoformat("2026-12-22T08:45:00+03:30")
    wall = {"now": open_at - timedelta(seconds=30)}

    scheduler.settings.open_click_mode = "in_page_fetch"
    scheduler.settings.open_click_lead_enabled = True
    scheduler.settings.open_click_lead_safety_margin_ms = 5
    scheduler.settings.open_click_lead_include_one_way = False
    scheduler.settings.compensate_broker_clock_offset = False
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.max_broker_clock_compensation_ms = 500

    async def fake_wait(dt: datetime) -> None:
        if wall["now"] < dt:
            wall["now"] = dt
        await asyncio.sleep(0)

    monkeypatch.setattr("lithium_easytrader.scheduler.now_tehran", lambda: wall["now"])
    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", lambda: wall["now"])
    monkeypatch.setattr(scheduler, "_precision_wait_until", fake_wait)

    events: list[str] = []
    seen_exec: list[tuple[str, datetime | None, bool]] = []

    class FetchStubAdapter(FakeAdapter):
        def __init__(self, cap_mode: str = "ok") -> None:
            super().__init__()
            self.cap_mode = cap_mode
            self.template_ready = False

        async def install_order_capture_hook(self, page) -> bool:
            _ = page
            events.append("install_hook")
            return True

        async def prewarm_order(self, page, order_rec):
            events.append("prewarm")
            return await super().prewarm_order(page, order_rec)

        async def capture_order_fetch_template(self, page, order_rec, prepared):
            _ = (page, order_rec, prepared)
            events.append("capture_template")
            if self.cap_mode == "ok":
                self.template_ready = True
                return OrderFetchTemplateCapture(
                    ok=True,
                    details={
                        "host": "api-mts.orbis.easytrader.ir",
                        "path": "/core/api/v2/order",
                        "transport": "xhr",
                        "has_auth_header": True,
                        "has_create_datetime": True,
                        "order_keys": ["price", "quantity"],
                    },
                )
            if self.cap_mode == "escaped":
                self.template_ready = False
                return OrderFetchTemplateCapture(
                    ok=False,
                    escaped_network=True,
                    reason="capture_network_escaped",
                )
            self.template_ready = False
            return OrderFetchTemplateCapture(ok=False, reason="capture_timeout_or_empty")

        def has_order_fetch_template(self, page, order_rec) -> bool:
            _ = (page, order_rec)
            return self.template_ready

        async def execute_prepared_order(self, page, order_rec, **kwargs):
            seen_exec.append(
                (
                    order_rec.order_key,
                    kwargs.get("initial_click_at"),
                    bool(kwargs.get("use_direct_fetch", False)),
                )
            )
            return await super().execute_prepared_order(page, order_rec, **kwargs)

    # Pre-seed both an edge sample (rtt=24 -> 12ms one-way) and a warm click lead (35ms).
    scheduler._open_edges[open_at.isoformat()] = OpenEdgeAverage(
        sampled_at=open_at - timedelta(seconds=60),
        offset_ms=0.0,
        rtt_ms=24.0,
        source="oms-server-time",
    )
    scheduler._open_click_leads[(open_at.isoformat(), uid)] = OpenClickLead(
        sampled_at=open_at - timedelta(seconds=20),
        lead_ms=35.0,
        min_warm_ms=40.0,
        safety_margin_ms=5.0,
        base_warm_ms=40.0,
        estimator="min",
    )

    # 1) Active in_page_fetch (include_one_way=False): 0ms lead, ignores 35ms click lead
    scheduler.adapter = FetchStubAdapter("ok")
    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="fetch-ok",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    o1 = scheduler.ledger.get_order(uid, "fetch-ok")
    assert o1 is not None
    await scheduler._execute_order_lifecycle(o1)
    assert events == ["install_hook", "prewarm", "capture_template"]
    assert seen_exec[-1] == ("fetch-ok", open_at, True)
    sum1 = _summary(scheduler, uid, "fetch-ok")
    assert sum1["open_click_mode"] == "in_page_fetch"
    assert sum1["open_click_configured_mode"] == "in_page_fetch"
    assert sum1["open_click_fallback_reason"] is None
    assert sum1["open_click_lead_ms"] == 0.0
    assert sum1["open_click_lead_estimator"] == "direct_fetch"
    assert any(
        a.event == "order_fetch_template_ready" and a.order_key == "fetch-ok"
        for a in scheduler.ledger.list_audit_logs()
    )

    # 2) Direct fetch planning with include_one_way=True adds max(0, min(rtt/2, 50) - margin)
    scheduler.settings.open_click_lead_include_one_way = True
    plan_ow = scheduler._plan_open_clicks(open_at, user_id=uid, fetch_template_ready=True)
    assert plan_ow.mode == "in_page_fetch"
    assert plan_ow.lead_one_way_ms == 12.0
    assert plan_ow.lead_ms == 7.0
    assert plan_ow.lead_reason == "fetch_one_way"
    assert plan_ow.click_at == (open_at - timedelta(milliseconds=7.0),)

    # 3) Capture unavailable -> clean fallback to in_page click with click lead applied
    scheduler.settings.open_click_lead_include_one_way = False
    wall["now"] = open_at - timedelta(seconds=30)
    scheduler.adapter = FetchStubAdapter("unavailable")
    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="fetch-fallback",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    o2 = scheduler.ledger.get_order(uid, "fetch-fallback")
    assert o2 is not None
    await scheduler._execute_order_lifecycle(o2)
    assert seen_exec[-1] == ("fetch-fallback", open_at - timedelta(milliseconds=35.0), False)
    sum2 = _summary(scheduler, uid, "fetch-fallback")
    assert sum2["open_click_mode"] == "in_page"
    assert sum2["open_click_configured_mode"] == "in_page_fetch"
    assert sum2["open_click_fallback_reason"] == "fetch_template_unavailable"
    assert any(
        a.event == "order_fetch_template_unavailable" and a.order_key == "fetch-fallback"
        for a in scheduler.ledger.list_audit_logs()
    )

    # 4) Escaped capture request -> fail closed UNKNOWN and never execute order
    wall["now"] = open_at - timedelta(seconds=30)
    exec_count_before = len(seen_exec)
    scheduler.adapter = FetchStubAdapter("escaped")
    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="fetch-escaped",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    o3 = scheduler.ledger.get_order(uid, "fetch-escaped")
    assert o3 is not None
    await scheduler._execute_order_lifecycle(o3)
    assert len(seen_exec) == exec_count_before
    o3_after = scheduler.ledger.get_order(uid, "fetch-escaped")
    assert o3_after is not None and o3_after.status == "UNKNOWN"
    assert any(
        a.event == "order_fetch_template_escaped" and a.order_key == "fetch-escaped"
        for a in scheduler.ledger.list_audit_logs()
    )


async def test_fetch_broker_orders_now_guards_busy_audits_and_updates_session(
    tmp_path: Path,
) -> None:
    """fetch_broker_orders_now blocks when busy, audits safely, and syncs session health."""
    from lithium_easytrader.adapter import BrokerOrdersSnapshot, BrokerOrderStatus
    from lithium_easytrader.scheduler import BrokerOrdersBusyError

    scheduler, order = first_submit_fixture(tmp_path)
    uid = order.user_id

    # 1) Active job raises BrokerOrdersBusyError
    scheduler._task = asyncio.create_task(asyncio.sleep(10))
    scheduler._active_jobs[(uid, "busy-job")] = asyncio.create_task(asyncio.sleep(10))
    try:
        with pytest.raises(BrokerOrdersBusyError):
            await scheduler.fetch_broker_orders_now(uid)
    finally:
        scheduler._active_jobs[(uid, "busy-job")].cancel()
        scheduler._active_jobs.clear()
        scheduler._task.cancel()
        await asyncio.gather(scheduler._task, return_exceptions=True)
        scheduler._task = None

    # 2) Missing storage_state.json marks session missing
    state_path = scheduler.settings.user_storage_state_path(uid)
    state_path.unlink(missing_ok=True)
    scheduler.browser._has_state = False
    missing_snap = await scheduler.fetch_broker_orders_now(uid)
    assert missing_snap.authenticated is False
    assert scheduler.ledger.get_session_health(uid)["status"] == "missing"

    # 3) Valid snapshot updates session health to valid and logs sanitized audit event
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text('{"cookies": [], "origins": []}')
    scheduler.browser._has_state = True
    scheduler.ledger.set_session_health(uid, "unknown", "Not checked yet")

    class _BrokerOrdersStubAdapter(FakeAdapter):
        def __init__(self, snap: BrokerOrdersSnapshot) -> None:
            super().__init__()
            self._snap = snap

        async def fetch_broker_orders(self, page, *, symbol=None, include_queue=True):
            _ = (page, symbol, include_queue)
            return self._snap

    valid_snap = BrokerOrdersSnapshot(
        authenticated=True,
        checked_at=now_tehran().isoformat(),
        orders=(
            BrokerOrderStatus(
                symbol="سلیمان",
                side="buy",
                quantity=7000,
                executed_quantity=0,
                price=18980,
                order_state="OnBoard",
                created_at="2026-12-26T08:45:00.8180433+03:30",
                queue_place=6795,
                volume_ahead=496507602,
            ),
        ),
        detail="Loaded 1 active order(s) from EasyTrader.",
        queue_checked=True,
    )
    scheduler.adapter = _BrokerOrdersStubAdapter(valid_snap)
    res_ok = await scheduler.fetch_broker_orders_now(uid, symbol="سلیمان", include_queue=True)
    assert res_ok == valid_snap
    assert scheduler.ledger.get_session_health(uid)["status"] == "valid"
    audit_ok = next(
        a for a in scheduler.ledger.list_audit_logs() if a.event == "broker_orders_checked"
    )
    assert json.loads(audit_ok.details_json) == {
        "authenticated": True,
        "order_count": 1,
        "queue_checked": True,
        "symbol_filter": "سلیمان",
    }

    # 4) Expired snapshot updates session health to expired and clears session ok cache
    expired_snap = BrokerOrdersSnapshot(
        authenticated=False,
        checked_at=now_tehran().isoformat(),
        orders=(),
        detail="EasyTrader session expired — sign in again.",
        queue_checked=False,
    )
    scheduler.adapter = _BrokerOrdersStubAdapter(expired_snap)
    res_exp = await scheduler.fetch_broker_orders_now(uid)
    assert res_exp.authenticated is False
    assert scheduler.ledger.get_session_health(uid)["status"] == "expired"
    assert uid not in scheduler._last_session_ok_mono


@pytest.mark.asyncio
async def test_scheduler_direct_http_orchestration_fallbacks_and_keepalive(tmp_path, monkeypatch):
    """direct_http skips click lead, warms each client socket, and falls back cleanly."""
    from unittest.mock import AsyncMock

    from lithium_easytrader.adapter import (
        ClickToSendMeasurement,
        OmsClockProbeResult,
        OrderFetchTemplateCapture,
    )

    scheduler, _ = first_submit_fixture(tmp_path)
    uid = 1
    open_at = datetime.fromisoformat("2026-12-27T08:45:00+03:30")
    open_at_2 = open_at + timedelta(days=1)
    open_at_3 = open_at + timedelta(days=2)
    wall = {"now": open_at - timedelta(seconds=35)}

    scheduler.settings.open_click_mode = "direct_http"
    scheduler.settings.open_click_lead_enabled = True
    scheduler.settings.open_click_lead_include_one_way = False
    scheduler.settings.open_target_bias_ms = -10
    scheduler.settings.compensate_broker_clock_offset = False
    scheduler.settings.broker_clock_sync_enabled = True
    scheduler.settings.broker_server_time_url = (
        "https://mock-st.local/easy/api/account/server-time"
    )

    class _EvalBrowser(FakeBrowser):
        @asynccontextmanager
        async def page_lease(self, **kwargs):
            _ = kwargs
            yield SimpleNamespace(evaluate=AsyncMock())

    scheduler.browser = _EvalBrowser()
    for dt in (open_at, open_at_2, open_at_3):
        scheduler._open_edges[dt.isoformat()] = OpenEdgeAverage(
            sampled_at=dt - timedelta(seconds=120),
            offset_ms=10.0,
            rtt_ms=12.0,
            source="http-date-edge",
        )

    async def fake_wait(dt: datetime) -> None:
        if wall["now"] < dt:
            wall["now"] = dt
        await asyncio.sleep(0)

    monkeypatch.setattr("lithium_easytrader.scheduler.now_tehran", lambda: wall["now"])
    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", lambda: wall["now"])
    monkeypatch.setattr(scheduler, "_precision_wait_until", fake_wait)

    direct_probes: list[dict[str, object]] = []
    in_page_probes: list[dict[str, object]] = []
    lead_calls: list[str] = []
    seen_exec: list[dict[str, object]] = []

    class DirectStubAdapter(FakeAdapter):
        def __init__(self, *, cap_ok: bool = True, direct_probe_ok: bool = True) -> None:
            super().__init__()
            self.cap_ok = cap_ok
            self.direct_probe_ok = direct_probe_ok
            self.template_ready = False

        async def install_order_capture_hook(self, page) -> bool:
            _ = page
            return True

        async def capture_order_fetch_template(self, page, order_rec, prepared):
            _ = (page, order_rec, prepared)
            if self.cap_ok:
                self.template_ready = True
                return OrderFetchTemplateCapture(ok=True, details={"transport": "fetch"})
            return OrderFetchTemplateCapture(ok=False, reason="capture_timeout_or_empty")

        def has_order_fetch_template(self, page, order_rec) -> bool:
            _ = (page, order_rec)
            return self.template_ready

        async def build_direct_http_headers(self, page, target_url, *, user_agent="", **_kw):
            _ = (page, target_url, user_agent)
            return {"Accept": "application/json", "Authorization": "Bearer red"}

        async def probe_direct_http_oms_clock(
            self, client, server_time_url, *, headers, probe_count, warmup, interval_ms, timeout_s
        ):
            _ = (server_time_url, headers, interval_ms, timeout_s)
            direct_probes.append(
                {"client": client, "probe_count": probe_count, "warmup": warmup}
            )
            if not self.direct_probe_ok:
                return OmsClockProbeResult(
                    ok=False,
                    keepalive_only=not warmup,
                    auth_header_used=True,
                    reason="http_403",
                )
            return OmsClockProbeResult(
                ok=True,
                keepalive_only=not warmup,
                auth_header_used=True,
                offset_ms=5.0,
                rtt_ms=20.0,
                probes_attempted=probe_count,
                probes_valid=probe_count,
                probes_kept=probe_count,
            )

        async def probe_in_page_oms_clock(
            self, page, server_time_url, *, probe_count, warmup, interval_ms, timeout_s
        ):
            _ = (page, server_time_url, interval_ms, timeout_s)
            in_page_probes.append({"probe_count": probe_count, "warmup": warmup})
            return OmsClockProbeResult(
                ok=True,
                keepalive_only=not warmup,
                auth_header_used=True,
                offset_ms=6.0,
                rtt_ms=24.0,
                probes_attempted=probe_count,
                probes_valid=probe_count,
                probes_kept=probe_count,
            )

        async def measure_click_to_send(self, page, order_rec, prepared, **_kw):
            _ = (page, prepared)
            lead_calls.append(order_rec.order_key)
            return ClickToSendMeasurement(
                warmup_ms=40.0,
                warm_samples_ms=(30.0, 32.0),
                probe_price=100,
                touched_form=True,
                restored_ok=True,
            )

        async def execute_prepared_order(self, page, order_rec, **kwargs):
            seen_exec.append(
                {
                    "key": order_rec.order_key,
                    "initial_click_at": kwargs.get("initial_click_at"),
                    "use_direct_fetch": bool(kwargs.get("use_direct_fetch", False)),
                    "direct_http_client": kwargs.get("direct_http_client"),
                }
            )
            kwargs.pop("direct_http_client", None)
            kwargs.pop("direct_http_user_agent", None)
            return await super().execute_prepared_order(page, order_rec, **kwargs)

    # 1) First order: skips click lead, runs full direct clock sync, dispatches via direct_http
    scheduler.adapter = DirectStubAdapter(cap_ok=True, direct_probe_ok=True)
    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="dh-1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            ),
            OrderInput(
                order_id="dh-2",
                symbol="شستا",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=2,
            ),
        ],
        default_max_order_value=1_000_000,
    )
    o1 = scheduler.ledger.get_order(uid, "dh-1")
    o2 = scheduler.ledger.get_order(uid, "dh-2")
    assert o1 is not None and o2 is not None
    await scheduler._execute_order_lifecycle(o1)
    assert lead_calls == []
    assert len(direct_probes) == 1
    assert direct_probes[0]["probe_count"] == 4
    assert direct_probes[0]["warmup"] is True
    assert scheduler._open_edges[open_at.isoformat()].source == "oms-server-time"
    assert seen_exec[-1]["direct_http_client"] is direct_probes[0]["client"]
    assert seen_exec[-1]["initial_click_at"] == open_at - timedelta(milliseconds=10)
    sum1 = _summary(scheduler, uid, "dh-1")
    assert sum1["open_click_mode"] == "direct_http"
    assert sum1["open_target_bias_ms"] == -10
    assert sum1["timestamp_kind"] == "direct_http_request"

    # 2) Second order sharing (open_at, uid): still runs 1-probe keep-alive on its own client
    wall["now"] = open_at - timedelta(seconds=35)
    await scheduler._execute_order_lifecycle(o2)
    assert len(direct_probes) == 2
    assert direct_probes[1]["probe_count"] == 1
    assert direct_probes[1]["warmup"] is False
    assert direct_probes[1]["client"] is not direct_probes[0]["client"]
    assert seen_exec[-1]["direct_http_client"] is direct_probes[1]["client"]

    # 3) Warmup failure -> fallback to in_page_fetch + fallback in-page OMS probe
    wall["now"] = open_at_2 - timedelta(seconds=35)
    scheduler.adapter = DirectStubAdapter(cap_ok=True, direct_probe_ok=False)
    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="dh-warmup-fail",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at_2,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    o3 = scheduler.ledger.get_order(uid, "dh-warmup-fail")
    assert o3 is not None
    await scheduler._execute_order_lifecycle(o3)
    assert len(in_page_probes) == 1
    assert seen_exec[-1]["direct_http_client"] is None
    assert seen_exec[-1]["use_direct_fetch"] is True
    sum3 = _summary(scheduler, uid, "dh-warmup-fail")
    assert sum3["open_click_mode"] == "in_page_fetch"
    assert sum3["open_click_configured_mode"] == "direct_http"
    assert sum3["open_click_fallback_reason"] == "direct_http_warmup_failed"
    assert any(
        a.event == "direct_http_warmup_unavailable" and a.order_key == "dh-warmup-fail"
        for a in scheduler.ledger.list_audit_logs()
    )

    # 4) Template capture failure -> runs measure_click_to_send & falls back to in_page
    wall["now"] = open_at_3 - timedelta(seconds=35)
    scheduler.adapter = DirectStubAdapter(cap_ok=False, direct_probe_ok=True)
    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="dh-cap-fail",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at_3,
                dry_run=False,
                retry_max_attempts=2,
            )
        ],
        default_max_order_value=1_000_000,
    )
    o4 = scheduler.ledger.get_order(uid, "dh-cap-fail")
    assert o4 is not None
    await scheduler._execute_order_lifecycle(o4)
    assert lead_calls == ["dh-cap-fail"]
    sum4 = _summary(scheduler, uid, "dh-cap-fail")
    assert sum4["open_click_mode"] == "in_page"
    assert sum4["open_click_configured_mode"] == "direct_http"
    assert sum4["open_click_fallback_reason"] == "fetch_template_unavailable"


@pytest.mark.asyncio
async def test_scheduler_open_target_bias_ms_modes_and_warning(tmp_path, monkeypatch):
    """open_target_bias_ms shifts click_at across all modes and warns on single-attempt negative."""
    scheduler, _ = first_submit_fixture(tmp_path)
    uid = 1
    open_at = datetime.fromisoformat("2026-12-27T08:45:00+03:30")
    scheduler.settings.compensate_broker_clock_offset = False
    scheduler.settings.open_click_lead_enabled = False
    scheduler.settings.open_click_lead_include_one_way = False

    for mode, ready_kw in (
        ("direct_http", {"fetch_template_ready": True, "direct_http_ready": True}),
        ("in_page_fetch", {"fetch_template_ready": True}),
        ("in_page", {}),
        ("single", {}),
    ):
        scheduler.settings.open_click_mode = mode  # type: ignore[assignment]
        scheduler.settings.open_target_bias_ms = -25
        plan_early = scheduler._plan_open_clicks(open_at, user_id=uid, **ready_kw)
        assert plan_early.mode == mode
        assert plan_early.target_bias_ms == -25
        assert plan_early.click_at == (open_at - timedelta(milliseconds=25),)

        scheduler.settings.open_target_bias_ms = 40
        plan_late = scheduler._plan_open_clicks(open_at, user_id=uid, **ready_kw)
        assert plan_late.click_at == (open_at + timedelta(milliseconds=40),)

    # Single-attempt negative bias emits warning in clock_compensation
    wall = {"now": open_at - timedelta(seconds=30)}
    scheduler.settings.open_click_mode = "in_page"
    scheduler.settings.open_target_bias_ms = -15
    scheduler.settings.broker_clock_sync_enabled = False

    async def fake_wait(dt: datetime) -> None:
        if wall["now"] < dt:
            wall["now"] = dt
        await asyncio.sleep(0)

    monkeypatch.setattr("lithium_easytrader.scheduler.now_tehran", lambda: wall["now"])
    monkeypatch.setattr("lithium_easytrader.adapter.now_tehran", lambda: wall["now"])
    monkeypatch.setattr(scheduler, "_precision_wait_until", fake_wait)

    scheduler.ledger.import_orders(
        uid,
        [
            OrderInput(
                order_id="bias-single-warn",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=5000,
                execute_at=open_at,
                dry_run=False,
                retry_max_attempts=1,
            )
        ],
        default_max_order_value=1_000_000,
    )
    order = scheduler.ledger.get_order(uid, "bias-single-warn")
    assert order is not None
    await scheduler._execute_order_lifecycle(order)
    summary = _summary(scheduler, uid, "bias-single-warn")
    assert summary["open_target_bias_ms"] == -15
    assert "open_target_bias_with_single_attempt" in str(
        summary["clock_compensation"].get("warning", "")
    )


