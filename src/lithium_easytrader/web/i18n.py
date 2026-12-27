"""Bilingual (English / Persian) translation catalog and formatting helpers for the Web UI."""
# ruff: noqa: E501

from __future__ import annotations

from typing import Any, Literal

from .ui_text import ui_catalog

LangCode = Literal["en", "fa"]
SUPPORTED_LANGS: tuple[LangCode, ...] = ("en", "fa")
DEFAULT_LANG: LangCode = "en"

# Server-side messages (flash banners, HTTP errors). UI copy lives in ui_text.py.
TRANSLATIONS: dict[LangCode, dict[str, str]] = {
    "en": {
        "err_csrf": "Invalid or missing CSRF token",
        "err_login_csrf": "Invalid login form token",
        "flash_broker_clock_fail": "Broker clock probe unavailable: {warning}",
        "flash_broker_clock_ok": "Broker clock offset: {offset:+.1f} ms (RTT {rtt:.1f} ms, {source}).",
        "flash_broker_orders_busy": "A scheduled order is active or entering pre-warm. Try again shortly.",
        "flash_broker_orders_expired": "EasyTrader session expired — sign in again.",
        "flash_broker_orders_failed": "EasyTrader order check failed: {exc}",
        "flash_broker_orders_need_state": "Sign in to EasyTrader or upload storage_state.json before checking live orders.",
        "flash_broker_orders_ok": "Loaded {count} open order(s) from EasyTrader (read-only).",
        "flash_click_lead_requires_in_page": "Pre-open click lead requires an in-page or direct API mode (in_page, in_page_fetch, or direct_http).",
        "flash_cur_pw_wrong": "Current password is incorrect.",
        "flash_delete_locked": "Cannot delete locked order {order_key!r}.",
        "flash_exec_bias_invalid": "Open target arrival bias must be between -200 and +200 ms.",
        "flash_exec_estimator_invalid": "Click lead estimator must be min or median.",
        "flash_exec_margin_invalid": "Click lead safety margin must be between 0 and 200 ms.",
        "flash_exec_mode_invalid": "Invalid open click mode.",
        "flash_exec_settings_saved": "Execution timing settings saved and applied.",
        "flash_import_failed": "Import failed: {exc}",
        "flash_import_ok": "Imported: {inserted} inserted, {updated} updated, {skipped} skipped (locked).",
        "flash_import_pacing_warn": "Imported: {inserted} inserted, {updated} updated, {skipped} skipped (locked). Note: {conflicts} order(s) overlap within {min_ms} ms on the same symbol and will auto-space.",
        "flash_kill_activated": "Kill switch ACTIVATED — all live/pending execution paused.",
        "flash_kill_released": "Kill switch released.",
        "flash_last_admin_delete": "Cannot delete the last active admin account.",
        "flash_last_admin_disable": "Cannot disable the last active admin account.",
        "flash_last_admin_role": "Cannot demote the last active admin account.",
        "flash_open_click_invalid": "Open click mode must be in_page, in_page_fetch, direct_http, or single.",
        "flash_open_click_saved": "Open click mode set to {mode}. The next open uses it.",
        "flash_order_locked": "Order {order_id!r} is locked in a completed/active state; use a new order_id instead.",
        "flash_order_outcome": "Order {order_id!r} {outcome}.",
        "flash_order_same_symbol_pacing": "Order {order_id!r} {outcome}. Note: another active order on {symbol} is within {min_ms} ms; live clicks will auto-space by ≥{min_ms} ms (SEO 300ms rule).",
        "flash_order_validation": "Order validation error: {exc}",
        "flash_pw_mismatch": "New passwords do not match.",
        "flash_pw_reset": "Reset password for {username!r}.",
        "flash_pw_updated": "Your dashboard password has been updated.",
        "flash_role_changed": "Changed {username!r} role to {role}.",
        "flash_role_invalid": "Role must be 'user' or 'admin'.",
        "flash_sel_done": "Selector verification complete (read-only).",
        "flash_sel_failed": "Selector check failed: {exc}",
        "flash_sel_need_state": "Upload storage_state.json before verifying EasyTrader selectors.",
        "flash_self_delete": "You cannot delete your own signed-in account.",
        "flash_self_disable": "You cannot disable your own signed-in account.",
        "flash_self_role": "You cannot change your own role while signed in.",
        "flash_session_failed": "Session check failed: {exc}",
        "flash_session_logged_out": "Logged off EasyTrader. Sign in again before the next order.",
        "flash_session_result": "Session {status}: {detail}",
        "flash_state_invalid": "Invalid storage_state.json: {exc}",
        "flash_state_uploaded": "Uploaded storage_state.json ({cookies} cookies).",
        "flash_tg_cleared": "Cleared your personal Telegram Chat ID (will use global default if set).",
        "flash_tg_saved": "Saved your Telegram Chat ID.",
        "flash_user_created": "Created user {username!r} ({role}).",
        "flash_user_delete_locked": "Cannot delete {username!r}: user has submitted/in-flight/unknown orders. Disable the account instead.",
        "flash_user_deleted": "Deleted user {username!r}.",
        "flash_user_not_found": "User not found.",
        "flash_user_toggled_disabled": "User {username!r} disabled.",
        "flash_user_toggled_enabled": "User {username!r} enabled.",
        "flash_yaml_too_large": "YAML file exceeds 1 MB limit",
        "interactive_err_already_active_other": "Another user is currently logging into EasyTrader. Please try again in a minute.",
        "interactive_err_scheduler_busy": "A scheduled order is active or entering pre-warm. Try again shortly.",
        "interactive_err_start_failed": "Could not start interactive login session.",
        "lang_invalid": "Unsupported language selection.",
        "login_err_disabled": "This account is disabled. Contact an administrator.",
        "login_err_invalid": "Invalid username or password.",
        "login_err_not_configured": "Dashboard password is not configured in .env.",
        "login_err_rate_limited": "Too many failed attempts. Try again in a few minutes.",
        "outcome_inserted": "inserted",
        "outcome_updated": "updated",
    },
    "fa": {
        "err_csrf": "نشست امنیتی نامعتبر است؛ صفحه را بازخوانی کنید",
        "err_login_csrf": "توکن فرم ورود نامعتبر است؛ دوباره تلاش کنید",
        "flash_broker_clock_fail": "بررسی ساعت کارگزاری ناموفق بود: {warning}",
        "flash_broker_clock_ok": "اختلاف ساعت کارگزاری: {offset:+.1f} میلی‌ثانیه (RTT {rtt:.1f} ms، {source}).",
        "flash_broker_orders_busy": "یک سفارش زمان‌بندی‌شده در حال آماده‌سازی یا اجراست؛ چند لحظه دیگر تلاش کنید.",
        "flash_broker_orders_expired": "نشست ایزی‌تریدر منقضی شده است؛ دوباره وارد شوید.",
        "flash_broker_orders_failed": "بررسی سفارش‌های ایزی‌تریدر ناموفق بود: {exc}",
        "flash_broker_orders_need_state": "پیش از بررسی سفارش‌های زنده، وارد ایزی‌تریدر شوید یا storage_state.json را بارگذاری کنید.",
        "flash_broker_orders_ok": "{count} سفارش فعال از ایزی‌تریدر دریافت شد (فقط خواندنی).",
        "flash_click_lead_requires_in_page": "پیش‌اندازی کلیک گشایش نیازمند حالت‌های درون‌صفحه یا API مستقیم (in_page، in_page_fetch یا direct_http) است.",
        "flash_cur_pw_wrong": "رمز عبور فعلی نادرست است.",
        "flash_delete_locked": "امکان حذف سفارش قفل‌شده «{order_key}» وجود ندارد.",
        "flash_exec_bias_invalid": "تغییر هدف زمان گشایش باید بین ۲۰۰- تا ۲۰۰+ میلی‌ثانیه باشد.",
        "flash_exec_estimator_invalid": "برآوردگر پیش‌اندازی کلیک باید min یا median باشد.",
        "flash_exec_margin_invalid": "حاشیه ایمنی پیش‌اندازی کلیک باید بین ۰ تا ۲۰۰ میلی‌ثانیه باشد.",
        "flash_exec_mode_invalid": "حالت کلیک گشایش نامعتبر است.",
        "flash_exec_settings_saved": "تنظیمات زمان‌بندی اجرا ذخیره و اعمال شد.",
        "flash_import_failed": "درون‌ریزی فایل ناموفق بود: {exc}",
        "flash_import_ok": "درون‌ریزی انجام شد: {inserted} ثبت، {updated} به‌روزرسانی، {skipped} ردشده (قفل‌شده).",
        "flash_import_pacing_warn": "درون‌ریزی انجام شد: {inserted} ثبت، {updated} به‌روزرسانی، {skipped} ردشده (قفل‌شده). توجه: {conflicts} سفارش روی یک نماد هم‌پوشانی کمتر از {min_ms} میلی‌ثانیه دارند و به‌صورت خودکار فاصله‌گذاری می‌شوند.",
        "flash_kill_activated": "توقف اضطراری فعال شد — اجرای تمام سفارش‌ها متوقف است.",
        "flash_kill_released": "توقف اضطراری غیرفعال شد و سامانه آماده اجراست.",
        "flash_last_admin_delete": "امکان حذف آخرین حساب مدیر فعال وجود ندارد.",
        "flash_last_admin_disable": "امکان غیرفعال کردن آخرین حساب مدیر فعال وجود ندارد.",
        "flash_last_admin_role": "امکان تنزل نقش آخرین مدیر فعال وجود ندارد.",
        "flash_open_click_invalid": "حالت کلیک گشایش باید یکی از in_page، in_page_fetch، direct_http یا single باشد.",
        "flash_open_click_saved": "حالت کلیک گشایش روی «{mode}» تنظیم شد. گشایش بعدی از همین حالت استفاده می‌کند.",
        "flash_order_locked": "سفارش «{order_id}» در وضعیت نهایی یا در حال اجرا قفل شده است؛ شناسه جدیدی انتخاب کنید.",
        "flash_order_outcome": "سفارش «{order_id}» {outcome}.",
        "flash_order_same_symbol_pacing": "سفارش «{order_id}» {outcome}. توجه: سفارش فعال دیگری روی «{symbol}» در فاصله کمتر از {min_ms} میلی‌ثانیه قرار دارد؛ کلیک‌های واقعی به‌صورت خودکار با فاصله حداقل {min_ms} میلی‌ثانیه اجرا می‌شوند.",
        "flash_order_validation": "خطای اعتبارسنجی سفارش: {exc}",
        "flash_pw_mismatch": "رمزهای عبور جدید با هم مطابقت ندارند.",
        "flash_pw_reset": "رمز عبور کاربر «{username}» بازنشانی شد.",
        "flash_pw_updated": "رمز عبور شما با موفقیت به‌روزرسانی شد.",
        "flash_role_changed": "نقش کاربر «{username}» به «{role}» تغییر یافت.",
        "flash_role_invalid": "نقش باید «user» یا «admin» باشد.",
        "flash_sel_done": "بررسی سلکتورها با موفقیت انجام شد (فقط خواندنی).",
        "flash_sel_failed": "بررسی سلکتورها ناموفق بود: {exc}",
        "flash_sel_need_state": "پیش از بررسی سلکتورهای ایزی‌تریدر، ابتدا وارد نشست شوید یا فایل storage_state.json را بارگذاری کنید.",
        "flash_self_delete": "نمی‌توانید حساب کاربری خودتان را حذف کنید.",
        "flash_self_disable": "نمی‌توانید حساب کاربری فعال خودتان را غیرفعال کنید.",
        "flash_self_role": "در زمان ورود نمی‌توانید نقش خودتان را تغییر دهید.",
        "flash_session_failed": "بررسی نشست ناموفق بود: {exc}",
        "flash_session_logged_out": "از ایزی‌تریدر خارج شدید. پیش از سفارش بعدی دوباره وارد شوید.",
        "flash_session_result": "وضعیت نشست ({status}): {detail}",
        "flash_state_invalid": "فایل storage_state.json نامعتبر است: {exc}",
        "flash_state_uploaded": "فایل storage_state.json با {cookies} کوکی بارگذاری شد.",
        "flash_tg_cleared": "شناسه تلگرام شخصی پاک شد (در صورت تنظیم مقدار سراسری استفاده می‌شود).",
        "flash_tg_saved": "شناسه تلگرام شخصی شما ذخیره شد.",
        "flash_user_created": "کاربر «{username}» با نقش ({role}) ایجاد شد.",
        "flash_user_delete_locked": "امکان حذف «{username}» وجود ندارد: این کاربر سفارش ارسال‌شده/درحال‌ارسال/نامشخص دارد. به‌جای حذف، حساب را غیرفعال کنید.",
        "flash_user_deleted": "کاربر «{username}» حذف شد.",
        "flash_user_not_found": "کاربر یافت نشد.",
        "flash_user_toggled_disabled": "حساب کاربر «{username}» غیرفعال شد.",
        "flash_user_toggled_enabled": "حساب کاربر «{username}» فعال شد.",
        "flash_yaml_too_large": "حجم فایل YAML بیشتر از حد مجاز ۱ مگابایت است.",
        "interactive_err_already_active_other": "کاربر دیگری هم‌اکنون در حال ورود به ایزی‌تریدر است؛ لحظاتی بعد تلاش کنید.",
        "interactive_err_scheduler_busy": "یک سفارش زمان‌بندی‌شده در حال آماده‌سازی یا اجراست؛ چند لحظه دیگر تلاش کنید.",
        "interactive_err_start_failed": "امکان شروع نشست ورود تعاملی وجود نداشت.",
        "lang_invalid": "زبان انتخاب‌شده پشتیبانی نمی‌شود.",
        "login_err_disabled": "این حساب کاربری غیرفعال شده است. با مدیر سیستم تماس بگیرید.",
        "login_err_invalid": "نام کاربری یا رمز عبور نادرست است.",
        "login_err_not_configured": "رمز عبور پنل در فایل .env تنظیم نشده است.",
        "login_err_rate_limited": "تعداد تلاش‌های ناموفق بیش از حد مجاز است. چند دقیقه دیگر دوباره تلاش کنید.",
        "outcome_inserted": "ثبت شد",
        "outcome_updated": "به‌روزرسانی شد",
    },
}

