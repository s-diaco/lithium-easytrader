from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi.testclient import TestClient

from lithium_easytrader.auth import hash_password
from lithium_easytrader.config import Settings
from lithium_easytrader.web.app import create_app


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
        assert settings2.storage_state_path.exists()
        mode = settings2.storage_state_path.stat().st_mode & 0o777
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
