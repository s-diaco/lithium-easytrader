from __future__ import annotations

import asyncio
import functools
import glob
import http.server
import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from lithium_easytrader.adapter import (
    EasyTraderAdapter,
    PrewarmResult,
    _parse_oms_order_payload,
    is_auth_callback_url,
    is_login_redirect_url,
    normalize_numeric_text,
)
from lithium_easytrader.auth import hash_password
from lithium_easytrader.browser import BrowserManager
from lithium_easytrader.config import OrderInput, SelectorsConfig, load_selectors
from lithium_easytrader.ledger import Ledger

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
ROOT_DIR = Path(__file__).resolve().parent.parent


class _MockBrokerHandler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/auth-callback"):
            body = (
                b"<!doctype html><html><body>Completing OIDC login...<script>"
                b"setTimeout(function(){ window.location.replace('/mock_easytrader.html'); }, 950);"
                b"</script></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/slow-auth-callback"):
            body = (
                b"<!doctype html><html><body>Completing slow OIDC login...<script>"
                b"setTimeout(function(){ window.location.replace('/mock_easytrader.html'); },"
                b" 1350);</script></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/stuck-auth-callback"):
            body = b"<!doctype html><html><body>Stuck callback</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


@pytest.fixture()
def mock_broker_url() -> Iterator[str]:
    handler = functools.partial(_MockBrokerHandler, directory=str(FIXTURES_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/mock_easytrader.html"
    finally:
        server.shutdown()
        server.server_close()


def _find_chromium_executable() -> str:
    # Prefer standard Playwright bundled browser if installed, else check local cache
    roots = []
    env_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if env_path:
        roots.append(Path(env_path))
    roots.append(Path.home() / ".cache/ms-playwright")
    candidates: list[str] = []
    for root in roots:
        candidates.extend(
            sorted(
                glob.glob(str(root / "chromium-*/chrome-linux*/chrome"))
                + glob.glob(
                    str(root / "chromium_headless_shell-*" / "chrome-linux*/chrome-headless-shell")
                )
            )
        )
    return candidates[0] if candidates else ""


def test_normalize_numeric_text_handles_persian_and_commas() -> None:
    assert normalize_numeric_text("۱۲,۳۴۵") == "12345"
    assert normalize_numeric_text(" 100 000 ") == "100000"


def test_auth_callback_and_login_url_classification() -> None:
    cb_url = (
        "https://d.easytrader.ir/auth-callback?code=ABC&state=123&iss=https:%2F%2Flogin.emofid.com"
    )
    assert is_auth_callback_url(cb_url) is True
    assert is_login_redirect_url(cb_url) is False
    assert is_login_redirect_url("https://login.emofid.com/auth/realms/mofid") is True
    assert is_login_redirect_url("https://d.easytrader.ir/") is False


class _ProfilePage:
    def __init__(self, payload: object) -> None:
        self.payload = payload

    async def evaluate(self, _script: str, selector: str) -> object:
        assert selector == "desktop-footer .bottombar .font-bold > .truncate"
        if self.payload is _HANG:
            await asyncio.sleep(5)
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


_HANG = object()


@pytest.mark.asyncio
async def test_profile_account_read_miss_does_not_fail(tmp_path: Path) -> None:
    """A missing, blank, or stuck profile label stays empty and does not raise."""
    adapter = EasyTraderAdapter(load_selectors(ROOT_DIR / "selectors.yaml"), tmp_path)
    labeled = await adapter._read_profile_account(_ProfilePage("  کاربر آزمایشی \n"))
    assert labeled == "کاربر آزمایشی"
    assert await adapter._read_profile_account(_ProfilePage("   ")) == ""
    assert await adapter._read_profile_account(_ProfilePage(None)) == ""
    assert await adapter._read_profile_account(_ProfilePage(RuntimeError("detached"))) == ""
    started = time.monotonic()
    assert await adapter._read_profile_account(_ProfilePage(_HANG)) == ""
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_adapter_against_mock_easytrader(tmp_path: Path, mock_broker_url: str) -> None:
    selectors = load_selectors(ROOT_DIR / "selectors.yaml")
    selectors = selectors.model_copy(
        update={
            "base_url": mock_broker_url,
            "trade_url": mock_broker_url,
            "confirm_wait_ms": 900,
        }
    )

    artifacts_dir = tmp_path / "artifacts"
    storage_path = tmp_path / "storage_state.json"
    storage_path.write_text('{"cookies": [], "origins": []}', encoding="utf-8")

    browser = BrowserManager(
        storage_path,
        headless=True,
        executable_path=_find_chromium_executable(),
        idle_close_seconds=5,
    )
    adapter = EasyTraderAdapter(selectors, artifacts_dir)
    ledger = Ledger(tmp_path / "ledger.db")
    user = ledger.create_user("alice", hash_password("AlicePass123!"))

    ledger.import_orders(
        user.id,
        [
            OrderInput(
                order_id="mock-dry",
                symbol="فولاد",
                side="sell",
                quantity=250,
                price=5100,
                execute_at="2026-12-07T08:45:00+03:30",
                dry_run=True,
            ),
            OrderInput(
                order_id="mock-live-ok",
                symbol="فولاد",
                side="buy",
                quantity=100,
                price=5000,
                execute_at="2026-12-07T08:45:00+03:30",
                dry_run=False,
            ),
            OrderInput(
                order_id="mock-live-reject",
                symbol="فولاد",
                side="buy",
                quantity=999999,
                price=100,
                execute_at="2026-12-07T08:45:00+03:30",
                max_total_value=200_000_000,
                dry_run=False,
            ),
            OrderInput(
                order_id="mock-live-unknown",
                symbol="شستا",
                side="buy",
                quantity=10,
                price=77777,
                execute_at="2026-12-07T08:45:00+03:30",
                dry_run=False,
            ),
            OrderInput(
                order_id="mock-retry-ok",
                symbol="فولاد",
                side="buy",
                quantity=888888,
                price=100,
                execute_at="2026-12-07T08:45:00+03:30",
                max_total_value=200_000_000,
                retry_max_attempts=5,
                retry_window_ms=3000,
                retry_interval_ms=350,
                dry_run=False,
            ),
            OrderInput(
                order_id="mock-stale-toast",
                symbol="فولاد",
                side="buy",
                quantity=888889,
                price=100,
                execute_at="2026-12-07T08:45:00+03:30",
                max_total_value=200_000_000,
                retry_max_attempts=4,
                retry_window_ms=2500,
                retry_interval_ms=350,
                dry_run=False,
            ),
        ],
        default_max_order_value=500_000_000,
    )

    try:
        # 1. Valid session + selector diagnostics
        async with browser.page_lease() as page:
            session = await adapter.check_session(page)
            assert session.authenticated is True
            assert session.status == "valid"
            assert session.account == "کاربر آزمایشی"

            probes = await adapter.inspect_selectors(page, symbol="فولاد")
            probe_map = {p.group: p.count for p in probes}
            assert probe_map["authenticated_indicators"] > 0
            assert probe_map["quantity_input"] > 0
            assert probe_map["submit_button"] > 0

        # 2. Dry-run must NOT click submit and returns PrewarmResult
        dry_rec = ledger.get_order(user.id, "mock-dry")
        assert dry_rec is not None
        async with browser.page_lease() as page:
            prewarm_res = await adapter.prewarm_order(page, dry_rec)
            assert isinstance(prewarm_res, PrewarmResult)
            assert prewarm_res.screenshot_name is not None
            assert prewarm_res.screenshot_name.startswith(f"u{user.id}__")
            assert prewarm_res.submit_selector is not None
            assert (artifacts_dir / prewarm_res.screenshot_name).exists()
            outcome = await adapter.execute_prepared_order(
                page, dry_rec, effective_dry_run=True, prepared=prewarm_res
            )
            assert outcome.status == "DRY_RUN_DONE"
            assert outcome.attempts == 0
            submitted = await page.evaluate("window.__submittedOrders")
            assert submitted == []

        # 3. Live submit success using pre-bound submit handle -> SUBMITTED
        live_ok = ledger.get_order(user.id, "mock-live-ok")
        assert live_ok is not None
        async with browser.page_lease() as page:
            prepared_ok = await adapter.prewarm_order(page, live_ok)
            outcome = await adapter.execute_prepared_order(
                page, live_ok, effective_dry_run=False, prepared=prepared_ok
            )
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 1

        # 3b. A raised click cannot authorize a second click invocation
        async with browser.page_lease() as page:
            prepared_det = await adapter.prewarm_order(page, live_ok)
            await page.evaluate(
                """
                () => {
                  const oldBtn = document.getElementById('submit-btn');
                  const replacement = document.createElement('button');
                  replacement.type = 'submit';
                  replacement.textContent = 'ارسال سفارش';
                  oldBtn.replaceWith(replacement);
                }
                """
            )
            outcome_det = await adapter.execute_prepared_order(
                page, live_ok, effective_dry_run=False, prepared=prepared_det
            )
            assert outcome_det.status == "UNKNOWN"
            assert outcome_det.attempts == 1
            assert len(outcome_det.attempt_timings[0].click_calls) == 1
            assert await page.evaluate("window.__submittedOrders.length") == 0

        # 4. Explicit broker rejection -> FAILED
        live_rej = ledger.get_order(user.id, "mock-live-reject")
        assert live_rej is not None
        async with browser.page_lease() as page:
            prepared_rej = await adapter.prewarm_order(page, live_rej)
            outcome = await adapter.execute_prepared_order(
                page, live_rej, effective_dry_run=False, prepared=prepared_rej
            )
            assert outcome.status == "FAILED"
            assert outcome.attempts == 1

        # 4b. Bounded retry on early rejection obeys SEO >=300ms spacing (350ms) and succeeds
        retry_ok = ledger.get_order(user.id, "mock-retry-ok")
        assert retry_ok is not None
        async with browser.page_lease() as page:
            prepared_retry = await adapter.prewarm_order(page, retry_ok)
            outcome = await adapter.execute_prepared_order(
                page,
                retry_ok,
                effective_dry_run=False,
                prepared=prepared_retry,
                retry_max_attempts=retry_ok.retry_max_attempts,
                retry_window_ms=retry_ok.retry_window_ms,
                retry_interval_ms=retry_ok.retry_interval_ms,
            )
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 3
            submitted_retries = await page.evaluate("window.__submittedOrders")
            assert len(submitted_retries) == 3
            timings = outcome.attempt_timings
            assert len(timings) == 3
            for index, timing in enumerate(timings):
                assert len(timing.click_calls) == 1
                assert timing.phase_ms["outcome_poll"] >= 0
                if index:
                    call = timing.click_calls[0]
                    previous = timings[index - 1].click_calls[0]
                    # Browser timestamps are click events; Python timestamps bracket API calls.
                    # Compare elapsed gaps with bounds from each API call's full duration.
                    browser_gap = (
                        submitted_retries[index]["ts"] - submitted_retries[index - 1]["ts"]
                    )
                    assert call.gap_ms is not None
                    assert previous.duration_ms is not None
                    assert call.duration_ms is not None
                    assert call.gap_ms - previous.duration_ms - 5 <= browser_gap
                    assert browser_gap <= call.gap_ms + call.duration_ms + 5
            assert submitted_retries[1]["ts"] - submitted_retries[0]["ts"] >= 320.0
            assert submitted_retries[2]["ts"] - submitted_retries[1]["ts"] >= 320.0

        # 4c. Persistent stale error toast does not fool attempt #2
        stale_rec = ledger.get_order(user.id, "mock-stale-toast")
        assert stale_rec is not None
        async with browser.page_lease() as page:
            prepared_stale = await adapter.prewarm_order(page, stale_rec)
            outcome = await adapter.execute_prepared_order(
                page,
                stale_rec,
                effective_dry_run=False,
                prepared=prepared_stale,
                retry_max_attempts=stale_rec.retry_max_attempts,
                retry_window_ms=stale_rec.retry_window_ms,
                retry_interval_ms=stale_rec.retry_interval_ms,
            )
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 2

        # 4d. Non-matching retry_error_keywords fails fast on attempt 1
        kw_adapter = EasyTraderAdapter(
            selectors.model_copy(update={"retry_error_keywords": ["خارج از ساعت"]}),
            artifacts_dir,
        )
        async with browser.page_lease() as page:
            prepared_kw = await kw_adapter.prewarm_order(page, retry_ok)
            kw_outcome = await kw_adapter.execute_prepared_order(
                page,
                retry_ok,
                effective_dry_run=False,
                prepared=prepared_kw,
                retry_max_attempts=5,
                retry_window_ms=3000,
                retry_interval_ms=350,
            )
            assert kw_outcome.status == "FAILED"
            assert kw_outcome.attempts == 1

        # 5. Ambiguous no-toast -> keep clicking for the budget, then UNKNOWN
        live_unk = ledger.get_order(user.id, "mock-live-unknown")
        assert live_unk is not None
        async with browser.page_lease() as page:
            prepared_unk = await adapter.prewarm_order(page, live_unk)
            outcome = await adapter.execute_prepared_order(
                page,
                live_unk,
                effective_dry_run=False,
                prepared=prepared_unk,
                retry_max_attempts=3,
                retry_window_ms=3000,
                retry_interval_ms=350,
            )
            assert outcome.status == "UNKNOWN"
            assert outcome.attempts == 3
            submitted_unk = await page.evaluate("window.__submittedOrders")
            assert len(submitted_unk) == 3

        # Characterize reused identical toast nodes: a new notification can look stale.
        # This is a local hypothesis reproduction, not evidence of production DOM behavior.
        async with browser.page_lease() as page:
            await page.goto(mock_broker_url)
            await page.evaluate("""() => {
                window.testToast = document.createElement('div');
                window.testToast.className = 'toast-error';
                window.testToast.textContent = 'same rejection';
                document.body.appendChild(window.testToast);
            }""")
            assert await adapter._find_fresh_visible_indicator(page, [".toast-error"])
            await adapter._mark_visible_indicators(page, [".toast-error"])
            await page.evaluate("""() => {
                window.testToast.remove();
                window.testToast.textContent = 'same rejection';
                document.body.appendChild(window.testToast);
            }""")
            assert await adapter._find_fresh_visible_indicator(page, [".toast-error"]) is None
            await page.evaluate("window.testToast.textContent = 'different rejection'")
            assert await adapter._find_fresh_visible_indicator(page, [".toast-error"])
            # Batching must retain Playwright's selector engines and native visibility.
            for selector in [":text('different rejection')", 'text="different rejection"']:
                assert await adapter._find_fresh_visible_indicator(page, [selector]) == (
                    selector,
                    "different rejection",
                )
            await page.evaluate("window.testToast.style.display = 'none'")
            await adapter._mark_visible_indicators(page, [".toast-error"])
            await page.evaluate("window.testToast.textContent = 'hidden then shown'")
            await adapter._mark_visible_indicators(page, [".toast-error"])
            assert await adapter._find_fresh_visible_indicator(page, [".toast-error"]) is None
            await page.evaluate("window.testToast.style.display = ''")
            assert await adapter._find_fresh_visible_indicator(page, [".toast-error"]) == (
                ".toast-error",
                "hidden then shown",
            )
            await page.evaluate("window.testToast.style.visibility = 'hidden'")
            assert await adapter._find_fresh_visible_indicator(page, [".toast-error"]) is None
            await page.evaluate("""() => {
                window.testToast.style.visibility = '';
                window.testToast.style.opacity = '0';
            }""")
            assert await adapter._find_fresh_visible_indicator(page, [".toast-error"])

        # 6. OIDC /auth-callback settling >800ms resolves cleanly to valid session
        base_host_url = mock_broker_url.rsplit("/", 1)[0]
        adapter_cb = EasyTraderAdapter(
            selectors.model_copy(
                update={
                    "trade_url": (
                        f"{base_host_url}/auth-callback?code=ABC&iss=https:%2F%2Flogin.emofid.com"
                    ),
                }
            ),
            artifacts_dir,
        )
        async with browser.page_lease() as page:
            settled = await adapter_cb.check_session(page)
            assert settled.authenticated is True
            assert settled.status == "valid"

        # 6b. OIDC /slow-auth-callback finishing during post-settle grace resolves valid
        adapter_slow_cb = EasyTraderAdapter(
            selectors.model_copy(
                update={
                    "trade_url": f"{base_host_url}/slow-auth-callback?code=SLOW",
                    "navigation_timeout_ms": 1200,
                }
            ),
            artifacts_dir,
        )
        async with browser.page_lease() as page:
            slow_settled = await adapter_slow_cb.check_session(page)
            assert slow_settled.authenticated is True
            assert slow_settled.status == "valid"

        # 7. Stuck OIDC callback past settle timeout reports expired
        adapter_stuck_cb = EasyTraderAdapter(
            selectors.model_copy(
                update={
                    "trade_url": f"{base_host_url}/stuck-auth-callback?code=ABC",
                    "navigation_timeout_ms": 1200,
                }
            ),
            artifacts_dir,
        )
        async with browser.page_lease() as page:
            stuck = await adapter_stuck_cb.check_session(page)
            assert stuck.authenticated is False
            assert stuck.status == "expired"

        # 8. Login mode redirect/prompt -> expired
        adapter_login = EasyTraderAdapter(
            selectors.model_copy(update={"trade_url": f"{mock_broker_url}?login_mode=1"}),
            artifacts_dir,
        )
        async with browser.page_lease(close_immediately=True) as page:
            expired = await adapter_login.check_session(page)
            assert expired.authenticated is False
            assert expired.status == "expired"
            assert expired.account == ""

        # 9. Isolated BrowserContexts per user storage_state_path
        state_a = tmp_path / "user_a.json"
        state_b = tmp_path / "user_b.json"
        state_a.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
        state_b.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
        async with (
            browser.page_lease(storage_state_path=state_a) as page_a,
            browser.page_lease(storage_state_path=state_b) as page_b,
        ):
            await page_a.goto(mock_broker_url)
            await page_b.goto(mock_broker_url)
            await page_a.evaluate("localStorage.setItem('who', 'alice')")
            await page_b.evaluate("localStorage.setItem('who', 'bob')")
            assert await page_a.evaluate("localStorage.getItem('who')") == "alice"
            assert await page_b.evaluate("localStorage.getItem('who')") == "bob"

            # 10. persist_storage_state saves active context & skips stale contexts
            assert await browser.persist_storage_state(state_a) is True
            saved_a = state_a.read_text(encoding="utf-8")
            assert "alice" in saved_a
            assert (state_a.stat().st_mode & 0o777) == 0o600

            state_b.write_text(
                '{"cookies": [], "origins": [{"origin": "uploaded"}]}',
                encoding="utf-8",
            )
            await browser.reset_session(state_b)
            assert await browser.persist_storage_state(state_b) is False
            assert "uploaded" in state_b.read_text(encoding="utf-8")
    finally:
        await browser.shutdown()


@pytest.mark.asyncio
async def test_outcome_monitor_freshness_and_transient_evidence(tmp_path):
    from lithium_easytrader.outcomes import OutcomeMonitor

    browser = BrowserManager(tmp_path / "state.json", executable_path=_find_chromium_executable())
    scenarios = [
        (
            "replace",
            "",
            "document.body.insertAdjacentHTML('beforeend','<div class=ok>accepted</div>');",
            "SUBMITTED",
            "fresh_indicator",
        ),
        (
            "ancestor",
            '<div class="ok">accepted</div>',
            "document.body.className='theme-change';",
            "UNKNOWN",
            "no_fresh_signal",
        ),
        ("stale", '<div class="ok">accepted</div>', "", "UNKNOWN", "no_fresh_signal"),
        (
            "reinsert",
            '<div class="ok">accepted</div>',
            "const el=document.querySelector('.ok'); el.remove(); document.body.append(el);",
            "SUBMITTED",
            "fresh_indicator",
        ),
        (
            "show",
            '<div class="ok" style="display:none">accepted</div>',
            "document.querySelector('.ok').style.display='block';",
            "SUBMITTED",
            "fresh_indicator",
        ),
        (
            "transient",
            "",
            "document.body.insertAdjacentHTML('beforeend',"
            "'<div class=ok>accepted</div>'); "
            "setTimeout(()=>document.querySelector('.ok').remove(),0);",
            "SUBMITTED",
            "fresh_indicator",
        ),
        (
            "conflict",
            "",
            "document.body.insertAdjacentHTML('beforeend',"
            "'<div class=ok>accepted</div><div class=err>rejected</div>');",
            "UNKNOWN",
            "conflicting_or_overflowed_evidence",
        ),
        (
            "unrelated",
            "",
            "document.body.insertAdjacentHTML('beforeend','<span>unrelated text</span>');",
            "UNKNOWN",
            "no_fresh_signal",
        ),
        (
            "overflow",
            "",
            "for(let n=0;n<80;n++) document.body.insertAdjacentHTML('beforeend',"
            "'<div class=ok>accepted '+n+'</div>');",
            "UNKNOWN",
            "conflicting_or_overflowed_evidence",
        ),
    ]
    try:
        for name, initial, action, status, reason in scenarios:
            async with browser.page_lease() as page:
                await page.set_content(f'<button id="submit">send</button>{initial}')
                monitor = await OutcomeMonitor.install(page, [".ok"], [".err"], ["#submit"])
                if name == "replace":
                    await page.evaluate("""() => {
                        document.querySelector('button').outerHTML =
                            '<button id="submit">send</button>';
                    }""")
                await page.evaluate(
                    "action => document.querySelector('button').onclick = new Function(action)",
                    action,
                )
                await page.click("button")
                evidence = await monitor.read()
                assert (evidence.status, evidence.reason) == (status, reason), name
                assert evidence.generation == 1
                assert evidence.click_ms is not None
                data = await page.evaluate("window.__leOutcome.read()")
                assert len(data["journal"]) <= 64
                await monitor.close()
                assert await page.evaluate("typeof window.__leOutcome") == "undefined"

        # Preserve native Playwright-only text selectors without querying them as CSS.
        async with browser.page_lease() as page:
            await page.set_content('<button id="submit">send</button>')
            monitor = await OutcomeMonitor.install(page, [':text("accepted")'], [], ["#submit"])
            await page.evaluate("""() => document.querySelector('button').onclick = () => {
                document.body.insertAdjacentHTML('beforeend','<div>accepted</div>');
            }""")
            await page.click("button")
            assert (await monitor.read()).status == "SUBMITTED"
            await monitor.close()
            await page.set_content('<button id="submit">send</button>')
            monitor = await OutcomeMonitor.install(
                page, ['[role="alert"]:has-text("accepted")'], [], ["#submit"]
            )
            await page.evaluate("""() => document.querySelector('button').onclick = () => {
                document.body.insertAdjacentHTML('beforeend','<div role="alert">accepted</div>');
                setTimeout(() => document.querySelector('[role=alert]').remove(), 0);
            }""")
            await page.click("button")
            assert (await monitor.read()).status == "SUBMITTED"
            await page.goto("about:blank")
            assert (await monitor.read()).reason == "observer_unavailable"

        # A native text-filtered rejection selector must not retain its old
        # classification when the same toast changes to a different message.
        async with browser.page_lease() as page:
            await page.set_content(
                '<button id="submit">send</button><div role="alert">rejected</div>'
            )
            monitor = await OutcomeMonitor.install(
                page, [], ['[role="alert"]:text("rejected")'], ["#submit"]
            )
            await page.evaluate("""() => document.querySelector('button').onclick = () => {
                document.querySelector('[role=alert]').textContent = 'accepted';
            }""")
            await page.click("button")
            assert (await monitor.read()).status == "UNKNOWN"
            await monitor.close()

        async with browser.page_lease() as page:
            await page.set_content('<button id="submit">send</button>')
            monitor = await OutcomeMonitor.install(page, [], [':text("error")'], ["#submit"])
            await page.evaluate("""() => document.querySelector('button').onclick = () => {
                document.body.insertAdjacentHTML('beforeend','<div>error</div>');
            }""")
            await page.click("button")
            evidence = await monitor.read()
            assert evidence.status == "UNKNOWN"
            assert evidence.reason == "weak_error_indicator"
            await monitor.close()

        async with browser.page_lease() as page:
            await page.set_content('<button id="submit">send</button>')
            monitor = await OutcomeMonitor.install(page, [".ok"], [':text("خطا")'], ["#submit"])
            await page.evaluate("""() => document.querySelector('button').onclick = () => {
                document.body.insertAdjacentHTML('beforeend',
                    '<div class="ok">filled</div><div>خطا</div>');
            }""")
            await page.click("button")
            evidence = await monitor.read()
            assert evidence.status == "SUBMITTED", evidence.reason
            assert evidence.reason == "fresh_indicator"
    finally:
        await browser.shutdown()


@pytest.mark.asyncio
async def test_local_click_gap_measurements(tmp_path, capsys):
    """Small mock workload; prints observations, not a real-time/network guarantee."""
    import json
    import statistics
    from types import SimpleNamespace

    from lithium_easytrader.config import SelectorsConfig

    browser = BrowserManager(tmp_path / "state.json", executable_path=_find_chromium_executable())
    selectors = SelectorsConfig(
        submit_button=["#send"],
        success_indicators=[".ok"],
        error_indicators=[".err"],
        confirm_wait_ms=600,
        confirm_poll_ms=50,
    )
    adapter = EasyTraderAdapter(selectors, tmp_path / "shots")
    try:
        for delay in (0, 200):
            async with browser.page_lease() as page:
                await page.set_content('<button id="send">send</button><div id="message"></div>')
                await page.evaluate(
                    """delay => {
                    let attempt=0; window.clicks=[];
                    document.querySelector('button').onclick=()=>{
                        window.clicks.push(performance.now()); attempt++;
                        const status=attempt===6?'ok':'err';
                        setTimeout(()=>{
                            const el=document.querySelector('#message');
                            el.className=status; el.textContent=status;
                        },delay);
                    };
                }""",
                    delay,
                )
                result = await adapter.execute_prepared_order(
                    page,
                    SimpleNamespace(user_id=1, order_key="local-benchmark"),
                    effective_dry_run=False,
                    retry_max_attempts=6,
                    retry_window_ms=5000,
                    retry_interval_ms=350,
                )
                assert result.status == "SUBMITTED"
                timestamps = await page.evaluate("window.clicks")
                assert len(timestamps) == 6
                gaps = [b - a for a, b in zip(timestamps, timestamps[1:], strict=False)]
                calls = [t.click_calls[0].gap_ms for t in result.attempt_timings[1:]]
                assert all(gap >= 340 for gap in gaps)

                def summary(values):
                    ordered = sorted(values)
                    return {
                        "median": round(statistics.median(values), 2),
                        "p95_nearest_rank": round(ordered[-1], 2),
                        "max": round(max(values), 2),
                    }

                with capsys.disabled():
                    print(
                        "LOCAL_TIMING "
                        + json.dumps(
                            {
                                "response_delay_ms": delay,
                                "gap_samples": len(gaps),
                                "browser_click_gap_ms": summary(gaps),
                                "python_call_gap_ms": summary(calls),
                                "gap_overhead_above_350_ms": summary([g - 350 for g in gaps]),
                            }
                        )
                    )
    finally:
        await browser.shutdown()


@pytest.mark.asyncio
async def test_in_page_click_js_absolute_target_and_disabled_button(tmp_path):
    """IN_PAGE_CLICK_JS waits for target_epoch_ms without firing early and skips disabled."""
    import time as py_time

    from lithium_easytrader.adapter import IN_PAGE_CLICK_JS

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")
    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    try:
        async with browser.page_lease() as page:
            await page.set_content("<button id='send'>send</button>")
            await page.evaluate(
                """() => {
                    window.__clicks = [];
                    document.querySelector('#send').addEventListener('click', () => {
                        window.__clicks.push(Date.now());
                    });
                }"""
            )
            target_epoch_ms = py_time.time() * 1000.0 + 45.0
            payload = await page.locator("#send").evaluate(IN_PAGE_CLICK_JS, target_epoch_ms)
            clicks = await page.evaluate("() => window.__clicks")
            assert len(clicks) == 1
            assert clicks[0] >= int(target_epoch_ms)
            assert payload["event"]["dispatched"] is True
            assert isinstance(payload["event"]["started_epoch_ms"], (int, float))

        async with browser.page_lease() as page:
            await page.set_content("<button id='send' disabled>send</button>")
            await page.evaluate(
                """() => {
                    window.__clicks = [];
                    document.querySelector('#send').addEventListener('click', () => {
                        window.__clicks.push(performance.now());
                    });
                }"""
            )
            payload = await page.locator("#send").evaluate(
                IN_PAGE_CLICK_JS, py_time.time() * 1000.0
            )
            clicks = await page.evaluate("() => window.__clicks")
            assert clicks == []
            assert payload["event"]["dispatched"] is False
            assert payload["event"]["disabled"] is True
    finally:
        await browser.shutdown()


@pytest.mark.asyncio
async def test_monitor_overflow_returns_unknown(tmp_path):
    """Overflowed journal must return UNKNOWN."""
    from lithium_easytrader.outcomes import OutcomeMonitor

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")
    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    try:
        async with browser.page_lease() as page:
            await page.set_content('<button id="submit">send</button>')
            monitor = await OutcomeMonitor.install(page, [".ok"], [".err"], ["#submit"])
            await page.evaluate(
                """() => document.querySelector('button').onclick = () => {
                    document.body.insertAdjacentHTML('beforeend', '<div class="ok">filled</div>');
                    for (let n = 0; n < 80; n++) {
                        document.body.insertAdjacentHTML(
                            'beforeend', '<div class="err">e' + n + '</div>'
                        );
                    }
                }"""
            )
            await page.click("button")
            evidence = await monitor.read()
            assert evidence.status == "UNKNOWN"
            assert evidence.reason == "conflicting_or_overflowed_evidence"
    finally:
        await browser.shutdown()


@pytest.mark.asyncio
async def test_in_page_click_exceptions_and_disabled_button(tmp_path):
    """Sync throw or evaluate error yields UNKNOWN; disabled button fails before clicking."""
    from datetime import timedelta
    from types import SimpleNamespace

    from lithium_easytrader.config import SelectorsConfig
    from lithium_easytrader.timeutil import now_tehran

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")
    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(
        SelectorsConfig(
            submit_button=["#send"],
            success_indicators=[".ok"],
            error_indicators=[".err"],
            confirm_wait_ms=500,
            confirm_poll_ms=20,
        ),
        tmp_path / "shots",
    )
    try:
        # Part A: Sync throw inside btn.click() resolves IN_PAGE_CLICK_JS and returns UNKNOWN.
        async with browser.page_lease() as page:
            await page.set_content("<button id='send'>send</button>")
            await page.evaluate(
                "() => { document.querySelector('#send').click = "
                "() => { throw new Error('boom'); }; }"
            )
            t1 = now_tehran() + timedelta(milliseconds=10)
            outcome = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="in-page-js-throw"),
                effective_dry_run=False,
                retry_max_attempts=2,
                initial_click_at=t1,
            )
            assert outcome.status == "UNKNOWN"
            assert outcome.attempt_timings[0].reason == "click_call_exception"
            assert outcome.attempt_timings[0].click_calls[0].result == "RAISED"

        # Part C: Disabled submit button fails cleanly with 0 attempts.
        async with browser.page_lease() as page:
            await page.set_content("<button id='send' disabled>send</button>")
            t1 = now_tehran() + timedelta(milliseconds=10)
            outcome = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="in-page-disabled"),
                effective_dry_run=False,
                retry_max_attempts=2,
                initial_click_at=t1,
            )
            assert outcome.status == "FAILED"
            assert outcome.attempts == 0
            assert outcome.attempt_timings[0].reason == "submit_button_disabled"
    finally:
        await browser.shutdown()

    # Part B: submit_loc.evaluate() raising after dispatch starts returns UNKNOWN (never FAILED).
    async def failing_eval(script, target_epoch_ms):
        _ = (script, target_epoch_ms)
        raise RuntimeError("Target closed")

    failing_loc = SimpleNamespace(evaluate=failing_eval)
    unit_adapter = EasyTraderAdapter(SelectorsConfig(confirm_wait_ms=500), tmp_path)

    async def fake_resolve(*args, **kwargs):
        _ = (args, kwargs)
        return failing_loc

    async def fake_shot(*args):
        _ = args
        return None

    unit_adapter._resolve_submit_locator = fake_resolve  # type: ignore[method-assign]
    unit_adapter._capture_screenshot = fake_shot  # type: ignore[method-assign]
    t1 = now_tehran() + timedelta(milliseconds=10)
    prepared = PrewarmResult(None, "#send", failing_loc, outcome_ready=True)

    async def allow() -> bool:
        return True

    unit_outcome = await unit_adapter.execute_prepared_order(
        SimpleNamespace(),
        SimpleNamespace(user_id=1, order_key="in-page-eval-raise"),
        effective_dry_run=False,
        prepared=prepared,
        first_dispatch_guard=allow,
        retry_max_attempts=2,
        initial_click_at=t1,
    )
    assert unit_outcome.status == "UNKNOWN"
    assert unit_outcome.attempts == 1
    assert unit_outcome.attempt_timings[0].click_calls[0].result == "RAISED"
    assert unit_outcome.attempt_timings[0].reason == "click_call_exception"


