from __future__ import annotations

import email.utils
import http.server
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lithium_easytrader.auth import hash_password
from lithium_easytrader.config import ORDER_ID_RE, Settings
from lithium_easytrader.web.app import create_app
from lithium_easytrader.web.i18n import TRANSLATIONS


def _make_client(tmp_path: Path) -> tuple[TestClient, Settings]:
    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        selectors_file=Path(__file__).resolve().parent.parent / "selectors.yaml",
        dashboard_username="admin",
        dashboard_password_hash=hash_password("TestPass1234!"),
        session_secret_key="test-session-secret-key-at-least-32-chars",
        session_cookie_secure=False,
        force_dry_run=True,
    )
    app = create_app(settings, start_scheduler=False)
    return TestClient(app), settings


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match, "Expected csrf_token hidden input in HTML"
    return match.group(1)


def test_health_and_unauthenticated_redirect(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}
        assert "Content-Security-Policy" in h.headers

        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/login"


def test_login_rate_limit_csrf_and_order_workflow(tmp_path: Path) -> None:
    client, settings = _make_client(tmp_path)
    with client:
        login_page = client.get("/login")
        assert login_page.status_code == 200
        login_csrf = _extract_csrf(login_page.text)

        # 5 wrong attempts trigger rate limit on 6th
        for _ in range(5):
            bad = client.post(
                "/login",
                data={"username": "admin", "password": "wrong", "csrf_token": login_csrf},
            )
            assert bad.status_code == 401

        blocked = client.post(
            "/login",
            data={"username": "admin", "password": "TestPass1234!", "csrf_token": login_csrf},
        )
        assert blocked.status_code == 429

        # Test valid login with a fresh client session
    client2, settings2 = _make_client(tmp_path / "c2")
    with client2:
        login_csrf2 = _extract_csrf(client2.get("/login").text)
        ok_login = client2.post(
            "/login",
            data={"username": "admin", "password": "TestPass1234!", "csrf_token": login_csrf2},
            follow_redirects=False,
        )
        assert ok_login.status_code == 303
        assert ok_login.headers["location"] == "/"

        dash = client2.get("/")
        assert dash.status_code == 200
        csrf = _extract_csrf(dash.text)

        # Missing CSRF rejected with 403
        bad_post = client2.post(
            "/kill-switch",
            data={"action": "activate", "csrf_token": "bogus"},
        )
        assert bad_post.status_code == 403

        # Create order via HTMX/form POST
        create_resp = client2.post(
            "/orders",
            data={
                "csrf_token": csrf,
                "order_id": "ui-test-1",
                "symbol": "فولاد",
                "side": "buy",
                "quantity": "100",
                "price": "5000",
                "execute_at": "2026-12-07T08:45:00+03:30",
                "dry_run": "true",
                "enabled": "true",
                "notes": "via test",
            },
            headers={"HX-Request": "true"},
        )
        assert create_resp.status_code == 200
        assert "ui-test-1" in create_resp.text

        # Export YAML includes created order
        export_resp = client2.get("/orders/export")
        assert export_resp.status_code == 200
        assert "ui-test-1" in export_resp.text

        # Upload invalid storage_state.json -> 400
        bad_upload = client2.post(
            "/session/upload",
            data={"csrf_token": csrf},
            files={"state_file": ("storage_state.json", b"{not valid json", "application/json")},
            headers={"HX-Request": "true"},
        )
        assert bad_upload.status_code == 400

        # Upload valid storage_state.json -> 200 & 0600 permissions
        good_upload = client2.post(
            "/session/upload",
            data={"csrf_token": csrf},
            files={
                "state_file": (
                    "storage_state.json",
                    b'{"cookies":[{"name":"sid","value":"abc","domain":"d.easytrader.ir","path":"/"}],"origins":[]}',
                    "application/json",
                )
            },
            headers={"HX-Request": "true"},
        )
        assert good_upload.status_code == 200
        admin_state = settings2.user_storage_state_path(1)
        assert admin_state.exists()
        mode = admin_state.stat().st_mode & 0o777
        assert mode == 0o600

        # Artifact path traversal blocked
        trav = client2.get("/artifacts/..%2Fledger.db")
        assert trav.status_code in (400, 404)

        # Valid PNG artifact served safely
        sample_png = settings2.artifacts_dir / "sample_shot.png"
        sample_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        art = client2.get("/artifacts/sample_shot.png")
        assert art.status_code == 200
        assert art.headers["content-type"] == "image/png"
        assert os.path.basename(str(sample_png)) == "sample_shot.png"


def test_i18n_translation_keys_match() -> None:
    en_keys = set(TRANSLATIONS["en"].keys())
    fa_keys = set(TRANSLATIONS["fa"].keys())
    assert en_keys == fa_keys
    for key in en_keys:
        if key == "login_subtitle_after":
            continue
        assert TRANSLATIONS["en"][key].strip(), f"Empty EN translation for {key}"
        assert TRANSLATIONS["fa"][key].strip(), f"Empty FA translation for {key}"


