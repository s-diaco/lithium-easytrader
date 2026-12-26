from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from lithium_easytrader.auth import hash_password
from lithium_easytrader.cli import app

runner = CliRunner()


def test_cli_user_management_and_import_orders(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    artifacts_dir = tmp_path / "artifacts"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ARTIFACTS_DIR", str(artifacts_dir))
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD_HASH", hash_password("AdminPass123!"))

    # 1. Create a regular trader user
    res_create = runner.invoke(
        app,
        [
            "create-user",
            "--username",
            "trader1",
            "--password",
            "Trader1Pass!",
            "--role",
            "user",
            "--telegram-chat-id",
            "555444",
        ],
    )
    assert res_create.exit_code == 0, res_create.output
    assert "trader1" in res_create.output

    # 2. List users shows both admin and trader1
    res_list = runner.invoke(app, ["list-users"])
    assert res_list.exit_code == 0
    assert "admin" in res_list.output
    assert "trader1" in res_list.output

    # 3. Import orders for trader1
    orders_yaml = tmp_path / "orders.yaml"
    orders_yaml.write_text(
        """
orders:
  - order_id: cli-ord-1
    symbol: فولاد
    side: buy
    quantity: 10
    price: 5000
    execute_at: "2026-12-07T08:45:00+03:30"
""",
        encoding="utf-8",
    )
    res_imp = runner.invoke(
        app, ["import-orders", "--file", str(orders_yaml), "--user", "trader1"]
    )
    assert res_imp.exit_code == 0, res_imp.output
    assert "Inserted: 1" in res_imp.output

    # 4. Status filtered by trader1 shows cli-ord-1
    res_status = runner.invoke(app, ["status", "--user", "trader1"])
    assert res_status.exit_code == 0
    assert "cli-ord-1" in res_status.output

    # 5. Disable trader1, fail disabling last admin
    res_dis = runner.invoke(app, ["set-user-status", "--username", "trader1", "--disable"])
    assert res_dis.exit_code == 0
    res_dis_admin = runner.invoke(app, ["set-user-status", "--username", "admin", "--disable"])
    assert res_dis_admin.exit_code != 0

    # 6. Update password for trader1
    res_pw = runner.invoke(
        app, ["set-password", "--username", "trader1", "--password", "NewTraderPass9!"]
    )
    assert res_pw.exit_code == 0


def test_cli_broker_orders_output_json_and_missing_session(tmp_path: Path, monkeypatch) -> None:
    import json
    from contextlib import asynccontextmanager

    from lithium_easytrader.adapter import BrokerOrdersSnapshot, BrokerOrderStatus

    data_dir = tmp_path / "data"
    artifacts_dir = tmp_path / "artifacts"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("ARTIFACTS_DIR", str(artifacts_dir))
    monkeypatch.setenv("DASHBOARD_USERNAME", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD_HASH", hash_password("AdminPass123!"))

    # 1) Missing session exits 1
    res_missing = runner.invoke(app, ["broker-orders", "--user", "admin"])
    assert res_missing.exit_code == 1
    assert "Session missing" in res_missing.output

    # Create dummy session file for user 1
    sess_file = data_dir / "sessions" / "user_1.json"
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text('{"cookies": [], "origins": []}', encoding="utf-8")

    @asynccontextmanager
    async def _fake_lease(self, **kwargs):
        _ = kwargs
        yield object()

    async def _fake_shutdown(self):
        return None

    snap_box: dict[str, BrokerOrdersSnapshot] = {
        "snap": BrokerOrdersSnapshot(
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
            detail="Loaded 1 active order(s) from EasyTrader.",
            queue_checked=True,
        )
    }

    async def _fake_fetch(self, page, *, symbol=None, include_queue=True):
        _ = (page, symbol, include_queue)
        return snap_box["snap"]

    monkeypatch.setattr("lithium_easytrader.browser.BrowserManager.page_lease", _fake_lease)
    monkeypatch.setattr("lithium_easytrader.browser.BrowserManager.shutdown", _fake_shutdown)
    monkeypatch.setattr(
        "lithium_easytrader.adapter.EasyTraderAdapter.fetch_broker_orders", _fake_fetch
    )

    # 2) Human-readable output
    res_ok = runner.invoke(app, ["broker-orders", "--user", "admin"])
    assert res_ok.exit_code == 0, res_ok.output
    assert "سلیمان" in res_ok.output
    assert "BUY 7,000" in res_ok.output
    assert "18,980" in res_ok.output
    assert "OnBoard" in res_ok.output
    assert "#6,795" in res_ok.output
    assert "496,507,602" in res_ok.output

    # 3) JSON output
    res_json = runner.invoke(app, ["broker-orders", "--user", "admin", "--json"])
    assert res_json.exit_code == 0, res_json.output
    parsed = json.loads(res_json.output)
    assert parsed["authenticated"] is True
    assert parsed["orders"][0]["queue_place"] == 6795
    assert parsed["orders"][0]["volume_ahead"] == 496507602

    # 4) Unauthenticated snapshot exits 1
    snap_box["snap"] = BrokerOrdersSnapshot(
        authenticated=False,
        checked_at="2026-12-26T09:08:17+03:30",
        orders=(),
        detail="Session expired",
    )
    res_exp = runner.invoke(app, ["broker-orders", "--user", "admin"])
    assert res_exp.exit_code == 1
    assert "Session invalid" in res_exp.output

