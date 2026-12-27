from __future__ import annotations

import email.utils
import http.server
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lithium_easytrader import __version__
from lithium_easytrader.auth import hash_password
from lithium_easytrader.browser import _ContextSlot
from lithium_easytrader.config import ORDER_ID_RE, Settings
from lithium_easytrader.timeutil import now_tehran
from lithium_easytrader.web.app import create_app
from lithium_easytrader.web.i18n import TRANSLATIONS, get_translations
from lithium_easytrader.web.ui_text import JS_KEYS, UI_TEXT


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
        assert h.json() == {"status": "ok", "version": __version__}
        assert __version__.strip()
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


def test_session_card_shows_broker_account(tmp_path: Path) -> None:
    """Valid sessions show the broker profile label; anything else leaves the card alone."""
    client, _ = _make_client(tmp_path)
    with client:
        csrf = _extract_csrf(client.get("/login").text)
        logged_in = client.post(
            "/login",
            data={"username": "admin", "password": "TestPass1234!", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert logged_in.status_code == 303
        services = client.app.state.services
        admin = services.ledger.get_user_by_username("admin")
        assert admin is not None

        plain = client.get("/")
        assert 'data-theme="light"' in plain.text
        assert "sess-account" not in plain.text

        services.ledger.set_session_health(
            admin.id,
            "valid",
            "Authenticated session verified",
            account="کاربر آزمایشی",
        )
        light = client.get("/")
        assert "Signed in as" in light.text
        assert "کاربر آزمایشی" in light.text
        assert 'class="sess-account"' in light.text

        client.cookies.set("le_theme", "dark")
        dark = client.get("/")
        assert 'data-theme="dark"' in dark.text
        assert "کاربر آزمایشی" in dark.text
        assert 'class="sess-account"' in dark.text

        client.cookies.set("le_lang", "fa")
        persian = client.get("/")
        assert "وارد شده با" in persian.text
        assert "کاربر آزمایشی" in persian.text
        client.cookies.set("le_lang", "en")

        services.ledger.set_session_health(admin.id, "expired", "Login prompt visible")
        expired = client.get("/")
        assert "sess-account" not in expired.text
        assert "کاربر آزمایشی" not in expired.text

        services.ledger.set_session_health(
            admin.id, "valid", "Authenticated session verified", account="<b>x</b>"
        )
        escaped = client.get("/")
        assert "<b>x</b>" not in escaped.text
        assert "&lt;b&gt;x&lt;/b&gt;" in escaped.text
        assert "Signed in as" in escaped.text


def test_i18n_translation_keys_match() -> None:
    en_keys = set(TRANSLATIONS["en"].keys())
    fa_keys = set(TRANSLATIONS["fa"].keys())
    assert en_keys == fa_keys
    for key in en_keys:
        assert TRANSLATIONS["en"][key].strip(), f"Empty EN translation for {key}"
        assert TRANSLATIONS["fa"][key].strip(), f"Empty FA translation for {key}"
    for key, pair in UI_TEXT.items():
        assert len(pair) == 2
        assert pair[0].strip(), f"Empty EN UI copy for {key}"
        assert pair[1].strip(), f"Empty FA UI copy for {key}"
    en_all = get_translations("en")
    fa_all = get_translations("fa")
    for key in JS_KEYS:
        assert key in en_all and en_all[key].strip(), f"Missing EN JS key {key}"
        assert key in fa_all and fa_all[key].strip(), f"Missing FA JS key {key}"


def test_easytrader_session_logoff_drops_broker_session(tmp_path: Path) -> None:
    """Log off clears EasyTrader cookies, the live context, and the login flag."""
    client, settings = _make_client(tmp_path)
    with client:
        csrf = _extract_csrf(client.get("/login").text)
        logged_in = client.post(
            "/login",
            data={"username": "admin", "password": "TestPass1234!", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert logged_in.status_code == 303
        app_cookie = client.cookies.get("le_session")
        assert app_cookie

        dash = client.get("/")
        assert dash.status_code == 200
        assert 'data-theme="light"' in dash.text
        assert 'hx-post="/session/logout"' in dash.text
        assert "Log off EasyTrader" in dash.text
        assert "Log in to EasyTrader" in dash.text
        dash_csrf = _extract_csrf(dash.text)

        client.cookies.set("le_theme", "dark")
        dark = client.get("/")
        assert 'data-theme="dark"' in dark.text
        assert 'hx-post="/session/logout"' in dark.text
        client.cookies.set("le_theme", "light")

        created = client.post(
            "/orders",
            data={
                "csrf_token": dash_csrf,
                "order_id": "keep-me",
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
        assert created.status_code == 200

        uploaded = client.post(
            "/session/upload",
            data={"csrf_token": dash_csrf},
            files={
                "state_file": (
                    "storage_state.json",
                    b'{"cookies":[{"name":"sid","value":"live","domain":"d.easytrader.ir","path":"/"}],"origins":[]}',
                    "application/json",
                )
            },
            headers={"HX-Request": "true"},
        )
        assert uploaded.status_code == 200

        services = client.app.state.services
        admin = services.ledger.get_user_by_username("admin")
        assert admin is not None
        state_path = settings.user_storage_state_path(admin.id)
        assert state_path.exists()

        class _Closing:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        live = _Closing()
        services.browser._contexts[state_path.resolve()] = _ContextSlot(context=live)  # type: ignore[arg-type]
        services.scheduler._last_session_ok_mono[admin.id] = time.monotonic()
        services.scheduler._checked_keys.add((admin.id, "keep-me"))

        denied = client.post("/session/logout", headers={"HX-Request": "true"})
        assert denied.status_code == 403
        assert state_path.exists()
        assert not live.closed

        logged_off = client.post(
            "/session/logout",
            data={"csrf_token": dash_csrf},
            headers={"HX-Request": "true"},
        )
        assert logged_off.status_code == 200
        assert "Logged off EasyTrader" in logged_off.text
        assert "Logged out of EasyTrader" in logged_off.text
        assert ">MISSING<" in logged_off.text
        assert not state_path.exists()
        assert live.closed
        assert state_path.resolve() not in services.browser._contexts
        assert admin.id not in services.scheduler._last_session_ok_mono
        assert (admin.id, "keep-me") not in services.scheduler._checked_keys
        assert services.ledger.get_order(admin.id, "keep-me") is not None
        assert services.ledger.get_user_by_username("admin") is not None
        assert client.cookies.get("le_session") == app_cookie
        assert client.get("/").status_code == 200

        client.cookies.set("le_lang", "fa")
        fa_page = client.get("/")
        assert "خروج از ایزی‌تریدر" in fa_page.text
        assert "ورود به ایزی‌تریدر" in fa_page.text
        assert "از ایزی‌تریدر خارج شده‌اید" in fa_page.text
        assert "ناموجود" in fa_page.text
        client.cookies.set("le_lang", "en")

        again = client.post(
            "/session/upload",
            data={"csrf_token": dash_csrf},
            files={
                "state_file": (
                    "storage_state.json",
                    b'{"cookies":[{"name":"sid","value":"fresh","domain":"d.easytrader.ir","path":"/"}],"origins":[]}',
                    "application/json",
                )
            },
            headers={"HX-Request": "true"},
        )
        assert again.status_code == 200
        assert state_path.exists()
        saved = state_path.read_bytes()
        assert b'"value": "fresh"' in saved or b'"value":"fresh"' in saved


def test_language_switching_persists_across_login_and_partials(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        # Default is English LTR with compact language switch button on /login
        login_en = client.get("/login")
        assert login_en.status_code == 200
        assert '<html lang="en" dir="ltr"' in login_en.text
        assert 'action="/language"' in login_en.text
        assert 'name="lang" value="fa"' in login_en.text
        assert "lang-glyph" in login_en.text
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
        assert 'name="lang" value="en"' in login_fa.text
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
        assert "سفارش‌ها" in dash_fa.text
        assert "سفارش جدید" in dash_fa.text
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
        assert "ساعت سرور · تهران" in status_fa.text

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
        assert "Schedule an order" in dash_en.text
        assert "Orders" in dash_en.text


def test_multi_panel_dashboard_structure_and_role_gating(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path)
    with client:
        _login_client(client, "admin", "TestPass1234!")

        dash = client.get("/")
        assert dash.status_code == 200
        html = dash.text

        title_match = re.search(r"<title>(.*?)</title>", html, re.DOTALL)
        assert title_match is not None
        title = title_match.group(1)
        assert "Orders" in title and "Lithium" in title
        assert f'aria-label="Lithium {__version__}"' in html
        assert re.search(
            rf'class="topbar-end".*id="status-strip".*id="app-version">{re.escape(__version__)}</span>',
            html,
            re.S,
        )
        assert "<dialog" not in title

        assert 'role="tablist"' in html
        assert 'role="tab"' in html
        assert 'role="tabpanel"' in html
        for panel in ("orders", "new", "session", "diag", "activity", "account", "users"):
            assert f'id="nav-{panel}"' in html
            assert f'id="panel-{panel}"' in html
        assert 'id="order-form"' in html
        assert 'id="import-form"' in html
        assert 'id="pv-total"' in html
        assert 'id="main"' in html
        assert 'class="skip-link"' in html
        assert 'data-theme="light"' in html
        assert 'id="theme-toggle"' in html
        assert 'data-tip="Switch to dark theme"' in html

        # Theme cookie: dark sticks; system/junk fall back to light
        client.cookies.set("le_theme", "dark")
        dark = client.get("/")
        assert 'data-theme="dark"' in dark.text
        assert 'data-tip="Switch to light theme"' in dark.text
        client.cookies.set("le_theme", "system")
        system = client.get("/")
        assert 'data-theme="light"' in system.text
        client.cookies.set("le_theme", "neon")
        junk = client.get("/")
        assert 'data-theme="light"' in junk.text
        client.cookies.set("le_theme", "light")

        # Non-admin user does not get Users nav/panel/reset dialog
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
        assert 'id="nav-users"' not in alice_dash
        assert 'id="panel-users"' not in alice_dash
        assert 'id="reset-pw-dialog"' not in alice_dash
        assert 'role="tablist"' in alice_dash

        # Persian renders RTL with localized tooltips
        alice_csrf = _extract_csrf(alice_dash)
        to_fa = client.post(
            "/language",
            data={"lang": "fa", "csrf_token": alice_csrf},
            follow_redirects=False,
        )
        assert to_fa.status_code == 303
        alice_fa = client.get("/").text
        assert '<html lang="fa" dir="rtl"' in alice_fa
        assert 'data-tip="سفارش جدید"' in alice_fa


def test_admin_activity_export_all_users_denied_to_user(tmp_path: Path) -> None:
    client, _settings = _make_client(tmp_path)
    with client:
        csrf = _login_client(client, "admin", "TestPass1234!")
        created = client.post(
            "/admin/users",
            data={
                "csrf_token": csrf,
                "username": "alice",
                "password": "AlicePass123!",
                "role": "user",
            },
            headers={"HX-Request": "true"},
        )
        assert created.status_code == 200
        ledger = client.app.state.services.ledger
        admin = ledger.get_user_by_username("admin")
        alice = ledger.get_user_by_username("alice")
        assert admin is not None and alice is not None
        ledger.add_audit_log(
            "admin_event",
            user_id=admin.id,
            level="WARNING",
            order_key="adm-1",
            details={"src": "admin"},
        )
        ledger.add_audit_log(
            "alice_event",
            user_id=alice.id,
            order_key="alc-1",
            details={"src": "alice, ok"},
        )

        assert 'href="/activity/export"' in client.get("/").text
        exported = client.get("/activity/export")
        assert exported.status_code == 200
        assert exported.headers["content-type"].startswith("text/csv")
        text = exported.content.decode("utf-8-sig")
        assert "admin_event" in text and "alice_event" in text
        assert "adm-1" in text and "alc-1" in text
        assert "alice, ok" in text and "WARNING" in text

        client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        _login_client(client, "alice", "AlicePass123!")
        assert 'href="/activity/export"' not in client.get("/").text
        assert client.get("/activity/export").status_code == 403
        own_logs = client.get("/partials/logs").text
        assert "alice_event" in own_logs
        assert "admin_event" not in own_logs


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
            assert 'id="panel-users"' not in alice_dash
            assert 'id="nav-users"' not in alice_dash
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
            assert "flag-retry" in ok1.text
            assert "×5" in ok1.text

            # Second live order on same symbol within 350ms shows pacing warning toast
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
            assert "toast--warning" in ok2.text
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
            assert UI_TEXT["open_click_in_page"][0] in probe_resp.text
    finally:
        server.shutdown()
        server.server_close()


def test_admin_open_click_mode_persists_for_the_scheduler(tmp_path: Path) -> None:
    def make_settings() -> Settings:
        return Settings(
            data_dir=tmp_path / "data",
            artifacts_dir=tmp_path / "artifacts",
            selectors_file=Path(__file__).resolve().parent.parent / "selectors.yaml",
            dashboard_username="admin",
            dashboard_password_hash=hash_password("TestPass1234!"),
            session_secret_key="test-session-secret-key-at-least-32-chars",
            session_cookie_secure=False,
            force_dry_run=True,
            open_click_mode="single",
            broker_clock_sync_enabled=True,
            compensate_broker_clock_offset=False,
        )

    settings = make_settings()
    client = TestClient(create_app(settings, start_scheduler=False))
    with client:
        csrf = _login_client(client, "admin", "TestPass1234!")
        page = client.get("/")
        assert 'action="/diagnostics/open-click-mode"' in page.text
        assert 'value="single" checked' in page.text
        assert 'value="in_page"' in page.text
        assert 'value="pair"' not in page.text
        assert UI_TEXT["safety_open_click_hint"][0] in page.text
        assert 'data-theme="light"' in page.text

        def post_mode(mode: str):
            return client.post(
                "/diagnostics/open-click-mode",
                data={"csrf_token": csrf, "open_click_mode": mode},
                headers={"HX-Request": "true"},
            )

        rejected_pair = post_mode("pair")
        assert rejected_pair.status_code == 422
        assert TRANSLATIONS["en"]["flash_open_click_invalid"] in rejected_pair.text
        assert settings.open_click_mode == "single"

        saved = post_mode("in_page")
        assert saved.status_code == 200
        assert 'value="in_page" checked' in saved.text
        saved_msg = TRANSLATIONS["en"]["flash_open_click_saved"].format(
            mode=UI_TEXT["open_click_in_page"][0]
        )
        assert saved_msg in saved.text
        services = client.app.state.services
        assert services.scheduler.settings is settings
        assert services.scheduler.settings.open_click_mode == "in_page"
        assert services.ledger.get_state("open_click_mode") == "in_page"
        plan = services.scheduler._plan_open_clicks(now_tehran())
        assert plan.mode == "in_page"

        rejected = post_mode("triple")
        assert rejected.status_code == 422
        assert TRANSLATIONS["en"]["flash_open_click_invalid"] in rejected.text
        assert settings.open_click_mode == "in_page"

        client.cookies.set("le_lang", "fa")
        client.cookies.set("le_theme", "dark")
        fa_dark = client.get("/")
        assert 'lang="fa"' in fa_dark.text
        assert 'dir="rtl"' in fa_dark.text
        assert 'data-theme="dark"' in fa_dark.text
        assert UI_TEXT["safety_open_click"][1] in fa_dark.text
        assert UI_TEXT["open_click_in_page"][1] in fa_dark.text
        assert UI_TEXT["safety_open_click_hint"][1] in fa_dark.text
        assert 'value="in_page" checked' in fa_dark.text

        client.cookies.set("le_lang", "en")
        client.cookies.set("le_theme", "light")
        created = client.post(
            "/admin/users",
            data={
                "csrf_token": csrf,
                "username": "alice",
                "password": "AlicePass123!",
                "role": "user",
            },
            headers={"HX-Request": "true"},
        )
        assert created.status_code == 200
        client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        alice_csrf = _login_client(client, "alice", "AlicePass123!")
        user_page = client.get("/")
        assert 'action="/diagnostics/open-click-mode"' not in user_page.text
        assert UI_TEXT["open_click_in_page"][0] in user_page.text
        denied = client.post(
            "/diagnostics/open-click-mode",
            data={"csrf_token": alice_csrf, "open_click_mode": "single"},
            headers={"HX-Request": "true"},
        )
        assert denied.status_code == 403
        assert settings.open_click_mode == "in_page"

    restarted = make_settings()
    restarted_app = create_app(restarted, start_scheduler=False)
    assert restarted.open_click_mode == "in_page"
    assert restarted_app.state.services.scheduler.settings.open_click_mode == "in_page"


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
        row_key_re = re.compile(r'<tr data-row-key="([^"]+)"')
        assert last_resp is not None
        assert row_key_re.findall(last_resp.text) == expected_display_order

        partial_orders = client.get("/partials/orders")
        assert partial_orders.status_code == 200
        assert row_key_re.findall(partial_orders.text) == expected_display_order

        dash = client.get("/")
        assert dash.status_code == 200
        orders_section = dash.text.split('class="table orders"', 1)[1].split("</table>", 1)[0]
        assert row_key_re.findall(orders_section) == expected_display_order

        # Next order status chip must still pick the earliest enabled pending order
        status_resp = client.get("/partials/status")
        assert status_resp.status_code == 200
        next_match = re.search(
            r'data-tip="Next order:\s*([^\s·"]+)',
            status_resp.text,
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

        # Input does not have 'required' and validates pattern when provided
        input_match = re.search(r'<input\b[^>]*id="f-order-id"[^>]*>', dash_html, re.DOTALL)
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

        row_key_re = re.compile(r'<tr data-row-key="([^"]+)"')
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
        assert 'id="orders-region"' in dash_html
        assert 'id="logs-region"' in dash_html
        assert 'id="users-region"' in dash_html
        assert 'data-row-key="ord-markup-0"' in dash_html
        assert 'data-row-key="ord-markup-1"' in dash_html

        logs_html = client.get("/partials/logs").text
        assert 'data-row-key="' in logs_html

        users_html = client.get("/partials/users").text
        assert 'data-row-key="1"' in users_html


@pytest.mark.asyncio
async def test_orders_table_preserves_scroll_and_fits_both_themes_and_languages(
    tmp_path: Path,
) -> None:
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

    # Seed enough orders and audit logs to overflow both .scroll-x containers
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
            await page.fill('input[name="username"]', "admin")
            await page.fill('input[name="password"]', "TestPass1234!")
            await page.click('form[action="/login"] button[type="submit"]')
            await page.wait_for_url(f"http://127.0.0.1:{port}/")
            await page.wait_for_selector("#orders-region .scroll-x")

            # Icon tooltip check on theme toggle
            theme_toggle = page.locator("#theme-toggle")
            assert await theme_toggle.get_attribute("data-tip") == "Switch to dark theme"
            await theme_toggle.hover()
            await page.wait_for_function(
                "() => document.getElementById('tip')?.textContent === 'Switch to dark theme'"
            )
            await page.mouse.move(700, 400)

            # Search & segmented filter persist across partial refresh
            search = page.locator("#order-search")
            await search.fill("scroll-ord")
            await page.click('#order-filter [data-filter="active"]')
            async with page.expect_response(
                lambda r: r.url.endswith("/partials/orders") and r.status == 200,
                timeout=12000,
            ):
                await page.click('[data-refresh="#orders-region"]')
            await page.wait_for_timeout(100)
            assert await search.input_value() == "scroll-ord"
            assert (
                await page.get_attribute('#order-filter [data-filter="active"]', "aria-checked")
                == "true"
            )
            await search.fill("")
            await page.click('#order-filter [data-filter="all"]')

            # Scroll down inside #orders-region .scroll-x and verify preservation across mutations
            wrapper = page.locator("#orders-region .scroll-x")
            await wrapper.evaluate("el => { el.scrollTop = 450; }")
            await page.wait_for_timeout(100)

            baseline = await page.evaluate(
                """() => {
                  const w = document.querySelector('#orders-region .scroll-x');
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
                  return {
                    scrollTop: w.scrollTop,
                    scrollHeight: w.scrollHeight,
                    clientHeight: w.clientHeight,
                    anchorKey: anchorRow.getAttribute('data-row-key'),
                    anchorOffset: anchorRow.getBoundingClientRect().top - wr.top,
                  };
                }"""
            )
            assert baseline["scrollHeight"] > baseline["clientHeight"]
            assert baseline["scrollTop"] > 300

            # Insert a row above & delete a row below, then refresh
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
            services.ledger.delete_order(admin.id, "scroll-ord-00")

            async with page.expect_response(
                lambda r: r.url.endswith("/partials/orders") and r.status == 200,
                timeout=10000,
            ):
                await page.click('[data-refresh="#orders-region"]')
            await page.wait_for_timeout(100)

            after_mutation = await page.evaluate(
                """(key) => {
                  const w = document.querySelector('#orders-region .scroll-x');
                  const anchorRow = w.querySelector(`tr[data-row-key="${key}"]`);
                  return {
                    scrollTop: w.scrollTop,
                    hasNewTop: Boolean(w.querySelector('tr[data-row-key="scroll-ord-newest"]')),
                    hasDeleted: Boolean(w.querySelector('tr[data-row-key="scroll-ord-00"]')),
                    anchorOffset:
                      anchorRow.getBoundingClientRect().top - w.getBoundingClientRect().top,
                  };
                }""",
                baseline["anchorKey"],
            )
            assert after_mutation["hasNewTop"] is True
            assert after_mutation["hasDeleted"] is False
            assert after_mutation["scrollTop"] >= baseline["scrollTop"]
            assert abs(after_mutation["anchorOffset"] - baseline["anchorOffset"]) <= 2.0

            # Inline toggle-enabled action preserves scroll position
            btn_sel = (
                'tr[data-row-key="scroll-ord-12"] '
                'button[hx-post="/orders/scroll-ord-12/toggle-enabled"]'
            )
            toggle_btn = page.locator(btn_sel)
            await toggle_btn.scroll_into_view_if_needed()
            pre_click_top = await wrapper.evaluate("el => el.scrollTop")
            async with page.expect_response(
                lambda r: r.url.endswith("/orders/scroll-ord-12/toggle-enabled")
                and r.status == 200
            ):
                await toggle_btn.click()
            await page.wait_for_timeout(100)
            post_click_top = await wrapper.evaluate("el => el.scrollTop")
            assert abs(post_click_top - pre_click_top) <= 2.0
            assert "Paused" in (await toggle_btn.get_attribute("data-tip") or "")

            # Verify logs-region scroll preservation on refresh
            await page.click("#nav-activity")
            await page.wait_for_selector("#panel-activity:not([hidden])")
            logs_wrapper = page.locator("#logs-region")
            await logs_wrapper.evaluate("el => { el.scrollTop = 250; }")
            await page.wait_for_timeout(100)
            logs_top = await logs_wrapper.evaluate("el => el.scrollTop")
            assert logs_top > 150
            async with page.expect_response(
                lambda r: r.url.endswith("/partials/logs") and r.status == 200
            ):
                await page.click('[data-refresh="#logs-region"]')
            await page.wait_for_timeout(100)
            assert abs((await logs_wrapper.evaluate("el => el.scrollTop")) - logs_top) <= 2.0

            # Responsive + bilingual + dual-theme zero horizontal overflow check
            for lang in ("en", "fa"):
                await context.add_cookies(
                    [{"name": "le_lang", "value": lang, "url": f"http://127.0.0.1:{port}"}]
                )
                await page.reload(wait_until="networkidle")
                assert await page.get_attribute("html", "dir") == (
                    "rtl" if lang == "fa" else "ltr"
                )
                for theme in ("light", "dark"):
                    if await page.get_attribute("html", "data-theme") != theme:
                        await page.click("#theme-toggle")
                    assert await page.get_attribute("html", "data-theme") == theme
                    for width in (1440, 768, 375):
                        await page.set_viewport_size({"width": width, "height": 900})
                        for panel in (
                            "orders",
                            "new",
                            "session",
                            "diag",
                            "activity",
                            "account",
                            "users",
                        ):
                            await page.click(f"#nav-{panel}")
                            await page.wait_for_selector(f"#panel-{panel}:not([hidden])")
                            dimensions = await page.evaluate(
                                "({page: document.documentElement.scrollWidth, "
                                "viewport: window.innerWidth})"
                            )
                            assert dimensions["page"] <= dimensions["viewport"], (
                                lang,
                                theme,
                                width,
                                panel,
                                dimensions,
                            )

            assert console_errors == []
            await browser.close()
    finally:
        server.should_exit = True
        await server_task


def test_activity_export_csv_includes_broker_probes_edge_averages_and_telemetry(
    tmp_path: Path,
) -> None:
    import csv
    import http.server
    import io
    import json
    import threading

    class _ClockHandler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Date", "Tue, 15 Dec 2026 05:15:00 GMT")
            self.end_headers()

        def do_GET(self) -> None:
            self.do_HEAD()

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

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
        )
        app = create_app(settings, start_scheduler=False)
        client = TestClient(app)
        with client:
            csrf = _login_client(client, "admin", "TestPass1234!")
            probe = client.post(
                "/diagnostics/broker-clock",
                data={"csrf_token": csrf},
                headers={"HX-Request": "true"},
            )
            assert probe.status_code == 200
            ledger = app.state.services.ledger
            admin = ledger.get_user_by_username("admin")
            assert admin is not None
            ledger.add_audit_log(
                "open_edge_average_ready",
                user_id=None,
                level="INFO",
                details={"probes_kept": 4, "probes_dropped": 1, "offset_ms": 12.5},
            )
            ledger.add_audit_log(
                "order_execution_summary",
                user_id=admin.id,
                order_key="ord-csv-1",
                details={
                    "symbol": "فولاد",
                    "http_responses": [{"method": "POST", "path": "/submit", "status": 200}],
                },
            )
            ledger.add_audit_log(
                "order_attempt_timing",
                user_id=admin.id,
                order_key="ord-csv-1",
                details={
                    "attempt": 1,
                    "click_calls": [{"button_disabled_after": True}],
                    "observed_signals": [{"status": "SUBMITTED", "after_click_ms": 4.2}],
                },
            )
            exported = client.get("/activity/export")
            assert exported.status_code == 200
            rows = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
            by_event = {row["event"]: row for row in rows}
            assert "broker_clock_probed" in by_event
            assert "open_edge_average_ready" in by_event
            assert "order_execution_summary" in by_event
            assert "order_attempt_timing" in by_event

            probed = json.loads(by_event["broker_clock_probed"]["details_json"])
            assert "source" in probed and "checked_at" in probed
            edge = json.loads(by_event["open_edge_average_ready"]["details_json"])
            assert edge["probes_kept"] == 4
            assert edge["probes_dropped"] == 1
            summary = json.loads(by_event["order_execution_summary"]["details_json"])
            assert summary["symbol"] == "فولاد"
            assert summary["http_responses"] == [
                {"method": "POST", "path": "/submit", "status": 200}
            ]
            timing = json.loads(by_event["order_attempt_timing"]["details_json"])
            assert timing["click_calls"][0]["button_disabled_after"] is True
            assert timing["observed_signals"][0]["after_click_ms"] == 4.2
    finally:
        server.shutdown()
        server.server_close()


def test_admin_execution_settings_ui_persistence_and_access_control(tmp_path: Path) -> None:
    admin_client, _settings = _make_client(tmp_path)
    with admin_client:
        admin_csrf = _login_client(admin_client, "admin", "TestPass1234!")
        dash = admin_client.get("/")
        assert dash.status_code == 200
        assert 'id="clock-comp-form"' in dash.text
        assert 'id="click-lead-form"' in dash.text
        assert 'id="click-lead-margin-form"' in dash.text
        assert 'id="click-lead-estimator-form"' in dash.text
        assert 'id="click-lead-one-way-form"' in dash.text
        assert 'action="/diagnostics/execution-settings"' in dash.text
        assert UI_TEXT["safety_clock_comp"][0] in dash.text
        assert UI_TEXT["safety_click_lead"][0] in dash.text
        assert UI_TEXT["safety_click_lead_margin"][0] in dash.text
        assert UI_TEXT["safety_click_lead_estimator"][0] in dash.text
        assert UI_TEXT["safety_click_lead_one_way"][0] in dash.text

        bad = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_mode": "pair"},
            headers={"HX-Request": "true"},
        )
        assert bad.status_code == 422
        assert TRANSLATIONS["en"]["flash_exec_mode_invalid"] in bad.text

        # Toggle to single without compensation
        single_resp = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_mode": "single"},
            headers={"HX-Request": "true"},
        )
        assert single_resp.status_code == 200
        assert TRANSLATIONS["en"]["flash_exec_settings_saved"] in single_resp.text
        assert UI_TEXT["open_click_single"][0] in single_resp.text
        ledger = admin_client.app.state.services.ledger
        assert ledger.get_state("open_click_mode") == "single"
        assert ledger.get_state("compensate_broker_clock_offset") == "false"

        # Toggling compensation alone preserves current open_click_mode ("single")
        comp_only = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "compensate_broker_clock_offset": "true"},
            headers={"HX-Request": "true"},
        )
        assert comp_only.status_code == 200
        assert admin_client.app.state.services.settings.open_click_mode == "single"
        assert admin_client.app.state.services.settings.compensate_broker_clock_offset is True
        assert ledger.get_state("open_click_mode") == "single"
        assert ledger.get_state("compensate_broker_clock_offset") == "true"

        # Toggling open_click_mode alone preserves compensate_broker_clock_offset=True
        mode_only = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_mode": "in_page"},
            headers={"HX-Request": "true"},
        )
        assert mode_only.status_code == 200
        assert admin_client.app.state.services.settings.open_click_mode == "in_page"
        assert admin_client.app.state.services.settings.compensate_broker_clock_offset is True
        assert ledger.get_state("open_click_mode") == "in_page"
        assert ledger.get_state("compensate_broker_clock_offset") == "true"

        # Toggling open_click_lead_enabled alone preserves mode and clock compensation
        lead_only = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_lead_enabled": "true"},
            headers={"HX-Request": "true"},
        )
        assert lead_only.status_code == 200
        assert admin_client.app.state.services.settings.open_click_mode == "in_page"
        assert admin_client.app.state.services.settings.compensate_broker_clock_offset is True
        assert admin_client.app.state.services.settings.open_click_lead_enabled is True
        assert ledger.get_state("open_click_lead_enabled") == "true"

        # Switching to in_page_fetch preserves open_click_lead_enabled=True and renders option
        fetch_mode = admin_client.post(
            "/diagnostics/open-click-mode",
            data={"csrf_token": admin_csrf, "open_click_mode": "in_page_fetch"},
            headers={"HX-Request": "true"},
        )
        assert fetch_mode.status_code == 200
        assert UI_TEXT["open_click_in_page_fetch"][0] in fetch_mode.text
        assert admin_client.app.state.services.settings.open_click_mode == "in_page_fetch"
        assert admin_client.app.state.services.settings.open_click_lead_enabled is True
        assert ledger.get_state("open_click_mode") == "in_page_fetch"
        assert ledger.get_state("open_click_lead_enabled") == "true"

        fetch_exec = admin_client.post(
            "/diagnostics/execution-settings",
            data={
                "csrf_token": admin_csrf,
                "open_click_mode": "in_page_fetch",
                "open_click_lead_enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert fetch_exec.status_code == 200
        assert admin_client.app.state.services.settings.open_click_mode == "in_page_fetch"
        assert admin_client.app.state.services.settings.open_click_lead_enabled is True

        # Explicit update of all fields (including margin, estimator, one-way)
        saved = admin_client.post(
            "/diagnostics/execution-settings",
            data={
                "csrf_token": admin_csrf,
                "open_click_mode": "in_page",
                "compensate_broker_clock_offset": "true",
                "open_click_lead_enabled": "true",
                "open_click_lead_safety_margin_ms": "25",
                "open_click_lead_estimator": "median",
                "open_click_lead_include_one_way": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert saved.status_code == 200
        assert UI_TEXT["open_click_in_page"][0] in saved.text
        assert admin_client.app.state.services.settings.open_click_mode == "in_page"
        assert admin_client.app.state.services.settings.compensate_broker_clock_offset is True
        assert admin_client.app.state.services.settings.open_click_lead_enabled is True
        assert admin_client.app.state.services.settings.open_click_lead_safety_margin_ms == 25
        assert admin_client.app.state.services.settings.open_click_lead_estimator == "median"
        assert admin_client.app.state.services.settings.open_click_lead_include_one_way is True
        assert ledger.get_state("open_click_lead_safety_margin_ms") == "25"
        assert ledger.get_state("open_click_lead_estimator") == "median"
        assert ledger.get_state("open_click_lead_include_one_way") == "true"

        # Updating margin alone preserves sibling toggles including estimator & one-way
        margin_only = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_lead_safety_margin_ms": "200"},
            headers={"HX-Request": "true"},
        )
        assert margin_only.status_code == 200
        assert admin_client.app.state.services.settings.open_click_lead_safety_margin_ms == 200
        assert admin_client.app.state.services.settings.open_click_lead_enabled is True
        assert admin_client.app.state.services.settings.compensate_broker_clock_offset is True
        assert admin_client.app.state.services.settings.open_click_lead_estimator == "median"
        assert admin_client.app.state.services.settings.open_click_lead_include_one_way is True

        # Reject invalid estimator with 422 without overwriting stored value
        bad_est = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_lead_estimator": "mean"},
            headers={"HX-Request": "true"},
        )
        assert bad_est.status_code == 422
        assert TRANSLATIONS["en"]["flash_exec_estimator_invalid"] in bad_est.text
        assert admin_client.app.state.services.settings.open_click_lead_estimator == "median"

        # Updating one-way alone preserves sibling settings
        one_way_off = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_lead_include_one_way": "false"},
            headers={"HX-Request": "true"},
        )
        assert one_way_off.status_code == 200
        assert admin_client.app.state.services.settings.open_click_lead_include_one_way is False
        assert admin_client.app.state.services.settings.open_click_lead_estimator == "median"

        # Reject invalid margins with 422 without overwriting stored value
        for bad_margin in ("-1", "201", "abc"):
            bad_m = admin_client.post(
                "/diagnostics/execution-settings",
                data={"csrf_token": admin_csrf, "open_click_lead_safety_margin_ms": bad_margin},
                headers={"HX-Request": "true"},
            )
            assert bad_m.status_code == 422
            assert TRANSLATIONS["en"]["flash_exec_margin_invalid"] in bad_m.text
        assert admin_client.app.state.services.settings.open_click_lead_safety_margin_ms == 200

        # Switching to single turns open_click_lead_enabled off and disables its fieldsets
        switch_single = admin_client.post(
            "/diagnostics/open-click-mode",
            data={"csrf_token": admin_csrf, "open_click_mode": "single"},
            headers={"HX-Request": "true"},
        )
        assert switch_single.status_code == 200
        assert admin_client.app.state.services.settings.open_click_mode == "single"
        assert admin_client.app.state.services.settings.open_click_lead_enabled is False
        assert ledger.get_state("open_click_lead_enabled") == "false"
        assert 'aria-labelledby="click-lead-label" disabled' in switch_single.text
        assert 'aria-labelledby="click-lead-estimator-label" disabled' in switch_single.text
        assert 'aria-labelledby="click-lead-one-way-label" disabled' in switch_single.text
        assert UI_TEXT["diag_click_lead_requires_in_page"][0] in switch_single.text

        # Enabling open_click_lead_enabled while in single mode fails with 422
        rejected_lead = admin_client.post(
            "/diagnostics/execution-settings",
            data={"csrf_token": admin_csrf, "open_click_lead_enabled": "true"},
            headers={"HX-Request": "true"},
        )
        assert rejected_lead.status_code == 422
        assert TRANSLATIONS["en"]["flash_click_lead_requires_in_page"] in rejected_lead.text
        assert admin_client.app.state.services.settings.open_click_lead_enabled is False

        # Re-enable in_page + click lead and switch to direct_http to verify preservation
        direct_prep = admin_client.post(
            "/diagnostics/execution-settings",
            data={
                "csrf_token": admin_csrf,
                "open_click_mode": "in_page_fetch",
                "open_click_lead_enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert direct_prep.status_code == 200
        direct_mode = admin_client.post(
            "/diagnostics/open-click-mode",
            data={"csrf_token": admin_csrf, "open_click_mode": "direct_http"},
            headers={"HX-Request": "true"},
        )
        assert direct_mode.status_code == 200
        assert UI_TEXT["open_click_direct_http"][0] in direct_mode.text
        assert admin_client.app.state.services.settings.open_click_mode == "direct_http"
        assert admin_client.app.state.services.settings.open_click_lead_enabled is True
        assert ledger.get_state("open_click_mode") == "direct_http"
        assert ledger.get_state("open_click_lead_enabled") == "true"

        # Save negative, zero, and positive open_target_bias_ms; reject invalid values with 422
        for bias_str, expected_bias in (("-15", -15), ("0", 0), ("25", 25), ("-1", -1)):
            bias_resp = admin_client.post(
                "/diagnostics/execution-settings",
                data={"csrf_token": admin_csrf, "open_target_bias_ms": bias_str},
                headers={"HX-Request": "true"},
            )
            assert bias_resp.status_code == 200
            assert admin_client.app.state.services.settings.open_target_bias_ms == expected_bias
            assert ledger.get_state("open_target_bias_ms") == str(expected_bias)
        for bad_bias in ("-201", "201", "abc", "12.5"):
            bad_b = admin_client.post(
                "/diagnostics/execution-settings",
                data={"csrf_token": admin_csrf, "open_target_bias_ms": bad_bias},
                headers={"HX-Request": "true"},
            )
            assert bad_b.status_code == 422
            assert TRANSLATIONS["en"]["flash_exec_bias_invalid"] in bad_b.text
        assert admin_client.app.state.services.settings.open_target_bias_ms == -1

        # Re-enable in_page + click lead and set margin/estimator/one-way/bias for restart check
        re_enabled = admin_client.post(
            "/diagnostics/execution-settings",
            data={
                "csrf_token": admin_csrf,
                "open_click_mode": "in_page",
                "open_click_lead_enabled": "true",
                "open_click_lead_safety_margin_ms": "30",
                "open_click_lead_estimator": "median",
                "open_click_lead_include_one_way": "true",
                "open_target_bias_ms": "-15",
            },
            headers={"HX-Request": "true"},
        )
        assert re_enabled.status_code == 200

        audit_logs = ledger.list_audit_logs()
        updated_log = next(a for a in audit_logs if a.event == "execution_settings_updated")
        assert '"open_click_mode": "in_page"' in updated_log.details_json
        assert '"compensate_broker_clock_offset": true' in updated_log.details_json
        assert '"open_click_lead_enabled": true' in updated_log.details_json
        assert '"open_click_lead_safety_margin_ms": 30' in updated_log.details_json
        assert '"open_click_lead_estimator": "median"' in updated_log.details_json
        assert '"open_click_lead_include_one_way": true' in updated_log.details_json
        assert '"open_target_bias_ms": -15' in updated_log.details_json

        # Non-admin user cannot view the forms or call the endpoint
        admin_client.post(
            "/admin/users",
            data={
                "csrf_token": admin_csrf,
                "username": "alice",
                "password": "AlicePass123!",
                "role": "user",
            },
            headers={"HX-Request": "true"},
        )
        alice_client = TestClient(admin_client.app)
        with alice_client:
            alice_csrf = _login_client(alice_client, "alice", "AlicePass123!")
            alice_dash = alice_client.get("/")
            assert alice_dash.status_code == 200
            assert 'id="clock-comp-form"' not in alice_dash.text
            assert 'id="open-target-bias-form"' not in alice_dash.text
            assert "-15 ms" in alice_dash.text
            assert 'id="click-lead-form"' not in alice_dash.text
            assert 'id="click-lead-margin-form"' not in alice_dash.text
            assert 'id="click-lead-estimator-form"' not in alice_dash.text
            assert 'id="click-lead-one-way-form"' not in alice_dash.text
            assert 'action="/diagnostics/execution-settings"' not in alice_dash.text
            denied = alice_client.post(
                "/diagnostics/execution-settings",
                data={"csrf_token": alice_csrf, "open_click_mode": "single"},
            )
            assert denied.status_code == 403

    # Simulated restart with default env settings still applies persisted SQLite overrides
    restarted_client, _ = _make_client(tmp_path)
    with restarted_client:
        assert restarted_client.app.state.services.settings.open_click_mode == "in_page"
        assert restarted_client.app.state.services.settings.compensate_broker_clock_offset is True
        assert restarted_client.app.state.services.settings.open_click_lead_enabled is True
        assert restarted_client.app.state.services.settings.open_click_lead_safety_margin_ms == 30
        assert restarted_client.app.state.services.settings.open_click_lead_estimator == "median"
        assert restarted_client.app.state.services.settings.open_click_lead_include_one_way is True
        assert restarted_client.app.state.services.settings.open_target_bias_ms == -15

        restart_csrf = _login_client(restarted_client, "admin", "TestPass1234!")
        saved_fetch = restarted_client.post(
            "/diagnostics/execution-settings",
            data={
                "csrf_token": restart_csrf,
                "open_click_mode": "direct_http",
                "open_click_lead_enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert saved_fetch.status_code == 200

    restarted_fetch_client, _ = _make_client(tmp_path)
    with restarted_fetch_client:
        assert restarted_fetch_client.app.state.services.settings.open_click_mode == "direct_http"
        assert restarted_fetch_client.app.state.services.settings.open_click_lead_enabled is True
        assert restarted_fetch_client.app.state.services.settings.open_target_bias_ms == -15
        assert (
            restarted_fetch_client.app.state.services.settings.open_click_lead_estimator == "median"
        )
        assert (
            restarted_fetch_client.app.state.services.settings.open_click_lead_include_one_way
            is True
        )


def test_admin_activity_all_users_visibility_filters_and_filtered_export(tmp_path: Path) -> None:
    import csv
    import io
    import json
    import sqlite3

    client, settings = _make_client(tmp_path)
    with client:
        csrf = _login_client(client, "admin", "TestPass1234!")
        for uname, pw in (("alice", "AlicePass123!"), ("bob", "BobPass1234!")):
            resp = client.post(
                "/admin/users",
                data={
                    "csrf_token": csrf,
                    "username": uname,
                    "password": pw,
                    "role": "user",
                },
                headers={"HX-Request": "true"},
            )
            assert resp.status_code == 200

        ledger = client.app.state.services.ledger
        admin = ledger.get_user_by_username("admin")
        alice = ledger.get_user_by_username("alice")
        bob = ledger.get_user_by_username("bob")
        assert admin is not None and alice is not None and bob is not None

        # Seed >200 older Alice rows so table truncation and uncapped export can both be verified
        for idx in range(205):
            ledger.add_audit_log(
                "alice_bulk_event",
                user_id=alice.id,
                level="INFO",
                order_key=f"bulk-{idx}",
                details={"tag": "bulk"},
            )
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute(
                "UPDATE audit_logs SET created_at = '2026-12-01T08:00:00+03:30' "
                "WHERE event = 'alice_bulk_event'"
            )
            conn.commit()

        ledger.add_audit_log(
            "admin_only_event",
            user_id=admin.id,
            level="INFO",
            order_key="adm-100",
            details={"symbol": "شستا"},
        )
        ledger.add_audit_log(
            "alice_warn_event",
            user_id=alice.id,
            level="WARNING",
            order_key="alc-200",
            details={"symbol": "فولاد", "note": "alice warn"},
        )
        ledger.add_audit_log(
            "alice_err_event",
            user_id=alice.id,
            level="ERROR",
            order_key="alc-201",
            details={"symbol": "خودرو"},
        )
        ledger.add_audit_log(
            "bob_info_event",
            user_id=bob.id,
            level="INFO",
            order_key="bob-300",
            details={"symbol": "فولاد"},
        )
        ledger.add_audit_log(
            "system_clock_event",
            user_id=None,
            level="INFO",
            details={"source": "oms-server-time"},
        )
        with sqlite3.connect(settings.db_path) as conn:
            for evt, ts in (
                ("admin_only_event", "2026-12-10T08:45:00+03:30"),
                ("alice_warn_event", "2026-12-11T08:45:00+03:30"),
                ("alice_err_event", "2026-12-12T08:45:00+03:30"),
                ("bob_info_event", "2026-12-13T08:45:00+03:30"),
                ("system_clock_event", "2026-12-14T08:45:00+03:30"),
            ):
                conn.execute("UPDATE audit_logs SET created_at = ? WHERE event = ?", (ts, evt))
            conn.commit()

        # Admin sees all users + System in dashboard and /partials/logs
        dash_html = client.get("/").text
        for needle in (
            'id="activity-user"',
            'id="activity-event"',
            'id="activity-from"',
            'id="activity-to"',
            'id="activity-search"',
            'id="activity-level"',
            'id="activity-clear"',
            'id="activity-export"',
            'href="/activity/export"',
            f'<th scope="col">{UI_TEXT["log_user"][0]}</th>',
            "admin_only_event",
            "alice_warn_event",
            "alice_err_event",
            "bob_info_event",
            "system_clock_event",
            f">{UI_TEXT['log_system'][0]}</span>",
        ):
            assert needle in dash_html

        def _tbody(html: str) -> str:
            m = re.search(r"<tbody>(.*?)</tbody>", html, re.S)
            assert m is not None, f"Expected <tbody> in HTML:\n{html[:500]}"
            return m.group(1)

        unfiltered_partial = client.get("/partials/logs").text
        assert 'data-shown="200"' in unfiltered_partial
        unfiltered_body = _tbody(unfiltered_partial)
        assert "admin_only_event" in unfiltered_body
        assert "alice_warn_event" in unfiltered_body
        assert "bob_info_event" in unfiltered_body
        assert "system_clock_event" in unfiltered_body

        # Admin user, system, level, event, search, date, and combined filters
        only_alice = _tbody(client.get("/partials/logs", params={"user": str(alice.id)}).text)
        assert "alice_warn_event" in only_alice and "alice_err_event" in only_alice
        assert "admin_only_event" not in only_alice
        assert "bob_info_event" not in only_alice
        assert "system_clock_event" not in only_alice

        only_system = _tbody(client.get("/partials/logs", params={"user": "system"}).text)
        assert "system_clock_event" in only_system
        assert "alice_warn_event" not in only_system
        assert "bob_info_event" not in only_system

        warn_logs = _tbody(client.get("/partials/logs", params={"level": "WARNING"}).text)
        assert "alice_warn_event" in warn_logs
        assert "alice_err_event" not in warn_logs
        assert "bob_info_event" not in warn_logs

        err_logs = _tbody(client.get("/partials/logs", params={"level": "ERROR"}).text)
        assert "alice_err_event" in err_logs
        assert "alice_warn_event" not in err_logs

        event_logs = _tbody(client.get("/partials/logs", params={"event": "bob_info_event"}).text)
        assert "bob_info_event" in event_logs
        assert "alice_warn_event" not in event_logs

        user_search = _tbody(client.get("/partials/logs", params={"q": "bob"}).text)
        assert "bob_info_event" in user_search
        assert "alice_warn_event" not in user_search

        symbol_search = _tbody(client.get("/partials/logs", params={"q": "فولاد"}).text)
        assert "alice_warn_event" in symbol_search and "bob_info_event" in symbol_search
        assert "admin_only_event" not in symbol_search

        dated = _tbody(
            client.get(
                "/partials/logs", params={"date_from": "2026-12-11", "date_to": "2026-12-13"}
            ).text
        )
        assert "alice_warn_event" in dated
        assert "alice_err_event" in dated
        assert "bob_info_event" in dated
        assert "admin_only_event" not in dated
        assert "system_clock_event" not in dated
        assert "alice_bulk_event" not in dated

        combined = _tbody(
            client.get(
                "/partials/logs",
                params={
                    "user": str(alice.id),
                    "level": "WARNING",
                    "q": "فولاد",
                    "date_from": "2026-12-11",
                    "date_to": "2026-12-11",
                },
            ).text
        )
        assert "alice_warn_event" in combined
        assert "alice_err_event" not in combined

        empty_filtered = client.get(
            "/partials/logs", params={"q": "definitely-no-such-event"}
        ).text
        assert UI_TEXT["empty_logs_filtered"][0] in empty_filtered

        # Admin CSV export: unfiltered exports all rows; filtered export ignores table 200 cap
        all_csv = client.get("/activity/export")
        assert all_csv.status_code == 200
        all_rows = list(csv.DictReader(io.StringIO(all_csv.content.decode("utf-8-sig"))))
        assert len(all_rows) >= 210
        assert {"admin_only_event", "alice_warn_event", "bob_info_event", "system_clock_event"} <= {
            r["event"] for r in all_rows
        }

        alice_csv = client.get("/activity/export", params={"user": str(alice.id)})
        assert alice_csv.status_code == 200
        alice_rows = list(csv.DictReader(io.StringIO(alice_csv.content.decode("utf-8-sig"))))
        assert len(alice_rows) == 207
        assert {r["username"] for r in alice_rows} == {"alice"}

        narrow_csv = client.get(
            "/activity/export",
            params={"user": str(alice.id), "level": "WARNING", "q": "فولاد"},
        )
        assert narrow_csv.status_code == 200
        narrow_rows = list(csv.DictReader(io.StringIO(narrow_csv.content.decode("utf-8-sig"))))
        assert len(narrow_rows) == 1
        assert narrow_rows[0]["event"] == "alice_warn_event"

        # Non-admin user isolation & tampering protection
        client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        _login_client(client, "alice", "AlicePass123!")

        alice_dash = client.get("/").text
        assert 'id="activity-user"' not in alice_dash
        assert 'id="activity-export"' not in alice_dash
        assert 'href="/activity/export"' not in alice_dash
        assert f'<th scope="col">{UI_TEXT["log_user"][0]}</th>' not in alice_dash
        assert "alice_warn_event" in alice_dash and "alice_err_event" in alice_dash
        assert "admin_only_event" not in alice_dash
        assert "bob_info_event" not in alice_dash
        assert "system_clock_event" not in alice_dash

        alice_partial = client.get("/partials/logs").text
        assert f'<th scope="col">{UI_TEXT["log_user"][0]}</th>' not in alice_partial
        events_match = re.search(r"data-events='([^']*)'", alice_partial)
        assert events_match is not None
        alice_events = set(json.loads(events_match.group(1)))
        assert {"alice_warn_event", "alice_err_event", "alice_bulk_event"} <= alice_events
        assert "admin_only_event" not in alice_events
        assert "bob_info_event" not in alice_events
        assert "system_clock_event" not in alice_events

        alice_warn = _tbody(client.get("/partials/logs", params={"level": "WARNING"}).text)
        assert "alice_warn_event" in alice_warn
        assert "alice_err_event" not in alice_warn

        alice_dated = _tbody(
            client.get(
                "/partials/logs",
                params={"q": "فولاد", "date_from": "2026-12-11", "date_to": "2026-12-11"},
            ).text
        )
        assert "alice_warn_event" in alice_dated

        # Tampered user/system/search parameters never leak other tenants or system events
        tamper_admin = client.get("/partials/logs", params={"user": str(admin.id)}).text
        assert "admin_only_event" not in tamper_admin
        assert "alice_warn_event" in tamper_admin

        tamper_sys = client.get("/partials/logs", params={"user": "system"}).text
        assert "system_clock_event" not in tamper_sys
        assert "alice_warn_event" in tamper_sys

        tamper_q = client.get("/partials/logs", params={"q": "admin_only"}).text
        assert "admin_only_event" not in tamper_q
        assert UI_TEXT["empty_logs_filtered"][0] in tamper_q

        assert client.get("/activity/export").status_code == 403
        assert client.get("/activity/export", params={"user": str(alice.id)}).status_code == 403


@pytest.mark.asyncio
async def test_activity_filters_and_export_link_in_browser(tmp_path: Path) -> None:
    import asyncio
    import socket

    import uvicorn
    from playwright.async_api import async_playwright

    from lithium_easytrader.browser import LOW_MEMORY_CHROMIUM_ARGS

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
    ledger = app.state.services.ledger
    admin = ledger.get_user_by_username("admin")
    assert admin is not None
    alice = ledger.create_user("alice", hash_password("AlicePass123!"), role="user")
    bob = ledger.create_user("bob", hash_password("BobPass1234!"), role="user")

    ledger.add_audit_log("admin_evt", user_id=admin.id, level="INFO", order_key="adm-1")
    ledger.add_audit_log("alice_info_evt", user_id=alice.id, level="INFO", order_key="alc-1")
    ledger.add_audit_log(
        "alice_warn_evt",
        user_id=alice.id,
        level="WARNING",
        order_key="alc-2",
        details={"symbol": "فولاد"},
    )
    ledger.add_audit_log("bob_evt", user_id=bob.id, level="INFO", order_key="bob-1")
    ledger.add_audit_log("sys_evt", user_id=None, level="INFO", details={"src": "clock"})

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
            await page.fill('input[name="username"]', "admin")
            await page.fill('input[name="password"]', "TestPass1234!")
            await page.click('form[action="/login"] button[type="submit"]')
            await page.wait_for_url(f"http://127.0.0.1:{port}/")

            await page.click("#nav-activity")
            await page.wait_for_selector("#panel-activity:not([hidden])")
            logs_region = page.locator("#logs-region")
            for evt in ("admin_evt", "alice_info_evt", "alice_warn_evt", "bob_evt", "sys_evt"):
                assert evt in await logs_region.inner_text()

            clear_btn = page.locator("#activity-clear")
            export_link = page.locator("#activity-export")
            assert await clear_btn.is_hidden()
            assert await export_link.get_attribute("href") == "/activity/export"

            # Filter by user=alice
            async with page.expect_response(
                lambda r: f"/partials/logs?user={alice.id}" in r.url and r.status == 200
            ):
                await page.select_option("#activity-user", str(alice.id))
            await page.wait_for_timeout(80)
            text_alice = await logs_region.inner_text()
            assert "alice_info_evt" in text_alice and "alice_warn_evt" in text_alice
            assert "bob_evt" not in text_alice and "sys_evt" not in text_alice
            assert await clear_btn.is_visible()
            assert await export_link.get_attribute("href") == f"/activity/export?user={alice.id}"

            # Add level=WARNING
            async with page.expect_response(
                lambda r: "/partials/logs?" in r.url
                and f"user={alice.id}" in r.url
                and "level=WARNING" in r.url
                and r.status == 200
            ):
                await page.click('#activity-level [data-level="WARNING"]')
            await page.wait_for_timeout(80)
            text_warn = await logs_region.inner_text()
            assert "alice_warn_evt" in text_warn and "alice_info_evt" not in text_warn
            href_warn = await export_link.get_attribute("href") or ""
            assert f"user={alice.id}" in href_warn and "level=WARNING" in href_warn

            # Add debounced text search (Persian symbol)
            async with page.expect_response(
                lambda r: "/partials/logs?" in r.url and "q=" in r.url and r.status == 200
            ):
                await page.fill("#activity-search", "فولاد")
            await page.wait_for_timeout(80)
            assert "alice_warn_evt" in await logs_region.inner_text()
            href_search = await export_link.get_attribute("href") or ""
            assert "q=" in href_search and "level=WARNING" in href_search

            # Manual refresh preserves active filters
            async with page.expect_response(
                lambda r: "/partials/logs?" in r.url
                and f"user={alice.id}" in r.url
                and "level=WARNING" in r.url
                and "q=" in r.url
                and r.status == 200
            ):
                await page.click('[data-refresh="#logs-region"]')
            await page.wait_for_timeout(80)
            assert "alice_warn_evt" in await logs_region.inner_text()

            # Clear filters resets controls, export href, and restores all users + System
            async with page.expect_response(
                lambda r: r.url.endswith("/partials/logs") and r.status == 200
            ):
                await clear_btn.click()
            await page.wait_for_timeout(80)
            assert await clear_btn.is_hidden()
            assert await export_link.get_attribute("href") == "/activity/export"
            assert await page.locator("#activity-user").input_value() == ""
            assert await page.locator("#activity-search").input_value() == ""
            assert (
                await page.get_attribute('#activity-level [data-level=""]', "aria-checked")
                == "true"
            )
            restored = await logs_region.inner_text()
            assert "bob_evt" in restored and "sys_evt" in restored

            assert console_errors == []
            await browser.close()
    finally:
        server.should_exit = True
        await server_task


def test_broker_orders_endpoint_en_fa_isolation_and_guards(tmp_path: Path) -> None:
    """POST /orders/broker-status enforces CSRF, handles errors/empty, isolates users, & i18n."""
    from lithium_easytrader.adapter import BrokerOrdersSnapshot, BrokerOrderStatus
    from lithium_easytrader.scheduler import BrokerOrdersBusyError

    client, settings = _make_client(tmp_path)
    with client:
        services = client.app.state.services
        alice = services.ledger.create_user("alice", hash_password("AlicePass123!"))
        admin = services.ledger.get_user_by_username("admin")
        assert admin is not None

        login_csrf = _extract_csrf(client.get("/login").text)
        assert (
            client.post(
                "/login",
                data={"username": "admin", "password": "TestPass1234!", "csrf_token": login_csrf},
                follow_redirects=False,
            ).status_code
            == 303
        )
        dash = client.get("/")
        assert dash.status_code == 200
        assert 'id="broker-orders-btn"' in dash.text
        assert 'id="broker-orders-region"' in dash.text
        csrf = _extract_csrf(dash.text)

        # 1) CSRF enforcement
        bad_csrf = client.post("/orders/broker-status", data={"csrf_token": "bad"})
        assert bad_csrf.status_code == 403

        # 2) Missing session warning
        missing = client.post(
            "/orders/broker-status",
            data={"csrf_token": csrf},
            headers={"HX-Request": "true"},
        )
        assert missing.status_code == 200
        assert TRANSLATIONS["en"]["flash_broker_orders_need_state"] in missing.text

        # Create admin storage_state so scheduler path runs
        admin_state = settings.user_storage_state_path(admin.id)
        admin_state.parent.mkdir(parents=True, exist_ok=True)
        admin_state.write_text('{"cookies": [], "origins": []}', encoding="utf-8")

        state: dict[str, object] = {"mode": "ok"}

        async def _fake_fetch_now(user_id: int, *, symbol=None, include_queue=True):
            _ = (user_id, symbol, include_queue)
            if state["mode"] == "busy":
                raise BrokerOrdersBusyError("busy")
            if state["mode"] == "expired":
                return BrokerOrdersSnapshot(
                    authenticated=False,
                    checked_at="2026-12-26T09:08:17+03:30",
                    orders=(),
                    detail="expired",
                )
            if state["mode"] == "empty":
                return BrokerOrdersSnapshot(
                    authenticated=True,
                    checked_at="2026-12-26T09:08:17+03:30",
                    orders=(),
                    detail="Loaded 0",
                    queue_checked=True,
                )
            return BrokerOrdersSnapshot(
                authenticated=True,
                checked_at="2026-12-26T09:08:17+03:30",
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
                detail="Loaded 1",
                queue_checked=True,
            )

        services.scheduler.fetch_broker_orders_now = _fake_fetch_now

        # 3) Busy guard warning
        state["mode"] = "busy"
        busy_resp = client.post(
            "/orders/broker-status",
            data={"csrf_token": csrf},
            headers={"HX-Request": "true"},
        )
        assert busy_resp.status_code == 200
        assert TRANSLATIONS["en"]["flash_broker_orders_busy"] in busy_resp.text

        # 4) Successful EN rendering
        state["mode"] = "ok"
        ok_en = client.post(
            "/orders/broker-status",
            data={"csrf_token": csrf},
            headers={"HX-Request": "true"},
        )
        assert ok_en.status_code == 200
        for expected in (
            "سلیمان",
            "Buy",
            "7,000",
            "filled: 0",
            "18,980",
            "OnBoard",
            "08:45:00.818",
            "#6,795",
            "496,507,602 shares ahead",
        ):
            assert expected in ok_en.text

        # 5) Successful FA rendering
        client.cookies.set("le_lang", "fa")
        ok_fa = client.post(
            "/orders/broker-status",
            data={"csrf_token": csrf},
            headers={"HX-Request": "true"},
        )
        assert ok_fa.status_code == 200
        for expected in (
            UI_TEXT["broker_orders_title"][1],
            UI_TEXT["broker_filled"][1],
            UI_TEXT["broker_ahead"][1],
        ):
            assert expected in ok_fa.text
        client.cookies.set("le_lang", "en")

        # 6) Empty open orders rendering
        state["mode"] = "empty"
        empty_resp = client.post(
            "/orders/broker-status",
            data={"csrf_token": csrf},
            headers={"HX-Request": "true"},
        )
        assert empty_resp.status_code == 200
        assert UI_TEXT["broker_orders_empty"][0] in empty_resp.text

        # 7) Expired session warning
        state["mode"] = "expired"
        exp_resp = client.post(
            "/orders/broker-status",
            data={"csrf_token": csrf},
            headers={"HX-Request": "true"},
        )
        assert exp_resp.status_code == 200
        assert TRANSLATIONS["en"]["flash_broker_orders_expired"] in exp_resp.text

        # 8) Per-user isolation: alice has no session file and cannot see admin's orders
        state["mode"] = "ok"
        alice_client = TestClient(client.app)
        with alice_client:
            a_login_csrf = _extract_csrf(alice_client.get("/login").text)
            assert (
                alice_client.post(
                    "/login",
                    data={
                        "username": "alice",
                        "password": "AlicePass123!",
                        "csrf_token": a_login_csrf,
                    },
                    follow_redirects=False,
                ).status_code
                == 303
            )
            a_csrf = _extract_csrf(alice_client.get("/").text)
            assert not settings.user_storage_state_path(alice.id).exists()
            a_resp = alice_client.post(
                "/orders/broker-status",
                data={"csrf_token": a_csrf},
                headers={"HX-Request": "true"},
            )
            assert a_resp.status_code == 200
            assert TRANSLATIONS["en"]["flash_broker_orders_need_state"] in a_resp.text
            assert "سلیمان" not in a_resp.text