_FA_ORDER_STATUSES: dict[str, str] = {
    "PENDING": "در انتظار",
    "PREWARMING": "در حال آماده‌سازی",
    "PREWARMED": "آماده‌شده",
    "SUBMITTING": "در حال ارسال",
    "SUBMITTED": "ارسال‌شده",
    "DRY_RUN_DONE": "آزمایشی (انجام‌شده)",
    "FAILED": "ناموفق",
    "UNKNOWN": "نامشخص",
    "CANCELLED": "لغوشده",
}

_FA_SESSION_STATUSES: dict[str, str] = {
    "valid": "معتبر",
    "expired": "منقضی",
    "missing": "ناموجود",
    "unknown": "نامشخص",
}

_FA_KNOWN_DETAILS: dict[str, str] = {
    "Logged out of EasyTrader": "از ایزی‌تریدر خارج شده‌اید",
    "Not checked yet": "هنوز بررسی نشده است",
    "storage_state.json not uploaded yet": "فایل نشست هنوز بارگذاری نشده است",
    "storage_state.json not found; login locally and upload it": (
        "فایل نشست یافت نشد؛ از طریق ورود تعاملی وارد شوید یا فایل آن را بارگذاری کنید"
    ),
    "Unable to verify OS NTP sync status": "امکان بررسی همگام‌سازی NTP سیستم‌عامل وجود ندارد",
    "Kernel reports clock is NOT NTP-synchronized (STA_UNSYNC)": (
        "ساعت سیستم‌عامل با NTP همگام نیست (STA_UNSYNC)"
    ),
    "timedatectl reports NTPSynchronized=no": (
        "سرویس timedatectl همگام‌سازی NTP را غیرفعال گزارش می‌دهد"
    ),
    "unavailable": "نامشخص",
    "oms-server-time": "زمان میلی‌ثانیه‌ای OMS",
    "http-date": "سربرگ HTTP Date",
    "http-date-edge": "مرز ثانیه HTTP Date",
    "Broker HTTP response did not include a valid Date header": (
        "پاسخ HTTP کارگزاری فاقد سربرگ معتبر Date بود"
    ),
    "HTTP Date second boundary did not advance within 1.35s": (
        "مرز ثانیه سربرگ Date در ۱.۳۵ ثانیه تغییر نکرد"
    ),
}