@pytest.mark.asyncio
async def test_in_page_single_click_and_retry_on_rejection(tmp_path):
    """Single in-page click fails fast with 1 attempt and retries after 350ms when allowed."""
    import time
    from datetime import timedelta
    from types import SimpleNamespace

    from lithium_easytrader.config import SelectorsConfig
    from lithium_easytrader.timeutil import now_tehran

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")
    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(
        SelectorsConfig(
            submit_button=["#send"],
            success_indicators=[".ok"],
            error_indicators=[".err"],
            confirm_wait_ms=800,
            confirm_poll_ms=20,
        ),
        tmp_path / "shots",
    )
    try:
        async with browser.page_lease() as page:
            await page.set_content("<button id='send'>send</button>")
            await page.evaluate(
                """() => {
                    window.__clicks = [];
                    document.querySelector('#send').addEventListener('click', () => {
                        window.__clicks.push(performance.now());
                        document.body.insertAdjacentHTML(
                            'beforeend', '<div class="err">rejected</div>'
                        );
                    });
                }"""
            )
            t1 = now_tehran() + timedelta(milliseconds=10)
            started = time.perf_counter()
            outcome = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="in-page-single-fail"),
                effective_dry_run=False,
                retry_max_attempts=1,
                retry_window_ms=0,
                initial_click_at=t1,
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            clicks = await page.evaluate("() => window.__clicks")
            assert len(clicks) == 1
            assert outcome.status == "FAILED"
            assert outcome.attempts == 1
            assert len(outcome.attempt_timings) == 1
            assert len(outcome.attempt_timings[0].click_calls) == 1
            assert elapsed_ms < 500.0

        async with browser.page_lease() as page:
            await page.set_content("<button id='send'>send</button>")
            await page.evaluate(
                """() => {
                    window.__clicks = [];
                    let hits = 0;
                    document.querySelector('#send').addEventListener('click', () => {
                        hits += 1;
                        window.__clicks.push(performance.now());
                        const html = hits === 1
                            ? '<div class="err">8701 early</div>'
                            : '<div class="ok">filled</div>';
                        document.body.insertAdjacentHTML('beforeend', html);
                    });
                }"""
            )
            t1 = now_tehran() + timedelta(milliseconds=10)
            outcome = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="in-page-retry-ok"),
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=2000,
                retry_interval_ms=350,
                initial_click_at=t1,
            )
            clicks = await page.evaluate("() => window.__clicks")
            assert len(clicks) == 2
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 2
            assert [t.click_calls[0].dispatch_method for t in outcome.attempt_timings] == [
                "in_page_js",
                "playwright",
            ]
    finally:
        await browser.shutdown()


