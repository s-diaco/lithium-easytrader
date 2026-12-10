"""Bilingual (English / Persian) translation catalog and formatting helpers for the Web UI."""

from __future__ import annotations

from typing import Any, Literal

LangCode = Literal["en", "fa"]
SUPPORTED_LANGS: tuple[LangCode, ...] = ("en", "fa")
DEFAULT_LANG: LangCode = "en"

TRANSLATIONS: dict[LangCode, dict[str, str]] = {
    "en": {
        "app_name": "lithium-easytrader",
        "lang_label": "Language",
        "lang_apply": "Apply",
        "lang_switcher_label": "Language selection",
        "lang_invalid": "Unsupported language selection.",
        "err_icon_label": "Error",
        "err_auth_required": "Authentication required",
        "err_admin_required": "Admin privileges required",
        "err_csrf": "Invalid or missing CSRF token",
        "err_login_csrf": "Invalid login form token",
        # Login page
        "login_page_title": "Sign in | lithium-easytrader",
        "login_subtitle_before": "Scheduled Order Control Plane for",
        "login_subtitle_after": "",
        "login_setup_title": "Setup required:",
        "login_setup_before_var": "Configure",
        "login_setup_before_env": "in",
        "login_setup_before_cmd": "(generate with",
        "login_setup_after_cmd": ").",
        "login_username": "Username",
        "login_username_err": "Enter your dashboard username.",
        "login_password": "Password",
        "login_password_err": "Enter your dashboard password.",
        "login_show": "Show",
        "login_hide": "Hide",
        "login_show_aria": "Show password",
        "login_hide_aria": "Hide password",
        "login_submit": "Sign in",
        "login_err_not_configured": "Dashboard password is not configured in .env.",
        "login_err_rate_limited": "Too many failed attempts. Try again in a few minutes.",
        "login_err_invalid": "Invalid username or password.",
        "login_err_disabled": "This account is disabled. Contact an administrator.",
        # Dashboard header & footer
        "dashboard_page_title": "Dashboard | lithium-easytrader",
        "badge_force_dry_run": "GLOBAL FORCE_DRY_RUN=ON",
        "badge_live_allowed": "LIVE SUBMISSION ALLOWED",
        "badge_admin": "ADMIN",
        "badge_user": "USER",
        "badge_you": "YOU",
        "nav_account_label": "Account controls",
        "signed_in_as": "Signed in as",
        "logout": "Log out",
        "skip_to_content": "Skip to main content",
        "tabs_nav_label": "Dashboard sections",
        "tab_orders": "Orders",
        "tab_sending_orders": "Sending Orders",
        "tab_session": "Session & Diagnostics",
        "tab_logs": "Audit Logs",
        "tab_account": "Account",
        "tab_users": "Users",
        "theme_group_label": "Color theme",
        "theme_light": "Light",
        "theme_dark": "Dark",
        "theme_toggle_to_dark": "Switch to dark theme",
        "theme_toggle_to_light": "Switch to light theme",
        "btn_sending_orders": "Send an order",
        "filter_all": "All",
        "filter_queued": "Queued",
        "filter_done": "Completed",
        "filter_issues": "Issues",
        "search_orders_placeholder": "Search order id, symbol, notes…",
        "filter_no_matches": "No orders match the current filters.",
        "preview_heading": "Notional preview",
        "preview_total_irr": "Total (IRR)",
        "preview_total_toman": "Total (Toman)",
        "preview_cap_ok": "Within cap",
        "preview_cap_exceeded": "Exceeds cap",
        "preview_mode_dry": "Dry-run",
        "preview_mode_live": "Live",
        "preview_enter_qty_price": "Enter quantity and price to preview.",
        "log_filter_all": "All",
        "log_filter_info": "Info",
        "log_filter_warning": "Warning",
        "log_filter_error": "Error",
        "probe_short_btn": "Probe",
        "footer_before": "lithium-easytrader — Multi-tenant scheduler SQLite control plane. Keep",
        "footer_after": "enabled until verified.",
        # Status bar
        "status_section_label": "System and broker telemetry",
        "status_clock_label": "Server Clock (Asia/Tehran)",
        "status_ntp_label": "NTP Clock Sync",
        "status_ntp_sync": "SYNCHRONIZED",
        "status_ntp_warn": "WARNING",
        "status_ntp_unverified": "UNVERIFIED",
        "status_ntp_source": "Source: {source}",
        "broker_clock_label": "Broker Clock:",
        "broker_clock_unset": "Not probed yet",
        "broker_clock_comp_on": "Comp ON",
        "broker_clock_comp_off": "Comp OFF",
        "probe_broker_clock_btn": "Probe Broker Clock",
        "status_session_label": "EasyTrader Session",
        "status_browser_active": "Browser Active",
        "status_browser_idle": "Browser Idle (0 MB)",
        "status_next_order_label": "Next Scheduled Order",
        "status_none_queued": "None queued",
        "status_add_or_enable": "Add or enable an order below",
        "status_kill_switch_label": "Emergency Kill Switch",
        "status_kill_active": "ACTIVE — PAUSED",
        "status_kill_disarmed": "DISARMED",
        "status_kill_release_confirm": "Release the Kill Switch so enabled orders can execute?",
        "status_kill_release_btn": "Release Kill Switch",
        "status_kill_activate_btn": "Activate Kill Switch",
        "countdown_active": "Triggering / window active",
        # Order creation form
        "section_tools_label": "Order creation and session tools",
        "create_order_heading": "Schedule New Order",
        "order_id_label": "Order ID",
        "order_id_hint": "Optional (auto-generated if empty). Allowed: letters, digits,",
        "list_sep": ",",
        "order_id_placeholder": "Leave empty to auto-generate",
        "order_id_err": "Leave empty or use 1–64 letters, digits, underscores, dots, or hyphens.",
        "symbol_label": "Symbol",
        "symbol_hint": "Exact EasyTrader ticker (e.g. فولاد)",
        "symbol_placeholder": "فولاد",
        "symbol_err": "Symbol is required.",
        "side_legend": "Side",
        "side_buy": "Buy",
        "side_sell": "Sell",
        "qty_label": "Quantity",
        "qty_err": "Enter a positive whole share quantity.",
        "price_label": "Price (Rials)",
        "price_err": "Enter a positive integer price in Rials.",
        "exec_at_label": "Execute At (Asia/Tehran ISO)",
        "exec_at_hint": "Format:",
        "exec_at_hint_ms": "(supports .SSS ms)",
        "exec_at_err": "Enter a valid ISO-8601 date/time.",
        "retry_legend": "Fast-Open Retry Policy (SEO ≥300ms compliant)",
        "retry_attempts_label": "Max Submit Attempts",
        "retry_attempts_hint": "1 = single-shot (default)",
        "retry_window_label": "Retry Window (ms)",
        "retry_window_hint": "0 = disabled (max {max} ms)",
        "retry_interval_label": "Click Interval (ms)",
        "retry_interval_hint": "Min {min} ms (SEO ≥300ms rule)",
        "cap_label": "Max Total Value Cap (Rials)",
        "cap_hint_before": "Defaults to",
        "cap_hint_after": "IRR",
        "notes_label": "Notes",
        "notes_placeholder": "Optional rationale",
        "flags_legend": "Execution Flags",
        "flag_dry_run": "Dry-run only (recommended until verified)",
        "flag_enabled": "Enabled in scheduler",
        "save_order": "Save Order",
        "export_yaml": "Export YAML",
        # Session, YAML import, Diagnostics
        "session_heading": "EasyTrader Session",
        "session_interactive_desc": (
            "Sign in to d.easytrader.ir directly in a secure temporary browser window "
            "(solve CAPTCHA/OTP here — no local install or file upload required)."
        ),
        "interactive_login_btn": "Log in to EasyTrader",
        "interactive_advanced_summary": "Advanced: Upload storage_state.json manually",
        "session_desc_1": "Or authenticate locally via",
        "session_desc_2": "(solving any CAPTCHA/OTP yourself), then upload the generated",
        "session_desc_3": "here.",
        "interactive_dialog_title": "EasyTrader Interactive Login",
        "interactive_close_btn": "Close",
        "interactive_connecting": "Starting isolated browser…",
        "interactive_state_loading": "Loading EasyTrader…",
        "interactive_state_login_page": "Waiting for EasyTrader login…",
        "interactive_state_auth_callback": "Completing SSO login…",
        "interactive_state_authenticated": "Login detected! Finalizing…",
        "interactive_state_saving": "Saving session securely…",
        "interactive_timer_label": "Time left:",
        "interactive_canvas_aria": "Interactive EasyTrader remote browser viewport",
        "interactive_hint": (
            "Click fields directly on the screen to focus them. On mobile or for OTP/passwords, "
            "use the text bar below."
        ),
        "interactive_input_label": "Type or paste text (mobile / OTP / password)",
        "interactive_input_placeholder": "Type username, password, CAPTCHA, or SMS OTP…",
        "interactive_mask_btn": "Mask",
        "interactive_unmask_btn": "Unmask",
        "interactive_send_btn": "Send Text",
        "interactive_key_enter": "Enter",
        "interactive_key_backspace": "Backspace",
        "interactive_key_tab": "Tab",
        "interactive_reload_btn": "Reload",
        "interactive_save_now_btn": "I'm Logged In — Save Session",
        "interactive_warn_still_login": (
            "EasyTrader login does not appear complete yet. Finish logging in first."
        ),
        "interactive_saved_banner": (
            "EasyTrader session saved automatically ({cookies} cookies)."
        ),
        "interactive_closed_timeout": "Interactive login timed out before completion.",
        "interactive_closed_idle": "Interactive login closed due to inactivity.",
        "interactive_closed_preempted": (
            "Interactive login closed automatically because a scheduled order entered pre-warm."
        ),
        "interactive_closed_replaced": (
            "Interactive login moved to another tab or session."
        ),
        "interactive_closed_disconnected": "Connection lost. Please try opening login again.",
        "interactive_err_scheduler_busy": (
            "A scheduled order is active or entering pre-warm. Try again shortly."
        ),
        "interactive_err_already_active_other": (
            "Another user is currently logging into EasyTrader. Please try again in a minute."
        ),
        "interactive_err_start_failed": "Could not start interactive login session.",
        "upload_state_label": "Upload",
        "upload_session_btn": "Upload Session",
        "verify_session_btn": "Verify Session Now",
        "import_heading": "Import",
        "import_file_label": "Select YAML file",
        "import_btn": "Import Orders",
        "diag_heading": "Selector Diagnostics (Read-Only)",
        "diag_symbol_label": "Optional symbol template check",
        "diag_btn": "Verify Selectors",
        # Orders table
        "section_orders_label": "Scheduled orders",
        "orders_heading": "Scheduled & Executed Orders",
        "orders_total": "{count} total",
        "orders_empty_1": "No orders in ledger yet. Create one above or import an",
        "orders_empty_2": "file.",
        "orders_table_caption": "Scheduled and executed EasyTrader orders",
        "col_order_id": "Order ID",
        "col_symbol": "Symbol",
        "col_side": "Side",
        "col_qty_price": "Qty × Price",
        "col_execute_at": "Execute At",
        "col_mode_enabled": "Mode / Enabled",
        "col_status_drift": "Status & Drift",
        "col_actions": "Artifacts & Actions",
        "currency_irr": "IRR",
        "badge_dry_run": "DRY RUN",
        "badge_live": "LIVE",
        "badge_enabled": "ENABLED",
        "badge_disabled": "DISABLED",
        "badge_buy": "BUY",
        "badge_sell": "SELL",
        "badge_retry": "RETRY ≤{attempts} / {window}ms @ {interval}ms",
        "drift_label": "drift",
        "attempts_label": "attempts",
        "btn_prewarm_shot": "Prewarm Shot",
        "title_prewarm_shot": "Pre-warm: {key}",
        "btn_result_shot": "Result Shot",
        "title_result_shot": "Result ({status}): {key}",
        "btn_disable": "Disable",
        "btn_enable": "Enable",
        "btn_go_live": "Go Live",
        "btn_set_dry_run": "Set Dry-Run",
        "confirm_go_live": "Switch order {key} to LIVE submission mode?",
        "btn_cancel": "Cancel",
        "btn_rearm": "Re-arm Pending",
        "btn_delete": "Delete",
        "confirm_delete": "Delete order {key} permanently from the ledger?",
        # Selectors result & logs
        "diag_region_label": "Selector diagnostic results",
        "diag_caption": "EasyTrader selector diagnostic results",
        "col_sel_group": "Selector Group",
        "col_sel_matched": "Matched Selector",
        "col_sel_count": "Elements",
        "sel_no_match": "NO MATCH",
        "section_audit_label": "Audit log",
        "logs_heading": "Recent Audit Events",
        "logs_refresh": "Refresh Logs",
        "logs_empty": "No audit events recorded yet.",
        "logs_region_label": "Audit logs",
        "logs_caption": "Recent system and order audit log entries",
        "col_time": "Time",
        "col_level": "Level",
        "col_order": "Order",
        "col_event": "Event",
        "col_details": "Details",
        # Dialogs
        "confirm_title": "Confirm Action",
        "dialog_cancel": "Cancel",
        "dialog_confirm": "Confirm",
        "shot_title": "Execution Artifact",
        "shot_close_aria": "Close preview",
        "shot_close": "Close",
        "shot_img_alt": "EasyTrader execution screenshot",
        # Flash messages
        "flash_kill_activated": "Kill switch ACTIVATED — all live/pending execution paused.",
        "flash_kill_released": "Kill switch released.",
        "flash_order_validation": "Order validation error: {exc}",
        "flash_order_locked": (
            "Order {order_id!r} is locked in a completed/active state; "
            "use a new order_id instead."
        ),
        "flash_order_outcome": "Order {order_id!r} {outcome}.",
        "flash_order_same_symbol_pacing": (
            "Order {order_id!r} {outcome}. Note: another active order on {symbol} is within "
            "{min_ms} ms; live clicks will auto-space by ≥{min_ms} ms (SEO 300ms rule)."
        ),
        "outcome_inserted": "inserted",
        "outcome_updated": "updated",
        "flash_yaml_too_large": "YAML file exceeds 1 MB limit",
        "flash_import_failed": "Import failed: {exc}",
        "flash_import_ok": (
            "Imported: {inserted} inserted, {updated} updated, {skipped} skipped (locked)."
        ),
        "flash_import_pacing_warn": (
            "Imported: {inserted} inserted, {updated} updated, {skipped} skipped (locked). "
            "Note: {conflicts} order(s) overlap within {min_ms} ms on the same symbol and "
            "will auto-space."
        ),
        "flash_broker_clock_ok": (
            "Broker clock offset: {offset:+.1f} ms (RTT {rtt:.1f} ms, {source})."
        ),
        "flash_broker_clock_fail": "Broker clock probe unavailable: {warning}",
        "flash_delete_locked": "Cannot delete locked order {order_key!r}.",
        "flash_state_uploaded": "Uploaded storage_state.json ({cookies} cookies).",
        "flash_state_invalid": "Invalid storage_state.json: {exc}",
        "flash_session_result": "Session {status}: {detail}",
        "flash_session_failed": "Session check failed: {exc}",
        "flash_sel_need_state": "Upload storage_state.json before verifying EasyTrader selectors.",
        "flash_sel_done": "Selector verification complete (read-only).",
        "flash_sel_failed": "Selector check failed: {exc}",
        # Account settings
        "account_heading": "Account & Telegram Alerts",
        "account_tg_label": "Personal Telegram Chat ID",
        "account_tg_hint": (
            "Optional numeric ID (e.g. 123456789) or @channel for your own alerts."
        ),
        "account_tg_bot_unset": "Note: Global TELEGRAM_BOT_TOKEN is unset in .env.",
        "account_tg_placeholder": "Leave empty to use global default",
        "account_tg_err": (
            "Enter a numeric chat ID (e.g. 123456789) or @username, or leave blank."
        ),
        "account_tg_save": "Save Telegram ID",
        "account_pw_toggle": "Change My Password",
        "account_pw_form_label": "Change dashboard password",
        "account_cur_pw": "Current Password",
        "account_cur_pw_err": "Enter your current password.",
        "account_new_pw": "New Password",
        "account_new_pw_hint": "At least 8 characters.",
        "account_new_pw_err": "Password must be at least 8 characters.",
        "account_confirm_pw": "Confirm New Password",
        "account_confirm_pw_err": "Re-enter the new password (at least 8 characters).",
        "account_pw_save": "Update Password",
        # Admin user management
        "admin_users_section_label": "User management",
        "admin_users_heading": "Admin: Multi-Tenant User Management",
        "admin_users_desc": (
            "Each user gets an isolated order ledger, EasyTrader session (storage_state.json), "
            "artifacts, kill switch, and optional Telegram Chat ID."
        ),
        "admin_username_label": "Username",
        "admin_username_hint": "2–32 chars: letters, digits, _, ., -",
        "admin_username_err": (
            "Use 2–32 letters, digits, _, ., or - starting with a letter or digit."
        ),
        "admin_username_placeholder": "trader_ali",
        "admin_pw_label": "Initial Password",
        "admin_pw_hint": "Minimum 8 characters.",
        "admin_pw_err": "Password must be at least 8 characters long.",
        "admin_tg_label": "Telegram Chat ID",
        "admin_tg_hint": "Optional (numeric ID or @channel).",
        "admin_tg_err": "Enter a numeric chat ID or @username.",
        "admin_role_legend": "Role",
        "admin_role_user": "Trader (User)",
        "admin_role_admin": "Administrator",
        "admin_add_user_btn": "Add User",
        "users_table_heading": "Registered Users",
        "users_total": "{count} total",
        "users_table_caption": "Registered dashboard users and EasyTrader session status",
        "users_region_label": "Registered users table",
        "col_username": "Username",
        "col_role": "Role",
        "col_account": "Account",
        "col_session": "EasyTrader Session",
        "col_kill_switch": "Kill Switch",
        "col_orders_count": "Orders",
        "col_telegram_id": "Telegram ID",
        "col_user_actions": "Actions",
        "badge_active": "ACTIVE",
        "badge_no_file": "NO FILE",
        "badge_paused": "PAUSED",
        "badge_disarmed": "DISARMED",
        "btn_make_admin": "Make Admin",
        "btn_make_user": "Make User",
        "confirm_role_change": "Change role of {username} to {role}?",
        "btn_reset_pw": "Reset Password",
        "reset_pw_form_label": "Reset password for {username}",
        "reset_pw_label": "New password for {username}",
        "reset_pw_placeholder": "New password (8+ chars)",
        "btn_save": "Save",
        "confirm_delete_user": (
            "Delete user {username} and their EasyTrader session permanently?"
        ),
        # Account & Admin flash messages
        "flash_tg_saved": "Saved your Telegram Chat ID.",
        "flash_tg_cleared": (
            "Cleared your personal Telegram Chat ID (will use global default if set)."
        ),
        "flash_cur_pw_wrong": "Current password is incorrect.",
        "flash_pw_mismatch": "New passwords do not match.",
        "flash_pw_updated": "Your dashboard password has been updated.",
        "flash_role_invalid": "Role must be 'user' or 'admin'.",
        "flash_user_created": "Created user {username!r} ({role}).",
        "flash_user_not_found": "User not found.",
        "flash_self_disable": "You cannot disable your own signed-in account.",
        "flash_last_admin_disable": "Cannot disable the last active admin account.",
        "flash_user_toggled_enabled": "User {username!r} enabled.",
        "flash_user_toggled_disabled": "User {username!r} disabled.",
        "flash_self_role": "You cannot change your own role while signed in.",
        "flash_last_admin_role": "Cannot demote the last active admin account.",
        "flash_role_changed": "Changed {username!r} role to {role}.",
        "flash_pw_reset": "Reset password for {username!r}.",
        "flash_self_delete": "You cannot delete your own signed-in account.",
        "flash_last_admin_delete": "Cannot delete the last active admin account.",
        "flash_user_delete_locked": (
            "Cannot delete {username!r}: user has submitted/in-flight/unknown orders. "
            "Disable the account instead."
        ),
        "flash_user_deleted": "Deleted user {username!r}.",
    },
    "fa": {
        "app_name": "lithium-easytrader",
        "lang_label": "زبان",
        "lang_apply": "اعمال",
        "lang_switcher_label": "انتخاب زبان",
        "lang_invalid": "زبان انتخاب‌شده پشتیبانی نمی‌شود.",
        "err_icon_label": "خطا",
        "err_auth_required": "احراز هویت الزامی است",
        "err_admin_required": "دسترسی مدیر سیستم الزامی است",
        "err_csrf": "توکن امنیتی CSRF نامعتبر یا ناموجود است",
        "err_login_csrf": "توکن فرم ورود نامعتبر است",
        # Login page
        "login_page_title": "ورود | lithium-easytrader",
        "login_subtitle_before": "پنل کنترل سفارش‌های زمان‌بندی‌شده برای",
        "login_subtitle_after": "",
        "login_setup_title": "نیاز به پیکربندی:",
        "login_setup_before_var": "متغیر",
        "login_setup_before_env": "را در فایل",
        "login_setup_before_cmd": "تنظیم کنید (تولید با دستور",
        "login_setup_after_cmd": ").",
        "login_username": "نام کاربری",
        "login_username_err": "نام کاربری داشبورد را وارد کنید.",
        "login_password": "رمز عبور",
        "login_password_err": "رمز عبور داشبورد را وارد کنید.",
        "login_show": "نمایش",
        "login_hide": "پنهان",
        "login_show_aria": "نمایش رمز عبور",
        "login_hide_aria": "پنهان کردن رمز عبور",
        "login_submit": "ورود",
        "login_err_not_configured": "رمز عبور داشبورد در فایل .env تنظیم نشده است.",
        "login_err_rate_limited": (
            "تلاش‌های ناموفق بیش از حد مجاز است. چند دقیقه دیگر دوباره تلاش کنید."
        ),
        "login_err_invalid": "نام کاربری یا رمز عبور اشتباه است.",
        "login_err_disabled": "این حساب کاربری غیرفعال است. با مدیر سیستم تماس بگیرید.",
        # Dashboard header & footer
        "dashboard_page_title": "داشبورد | lithium-easytrader",
        "badge_force_dry_run": "حالت آزمایشی سراسری فعال (FORCE_DRY_RUN=ON)",
        "badge_live_allowed": "ارسال واقعی سفارش مجاز است",
        "badge_admin": "مدیر",
        "badge_user": "کاربر",
        "badge_you": "شما",
        "nav_account_label": "کنترل‌های حساب کاربری",
        "signed_in_as": "کاربر فعلی:",
        "logout": "خروج",
        "skip_to_content": "پرش به محتوای اصلی",
        "tabs_nav_label": "بخش‌های داشبورد",
        "tab_orders": "سفارش‌ها",
        "tab_sending_orders": "ارسال سفارش",
        "tab_session": "نشست و عیب‌یابی",
        "tab_logs": "گزارش رویدادها",
        "tab_account": "حساب",
        "tab_users": "کاربران",
        "theme_group_label": "تم رنگی",
        "theme_light": "روشن",
        "theme_dark": "تیره",
        "theme_toggle_to_dark": "تغییر به تم تیره",
        "theme_toggle_to_light": "تغییر به تم روشن",
        "btn_sending_orders": "ارسال سفارش جدید",
        "filter_all": "همه",
        "filter_queued": "در صف",
        "filter_done": "انجام‌شده",
        "filter_issues": "مشکل‌دار",
        "search_orders_placeholder": "جست‌وجوی شناسه، نماد یا یادداشت…",
        "filter_no_matches": "هیچ سفارشی با فیلترهای فعلی مطابقت ندارد.",
        "preview_heading": "پیش‌نمایش ارزش",
        "preview_total_irr": "جمع (ریال)",
        "preview_total_toman": "جمع (تومان)",
        "preview_cap_ok": "در محدوده سقف",
        "preview_cap_exceeded": "بیش از سقف",
        "preview_mode_dry": "آزمایشی",
        "preview_mode_live": "واقعی",
        "preview_enter_qty_price": "تعداد و قیمت را برای پیش‌نمایش وارد کنید.",
        "log_filter_all": "همه",
        "log_filter_info": "اطلاعات",
        "log_filter_warning": "هشدار",
        "log_filter_error": "خطا",
        "probe_short_btn": "سنجش",
        "footer_before": (
            "lithium-easytrader — پنل کنترل چندکاربره با SQLite. "
            "تا پیش از اطمینان کامل، گزینه"
        ),
        "footer_after": "را فعال نگه دارید.",
        # Status bar
        "status_section_label": "وضعیت لحظه‌ای سیستم و کارگزاری",
        "status_clock_label": "ساعت سرور (تهران)",
        "status_ntp_label": "همگام‌سازی ساعت NTP",
        "status_ntp_sync": "همگام",
        "status_ntp_warn": "هشدار",
        "status_ntp_unverified": "تأییدنشده",
        "status_ntp_source": "منبع: {source}",
        "broker_clock_label": "ساعت کارگزاری:",
        "broker_clock_unset": "هنوز سنجیده نشده",
        "broker_clock_comp_on": "جبران فعال",
        "broker_clock_comp_off": "جبران غیرفعال",
        "probe_broker_clock_btn": "سنجش ساعت کارگزاری",
        "status_session_label": "نشست ایزی‌تریدر",
        "status_browser_active": "مرورگر فعال",
        "status_browser_idle": "مرورگر آماده (0 MB)",
        "status_next_order_label": "سفارش زمان‌بندی‌شده بعدی",
        "status_none_queued": "سفارشی در صف نیست",
        "status_add_or_enable": "سفارشی جدید بسازید یا فعال کنید",
        "status_kill_switch_label": "کلید توقف اضطراری",
        "status_kill_active": "فعال — اجرا متوقف است",
        "status_kill_disarmed": "غیرفعال — آماده اجرا",
        "status_kill_release_confirm": "کلید توقف اضطراری آزاد شود تا سفارش‌های فعال اجرا شوند؟",
        "status_kill_release_btn": "آزادسازی کلید توقف",
        "status_kill_activate_btn": "فعال‌سازی توقف اضطراری",
        "countdown_active": "در حال اجرا / بازه فعال",
        # Order creation form
        "section_tools_label": "ثبت سفارش و ابزارهای نشست",
        "create_order_heading": "زمان‌بندی سفارش جدید",
        "order_id_label": "شناسه سفارش",
        "order_id_hint": "اختیاری (در صورت خالی بودن خودکار ساخته می‌شود) — حروف لاتین، ارقام،",
        "list_sep": "،",
        "order_id_placeholder": "برای ساخت خودکار خالی بگذارید",
        "order_id_err": (
            "خالی بگذارید یا از ۱ تا ۶۴ نویسه شامل حروف لاتین، ارقام، زیرخط، "
            "نقطه یا خط تیره استفاده کنید."
        ),
        "symbol_label": "نماد",
        "symbol_hint": "نام دقیق نماد در ایزی‌تریدر (مثلاً فولاد)",
        "symbol_placeholder": "فولاد",
        "symbol_err": "وارد کردن نماد الزامی است.",
        "side_legend": "سمت سفارش",
        "side_buy": "خرید",
        "side_sell": "فروش",
        "qty_label": "تعداد",
        "qty_err": "یک عدد صحیح مثبت برای تعداد سهام وارد کنید.",
        "price_label": "قیمت (ریال)",
        "price_err": "یک عدد صحیح مثبت برای قیمت به ریال وارد کنید.",
        "exec_at_label": "زمان اجرا (ISO تهران)",
        "exec_at_hint": "قالب:",
        "exec_at_hint_ms": "(با پشتیبانی میلی‌ثانیه مثل .150)",
        "exec_at_err": "یک تاریخ و زمان معتبر با قالب ISO-8601 وارد کنید.",
        "retry_legend": "تنظیمات تلاش مجدد بازگشایی (مطابق قانون ۳۰۰ میلی‌ثانیه)",
        "retry_attempts_label": "حداکثر دفعات ارسال",
        "retry_attempts_hint": "۱ = تک‌مرحله‌ای (پیش‌فرض)",
        "retry_window_label": "بازه زمانی تلاش مجدد (ms)",
        "retry_window_hint": "۰ = غیرفعال (حداکثر {max} ms)",
        "retry_interval_label": "فاصله بین کلیک‌ها (ms)",
        "retry_interval_hint": "حداقل {min} ms (قانون بورس)",
        "cap_label": "سقف ارزش کل سفارش (ریال)",
        "cap_hint_before": "پیش‌فرض:",
        "cap_hint_after": "ریال",
        "notes_label": "یادداشت",
        "notes_placeholder": "توضیح اختیاری",
        "flags_legend": "تنظیمات اجرا",
        "flag_dry_run": "فقط اجرای آزمایشی / Dry-run (توصیه‌شده تا پیش از اطمینان)",
        "flag_enabled": "فعال در زمان‌بند",
        "save_order": "ذخیره سفارش",
        "export_yaml": "خروجی YAML",
        # Session, YAML import, Diagnostics
        "session_heading": "نشست ایزی‌تریدر",
        "session_interactive_desc": (
            "مستقیماً در یک پنجره مرورگر موقت و امن وارد d.easytrader.ir شوید "
            "(کپچا و کد یک‌بارمصرف را همین‌جا وارد کنید — بدون نیاز به نصب محلی یا بارگذاری فایل)."
        ),
        "interactive_login_btn": "ورود به ایزی‌تریدر",
        "interactive_advanced_summary": "پیشرفته: بارگذاری دستی فایل storage_state.json",
        "session_desc_1": "یا به‌صورت محلی با دستور",
        "session_desc_2": "وارد شوید (و هرگونه کپچا یا کد یک‌بارمصرف را خودتان حل کنید)، سپس فایل",
        "session_desc_3": "ساخته‌شده را اینجا بارگذاری کنید.",
        "interactive_dialog_title": "ورود تعاملی به ایزی‌تریدر",
        "interactive_close_btn": "بستن",
        "interactive_connecting": "در حال راه‌اندازی مرورگر ایزوله…",
        "interactive_state_loading": "در حال بارگذاری ایزی‌تریدر…",
        "interactive_state_login_page": "در انتظار ورود شما به ایزی‌تریدر…",
        "interactive_state_auth_callback": "در حال تکمیل ورود SSO…",
        "interactive_state_authenticated": "ورود شناسایی شد! در حال نهایی‌سازی…",
        "interactive_state_saving": "در حال ذخیره امن نشست…",
        "interactive_timer_label": "زمان باقی‌مانده:",
        "interactive_canvas_aria": "نمای تعاملی مرورگر ایزی‌تریدر",
        "interactive_hint": (
            "برای فوکوس روی فیلدها مستقیماً روی صفحه کلیک کنید. در موبایل یا برای کد OTP/رمز "
            "می‌توانید از نوار متنی زیر استفاده کنید."
        ),
        "interactive_input_label": "تایپ یا چسباندن متن (موبایل / کد پیامکی / رمز)",
        "interactive_input_placeholder": "نام کاربری، رمز عبور، کپچا یا کد پیامکی را وارد کنید…",
        "interactive_mask_btn": "مخفی",
        "interactive_unmask_btn": "نمایش",
        "interactive_send_btn": "ارسال متن",
        "interactive_key_enter": "Enter",
        "interactive_key_backspace": "پاک کردن",
        "interactive_key_tab": "Tab",
        "interactive_reload_btn": "بارگذاری مجدد",
        "interactive_save_now_btn": "وارد شدم — ذخیره نشست",
        "interactive_warn_still_login": (
            "فرآیند ورود به ایزی‌تریدر هنوز کامل نشده است. لطفاً ابتدا وارد حساب شوید."
        ),
        "interactive_saved_banner": (
            "نشست ایزی‌تریدر به‌صورت خودکار ذخیره شد ({cookies} کوکی)."
        ),
        "interactive_closed_timeout": "زمان مجاز ورود تعاملی به پایان رسید.",
        "interactive_closed_idle": "نشست ورود به دلیل عدم فعالیت بسته شد.",
        "interactive_closed_preempted": (
            "پنجره ورود برای آماده‌سازی سفارش زمان‌بندی‌شده به‌صورت خودکار بسته شد."
        ),
        "interactive_closed_replaced": "نشست ورود در تب یا درخواست جدیدی جایگزین شد.",
        "interactive_closed_disconnected": "ارتباط قطع شد. لطفاً دوباره امتحان کنید.",
        "interactive_err_scheduler_busy": (
            "یک سفارش زمان‌بندی‌شده در حال آماده‌سازی یا اجراست؛ لطفاً چند لحظه دیگر تلاش کنید."
        ),
        "interactive_err_already_active_other": (
            "کاربر دیگری هم‌اکنون در حال ورود به ایزی‌تریدر است؛ لطفاً لحظاتی بعد تلاش کنید."
        ),
        "interactive_err_start_failed": "امکان شروع نشست ورود تعاملی وجود نداشت.",
        "upload_state_label": "بارگذاری فایل",
        "upload_session_btn": "بارگذاری نشست",
        "verify_session_btn": "بررسی وضعیت نشست",
        "import_heading": "ورود سفارش‌ها از",
        "import_file_label": "انتخاب فایل YAML",
        "import_btn": "وارد کردن سفارش‌ها",
        "diag_heading": "عیب‌یابی سلکتورها (فقط خواندنی)",
        "diag_symbol_label": "بررسی اختیاری الگوی نماد",
        "diag_btn": "بررسی سلکتورها",
        # Orders table
        "section_orders_label": "سفارش‌های زمان‌بندی‌شده",
        "orders_heading": "سفارش‌های زمان‌بندی‌شده و اجراشده",
        "orders_total": "{count} مورد",
        "orders_empty_1": "هنوز سفارشی در دفتر کل ثبت نشده است. از فرم بالا ایجاد کنید یا فایل",
        "orders_empty_2": "را وارد کنید.",
        "orders_table_caption": "فهرست سفارش‌های زمان‌بندی‌شده و اجراشده ایزی‌تریدر",
        "col_order_id": "شناسه سفارش",
        "col_symbol": "نماد",
        "col_side": "سمت",
        "col_qty_price": "تعداد × قیمت",
        "col_execute_at": "زمان اجرا",
        "col_mode_enabled": "حالت / وضعیت",
        "col_status_drift": "نتیجه و تاخیر",
        "col_actions": "تصاویر و عملیات",
        "currency_irr": "ریال",
        "badge_dry_run": "آزمایشی",
        "badge_live": "واقعی",
        "badge_enabled": "فعال",
        "badge_disabled": "غیرفعال",
        "badge_buy": "خرید",
        "badge_sell": "فروش",
        "badge_retry": "تلاش ≤{attempts} / {window}ms @ {interval}ms",
        "drift_label": "اختلاف زمان",
        "attempts_label": "تلاش",
        "btn_prewarm_shot": "تصویر آماده‌سازی",
        "title_prewarm_shot": "آماده‌سازی: {key}",
        "btn_result_shot": "تصویر نتیجه",
        "title_result_shot": "نتیجه ({status}): {key}",
        "btn_disable": "غیرفعال کردن",
        "btn_enable": "فعال کردن",
        "btn_go_live": "تغییر به واقعی",
        "btn_set_dry_run": "تغییر به آزمایشی",
        "confirm_go_live": "سفارش {key} به حالت ارسال واقعی (LIVE) تغییر یابد؟",
        "btn_cancel": "لغو",
        "btn_rearm": "بازگردانی به انتظار",
        "btn_delete": "حذف",
        "confirm_delete": "سفارش {key} برای همیشه از دفتر کل حذف شود؟",
        # Selectors result & logs
        "diag_region_label": "نتایج عیب‌یابی سلکتورها",
        "diag_caption": "نتایج بررسی سلکتورهای ایزی‌تریدر",
        "col_sel_group": "گروه سلکتور",
        "col_sel_matched": "سلکتور منطبق",
        "col_sel_count": "تعداد المان",
        "sel_no_match": "یافت نشد",
        "section_audit_label": "گزارش رویدادها",
        "logs_heading": "رویدادهای اخیر سیستم",
        "logs_refresh": "به‌روزرسانی گزارش‌ها",
        "logs_empty": "هنوز هیچ رویدادی ثبت نشده است.",
        "logs_region_label": "گزارش رویدادها",
        "logs_caption": "فهرست رویدادهای اخیر سیستم و سفارش‌ها",
        "col_time": "زمان",
        "col_level": "سطح",
        "col_order": "سفارش",
        "col_event": "رویداد",
        "col_details": "جزئیات",
        # Dialogs
        "confirm_title": "تأیید عملیات",
        "dialog_cancel": "انصراف",
        "dialog_confirm": "تأیید",
        "shot_title": "تصویر ثبت‌شده اجرا",
        "shot_close_aria": "بستن پیش‌نمایش",
        "shot_close": "بستن",
        "shot_img_alt": "تصویر صفحه اجرای ایزی‌تریدر",
        # Flash messages
        "flash_kill_activated": "کلید توقف اضطراری فعال شد — اجرای همه سفارش‌ها متوقف است.",
        "flash_kill_released": "کلید توقف اضطراری آزاد شد.",
        "flash_order_validation": "خطای اعتبارسنجی سفارش: {exc}",
        "flash_order_locked": (
            "سفارش «{order_id}» در وضعیت نهایی یا در حال اجرا قفل شده است؛ "
            "از شناسه سفارش جدید استفاده کنید."
        ),
        "flash_order_outcome": "سفارش «{order_id}» {outcome}.",
        "flash_order_same_symbol_pacing": (
            "سفارش «{order_id}» {outcome}. توجه: سفارش فعال دیگری روی «{symbol}» در فاصله "
            "کمتر از {min_ms} میلی‌ثانیه قرار دارد؛ کلیک‌های واقعی به‌صورت خودکار با فاصله "
            "حداقل {min_ms} میلی‌ثانیه اجرا می‌شوند."
        ),
        "outcome_inserted": "ثبت شد",
        "outcome_updated": "به‌روزرسانی شد",
        "flash_yaml_too_large": "حجم فایل YAML بیشتر از حد مجاز ۱ مگابایت است.",
        "flash_import_failed": "ورود فایل ناموفق بود: {exc}",
        "flash_import_ok": (
            "ورود انجام شد: {inserted} ثبت، {updated} به‌روزرسانی، {skipped} ردشده (قفل‌شده)."
        ),
        "flash_import_pacing_warn": (
            "ورود انجام شد: {inserted} ثبت، {updated} به‌روزرسانی، {skipped} ردشده (قفل‌شده). "
            "توجه: {conflicts} سفارش روی یک نماد هم‌پوشانی کمتر از {min_ms} میلی‌ثانیه دارند و "
            "به‌صورت خودکار فاصله‌گذاری می‌شوند."
        ),
        "flash_broker_clock_ok": (
            "اختلاف ساعت کارگزاری: {offset:+.1f} میلی‌ثانیه (RTT {rtt:.1f} ms، {source})."
        ),
        "flash_broker_clock_fail": "سنجش ساعت کارگزاری ناموفق بود: {warning}",
        "flash_delete_locked": "امکان حذف سفارش قفل‌شده «{order_key}» وجود ندارد.",
        "flash_state_uploaded": "فایل storage_state.json با {cookies} کوکی بارگذاری شد.",
        "flash_state_invalid": "فایل storage_state.json نامعتبر است: {exc}",
        "flash_session_result": "وضعیت نشست ({status}): {detail}",
        "flash_session_failed": "بررسی نشست ناموفق بود: {exc}",
        "flash_sel_need_state": (
            "پیش از بررسی سلکتورهای ایزی‌تریدر، فایل storage_state.json را بارگذاری کنید."
        ),
        "flash_sel_done": "بررسی سلکتورها با موفقیت انجام شد (فقط خواندنی).",
        "flash_sel_failed": "بررسی سلکتورها ناموفق بود: {exc}",
        # Account settings
        "account_heading": "تنظیمات حساب و هشدار تلگرام",
        "account_tg_label": "شناسه گفت‌وگوی تلگرام شخصی",
        "account_tg_hint": (
            "اختیاری: شناسه عددی (مثلاً 123456789) یا @channel برای دریافت هشدارهای اختصاصی شما."
        ),
        "account_tg_bot_unset": "توجه: متغیر سراسری TELEGRAM_BOT_TOKEN در .env تنظیم نشده است.",
        "account_tg_placeholder": "برای استفاده از پیش‌فرض سراسری خالی بگذارید",
        "account_tg_err": (
            "شناسه عددی چت (مثلاً 123456789) یا @username وارد کنید یا خالی بگذارید."
        ),
        "account_tg_save": "ذخیره شناسه تلگرام",
        "account_pw_toggle": "تغییر رمز عبور من",
        "account_pw_form_label": "تغییر رمز عبور داشبورد",
        "account_cur_pw": "رمز عبور فعلی",
        "account_cur_pw_err": "رمز عبور فعلی را وارد کنید.",
        "account_new_pw": "رمز عبور جدید",
        "account_new_pw_hint": "حداقل ۸ نویسه.",
        "account_new_pw_err": "رمز عبور باید حداقل ۸ نویسه باشد.",
        "account_confirm_pw": "تکرار رمز عبور جدید",
        "account_confirm_pw_err": "رمز عبور جدید را دوباره وارد کنید (حداقل ۸ نویسه).",
        "account_pw_save": "به‌روزرسانی رمز عبور",
        # Admin user management
        "admin_users_section_label": "مدیریت کاربران",
        "admin_users_heading": "مدیریت کاربران چندکاربره (مدیر)",
        "admin_users_desc": (
            "هر کاربر دارای دفتر کل سفارش‌ها، نشست ایزی‌تریدر (storage_state.json)، "
            "تصاویر ثبت‌شده، کلید توقف و شناسه تلگرام اختصاصی است."
        ),
        "admin_username_label": "نام کاربری",
        "admin_username_hint": "۲ تا ۳۲ نویسه لاتین: حروف، ارقام، _، .، -",
        "admin_username_err": (
            "از ۲ تا ۳۲ حرف لاتین، رقم، _، . یا - استفاده کنید و با حرف یا رقم شروع کنید."
        ),
        "admin_username_placeholder": "trader_ali",
        "admin_pw_label": "رمز عبور اولیه",
        "admin_pw_hint": "حداقل ۸ نویسه.",
        "admin_pw_err": "رمز عبور باید حداقل ۸ نویسه باشد.",
        "admin_tg_label": "شناسه تلگرام",
        "admin_tg_hint": "اختیاری (شناسه عددی یا @channel).",
        "admin_tg_err": "شناسه عددی چت یا @username معتبر وارد کنید.",
        "admin_role_legend": "نقش کاربری",
        "admin_role_user": "معامله‌گر (کاربر)",
        "admin_role_admin": "مدیر سیستم",
        "admin_add_user_btn": "افزودن کاربر",
        "users_table_heading": "کاربران ثبت‌شده",
        "users_total": "{count} کاربر",
        "users_table_caption": "فهرست کاربران داشبورد و وضعیت نشست ایزی‌تریدر",
        "users_region_label": "جدول کاربران ثبت‌شده",
        "col_username": "نام کاربری",
        "col_role": "نقش",
        "col_account": "حساب",
        "col_session": "نشست ایزی‌تریدر",
        "col_kill_switch": "کلید توقف",
        "col_orders_count": "سفارش‌ها",
        "col_telegram_id": "شناسه تلگرام",
        "col_user_actions": "عملیات",
        "badge_active": "فعال",
        "badge_no_file": "بدون فایل",
        "badge_paused": "متوقف",
        "badge_disarmed": "آماده",
        "btn_make_admin": "ارتقا به مدیر",
        "btn_make_user": "تغییر به کاربر",
        "confirm_role_change": "نقش کاربر «{username}» به «{role}» تغییر یابد؟",
        "btn_reset_pw": "بازنشانی رمز",
        "reset_pw_form_label": "بازنشانی رمز عبور برای {username}",
        "reset_pw_label": "رمز عبور جدید برای {username}",
        "reset_pw_placeholder": "رمز جدید (۸+ نویسه)",
        "btn_save": "ذخیره",
        "confirm_delete_user": (
            "کاربر «{username}» و فایل نشست ایزی‌تریدر او برای همیشه حذف شود؟"
        ),
        # Account & Admin flash messages
        "flash_tg_saved": "شناسه تلگرام شخصی شما ذخیره شد.",
        "flash_tg_cleared": (
            "شناسه تلگرام شخصی پاک شد (در صورت تنظیم مقدار سراسری استفاده می‌شود)."
        ),
        "flash_cur_pw_wrong": "رمز عبور فعلی نادرست است.",
        "flash_pw_mismatch": "رمزهای عبور جدید یکسان نیستند.",
        "flash_pw_updated": "رمز عبور داشبورد شما به‌روزرسانی شد.",
        "flash_role_invalid": "نقش باید «user» یا «admin» باشد.",
        "flash_user_created": "کاربر «{username}» با نقش ({role}) ایجاد شد.",
        "flash_user_not_found": "کاربر یافت نشد.",
        "flash_self_disable": "نمی‌توانید حساب کاربری فعال خودتان را غیرفعال کنید.",
        "flash_last_admin_disable": "امکان غیرفعال کردن آخرین حساب مدیر فعال وجود ندارد.",
        "flash_user_toggled_enabled": "حساب کاربر «{username}» فعال شد.",
        "flash_user_toggled_disabled": "حساب کاربر «{username}» غیرفعال شد.",
        "flash_self_role": "در زمان ورود نمی‌توانید نقش خودتان را تغییر دهید.",
        "flash_last_admin_role": "امکان تنزل نقش آخرین مدیر فعال وجود ندارد.",
        "flash_role_changed": "نقش کاربر «{username}» به «{role}» تغییر یافت.",
        "flash_pw_reset": "رمز عبور کاربر «{username}» بازنشانی شد.",
        "flash_self_delete": "نمی‌توانید حساب کاربری خودتان را حذف کنید.",
        "flash_last_admin_delete": "امکان حذف آخرین حساب مدیر فعال وجود ندارد.",
        "flash_user_delete_locked": (
            "امکان حذف «{username}» وجود ندارد: این کاربر سفارش ارسال‌شده/درحال‌ارسال/نامشخص دارد. "
            "به‌جای حذف، حساب را غیرفعال کنید."
        ),
        "flash_user_deleted": "کاربر «{username}» حذف شد.",
    },
}

