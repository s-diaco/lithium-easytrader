"""First-submit tests use isolated pages, fake clock health, and a real local ledger."""

from __future__ import annotations

import asyncio
import glob
import json
import math
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path

import lithium_easytrader.scheduler as scheduler_module
from lithium_easytrader.adapter import EasyTraderAdapter, SessionCheckResult
from lithium_easytrader.auth import hash_password
from lithium_easytrader.browser import BrowserManager
from lithium_easytrader.config import OrderInput, SelectorsConfig, Settings
from lithium_easytrader.ledger import Ledger
from lithium_easytrader.scheduler import OrderScheduler
from lithium_easytrader.timeutil import ClockSyncStatus, now_tehran

HEALTHY_CLOCK = ClockSyncStatus(True, 0.1, 0.0, "test-clock")


class NullNotifier:
    async def notify_user(self, *args, **kwargs):
        pass


class MeasuredLedger(Ledger):
    def __init__(self, path):
        super().__init__(path)
        self.claim_ms = {}

    def try_claim_at_trigger(self, user_id, order_key):
        started = time.perf_counter()
        result = super().try_claim_at_trigger(user_id, order_key)
        self.claim_ms[order_key] = (time.perf_counter() - started) * 1000
        return result


class LocalAdapter(EasyTraderAdapter):
    """Real ticket preparation/click/outcome logic; no navigation or external session."""

    def __init__(self, path):
        super().__init__(
            SelectorsConfig(
                buy_tab=["#buy"],
                sell_tab=["#sell"],
                quantity_input=["#qty"],
                price_input=["#price"],
                submit_button=["#send"],
                success_indicators=[".ok"],
                error_indicators=[".err"],
                confirm_wait_ms=500,
            ),
            path,
        )
        self.measurements = {}
        self.alignments = {}
        self.prepared_at = {}

    async def check_session(self, page):
        return SessionCheckResult(True, "valid", "local mock", "about:blank")

    async def _capture_screenshot(self, *args):
        return None

    async def prewarm_order(self, page, order):
        await page.set_content("""<button id="buy">buy</button><button id="sell">sell</button>
            <input id="qty"><input id="price"><button id="send">send</button>
            <script>
            window.localClicks=[];
            document.querySelector('#send').addEventListener('click', () => {
                window.localClicks.push(performance.now());
                document.body.insertAdjacentHTML('beforeend', '<div class="ok">accepted</div>');
            });
            </script>""")
        prepared = await super().prewarm_order(page, order)
        start = time.time_ns() / 1e6
        browser_now = await page.evaluate("performance.now()")
        end = time.time_ns() / 1e6
        self.alignments[order.order_key] = ((start + end) / 2 - browser_now, (end - start) / 2)
        self.prepared_at[order.order_key] = now_tehran()
        return prepared

    async def execute_prepared_order(self, page, order, **kwargs):
        outcome = await super().execute_prepared_order(page, order, **kwargs)
        clicks = await page.evaluate("window.localClicks")
        assert outcome.status == "SUBMITTED", outcome.detail
        assert len(clicks) == 1
        call = outcome.attempt_timings[0].click_calls[0]
        alignment, uncertainty = self.alignments[order.order_key]
        self.measurements[order.order_key] = {
            "preparation_lead_ms": (
                order.execute_at_dt - self.prepared_at[order.order_key]
            ).total_seconds()
            * 1000,
            "call_lateness_ms": (
                datetime.fromisoformat(call.started_at) - order.execute_at_dt
            ).total_seconds()
            * 1000,
            "dom_lateness_estimate_ms": alignment
            + clicks[0]
            - order.execute_at_dt.timestamp() * 1000,
            "clock_mapping_uncertainty_ms": uncertainty,
            "click_duration_ms": call.duration_ms,
        }
        return outcome


def describe(values):
    values = sorted(values)
    return {
        "n": len(values),
        "median": round(statistics.median(values), 3),
        "p95": round(values[math.ceil(len(values) * 0.95) - 1], 3),
        "max": round(max(values), 3),
        "min": round(min(values), 3),
    }


async def test_first_submit_local_benchmark(tmp_path, monkeypatch, capsys):
    """Observational latency samples, not a hard-real-time upper-bound assertion."""
    monkeypatch.setattr(
        scheduler_module, "check_clock_sync", lambda _: HEALTHY_CLOCK, raising=False
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "shots",
        force_dry_run=False,
        broker_clock_sync_enabled=False,
        late_grace_seconds=5,
    )
    ledger = MeasuredLedger(settings.db_path)
    user = ledger.create_user("local-benchmark", hash_password("LocalBenchmark123!"))
    state = settings.user_storage_state_path(user.id)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text('{"cookies": [], "origins": []}')
    candidates = sorted(
        glob.glob(str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome"))
        + glob.glob(
            str(
                Path.home()
                / ".cache/ms-playwright"
                / "chromium_headless_shell-*/chrome-linux*/chrome-headless-shell"
            )
        )
    )
    browser = BrowserManager(state, executable_path=candidates[0] if candidates else "")
    adapter = LocalAdapter(settings.artifacts_dir)
    scheduler = OrderScheduler(settings, ledger, browser, adapter, NullNotifier())
    try:
        # Keep the browser warm across batches without changing order-page lifecycle.
        async with browser.page_lease():
            for workload, batches, count in (
                ("idle", 6, 1),
                ("concurrent", 3, 4),
                ("concurrent_6s_lead", 3, 4),
            ):
                rows = []
                for batch in range(batches):
                    target = now_tehran() + timedelta(
                        seconds=0.9
                        if count == 1
                        else 6
                        if workload == "concurrent_6s_lead"
                        else 1.5
                    )
                    inputs = [
                        OrderInput(
                            order_id=f"{workload}-{batch}-{index}",
                            symbol=f"LOCAL-{index}",
                            side="buy",
                            quantity=1,
                            price=100,
                            execute_at=target,
                            dry_run=False,
                        )
                        for index in range(count)
                    ]
                    ledger.import_orders(user.id, inputs, default_max_order_value=1_000_000)
                    orders = [ledger.get_order(user.id, item.order_id) for item in inputs]
                    await asyncio.gather(
                        *(scheduler._execute_order_lifecycle(order) for order in orders)
                    )
                    for order in orders:
                        result = ledger.get_order(user.id, order.order_key)
                        assert result.status == "SUBMITTED", result.last_error
                        row = adapter.measurements[order.order_key]
                        assert (
                            row["dom_lateness_estimate_ms"] + row["clock_mapping_uncertainty_ms"]
                            >= 0
                        )
                        row["claim_ms"] = ledger.claim_ms[order.order_key]
                        rows.append(row)
                report = {name: describe([row[name] for row in rows]) for name in rows[0]}
                report["preparation_missed_deadline_count"] = sum(
                    row["preparation_lead_ms"] < 0 for row in rows
                )
                report["early_call_count"] = sum(row["call_lateness_ms"] < 0 for row in rows)
                report["definitely_early_dom_count"] = sum(
                    row["dom_lateness_estimate_ms"] + row["clock_mapping_uncertainty_ms"] < 0
                    for row in rows
                )
                with capsys.disabled():
                    print(
                        "FIRST_SUBMIT " + json.dumps({"workload": workload, **report}), flush=True
                    )
    finally:
        await browser.shutdown()