@pytest.mark.asyncio
async def test_telemetry_captures_button_state_signals_and_mutating_http(tmp_path):
    """Capture button disabled transitions, toast signals, and sanitized HTTP metadata."""
    import http.server
    import json
    import threading
    from datetime import timedelta
    from types import SimpleNamespace

    from lithium_easytrader.config import SelectorsConfig
    from lithium_easytrader.timeutil import now_tehran

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    html = b"""<!doctype html><html><body>
    <button id="send">send</button>
    <script>
      const btn = document.querySelector('#send');
      btn.addEventListener('click', () => {
        btn.disabled = true;
        fetch('/ping?ignore=1').catch(() => {});
        fetch('/submit?secret=first', {
          method: 'POST',
          body: JSON.stringify({token: 'hidden1'}),
        }).then(() => {
          document.body.insertAdjacentHTML('beforeend', '<div class="ok">filled ok</div>');
        });
      });
    </script></body></html>"""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"ok":true}' if self.path.startswith("/ping") else html
            ctype = "application/json" if self.path.startswith("/ping") else "text/html"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            body = b'{"accepted":true}'
            self.send_response_only(201)
            self.send_header("Date", "Tue, 15 Dec 2026 05:15:00 GMT")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(
        SelectorsConfig(
            submit_button=["#send"],
            success_indicators=[".ok"],
            error_indicators=[".err"],
            confirm_wait_ms=1000,
            confirm_poll_ms=20,
        ),
        tmp_path / "shots",
    )
    try:
        async with browser.page_lease() as page:
            await page.goto(
                f"http://127.0.0.1:{port}/?token=topsecret",
                wait_until="domcontentloaded",
            )
            t1 = now_tehran() + timedelta(milliseconds=10)
            outcome = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="telemetry-e2e"),
                effective_dry_run=False,
                retry_max_attempts=1,
                initial_click_at=t1,
            )
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 1
            first = outcome.attempt_timings[0]
            assert first.click_calls[0].dispatch_method == "in_page_js"
            assert first.click_calls[0].button_disabled_before is False
            assert first.click_calls[0].button_disabled_after is True
            assert first.click_trusted is False
            assert first.matched_text == "filled ok"
            assert [s["status"] for s in first.observed_signals] == ["SUBMITTED"]
            assert [s["text"] for s in first.observed_signals] == ["filled ok"]
            assert all(
                s["after_click_ms"] is not None and s["after_click_ms"] >= 0
                for s in first.observed_signals
            )
            assert len(outcome.http_responses) == 1
            item = outcome.http_responses[0]
            assert item["method"] == "POST"
            assert item["host"] == f"127.0.0.1:{port}"
            assert item["path"] == "/submit"
            assert item["status"] == 201
            assert item["date_header"] == "Tue, 15 Dec 2026 05:15:00 GMT"
            assert item["received_at"] is not None
            assert item["response_rtt_ms"] is not None and item["response_rtt_ms"] >= 0
            serialized = json.dumps(list(outcome.http_responses))
            assert "secret" not in serialized
            assert "hidden" not in serialized
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


def test_parse_oms_order_payload_sanitized_outcomes() -> None:
    rej = _parse_oms_order_payload(
        {
            "isSuccessful": False,
            "id": "secret-order-id-123",
            "message": "8701: ساعت مجاز ثبت سفارش از 08:45 تا 12:30 است. ",
            "omsError": [
                {
                    "error": "8701: ساعت مجاز ثبت سفارش از 08:45 تا 12:30 است.",
                    "code": 8701,
                    "name": "OmsCustomError",
                }
            ],
        },
        status_code=200,
    )
    assert rej.status == "FAILED"
    assert rej.selector == "api:order:OmsCustomError:8701"
    assert "8701" in rej.text
    assert rej.api_summary["isSuccessful"] is False
    assert rej.api_summary["oms_errors"] == [{"code": 8701, "name": "OmsCustomError"}]
    dumped_rej = json.dumps(rej.api_summary)
    assert "id" not in rej.api_summary
    assert "secret-order-id-123" not in dumped_rej
    assert "secret-order-id-123" not in rej.text

    ok = _parse_oms_order_payload(
        {"isSuccessful": True, "id": "secret-acc-456", "message": "Registered", "omsError": []},
        status_code=200,
    )
    assert ok.status == "SUBMITTED"
    assert ok.selector == "api:order:http_200:ok"
    assert "secret-acc-456" not in json.dumps(ok.api_summary)

    # Ambiguous HTTP 5xx without explicit failure stays UNKNOWN (status=None)
    assert _parse_oms_order_payload(None, status_code=502).status is None
    assert _parse_oms_order_payload({}, status_code=504).status is None
    assert _parse_oms_order_payload({"isSuccessful": False}, status_code=500).status == "FAILED"

    # Explicit 4xx rejection
    bad = _parse_oms_order_payload(None, status_code=400)
    assert bad.status == "FAILED"
    assert bad.selector == "api:order:http_400"