_FA_ORDER_STATUSES: dict[str, str] = {
    "PENDING": "در انتظار",
    "PREWARMING": "در حال آماده‌سازی",
    "PREWARMED": "آماده‌شده",
    "SUBMITTING": "در حال ارسال",
    "SUBMITTED": "ارسال‌شده",
    "DRY_RUN_DONE": "آزمایشی انجام شد",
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
    "Not checked yet": "هنوز بررسی نشده است",
    "storage_state.json not uploaded yet": "فایل storage_state.json هنوز بارگذاری نشده است",
    "storage_state.json not found; login locally and upload it": (
        "فایل storage_state.json یافت نشد؛ ابتدا به‌صورت محلی وارد شوید و آن را بارگذاری کنید"
    ),
    "Unable to verify OS NTP sync status": "امکان بررسی وضعیت همگام‌سازی NTP سیستم‌عامل وجود ندارد",
    "Kernel reports clock is NOT NTP-synchronized (STA_UNSYNC)": (
        "هسته سیستم‌عامل گزارش می‌دهد ساعت با NTP همگام نیست (STA_UNSYNC)"
    ),
    "timedatectl reports NTPSynchronized=no": (
        "سرویس timedatectl همگام‌سازی NTP را غیرفعال گزارش می‌دهد"
    ),
    "unavailable": "نامشخص",
    "http-date": "هدر Date HTTP",
    "http-date-edge": "لبه ثانیه HTTP Date",
    "Broker HTTP response did not include a valid Date header": (
        "پاسخ HTTP کارگزاری فاقد هدر معتبر Date بود"
    ),
    "HTTP Date second boundary did not advance within 1.35s": (
        "مرز ثانیه هدر Date در ۱.۳۵ ثانیه تغییر نکرد"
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


def get_translations(lang: LangCode) -> dict[str, str]:
    """Return the full UI translation mapping for the given language."""
    return TRANSLATIONS[lang]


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
                "احراز هویت از طریق ورود تعاملی مرورگر انجام شد",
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
