"""FastAPI application factory, security middleware, and HTMX dashboard routes."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import yaml
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from ..adapter import EasyTraderAdapter
from ..auth import (
    SESSION_TTL_SECONDS,
    LoginRateLimiter,
    create_csrf_token,
    create_session_token,
    verify_credentials,
    verify_csrf_token,
    verify_session_token,
)
from ..browser import BrowserManager, save_storage_state_atomic
from ..config import OrderInput, OrdersFile, Settings, load_selectors
from ..ledger import Ledger
from ..notifier import build_notifier
from ..scheduler import OrderScheduler
from ..timeutil import check_clock_sync, format_tehran, now_tehran, now_utc, to_epoch_ms

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

SESSION_COOKIE_NAME = "le_session"
SAFE_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9_.-]+\.png$")


class AppServices:
    """Container holding runtime dependencies attached to FastAPI app.state."""

    def __init__(self, settings: Settings, *, start_scheduler: bool = True) -> None:
        self.settings = settings
        self.settings.ensure_directories()
        self.secret = self.settings.effective_session_secret()
        self.ledger = Ledger(self.settings.db_path)
        self.selectors = load_selectors(self.settings.selectors_file)
        self.browser = BrowserManager(
            self.settings.storage_state_path,
            headless=self.settings.playwright_headless,
            executable_path=self.settings.playwright_chromium_executable_path,
            idle_close_seconds=self.settings.browser_idle_close_seconds,
        )
        self.adapter = EasyTraderAdapter(self.selectors, self.settings.artifacts_dir)
        self.notifier = build_notifier(
            self.settings.telegram_bot_token,
            self.settings.telegram_chat_id,
        )
        self.scheduler = OrderScheduler(
            self.settings,
            self.ledger,
            self.browser,
            self.adapter,
            self.notifier,
        )
        self.rate_limiter = LoginRateLimiter()
        self.start_scheduler = start_scheduler


def _client_key(request: Request, username: str = "") -> str:
    ip = (
        request.headers.get("x-real-ip")
        or (request.client.host if request.client else "unknown")
    )
    return f"{ip}:{username.strip().lower()}"


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request", "").lower() == "true"


def create_app(
    settings: Settings | None = None,
    *,
    start_scheduler: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI dashboard application."""
    cfg = settings or Settings()
    services = AppServices(cfg, start_scheduler=start_scheduler)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if services.start_scheduler:
            services.scheduler.start()
        try:
            yield
        finally:
            await services.scheduler.stop()

    app = FastAPI(
        title="lithium-easytrader",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.services = services
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "img-src 'self' data:; "
            "form-action 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    def get_current_user(request: Request) -> str:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        user = verify_session_token(token, services.secret)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        return user

    async def require_csrf(request: Request, user: str = Depends(get_current_user)) -> str:
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        header_token = request.headers.get("x-csrf-token", "")
        if header_token and verify_csrf_token(header_token, session_token, services.secret):
            return user
        form = await request.form()
        form_token = str(form.get("csrf_token", ""))
        if verify_csrf_token(form_token, session_token, services.secret):
            return user
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token")

    def dashboard_context(
        request: Request,
        user: str,
        *,
        flash: tuple[str, str] | None = None,
        probe_results: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        csrf_token = create_csrf_token(session_token, services.secret)
        orders = services.ledger.list_orders()
        logs = services.ledger.list_audit_logs(limit=60)
        clock = check_clock_sync(services.settings.max_clock_drift_ms)
        now_t = now_tehran()
        now_u = now_utc()
        session_health = services.ledger.get_session_health()
        has_state = services.browser.has_storage_state()
        if not has_state and session_health["status"] == "unknown":
            session_health["status"] = "missing"
            session_health["detail"] = "storage_state.json not uploaded yet"

        next_order = next(
            (o for o in orders if o.enabled and o.status in ("PENDING", "PREWARMING", "PREWARMED")),
            None,
        )

        return {
            "request": request,
            "user": user,
            "csrf_token": csrf_token,
            "settings": services.settings,
            "orders": orders,
            "logs": logs,
            "clock": clock,
            "now_tehran_str": format_tehran(now_t),
            "now_utc_str": now_u.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "server_epoch_ms": to_epoch_ms(now_t),
            "kill_switch": services.ledger.is_kill_switch_active(),
            "session_health": session_health,
            "has_storage_state": has_state,
            "browser_running": services.browser.is_running,
            "next_order": next_order,
            "next_order_ms": next_order.execute_at_ms if next_order else None,
            "default_execute_at": now_t.replace(
                hour=8, minute=45, second=0, microsecond=0
            ).isoformat(timespec="seconds"),
            "flash": flash,
            "probe_results": probe_results,
        }

    @app.exception_handler(HTTPException)
    async def auth_redirect_handler(request: Request, exc: HTTPException) -> Response:
        if exc.status_code == 401 and not _is_htmx(request):
            return RedirectResponse(url="/login", status_code=303)
        if _is_htmx(request):
            return HTMLResponse(
                f'<div class="banner banner-error" role="alert">{exc.detail}</div>',
                status_code=exc.status_code,
            )
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        if verify_session_token(token, services.secret):
            return RedirectResponse(url="/", status_code=303)
        login_csrf = create_csrf_token("login", services.secret)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf_token": login_csrf,
                "credentials_configured": services.settings.has_dashboard_credentials(),
                "error": None,
            },
        )

    @app.post("/login")
    async def login_submit(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        csrf_token: str = Form(...),
    ) -> Response:
        if not verify_csrf_token(csrf_token, "login", services.secret):
            raise HTTPException(status_code=403, detail="Invalid login form token")

        if not services.settings.has_dashboard_credentials():
            login_csrf = create_csrf_token("login", services.secret)
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "csrf_token": login_csrf,
                    "credentials_configured": False,
                    "error": "Dashboard password is not configured in .env.",
                },
                status_code=503,
            )

        rkey = _client_key(request, username)
        if services.rate_limiter.is_blocked(rkey):
            login_csrf = create_csrf_token("login", services.secret)
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "csrf_token": login_csrf,
                    "credentials_configured": True,
                    "error": "Too many failed attempts. Try again in a few minutes.",
                },
                status_code=429,
            )

        ok = verify_credentials(
            username,
            password,
            services.settings.dashboard_username,
            services.settings.dashboard_password_hash,
            services.settings.dashboard_password,
        )
        if not ok:
            services.rate_limiter.record_failure(rkey)
            login_csrf = create_csrf_token("login", services.secret)
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "csrf_token": login_csrf,
                    "credentials_configured": True,
                    "error": "Invalid username or password.",
                },
                status_code=401,
            )

        services.rate_limiter.reset(rkey)
        session_cookie = create_session_token(username.strip(), services.secret)
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=session_cookie,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=services.settings.session_cookie_secure,
            path="/",
        )
        return resp

    @app.post("/logout")
    async def logout(user: str = Depends(require_csrf)) -> Response:
        _ = user
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, user: str = Depends(get_current_user)) -> Response:
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            dashboard_context(request, user),
        )

    @app.get("/partials/orders", response_class=HTMLResponse)
    async def partial_orders(request: Request, user: str = Depends(get_current_user)) -> Response:
        return templates.TemplateResponse(
            request,
            "partials/orders_table.html",
            dashboard_context(request, user),
        )

    @app.get("/partials/status", response_class=HTMLResponse)
    async def partial_status(request: Request, user: str = Depends(get_current_user)) -> Response:
        return templates.TemplateResponse(
            request,
            "partials/status_bar.html",
            dashboard_context(request, user),
        )

    @app.get("/partials/logs", response_class=HTMLResponse)
    async def partial_logs(request: Request, user: str = Depends(get_current_user)) -> Response:
        return templates.TemplateResponse(
            request,
            "partials/logs_table.html",
            dashboard_context(request, user),
        )

    def _orders_or_redirect(
        request: Request,
        user: str,
        *,
        flash: tuple[str, str] | None = None,
        status_code: int = 200,
    ) -> Response:
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/orders_table.html",
                dashboard_context(request, user, flash=flash),
                status_code=status_code,
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/kill-switch")
    async def toggle_kill_switch(
        request: Request,
        action: str = Form(...),
        user: str = Depends(require_csrf),
    ) -> Response:
        active = action == "activate"
        services.ledger.set_kill_switch(active)
        services.scheduler.notify_changed()
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status_bar.html",
                dashboard_context(
                    request,
                    user,
                    flash=(
                        "warning" if active else "success",
                        "Kill switch ACTIVATED — all live/pending execution paused."
                        if active
                        else "Kill switch released.",
                    ),
                ),
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/orders")
    async def create_order(
        request: Request,
        order_id: str = Form(...),
        symbol: str = Form(...),
        side: str = Form(...),
        quantity: int = Form(...),
        price: int = Form(...),
        execute_at: str = Form(...),
        max_total_value: str = Form(""),
        dry_run: str | None = Form(None),
        enabled: str | None = Form(None),
        notes: str = Form(""),
        user: str = Depends(require_csrf),
    ) -> Response:
        try:
            parsed_cap = int(max_total_value) if max_total_value.strip() else None
            order_in = OrderInput(
                order_id=order_id,
                symbol=symbol,
                side=side,  # type: ignore[arg-type]
                quantity=quantity,
                price=price,
                execute_at=execute_at,
                max_total_value=parsed_cap,
                dry_run=dry_run is not None,
                enabled=enabled is not None,
                notes=notes,
            )
            outcome = services.ledger.create_or_update_order(
                order_in,
                default_max_order_value=services.settings.default_max_order_value,
            )
        except (ValidationError, ValueError) as exc:
            return _orders_or_redirect(
                request,
                user,
                flash=("error", f"Order validation error: {exc}"),
                status_code=422,
            )

        if outcome == "skipped_locked":
            return _orders_or_redirect(
                request,
                user,
                flash=(
                    "error",
                    f"Order {order_in.order_id!r} is locked in a completed/active state; "
                    "use a new order_id instead.",
                ),
                status_code=409,
            )

        services.ledger.add_audit_log(
            f"order_{outcome}_via_ui",
            order_key=order_in.order_id,
            details={"dry_run": order_in.dry_run, "enabled": order_in.enabled},
        )
        services.scheduler.notify_changed()
        return _orders_or_redirect(
            request,
            user,
            flash=("success", f"Order {order_in.order_id!r} {outcome}."),
        )

    @app.post("/orders/import")
    async def import_orders_upload(
        request: Request,
        orders_file: Annotated[UploadFile, File(...)],
        user: str = Depends(require_csrf),
    ) -> Response:
        raw = await orders_file.read()
        if len(raw) > 1024 * 1024:
            return _orders_or_redirect(
                request, user, flash=("error", "YAML file exceeds 1 MB limit"), status_code=400
            )
        try:
            data = yaml.safe_load(raw.decode("utf-8"))
            parsed = OrdersFile.model_validate(data or {"orders": []})
            summary = services.ledger.import_orders(
                parsed.orders,
                default_max_order_value=services.settings.default_max_order_value,
            )
        except Exception as exc:
            return _orders_or_redirect(
                request, user, flash=("error", f"Import failed: {exc}"), status_code=400
            )

        services.scheduler.notify_changed()
        msg = (
            f"Imported: {len(summary.inserted)} inserted, "
            f"{len(summary.updated)} updated, "
            f"{len(summary.skipped_locked)} skipped (locked)."
        )
        return _orders_or_redirect(request, user, flash=("success", msg))

    @app.get("/orders/export")
    async def export_orders(user: str = Depends(get_current_user)) -> Response:
        _ = user
        orders = services.ledger.list_orders()
        payload = {
            "orders": [
                {
                    "order_id": o.order_key,
                    "symbol": o.symbol,
                    "side": o.side,
                    "quantity": o.quantity,
                    "price": o.price,
                    "execute_at": o.execute_at,
                    "max_total_value": o.max_total_value,
                    "enabled": o.enabled,
                    "dry_run": o.dry_run,
                    "notes": o.notes,
                }
                for o in orders
            ]
        }
        body = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
        return Response(
            content=body,
            media_type="application/x-yaml",
            headers={"Content-Disposition": 'attachment; filename="orders-export.yaml"'},
        )

    @app.post("/orders/{order_key}/toggle-enabled")
    async def toggle_enabled(
        request: Request,
        order_key: str,
        user: str = Depends(require_csrf),
    ) -> Response:
        services.ledger.toggle_order_enabled(order_key)
        services.scheduler.notify_changed()
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/toggle-dry-run")
    async def toggle_dry_run(
        request: Request,
        order_key: str,
        user: str = Depends(require_csrf),
    ) -> Response:
        services.ledger.toggle_order_dry_run(order_key)
        services.scheduler.notify_changed()
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/cancel")
    async def cancel_order(
        request: Request,
        order_key: str,
        user: str = Depends(require_csrf),
    ) -> Response:
        services.ledger.cancel_order(order_key, reason=f"Cancelled via dashboard by {user}")
        services.scheduler.notify_changed()
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/reset")
    async def reset_order(
        request: Request,
        order_key: str,
        user: str = Depends(require_csrf),
    ) -> Response:
        services.ledger.reset_failed_or_cancelled(order_key)
        services.scheduler.notify_changed()
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/delete")
    async def delete_order(
        request: Request,
        order_key: str,
        user: str = Depends(require_csrf),
    ) -> Response:
        ok = services.ledger.delete_order(order_key)
        services.scheduler.notify_changed()
        if not ok:
            return _orders_or_redirect(
                request,
                user,
                flash=("error", f"Cannot delete locked order {order_key!r}."),
                status_code=409,
            )
        return _orders_or_redirect(request, user)

    @app.post("/session/upload")
    async def upload_storage_state(
        request: Request,
        state_file: Annotated[UploadFile, File(...)],
        user: str = Depends(require_csrf),
    ) -> Response:
        raw = await state_file.read()
        try:
            parsed = save_storage_state_atomic(services.settings.storage_state_path, raw)
            await services.browser.reset_session()
            services.ledger.set_session_health(
                "unknown",
                f"Uploaded storage_state.json ({len(parsed['cookies'])} cookies); click Verify.",
            )
            services.ledger.add_audit_log(
                "storage_state_uploaded",
                details={"cookies": len(parsed["cookies"]), "by": user},
            )
            flash = ("success", f"Uploaded storage_state.json ({len(parsed['cookies'])} cookies).")
            code = 200
        except Exception as exc:
            flash = ("error", f"Invalid storage_state.json: {exc}")
            code = 400

        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status_bar.html",
                dashboard_context(request, user, flash=flash),
                status_code=code,
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/session/check")
    async def check_session_route(
        request: Request,
        user: str = Depends(require_csrf),
    ) -> Response:
        try:
            res = await services.scheduler.check_session_now()
            flash = (
                "success" if res.authenticated else "warning",
                f"Session {res.status}: {res.detail}",
            )
        except Exception as exc:
            services.ledger.set_session_health("expired", str(exc))
            flash = ("error", f"Session check failed: {exc}")

        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status_bar.html",
                dashboard_context(request, user, flash=flash),
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/diagnostics/selectors")
    async def verify_selectors_route(
        request: Request,
        symbol: str = Form(""),
        user: str = Depends(require_csrf),
    ) -> Response:
        if not services.browser.has_storage_state():
            probes = [{"group": "error", "matched_selector": None, "count": 0}]
            flash = ("warning", "Upload storage_state.json before verifying EasyTrader selectors.")
        else:
            try:
                async with services.browser.page_lease(close_immediately=True) as page:
                    raw_probes = await services.adapter.inspect_selectors(
                        page, symbol=symbol.strip() or None
                    )
                probes = [
                    {
                        "group": p.group,
                        "matched_selector": p.matched_selector,
                        "count": p.count,
                    }
                    for p in raw_probes
                ]
                flash = ("success", "Selector verification complete (read-only).")
            except Exception as exc:
                probes = [{"group": "error", "matched_selector": str(exc), "count": 0}]
                flash = ("error", f"Selector check failed: {exc}")

        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/selectors_result.html",
                dashboard_context(request, user, flash=flash, probe_results=probes),
            )
        return RedirectResponse(url="/", status_code=303)

    @app.get("/artifacts/{filename}")
    async def get_artifact(filename: str, user: str = Depends(get_current_user)) -> Response:
        _ = user
        if not SAFE_ARTIFACT_RE.match(filename):
            raise HTTPException(status_code=400, detail="Invalid artifact filename")
        base_dir = services.settings.artifacts_dir.resolve()
        target = (base_dir / filename).resolve()
        if target.parent != base_dir or not target.is_file():
            raise HTTPException(status_code=404, detail="Artifact not found")
        return FileResponse(target, media_type="image/png")

    return app
