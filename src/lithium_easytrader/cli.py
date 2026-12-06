"""Command-line interface sharing core services with the Web Dashboard."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Annotated

import typer
import uvicorn

from .adapter import EasyTraderAdapter
from .auth import hash_password
from .browser import BrowserManager, interactive_login_and_save
from .config import Settings, load_orders_yaml, load_selectors
from .ledger import Ledger
from .timeutil import check_clock_sync
from .web.app import create_app

app = typer.Typer(
    name="lithium-easytrader",
    help="Low-memory scheduled order executor and dashboard for d.easytrader.ir",
    no_args_is_help=True,
)


def _configure_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


@app.command("hash-password")
def cmd_hash_password(
    password: str = typer.Option(
        "",
        "--password",
        help="Plaintext password to hash (omit to enter interactively without echoing).",
    ),
) -> None:
    """Generate a portable scrypt password hash for DASHBOARD_PASSWORD_HASH."""
    pw = password or typer.prompt(
        "Dashboard password", hide_input=True, confirmation_prompt=True
    )
    typer.echo(hash_password(pw))


@app.command("login")
def cmd_login(
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Open headful Chromium for manual EasyTrader login and save storage_state.json."""
    _configure_logging(verbose)
    settings = Settings()
    settings.ensure_directories()
    saved = asyncio.run(
        interactive_login_and_save(
            settings.broker_base_url,
            settings.storage_state_path,
            executable_path=settings.playwright_chromium_executable_path,
        )
    )
    typer.echo(f"Saved session state securely (0600) to: {saved}")


@app.command("import-orders")
def cmd_import_orders(
    file: Annotated[Path, typer.Option("--file", "-f", exists=True, readable=True)],
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Validate an orders YAML file and upsert into the SQLite ledger."""
    _configure_logging(verbose)
    settings = Settings()
    settings.ensure_directories()
    ledger = Ledger(settings.db_path)
    orders_file = load_orders_yaml(file)
    summary = ledger.import_orders(
        orders_file.orders,
        default_max_order_value=settings.default_max_order_value,
    )
    typer.echo(
        f"Inserted: {len(summary.inserted)} | Updated: {len(summary.updated)} | "
        f"Skipped (locked): {len(summary.skipped_locked)}"
    )
    if summary.skipped_locked:
        typer.echo(f"Skipped locked order_ids: {', '.join(summary.skipped_locked)}")


@app.command("status")
def cmd_status() -> None:
    """Display clock sync, session health, kill switch, and ledger orders."""
    settings = Settings()
    settings.ensure_directories()
    ledger = Ledger(settings.db_path)
    clock = check_clock_sync(settings.max_clock_drift_ms)
    health = ledger.get_session_health()
    kill = ledger.is_kill_switch_active()

    typer.echo(f"Clock sync: {clock.synchronized} (source={clock.source}, warn={clock.warning})")
    typer.echo(f"Session:    {health['status']} — {health['detail']}")
    typer.echo(
        f"KillSwitch: {'ACTIVE' if kill else 'DISARMED'} | "
        f"FORCE_DRY_RUN={settings.force_dry_run}"
    )
    orders = ledger.list_orders()
    if not orders:
        typer.echo("Orders:     (none)")
        return
    typer.echo("\nOrders:")
    for o in orders:
        typer.echo(
            f"  - {o.order_key}: {o.side.upper()} {o.quantity}x {o.symbol} @ {o.price} "
            f"| at={o.execute_at} | status={o.status} | dry_run={o.dry_run} | enabled={o.enabled}"
        )


@app.command("check-session")
def cmd_check_session(
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Check whether storage_state.json is still authenticated on EasyTrader."""
    _configure_logging(verbose)
    settings = Settings()
    settings.ensure_directories()
    ledger = Ledger(settings.db_path)
    selectors = load_selectors(settings.selectors_file)
    browser = BrowserManager(
        settings.storage_state_path,
        headless=settings.playwright_headless,
        executable_path=settings.playwright_chromium_executable_path,
    )
    adapter = EasyTraderAdapter(selectors, settings.artifacts_dir)

    async def _run() -> bool:
        if not browser.has_storage_state():
            ledger.set_session_health("missing", "storage_state.json missing")
            typer.echo("Session missing: run 'lithium-easytrader login' first.")
            return False
        try:
            async with browser.page_lease(close_immediately=True) as page:
                res = await adapter.check_session(page)
            ledger.set_session_health(res.status, res.detail)
            typer.echo(f"Session {res.status}: {res.detail} (url={res.url})")
            return res.authenticated
        finally:
            await browser.shutdown()

    ok = asyncio.run(_run())
    if not ok:
        raise typer.Exit(code=1)


@app.command("verify-selectors")
def cmd_verify_selectors(
    symbol: str = typer.Option(
        "",
        "--symbol",
        "-s",
        help="Optional symbol for result-item template check",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Verify configured selectors.yaml locators against a live authenticated EasyTrader page."""
    _configure_logging(verbose)
    settings = Settings()
    settings.ensure_directories()
    selectors = load_selectors(settings.selectors_file)
    browser = BrowserManager(
        settings.storage_state_path,
        headless=settings.playwright_headless,
        executable_path=settings.playwright_chromium_executable_path,
    )
    adapter = EasyTraderAdapter(selectors, settings.artifacts_dir)

    async def _run() -> None:
        if not browser.has_storage_state():
            typer.echo("storage_state.json missing; run 'login' first.")
            raise typer.Exit(code=1)
        try:
            async with browser.page_lease(close_immediately=True) as page:
                probes = await adapter.inspect_selectors(page, symbol=symbol.strip() or None)
            for p in probes:
                mark = "OK  " if p.count > 0 else "MISS"
                typer.echo(
                    f"[{mark}] {p.group:<28} count={p.count:<3} selector={p.matched_selector}"
                )
        finally:
            await browser.shutdown()

    asyncio.run(_run())


@app.command("serve")
def cmd_serve(
    host: str = typer.Option("", "--host", help="Bind host (defaults to APP_HOST env)"),
    port: int = typer.Option(0, "--port", help="Bind port (defaults to APP_PORT env)"),
    no_scheduler: bool = typer.Option(False, "--no-scheduler", help="Disable background scheduler"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Start the FastAPI dashboard and single-process precision scheduler."""
    _configure_logging(verbose)
    settings = Settings()
    web_app = create_app(settings, start_scheduler=not no_scheduler)
    uvicorn.run(
        web_app,
        host=host or settings.app_host,
        port=port or settings.app_port,
        workers=1,
        log_level="debug" if verbose else "info",
    )


def main() -> None:
    app()


if __name__ == "__main__":
    main()
