"""FastAPI application factory, multi-tenant security middleware, and HTMX dashboard routes."""

import csv
import io
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from html import escape as html_escape
from pathlib import Path
from typing import Annotated, Any, cast, get_args
from urllib.parse import urlparse

import yaml
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from .. import __version__
from ..adapter import BrokerOrdersSnapshot, EasyTraderAdapter
from ..auth import (
    SESSION_TTL_SECONDS,
    LoginRateLimiter,
    create_csrf_token,
    create_session_token,
    hash_password,
    verify_csrf_token,
    verify_session_token,
    verify_user_password,
)
from ..browser import BrowserManager, save_storage_state_atomic
from ..config import (
    OpenClickMode,
    OrderInput,
    OrdersFile,
    Settings,
    generate_order_id,
    load_selectors,
)
from ..interactive_login import InteractiveLoginConflictError, InteractiveLoginManager
from ..ledger import Ledger, UserRecord, UserRole
from ..notifier import build_notifier
from ..scheduler import BrokerOrdersBusyError, OrderScheduler
from ..timeutil import check_clock_sync, format_tehran, now_tehran, now_utc, to_epoch_ms
from .i18n import (
    SUPPORTED_LANGS,
    LangCode,
    format_text,
    get_translations,
    resolve_lang,
    text_direction,
    translate_http_detail,
    translate_known_detail,
    translate_order_status,
    translate_session_status,
)
from .ui_text import JS_KEYS

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

SESSION_COOKIE_NAME = "le_session"
LANG_COOKIE_NAME = "le_lang"
THEME_COOKIE_NAME = "le_theme"
OPEN_CLICK_MODE_STATE_KEY = "open_click_mode"
SAFE_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9_.-]+\.png$")
ARTIFACT_OWNER_RE = re.compile(r"^u(\d+)__")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ACTIVITY_TABLE_LIMIT = 200
_ALLOWED_ACTIVITY_LEVELS = {"INFO", "WARNING", "ERROR", "CRITICAL", "DEBUG"}


@dataclass(frozen=True, slots=True)
class ActivityFilterParams:
    """Validated Activity table and export filter parameters."""

    user_filter: str = ""
    user_id: int | None = None
    system_only: bool = False
    level: str = ""
    event: str = ""
    query: str = ""
    date_from: str = ""
    date_to: str = ""

    @property
    def has_filters(self) -> bool:
        return bool(
            self.user_filter
            or self.level
            or self.event
            or self.query
            or self.date_from
            or self.date_to
        )


def _parse_activity_filters(
    user: UserRecord,
    *,
    user_param: str = "",
    level: str = "",
    event: str = "",
    q: str = "",
    date_from: str = "",
    date_to: str = "",
) -> ActivityFilterParams:
    """Parse and security-scope Activity query parameters."""
    if not user.is_admin:
        user_filter = ""
        user_id: int | None = user.id
        system_only = False
    else:
        raw_user = user_param.strip().lower()
        if raw_user == "system":
            user_filter = "system"
            user_id = None
            system_only = True
        elif raw_user.isdigit():
            uid = int(raw_user)
            user_filter = str(uid)
            user_id = uid
            system_only = False
        else:
            user_filter = ""
            user_id = None
            system_only = False

    clean_level = level.strip().upper()
    if clean_level in ("", "ALL"):
        norm_level = ""
    elif clean_level == "WARN":
        norm_level = "WARNING"
    elif clean_level in _ALLOWED_ACTIVITY_LEVELS:
        norm_level = clean_level
    else:
        norm_level = ""

    clean_event = event.strip()[:128]
    clean_query = q.strip()[:200]
    raw_from = date_from.strip()
    clean_from = raw_from if ISO_DATE_RE.match(raw_from) else ""
    raw_to = date_to.strip()
    clean_to = raw_to if ISO_DATE_RE.match(raw_to) else ""

    return ActivityFilterParams(
        user_filter=user_filter,
        user_id=user_id,
        system_only=system_only,
        level=norm_level,
        event=clean_event,
        query=clean_query,
        date_from=clean_from,
        date_to=clean_to,
    )


def _parse_open_click_mode(value: str) -> OpenClickMode | None:
    """Normalize a dashboard open-click choice. Empty or unknown values are rejected."""
    cleaned = value.strip().lower()
    if cleaned in get_args(OpenClickMode):
        return cast(OpenClickMode, cleaned)
    return None