def test_language_select_switching_persists_across_login_and_partials(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        # Default is English LTR with flag-based language select on /login
        # (no visible Apply button).
        login_en = client.get("/login")
        assert login_en.status_code == 200
        assert '<html lang="en" dir="ltr"' in login_en.text
        assert 'id="lang-select"' in login_en.text
        assert "<selectedcontent></selectedcontent>" in login_en.text
        assert 'class="lang-flag"' in login_en.text
        noscript_apply = (
            "<noscript>\n"
            '    <button type="submit" class="btn btn-secondary">Apply</button>\n'
            "  </noscript>"
        )
        assert noscript_apply in login_en.text
        assert '<option value="en" lang="en" selected>' in login_en.text
        assert '<option value="fa" lang="fa" >' in login_en.text
        login_csrf = _extract_csrf(login_en.text)

        # Invalid CSRF on /language is rejected
        bad_csrf = client.post(
            "/language",
            data={"lang": "fa", "csrf_token": "bogus"},
            follow_redirects=False,
        )
        assert bad_csrf.status_code == 403

        # Unsupported language code is rejected
        bad_lang = client.post(
            "/language",
            data={"lang": "de", "csrf_token": login_csrf},
            follow_redirects=False,
        )
        assert bad_lang.status_code == 400

        # Switch to Persian on /login
        to_fa = client.post(
            "/language",
            data={"lang": "fa", "csrf_token": login_csrf},
            follow_redirects=False,
        )
        assert to_fa.status_code == 303
        assert to_fa.headers["location"] == "/login"
        assert client.cookies.get("le_lang") == "fa"

        login_fa = client.get("/login")
        assert login_fa.status_code == 200
        assert '<html lang="fa" dir="rtl"' in login_fa.text
        assert '<option value="fa" lang="fa" selected>' in login_fa.text
        assert "نام کاربری" in login_fa.text
        assert "رمز عبور" in login_fa.text

        # Sign in and verify Persian persists across dashboard & HTMX partials
        login_csrf_fa = _extract_csrf(login_fa.text)
        logged_in = client.post(
            "/login",
            data={
                "username": "admin",
                "password": "TestPass1234!",
                "csrf_token": login_csrf_fa,
            },
            follow_redirects=False,
        )
        assert logged_in.status_code == 303
        assert logged_in.headers["location"] == "/"

        dash_fa = client.get("/")
        assert dash_fa.status_code == 200
        assert '<html lang="fa" dir="rtl"' in dash_fa.text
        assert "زمان‌بندی سفارش جدید" in dash_fa.text
        assert "سفارش‌های زمان‌بندی‌شده و اجراشده" in dash_fa.text
        dash_csrf = _extract_csrf(dash_fa.text)

        create_fa = client.post(
            "/orders",
            data={
                "csrf_token": dash_csrf,
                "order_id": "fa-test-1",
                "symbol": "فولاد",
                "side": "buy",
                "quantity": "10",
                "price": "5000",
                "execute_at": "2026-12-07T08:45:00+03:30",
                "dry_run": "true",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert create_fa.status_code == 200
        assert "fa-test-1" in create_fa.text
        assert "ثبت شد" in create_fa.text
        assert "خرید" in create_fa.text
        assert "در انتظار" in create_fa.text

        status_fa = client.get("/partials/status")
        assert status_fa.status_code == 200
        assert "ساعت سرور (تهران)" in status_fa.text

        logs_fa = client.get("/partials/logs")
        assert logs_fa.status_code == 200
        assert "جزئیات" in logs_fa.text

        # Switch back to English from dashboard
        to_en = client.post(
            "/language",
            data={"lang": "en", "csrf_token": dash_csrf},
            follow_redirects=False,
        )
        assert to_en.status_code == 303
        assert to_en.headers["location"] == "/"
        assert client.cookies.get("le_lang") == "en"

        dash_en = client.get("/")
        assert dash_en.status_code == 200
        assert '<html lang="en" dir="ltr"' in dash_en.text
        assert "Schedule New Order" in dash_en.text
        assert "Scheduled &amp; Executed Orders" in dash_en.text


def test_multi_tab_dashboard_structure_and_role_gating(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        _login_client(client, "admin", "TestPass1234!")

        dash = client.get("/")
        assert dash.status_code == 200
        html = dash.text

        title_match = re.search(r"<title>(.*?)</title>", html, re.DOTALL)
        assert title_match is not None
        title = title_match.group(1)
        assert "Dashboard | lithium-easytrader" in title
        assert "<dialog" not in title

        assert 'role="tablist"' in html
        assert 'role="tab"' in html
        assert 'role="tabpanel"' in html
        assert 'id="tab-orders"' in html
        assert 'id="tab-sending"' in html
        assert 'id="panel-orders"' in html
        assert 'id="panel-sending"' in html
        assert 'hidden="until-found"' in html
        assert 'id="create-order-form"' in html
        assert 'id="import-orders-form"' in html
        assert 'id="order-form-feedback"' in html
        assert 'id="order-preview-total"' in html
        assert 'id="main-content"' in html
        assert 'class="skip-link visually-hidden"' in html
        assert 'data-theme="light"' in html
        assert 'class="btn btn-icon btn-ghost theme-btn theme-toggle"' in html
        assert 'data-theme-target="dark"' in html
        assert 'data-theme-choice=' not in html
        assert TRANSLATIONS["fa"]["tab_sending_orders"] == "ارسال سفارش"

        assert 'id="tab-users"' in html
        assert 'id="panel-users"' in html
        assert 'id="admin-users-section"' in html

        # Theme cookie: dark sticks; system/junk fall back to light
        client.cookies.set("le_theme", "dark")
        dark = client.get("/")
        assert 'data-theme="dark"' in dark.text
        assert 'data-theme-target="light"' in dark.text
        client.cookies.set("le_theme", "system")
        system = client.get("/")
        assert 'data-theme="light"' in system.text
        client.cookies.set("le_theme", "neon")
        junk = client.get("/")
        assert 'data-theme="light"' in junk.text
        client.cookies.set("le_theme", "light")

        # Non-admin user does not get Users tab/panel
        csrf = _extract_csrf(html)
        add_alice = client.post(
            "/admin/users",
            data={
                "csrf_token": csrf,
                "username": "alice",
                "password": "AlicePass123!",
                "role": "user",
                "telegram_chat_id": "",
            },
            headers={"HX-Request": "true"},
        )
        assert add_alice.status_code == 200

        client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        _login_client(client, "alice", "AlicePass123!")
        alice_dash = client.get("/").text
        assert 'id="tab-users"' not in alice_dash
        assert 'id="panel-users"' not in alice_dash
        assert 'id="admin-users-section"' not in alice_dash
        assert 'role="tablist"' in alice_dash
        assert 'hidden="until-found"' in alice_dash

        # FA still renders until-found on inactive panels
        alice_csrf = _extract_csrf(alice_dash)
        to_fa = client.post(
            "/language",
            data={"lang": "fa", "csrf_token": alice_csrf},
            follow_redirects=False,
        )
        assert to_fa.status_code == 303
        alice_fa = client.get("/").text
        assert '<html lang="fa" dir="rtl"' in alice_fa
        assert 'hidden="until-found"' in alice_fa
        assert "ارسال سفارش" in alice_fa


def _login_client(client: TestClient, username: str, password: str) -> str:
    login_page = client.get("/login")
    assert login_page.status_code == 200
    login_csrf = _extract_csrf(login_page.text)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": login_csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    dash = client.get("/")
    assert dash.status_code == 200
    return _extract_csrf(dash.text)


def test_multi_tenant_user_management_and_isolation(tmp_path: Path) -> None:
    # Seed a legacy storage_state.json to verify automatic migration to admin session
    legacy_dir = tmp_path / "data"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "storage_state.json").write_text(
        '{"cookies":[{"name":"legacy","value":"1","domain":"d.easytrader.ir","path":"/"}],"origins":[]}',
        encoding="utf-8",
    )

    admin_client, settings = _make_client(tmp_path)
    with admin_client:
        admin_csrf = _login_client(admin_client, "admin", "TestPass1234!")
        assert settings.user_storage_state_path(1).exists()

        # Admin creates two regular users: alice and bob
        create_alice = admin_client.post(
            "/admin/users",
            data={
                "csrf_token": admin_csrf,
                "username": "alice",
                "password": "AlicePass123!",
                "role": "user",
                "telegram_chat_id": "100001",
            },
            headers={"HX-Request": "true"},
        )
        assert create_alice.status_code == 200
        assert "alice" in create_alice.text

        create_bob = admin_client.post(
            "/admin/users",
            data={
                "csrf_token": admin_csrf,
                "username": "bob",
                "password": "BobPass1234!",
                "role": "user",
            },
            headers={"HX-Request": "true"},
        )
        assert create_bob.status_code == 200
        assert "bob" in create_bob.text

        # Duplicate username rejected with 409
        dup = admin_client.post(
            "/admin/users",
            data={
                "csrf_token": admin_csrf,
                "username": "alice",
                "password": "AlicePass123!",
                "role": "user",
            },
            headers={"HX-Request": "true"},
        )
        assert dup.status_code == 409

        # Admin cannot disable themselves
        self_dis = admin_client.post(
            "/admin/users/1/toggle-enabled",
            data={"csrf_token": admin_csrf},
            headers={"HX-Request": "true"},
        )
        assert self_dis.status_code == 400

        # Sign in as Alice in a separate client
        app = admin_client.app
        alice_client = TestClient(app)
        bob_client = TestClient(app)
        with alice_client, bob_client:
            alice_csrf = _login_client(alice_client, "alice", "AlicePass123!")
            bob_csrf = _login_client(bob_client, "bob", "BobPass1234!")

            # Non-admin cannot access admin panel or user management endpoints
            alice_dash = alice_client.get("/").text
            assert 'id="admin-users-section"' not in alice_dash
            assert alice_client.get("/partials/users").status_code == 403
            assert (
                alice_client.post(
                    "/admin/users",
                    data={
                        "csrf_token": alice_csrf,
                        "username": "eve",
                        "password": "EvePass1234!",
                        "role": "user",
                    },
                    headers={"HX-Request": "true"},
                ).status_code
                == 403
            )

            # Both Alice and Bob create an order with the same order_id ("open-1")
            for c, csrf_tok, sym in (
                (alice_client, alice_csrf, "فولاد"),
                (bob_client, bob_csrf, "شستا"),
            ):
                r = c.post(
                    "/orders",
                    data={
                        "csrf_token": csrf_tok,
                        "order_id": "open-1",
                        "symbol": sym,
                        "side": "buy",
                        "quantity": "10",
                        "price": "5000",
                        "execute_at": "2026-12-07T08:45:00+03:30",
                        "dry_run": "true",
                        "enabled": "true",
                    },
                    headers={"HX-Request": "true"},
                )
                assert r.status_code == 200

            # Alice sees only فولاد, Bob sees only شستا, Admin sees neither
            assert "فولاد" in alice_client.get("/partials/orders").text
            assert "شستا" not in alice_client.get("/partials/orders").text
            assert "شستا" in bob_client.get("/partials/orders").text
            assert "فولاد" not in bob_client.get("/partials/orders").text
            assert "open-1" not in admin_client.get("/partials/orders").text

            # Alice uploads her own storage_state.json -> user_2.json, not Bob's user_3.json
            up = alice_client.post(
                "/session/upload",
                data={"csrf_token": alice_csrf},
                files={
                    "state_file": (
                        "storage_state.json",
                        b'{"cookies":[{"name":"alice","value":"1","domain":"d.easytrader.ir","path":"/"}],"origins":[]}',
                        "application/json",
                    )
                },
                headers={"HX-Request": "true"},
            )
            assert up.status_code == 200
            assert settings.user_storage_state_path(2).exists()
            assert not settings.user_storage_state_path(3).exists()

            # Tenant artifact isolation: Bob cannot fetch Alice's u2__* screenshot
            alice_shot = settings.artifacts_dir / "u2__open-1_prewarm.png"
            alice_shot.write_bytes(b"\x89PNG\r\n\x1a\n")
            assert alice_client.get("/artifacts/u2__open-1_prewarm.png").status_code == 200
            assert bob_client.get("/artifacts/u2__open-1_prewarm.png").status_code == 403
            assert admin_client.get("/artifacts/u2__open-1_prewarm.png").status_code == 403

            # Alice updates her Telegram ID and password
            tg_resp = alice_client.post(
                "/account/telegram",
                data={"csrf_token": alice_csrf, "telegram_chat_id": "777888"},
                headers={"HX-Request": "true"},
            )
            assert tg_resp.status_code == 200
            assert "777888" in tg_resp.text

            pw_resp = alice_client.post(
                "/account/password",
                data={
                    "csrf_token": alice_csrf,
                    "current_password": "AlicePass123!",
                    "new_password": "AliceNewPass99!",
                    "confirm_password": "AliceNewPass99!",
                },
                headers={"HX-Request": "true"},
            )
            assert pw_resp.status_code == 200

            # Admin disables Alice -> Alice's active session immediately becomes 401/redirected
            dis = admin_client.post(
                "/admin/users/2/toggle-enabled",
                data={"csrf_token": admin_csrf},
                headers={"HX-Request": "true"},
            )
            assert dis.status_code == 200
            assert alice_client.get("/", follow_redirects=False).status_code == 303

            # Disabled Alice gets 403 even with her new password
            alice_login_page = alice_client.get("/login")
            dis_login = alice_client.post(
                "/login",
                data={
                    "username": "alice",
                    "password": "AliceNewPass99!",
                    "csrf_token": _extract_csrf(alice_login_page.text),
                },
            )
            assert dis_login.status_code == 403

            # Admin deletes Alice -> removes Alice and her user_2.json file
            del_resp = admin_client.post(
                "/admin/users/2/delete",
                data={"csrf_token": admin_csrf},
                headers={"HX-Request": "true"},
            )
            assert del_resp.status_code == 200
            assert not settings.user_storage_state_path(2).exists()


def test_retry_fields_same_symbol_warning_and_broker_clock_endpoint(tmp_path: Path) -> None:
    class _ClockHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, body: bytes = b"") -> None:
            self.send_response_only(200)
            self.send_header("Date", email.utils.format_datetime(datetime.now(UTC), usegmt=True))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_HEAD(self) -> None:  # noqa: N802
            self._send()

        def do_GET(self) -> None:  # noqa: N802
            self._send(b"ok")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _ = format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ClockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        settings = Settings(
            data_dir=tmp_path / "data",
            artifacts_dir=tmp_path / "artifacts",
            selectors_file=Path(__file__).resolve().parent.parent / "selectors.yaml",
            broker_base_url=f"http://127.0.0.1:{port}/",
            dashboard_username="admin",
            dashboard_password_hash=hash_password("TestPass1234!"),
            session_secret_key="test-session-secret-key-at-least-32-chars",
            session_cookie_secure=False,
            force_dry_run=False,
        )
        client = TestClient(create_app(settings, start_scheduler=False))
        with client:
            csrf = _login_client(client, "admin", "TestPass1234!")

            # Retry interval < 300ms rejected (422)
            bad_retry = client.post(
                "/orders",
                data={
                    "csrf_token": csrf,
                    "order_id": "bad-retry",
                    "symbol": "فولاد",
                    "side": "buy",
                    "quantity": "10",
                    "price": "5000",
                    "execute_at": "2026-12-07T08:45:00+03:30",
                    "retry_max_attempts": "4",
                    "retry_window_ms": "2000",
                    "retry_interval_ms": "200",
                    "enabled": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert bad_retry.status_code == 422

            # Valid live order with retry policy
            ok1 = client.post(
                "/orders",
                data={
                    "csrf_token": csrf,
                    "order_id": "fast-1",
                    "symbol": "فولاد",
                    "side": "buy",
                    "quantity": "10",
                    "price": "5000",
                    "execute_at": "2026-12-07T08:45:00.100+03:30",
                    "retry_max_attempts": "5",
                    "retry_window_ms": "2000",
                    "retry_interval_ms": "350",
                    "enabled": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert ok1.status_code == 200
            assert "RETRY" in ok1.text

            # Second live order on same symbol within 350ms shows pacing warning banner
            ok2 = client.post(
                "/orders",
                data={
                    "csrf_token": csrf,
                    "order_id": "fast-2",
                    "symbol": "فولاد",
                    "side": "buy",
                    "quantity": "15",
                    "price": "5000",
                    "execute_at": "2026-12-07T08:45:00.250+03:30",
                    "enabled": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert ok2.status_code == 200
            assert "banner-warning" in ok2.text
            assert "350 ms" in ok2.text

            # Export YAML includes retry fields
            exported = client.get("/orders/export").text
            assert "retry_max_attempts: 5" in exported
            assert "retry_window_ms: 2000" in exported
            assert "retry_interval_ms: 350" in exported

            # Broker clock probe endpoint returns status_bar with offset telemetry
            probe_resp = client.post(
                "/diagnostics/broker-clock",
                data={"csrf_token": csrf},
                headers={"HX-Request": "true"},
            )
            assert probe_resp.status_code == 200
            assert "Broker clock offset:" in probe_resp.text
            assert "http-date" in probe_resp.text
    finally:
        server.shutdown()
        server.server_close()


def test_app_logo_served_and_rendered(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        logo_resp = client.get("/static/lithium.png")
        assert logo_resp.status_code == 200
        assert logo_resp.headers["content-type"] == "image/png"
        assert len(logo_resp.content) > 0

        login_resp = client.get("/login")
        assert login_resp.status_code == 200
        assert 'href="/static/lithium.png"' in login_resp.text
        assert 'src="/static/lithium.png"' in login_resp.text

        login_csrf = _extract_csrf(login_resp.text)
        client.post(
            "/login",
            data={"username": "admin", "password": "TestPass1234!", "csrf_token": login_csrf},
            follow_redirects=False,
        )
        dash_resp = client.get("/")
        assert dash_resp.status_code == 200
        assert 'href="/static/lithium.png"' in dash_resp.text
        assert 'src="/static/lithium.png"' in dash_resp.text


def test_orders_table_shows_newer_first_while_next_order_stays_earliest(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        csrf = _login_client(client, "admin", "TestPass1234!")
        specs = [
            ("ord-old-disabled", "2026-12-06T08:45:00+03:30", False),
            ("ord-tomorrow", "2026-12-08T08:45:00+03:30", True),
            ("ord-today-1", "2026-12-07T08:45:00+03:30", True),
            ("ord-today-2", "2026-12-07T08:45:00+03:30", True),
            ("ord-later-disabled", "2026-12-09T08:45:00+03:30", False),
        ]
        last_resp = None
        for order_id, execute_at, enabled in specs:
            payload: dict[str, str] = {
                "csrf_token": csrf,
                "order_id": order_id,
                "symbol": "فولاد",
                "side": "buy",
                "quantity": "10",
                "price": "5000",
                "execute_at": execute_at,
                "dry_run": "true",
            }
            if enabled:
                payload["enabled"] = "true"
            last_resp = client.post(
                "/orders",
                data=payload,
                headers={"HX-Request": "true"},
            )
            assert last_resp.status_code == 200

        expected_display_order = [
            "ord-later-disabled",
            "ord-tomorrow",
            "ord-today-2",
            "ord-today-1",
            "ord-old-disabled",
        ]
        row_key_re = re.compile(
            r'<th scope="row" class="mono">\s*<span class="ltr-isolate">([^<]+)</span>'
        )
        assert last_resp is not None
        assert row_key_re.findall(last_resp.text) == expected_display_order

        partial_orders = client.get("/partials/orders")
        assert partial_orders.status_code == 200
        assert row_key_re.findall(partial_orders.text) == expected_display_order

        dash = client.get("/")
        assert dash.status_code == 200
        orders_section = dash.text.split('class="orders-table"', 1)[1].split("</table>", 1)[0]
        assert row_key_re.findall(orders_section) == expected_display_order

        # Next Scheduled Order card must still pick the earliest enabled pending order
        status_resp = client.get("/partials/status")
        assert status_resp.status_code == 200
        next_match = re.search(
            r'Next Scheduled Order.*?<span class="ltr-isolate">([^<]+)</span>',
            status_resp.text,
            re.DOTALL,
        )
        assert next_match is not None
        assert next_match.group(1) == "ord-today-1"

        # YAML export remains in chronological order
        exported = client.get("/orders/export").text
        export_keys = re.findall(r"order_id:\s*([^\s]+)", exported)
        assert export_keys == [
            "ord-old-disabled",
            "ord-today-1",
            "ord-today-2",
            "ord-tomorrow",
            "ord-later-disabled",
        ]


def test_order_id_optional_in_dashboard_and_autogenerated_on_submit(
    tmp_path: Path, monkeypatch
) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        csrf = _login_client(client, "admin", "TestPass1234!")
        dash_html = client.get("/").text

        # Label does not show mandatory '*' and input does not have 'required'
        label_match = re.search(r'<label for="order-id">.*?</label>', dash_html, re.DOTALL)
        assert label_match is not None
        assert "*" not in label_match.group(0)

        input_match = re.search(r'<input\b[^>]*id="order-id"[^>]*>', dash_html, re.DOTALL)
        assert input_match is not None
        assert "required" not in input_match.group(0)
        assert 'pattern="[A-Za-z0-9_.-]{1,64}"' in input_match.group(0)

        # Submitting with empty order_id generates a valid ID
        resp_empty = client.post(
            "/orders",
            data={
                "csrf_token": csrf,
                "order_id": "",
                "symbol": "فولاد",
                "side": "buy",
                "quantity": "10",
                "price": "5000",
                "execute_at": "2026-12-07T08:45:00+03:30",
                "dry_run": "true",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert resp_empty.status_code == 200

        # Submitting with order_id omitted completely also generates a valid ID
        resp_omitted = client.post(
            "/orders",
            data={
                "csrf_token": csrf,
                "symbol": "شستا",
                "side": "sell",
                "quantity": "20",
                "price": "3000",
                "execute_at": "2026-12-07T08:46:00+03:30",
                "dry_run": "true",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert resp_omitted.status_code == 200

        # Submitting with whitespace-only order_id also generates a valid ID
        resp_ws = client.post(
            "/orders",
            data={
                "csrf_token": csrf,
                "order_id": "   ",
                "symbol": "خودرو",
                "side": "buy",
                "quantity": "30",
                "price": "2000",
                "execute_at": "2026-12-07T08:47:00+03:30",
                "dry_run": "true",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert resp_ws.status_code == 200

        row_key_re = re.compile(
            r'<th scope="row" class="mono">\s*<span class="ltr-isolate">([^<]+)</span>'
        )
        keys = row_key_re.findall(resp_ws.text)
        assert len(keys) == 3
        assert len(set(keys)) == 3
        for key in keys:
            assert key.startswith("ord-")
            assert ORDER_ID_RE.match(key)

        # Invalid non-empty order_id is still rejected with 422
        bad_id = client.post(
            "/orders",
            data={
                "csrf_token": csrf,
                "order_id": "bad id!",
                "symbol": "فولاد",
                "side": "buy",
                "quantity": "10",
                "price": "5000",
                "execute_at": "2026-12-07T08:48:00+03:30",
            },
            headers={"HX-Request": "true"},
        )
        assert bad_id.status_code == 422

        # Hypothetical generated ID collision does not overwrite an existing order
        existing_key = keys[0]
        seq = iter([existing_key, "ord-fresh-unique-1"])
        monkeypatch.setattr("lithium_easytrader.config.generate_order_id", lambda: next(seq))
        monkeypatch.setattr("lithium_easytrader.web.app.generate_order_id", lambda: next(seq))
        resp_collision = client.post(
            "/orders",
            data={
                "csrf_token": csrf,
                "order_id": "",
                "symbol": "وبملت",
                "side": "buy",
                "quantity": "40",
                "price": "1500",
                "execute_at": "2026-12-07T08:49:00+03:30",
                "dry_run": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert resp_collision.status_code == 200
        assert "ord-fresh-unique-1" in resp_collision.text
        assert len(row_key_re.findall(resp_collision.text)) == 4


def test_table_scroll_preservation_markup_present(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        csrf = _login_client(client, "admin", "TestPass1234!")
        for i in range(2):
            r = client.post(
                "/orders",
                data={
                    "csrf_token": csrf,
                    "order_id": f"ord-markup-{i}",
                    "symbol": "فولاد",
                    "side": "buy",
                    "quantity": "10",
                    "price": "5000",
                    "execute_at": "2026-12-07T08:45:00+03:30",
                    "dry_run": "true",
                    "enabled": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert r.status_code == 200

        dash_html = client.get("/").text
        assert '<body hx-ext="preserve-scroll">' in dash_html
        assert 'id="orders-table-region"' in dash_html
        assert 'id="logs-table-region"' in dash_html
        assert 'id="users-table-region" data-preserve-scroll="true"' in dash_html
        assert dash_html.count('data-preserve-scroll="true"') == 3
        assert 'data-row-key="ord-markup-0"' in dash_html
        assert 'data-row-key="ord-markup-1"' in dash_html

        logs_html = client.get("/partials/logs").text
        assert 'data-row-key="' in logs_html

        users_html = client.get("/partials/users").text
        assert 'data-row-key="1"' in users_html


@pytest.mark.asyncio
async def test_orders_table_preserves_scroll_across_polling_and_updates(tmp_path: Path) -> None:
    import asyncio
    import socket

    import uvicorn
    from playwright.async_api import async_playwright

    from lithium_easytrader.browser import LOW_MEMORY_CHROMIUM_ARGS
    from lithium_easytrader.config import OrderInput

    settings = Settings(
        data_dir=tmp_path / "data",
        artifacts_dir=tmp_path / "artifacts",
        selectors_file=Path(__file__).resolve().parent.parent / "selectors.yaml",
        dashboard_username="admin",
        dashboard_password_hash=hash_password("TestPass1234!"),
        session_secret_key="test-session-secret-key-at-least-32-chars",
        session_cookie_secure=False,
        force_dry_run=True,
    )
    app = create_app(settings, start_scheduler=False)
    services = app.state.services
    admin = services.ledger.get_user_by_username("admin")
    assert admin is not None

    # Seed enough orders and audit logs to overflow both .table-wrapper scroll containers
    for idx in range(25):
        key = f"scroll-ord-{idx:02d}"
        services.ledger.create_or_update_order(
            admin.id,
            OrderInput(
                order_id=key,
                symbol="فولاد",
                side="buy" if idx % 2 == 0 else "sell",
                quantity=10 + idx,
                price=5000,
                execute_at=f"2026-12-07T08:{idx:02d}:00+03:30",
                dry_run=True,
                enabled=True,
                notes=f"Note line for order {idx}",
            ),
            default_max_order_value=settings.default_max_order_value,
        )
        services.ledger.add_audit_log("seed_order", user_id=admin.id, order_key=key)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=list(LOW_MEMORY_CHROMIUM_ARGS))
            context = await browser.new_context(viewport={"width": 1366, "height": 840})
            page = await context.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda exc: console_errors.append(str(exc)))

            await page.goto(f"http://127.0.0.1:{port}/login", wait_until="networkidle")
            await page.fill("#login-username", "admin")
            await page.fill("#login-password", "TestPass1234!")
            await page.click('button[type="submit"]')
            await page.wait_for_url(f"http://127.0.0.1:{port}/")
            await page.wait_for_selector("#orders-table-region .table-wrapper")

            initial_chrome = await page.evaluate(
                """() => {
                  const region = document.getElementById("orders-table-region");
                  const heading = document.querySelector(".orders-heading-row");
                  const toolbar = document.querySelector(".orders-toolbar");
                  const search = document.getElementById("orders-search");
                  const filters = document.querySelector("[data-order-filter-group]");
                  const row = region.querySelector("tbody tr");
                  const cell = row.querySelector("td");
                  const actions = row.querySelector(".row-actions");
                  const headingBox = heading.getBoundingClientRect();
                  const toolbarBox = toolbar.getBoundingClientRect();
                  const searchBox = search.getBoundingClientRect();
                  const filtersBox = filters.getBoundingClientRect();
                  return {
                    headingOutsideRegion: !region.contains(heading),
                    toolbarOutsideRegion: !region.contains(toolbar),
                    headingBeforeToolbar: headingBox.bottom <= toolbarBox.top + 1,
                    controlsAligned:
                      Math.abs(
                        searchBox.top + searchBox.height / 2 -
                          (filtersBox.top + filtersBox.height / 2)
                      ) <= 1,
                    exportInHeading: Boolean(
                      heading.querySelector('a[href="/orders/export"]')
                    ),
                    sendInHeading: Boolean(
                      heading.querySelector('[data-switch-tab="sending"]')
                    ),
                    searchInToolbar: toolbar.contains(search),
                    filtersInToolbar: toolbar.contains(filters),
                    cellPaddingBlock: parseFloat(getComputedStyle(cell).paddingTop),
                    actionWrap: getComputedStyle(actions).flexWrap,
                    actionMinHeight: parseFloat(
                      getComputedStyle(actions.querySelector(".btn")).minHeight
                    ),
                  };
                }"""
            )
            assert initial_chrome["headingOutsideRegion"] is True
            assert initial_chrome["toolbarOutsideRegion"] is True
            assert initial_chrome["headingBeforeToolbar"] is True
            assert initial_chrome["controlsAligned"] is True
            assert initial_chrome["exportInHeading"] is True
            assert initial_chrome["sendInHeading"] is True
            assert initial_chrome["searchInToolbar"] is True
            assert initial_chrome["filtersInToolbar"] is True
            assert initial_chrome["cellPaddingBlock"] <= 8
            assert initial_chrome["actionWrap"] == "nowrap"
            assert initial_chrome["actionMinHeight"] >= 36
            theme_toggle = page.locator("[data-theme-toggle]")
            assert await theme_toggle.count() == 1
            assert await theme_toggle.get_attribute("data-theme-target") == "dark"
            assert await theme_toggle.get_attribute("aria-label") == "Switch to dark theme"
            assert await theme_toggle.get_attribute("data-tooltip") == "Switch to dark theme"
            await theme_toggle.hover()
            await page.wait_for_function(
                "() => document.getElementById('ui-tooltip')?.textContent"
                " === 'Switch to dark theme'"
            )
            await page.mouse.move(0, 0)

            search = page.locator("#orders-search")
            await search.fill("scroll-ord")
            await page.click('[data-order-filter="queued"]')
            async with page.expect_response(
                lambda r: r.url.endswith("/partials/orders") and r.status == 200,
                timeout=8000,
            ):
                pass
            await page.wait_for_timeout(100)
            assert await search.input_value() == "scroll-ord"
            assert await page.get_attribute(
                '[data-order-filter-group] .filter-pill[aria-pressed="true"]',
                "data-order-filter",
            ) == "queued"
            await search.fill("")
            await page.click('[data-order-filter="all"]')

            # Verify orders wrapper overflows and scroll down using mouse wheel while focused
            wrapper = page.locator("#orders-table-region .table-wrapper")
            await wrapper.focus()
            box = await wrapper.bounding_box()
            assert box is not None
            await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            await page.mouse.wheel(0, 650)
            await page.wait_for_function(
                "() => document.querySelector('#orders-table-region .table-wrapper')"
                ".scrollTop > 300"
            )
            # Wait for scrollend so active-scroll tracking settles before baseline capture
            await page.wait_for_timeout(200)

            baseline = await page.evaluate(
                """() => {
                  const w = document.querySelector('#orders-table-region .table-wrapper');
                  const wr = w.getBoundingClientRect();
                  const thead = w.querySelector('thead');
                  const visTop = thead ? thead.getBoundingClientRect().bottom : wr.top;
                  let anchorRow = null;
                  for (const tr of w.querySelectorAll('tbody > tr')) {
                    if (tr.getBoundingClientRect().bottom > visTop + 1) {
                      anchorRow = tr;
                      break;
                    }
                  }
                  window.__origOrdersWrapper = w;
                  window.__origAnchorRow = anchorRow;
                  window.__origAnchorKey = anchorRow.getAttribute('data-row-key');
                  return {
                    scrollTop: w.scrollTop,
                    scrollHeight: w.scrollHeight,
                    clientHeight: w.clientHeight,
                    focused: document.activeElement === w,
                    anchorKey: window.__origAnchorKey,
                    anchorOffset: anchorRow.getBoundingClientRect().top - wr.top,
                  };
                }"""
            )
            assert baseline["scrollHeight"] > baseline["clientHeight"]
            assert baseline["scrollTop"] > 300
            assert baseline["focused"] is True

            # 1. Wait for a real 5s HTMX background poll (/partials/orders) with no data changes
            async with page.expect_response(
                lambda r: r.url.endswith("/partials/orders") and r.status == 200,
                timeout=8000,
            ):
                pass
            await page.wait_for_timeout(100)

            after_poll = await page.evaluate(
                """() => {
                  const w = document.querySelector('#orders-table-region .table-wrapper');
                  const anchorRow = w.querySelector(
                    `tr[data-row-key="${window.__origAnchorKey}"]`
                  );
                  return {
                    scrollTop: w.scrollTop,
                    sameWrapper: w === window.__origOrdersWrapper,
                    sameAnchorRow: anchorRow === window.__origAnchorRow,
                    stillFocused: document.activeElement === w,
                  };
                }"""
            )
            assert after_poll["scrollTop"] == baseline["scrollTop"]
            assert after_poll["sameWrapper"] is True
            assert after_poll["sameAnchorRow"] is True
            assert after_poll["stillFocused"] is True

            # 2. Mutate orders above & below viewport, then wait for next real 5s poll
            services.ledger.create_or_update_order(
                admin.id,
                OrderInput(
                    order_id="scroll-ord-newest",
                    symbol="شستا",
                    side="buy",
                    quantity=99,
                    price=4000,
                    execute_at="2026-12-08T08:45:00+03:30",
                    dry_run=True,
                    enabled=True,
                    notes="Inserted at top while user scrolled down",
                ),
                default_max_order_value=settings.default_max_order_value,
            )
            services.ledger.finalize_execution(
                admin.id,
                "scroll-ord-24",
                status="FAILED",
                last_error="Simulated error text that increases top row height significantly",
            )
            services.ledger.delete_order(admin.id, "scroll-ord-00")

            async with page.expect_response(
                lambda r: r.url.endswith("/partials/orders") and r.status == 200,
                timeout=8000,
            ):
                pass
            await page.wait_for_timeout(100)

            after_mutation_poll = await page.evaluate(
                """() => {
                  const w = document.querySelector('#orders-table-region .table-wrapper');
                  const newTop = w.querySelector('tr[data-row-key="scroll-ord-newest"]');
                  const deleted = w.querySelector('tr[data-row-key="scroll-ord-00"]');
                  const anchorRow = w.querySelector(
                    `tr[data-row-key="${window.__origAnchorKey}"]`
                  );
                  const wr = w.getBoundingClientRect();
                  const ar = anchorRow.getBoundingClientRect();
                  const countEl = document.querySelector("#orders-visible-count");
                  return {
                    scrollTop: w.scrollTop,
                    hasNewTop: Boolean(newTop),
                    hasDeleted: Boolean(deleted),
                    sameWrapper: w === window.__origOrdersWrapper,
                    sameAnchorRow: anchorRow === window.__origAnchorRow,
                    anchorOffset: ar.top - wr.top,
                    totalText: countEl ? countEl.textContent : '',
                  };
                }"""
            )
            assert after_mutation_poll["hasNewTop"] is True
            assert after_mutation_poll["hasDeleted"] is False
            assert after_mutation_poll["sameWrapper"] is True
            assert after_mutation_poll["sameAnchorRow"] is True
            assert after_mutation_poll["scrollTop"] >= baseline["scrollTop"]
            assert abs(after_mutation_poll["anchorOffset"] - baseline["anchorOffset"]) <= 2.0
            assert "25" in after_mutation_poll["totalText"]

            # 3. Clicking an inline row action button while scrolled keeps scrollTop intact
            row_sel = 'tr[data-row-key="scroll-ord-12"]'
            btn_sel = f'{row_sel} form[action="/orders/scroll-ord-12/toggle-enabled"] button'
            toggle_btn = page.locator(btn_sel)
            await toggle_btn.scroll_into_view_if_needed()
            pre_click_top = await wrapper.evaluate("el => el.scrollTop")
            async with page.expect_response(
                lambda r: r.url.endswith("/orders/scroll-ord-12/toggle-enabled") and r.status == 200
            ):
                await toggle_btn.click()
            await page.wait_for_timeout(100)
            post_click = await page.evaluate(
                """(sel) => {
                  const w = document.querySelector('#orders-table-region .table-wrapper');
                  const btn = w.querySelector(sel);
                  return {
                    scrollTop: w.scrollTop,
                    sameWrapper: w === window.__origOrdersWrapper,
                    btnLabel: btn ? (btn.getAttribute('aria-label') || '').trim() : '',
                    btnTooltip: btn ? (btn.getAttribute('data-tooltip') || '').trim() : '',
                  };
                }""",
                btn_sel,
            )
            assert post_click["sameWrapper"] is True
            assert abs(post_click["scrollTop"] - pre_click_top) <= 2.0
            assert post_click["btnLabel"] == "Enable"
            assert post_click["btnTooltip"] == "Enable"

            # 4. Also verify logs-table-region preserves scroll on /partials/logs refresh
            await page.click("#tab-logs")
            await page.wait_for_selector('#panel-logs:not([hidden])')
            logs_wrapper = page.locator("#logs-table-region .table-wrapper")
            logs_box = await logs_wrapper.bounding_box()
            assert logs_box is not None
            await logs_wrapper.evaluate("el => { el.scrollTop = 250; }")
            await page.wait_for_timeout(200)
            logs_baseline = await page.evaluate(
                """() => {
                  const wrapper = document.querySelector('#logs-table-region .table-wrapper');
                  const wrapperRect = wrapper.getBoundingClientRect();
                  const thead = wrapper.querySelector('thead');
                  const visibleTop = thead ? thead.getBoundingClientRect().bottom : wrapperRect.top;
                  const anchor = Array.from(wrapper.querySelectorAll('tbody > tr')).find(
                    (row) => row.getBoundingClientRect().bottom > visibleTop + 1
                  );
                  return {
                    scrollTop: wrapper.scrollTop,
                    anchorKey: anchor.getAttribute('data-row-key'),
                    anchorOffset: anchor.getBoundingClientRect().top - wrapperRect.top,
                  };
                }"""
            )
            assert logs_baseline["scrollTop"] > 150
            async with page.expect_response(
                lambda r: r.url.endswith("/partials/logs") and r.status == 200
            ):
                await page.click('#panel-logs button[hx-get="/partials/logs"]')
            await page.wait_for_timeout(100)
            logs_after_refresh = await page.evaluate(
                """(key) => {
                  const wrapper = document.querySelector('#logs-table-region .table-wrapper');
                  const anchor = wrapper.querySelector(`tr[data-row-key="${key}"]`);
                  return {
                    scrollTop: wrapper.scrollTop,
                    anchorOffset:
                      anchor.getBoundingClientRect().top - wrapper.getBoundingClientRect().top,
                  };
                }""",
                logs_baseline["anchorKey"],
            )
            assert logs_after_refresh["scrollTop"] >= logs_baseline["scrollTop"]
            assert abs(logs_after_refresh["anchorOffset"] - logs_baseline["anchorOffset"]) <= 2.0

            # 5. The shared visual layout must fit every tab in both reading directions.
            for lang in ("en", "fa"):
                await context.add_cookies(
                    [{"name": "le_lang", "value": lang, "url": f"http://127.0.0.1:{port}"}]
                )
                await page.reload()
                assert await page.get_attribute("html", "dir") == (
                    "rtl" if lang == "fa" else "ltr"
                )
                for theme in ("light", "dark"):
                    toggle = page.locator("[data-theme-toggle]")
                    if await page.get_attribute("html", "data-theme") != theme:
                        await toggle.click()
                    assert await page.get_attribute("html", "data-theme") == theme
                    assert await toggle.get_attribute("data-theme-target") == (
                        "light" if theme == "dark" else "dark"
                    )
                    for width in (1440, 768, 375):
                        await page.set_viewport_size({"width": width, "height": 900})
                        for tab in ("orders", "sending", "session", "logs", "account", "users"):
                            await page.click(f"#tab-{tab}")
                            await page.wait_for_selector(f"#panel-{tab}:not([hidden])")
                            dimensions = await page.evaluate(
                                "({page: document.documentElement.scrollWidth, "
                                "viewport: window.innerWidth})"
                            )
                            assert dimensions["page"] <= dimensions["viewport"], (
                                lang, theme, width, tab, dimensions
                            )
                        await page.click("#tab-orders")
                        search = page.locator("#orders-search")
                        await search.fill("no-such-order")
                        await page.wait_for_selector("#orders-filter-empty:not([hidden])")
                        await search.fill("")
                        await page.wait_for_selector(
                            "#orders-filter-empty[hidden]", state="attached"
                        )
                        await page.click('[data-order-filter="issues"]')
                        assert await page.get_attribute(
                            '[data-order-filter="issues"]', "aria-pressed"
                        ) == "true"
                        await page.click('[data-order-filter="all"]')
                        assert await page.locator(
                            '#status-bar-region form[action="/kill-switch"] button'
                        ).is_visible()

            assert console_errors == []
            await browser.close()
    finally:
        server.should_exit = True
        await server_task