def test_api_outcome_buffer_cursor_isolation_and_late_submitted() -> None:
    from lithium_easytrader.adapter import _ApiOutcomeBuffer

    buf = _ApiOutcomeBuffer(started_mono=time.perf_counter())
    buf.first_click_cursor = buf.mark()
    seq1 = buf.alloc_seq(101)
    cursor_attempt2 = buf.mark()
    assert cursor_attempt2 == 1

    # Late rejection for attempt 1 must not fail attempt 2
    buf.record(seq=seq1, status="FAILED", selector="api:order:OmsCustomError:8701", text="8701")
    assert buf.evaluate(cursor_attempt2) is None

    # Late acceptance from attempt 1 must immediately settle as SUBMITTED even on attempt 2's poll
    buf_ok = _ApiOutcomeBuffer(started_mono=time.perf_counter())
    buf_ok.first_click_cursor = buf_ok.mark()
    s1 = buf_ok.alloc_seq(201)
    cur2 = buf_ok.mark()
    buf_ok.record(seq=s1, status="SUBMITTED", selector="api:order:http_200:ok", text="ok")
    res = buf_ok.evaluate(cur2)
    assert res is not None
    assert res[0] == ("SUBMITTED", "api:order:http_200:ok", "ok")


@pytest.mark.asyncio
async def test_chromium_order_api_json_outcome_and_prewarm_server_time(tmp_path) -> None:
    """Real Chromium validates prewarm oms_server_time and API JSON 8701 retry -> SUBMITTED."""
    from dataclasses import asdict
    from types import SimpleNamespace

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    html = b"""<!doctype html><html><body>
    <div id="auth">ready</div>
    <button id="buy" type="button">Buy</button>
    <input id="qty" type="text">
    <input id="price" type="text">
    <button id="send" type="button">Send</button>
    <script>
      fetch('/easy/api/account/server-time/' + Date.now()).catch(() => {});
      let hits = 0;
      document.querySelector('#send').addEventListener('click', () => {
        hits += 1;
        fetch('/core/api/v2/order?token=hidden-qs', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({attempt: hits, token: 'hidden-req-tok'}),
        }).catch(() => {});
      });
    </script></body></html>"""

    post_calls = {"n": 0}

    class _OmsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/easy/api/account/server-time/"):
                body = b'{"diff": 123, "serverTimestamp": 1771305000123}'
                ctype = "application/json"
            else:
                body = html
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            post_calls["n"] += 1
            if post_calls["n"] == 1:
                body = json.dumps(
                    {
                        "isSuccessful": False,
                        "id": "secret-id-1",
                        "message": "8701: ساعت مجاز ثبت سفارش",
                        "omsError": [
                            {
                                "code": 8701,
                                "name": "OmsCustomError",
                                "error": "8701: ساعت مجاز",
                            }
                        ],
                    }
                ).encode("utf-8")
            else:
                body = json.dumps(
                    {
                        "isSuccessful": True,
                        "id": "secret-order-id-999",
                        "message": "registered",
                        "omsError": [],
                    }
                ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OmsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(
        SelectorsConfig(
            trade_url=f"http://127.0.0.1:{port}/",
            authenticated_indicators=["#auth"],
            buy_tab=["#buy"],
            quantity_input=["#qty"],
            price_input=["#price"],
            submit_button=["#send"],
            success_indicators=[".ok"],
            error_indicators=[".err"],
            confirm_wait_ms=1000,
            confirm_poll_ms=20,
        ),
        tmp_path / "shots",
    )
    fake_order = SimpleNamespace(
        user_id=1,
        order_key="api-e2e-1",
        symbol="\u0641\u0648\u0644\u0627\u062f",
        side="buy",
        quantity=10,
        price=5000,
    )
    try:
        async with browser.page_lease() as page:
            prepared = await adapter.prewarm_order(page, fake_order)
            assert prepared.oms_server_time is not None
            assert prepared.oms_server_time["status"] == 200
            assert prepared.oms_server_time["diff_ms"] == 123.0
            assert prepared.oms_server_time["server_timestamp_ms"] == 1771305000123

            outcome = await adapter.execute_prepared_order(
                page,
                fake_order,
                effective_dry_run=False,
                prepared=prepared,
                retry_max_attempts=3,
                retry_window_ms=3000,
                retry_interval_ms=300,
            )
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 2
            first, second = outcome.attempt_timings
            assert first.outcome == "FAILED"
            assert first.evidence_source == "broker_api"
            assert first.matched_selector == "api:order:OmsCustomError:8701"
            assert second.outcome == "SUBMITTED"
            assert second.evidence_source == "broker_api"
            assert second.matched_selector == "api:order:http_200:ok"

            assert len(outcome.http_responses) == 2
            assert outcome.http_responses[0]["path"] == "/core/api/v2/order"
            assert outcome.http_responses[0]["isSuccessful"] is False
            assert outcome.http_responses[0]["oms_errors"] == [
                {"code": 8701, "name": "OmsCustomError"}
            ]
            assert outcome.http_responses[1]["isSuccessful"] is True

            serialized = json.dumps(
                {
                    "http": list(outcome.http_responses),
                    "timings": [asdict(t) for t in outcome.attempt_timings],
                }
            )
            assert "secret-order-id-999" not in serialized
            assert "secret-id-1" not in serialized
            assert "hidden-req-tok" not in serialized
            assert "hidden-qs" not in serialized
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_poll_weak_error_indicator_waits_for_broker_api_outcome(
    tmp_path: Path,
) -> None:
    """Weak text error hits keep polling for delayed broker_api outcomes without missed wakeups."""
    from lithium_easytrader.adapter import _API_CURSOR, _API_OUTCOMES, _ApiOutcomeBuffer
    from lithium_easytrader.config import SelectorsConfig
    from lithium_easytrader.outcomes import OutcomeEvidence

    selectors = SelectorsConfig(confirm_wait_ms=800, confirm_poll_ms=400)
    adapter = EasyTraderAdapter(selectors, tmp_path / "shots")
    page = object()

    weak_ev = OutcomeEvidence(
        status="UNKNOWN",
        selector=":text('خطا')",
        text="",
        reason="weak_error_indicator",
    )

    class _FakeMonitor:
        def __init__(self, read_fn) -> None:
            self._read_fn = read_fn
            self.last = OutcomeEvidence()
            self.wait_calls = 0

        async def read(self) -> OutcomeEvidence:
            self.last = await self._read_fn()
            return self.last

        async def wait(self, timeout_s: float) -> None:
            self.wait_calls += 1
            await asyncio.sleep(timeout_s)

    # Case A: weak_error_indicator observed first, broker_api FAILED arrives 40 ms later.
    async def _read_weak() -> OutcomeEvidence:
        return weak_ev

    mon_a = _FakeMonitor(_read_weak)
    adapter._monitors[page] = mon_a  # type: ignore[assignment]
    buf_a = _ApiOutcomeBuffer(started_mono=time.perf_counter())
    seq_a = buf_a.alloc_seq()

    async def _deliver_api_fail() -> None:
        await asyncio.sleep(0.04)
        buf_a.record(
            seq=seq_a,
            status="FAILED",
            selector="api:order:PriceIsNotInRangeError:7003",
            text="PriceIsNotInRangeError:7003",
        )

    t_buf = _API_OUTCOMES.set(buf_a)
    t_cur = _API_CURSOR.set(0)
    try:
        deliver = asyncio.create_task(_deliver_api_fail())
        started = time.perf_counter()
        status, selector, detail = await adapter._poll_submission_outcome(
            page  # type: ignore[arg-type]
        )
        elapsed = time.perf_counter() - started
        await deliver
    finally:
        _API_CURSOR.reset(t_cur)
        _API_OUTCOMES.reset(t_buf)
    assert status == "FAILED"
    assert selector == "api:order:PriceIsNotInRangeError:7003"
    assert "PriceIsNotInRangeError:7003" in detail
    assert elapsed < 0.35

    # Case B: api_buf SUBMITTED completes *during* await monitor.read(); must return
    # immediately without calling monitor.wait() (no missed wakeup).
    buf_b = _ApiOutcomeBuffer(started_mono=time.perf_counter())
    seq_b = buf_b.alloc_seq()

    async def _read_during_api() -> OutcomeEvidence:
        await asyncio.sleep(0.01)
        buf_b.record(
            seq=seq_b,
            status="SUBMITTED",
            selector="api:order:http_200:ok",
            text="isSuccessful=true",
        )
        return weak_ev

    mon_b = _FakeMonitor(_read_during_api)
    adapter._monitors[page] = mon_b  # type: ignore[assignment]
    t_buf = _API_OUTCOMES.set(buf_b)
    t_cur = _API_CURSOR.set(0)
    try:
        status, selector, detail = await adapter._poll_submission_outcome(
            page  # type: ignore[arg-type]
        )
    finally:
        _API_CURSOR.reset(t_cur)
        _API_OUTCOMES.reset(t_buf)
    assert status == "SUBMITTED"
    assert selector == "api:order:http_200:ok"
    assert detail == "isSuccessful=true"
    assert mon_b.wait_calls == 0

    # Case C: weak_error_indicator with no API or strong DOM signal waits until deadline
    # and returns UNKNOWN while preserving reason="weak_error_indicator".
    c_selectors = SelectorsConfig(confirm_wait_ms=500, confirm_poll_ms=50)
    c_adapter = EasyTraderAdapter(c_selectors, tmp_path / "shots")
    c_calls = 0

    async def _read_weak_then_none() -> OutcomeEvidence:
        nonlocal c_calls
        c_calls += 1
        if c_calls == 1:
            return weak_ev
        return OutcomeEvidence(status="UNKNOWN", reason="no_fresh_signal")

    mon_c = _FakeMonitor(_read_weak_then_none)
    c_adapter._monitors[page] = mon_c  # type: ignore[assignment]
    started_c = time.perf_counter()
    status, selector, detail = await c_adapter._poll_submission_outcome(
        page  # type: ignore[arg-type]
    )
    elapsed_c = time.perf_counter() - started_c
    assert (status, selector, detail) == ("UNKNOWN", ":text('خطا')", "")
    assert mon_c.last.reason == "weak_error_indicator"
    assert elapsed_c >= 0.45

    # Case D: fallback polling path (page not in adapter._monitors) also keeps polling
    # on weak ':text(...)' error matches until broker_api FAILED arrives.
    d_selectors = SelectorsConfig(
        confirm_wait_ms=800,
        confirm_poll_ms=400,
        error_indicators=[":text('خطا')"],
        success_indicators=[".ok"],
    )
    d_adapter = EasyTraderAdapter(d_selectors, tmp_path / "shots")
    d_page = object()

    async def _fake_find_fresh(
        _page: object, candidates: list[str]
    ) -> tuple[str, str] | None:
        if candidates == d_adapter.selectors.error_indicators:
            return (":text('خطا')", "خطا در سفارش")
        return None

    d_adapter._find_fresh_visible_indicator = _fake_find_fresh  # type: ignore[method-assign]
    buf_d = _ApiOutcomeBuffer(started_mono=time.perf_counter())
    seq_d = buf_d.alloc_seq()

    async def _deliver_fallback_fail() -> None:
        await asyncio.sleep(0.04)
        buf_d.record(
            seq=seq_d,
            status="FAILED",
            selector="api:order:PriceIsNotInRangeError:7003",
            text="PriceIsNotInRangeError:7003",
        )

    t_buf = _API_OUTCOMES.set(buf_d)
    t_cur = _API_CURSOR.set(0)
    try:
        deliver_d = asyncio.create_task(_deliver_fallback_fail())
        started_d = time.perf_counter()
        status, selector, detail = await d_adapter._poll_submission_outcome(
            d_page  # type: ignore[arg-type]
        )
        elapsed_d = time.perf_counter() - started_d
        await deliver_d
    finally:
        _API_CURSOR.reset(t_cur)
        _API_OUTCOMES.reset(t_buf)
    assert status == "FAILED"
    assert selector == "api:order:PriceIsNotInRangeError:7003"
    assert "PriceIsNotInRangeError:7003" in detail
    assert elapsed_d < 0.35


@pytest.mark.asyncio
async def test_chromium_weak_dom_error_toast_does_not_preempt_broker_api_retry(
    tmp_path: Path,
) -> None:
    """Real Chromium click rendering ':text(\"خطا\")' waits for broker_api and retries."""
    from types import SimpleNamespace

    from lithium_easytrader.config import SelectorsConfig

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    html_body = (
        "<!doctype html><html><head><meta charset='utf-8'></head><body>"
        "<button id='send'>ارسال سفارش</button>"
        "<div id='toast'></div>"
        "<script>"
        "let n = 0;"
        "document.querySelector('#send').addEventListener('click', () => {"
        "  n += 1;"
        "  if (n === 1) {"
        "    document.querySelector('#toast').innerHTML = '<div>خطا در سفارش</div>';"
        "  }"
        "  fetch('/core/api/v2/order', {"
        "    method: 'POST',"
        "    headers: {'Content-Type': 'application/json'},"
        "    body: JSON.stringify({attempt: n})"
        "  });"
        "});"
        "</script></body></html>"
    ).encode()

    state = {"posts": 0}
    lock = threading.Lock()

    class _RaceHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_body)))
            self.end_headers()
            self.wfile.write(html_body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            if self.path != "/core/api/v2/order":
                self.send_response(404)
                self.end_headers()
                return
            with lock:
                state["posts"] += 1
                num = state["posts"]
            if num == 1:
                time.sleep(0.06)
                payload = {
                    "isSuccessful": False,
                    "omsError": [{"code": 8701, "name": "OmsCustomError"}],
                    "message": "8701: خطا در ارسال سفارش",
                }
            else:
                payload = {"isSuccessful": True}
            raw = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RaceHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(
        SelectorsConfig(
            submit_button=["#send"],
            success_indicators=[".ok"],
            error_indicators=[":text('خطا')"],
            confirm_wait_ms=800,
            confirm_poll_ms=250,
        ),
        tmp_path / "shots",
    )
    try:
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            outcome = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="weak-dom-broker-api-race"),
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=3000,
                retry_interval_ms=250,
            )
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 2
            assert outcome.attempt_timings[0].outcome == "FAILED"
            assert outcome.attempt_timings[0].evidence_source == "broker_api"
            assert outcome.attempt_timings[0].matched_selector == "api:order:OmsCustomError:8701"
            assert outcome.attempt_timings[1].outcome == "SUBMITTED"
            assert outcome.attempt_timings[1].evidence_source == "broker_api"
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_in_page_click_uses_browser_started_epoch_and_falls_back(tmp_path, monkeypatch):
    """Uses event.started_epoch_ms to avoid asymmetric CDP IPC skew, falling back when absent."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from lithium_easytrader.config import SelectorsConfig
    from lithium_easytrader.timeutil import TEHRAN_TZ

    t0 = datetime(2026, 12, 18, 8, 45, 0, tzinfo=TEHRAN_TZ)
    clock = {"ms": 0.0}

    monkeypatch.setattr(
        "lithium_easytrader.adapter.now_tehran",
        lambda: t0 + timedelta(milliseconds=clock["ms"]),
    )
    monkeypatch.setattr(
        "lithium_easytrader.adapter.time.perf_counter",
        lambda: clock["ms"] / 1000.0,
    )

    event_payload: dict[str, object] = {}

    async def fake_eval(script, target_epoch_ms):
        _ = (script, target_epoch_ms)
        clock["ms"] += 100.0
        return {
            "origin": 1000.0,
            "resolved_at": 1000.0,
            "event": dict(event_payload),
        }

    adapter = EasyTraderAdapter(SelectorsConfig(confirm_wait_ms=500), tmp_path)
    fake_loc = SimpleNamespace(evaluate=fake_eval)

    async def fake_resolve(*args, **kwargs):
        _ = (args, kwargs)
        return fake_loc

    async def fake_poll(*args, **kwargs):
        _ = (args, kwargs)
        return "SUBMITTED", ".ok", "ok"

    async def fake_shot(*args):
        _ = args
        return None

    adapter._resolve_submit_locator = fake_resolve  # type: ignore[method-assign]
    adapter._poll_submission_outcome = fake_poll  # type: ignore[method-assign]
    adapter._capture_screenshot = fake_shot  # type: ignore[method-assign]

    # Case A: started_epoch_ms reflects asymmetric 80ms send + 20ms return IPC
    event_payload.update(
        {
            "started": 1000.0,
            "started_epoch_ms": (t0 + timedelta(milliseconds=80)).timestamp() * 1000.0,
            "completed": 1005.0,
            "dispatched": True,
            "disabled": False,
            "disabled_after": False,
            "connected": True,
            "error": None,
        }
    )
    out_a = await adapter.execute_prepared_order(
        object(),
        SimpleNamespace(user_id=1, order_key="epoch-skew"),
        effective_dry_run=False,
        initial_click_at=t0,
    )
    assert out_a.attempt_timings[0].click_calls[0].started_at == (
        t0 + timedelta(milliseconds=80)
    ).isoformat()

    # Case B: missing started_epoch_ms falls back to symmetric ipc_half_ms (50ms)
    clock["ms"] = 0.0
    event_payload.pop("started_epoch_ms", None)
    out_b = await adapter.execute_prepared_order(
        object(),
        SimpleNamespace(user_id=1, order_key="epoch-fallback"),
        effective_dry_run=False,
        initial_click_at=t0,
    )
    assert out_b.attempt_timings[0].click_calls[0].started_at == (
        t0 + timedelta(milliseconds=50)
    ).isoformat()


@pytest.mark.asyncio
async def test_measure_click_to_send_chromium_restore_monitor_and_safety(tmp_path):
    """measure_click_to_send handles 1+3 clicks, ignores RUM, resets monitor, and fails safely."""
    import http.server
    import json
    import threading
    from types import SimpleNamespace

    from lithium_easytrader.config import SelectorsConfig

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    server_mode = {"mode": "reject_8701"}
    received_prices: list[int] = []

    html = b"""<!doctype html><html><body>
    <div id="auth">ready</div>
    <button id="buy" type="button">Buy</button>
    <input id="qty" type="text">
    <input id="price" type="text">
    <div data-cy="oms-order-form-submit-button-buy">
      <button id="send" type="button">Send</button>
    </div>
    <script>
      document.querySelector('#send').addEventListener('click', () => {
        const priceVal = Number(document.querySelector('#price').value || '0');
        fetch('/intake/v2/rum/events', {method: 'POST', body: '{}'}).catch(() => {});
        setTimeout(() => {
          fetch('/core/api/v2/order', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({price: priceVal}),
          }).then(() => {
            document.body.insertAdjacentHTML(
              'beforeend', '<div class="err-card">8701 card</div>'
            );
          });
        }, 25);
      });
    </script></body></html>"""

    class _ProbeHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            if self.path.startswith("/intake/"):
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            with suppress(Exception):
                received_prices.append(int(json.loads(raw).get("price", 0)))
            if server_mode["mode"] == "accept":
                body = b'{"isSuccessful": true}'
            else:
                body = json.dumps(
                    {
                        "isSuccessful": False,
                        "omsError": [{"code": 8701, "name": "OmsCustomError"}],
                        "message": "8701: outside hours",
                    }
                ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(
        SelectorsConfig(
            trade_url=f"http://127.0.0.1:{port}/",
            authenticated_indicators=["#auth"],
            buy_tab=["#buy"],
            quantity_input=["#qty"],
            price_input=["#price"],
            submit_button=["#send"],
            success_indicators=[".ok"],
            error_indicators=[":text('8701')"],
        ),
        tmp_path / "shots",
    )
    fake_order = SimpleNamespace(
        user_id=1,
        order_key="probe-e2e",
        symbol="فولاد",
        side="buy",
        quantity=10,
        price=6800,
    )
    try:
        async with browser.page_lease() as page:
            prepared = await adapter.prewarm_order(page, fake_order)
            # 1) Normal 1+3 sampling with 3400, ignores RUM, restores 6800 & resets monitor
            res = await adapter.measure_click_to_send(
                page,
                fake_order,
                prepared,
                probe_price=3400,
                probe_count=3,
                min_interval_s=0.05,
                batch_deadline_mono=time.perf_counter() + 10.0,
            )
            assert res.touched_form is True
            assert res.restored_ok is True
            assert res.unexpected_accept is False
            assert res.abort_reason is None
            assert res.warmup_ms is not None and res.warmup_ms >= 15.0
            assert len(res.warm_samples_ms) == 3
            assert all(s >= 15.0 for s in res.warm_samples_ms)
            assert received_prices == [3400, 3400, 3400, 3400]
            assert await page.locator("#price").input_value() == "6800"
            assert res.refreshed_screenshot is not None
            mon = adapter._monitors[page]
            evidence = await mon.read()
            assert evidence.generation == 0
            assert evidence.reason == "no_fresh_signal"

            # 2) Unexpected acceptance aborts immediately after click 1 and restores price
            received_prices.clear()
            server_mode["mode"] = "accept"
            acc_res = await adapter.measure_click_to_send(
                page,
                fake_order,
                prepared,
                probe_price=3400,
                probe_count=3,
                min_interval_s=0.05,
                batch_deadline_mono=time.perf_counter() + 10.0,
            )
            assert acc_res.unexpected_accept is True
            assert acc_res.abort_reason == "probe_unexpectedly_accepted"
            assert len(received_prices) == 1
            assert acc_res.restored_ok is True
            assert await page.locator("#price").input_value() == "6800"

            # 3) Restore failure sets restored_ok=False when price cannot be restored
            server_mode["mode"] = "reject_8701"
            await page.evaluate(
                """() => {
                    const el = document.querySelector('#price');
                    const proto = HTMLInputElement.prototype;
                    const orig = Object.getOwnPropertyDescriptor(proto, 'value');
                    Object.defineProperty(el, 'value', {
                        get() { return orig.get.call(this); },
                        set(v) {
                            if (String(v) === '6800') return;
                            orig.set.call(this, v);
                        }
                    });
                    el.addEventListener('input', () => {
                        if (orig.get.call(el) === '6800') orig.set.call(el, '3400');
                    });
                }"""
            )
            bad_restore = await adapter.measure_click_to_send(
                page,
                fake_order,
                prepared,
                probe_price=3400,
                probe_count=2,
                min_interval_s=0.05,
                batch_deadline_mono=time.perf_counter() + 10.0,
            )
            assert bad_restore.touched_form is True
            assert bad_restore.restored_ok is False

        # 4) confirm_button configured skips sampling immediately without touching form
        confirm_adapter = EasyTraderAdapter(
            SelectorsConfig(confirm_button=["#confirm"]),
            tmp_path / "shots",
        )
        skip_res = await confirm_adapter.measure_click_to_send(
            object(),
            fake_order,
            None,
            probe_price=3400,
            batch_deadline_mono=time.perf_counter() + 10.0,
        )
        assert skip_res.touched_form is False
        assert skip_res.restored_ok is True
        assert skip_res.abort_reason == "confirm_button_configured"
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_in_page_click_js_spin_precision_and_past_target(tmp_path):
    """IN_PAGE_CLICK_JS wakes early and spins cleanly to hit target_epoch_ms tightly."""
    import time as py_time

    from lithium_easytrader.adapter import IN_PAGE_CLICK_JS

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")
    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    try:
        async with browser.page_lease() as page:
            await page.set_content("<button id='send'>send</button>")
            await page.evaluate("() => 1")
            drifts: list[float] = []
            for _ in range(3):
                target_epoch_ms = py_time.time() * 1000.0 + 80.0
                payload = await page.locator("#send").evaluate(IN_PAGE_CLICK_JS, target_epoch_ms)
                ev = payload["event"]
                assert ev["dispatched"] is True
                drift = float(ev["started_epoch_ms"]) - target_epoch_ms
                assert drift >= -1.0
                drifts.append(drift)
            assert min(drifts) <= 10.0
            assert max(drifts) <= 25.0

            past_target = py_time.time() * 1000.0 - 25.0
            t0 = py_time.perf_counter()
            payload_past = await page.locator("#send").evaluate(IN_PAGE_CLICK_JS, past_target)
            elapsed_ms = (py_time.perf_counter() - t0) * 1000.0
            assert payload_past["event"]["dispatched"] is True
            assert elapsed_ms < 50.0
    finally:
        await browser.shutdown()


@pytest.mark.asyncio
async def test_probe_in_page_oms_clock_chromium(tmp_path):
    """probe_in_page_oms_clock runs warm RTT-compensated fetches, keepalive, 401, and timeout."""
    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    html = b"<!doctype html><html><body>ready</body></html>"
    state = {"mode": "ok", "calls": 0, "headers": [], "paths": []}
    lock = threading.Lock()

    class _ClockHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/easy/api/account/server-time/"):
                with lock:
                    state["calls"] += 1
                    idx = state["calls"]
                    state["headers"].append({k.lower(): v for k, v in self.headers.items()})
                    state["paths"].append(self.path)
                    mode = state["mode"]
                if mode == "slow":
                    time.sleep(0.5)
                elif mode == "ok" and idx == 1:
                    time.sleep(0.03)
                elif mode == "ok":
                    time.sleep(0.004)
                if mode == "unauth":
                    body = b'{"error":"unauthorized"}'
                    self.send_response(401)
                else:
                    server_ts = int(time.time() * 1000) + 120
                    body = json.dumps({"diff": 120, "serverTimestamp": server_ts}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ClockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(SelectorsConfig(), tmp_path / "shots")
    st_url = f"http://127.0.0.1:{port}/easy/api/account/server-time"
    try:
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            await page.context.add_cookies(
                [
                    {
                        "name": "session_secret",
                        "value": "top-secret-cookie",
                        "url": f"http://127.0.0.1:{port}/",
                    }
                ]
            )

            # 1) Full warmup + 4 warm probes -> accurate RTT-compensated offset & no cache headers
            res = await adapter.probe_in_page_oms_clock(
                page, st_url, probe_count=4, warmup=True, interval_ms=10, timeout_s=2.5
            )
            assert res.ok is True
            assert res.keepalive_only is False
            assert res.probes_attempted == 5
            assert res.probes_valid == 4
            assert res.probes_kept >= 2
            assert res.offset_ms is not None and abs(res.offset_ms - 120.0) < 40.0
            assert res.rtt_ms is not None and res.rtt_ms > 0
            assert all(
                "cache-control" not in hdrs and "pragma" not in hdrs for hdrs in state["headers"]
            )
            serialized = json.dumps(list(res.samples))
            assert "top-secret-cookie" not in serialized
            assert "session_secret" not in serialized
            assert set(res.samples[0].keys()) <= {"index", "status", "rtt_ms", "offset_ms", "error"}

            # 2) Keep-alive only -> single probe
            state["calls"] = 0
            ka = await adapter.probe_in_page_oms_clock(
                page, st_url, probe_count=1, warmup=False, interval_ms=0, timeout_s=2.0
            )
            assert ka.ok is True
            assert ka.keepalive_only is True
            assert ka.probes_attempted == 1
            assert ka.probes_valid == 1
            assert state["calls"] == 1

            # 3) HTTP 401 -> stops immediately after 1 request
            state["calls"] = 0
            state["mode"] = "unauth"
            unauth = await adapter.probe_in_page_oms_clock(
                page, st_url, probe_count=4, warmup=True, interval_ms=10, timeout_s=2.0
            )
            assert unauth.ok is False
            assert unauth.reason == "http_401"
            assert state["calls"] == 1

            # 4) Timeout -> returns ok=False, reason="timeout"
            state["mode"] = "slow"
            timed_out = await adapter.probe_in_page_oms_clock(
                page, st_url, probe_count=2, warmup=True, interval_ms=10, timeout_s=0.25
            )
            assert timed_out.ok is False
            assert timed_out.reason == "timeout"
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_inflight_and_ambiguous_order_post_retry_guard_chromium(tmp_path):
    """Retries wait for in-flight POSTs, retry on 8701, and halt on 500/requestfailed/timeout."""
    from datetime import timedelta
    from types import SimpleNamespace

    from lithium_easytrader.timeutil import now_tehran

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    html = b"""<!doctype html><html><body>
    <button id="send" type="button">Send</button>
    <script>
      let hits = 0;
      document.querySelector('#send').addEventListener('click', () => {
        hits += 1;
        fetch('/core/api/v2/order', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({attempt: hits}),
        }).catch(() => {});
      });
    </script></body></html>"""

    scenario = {"name": "slow_accept", "posts": 0}
    lock = threading.Lock()

    class _GuardHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            with lock:
                scenario["posts"] += 1
                num = scenario["posts"]
                name = scenario["name"]
            if name == "slow_accept":
                time.sleep(0.55)
                code, payload = 200, {"isSuccessful": True}
            elif name == "slow_8701_then_ok":
                if num == 1:
                    time.sleep(0.40)
                    code, payload = 200, {
                        "isSuccessful": False,
                        "omsError": [{"code": 8701, "name": "OmsCustomError"}],
                        "message": "8701: outside hours",
                    }
                else:
                    code, payload = 200, {"isSuccessful": True}
            elif name == "http_500":
                code, payload = 500, {"error": "internal"}
            elif name == "short_window_accept":
                time.sleep(0.50)
                code, payload = 200, {"isSuccessful": True}
            else:
                code, payload = 200, {"isSuccessful": True}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GuardHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(
        SelectorsConfig(
            submit_button=["#send"],
            success_indicators=[".ok"],
            error_indicators=[".err"],
            confirm_wait_ms=1200,
            confirm_poll_ms=25,
        ),
        tmp_path / "shots",
    )
    try:
        # 1) Slow accepted POST #1 (550ms > retry_interval_ms=250ms) suppresses Attempt 2
        scenario.update({"name": "slow_accept", "posts": 0})
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            out1 = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="guard-slow-accept"),
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=2000,
                retry_interval_ms=250,
                initial_click_at=now_tehran() + timedelta(milliseconds=10),
            )
            assert out1.status == "SUBMITTED"
            assert out1.attempts == 1
            assert scenario["posts"] == 1
            assert len(out1.http_responses) == 1

        # 2) Slow 8701 POST #1 (400ms > 250ms) waits for 8701, then retries Attempt 2 -> SUBMITTED
        scenario.update({"name": "slow_8701_then_ok", "posts": 0})
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            out2 = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="guard-slow-8701"),
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=2000,
                retry_interval_ms=250,
                initial_click_at=now_tehran() + timedelta(milliseconds=10),
            )
            assert out2.status == "SUBMITTED"
            assert out2.attempts == 2
            assert scenario["posts"] == 2

        # 3a) HTTP 500 on POST #1 halts retries safely as UNKNOWN
        scenario.update({"name": "http_500", "posts": 0})
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            out3a = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="guard-http-500"),
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=2000,
                retry_interval_ms=250,
                initial_click_at=now_tehran() + timedelta(milliseconds=10),
            )
            assert out3a.status == "UNKNOWN"
            assert out3a.attempts == 1
            assert scenario["posts"] == 1
            assert out3a.attempt_timings[-1].retry_stop_reason == "ambiguous_order_post_response"

        # 3b) Aborted requestfailed on POST #1 halts retries safely as UNKNOWN
        scenario.update({"name": "http_500", "posts": 0})
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            await page.route("**/core/api/v2/order", lambda route: route.abort("failed"))
            out3b = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="guard-req-failed"),
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=2000,
                retry_interval_ms=250,
                initial_click_at=now_tehran() + timedelta(milliseconds=10),
            )
            assert out3b.status == "UNKNOWN"
            assert out3b.attempts == 1
            assert out3b.attempt_timings[-1].retry_stop_reason == "ambiguous_order_post_response"
            assert out3b.http_responses[0].get("request_failed")

        # 4) Short retry_window_ms (250ms) stops retry without clicking Attempt 2 and catches OK
        scenario.update({"name": "short_window_accept", "posts": 0})
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            out4 = await adapter.execute_prepared_order(
                page,
                SimpleNamespace(user_id=1, order_key="guard-short-window"),
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=250,
                retry_interval_ms=250,
                initial_click_at=now_tehran() + timedelta(milliseconds=10),
            )
            assert out4.status == "SUBMITTED"
            assert out4.attempts == 1
            assert scenario["posts"] == 1
            assert out4.attempt_timings[-1].retry_stop_reason == "inflight_order_post_unresolved"
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_probe_in_page_oms_clock_auth_header_capture_and_privacy_chromium(tmp_path):
    """prewarm_order captures same-origin Authorization in memory for probe_in_page_oms_clock."""
    from types import SimpleNamespace

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    token_1 = "Bearer secret-oms-token-xyz"
    token_2 = "Bearer refreshed-oms-token-2"
    html = b"""<!doctype html><html><body>
    <div id="auth-ok">ok</div>
    <button id="buy" type="button">Buy</button>
    <button id="sell" type="button">Sell</button>
    <input id="qty" value="" />
    <input id="price" value="" />
    <button id="submit" type="button">Submit</button>
    <script>
      fetch('/easy/api/account/server-time/1', {
        method: 'GET',
        headers: { Authorization: 'Bearer secret-oms-token-xyz', Accept: 'application/json' },
      });
    </script>
    </body></html>"""
    seen: list[tuple[str, str, dict[str, str]]] = []
    lock = threading.Lock()

    class _AuthClockHandler(http.server.BaseHTTPRequestHandler):
        def _write_cors(self):
            origin = self.headers.get("Origin")
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Credentials", "true")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")

        def do_OPTIONS(self):
            self.send_response(204)
            self._write_cors()
            self.end_headers()

        def do_GET(self):
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            if self.path.startswith("/easy/api/account/server-time/"):
                with lock:
                    seen.append((self.headers.get("Host", ""), self.path, hdrs))
                auth = hdrs.get("authorization", "")
                if auth in (token_1, token_2):
                    server_ts = int(time.time() * 1000) + 95
                    body = json.dumps({"diff": 95, "serverTimestamp": server_ts}).encode()
                    self.send_response(200)
                else:
                    body = b'{"error":"unauthorized"}'
                    self.send_response(401)
                self._write_cors()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AuthClockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}/"
    st_url = f"http://127.0.0.1:{port}/easy/api/account/server-time"
    cross_url = f"http://localhost:{port}/easy/api/account/server-time"
    selectors = SelectorsConfig(
        base_url=base,
        trade_url=base,
        authenticated_indicators=["#auth-ok"],
        login_indicators=[],
        buy_tab=["#buy"],
        sell_tab=["#sell"],
        quantity_input=["#qty"],
        price_input=["#price"],
        submit_button=["#submit"],
    )
    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(selectors, tmp_path / "shots")
    order = SimpleNamespace(
        user_id=1,
        order_key="auth-probe-test",
        symbol="فولاد",
        side="buy",
        quantity=10,
        price=5000,
    )
    try:
        async with browser.page_lease() as page:
            # 1) Before any capture, probe has no header and hits 401
            await page.set_content("<!doctype html><html><body>blank</body></html>")
            before = await adapter.probe_in_page_oms_clock(
                page, st_url, probe_count=2, warmup=True, interval_ms=10, timeout_s=2.0
            )
            assert before.ok is False
            assert before.auth_header_used is False

            # 2) prewarm_order passively captures same-origin Authorization header
            seen.clear()
            prepared = await adapter.prewarm_order(page, order)
            res = await adapter.probe_in_page_oms_clock(
                page, st_url, probe_count=3, warmup=True, interval_ms=10, timeout_s=2.5
            )
            assert res.ok is True
            assert res.auth_header_used is True
            assert res.offset_ms is not None and abs(res.offset_ms - 95.0) < 60.0
            probe_hdrs = [h for _host, path, h in seen if path != "/easy/api/account/server-time/1"]
            assert probe_hdrs
            assert all(h.get("authorization") == token_1 for h in probe_hdrs)
            assert all("cache-control" not in h and "pragma" not in h for h in probe_hdrs)

            # 3) Privacy: token never appears in PrewarmResult, OmsClockProbeResult, or samples
            leaked_targets = (
                repr(prepared) + repr(res) + json.dumps(list(res.samples))
            )
            assert "secret-oms-token-xyz" not in leaked_targets
            assert "Bearer" not in leaked_targets

            # 4) Origin scoping: different origin does NOT receive cached Authorization
            seen.clear()
            cross = await adapter.probe_in_page_oms_clock(
                page, cross_url, probe_count=1, warmup=False, interval_ms=0, timeout_s=2.0
            )
            assert cross.ok is False
            assert cross.auth_header_used is False
            assert cross.reason == "http_401"
            assert all("authorization" not in h for _host, _path, h in seen)

            # 5) Explicit auth_header works even without a cache entry for that origin
            seen.clear()
            explicit = await adapter.probe_in_page_oms_clock(
                page,
                cross_url,
                probe_count=1,
                warmup=False,
                interval_ms=0,
                timeout_s=2.0,
                auth_header=token_2,
            )
            assert explicit.ok is True
            assert explicit.auth_header_used is True
            assert seen and seen[-1][2].get("authorization") == token_2
            assert "refreshed-oms-token-2" not in repr(explicit)

            # 6) Page reference is cached now and cleared on close
            assert page in adapter._page_auth_headers
            closed_page = page
        await asyncio.sleep(0.05)
        assert closed_page not in adapter._page_auth_headers
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_capture_request_auth_async_all_headers_fallback(tmp_path):
    """_capture_request_auth_async falls back to req.all_headers() when sync headers lack auth."""

    class _StubPage:
        def __init__(self):
            self.on_close = None

        def once(self, event, cb):
            if event == "close":
                self.on_close = cb

    class _StubReq:
        headers: dict[str, str] = {}

        async def all_headers(self):
            return {"Authorization": "Bearer sw-header-token"}

    adapter = EasyTraderAdapter(SelectorsConfig(), tmp_path / "shots")
    page = _StubPage()
    await adapter._capture_request_auth_async(
        page,
        _StubReq(),
        "https://api-mts.orbis.easytrader.ir/easy/api/account/server-time/123",
    )
    assert (
        adapter._get_page_auth_header(
            page,
            "https://api-mts.orbis.easytrader.ir/easy/api/account/server-time",
        )
        == "Bearer sw-header-token"
    )
    assert (
        adapter._get_page_auth_header(page, "https://d.easytrader.ir/api/other")
        is None
    )
    assert page.on_close is not None
    page.on_close(page)
    assert page not in adapter._page_auth_headers


@pytest.mark.asyncio
async def test_in_page_direct_fetch_capture_dispatch_retry_and_privacy_chromium(tmp_path):
    """in_page_fetch captures XHR/fetch pre-network, dispatches via fetch, and retries 8701."""
    from datetime import timedelta
    from types import SimpleNamespace

    from lithium_easytrader.timeutil import now_tehran

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    token = "Bearer secret-fetch-token-999"
    isin = "IRO1FOLD0001"
    old_dt = "2026-12-21T05:14:00.000Z"
    page_html_template = b"""<!doctype html><html><body>
    <input id="qty" value="10" />
    <input id="price" value="7220" />
    <button id="submit" type="button">Send</button>
    <div id="status"></div>
    <script>
      const origFetchRef = window.fetch.bind(window);
      document.querySelector('#submit').addEventListener('click', () => {
        const body = JSON.stringify({
          order: {
            price: Number(document.querySelector('#price').value),
            quantity: Number(document.querySelector('#qty').value),
            side: 0,
            validityType: 74,
            createDateTime: '__OLD_DT__',
            commission: 0.003712,
            symbolIsin: '__ISIN__',
            symbolName: 'test-sym',
            orderModelType: 0,
            totalValue: 72200,
            orderFrom: 34,
          }
        });
        if ('__TRANSPORT__' === 'xhr') {
          const xhr = new XMLHttpRequest();
          xhr.open('POST', '/core/api/v2/order', true);
          xhr.setRequestHeader('Content-Type', 'application/json');
          xhr.setRequestHeader('Authorization', '__TOKEN__');
          xhr.setRequestHeader('X-Custom-Trace', 'safe-x-hdr');
          xhr.setRequestHeader('Cache-Control', 'no-cache');
          xhr.onload = () => {
            window.__xhrLoadCount = (window.__xhrLoadCount || 0) + 1;
            try {
              const obj = JSON.parse(xhr.responseText);
              document.querySelector('#status').textContent = String(obj.message || '');
            } catch (_) {}
          };
          xhr.send(body);
        } else {
          // Simulate cached window.fetch captured before hook; page calls window.fetch directly
          // here to verify the wrapped window.fetch path intercepts cleanly.
          window.fetch('/core/api/v2/order', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'Authorization': '__TOKEN__',
              'Pragma': 'no-cache',
            },
            body,
          }).then((r) => r.json()).then((obj) => {
            document.querySelector('#status').textContent = String(obj.message || '');
          });
        }
      });
    </script>
    </body></html>"""

    scenario = {"mode": "ok", "posts": []}
    lock = threading.Lock()

    class _OrderHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path.startswith("/core/api/v2/order"):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                with lock:
                    idx = len(scenario["posts"]) + 1
                    scenario["posts"].append((idx, hdrs, raw))
                    mode = scenario["mode"]
                if mode == "slow_ok":
                    time.sleep(0.55)
                    resp = {"isSuccessful": True, "id": "ord-secret-1"}
                elif mode == "retry_8701" and idx == 1:
                    resp = {
                        "isSuccessful": False,
                        "message": "8701: outside hours",
                        "omsError": [{"code": 8701, "name": "OmsCustomError", "error": "8701"}],
                    }
                else:
                    resp = {"isSuccessful": True, "id": "ord-secret-2"}
                body = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            transport = "xhr" if self.path.startswith("/xhr") else "fetch"
            html = (
                page_html_template.replace(b"__TRANSPORT__", transport.encode())
                .replace(b"__TOKEN__", token.encode())
                .replace(b"__ISIN__", isin.encode())
                .replace(b"__OLD_DT__", old_dt.encode())
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OrderHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    selectors = SelectorsConfig(
        quantity_input=["#qty"],
        price_input=["#price"],
        submit_button=["#submit"],
    )
    browser = BrowserManager(tmp_path / "state.json", executable_path=executable)
    adapter = EasyTraderAdapter(selectors, tmp_path / "shots")
    order = SimpleNamespace(
        user_id=1,
        order_key="direct-fetch-test",
        symbol="فولاد",
        side="buy",
        quantity=10,
        price=7220,
    )
    prepared = PrewarmResult(None, "#submit", None, outcome_ready=True)
    try:
        # 1) XHR capture -> ZERO network hits, privacy, refreshed createDateTime, SUBMITTED
        scenario.update({"mode": "ok", "posts": []})
        async with browser.page_lease() as page:
            assert await adapter.install_order_capture_hook(page) is True
            await page.goto(f"http://127.0.0.1:{port}/xhr", wait_until="domcontentloaded")
            cap = await adapter.capture_order_fetch_template(page, order, prepared)
            assert cap.ok is True
            assert cap.escaped_network is False
            assert cap.details["transport"] == "xhr"
            assert await page.evaluate("() => window.__xhrLoadCount") == 1
            assert cap.details["has_auth_header"] is True
            assert cap.details["has_create_datetime"] is True
            assert "symbolIsin" in cap.details["order_keys"]
            assert scenario["posts"] == []
            assert await page.evaluate("() => window.__leCapturedOrder") is None
            assert await page.evaluate("() => window.__leCaptureActive") is False
            assert adapter.has_order_fetch_template(page, order) is True

            # Privacy: token, ISIN, and raw JSON must never appear in capture result
            cap_text = repr(cap) + json.dumps(cap.details)
            assert "secret-fetch-token-999" not in cap_text
            assert isin not in cap_text
            assert "Bearer" not in cap_text

            # Mismatched price falls back cleanly to in_page_js
            mismatch_order = SimpleNamespace(
                user_id=1,
                order_key="direct-fetch-mismatch",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=7000,
            )
            assert adapter.has_order_fetch_template(page, mismatch_order) is False

            # Dispatch scheduled Attempt 1 via direct fetch
            out = await adapter.execute_prepared_order(
                page,
                order,
                effective_dry_run=False,
                prepared=prepared,
                initial_click_at=now_tehran() + timedelta(milliseconds=30),
                use_direct_fetch=True,
            )
            assert out.status == "SUBMITTED"
            assert out.attempts == 1
            assert out.attempt_timings[0].click_calls[0].dispatch_method == "in_page_fetch"
            assert out.attempt_timings[0].click_calls[0].button_disabled_before is None
            assert len(scenario["posts"]) == 1
            _idx, sent_hdrs, sent_raw = scenario["posts"][0]
            assert sent_hdrs.get("authorization") == token
            assert sent_hdrs.get("x-custom-trace") == "safe-x-hdr"
            assert "cache-control" not in sent_hdrs and "pragma" not in sent_hdrs
            sent_obj = json.loads(sent_raw)["order"]
            assert sent_obj["price"] == 7220
            assert sent_obj["quantity"] == 10
            assert sent_obj["symbolIsin"] == isin
            assert sent_obj["createDateTime"] != old_dt
            assert sent_obj["createDateTime"].endswith("Z")
            assert "secret-fetch-token-999" not in repr(out)
            closed_page = page
        await asyncio.sleep(0.05)
        assert closed_page not in adapter._page_order_templates

        # 2) fetch transport capture + 8701 retry dispatches Attempt 2 via in_page_fetch
        scenario.update({"mode": "retry_8701", "posts": []})
        async with browser.page_lease() as page:
            assert await adapter.install_order_capture_hook(page) is True
            await page.goto(f"http://127.0.0.1:{port}/fetch", wait_until="domcontentloaded")
            cap_f = await adapter.capture_order_fetch_template(page, order, prepared)
            assert cap_f.ok is True
            assert cap_f.details["transport"] == "fetch"
            assert scenario["posts"] == []
            out_r = await adapter.execute_prepared_order(
                page,
                order,
                effective_dry_run=False,
                prepared=prepared,
                retry_max_attempts=2,
                retry_window_ms=2000,
                retry_interval_ms=300,
                initial_click_at=now_tehran() + timedelta(milliseconds=15),
                use_direct_fetch=True,
            )
            assert out_r.status == "SUBMITTED"
            assert out_r.attempts == 2
            assert len(scenario["posts"]) == 2
            assert out_r.attempt_timings[0].click_calls[0].dispatch_method == "in_page_fetch"
            assert out_r.attempt_timings[1].click_calls[0].dispatch_method == "in_page_fetch"

        # 3) In-flight retry guard still blocks Attempt 2 when direct-fetch Attempt 1 is slow
        scenario.update({"mode": "slow_ok", "posts": []})
        async with browser.page_lease() as page:
            assert await adapter.install_order_capture_hook(page) is True
            await page.goto(f"http://127.0.0.1:{port}/xhr", wait_until="domcontentloaded")
            cap_s = await adapter.capture_order_fetch_template(page, order, prepared)
            assert cap_s.ok is True
            out_s = await adapter.execute_prepared_order(
                page,
                order,
                effective_dry_run=False,
                prepared=prepared,
                retry_max_attempts=2,
                retry_window_ms=250,
                retry_interval_ms=250,
                initial_click_at=now_tehran() + timedelta(milliseconds=15),
                use_direct_fetch=True,
            )
            assert out_s.status == "SUBMITTED"
            assert out_s.attempts == 1
            assert len(scenario["posts"]) == 1
            assert out_s.attempt_timings[-1].retry_stop_reason == "inflight_order_post_unresolved"

        # 4) Fallback to in_page_js when no template is captured
        scenario.update({"mode": "ok", "posts": []})
        async with browser.page_lease() as page:
            await page.goto(f"http://127.0.0.1:{port}/xhr", wait_until="domcontentloaded")
            out_fb = await adapter.execute_prepared_order(
                page,
                order,
                effective_dry_run=False,
                prepared=prepared,
                initial_click_at=now_tehran() + timedelta(milliseconds=15),
                use_direct_fetch=True,
            )
            assert out_fb.status == "SUBMITTED"
            assert out_fb.attempt_timings[0].click_calls[0].dispatch_method == "in_page_js"
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


async def test_fetch_broker_orders_parses_queue_filters_and_blocks_mutations(
    tmp_path: Path,
) -> None:
    """fetch_broker_orders resolves DOM symbols, reads queue API & fallback, and blocks edits."""
    from dataclasses import asdict

    from lithium_easytrader.adapter import _extract_order_places, _parse_broker_side

    assert _parse_broker_side(0) == "buy"
    assert _parse_broker_side(1) == "sell"
    assert _parse_broker_side(True) == "unknown"
    assert _parse_broker_side("2") == "unknown"
    assert _extract_order_places(
        {"orderPlaces": [{"orderId": "abc", "orderPlace": "۱۲", "volumeAhead": 345}]}
    ) == {"abc": (12, 345)}

    exe = _find_chromium_executable()
    if not exe:
        pytest.skip("Chromium executable not available")

    blocked_hits: list[str] = []
    place_calls: list[str] = []
    secret_id_1 = "1121EKrOWk@U0~Uo"
    secret_id_2 = "2222ABC@X1~ZZ"
    secret_id_3 = "3333BAD@Y2~QQ"
    secret_isin = "IRO1SLMN0001"
    secret_hon = 9912634
    secret_algo = "SECRET_ALGO_SUFFIX"

    mock_html = f"""<!doctype html>