_FA_HTTP_DETAILS: dict[str, str] = {
    "Authentication required": "احراز هویت الزامی است",
    "Admin privileges required": "دسترسی مدیر سیستم الزامی است",
    "Invalid or missing CSRF token": "توکن امنیتی CSRF نامعتبر یا ناموجود است",
    "Invalid login form token": "توکن فرم ورود نامعتبر است",
}


def resolve_lang(raw_lang: str | None) -> LangCode:
    """Normalize a cookie or query language value to a supported code ('en' or 'fa')."""
    if raw_lang and raw_lang.strip().lower() == "fa":
        return "fa"
    return DEFAULT_LANG


def text_direction(lang: LangCode) -> Literal["ltr", "rtl"]:
    """Return CSS/HTML writing direction for the active language."""
    return "rtl" if lang == "fa" else "ltr"


_MERGED: dict[str, dict[str, str]] = {}


def get_translations(lang: LangCode) -> dict[str, str]:
    """Return server messages merged with template UI copy for the given language."""
    merged = _MERGED.get(lang)
    if merged is None:
        merged = {**ui_catalog(lang), **TRANSLATIONS[lang]}
        _MERGED[lang] = merged
    return merged


def format_text(lang: LangCode, key: str, **kwargs: Any) -> str:
    """Format a localized message template safely."""
    template = TRANSLATIONS[lang][key]
    return template.format(**kwargs) if kwargs else template


