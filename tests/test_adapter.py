from __future__ import annotations

import functools
import glob
import http.server
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from lithium_easytrader.adapter import (
    EasyTraderAdapter,
    PrewarmResult,
    is_auth_callback_url,
    is_login_redirect_url,
    normalize_numeric_text,
)
from lithium_easytrader.auth import hash_password
from lithium_easytrader.browser import BrowserManager
from lithium_easytrader.config import OrderInput, load_selectors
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
    candidates = sorted(
        glob.glob(str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome"))
        + glob.glob(
            str(
                Path.home()
                / ".cache/ms-playwright/chromium_headless_shell-*"
                / "chrome-linux*/chrome-headless-shell"
            )
        )
    )
    return candidates[0] if candidates else ""


def test_normalize_numeric_text_handles_persian_and_commas() -> None:
    assert normalize_numeric_text("۱۲,۳۴۵") == "12345"
    assert normalize_numeric_text(" 100 000 ") == "100000"


def test_auth_callback_and_login_url_classification() -> None:
    cb_url = (
        "https://d.easytrader.ir/auth-callback?code=ABC&state=123"
        "&iss=https:%2F%2Flogin.emofid.com"
    )
    assert is_auth_callback_url(cb_url) is True
    assert is_login_redirect_url(cb_url) is False
    assert is_login_redirect_url("https://login.emofid.com/auth/realms/mofid") is True
    assert is_login_redirect_url("https://d.easytrader.ir/") is False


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

        # 3b. Detached pre-bound button falls back cleanly and submits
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
            assert outcome_det.status == "SUBMITTED"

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

        # 5. Ambiguous no-toast timeout -> UNKNOWN (never auto-retry!)
        live_unk = ledger.get_order(user.id, "mock-live-unknown")
        assert live_unk is not None
        async with browser.page_lease() as page:
            prepared_unk = await adapter.prewarm_order(page, live_unk)
            outcome = await adapter.execute_prepared_order(
                page,
                live_unk,
                effective_dry_run=False,
                prepared=prepared_unk,
                retry_max_attempts=5,
                retry_window_ms=3000,
                retry_interval_ms=350,
            )
            assert outcome.status == "UNKNOWN"
            assert outcome.attempts == 1
            submitted_unk = await page.evaluate("window.__submittedOrders")
            assert len(submitted_unk) == 1

        # 6. OIDC /auth-callback settling >800ms resolves cleanly to valid session
        base_host_url = mock_broker_url.rsplit("/", 1)[0]
        adapter_cb = EasyTraderAdapter(
            selectors.model_copy(
                update={
                    "trade_url": (
                        f"{base_host_url}/auth-callback?code=ABC"
                        "&iss=https:%2F%2Flogin.emofid.com"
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