<html lang="fa" dir="rtl"><head><meta charset="utf-8"></head>
<body>
  <div data-cy="portfolio-menu-icon">ok</div>
  <div data-cy="order-list-container">
    <div data-cy="order-list-item-container-{secret_id_1}">
      <div data-cy="oms-order-list-item-سلیمان">سلیمان</div>
      <ui-icon data-cy="order-list-item-place-btn" aria-label="جایگاه سفارش">Q</ui-icon>
      <span data-cy="order-list-item-orderPlace"></span>
    </div>
    <div data-cy="order-list-item-container-{secret_id_2}">
      <div data-cy="oms-order-list-item-فولاد">فولاد</div>
      <ui-icon data-cy="order-list-item-place-btn" aria-label="جایگاه سفارش">Q</ui-icon>
      <span data-cy="order-list-item-orderPlace"></span>
    </div>
    <div data-cy="order-list-item-container-{secret_id_3}">
      <div data-cy="oms-order-list-item-شستا">شستا</div>
      <ui-icon data-cy="order-list-item-place-btn" aria-label="حذف سفارش">X</ui-icon>
      <span data-cy="order-list-item-orderPlace"></span>
    </div>
  </div>
  <script>
    fetch('/core/api/order');
    document.querySelectorAll("[data-cy='order-list-item-place-btn']").forEach((btn) => {{
      btn.addEventListener('click', () => {{
        const row = btn.closest("[data-cy^='order-list-item-container-']");
        const id = row.getAttribute('data-cy').replace('order-list-item-container-', '');
        if (id === {json.dumps(secret_id_1)}) {{
          fetch('/ms/api/MarketSheet/order-place?actionType=1', {{
            method: 'POST',
            body: 'raw'
          }}).then(() => {{
            row.querySelector("[data-cy='order-list-item-orderPlace']").textContent = '6,795';
          }});
        }} else if (id === {json.dumps(secret_id_2)}) {{
          row.querySelector("[data-cy='order-list-item-orderPlace']").textContent = '۱,۲۳۴';
        }}
      }});
    }});
  </script>