def translate_order_status(lang: LangCode, status: str) -> str:
    """Return localized display text for an order lifecycle status."""
    if lang == "fa":
        return _FA_ORDER_STATUSES.get(status, status)
    return status


def translate_session_status(lang: LangCode, status: str) -> str:
    """Return localized display text for an EasyTrader session health status."""
    if lang == "fa":
        return _FA_SESSION_STATUSES.get(status.lower(), status.upper())
    return status.upper()


def translate_known_detail(lang: LangCode, detail: str) -> str:
    """Translate standard backend status/diagnostic strings when Persian is active."""
    if lang == "fa":
        if detail in _FA_KNOWN_DETAILS:
            return _FA_KNOWN_DETAILS[detail]
        if detail.startswith("Authenticated via interactive browser login ("):
            return detail.replace(
                "Authenticated via interactive browser login",
                "احراز هویت با ورود تعاملی مرورگر انجام شد",
            ).replace("cookies", "کوکی")
        if detail.startswith("Saved via interactive login ("):
            return (
                detail.replace(
                    "Saved via interactive login",
                    "از طریق ورود تعاملی ذخیره شد",
                )
                .replace("cookies); click Verify.", "کوکی)؛ روی بررسی وضعیت نشست کلیک کنید.")
            )
    return detail


def translate_http_detail(lang: LangCode, detail: str) -> str:
    """Translate standard HTTPException detail strings for HTMX error banners."""
    if lang == "fa":
        return _FA_HTTP_DETAILS.get(detail, detail)
    return detail
