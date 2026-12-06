from __future__ import annotations

import asyncio
import functools
import http.server
import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from lithium_easytrader.adapter import EasyTraderAdapter
from lithium_easytrader.auth import hash_password
from lithium_easytrader.browser import BrowserManager
from lithium_easytrader.config import OrderInput, Settings, load_selectors
from lithium_easytrader.interactive_login import (
    InteractiveLoginConflictError,
    InteractiveLoginManager,
)
from lithium_easytrader.ledger import Ledger
from lithium_easytrader.notifier import ConsoleNotifier
from lithium_easytrader.scheduler import OrderScheduler
from lithium_easytrader.timeutil import now_tehran
from lithium_easytrader.web.app import create_app

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
ROOT_DIR = Path(__file__).resolve().parent.parent


class _InteractiveMockBrokerHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/" or self.path.startswith("/?"):
            self.send_response(302)
            self.send_header("Location", "/mock_easytrader.html?login_mode=1")
            self.end_headers()
            return
        if self.path.startswith("/login"):
            body = (
                b"<!doctype html><html><body>Completing SSO..."
                b"<script>setTimeout(function(){"
                b" window.location.replace('/auth-callback?code=1'); }, 150);</script>"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header(
                "Set-Cookie",
                "idsrv_mock=secret_httponly_cookie; Path=/; HttpOnly; SameSite=Lax",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/auth-callback"):
            body = (
                b"<!doctype html><html><body>Redirecting..."
                b"<script>localStorage.setItem('easytrader_mock_token','ok');"
                b"setTimeout(function(){ window.location.replace('/mock_easytrader.html'); }, 150);"
                b"</script></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


@pytest.fixture()
def interactive_broker_url() -> Iterator[str]:
    handler = functools.partial(_InteractiveMockBrokerHandler, directory=str(FIXTURES_DIR))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}/"
    finally:
        server.shutdown()
        server.server_close()


def _make_settings(tmp_path: Path, *, broker_url: str = "https://d.easytrader.ir/") -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        selectors_file=ROOT_DIR / "selectors.yaml",
        broker_base_url=broker_url,
        dashboard_username="admin",
        dashboard_password_hash=hash_password("TestPass1234!"),
        session_secret_key="test-session-secret-key-at-least-32-chars",
        session_cookie_secure=False,
        force_dry_run=True,
        interactive_login_timeout_seconds=60,
        interactive_login_idle_seconds=30,
    )


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match
    return match.group(1)


def _sign_in(client: TestClient, username: str, password: str) -> str:
    login_csrf = _extract_csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": login_csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    dash = client.get("/")
    assert dash.status_code == 200
    return _extract_csrf(dash.text)


def test_settings_proxy_and_user_agent_defaults(tmp_path: Path) -> None:
    s1 = _make_settings(tmp_path / "s1")
    assert s1.playwright_proxy_settings() is None
    assert "HeadlessChrome" not in s1.playwright_user_agent

    s2 = Settings(
        data_dir=tmp_path / "s2" / "data",
        artifacts_dir=tmp_path / "s2" / "artifacts",
        playwright_proxy_server="socks5://127.0.0.1:1080",
        playwright_proxy_username="proxyuser",
        playwright_proxy_password="proxypass",
    )
    assert s2.playwright_proxy_settings() == {
        "server": "socks5://127.0.0.1:1080",
        "username": "proxyuser",
        "password": "proxypass",
    }


@pytest.mark.asyncio
async def test_interactive_manager_singleton_tickets_and_preemption(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    settings.ensure_directories()
    ledger = Ledger(settings.db_path)
    admin = ledger.bootstrap_env_admin(
        settings.dashboard_username, settings.dashboard_password_hash, ""
    )
    assert admin is not None
    alice = ledger.create_user("alice", hash_password("AlicePass123!"), role="user")

    selectors = load_selectors(settings.selectors_file)
    browser = BrowserManager(settings.storage_state_path, headless=True)
    adapter = EasyTraderAdapter(selectors, settings.artifacts_dir)
    scheduler = OrderScheduler(settings, ledger, browser, adapter, ConsoleNotifier())
    manager = InteractiveLoginManager(settings, ledger, browser, adapter, scheduler)

    # Reserve for admin -> another user (alice) gets conflict
    t1 = await manager.reserve_session(admin)
    with pytest.raises(InteractiveLoginConflictError) as exc_info:
        await manager.reserve_session(alice)
    assert exc_info.value.code == "already_active_other"

    # Same user can replace their own stale reservation cleanly
    t2 = await manager.reserve_session(admin)
    assert t2.session_id != t1.session_id
    assert await manager.claim_ws_session(t1.session_id, t1.ticket, admin.id) is None

    # Wrong user or wrong ticket rejected
    assert await manager.claim_ws_session(t2.session_id, t2.ticket, alice.id) is None
    assert await manager.claim_ws_session(t2.session_id, "wrong-ticket", admin.id) is None

    # Valid claim succeeds once, then cannot be reused
    claimed = await manager.claim_ws_session(t2.session_id, t2.ticket, admin.id)
    assert claimed is not None
    assert await manager.claim_ws_session(t2.session_id, t2.ticket, admin.id) is None

    # Preemption yields active session and writes audit event
    await manager.yield_for_order()
    assert manager.has_active_session is False
    logs = ledger.list_audit_logs(user_id=admin.id, limit=10)
    assert any(entry.event == "interactive_login_preempted" for entry in logs)

    # Scheduler imminent order blocks new reservations
    scheduler._task = asyncio.create_task(asyncio.sleep(1))
    try:
        ledger.create_or_update_order(
            admin.id,
            OrderInput(
                order_id="imminent-1",
                symbol="فولاد",
                side="buy",
                quantity=10,
                price=1000,
                execute_at=now_tehran() + timedelta(seconds=settings.prewarm_seconds + 5),
            ),
            default_max_order_value=settings.default_max_order_value,
        )
        assert scheduler.has_imminent_or_active_order(lead_seconds=15.0) is True
        with pytest.raises(InteractiveLoginConflictError) as busy_exc:
            await manager.reserve_session(admin)
        assert busy_exc.value.code == "scheduler_busy"
    finally:
        scheduler._task.cancel()
        await asyncio.gather(scheduler._task, return_exceptions=True)
        scheduler._task = None
        await manager.shutdown()


@pytest.mark.asyncio
async def test_scheduler_run_loop_invokes_prewarm_hook(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    settings.prewarm_seconds = 60
    settings.ensure_directories()
    ledger = Ledger(settings.db_path)
    admin = ledger.bootstrap_env_admin(
        settings.dashboard_username, settings.dashboard_password_hash, ""
    )
    assert admin is not None

    hook_called = asyncio.Event()

    async def _on_prewarm() -> None:
        hook_called.set()

    browser = BrowserManager(settings.storage_state_path, headless=True)
    adapter = EasyTraderAdapter(load_selectors(settings.selectors_file), settings.artifacts_dir)
    scheduler = OrderScheduler(
        settings, ledger, browser, adapter, ConsoleNotifier(), on_prewarm_starting=_on_prewarm
    )
    # Schedule 65s ahead so now >= prewarm_at - 10s immediately triggers yield hook
    ledger.create_or_update_order(
        admin.id,
        OrderInput(
            order_id="hook-test-1",
            symbol="فولاد",
            side="buy",
            quantity=10,
            price=1000,
            execute_at=now_tehran() + timedelta(seconds=65),
        ),
        default_max_order_value=settings.default_max_order_value,
    )
    scheduler.start()
    try:
        await asyncio.wait_for(hook_called.wait(), timeout=3.0)
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_input_text_and_keys_are_never_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    settings = _make_settings(tmp_path)
    settings.ensure_directories()
    ledger = Ledger(settings.db_path)
    admin = ledger.bootstrap_env_admin(
        settings.dashboard_username, settings.dashboard_password_hash, ""
    )
    assert admin is not None

    class _FakeKeyboard:
        def __init__(self) -> None:
            self.typed: list[str] = []
            self.pressed: list[str] = []

        async def insert_text(self, text: str) -> None:
            self.typed.append(text)

        async def press(self, key: str) -> None:
            self.pressed.append(key)

    class _FakeMouse:
        async def move(self, x: float, y: float) -> None:
            _ = (x, y)

        async def down(self, button: str = "left") -> None:
            _ = button

        async def up(self, button: str = "left") -> None:
            _ = button

        async def click(self, x: float, y: float, button: str = "left") -> None:
            _ = (x, y, button)

        async def wheel(self, dx: float, dy: float) -> None:
            _ = (dx, dy)

    class _FakePage:
        url = "https://login.emofid.com/Account/Login"

        def __init__(self) -> None:
            self.keyboard = _FakeKeyboard()
            self.mouse = _FakeMouse()

        def is_closed(self) -> bool:
            return False

    class _FakeContext:
        pass

    browser = BrowserManager(settings.storage_state_path, headless=True)
    adapter = EasyTraderAdapter(load_selectors(settings.selectors_file), settings.artifacts_dir)
    scheduler = OrderScheduler(settings, ledger, browser, adapter, ConsoleNotifier())
    manager = InteractiveLoginManager(settings, ledger, browser, adapter, scheduler)

    ticket = await manager.reserve_session(admin)
    session = await manager.claim_ws_session(ticket.session_id, ticket.ticket, admin.id)
    assert session is not None
    fake_page = _FakePage()
    session.active_page = fake_page  # type: ignore[assignment]

    secret_pw = "MyTopSecretOTP_918273!"
    await manager._handle_client_message(
        _FakeContext(),  # type: ignore[arg-type]
        session,
        json.dumps({"type": "text", "text": secret_pw}),
    )
    await manager._handle_client_message(
        _FakeContext(),  # type: ignore[arg-type]
        session,
        json.dumps({"type": "key", "action": "press", "key": "Enter"}),
    )

    assert fake_page.keyboard.typed == [secret_pw]
    assert fake_page.keyboard.pressed == ["Enter"]
    assert secret_pw not in caplog.text
    await manager.shutdown()


@pytest.mark.asyncio
async def test_browser_manager_ephemeral_lease_isolation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    settings.ensure_directories()
    user_state = settings.user_storage_state_path(1)
    user_state.write_text(
        json.dumps(
            {
                "cookies": [
                    {
                        "name": "stale_cookie",
                        "value": "old",
                        "domain": "127.0.0.1",
                        "path": "/",
                    }
                ],
                "origins": [],
            }
        ),
        encoding="utf-8",
    )
    browser = BrowserManager(
        settings.storage_state_path,
        headless=True,
        idle_close_seconds=5,
        user_agent=settings.playwright_user_agent,
    )
    try:
        async with browser.ephemeral_page_lease(
            viewport={"width": 1280, "height": 800}
        ) as (ctx, page):
            assert browser.is_running is True
            state = await ctx.storage_state()
            assert state["cookies"] == []
            ua = await page.evaluate("() => navigator.userAgent")
            assert "HeadlessChrome" not in ua
            # Resetting a persistent user slot must not kill the active ephemeral context
            await browser.reset_session(user_state)
            assert browser.is_running is True
    finally:
        await browser.shutdown()


def test_interactive_login_multi_user_conflict_and_idle_timeout(
    tmp_path: Path, interactive_broker_url: str
) -> None:
    settings = _make_settings(tmp_path, broker_url=interactive_broker_url)
    settings.interactive_login_idle_seconds = 15
    app = create_app(settings, start_scheduler=False)
    app.state.services.ledger.create_user(
        "alice", hash_password("AlicePass123!"), role="user"
    )

    c_admin = TestClient(app)
    c_alice = TestClient(app)
    with c_admin, c_alice:
        csrf_admin = _sign_in(c_admin, "admin", "TestPass1234!")
        csrf_alice = _sign_in(c_alice, "alice", "AlicePass123!")

        r1 = c_admin.post("/session/interactive/start", headers={"X-CSRF-Token": csrf_admin})
        assert r1.status_code == 200

        # Second user gets 409 Conflict via HTTP
        r2 = c_alice.post("/session/interactive/start", headers={"X-CSRF-Token": csrf_alice})
        assert r2.status_code == 409
        assert r2.json()["code"] == "already_active_other"

        # Backdate activity on admin WS session to verify idle timeout closes cleanly
        with c_admin.websocket_connect(r1.json()["ws_path"]) as ws:
            active_session = app.state.services.interactive_login._active
            assert active_session is not None
            active_session.last_activity_mono = time.monotonic() - 100.0
            saw_idle_close = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                msg = ws.receive()
                if msg["type"] == "websocket.close":
                    break
                if "text" in msg and msg["text"] is not None:
                    evt = json.loads(msg["text"])
                    if evt.get("type") == "closed" and evt.get("reason") == "idle_timeout":
                        saw_idle_close = True
                        break
            assert saw_idle_close is True

        # Now alice can reserve cleanly
        r3 = c_alice.post("/session/interactive/start", headers={"X-CSRF-Token": csrf_alice})
        assert r3.status_code == 200
        c_alice.post("/session/interactive/cancel", headers={"X-CSRF-Token": csrf_alice})


def test_interactive_login_http_ws_security_and_e2e_browser_flow(
    tmp_path: Path, interactive_broker_url: str
) -> None:
    settings = _make_settings(tmp_path, broker_url=interactive_broker_url)
    app = create_app(settings, start_scheduler=False)
    client = TestClient(app)

    with client:
        # Unauthenticated start rejected with 401 for JSON requests (303 redirect otherwise)
        unauth = client.post(
            "/session/interactive/start", headers={"Accept": "application/json"}
        )
        assert unauth.status_code == 401

        csrf = _sign_in(client, "admin", "TestPass1234!")

        # CSP allows ws:/wss: connect-src and dashboard includes interactive dialog
        dash_html = client.get("/").text
        assert 'id="open-interactive-login-btn"' in dash_html
        assert 'id="easytrader-login-dialog"' in dash_html
        assert 'id="easytrader-login-canvas"' in dash_html
        assert 'action="/session/upload"' in dash_html
        resp_hdrs = client.get("/health").headers["Content-Security-Policy"]
        assert "connect-src 'self' ws: wss:" in resp_hdrs

        # Missing CSRF rejected
        bad_csrf = client.post("/session/interactive/start", headers={"X-CSRF-Token": "bad"})
        assert bad_csrf.status_code == 403

        # Start reservation & verify cross-origin WS rejection
        start1 = client.post("/session/interactive/start", headers={"X-CSRF-Token": csrf})
        assert start1.status_code == 200
        payload1 = start1.json()
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(
            payload1["ws_path"], headers={"Origin": "https://evil.example"}
        ):
            pass

        # Cancel clears reservation cleanly
        cancel_resp = client.post("/session/interactive/cancel", headers={"X-CSRF-Token": csrf})
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["cancelled"] is True

        # Wrong ticket rejected
        start2 = client.post("/session/interactive/start", headers={"X-CSRF-Token": csrf})
        assert start2.status_code == 200
        sid2 = start2.json()["session_id"]
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(
            f"/ws/session/interactive/{sid2}?ticket=bogus"
        ):
            pass

        # Full end-to-end Playwright CDP screencast -> mock EasyTrader login -> auto-save
        start3 = client.post("/session/interactive/start", headers={"X-CSRF-Token": csrf})
        assert start3.status_code == 200
        ws_path = start3.json()["ws_path"]

        saw_jpeg_frame = False
        saw_saved = False

        with client.websocket_connect(ws_path) as ws:
            deadline = time.monotonic() + 20.0
            sent_login_submit = False

            while time.monotonic() < deadline:
                msg = ws.receive()
                if msg["type"] == "websocket.close":
                    break
                if "bytes" in msg and msg["bytes"] is not None:
                    raw_bytes = msg["bytes"]
                    assert raw_bytes[:2] == b"\xff\xd8"  # Valid JPEG frame
                    saw_jpeg_frame = True
                    continue
                if "text" in msg and msg["text"] is not None:
                    evt = json.loads(msg["text"])
                    if (
                        evt.get("type") == "status"
                        and evt.get("state") == "login_page"
                        and not sent_login_submit
                    ):
                        # Try manual save_now while still on login_page -> refused with warning
                        ws.send_text(json.dumps({"type": "save_now"}))
                        # Fill credentials & submit inside mock_easytrader.html?login_mode=1
                        # Click username input near top-left of RTL or LTR page via Tab/click:
                        # Focus first field via Tab then type, Tab, type password, Enter to submit
                        ws.send_text(json.dumps({"type": "key", "action": "press", "key": "Tab"}))
                        ws.send_text(json.dumps({"type": "text", "text": "demo_user"}))
                        ws.send_text(json.dumps({"type": "key", "action": "press", "key": "Tab"}))
                        ws.send_text(json.dumps({"type": "text", "text": "demo_pass"}))
                        ws.send_text(json.dumps({"type": "key", "action": "press", "key": "Enter"}))
                        sent_login_submit = True
                    elif evt.get("type") == "warning":
                        assert evt.get("code") == "still_on_login"
                    elif evt.get("type") == "saved":
                        saw_saved = True
                        assert evt.get("status") == "valid"
                        assert evt.get("cookies", 0) >= 1
                        break

        assert saw_jpeg_frame is True
        assert saw_saved is True

        # Verify storage_state saved atomically with 0600 permissions including HttpOnly cookie
        state_path = settings.user_storage_state_path(1)
        assert state_path.exists()
        assert (state_path.stat().st_mode & 0o777) == 0o600
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        cookie_names = {c["name"] for c in saved_state["cookies"]}
        assert "idsrv_mock" in cookie_names

        # Verify health & audit logs updated in dashboard
        status_html = client.get("/partials/status").text
        assert "VALID" in status_html
        logs_html = client.get("/partials/logs").text
        assert "interactive_login_succeeded" in logs_html