</body></html>"""

    login_html = """<!doctype html><html><body>
      <form action="/login">
        <input type="password" name="pw"><button type="submit">ورود</button>
      </form>
    </body></html>"""

    class _OrdersHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/login-page"):
                body = login_html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            elif self.path.rstrip("/") == "/core/api/order":
                body = json.dumps(
                    {
                        "algoSuffixCharacters": secret_algo,
                        "orders": [
                            {
                                "id": secret_id_1,
                                "hon": secret_hon,
                                "parentId": "PARENT-1",
                                "referenceId": "REF-1",
                                "symbolIsin": secret_isin,
                                "symbolName": "",
                                "createDateTime": "2026-12-26T08:45:00.8180433+03:30",
                                "price": 18980,
                                "quantity": 7000,
                                "executedQuantity": 0,
                                "side": 0,
                                "orderState": 6,
                                "orderStateStr": "OnBoard",
                            },
                            {
                                "id": secret_id_2,
                                "hon": 12635,
                                "symbolIsin": "IRO1FOLD0001",
                                "symbolName": "",
                                "createDateTime": "2026-12-26T08:46:00.100+03:30",
                                "price": 5000,
                                "quantity": 100,
                                "executedQuantity": 25,
                                "side": 1,
                                "orderStateStr": "Partial",
                            },
                            {
                                "id": secret_id_3,
                                "hon": 12636,
                                "symbolIsin": "IRO1SSST0001",
                                "symbolName": "",
                                "createDateTime": "2026-12-26T08:47:00+03:30",
                                "price": 1000,
                                "quantity": 50,
                                "executedQuantity": 0,
                                "side": 0,
                                "orderStateStr": "OnBoard",
                            },
                        ],
                    }
                ).encode("utf-8")
                ctype = "application/json"
            else:
                body = mock_html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            if self.path.startswith("/ms/api/MarketSheet/order-place"):
                place_calls.append(self.path)
                body = json.dumps(
                    {
                        "orderPlaces": [
                            {
                                "orderId": secret_id_1,
                                "orderPlace": 6795,
                                "volumeAhead": 496507602,
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            blocked_hits.append(f"POST {self.path}")
            self.send_response(500)
            self.end_headers()

        def do_DELETE(self) -> None:  # noqa: N802
            blocked_hits.append(f"DELETE {self.path}")
            self.send_response(500)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OrdersHandler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state_path = tmp_path / "state.json"
    state_path.write_text('{"cookies": [], "origins": []}')
    browser = BrowserManager(state_path, headless=True, executable_path=exe)
    selectors = SelectorsConfig(
        base_url=f"http://127.0.0.1:{port}/",
        trade_url=f"http://127.0.0.1:{port}/",
        authenticated_indicators=["[data-cy='portfolio-menu-icon']"],
        login_indicators=["input[type='password']"],
    )
    adapter = EasyTraderAdapter(selectors, tmp_path / "shots")
    try:
        async with browser.page_lease() as page:
            snap = await adapter.fetch_broker_orders(page, include_queue=True)
            assert snap.authenticated is True
            assert snap.queue_checked is True
            assert len(snap.orders) == 3

            o1, o2, o3 = snap.orders
            assert o1.symbol == "سلیمان"
            assert o1.side == "buy"
            assert o1.quantity == 7000
            assert o1.executed_quantity == 0
            assert o1.price == 18980
            assert o1.order_state == "OnBoard"
            assert o1.created_at == "2026-12-26T08:45:00.8180433+03:30"
            assert o1.queue_place == 6795
            assert o1.volume_ahead == 496507602

            # DOM fallback with Persian digits and comma
            assert o2.symbol == "فولاد"
            assert o2.side == "sell"
            assert o2.executed_quantity == 25
            assert o2.queue_place == 1234
            assert o2.volume_ahead is None

            # Dangerous aria-label ('حذف سفارش') must never be clicked
            assert o3.symbol == "شستا"
            assert o3.queue_place is None

            serialized = json.dumps(asdict(snap), ensure_ascii=False) + repr(snap)
            for forbidden in (
                secret_id_1,
                secret_id_2,
                secret_id_3,
                secret_isin,
                str(secret_hon),
                secret_algo,
                "PARENT-1",
                "REF-1",
            ):
                assert forbidden not in serialized

            # Read-only guard aborts DELETE and POST /core/api/v2/order
            place_calls.clear()
            # Re-test guard directly via a wrapped adapter run with page initiating mutations
            guard_script_seen = {"done": False}
            orig_goto = adapter._goto_and_settle

            async def _goto_with_mutations(p):
                await orig_goto(p)
                if not guard_script_seen["done"]:
                    guard_script_seen["done"] = True
                    res = await p.evaluate(
                        """async () => {
                            const out = {};
                            try {
                                await fetch('/core/api/v2/order', {method: 'POST'});
                                out.post = 'ok';
                            } catch (e) { out.post = 'aborted'; }
                            try {
                                await fetch('/core/api/order/1', {method: 'DELETE'});
                                out.del = 'ok';
                            } catch (e) { out.del = 'aborted'; }
                            return out;
                        }"""
                    )
                    assert res == {"post": "aborted", "del": "aborted"}

            adapter._goto_and_settle = _goto_with_mutations  # type: ignore[method-assign]
            filtered = await adapter.fetch_broker_orders(
                page, symbol="سليمان", include_queue=False
            )
            adapter._goto_and_settle = orig_goto  # type: ignore[method-assign]
            assert blocked_hits == []
            assert place_calls == []
            assert filtered.authenticated is True
            assert len(filtered.orders) == 1
            assert filtered.orders[0].symbol == "سلیمان"
            assert filtered.orders[0].queue_place is None

            # Expired login page -> authenticated=False
            adapter.selectors = selectors.model_copy(
                update={
                    "base_url": f"http://127.0.0.1:{port}/login-page",
                    "trade_url": f"http://127.0.0.1:{port}/login-page",
                }
            )
            expired = await adapter.fetch_broker_orders(page, include_queue=True)
            assert expired.authenticated is False
            assert expired.orders == ()
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_direct_http_capture_probe_dispatch_retry_fail_closed_and_privacy_chromium(tmp_path):
    """direct_http captures template+cookies, probes warm socket, retries 8701, and fails closed."""
    from datetime import timedelta
    from types import SimpleNamespace

    import httpx

    from lithium_easytrader.timeutil import now_tehran

    executable = _find_chromium_executable()
    if not executable:
        pytest.skip("chromium is not installed")

    token = "Bearer secret-direct-token-777"
    cookie_val = "secret-cookie-val-888"
    isin = "IRO1FOLD0001"
    old_dt = "2026-12-27T05:14:00.000Z"
    page_html = (
        f"""<!doctype html><html><body>
    <input id="qty" value="10" />
    <input id="price" value="7220" />
    <button id="submit" type="button">Send</button>
    <script>
      document.querySelector('#submit').addEventListener('click', () => {{
        const body = JSON.stringify({{
          order: {{
            price: Number(document.querySelector('#price').value),
            quantity: Number(document.querySelector('#qty').value),
            side: 0,
            validityType: 74,
            createDateTime: '{old_dt}',
            symbolIsin: '{isin}',
            orderModelType: 0,
            totalValue: 72200,
            orderFrom: 34,
          }}
        }});
        window.fetch('/core/api/v2/order', {{
          method: 'POST',
          headers: {{
            'Content-Type': 'application/json',
            'Authorization': '{token}',
          }},
          body,
        }}).catch(() => {{}});
      }});
    </script>
    </body></html>"""
    ).encode()

    state: dict[str, object] = {
        "mode": "retry_8701",
        "posts": [],
        "probes": [],
        "probe_status": 200,
    }
    lock = threading.Lock()

    class _DirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/easy/api/account/server-time/"):
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                with lock:
                    state["probes"].append(hdrs)  # type: ignore[union-attr]
                    code = int(state["probe_status"])  # type: ignore[arg-type]
                body = json.dumps({"serverTimestamp": int(time.time() * 1000) + 5}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", f"et_sess={cookie_val}; Path=/")
            self.send_header("Content-Length", str(len(page_html)))
            self.end_headers()
            self.wfile.write(page_html)

        def do_POST(self):
            if self.path.startswith("/core/api/v2/order"):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                with lock:
                    posts = state["posts"]
                    assert isinstance(posts, list)
                    idx = len(posts) + 1
                    posts.append((idx, hdrs, raw))
                    mode = str(state["mode"])
                if mode == "retry_8701" and idx == 1:
                    code = 200
                    resp: object = {
                        "isSuccessful": False,
                        "message": "8701: outside hours",
                        "omsError": [{"code": 8701, "name": "OmsCustomError", "error": "8701"}],
                    }
                elif mode == "http_500":
                    code = 500
                    resp = {"error": "boom"}
                elif mode == "http_401":
                    code = 401
                    resp = {"isSuccessful": False, "message": "unauthorized"}
                else:
                    code = 200
                    resp = {"isSuccessful": True, "id": "ord-secret-99"}
                body = json.dumps(resp).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DirectHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    selectors = SelectorsConfig(
        base_url=f"{base_url}/",
        trade_url=f"{base_url}/",
        quantity_input=["#qty"],
        price_input=["#price"],
        submit_button=["#submit"],
        confirm_wait_ms=2000,
        action_timeout_ms=3000,
        retry_error_keywords=["8701"],
    )
    adapter = EasyTraderAdapter(selectors, tmp_path / "artifacts")
    storage_state = tmp_path / "state.json"
    storage_state.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    browser = BrowserManager(storage_state, headless=True, executable_path=executable)
    order = SimpleNamespace(
        user_id=1,
        order_key="direct-http-1",
        symbol="فولاد",
        side="buy",
        quantity=10,
        price=7220,
    )

    try:
        async with (
            browser.page_lease(storage_state_path=storage_state, close_immediately=True) as page,
            httpx.AsyncClient(http2=False) as client,
        ):
            assert await adapter.install_order_capture_hook(page) is True
            await page.goto(f"{base_url}/", wait_until="domcontentloaded")
            cap = await adapter.capture_order_fetch_template(page, order, None)
            assert cap.ok is True
            assert state["posts"] == []
            assert token not in repr(adapter._page_order_templates)
            assert isin not in repr(adapter._page_order_templates)

            # Warm OMS clock probe over direct httpx client succeeds with auth + cookie
            probe_hdrs = await adapter.build_direct_http_headers(
                page,
                f"{base_url}/easy/api/account/server-time",
                user_agent="TestUA/1.0",
            )
            probe_ok = await adapter.probe_direct_http_oms_clock(
                client,
                f"{base_url}/easy/api/account/server-time",
                headers=probe_hdrs,
                probe_count=3,
                warmup=True,
                interval_ms=10,
                timeout_s=2.0,
            )
            assert probe_ok.ok is True
            assert probe_ok.auth_header_used is True
            assert state["probes"][0].get("authorization") == token  # type: ignore[index]
            assert f"et_sess={cookie_val}" in state["probes"][0].get("cookie", "")  # type: ignore[index]

            # 401 probe fails cleanly without leaking credentials
            state["probe_status"] = 401
            probe_401 = await adapter.probe_direct_http_oms_clock(
                client,
                f"{base_url}/easy/api/account/server-time",
                headers=probe_hdrs,
                probe_count=2,
                warmup=True,
                interval_ms=10,
                timeout_s=2.0,
            )
            assert probe_401.ok is False
            assert probe_401.reason == "http_401"
            assert token not in repr(probe_401)
            assert cookie_val not in repr(probe_401)

            # Scheduled direct_http dispatch retries 8701 with >=300ms spacing & refreshes datetime
            state["mode"] = "retry_8701"
            state["posts"] = []
            target = now_tehran() + timedelta(milliseconds=90)
            outcome = await adapter.execute_prepared_order(
                page,
                order,
                effective_dry_run=False,
                retry_max_attempts=2,
                retry_window_ms=3000,
                retry_interval_ms=350,
                initial_click_at=target,
                direct_http_client=client,
                direct_http_user_agent="TestUA/1.0",
            )
            assert outcome.status == "SUBMITTED"
            assert outcome.attempts == 2
            posts = state["posts"]
            assert isinstance(posts, list) and len(posts) == 2
            _, hdrs1, raw1 = posts[0]
            assert hdrs1.get("authorization") == token
            assert f"et_sess={cookie_val}" in hdrs1.get("cookie", "")
            assert hdrs1.get("origin") == base_url
            assert hdrs1.get("referer") == f"{base_url}/"
            assert hdrs1.get("user-agent") == "TestUA/1.0"
            assert old_dt not in raw1
            assert outcome.attempt_timings[0].timestamp_kind == "direct_http_request"
            assert outcome.attempt_timings[0].click_calls[0].dispatch_method == "direct_http"
            gap = outcome.attempt_timings[1].click_calls[0].gap_ms
            assert gap is not None and gap >= 300.0
            blob = json.dumps(
                {
                    "detail": outcome.detail,
                    "http": list(outcome.http_responses),
                    "timings": [t.matched_text for t in outcome.attempt_timings],
                }
            )
            for secret in (token, cookie_val, isin, "ord-secret-99"):
                assert secret not in blob

            # HTTP 500 -> fail-closed UNKNOWN, zero retries
            state["mode"] = "http_500"
            state["posts"] = []
            out_500 = await adapter.execute_prepared_order(
                page,
                order,
                effective_dry_run=False,
                retry_max_attempts=3,
                retry_window_ms=3000,
                retry_interval_ms=350,
                direct_http_client=client,
            )
            assert out_500.status == "UNKNOWN"
            assert out_500.attempts == 1
            assert len(state["posts"]) == 1  # type: ignore[arg-type]
            assert out_500.attempt_timings[0].reason == "ambiguous_order_post_response"

            # HTTP 401 -> non-retryable FAILED, zero retries
            state["mode"] = "http_401"
            state["posts"] = []
            out_401 = await adapter.execute_prepared_order(
                page,
                order,
                effective_dry_run=False,
                retry_max_attempts=3,
                retry_window_ms=3000,
                retry_interval_ms=350,
                direct_http_client=client,
            )
            assert out_401.status == "FAILED"
            assert out_401.attempts == 1
            assert len(state["posts"]) == 1  # type: ignore[arg-type]
            assert out_401.attempt_timings[0].retry_stop_reason == "non_retryable_rejection"

            # Timeout -> fail-closed UNKNOWN, zero retries
            timeout_calls = 0

            async def _timeout_handler(req: httpx.Request) -> httpx.Response:
                nonlocal timeout_calls
                timeout_calls += 1
                raise httpx.ReadTimeout("timed out", request=req)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_timeout_handler)
            ) as timeout_client:
                out_to = await adapter.execute_prepared_order(
                    page,
                    order,
                    effective_dry_run=False,
                    retry_max_attempts=3,
                    retry_window_ms=3000,
                    retry_interval_ms=350,
                    direct_http_client=timeout_client,
                )
            assert out_to.status == "UNKNOWN"
            assert timeout_calls == 1
            assert out_to.attempt_timings[0].reason == "inflight_order_post_unresolved"

            # ConnectError -> fail-closed UNKNOWN, zero retries
            err_calls = 0

            async def _conn_err_handler(req: httpx.Request) -> httpx.Response:
                nonlocal err_calls
                err_calls += 1
                raise httpx.ConnectError("reset", request=req)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(_conn_err_handler)
            ) as err_client:
                out_err = await adapter.execute_prepared_order(
                    page,
                    order,
                    effective_dry_run=False,
                    retry_max_attempts=3,
                    retry_window_ms=3000,
                    retry_interval_ms=350,
                    direct_http_client=err_client,
                )
            assert out_err.status == "UNKNOWN"
            assert err_calls == 1
            assert out_err.attempt_timings[0].reason == "ambiguous_order_post_response"
    finally:
        await browser.shutdown()
        server.shutdown()
        server.server_close()