class AppServices:
    """Container holding runtime dependencies attached to FastAPI app.state."""

    def __init__(self, settings: Settings, *, start_scheduler: bool = True) -> None:
        self.settings = settings
        self.settings.ensure_directories()
        self.secret = self.settings.effective_session_secret()
        self.ledger = Ledger(self.settings.db_path)
        runtime_exec = self.ledger.get_runtime_execution_settings()
        if "open_click_mode" in runtime_exec:
            self.settings.open_click_mode = runtime_exec["open_click_mode"]
        if "compensate_broker_clock_offset" in runtime_exec:
            self.settings.compensate_broker_clock_offset = runtime_exec[
                "compensate_broker_clock_offset"
            ]
        if "open_click_lead_enabled" in runtime_exec:
            self.settings.open_click_lead_enabled = runtime_exec["open_click_lead_enabled"]
        if "open_click_lead_safety_margin_ms" in runtime_exec:
            self.settings.open_click_lead_safety_margin_ms = runtime_exec[
                "open_click_lead_safety_margin_ms"
            ]
        if "open_click_lead_estimator" in runtime_exec:
            self.settings.open_click_lead_estimator = runtime_exec["open_click_lead_estimator"]
        if "open_click_lead_include_one_way" in runtime_exec:
            self.settings.open_click_lead_include_one_way = runtime_exec[
                "open_click_lead_include_one_way"
            ]
        if "open_target_bias_ms" in runtime_exec:
            self.settings.open_target_bias_ms = runtime_exec["open_target_bias_ms"]
        if self.settings.open_click_mode == "single":
            self.settings.open_click_lead_enabled = False
        bootstrap_user = self.ledger.bootstrap_env_admin(
            self.settings.dashboard_username,
            self.settings.dashboard_password_hash,
            self.settings.dashboard_password,
        )
        self._migrate_legacy_storage_state(bootstrap_user)
        self.selectors = load_selectors(self.settings.selectors_file)
        self.browser = BrowserManager(
            self.settings.storage_state_path,
            headless=self.settings.playwright_headless,
            executable_path=self.settings.playwright_chromium_executable_path,
            idle_close_seconds=self.settings.browser_idle_close_seconds,
            user_agent=self.settings.playwright_user_agent,
            proxy=self.settings.playwright_proxy_settings(),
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
        self.interactive_login = InteractiveLoginManager(
            self.settings,
            self.ledger,
            self.browser,
            self.adapter,
            self.scheduler,
        )
        self.scheduler.set_prewarm_hook(self.interactive_login.yield_for_order)
        self.rate_limiter = LoginRateLimiter()
        self.start_scheduler = start_scheduler

    def _migrate_legacy_storage_state(self, bootstrap_user: UserRecord | None) -> None:
        if bootstrap_user is None:
            return
        legacy_path = self.settings.storage_state_path
        target_path = self.settings.user_storage_state_path(bootstrap_user.id)
        if not legacy_path.exists() or target_path.exists():
            return
        if any(self.settings.sessions_dir.glob("*.json")):
            return
        try:
            save_storage_state_atomic(target_path, legacy_path.read_bytes())
            logger.info(
                "Migrated legacy storage_state.json to %s for admin user %s",
                target_path,
                bootstrap_user.username,
            )
        except Exception as exc:
            logger.warning("Could not migrate legacy storage_state.json: %s", exc)


def _client_key(request: Request, username: str = "") -> str:
    ip = (
        request.headers.get("x-real-ip")
        or (request.client.host if request.client else "unknown")
    )
    return f"{ip}:{username.strip().lower()}"


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request", "").lower() == "true"


def _request_lang(request: Request) -> LangCode:
    return resolve_lang(request.cookies.get(LANG_COOKIE_NAME))


def _request_theme(request: Request) -> str:
    """Return an explicit light/dark theme; anything else defaults to light."""
    value = (request.cookies.get(THEME_COOKIE_NAME) or "").strip().lower()
    return "dark" if value == "dark" else "light"


def _parse_iso(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _ts_date(value: object) -> str:
    """ISO timestamp -> 'YYYY-MM-DD' (wall clock as stored, Asia/Tehran)."""
    dt = _parse_iso(value)
    return dt.strftime("%Y-%m-%d") if dt else "—"


def _ts_time(value: object) -> str:
    """ISO timestamp -> 'HH:MM:SS' with '.mmm' only when milliseconds are set."""
    dt = _parse_iso(value)
    if dt is None:
        return "—"
    base = dt.strftime("%H:%M:%S")
    return f"{base}.{dt.microsecond // 1000:03d}" if dt.microsecond else base


def _ts_input(value: object) -> str:
    """ISO timestamp -> naive value for <input type=datetime-local step=0.001>."""
    dt = _parse_iso(value)
    if dt is None:
        return ""
    fmt = "%Y-%m-%dT%H:%M:%S"
    out = dt.strftime(fmt)
    return f"{out}.{dt.microsecond // 1000:03d}" if dt.microsecond else out


def _num(value: object) -> str:
    """Thousands-separated integer (or '—')."""
    if value is None or value == "":
        return "—"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def _js_strings(t: dict[str, str]) -> str:
    """JSON blob of the strings the browser script needs (safe inside <script>)."""
    payload = {key: t.get(key, key) for key in JS_KEYS}
    return json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")


def create_app(
    settings: Settings | None = None,
    *,
    start_scheduler: bool = True,
) -> FastAPI:
    """Create and configure the bilingual multi-tenant FastAPI dashboard application."""
    cfg = settings or Settings()
    services = AppServices(cfg, start_scheduler=start_scheduler)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if services.start_scheduler:
            services.scheduler.start()
        try:
            yield
        finally:
            await services.interactive_login.shutdown()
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

    def inject_theme(request: Request) -> dict[str, Any]:
        return {"theme": _request_theme(request)}

    templates = Jinja2Templates(
        directory=str(TEMPLATES_DIR),
        context_processors=[inject_theme],
    )
    templates.env.filters.update(
        ts_date=_ts_date,
        ts_time=_ts_time,
        ts_input=_ts_input,
        num=_num,
    )
    templates.env.globals["js_strings"] = _js_strings
    templates.env.globals["app_version"] = __version__

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "img-src 'self' data:; "
            "connect-src 'self' ws: wss:; "
            "form-action 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    def get_current_user(request: Request) -> UserRecord:
        token = request.cookies.get(SESSION_COOKIE_NAME)
        username = verify_session_token(token, services.secret)
        if not username:
            raise HTTPException(status_code=401, detail="Authentication required")
        user = services.ledger.get_user_by_username(username)
        if user is None or not user.enabled:
            raise HTTPException(status_code=401, detail="Authentication required")
        return user

    async def require_csrf(
        request: Request, user: Annotated[UserRecord, Depends(get_current_user)]
    ) -> UserRecord:
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        header_token = request.headers.get("x-csrf-token", "")
        if header_token and verify_csrf_token(header_token, session_token, services.secret):
            return user
        form = await request.form()
        form_token = str(form.get("csrf_token", ""))
        if verify_csrf_token(form_token, session_token, services.secret):
            return user
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token")

    def require_admin(user: Annotated[UserRecord, Depends(get_current_user)]) -> UserRecord:
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="Admin privileges required")
        return user

    async def require_admin_csrf(
        user: Annotated[UserRecord, Depends(require_csrf)],
    ) -> UserRecord:
        if not user.is_admin:
            raise HTTPException(status_code=403, detail="Admin privileges required")
        return user

    CurrentUser = Annotated[UserRecord, Depends(get_current_user)]
    CsrfUser = Annotated[UserRecord, Depends(require_csrf)]
    AdminUser = Annotated[UserRecord, Depends(require_admin)]
    AdminCsrfUser = Annotated[UserRecord, Depends(require_admin_csrf)]

    def dashboard_context(
        request: Request,
        user: UserRecord,
        *,
        flash: tuple[str, str] | None = None,
        probe_results: list[dict[str, Any]] | None = None,
        broker_orders: BrokerOrdersSnapshot | None = None,
        admin_flash: tuple[str, str] | None = None,
        account_flash: tuple[str, str] | None = None,
        activity_filters: ActivityFilterParams | None = None,
    ) -> dict[str, Any]:
        lang = _request_lang(request)
        fresh_user = services.ledger.get_user_by_id(user.id) or user
        session_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        csrf_token = create_csrf_token(session_token, services.secret)
        orders = services.ledger.list_orders(user_id=fresh_user.id, newest_first=True)
        act_filters = activity_filters or _parse_activity_filters(fresh_user)
        effective_user_id = act_filters.user_id if fresh_user.is_admin else fresh_user.id
        effective_system_only = act_filters.system_only if fresh_user.is_admin else False
        logs = services.ledger.list_audit_logs(
            user_id=effective_user_id,
            system_only=effective_system_only,
            level=act_filters.level,
            event=act_filters.event,
            query=act_filters.query,
            date_from=act_filters.date_from,
            date_to=act_filters.date_to,
            include_username_search=fresh_user.is_admin,
            limit=ACTIVITY_TABLE_LIMIT,
        )
        logs_total = services.ledger.count_audit_logs(
            user_id=effective_user_id,
            system_only=effective_system_only,
            level=act_filters.level,
            event=act_filters.event,
            query=act_filters.query,
            date_from=act_filters.date_from,
            date_to=act_filters.date_to,
            include_username_search=fresh_user.is_admin,
        )
        activity_events = services.ledger.list_audit_event_names(
            user_id=None if fresh_user.is_admin else fresh_user.id,
        )
        clock = check_clock_sync(services.settings.max_clock_drift_ms)
        broker_clock = services.ledger.get_broker_clock_status()
        now_t = now_tehran()
        now_u = now_utc()
        state_path = services.settings.user_storage_state_path(fresh_user.id)
        session_health = services.ledger.get_session_health(fresh_user.id)
        has_state = services.browser.has_storage_state(state_path)
        if not has_state and session_health["status"] == "unknown":
            session_health["status"] = "missing"
            session_health["detail"] = "storage_state.json not uploaded yet"

        session_health["status_display"] = translate_session_status(
            lang, session_health["status"]
        )
        session_health["detail_display"] = translate_known_detail(
            lang, session_health["detail"]
        )

        # `orders` is newest-first for display; countdown needs earliest due order.
        next_order = min(
            (
                o
                for o in orders
                if o.enabled and o.status in ("PENDING", "PREWARMING", "PREWARMED")
            ),
            key=lambda o: (o.execute_at_ms, o.id),
            default=None,
        )

        users_list: list[UserRecord] = []
        user_order_counts: dict[int, int] = {}
        user_sessions: dict[int, bool] = {}
        user_session_displays: dict[int, str] = {}
        if fresh_user.is_admin:
            users_list = services.ledger.list_users()
            user_order_counts = services.ledger.get_user_order_counts()
            for u in users_list:
                has_u_state = services.browser.has_storage_state(
                    services.settings.user_storage_state_path(u.id)
                )
                user_sessions[u.id] = has_u_state
                effective_status = u.session_status if has_u_state else (
                    "expired" if u.session_status == "expired" else "missing"
                )
                user_session_displays[u.id] = translate_session_status(lang, effective_status)

        activity_users = (
            [{"id": u.id, "username": u.username} for u in users_list]
            if fresh_user.is_admin
            else []
        )

        return {
            "request": request,
            "user": fresh_user,
            "csrf_token": csrf_token,
            "lang": lang,
            "dir": text_direction(lang),
            "t": get_translations(lang),
            "t_order_status": lambda status: translate_order_status(lang, status),
            "settings": services.settings,
            "orders": orders,
            "logs": logs,
            "logs_total": logs_total,
            "activity_filters": act_filters,
            "activity_events": activity_events,
            "activity_users": activity_users,
            "clock": clock,
            "clock_warning_display": (
                translate_known_detail(lang, clock.warning) if clock.warning else ""
            ),
            "clock_source_display": translate_known_detail(lang, clock.source),
            "broker_clock": broker_clock,
            "broker_clock_source_display": translate_known_detail(lang, broker_clock.source),
            "broker_clock_warning_display": (
                translate_known_detail(lang, broker_clock.warning)
                if broker_clock.warning
                else ""
            ),
            "now_tehran_str": format_tehran(now_t),
            "now_utc_str": now_u.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "server_epoch_ms": to_epoch_ms(now_t),
            "kill_switch": fresh_user.kill_switch,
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
            "broker_orders": broker_orders,
            "admin_flash": admin_flash,
            "account_flash": account_flash,
            "users_list": users_list,
            "user_order_counts": user_order_counts,
            "user_sessions": user_sessions,
            "user_session_displays": user_session_displays,
            "telegram_bot_configured": bool(services.settings.telegram_bot_token.strip()),
        }

    @app.exception_handler(HTTPException)
    async def auth_redirect_handler(request: Request, exc: HTTPException) -> Response:
        lang = _request_lang(request)
        detail = translate_http_detail(lang, str(exc.detail))
        wants_json = "application/json" in request.headers.get("accept", "").lower()
        if exc.status_code == 401 and not _is_htmx(request) and not wants_json:
            return RedirectResponse(url="/login", status_code=303)
        if _is_htmx(request):
            return HTMLResponse(
                f'<div class="toast toast--error" role="alert">{html_escape(detail)}</div>',
                status_code=exc.status_code,
            )
        return JSONResponse({"detail": detail}, status_code=exc.status_code)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/language")
    async def set_language(
        request: Request,
        lang: str = Form(...),
        csrf_token: str = Form(...),
    ) -> Response:
        req_lang = _request_lang(request)
        session_token = request.cookies.get(SESSION_COOKIE_NAME)
        authed_username = verify_session_token(session_token, services.secret)
        authed_user = (
            services.ledger.get_user_by_username(authed_username)
            if authed_username
            else None
        )
        is_authed = authed_user is not None and authed_user.enabled
        csrf_valid = (
            verify_csrf_token(csrf_token, session_token or "", services.secret)
            if is_authed
            else verify_csrf_token(csrf_token, "login", services.secret)
        )
        if not csrf_valid:
            raise HTTPException(
                status_code=403,
                detail=format_text(req_lang, "err_csrf"),
            )

        cleaned = lang.strip().lower()
        if cleaned not in SUPPORTED_LANGS:
            raise HTTPException(
                status_code=400,
                detail=format_text(req_lang, "lang_invalid"),
            )

        redirect_to = "/" if is_authed else "/login"
        resp = RedirectResponse(url=redirect_to, status_code=303)
        resp.set_cookie(
            key=LANG_COOKIE_NAME,
            value=cleaned,
            max_age=365 * 24 * 3600,
            httponly=True,
            samesite="lax",
            secure=services.settings.session_cookie_secure,
            path="/",
        )
        return resp

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        lang = _request_lang(request)
        token = request.cookies.get(SESSION_COOKIE_NAME)
        username = verify_session_token(token, services.secret)
        if username:
            existing = services.ledger.get_user_by_username(username)
            if existing is not None and existing.enabled:
                return RedirectResponse(url="/", status_code=303)
        login_csrf = create_csrf_token("login", services.secret)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf_token": login_csrf,
                "lang": lang,
                "dir": text_direction(lang),
                "t": get_translations(lang),
                "credentials_configured": services.ledger.has_configured_users(),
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
        lang = _request_lang(request)
        t = get_translations(lang)
        if not verify_csrf_token(csrf_token, "login", services.secret):
            raise HTTPException(status_code=403, detail=t["err_login_csrf"])

        if not services.ledger.has_configured_users():
            login_csrf = create_csrf_token("login", services.secret)
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "csrf_token": login_csrf,
                    "lang": lang,
                    "dir": text_direction(lang),
                    "t": t,
                    "credentials_configured": False,
                    "error": t["login_err_not_configured"],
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
                    "lang": lang,
                    "dir": text_direction(lang),
                    "t": t,
                    "credentials_configured": True,
                    "error": t["login_err_rate_limited"],
                },
                status_code=429,
            )

        db_user = services.ledger.get_user_by_username(username)
        pass_ok = verify_user_password(password, db_user.password_hash if db_user else None)
        if db_user is None or not pass_ok:
            services.rate_limiter.record_failure(rkey)
            login_csrf = create_csrf_token("login", services.secret)
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "csrf_token": login_csrf,
                    "lang": lang,
                    "dir": text_direction(lang),
                    "t": t,
                    "credentials_configured": True,
                    "error": t["login_err_invalid"],
                },
                status_code=401,
            )

        if not db_user.enabled:
            services.rate_limiter.record_failure(rkey)
            login_csrf = create_csrf_token("login", services.secret)
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "csrf_token": login_csrf,
                    "lang": lang,
                    "dir": text_direction(lang),
                    "t": t,
                    "credentials_configured": True,
                    "error": t["login_err_disabled"],
                },
                status_code=403,
            )

        services.rate_limiter.reset(rkey)
        session_cookie = create_session_token(db_user.username, services.secret)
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
    async def logout(user: CsrfUser) -> Response:
        _ = user
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, user: CurrentUser) -> Response:
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            dashboard_context(request, user),
        )

    @app.get("/partials/orders", response_class=HTMLResponse)
    async def partial_orders(request: Request, user: CurrentUser) -> Response:
        return templates.TemplateResponse(
            request,
            "partials/orders.html",
            dashboard_context(request, user),
        )

    @app.get("/partials/status", response_class=HTMLResponse)
    async def partial_status(request: Request, user: CurrentUser) -> Response:
        return templates.TemplateResponse(
            request,
            "partials/status.html",
            dashboard_context(request, user),
        )

    @app.get("/partials/logs", response_class=HTMLResponse)
    async def partial_logs(
        request: Request,
        user: CurrentUser,
        user_filter: Annotated[str, Query(alias="user")] = "",
        level: str = Query(""),
        event: str = Query(""),
        q: str = Query(""),
        date_from: str = Query(""),
        date_to: str = Query(""),
    ) -> Response:
        filters = _parse_activity_filters(
            user,
            user_param=user_filter,
            level=level,
            event=event,
            q=q,
            date_from=date_from,
            date_to=date_to,
        )
        return templates.TemplateResponse(
            request,
            "partials/logs.html",
            dashboard_context(request, user, activity_filters=filters),
        )

    @app.get("/partials/users", response_class=HTMLResponse)
    async def partial_users(request: Request, user: AdminUser) -> Response:
        return templates.TemplateResponse(
            request,
            "partials/users.html",
            dashboard_context(request, user),
        )

    @app.get("/partials/account", response_class=HTMLResponse)
    async def partial_account(request: Request, user: CurrentUser) -> Response:
        return templates.TemplateResponse(
            request,
            "partials/account.html",
            dashboard_context(request, user),
        )

    def _orders_or_redirect(
        request: Request,
        user: UserRecord,
        *,
        flash: tuple[str, str] | None = None,
        status_code: int = 200,
    ) -> Response:
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/orders.html",
                dashboard_context(request, user, flash=flash),
                status_code=status_code,
            )
        return RedirectResponse(url="/", status_code=303)

    def _users_or_redirect(
        request: Request,
        user: UserRecord,
        *,
        admin_flash: tuple[str, str] | None = None,
        status_code: int = 200,
    ) -> Response:
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/users.html",
                dashboard_context(request, user, admin_flash=admin_flash),
                status_code=status_code,
            )
        return RedirectResponse(url="/", status_code=303)

    def _account_or_redirect(
        request: Request,
        user: UserRecord,
        *,
        account_flash: tuple[str, str] | None = None,
        status_code: int = 200,
    ) -> Response:
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/account.html",
                dashboard_context(request, user, account_flash=account_flash),
                status_code=status_code,
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/kill-switch")
    async def toggle_kill_switch(
        request: Request,
        user: CsrfUser,
        action: str = Form(...),
    ) -> Response:
        lang = _request_lang(request)
        active = action == "activate"
        services.ledger.set_kill_switch(user.id, active)
        services.scheduler.notify_changed()
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status.html",
                dashboard_context(
                    request,
                    user,
                    flash=(
                        "warning" if active else "success",
                        format_text(
                            lang,
                            "flash_kill_activated" if active else "flash_kill_released",
                        ),
                    ),
                ),
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/orders")
    async def create_order(
        request: Request,
        user: CsrfUser,
        order_id: str = Form(""),
        symbol: str = Form(...),
        side: str = Form(...),
        quantity: int = Form(...),
        price: int = Form(...),
        execute_at: str = Form(...),
        max_total_value: str = Form(""),
        retry_max_attempts: str = Form(""),
        retry_window_ms: str = Form(""),
        retry_interval_ms: str = Form(""),
        dry_run: str | None = Form(None),
        enabled: str | None = Form(None),
        notes: str = Form(""),
    ) -> Response:
        lang = _request_lang(request)
        try:
            parsed_cap = int(max_total_value) if max_total_value.strip() else None
            parsed_attempts = int(retry_max_attempts) if retry_max_attempts.strip() else None
            parsed_window = int(retry_window_ms) if retry_window_ms.strip() else None
            parsed_interval = int(retry_interval_ms) if retry_interval_ms.strip() else None
            generated_order_id = not order_id.strip()
            order_in = OrderInput(
                order_id=order_id,
                symbol=symbol,
                side=side,  # type: ignore[arg-type]
                quantity=quantity,
                price=price,
                execute_at=execute_at,
                max_total_value=parsed_cap,
                retry_max_attempts=parsed_attempts,
                retry_window_ms=parsed_window,
                retry_interval_ms=parsed_interval,
                dry_run=dry_run is not None,
                enabled=enabled is not None,
                notes=notes,
            )
            if generated_order_id:
                while services.ledger.get_order(user.id, order_in.order_id) is not None:
                    order_in = order_in.model_copy(update={"order_id": generate_order_id()})
            outcome = services.ledger.create_or_update_order(
                user.id,
                order_in,
                default_max_order_value=services.settings.default_max_order_value,
                default_retry_max_attempts=services.settings.default_retry_max_attempts,
                default_retry_window_ms=services.settings.default_retry_window_ms,
                default_retry_interval_ms=services.settings.default_retry_interval_ms,
                min_symbol_order_interval_ms=services.settings.min_symbol_order_interval_ms,
                max_allowed_retry_attempts=services.settings.max_allowed_retry_attempts,
                max_allowed_retry_window_ms=services.settings.max_allowed_retry_window_ms,
            )
        except (ValidationError, ValueError) as exc:
            return _orders_or_redirect(
                request,
                user,
                flash=("error", format_text(lang, "flash_order_validation", exc=exc)),
                status_code=422,
            )

        if outcome == "skipped_locked":
            return _orders_or_redirect(
                request,
                user,
                flash=(
                    "error",
                    format_text(lang, "flash_order_locked", order_id=order_in.order_id),
                ),
                status_code=409,
            )

        services.ledger.add_audit_log(
            f"order_{outcome}_via_ui",
            user_id=user.id,
            order_key=order_in.order_id,
            details={"dry_run": order_in.dry_run, "enabled": order_in.enabled},
        )
        services.scheduler.notify_changed(user_id=user.id, order_key=order_in.order_id)
        outcome_label = format_text(
            lang, "outcome_inserted" if outcome == "inserted" else "outcome_updated"
        )
        nearby = (
            services.ledger.find_nearby_same_symbol_orders(
                user.id,
                order_in.symbol,
                to_epoch_ms(order_in.execute_at),
                services.settings.min_symbol_order_interval_ms,
                exclude_order_key=order_in.order_id,
            )
            if order_in.enabled and not order_in.dry_run
            else []
        )
        if nearby:
            flash = (
                "warning",
                format_text(
                    lang,
                    "flash_order_same_symbol_pacing",
                    order_id=order_in.order_id,
                    outcome=outcome_label,
                    symbol=order_in.symbol,
                    min_ms=services.settings.min_symbol_order_interval_ms,
                ),
            )
        else:
            flash = (
                "success",
                format_text(
                    lang,
                    "flash_order_outcome",
                    order_id=order_in.order_id,
                    outcome=outcome_label,
                ),
            )
        return _orders_or_redirect(request, user, flash=flash)

    @app.post("/orders/import")
    async def import_orders_upload(
        request: Request,
        orders_file: Annotated[UploadFile, File(...)],
        user: CsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        raw = await orders_file.read()
        if len(raw) > 1024 * 1024:
            return _orders_or_redirect(
                request,
                user,
                flash=("error", format_text(lang, "flash_yaml_too_large")),
                status_code=400,
            )
        try:
            data = yaml.safe_load(raw.decode("utf-8"))
            parsed = OrdersFile.model_validate(data or {"orders": []})
            summary = services.ledger.import_orders(
                user.id,
                parsed.orders,
                default_max_order_value=services.settings.default_max_order_value,
                default_retry_max_attempts=services.settings.default_retry_max_attempts,
                default_retry_window_ms=services.settings.default_retry_window_ms,
                default_retry_interval_ms=services.settings.default_retry_interval_ms,
                min_symbol_order_interval_ms=services.settings.min_symbol_order_interval_ms,
                max_allowed_retry_attempts=services.settings.max_allowed_retry_attempts,
                max_allowed_retry_window_ms=services.settings.max_allowed_retry_window_ms,
            )
        except Exception as exc:
            return _orders_or_redirect(
                request,
                user,
                flash=("error", format_text(lang, "flash_import_failed", exc=exc)),
                status_code=400,
            )

        for key in (*summary.inserted, *summary.updated):
            services.scheduler.notify_changed(user_id=user.id, order_key=key)
        services.scheduler.notify_changed()

        conflicts = 0
        for item in parsed.orders:
            if item.enabled and not item.dry_run:
                nearby = services.ledger.find_nearby_same_symbol_orders(
                    user.id,
                    item.symbol,
                    to_epoch_ms(item.execute_at),
                    services.settings.min_symbol_order_interval_ms,
                    exclude_order_key=item.order_id,
                )
                if nearby:
                    conflicts += 1

        if conflicts:
            msg = format_text(
                lang,
                "flash_import_pacing_warn",
                inserted=len(summary.inserted),
                updated=len(summary.updated),
                skipped=len(summary.skipped_locked),
                conflicts=conflicts,
                min_ms=services.settings.min_symbol_order_interval_ms,
            )
            return _orders_or_redirect(request, user, flash=("warning", msg))

        msg = format_text(
            lang,
            "flash_import_ok",
            inserted=len(summary.inserted),
            updated=len(summary.updated),
            skipped=len(summary.skipped_locked),
        )
        return _orders_or_redirect(request, user, flash=("success", msg))

    @app.get("/orders/export")
    async def export_orders(user: CurrentUser) -> Response:
        orders = services.ledger.list_orders(user_id=user.id)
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
                    "retry_max_attempts": o.retry_max_attempts,
                    "retry_window_ms": o.retry_window_ms,
                    "retry_interval_ms": o.retry_interval_ms,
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
            headers={
                "Content-Disposition": f'attachment; filename="orders-{user.username}.yaml"'
            },
        )

    @app.get("/activity/export")
    async def export_activity(
        admin_user: AdminUser,
        user_filter: Annotated[str, Query(alias="user")] = "",
        level: str = Query(""),
        event: str = Query(""),
        q: str = Query(""),
        date_from: str = Query(""),
        date_to: str = Query(""),
    ) -> Response:
        """All users' audit rows (optionally filtered). Non-admins are rejected before any read."""
        filters = _parse_activity_filters(
            admin_user,
            user_param=user_filter,
            level=level,
            event=event,
            q=q,
            date_from=date_from,
            date_to=date_to,
        )
        logs = services.ledger.list_audit_logs(
            user_id=filters.user_id,
            system_only=filters.system_only,
            level=filters.level,
            event=filters.event,
            query=filters.query,
            date_from=filters.date_from,
            date_to=filters.date_to,
            include_username_search=True,
            limit=None,
        )
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "user_id",
                "username",
                "created_at",
                "level",
                "event",
                "order_key",
                "details_json",
            ]
        )
        for log in reversed(logs):
            writer.writerow(
                [
                    "" if log.user_id is None else log.user_id,
                    log.username or "",
                    log.created_at,
                    log.level,
                    log.event,
                    log.order_key or "",
                    log.details_json or "",
                ]
            )
        return Response(
            content="\ufeff" + buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="activity.csv"'},
        )

    @app.post("/orders/{order_key}/toggle-enabled")
    async def toggle_enabled(
        request: Request,
        order_key: str,
        user: CsrfUser,
    ) -> Response:
        services.ledger.toggle_order_enabled(user.id, order_key)
        services.scheduler.notify_changed(user_id=user.id, order_key=order_key)
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/toggle-dry-run")
    async def toggle_dry_run(
        request: Request,
        order_key: str,
        user: CsrfUser,
    ) -> Response:
        services.ledger.toggle_order_dry_run(user.id, order_key)
        services.scheduler.notify_changed(user_id=user.id, order_key=order_key)
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/cancel")
    async def cancel_order(
        request: Request,
        order_key: str,
        user: CsrfUser,
    ) -> Response:
        services.ledger.cancel_order(
            user.id, order_key, reason=f"Cancelled via dashboard by {user.username}"
        )
        services.scheduler.notify_changed(user_id=user.id, order_key=order_key)
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/reset")
    async def reset_order(
        request: Request,
        order_key: str,
        user: CsrfUser,
    ) -> Response:
        services.ledger.reset_failed_or_cancelled(user.id, order_key)
        services.scheduler.notify_changed(user_id=user.id, order_key=order_key)
        return _orders_or_redirect(request, user)

    @app.post("/orders/{order_key}/delete")
    async def delete_order(
        request: Request,
        order_key: str,
        user: CsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        ok = services.ledger.delete_order(user.id, order_key)
        services.scheduler.notify_changed(user_id=user.id, order_key=order_key)
        if not ok:
            return _orders_or_redirect(
                request,
                user,
                flash=("error", format_text(lang, "flash_delete_locked", order_key=order_key)),
                status_code=409,
            )
        return _orders_or_redirect(request, user)

    @app.post("/session/interactive/start")
    async def start_interactive_login(user: CsrfUser, request: Request) -> Response:
        lang = _request_lang(request)
        try:
            ticket = await services.interactive_login.reserve_session(user)
        except InteractiveLoginConflictError as exc:
            err_key = f"interactive_err_{exc.code}"
            msg = (
                format_text(lang, err_key)
                if err_key in get_translations(lang)
                else exc.message
            )
            return JSONResponse({"detail": msg, "code": exc.code}, status_code=409)

        return JSONResponse(
            {
                "session_id": ticket.session_id,
                "ws_path": (
                    f"/ws/session/interactive/{ticket.session_id}?ticket={ticket.ticket}"
                ),
                "timeout_seconds": ticket.timeout_seconds,
                "idle_seconds": ticket.idle_seconds,
            }
        )

    @app.post("/session/interactive/cancel")
    async def cancel_interactive_login(user: CsrfUser) -> dict[str, bool]:
        cancelled = await services.interactive_login.cancel_user_session(user.id)
        return {"cancelled": cancelled}

    @app.websocket("/ws/session/interactive/{session_id}")
    async def interactive_login_ws(
        websocket: WebSocket,
        session_id: str,
        ticket: str = Query(""),
    ) -> None:
        origin = websocket.headers.get("origin")
        if origin:
            origin_host = (urlparse(origin).netloc or "").lower()
            allowed_hosts = {
                (websocket.headers.get("host") or "").lower(),
                (websocket.headers.get("x-forwarded-host") or "").lower(),
            } - {""}
            if not origin_host or origin_host not in allowed_hosts:
                await websocket.close(code=4403)
                return

        token = websocket.cookies.get(SESSION_COOKIE_NAME)
        username = verify_session_token(token, services.secret)
        user = services.ledger.get_user_by_username(username) if username else None
        if user is None or not user.enabled:
            await websocket.close(code=4401)
            return

        session = await services.interactive_login.claim_ws_session(
            session_id, ticket, user.id
        )
        if session is None:
            await websocket.close(code=4403)
            return

        await websocket.accept()
        await services.interactive_login.run_websocket_session(websocket, session)

    @app.post("/session/upload")
    async def upload_storage_state(
        request: Request,
        state_file: Annotated[UploadFile, File(...)],
        user: CsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        raw = await state_file.read()
        state_path = services.settings.user_storage_state_path(user.id)
        try:
            parsed = save_storage_state_atomic(state_path, raw)
            await services.browser.reset_session(state_path)
            services.scheduler.invalidate_user_session_cache(user.id)
            services.ledger.set_session_health(
                user.id,
                "unknown",
                f"Uploaded storage_state.json ({len(parsed['cookies'])} cookies); click Verify.",
            )
            services.ledger.add_audit_log(
                "storage_state_uploaded",
                user_id=user.id,
                details={"cookies": len(parsed["cookies"]), "by": user.username},
            )
            flash = (
                "success",
                format_text(lang, "flash_state_uploaded", cookies=len(parsed["cookies"])),
            )
            code = 200
        except Exception as exc:
            flash = ("error", format_text(lang, "flash_state_invalid", exc=exc))
            code = 400

        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status.html",
                dashboard_context(request, user, flash=flash),
                status_code=code,
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/session/check")
    async def check_session_route(
        request: Request,
        user: CsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        try:
            res = await services.scheduler.check_session_now(user.id)
            flash = (
                "success" if res.authenticated else "warning",
                format_text(
                    lang,
                    "flash_session_result",
                    status=translate_session_status(lang, res.status),
                    detail=translate_known_detail(lang, res.detail),
                ),
            )
        except Exception as exc:
            services.ledger.set_session_health(user.id, "expired", str(exc))
            flash = ("error", format_text(lang, "flash_session_failed", exc=exc))

        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status.html",
                dashboard_context(request, user, flash=flash),
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/session/logout")
    async def logout_easytrader_session(request: Request, user: CsrfUser) -> Response:
        """Drop this user's EasyTrader cookies, browser context, and login flag."""
        lang = _request_lang(request)
        await services.interactive_login.cancel_user_session(user.id)
        state_path = services.settings.user_storage_state_path(user.id)
        await services.browser.reset_session(state_path)
        with suppress(OSError):
            state_path.unlink(missing_ok=True)
        services.scheduler.invalidate_user_session_cache(user.id)
        services.ledger.set_session_health(user.id, "missing", "Logged out of EasyTrader")
        services.ledger.add_audit_log(
            "easytrader_session_logged_out",
            user_id=user.id,
            details={"by": user.username},
        )
        flash = ("success", format_text(lang, "flash_session_logged_out"))
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status.html",
                dashboard_context(request, user, flash=flash),
            )
        return RedirectResponse(url="/#session", status_code=303)

    @app.post("/diagnostics/broker-clock")
    async def probe_broker_clock_route(
        request: Request,
        user: CsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        status = await services.scheduler.probe_broker_clock(precise=True)
        services.ledger.add_audit_log(
            "broker_clock_probed",
            user_id=user.id,
            level="INFO" if status.offset_ms is not None else "WARNING",
            details={
                "source": status.source,
                "offset_ms": status.offset_ms,
                "rtt_ms": status.rtt_ms,
                "checked_at": status.checked_at,
                "warning": status.warning,
            },
        )
        if status.offset_ms is not None and status.rtt_ms is not None:
            flash = (
                "success",
                format_text(
                    lang,
                    "flash_broker_clock_ok",
                    offset=status.offset_ms,
                    rtt=status.rtt_ms,
                    source=translate_known_detail(lang, status.source),
                ),
            )
        else:
            flash = (
                "warning",
                format_text(
                    lang,
                    "flash_broker_clock_fail",
                    warning=translate_known_detail(lang, status.warning or "unavailable"),
                ),
            )
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status.html",
                dashboard_context(request, user, flash=flash),
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/diagnostics/open-click-mode")
    async def set_open_click_mode_route(
        request: Request,
        user: AdminCsrfUser,
        open_click_mode: str = Form(""),
    ) -> Response:
        """Persist the opening-click strategy for the next planned open."""
        lang = _request_lang(request)
        mode = _parse_open_click_mode(open_click_mode)
        if mode is None:
            flash: tuple[str, str] = ("error", format_text(lang, "flash_open_click_invalid"))
            status_code = 422
        else:
            lead_enabled = (
                False if mode == "single" else services.settings.open_click_lead_enabled
            )
            services.ledger.set_runtime_execution_settings(
                open_click_mode=mode,
                compensate_broker_clock_offset=services.settings.compensate_broker_clock_offset,
                open_click_lead_enabled=lead_enabled,
            )
            services.settings.open_click_mode = mode
            services.settings.open_click_lead_enabled = lead_enabled
            services.scheduler.notify_changed()
            services.ledger.add_audit_log(
                "open_click_mode_changed",
                user_id=user.id,
                details={"open_click_mode": mode, "open_click_lead_enabled": lead_enabled},
            )
            flash = (
                "success",
                format_text(
                    lang,
                    "flash_open_click_saved",
                    mode=get_translations(lang)[f"open_click_{mode}"],
                ),
            )
            status_code = 200
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status.html",
                dashboard_context(request, user, flash=flash),
                status_code=status_code,
            )
        return RedirectResponse(url="/#diag", status_code=303)

    @app.post("/diagnostics/execution-settings")
    async def update_execution_settings_route(
        request: Request,
        user: AdminCsrfUser,
        open_click_mode: str | None = Form(None),
        compensate_broker_clock_offset: str | None = Form(None),
        open_click_lead_enabled: str | None = Form(None),
        open_click_lead_safety_margin_ms: str | None = Form(None),
        open_click_lead_estimator: str | None = Form(None),
        open_click_lead_include_one_way: str | None = Form(None),
        open_target_bias_ms: str | None = Form(None),
    ) -> Response:
        """Persist runtime execution timing controls."""
        lang = _request_lang(request)
        if open_click_mode is None:
            chosen_mode: OpenClickMode = services.settings.open_click_mode
        else:
            parsed_mode = _parse_open_click_mode(open_click_mode)
            if parsed_mode is None:
                flash = ("error", format_text(lang, "flash_exec_mode_invalid"))
                if _is_htmx(request):
                    return templates.TemplateResponse(
                        request,
                        "partials/status.html",
                        dashboard_context(request, user, flash=flash),
                        status_code=422,
                    )
                return RedirectResponse(url="/#diag", status_code=303)
            chosen_mode = parsed_mode

        if compensate_broker_clock_offset is None:
            comp = services.settings.compensate_broker_clock_offset
        else:
            comp = compensate_broker_clock_offset.strip().lower() in (
                "true",
                "1",
                "on",
                "yes",
            )
        explicit_lead_requested: bool | None = None
        if open_click_lead_enabled is None:
            lead_enabled = services.settings.open_click_lead_enabled
        else:
            explicit_lead_requested = open_click_lead_enabled.strip().lower() in (
                "true",
                "1",
                "on",
                "yes",
            )
            lead_enabled = explicit_lead_requested

        if explicit_lead_requested is True and chosen_mode == "single":
            services.settings.open_click_lead_enabled = False
            flash = ("error", format_text(lang, "flash_click_lead_requires_in_page"))
            if _is_htmx(request):
                return templates.TemplateResponse(
                    request,
                    "partials/status.html",
                    dashboard_context(request, user, flash=flash),
                    status_code=422,
                )
            return RedirectResponse(url="/#diag", status_code=303)

        if chosen_mode == "single":
            lead_enabled = False

        if open_click_lead_safety_margin_ms is None:
            margin_ms = services.settings.open_click_lead_safety_margin_ms
        else:
            try:
                margin_ms = int(open_click_lead_safety_margin_ms.strip())
            except ValueError:
                margin_ms = -1
            if not (0 <= margin_ms <= 200):
                flash = ("error", format_text(lang, "flash_exec_margin_invalid"))
                if _is_htmx(request):
                    return templates.TemplateResponse(
                        request,
                        "partials/status.html",
                        dashboard_context(request, user, flash=flash),
                        status_code=422,
                    )
                return RedirectResponse(url="/#diag", status_code=303)

        if open_click_lead_estimator is None:
            chosen_estimator = services.settings.open_click_lead_estimator
        else:
            est_clean = open_click_lead_estimator.strip().lower()
            if est_clean not in ("min", "median"):
                flash = ("error", format_text(lang, "flash_exec_estimator_invalid"))
                if _is_htmx(request):
                    return templates.TemplateResponse(
                        request,
                        "partials/status.html",
                        dashboard_context(request, user, flash=flash),
                        status_code=422,
                    )
                return RedirectResponse(url="/#diag", status_code=303)
            chosen_estimator = est_clean  # type: ignore[assignment]

        if open_click_lead_include_one_way is None:
            include_one_way = services.settings.open_click_lead_include_one_way
        else:
            include_one_way = open_click_lead_include_one_way.strip().lower() in (
                "true",
                "1",
                "on",
                "yes",
            )

        if open_target_bias_ms is None:
            target_bias_ms = services.settings.open_target_bias_ms
        else:
            parsed_bias: int | None
            try:
                parsed_bias = int(open_target_bias_ms.strip())
            except ValueError:
                parsed_bias = None
            if parsed_bias is None or not (-200 <= parsed_bias <= 200):
                flash = ("error", format_text(lang, "flash_exec_bias_invalid"))
                if _is_htmx(request):
                    return templates.TemplateResponse(
                        request,
                        "partials/status.html",
                        dashboard_context(request, user, flash=flash),
                        status_code=422,
                    )
                return RedirectResponse(url="/#diag", status_code=303)
            target_bias_ms = parsed_bias

        services.ledger.set_runtime_execution_settings(
            open_click_mode=chosen_mode,
            compensate_broker_clock_offset=comp,
            open_click_lead_enabled=lead_enabled,
            open_click_lead_safety_margin_ms=margin_ms,
            open_click_lead_estimator=chosen_estimator,
            open_click_lead_include_one_way=include_one_way,
            open_target_bias_ms=target_bias_ms,
        )
        services.settings.open_click_mode = chosen_mode
        services.settings.compensate_broker_clock_offset = comp
        services.settings.open_click_lead_enabled = lead_enabled
        services.settings.open_click_lead_safety_margin_ms = margin_ms
        services.settings.open_click_lead_estimator = chosen_estimator
        services.settings.open_click_lead_include_one_way = include_one_way
        services.settings.open_target_bias_ms = target_bias_ms
        services.scheduler.notify_changed()
        services.ledger.add_audit_log(
            "execution_settings_updated",
            user_id=user.id,
            level="INFO",
            details={
                "by": user.username,
                "open_click_mode": chosen_mode,
                "compensate_broker_clock_offset": comp,
                "open_click_lead_enabled": lead_enabled,
                "open_click_lead_safety_margin_ms": margin_ms,
                "open_click_lead_estimator": chosen_estimator,
                "open_click_lead_include_one_way": include_one_way,
                "open_target_bias_ms": target_bias_ms,
            },
        )
        flash = ("success", format_text(lang, "flash_exec_settings_saved"))
        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/status.html",
                dashboard_context(request, user, flash=flash),
                status_code=200,
            )
        return RedirectResponse(url="/#diag", status_code=303)

    @app.post("/diagnostics/selectors")
    async def verify_selectors_route(
        request: Request,
        user: CsrfUser,
        symbol: str = Form(""),
    ) -> Response:
        lang = _request_lang(request)
        state_path = services.settings.user_storage_state_path(user.id)
        if not services.browser.has_storage_state(state_path):
            probes = [{"group": "error", "matched_selector": None, "count": 0}]
            flash = ("warning", format_text(lang, "flash_sel_need_state"))
        else:
            try:
                async with services.browser.page_lease(
                    storage_state_path=state_path, close_immediately=True
                ) as page:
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
                flash = ("success", format_text(lang, "flash_sel_done"))
            except Exception as exc:
                probes = [{"group": "error", "matched_selector": str(exc), "count": 0}]
                flash = ("error", format_text(lang, "flash_sel_failed", exc=exc))

        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/probes.html",
                dashboard_context(request, user, flash=flash, probe_results=probes),
            )
        return RedirectResponse(url="/", status_code=303)

    @app.post("/orders/broker-status")
    async def broker_orders_route(
        request: Request,
        user: CsrfUser,
        symbol: str = Form(""),
        include_queue: bool = Form(True),
    ) -> Response:
        lang = _request_lang(request)
        state_path = services.settings.user_storage_state_path(user.id)
        snapshot: BrokerOrdersSnapshot | None = None
        if not services.browser.has_storage_state(state_path):
            flash = ("warning", format_text(lang, "flash_broker_orders_need_state"))
        else:
            try:
                snapshot = await services.scheduler.fetch_broker_orders_now(
                    user.id,
                    symbol=symbol.strip() or None,
                    include_queue=include_queue,
                )
            except BrokerOrdersBusyError:
                flash = ("warning", format_text(lang, "flash_broker_orders_busy"))
            except Exception as exc:
                flash = ("error", format_text(lang, "flash_broker_orders_failed", exc=exc))
            else:
                if not snapshot.authenticated:
                    flash = ("warning", format_text(lang, "flash_broker_orders_expired"))
                else:
                    flash = (
                        "success",
                        format_text(lang, "flash_broker_orders_ok", count=len(snapshot.orders)),
                    )

        if _is_htmx(request):
            return templates.TemplateResponse(
                request,
                "partials/broker_orders.html",
                dashboard_context(request, user, flash=flash, broker_orders=snapshot),
            )
        return RedirectResponse(url="/#orders", status_code=303)

    @app.get("/artifacts/{filename}")
    async def get_artifact(filename: str, user: CurrentUser) -> Response:
        if not SAFE_ARTIFACT_RE.match(filename):
            raise HTTPException(status_code=400, detail="Invalid artifact filename")

        owner_match = ARTIFACT_OWNER_RE.match(filename)
        if owner_match:
            owner_id = int(owner_match.group(1))
            if owner_id != user.id:
                raise HTTPException(status_code=403, detail="Artifact belongs to another user")
        elif not services.ledger.user_owns_artifact(user.id, filename) and not user.is_admin:
            raise HTTPException(status_code=403, detail="Artifact access denied")

        base_dir = services.settings.artifacts_dir.resolve()
        target = (base_dir / filename).resolve()
        if target.parent != base_dir or not target.is_file():
            raise HTTPException(status_code=404, detail="Artifact not found")
        return FileResponse(target, media_type="image/png")

    # ------------------------------------------------------------------
    # Self-Service Account Settings
    # ------------------------------------------------------------------

    @app.post("/account/telegram")
    async def update_own_telegram(
        request: Request,
        user: CsrfUser,
        telegram_chat_id: str = Form(""),
    ) -> Response:
        lang = _request_lang(request)
        try:
            updated = services.ledger.update_user_telegram(user.id, telegram_chat_id)
            services.ledger.add_audit_log(
                "account_telegram_updated",
                user_id=user.id,
                details={"configured": bool(updated and updated.telegram_chat_id)},
            )
            flash = (
                "success",
                format_text(
                    lang,
                    "flash_tg_saved"
                    if (updated and updated.telegram_chat_id)
                    else "flash_tg_cleared",
                ),
            )
            return _account_or_redirect(request, updated or user, account_flash=flash)
        except ValueError as exc:
            return _account_or_redirect(
                request, user, account_flash=("error", str(exc)), status_code=422
            )

    @app.post("/account/password")
    async def change_own_password(
        request: Request,
        user: CsrfUser,
        current_password: str = Form(...),
        new_password: str = Form(...),
        confirm_password: str = Form(...),
    ) -> Response:
        lang = _request_lang(request)
        if not verify_user_password(current_password, user.password_hash):
            return _account_or_redirect(
                request,
                user,
                account_flash=("error", format_text(lang, "flash_cur_pw_wrong")),
                status_code=400,
            )
        if new_password != confirm_password:
            return _account_or_redirect(
                request,
                user,
                account_flash=("error", format_text(lang, "flash_pw_mismatch")),
                status_code=422,
            )
        try:
            new_hash = hash_password(new_password)
        except ValueError as exc:
            return _account_or_redirect(
                request, user, account_flash=("error", str(exc)), status_code=422
            )

        updated = services.ledger.update_user_password(user.id, new_hash)
        services.ledger.add_audit_log("account_password_changed", user_id=user.id)
        return _account_or_redirect(
            request,
            updated or user,
            account_flash=("success", format_text(lang, "flash_pw_updated")),
        )

    # ------------------------------------------------------------------
    # Admin User Management
    # ------------------------------------------------------------------

    @app.post("/admin/users")
    async def admin_create_user(
        request: Request,
        user: AdminCsrfUser,
        username: str = Form(...),
        password: str = Form(...),
        role: str = Form("user"),
        telegram_chat_id: str = Form(""),
    ) -> Response:
        lang = _request_lang(request)
        if role not in ("admin", "user"):
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_role_invalid")),
                status_code=422,
            )
        chosen_role: UserRole = "admin" if role == "admin" else "user"
        try:
            pw_hash = hash_password(password)
            created = services.ledger.create_user(
                username,
                pw_hash,
                role=chosen_role,
                telegram_chat_id=telegram_chat_id,
            )
        except ValueError as exc:
            code = 409 if "already exists" in str(exc) else 422
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", str(exc)),
                status_code=code,
            )

        services.ledger.add_audit_log(
            "admin_user_created",
            user_id=user.id,
            details={"created_user": created.username, "role": created.role},
        )
        return _users_or_redirect(
            request,
            user,
            admin_flash=(
                "success",
                format_text(
                    lang,
                    "flash_user_created",
                    username=created.username,
                    role=created.role,
                ),
            ),
        )

    @app.post("/admin/users/{target_user_id}/toggle-enabled")
    async def admin_toggle_user_enabled(
        request: Request,
        target_user_id: int,
        user: AdminCsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        target = services.ledger.get_user_by_id(target_user_id)
        if target is None:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_user_not_found")),
                status_code=404,
            )
        if target.id == user.id:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_self_disable")),
                status_code=400,
            )
        new_enabled = not target.enabled
        if not new_enabled and target.is_admin and services.ledger.count_enabled_admins() <= 1:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_last_admin_disable")),
                status_code=409,
            )
        services.ledger.set_user_enabled(target.id, new_enabled)
        services.ledger.add_audit_log(
            "admin_user_toggled_enabled",
            user_id=user.id,
            details={"target_user": target.username, "enabled": new_enabled},
        )
        services.scheduler.notify_changed()
        return _users_or_redirect(
            request,
            user,
            admin_flash=(
                "success",
                format_text(
                    lang,
                    "flash_user_toggled_enabled"
                    if new_enabled
                    else "flash_user_toggled_disabled",
                    username=target.username,
                ),
            ),
        )

    @app.post("/admin/users/{target_user_id}/toggle-role")
    async def admin_toggle_user_role(
        request: Request,
        target_user_id: int,
        user: AdminCsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        target = services.ledger.get_user_by_id(target_user_id)
        if target is None:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_user_not_found")),
                status_code=404,
            )
        if target.id == user.id:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_self_role")),
                status_code=400,
            )
        new_role: UserRole = "user" if target.is_admin else "admin"
        if (
            target.is_admin
            and target.enabled
            and services.ledger.count_enabled_admins() <= 1
        ):
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_last_admin_role")),
                status_code=409,
            )
        services.ledger.set_user_role(target.id, new_role)
        services.ledger.add_audit_log(
            "admin_user_role_changed",
            user_id=user.id,
            details={"target_user": target.username, "role": new_role},
        )
        return _users_or_redirect(
            request,
            user,
            admin_flash=(
                "success",
                format_text(
                    lang, "flash_role_changed", username=target.username, role=new_role
                ),
            ),
        )

    @app.post("/admin/users/{target_user_id}/reset-password")
    async def admin_reset_user_password(
        request: Request,
        target_user_id: int,
        user: AdminCsrfUser,
        new_password: str = Form(...),
    ) -> Response:
        lang = _request_lang(request)
        target = services.ledger.get_user_by_id(target_user_id)
        if target is None:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_user_not_found")),
                status_code=404,
            )
        try:
            pw_hash = hash_password(new_password)
        except ValueError as exc:
            return _users_or_redirect(
                request, user, admin_flash=("error", str(exc)), status_code=422
            )
        services.ledger.update_user_password(target.id, pw_hash)
        services.ledger.add_audit_log(
            "admin_password_reset",
            user_id=user.id,
            details={"target_user": target.username},
        )
        return _users_or_redirect(
            request,
            user,
            admin_flash=(
                "success",
                format_text(lang, "flash_pw_reset", username=target.username),
            ),
        )

    @app.post("/admin/users/{target_user_id}/delete")
    async def admin_delete_user(
        request: Request,
        target_user_id: int,
        user: AdminCsrfUser,
    ) -> Response:
        lang = _request_lang(request)
        target = services.ledger.get_user_by_id(target_user_id)
        if target is None:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_user_not_found")),
                status_code=404,
            )
        if target.id == user.id:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_self_delete")),
                status_code=400,
            )
        if target.is_admin and target.enabled and services.ledger.count_enabled_admins() <= 1:
            return _users_or_redirect(
                request,
                user,
                admin_flash=("error", format_text(lang, "flash_last_admin_delete")),
                status_code=409,
            )
        deleted = services.ledger.delete_user(target.id)
        if not deleted:
            return _users_or_redirect(
                request,
                user,
                admin_flash=(
                    "error",
                    format_text(
                        lang, "flash_user_delete_locked", username=target.username
                    ),
                ),
                status_code=409,
            )

        state_path = services.settings.user_storage_state_path(target.id)
        await services.browser.reset_session(state_path)
        with suppress(OSError):
            state_path.unlink(missing_ok=True)
        services.ledger.add_audit_log(
            "admin_user_deleted",
            user_id=user.id,
            details={"deleted_user": target.username},
        )
        services.scheduler.notify_changed()
        return _users_or_redirect(
            request,
            user,
            admin_flash=(
                "success",
                format_text(lang, "flash_user_deleted", username=target.username),
            ),
        )

    return app
