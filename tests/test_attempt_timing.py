"""Local-only timing diagnostics and reproductions of existing retry limitations."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Error as PlaywrightError

import lithium_easytrader.adapter as adapter_module
from lithium_easytrader.adapter import AttemptTiming, EasyTraderAdapter, SubmitOutcome
from lithium_easytrader.config import SelectorsConfig


class Clock:
    def __init__(self):
        self.seconds = 100.0

    def advance(self, seconds):
        self.seconds += seconds

    def perf_counter(self):
        return self.seconds

    async def sleep(self, seconds):
        self.advance(seconds)


@pytest.fixture()
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(adapter_module, "time", clock)
    epoch = datetime.fromisoformat("2026-12-09T08:44:58+03:30")
    monkeypatch.setattr(
        adapter_module, "now_tehran", lambda: epoch + timedelta(seconds=clock.seconds - 100)
    )
    return clock


class DiagnosticAdapter(EasyTraderAdapter):
    def __init__(self, path, clock, outcomes):
        super().__init__(SelectorsConfig(confirm_wait_ms=500), path)
        self.clock = clock
        self.outcomes = iter(outcomes)
        self.click_calls = 0
        self.fail_first_click = False
        self.locator_missing = False
        self.locator = SimpleNamespace(click=self.click)

    async def click(self, **kwargs):
        self.click_calls += 1
        self.clock.advance(0.04)
        if self.fail_first_click and self.click_calls == 1:
            raise PlaywrightError("detached")

    async def _resolve_submit_locator(self, *args, **kwargs):
        self.clock.advance(0.03)
        return None if self.locator_missing else self.locator

    async def _find_first(self, *args, **kwargs):
        self.clock.advance(0.02)
        return "#submit", self.locator

    async def _mark_visible_indicators(self, *args):
        self.clock.advance(0.10)

    async def _poll_submission_outcome(self, page):
        result = next(self.outcomes)
        if isinstance(result, Exception):
            self.clock.advance(0.60)
            raise result
        if result == "UNKNOWN":
            # Slow/ambiguous path must stay cancellable so the next click is not blocked.
            for _ in range(6):
                await asyncio.sleep(0)
                self.clock.advance(0.10)
            return "UNKNOWN", "", ""
        # Fast FAILED/SUBMITTED: finish in one event-loop turn (like a ready toast).
        self.clock.advance(0.60)
        return result, ".toast", "error" if result == "FAILED" else ""

    async def _capture_screenshot(self, *args):
        self.clock.advance(0.03)
        return "local.png"


ORDER = SimpleNamespace(user_id=1, order_key="local-timing-test")


@pytest.mark.asyncio
async def test_phase_measurements_and_delayed_retry_gaps(tmp_path, clock, caplog):
    adapter = DiagnosticAdapter(tmp_path, clock, ["FAILED", "SUBMITTED"])

    @asynccontextmanager
    async def slot():
        clock.advance(0.05)
        yield

    async def rejection(*args):
        clock.advance(0.02)

    caplog.set_level(logging.INFO, logger=adapter_module.__name__)
    outcome = await adapter.execute_prepared_order(
        object(),
        ORDER,
        effective_dry_run=False,
        retry_max_attempts=3,
        retry_window_ms=5000,
        retry_interval_ms=350,
        acquire_submit_slot=slot,
        on_retry_rejection=rejection,
    )
    assert outcome.status == "SUBMITTED"
    assert outcome.attempts == 2
    first, second = outcome.attempt_timings
    assert first.phase_ms["resolve_submit"] == 30
    assert first.phase_ms["pacing_wait"] == 50
    assert first.phase_ms["outcome_poll"] == 600
    assert first.phase_ms["rejection_callback"] == 20
    assert second.phase_ms["mark_stale_indicators"] == 100
    assert second.phase_ms["screenshot"] == 30
    assert first.click_calls[0].duration_ms == 40
    assert first.click_calls[0].gap_ms is None
    # Clicks are paced without awaiting broker poll; poll may still finish during pacing.
    assert second.click_calls[0].gap_ms == 840
    assert first.click_calls[0].started_offset_ms == 80
    assert second.click_calls[0].started_offset_ms == 920
    assert first.click_calls[0].completed_at is not None
    assert second.outcome_detected_at is not None
    assert [t.outcome for t in outcome.attempt_timings] == ["FAILED", "SUBMITTED"]
    logs = [r for r in caplog.records if "order_attempt_timing" in r.message]
    assert len(logs) == 2
    assert json.loads(logs[0].message.split("timing=", 1)[1])["timestamp_kind"] == (
        "playwright_call_not_network_send"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["FAILED", "UNKNOWN", RuntimeError("poll failed")])
async def test_failure_and_unknown_do_not_gain_retries(tmp_path, clock, result):
    adapter = DiagnosticAdapter(tmp_path, clock, [result])
    outcome = await adapter.execute_prepared_order(
        object(),
        ORDER,
        effective_dry_run=False,
        retry_max_attempts=1,
        retry_window_ms=5000,
    )
    expected = "UNKNOWN" if isinstance(result, Exception) else result
    assert outcome.status == expected
    assert outcome.attempts == adapter.click_calls == 1
    assert outcome.attempt_timings[0].outcome == expected
    assert outcome.attempt_timings[0].phase_ms["outcome_poll"] == 600


@pytest.mark.asyncio
async def test_unknown_keeps_clicking_until_budget_exhausted(tmp_path, clock):
    # Enough UNKNOWN poll results for every click in the budget; final status stays UNKNOWN.
    adapter = DiagnosticAdapter(tmp_path, clock, ["UNKNOWN"] * 20)
    result = await adapter.execute_prepared_order(
        object(),
        ORDER,
        effective_dry_run=False,
        retry_max_attempts=4,
        retry_window_ms=5000,
        retry_interval_ms=350,
    )
    assert result.status == "UNKNOWN"
    assert result.attempts == adapter.click_calls == 4


@pytest.mark.asyncio
async def test_raised_click_never_falls_back(tmp_path, clock):
    adapter = DiagnosticAdapter(tmp_path, clock, ["SUBMITTED"])
    adapter.fail_first_click = True
    outcome = await adapter.execute_prepared_order(object(), ORDER, effective_dry_run=False)
    assert outcome.attempts == adapter.click_calls == 1
    assert outcome.status == "UNKNOWN"
    timing = outcome.attempt_timings[0]
    assert [c.result for c in timing.click_calls] == ["RAISED"]
    assert timing.reason == "click_call_exception"


@pytest.mark.asyncio
async def test_dry_run_has_no_click_timings(tmp_path, clock):
    adapter = DiagnosticAdapter(tmp_path, clock, [])
    outcome = await adapter.execute_prepared_order(object(), ORDER, effective_dry_run=True)
    assert outcome.status == "DRY_RUN_DONE"
    assert outcome.attempts == 0
    assert outcome.attempt_timings == ()
    assert adapter.click_calls == 0


@pytest.mark.asyncio
async def test_missing_submit_records_no_click(tmp_path, clock):
    adapter = DiagnosticAdapter(tmp_path, clock, [])
    adapter.locator_missing = True
    result = await adapter.execute_prepared_order(object(), ORDER, effective_dry_run=False)
    assert result.status == "FAILED"
    assert result.attempts == 0
    assert result.attempt_timings[0].click_calls == []


@pytest.mark.asyncio
async def test_logging_failure_does_not_change_result(tmp_path, clock, monkeypatch):
    adapter = DiagnosticAdapter(tmp_path, clock, ["SUBMITTED"])

    def broken_logger(*args, **kwargs):
        raise RuntimeError("logging unavailable")

    monkeypatch.setattr(adapter_module.logger, "info", broken_logger)
    result = await adapter.execute_prepared_order(object(), ORDER, effective_dry_run=False)
    assert result.status == "SUBMITTED"
    assert len(result.attempt_timings) == 1


@pytest.mark.asyncio
async def test_raised_execution_leaves_diagnostics_in_logs(tmp_path, clock, monkeypatch, caplog):
    adapter = DiagnosticAdapter(tmp_path, clock, [])
    monkeypatch.setattr(adapter, "click", AsyncMock(side_effect=RuntimeError("click failed")))
    adapter.locator = SimpleNamespace(click=adapter.click)
    caplog.set_level(logging.INFO, logger=adapter_module.__name__)
    result = await adapter.execute_prepared_order(object(), ORDER, effective_dry_run=False)
    assert result.status == "UNKNOWN"
    assert '"outcome": "UNKNOWN"' in caplog.text
    assert '"result": "RAISED"' in caplog.text


@pytest.mark.asyncio
async def test_poll_timeout_includes_dom_probe_cost(tmp_path, monkeypatch):
    """Previously took 4950ms; all inspection must now fit the 500ms budget."""
    adapter = EasyTraderAdapter(SelectorsConfig(confirm_wait_ms=500), tmp_path)
    probe_calls = 0

    async def slow_probe(*args):
        nonlocal probe_calls
        probe_calls += 1
        await asyncio.sleep(0.20)
        return None

    monkeypatch.setattr(adapter, "_find_fresh_visible_indicator", slow_probe)
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await adapter._poll_submission_outcome(object())
    assert result[0] == "UNKNOWN"
    assert 0.45 <= loop.time() - start < 1.5
    assert probe_calls <= 3


@pytest.mark.asyncio
async def test_poll_timeout_cancels_stalled_browser_probe(tmp_path, monkeypatch):
    adapter = EasyTraderAdapter(SelectorsConfig(confirm_wait_ms=500), tmp_path)
    pending = asyncio.get_running_loop().create_future()

    async def stalled_probe(*args):
        return await pending

    monkeypatch.setattr(adapter, "_find_fresh_visible_indicator", stalled_probe)
    result = await asyncio.wait_for(adapter._poll_submission_outcome(object()), timeout=1.5)
    assert result == ("UNKNOWN", "", "")
    assert pending.cancelled()


@pytest.mark.asyncio
async def test_external_poll_cancellation_propagates(tmp_path, monkeypatch):
    adapter = EasyTraderAdapter(SelectorsConfig(), tmp_path)
    entered = asyncio.Event()

    async def stalled_probe(*args):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(adapter, "_find_fresh_visible_indicator", stalled_probe)
    task = asyncio.create_task(adapter._poll_submission_outcome(object()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_poll_sleep_is_capped_to_remaining_budget(tmp_path, clock, monkeypatch):
    adapter = EasyTraderAdapter(SelectorsConfig(confirm_wait_ms=500, confirm_poll_ms=200), tmp_path)
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        clock.advance(seconds)

    monkeypatch.setattr(
        adapter_module, "asyncio", SimpleNamespace(timeout=asyncio.timeout, sleep=sleep)
    )
    monkeypatch.setattr(adapter, "_find_fresh_visible_indicator", AsyncMock(return_value=None))
    result = await adapter._poll_submission_outcome(object())
    assert result == ("UNKNOWN", "", "")
    assert sleeps == pytest.approx([0.2, 0.2, 0.1])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["FAILED", "SUBMITTED"])
async def test_indicator_delivered_after_deadline_is_not_acted_on(
    tmp_path, clock, monkeypatch, status
):
    adapter = EasyTraderAdapter(SelectorsConfig(confirm_wait_ms=500), tmp_path)

    calls = 0

    async def late_probe(*args):
        nonlocal calls
        calls += 1
        clock.advance(0.60)
        if status == "FAILED":
            return ".error", "rejected"
        return (".success", "accepted") if calls == 2 else None

    monkeypatch.setattr(adapter, "_find_fresh_visible_indicator", late_probe)
    assert await adapter._poll_submission_outcome(object()) == ("UNKNOWN", "", "")


@pytest.mark.asyncio
async def test_batched_indicator_checks_use_one_call_per_selector(tmp_path):
    adapter = EasyTraderAdapter(SelectorsConfig(), tmp_path)
    lookups = []
    calls = []

    def locator(selector):
        lookups.append(selector)

        async def evaluate_all(script):
            calls.append(selector)
            if selector.startswith("invalid"):
                raise PlaywrightError("invalid selector")
            return "" if selector.startswith(".fresh") else None

        # No count(), nth(), inner_text() or is_visible(): batching must not call these.
        return SimpleNamespace(evaluate_all=evaluate_all)

    page = SimpleNamespace(locator=locator)
    assert await adapter._find_fresh_visible_indicator(page, ["invalid", ".stale", ".fresh"]) == (
        ".fresh",
        "",
    )
    assert calls == ["invalid >> visible=true", ".stale >> visible=true", ".fresh >> visible=true"]
    calls.clear()
    await adapter._mark_visible_indicators(page, [".stale", ".fresh"])
    assert calls == [".stale >> visible=true", ".fresh >> visible=true"]


def test_submit_outcome_diagnostics_are_backward_compatible():
    assert SubmitOutcome("SUBMITTED", "ok", None).attempt_timings == ()
    assert AttemptTiming(1, "2026-12-09T08:44:58+03:30", 350, 5000, 5000).click_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("abort", [False, True])
async def test_retry_rechecks_policy_after_pacing(tmp_path, clock, abort):
    adapter = DiagnosticAdapter(tmp_path, clock, ["FAILED", "SUBMITTED"])
    slots = 0
    allowed = True

    @asynccontextmanager
    async def slot():
        nonlocal slots, allowed
        slots += 1
        if slots == 2:
            if abort:
                allowed = False
            else:
                clock.advance(5)
        yield

    async def guard():
        return allowed

    result = await adapter.execute_prepared_order(
        object(),
        ORDER,
        effective_dry_run=False,
        retry_max_attempts=3,
        retry_window_ms=2000,
        acquire_submit_slot=slot,
        should_continue=guard,
    )
    assert result.status == "FAILED"
    assert adapter.click_calls == result.attempts == 1
    assert result.attempt_timings[-1].reason == (
        "retry_aborted" if abort else "retry_window_expired"
    )


@pytest.mark.parametrize("abort", [False, True])
async def test_first_guard_runs_after_pacing_and_policy_rechecks(tmp_path, clock, abort):
    adapter = DiagnosticAdapter(tmp_path, clock, ["SUBMITTED"])
    events = []
    allowed = True

    @asynccontextmanager
    async def slot():
        events.append("pacing")
        clock.advance(0.35)
        yield

    async def first_guard():
        nonlocal allowed
        events.append("not_before")
        clock.advance(0.1)
        allowed = not abort
        return await policy()

    async def policy():
        events.append("policy")
        return allowed

    result = await adapter.execute_prepared_order(
        object(),
        ORDER,
        effective_dry_run=False,
        acquire_submit_slot=slot,
        first_dispatch_guard=first_guard,
        should_continue=policy,
    )
    assert events == ["pacing", "not_before", "policy"]
    assert adapter.click_calls == (0 if abort else 1)
    assert result.status == ("FAILED" if abort else "SUBMITTED")
    assert result.attempt_timings[0].phase_ms["first_dispatch_gate"] == pytest.approx(100)


async def test_ready_prewarm_does_not_reinstall_monitor_at_trigger(tmp_path, clock, monkeypatch):
    from lithium_easytrader.adapter import PrewarmResult

    adapter = DiagnosticAdapter(tmp_path, clock, ["SUBMITTED"])
    install = AsyncMock(side_effect=AssertionError("late observer installation"))
    monkeypatch.setattr(adapter, "_prepare_outcome_monitor", install)
    result = await adapter.execute_prepared_order(
        object(),
        ORDER,
        effective_dry_run=False,
        prepared=PrewarmResult(None, "#submit", adapter.locator, outcome_ready=True),
        first_dispatch_guard=AsyncMock(return_value=True),
    )
    assert result.status == "SUBMITTED"
    install.assert_not_awaited()


async def test_direct_adapter_reprepares_evidence_for_reused_ticket(tmp_path, clock, monkeypatch):
    from lithium_easytrader.adapter import PrewarmResult

    adapter = DiagnosticAdapter(tmp_path, clock, ["SUBMITTED", "SUBMITTED"])
    install = AsyncMock()
    monkeypatch.setattr(adapter, "_prepare_outcome_monitor", install)
    prepared = PrewarmResult(None, "#submit", adapter.locator, outcome_ready=True)
    for _ in range(2):
        result = await adapter.execute_prepared_order(
            object(),
            ORDER,
            effective_dry_run=False,
            prepared=prepared,
        )
        assert result.status == "SUBMITTED"
    assert install.await_count == 2
