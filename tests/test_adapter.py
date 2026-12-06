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

        # 2. Dry-run must NOT click submit
        dry_rec = ledger.get_order(user.id, "mock-dry")
        assert dry_rec is not None
        async with browser.page_lease() as page:
            prewarm_shot = await adapter.prewarm_order(page, dry_rec)
            assert prewarm_shot is not None
            assert prewarm_shot.startswith(f"u{user.id}__")
            assert (artifacts_dir / prewarm_shot).exists()
            outcome = await adapter.execute_prepared_order(
                page, dry_rec, effective_dry_run=True
            )
            assert outcome.status == "DRY_RUN_DONE"
            submitted = await page.evaluate("window.__submittedOrders")
            assert submitted == []

        # 3. Live submit success -> SUBMITTED
        live_ok = ledger.get_order(user.id, "mock-live-ok")
        assert live_ok is not None
        async with browser.page_lease() as page:
            await adapter.prewarm_order(page, live_ok)
            outcome = await adapter.execute_prepared_order(
                page, live_ok, effective_dry_run=False
            )
            assert outcome.status == "SUBMITTED"

        # 4. Explicit broker rejection -> FAILED
        live_rej = ledger.get_order(user.id, "mock-live-reject")
        assert live_rej is not None
        async with browser.page_lease() as page:
            await adapter.prewarm_order(page, live_rej)
            outcome = await adapter.execute_prepared_order(
                page, live_rej, effective_dry_run=False
            )
            assert outcome.status == "FAILED"

        # 5. Ambiguous no-toast timeout -> UNKNOWN (never auto-retry!)
        live_unk = ledger.get_order(user.id, "mock-live-unknown")
        assert live_unk is not None
        async with browser.page_lease() as page:
            await adapter.prewarm_order(page, live_unk)
            outcome = await adapter.execute_prepared_order(
                page, live_unk, effective_dry_run=False
            )
            assert outcome.status == "UNKNOWN"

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
    finally:
        await browser.shutdown()
