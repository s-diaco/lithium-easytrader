# Lithium-EasyTrader

Low-memory scheduled stock order executor and FastAPI + HTMX + Jinja2 control dashboard for **`https://d.easytrader.ir/`**, built to integrate cleanly with a Traefik v3 `selfhost` Docker Compose stack on Ubuntu VPS while keeping its own GitHub repository.

## Key Features

- **Low Memory Footprint (~50–80 MB idle)**: Single Python container (`uvicorn --workers 1`) running FastAPI, HTMX, Jinja2, SQLite (WAL), and one precision `asyncio` scheduler. Playwright Chromium launches **only on demand** around check/pre-warm windows (sharing one Chromium process across isolated per-user `BrowserContext`s) and shuts down immediately afterward.
- **Multi-Tenant Control Plane**:
  - `.env` (`DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD_HASH`) bootstraps the initial `admin` account on startup.
  - Admins can add, enable/disable, promote/demote, reset passwords for, or remove users via the Dashboard (**Admin: Multi-Tenant User Management**) or CLI (`create-user`, `list-users`, `set-password`, `set-user-status`).
  - Each user gets an isolated order ledger, `0600`-protected `data/sessions/user_<id>.json`, scoped execution screenshots, per-user **Kill Switch**, and optional personal **Telegram Chat ID** (while global `FORCE_DRY_RUN` still applies).
- **Legitimate Human-in-the-Loop Auth**: No CAPTCHA bypassing. Each user signs in directly from the **EasyTrader Session** card inside the Web Dashboard (**Log in to EasyTrader**, streaming an isolated per-user Chromium window over WebSocket where they enter credentials, CAPTCHA, and OTP), or can optionally run `lithium-easytrader login` locally and upload `storage_state.json` under **Advanced**.
- **Multi-Stage `Asia/Tehran` Precision Execution**:
  - `T - 10m`: Session health verification + alert if expired.
  - `T - 3m`: Background pre-open `oms-server-time` / `http-date-edge` round-trips, averaged with outliers dropped, for opening dispatch.
  - `T - 60s`: Pre-warm page, select symbol/side, populate quantity & price, verify readback values, capture pre-warm screenshot, and (in `in_page_fetch` mode) capture the order `POST` template locally pre-network.
  - Pre-`08:45:00` (optional, `OPEN_CLICK_LEAD_ENABLED=true`): Warm CORS `OPTIONS /core/api/v2/order` and sample click-to-send lead shortly before `08:45:00 - OPEN_CLICK_LEAD_GUARD_S`.
  - `T - 5s`: Warm authenticated in-page `oms-server-time` probe (or keep-alive for shared opens) to refine OMS clock offset and keep the connection hot.
  - `T`: Cooperative not-before wait with wall-clock recheck, durable claim, and pre-armed in-page click (`in_page`), direct `fetch` (`in_page_fetch`), or Playwright fallback (`single`); log claim and dispatch lateness separately.
- **SEO 300 ms Rule & Fast-Open Execution**:
  - Enforces a strict `>= 300 ms` click-to-click minimum interval (`MIN_SYMBOL_ORDER_INTERVAL_MS=350` default with 50 ms jitter buffer) per `(user_id, symbol)` across bounded early-rejection retries and concurrent same-symbol orders.
  - Supports bounded retries (`retry_max_attempts`, `retry_window_ms`, `retry_interval_ms`) respecting the minimum retry spacing and waiting while a prior `POST /core/api/v2/order` is still in flight (up to `retry_window_ms`), retrying only after an explicit retryable rejection (e.g., `8701`) and halting safely on unresolved timeouts, network failures, or ambiguous `HTTP 5xx`/unparseable responses so duplicates are never sent. Non-retryable explicit rejections and `UNKNOWN` final outcomes stop blind retries.
  - Measures broker clock offset via `oms-server-time` (with a `T - 5s` warm authenticated in-page probe) and falls back to `d.easytrader.ir` HTTP `Date` (`http-date-edge` / `http-date`). `COMPENSATE_BROKER_CLOCK_OFFSET` (default `false`) is always respected across all modes. Live opening dispatch supports `OPEN_CLICK_MODE=in_page` (default pre-armed absolute-epoch in-page timer click), `in_page_fetch` (opt-in direct in-page `POST` dispatch using a pre-network captured template), and `single` (Playwright `loc.click()` fallback). A dashboard **Probe Broker Clock** stays a check and does not shift live orders.
- **Financial Safety & Idempotency**:
  - `FORCE_DRY_RUN=true` default global safeguard + per-order `dry_run` flag.
  - `max_total_value` order value sanity cap.
  - Atomic SQLite claim (`SUBMITTING`) and `UNKNOWN` lock state so ambiguous outcomes never auto-retry blindly.
  - Emergency **Kill Switch** in the dashboard.
- **Protected Behind Public Traefik**: Scrypt password hashing, signed `HttpOnly` cookies, CSRF protection, login rate limiting, and strict CSP headers.

---

## Quick Start (Local Development & Session Capture)

```bash
# Recommended (with uv):
uv venv --python 3.12 --seed .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
playwright install chromium

# Or using standard Python venv (use --clear if replacing an existing .venv):
python3 -m venv --clear .venv
source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
```

Generate a dashboard password hash and session secret (run one command at a time since `hash-password` prompts interactively):

```bash
cp .env.example .env
lithium-easytrader hash-password
```

Then generate `SESSION_SECRET_KEY`:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Put `DASHBOARD_PASSWORD_HASH` and `SESSION_SECRET_KEY` in `.env` — **wrap `DASHBOARD_PASSWORD_HASH` in single quotes** so Docker Compose does not expand `$` signs (e.g., `DASHBOARD_PASSWORD_HASH='$scrypt$n=16384,r=8,p=1$...'`). For local plain HTTP testing, also set `SESSION_COOKIE_SECURE=false`.

Run tests:

```bash
pytest
```

Log in manually on your local machine to capture `data/storage_state.json`:

```bash
lithium-easytrader login
```

---

## Releases

Use [Conventional Commits](https://www.conventionalcommits.org/) (`feat:`, `fix:`, …). On push to `main`, release-please opens a release PR that bumps the package version and changelog; merging that PR creates the GitHub release and tag. Do not hand-edit the version.

---

## Production Deployment with `selfhost` Traefik Stack (Ubuntu VPS)

### 1. Ensure Host Clock NTP Sync

```bash
timedatectl status
# Recommended: enable chrony on Ubuntu
sudo apt-get update && sudo apt-get install -y chrony
chronyc tracking
```

### 2. Clone Alongside `selfhost_stack`

Keep this repo independent of `selfhost-cloud-compose-stack`:

```bash
git clone <your-github-repo-url> lithium-easytrader
cd lithium-easytrader
cp .env.example .env
mkdir -p data artifacts
# Container runs as non-root uid/gid 1000 (appuser)
chown -R 1000:1000 data artifacts
```

Edit `.env`:
- Set `EASYTRADER_DOMAIN` (e.g., `trader.yourdomain.com`, matching DNS pointing to your VPS).
- Set `TRAEFIK_SERVICES_TLS_CONFIG=tls.certresolver=letsencrypt` (matching your `selfhost` stack's `.env`).
- Set `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD_HASH`, and `SESSION_SECRET_KEY`.
- Keep `SESSION_COOKIE_SECURE=true` and `FORCE_DRY_RUN=true` initially.

Verify which Docker network `traefik` is attached to on the VPS:

```bash
docker inspect traefik --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}'
```

If it outputs `selfhost_default`, no network change is needed; otherwise set `SELFHOST_TRAEFIK_NETWORK=<network_name>` in `.env`.

### 3. Build & Start

```bash
docker compose up -d --build
docker compose logs -f
```

*(Alternatively, if you prefer managing it inside `selfhost_stack`'s `COMPOSE_FILE`, see `deploy/selfhost-overlay.yml`.)*

---

## Mandatory Pre-Live Verification Checklist

Before ever setting `FORCE_DRY_RUN=false` or disabling `dry_run` on an order:

1. **Connect EasyTrader Session** via the Dashboard (**Log in to EasyTrader** button, or **Advanced: Upload `storage_state.json` manually** captured locally via `lithium-easytrader login`) and click **Verify Session Now** (`VALID`).
2. **Verify EasyTrader DOM Selectors**: Run **Verify Selectors** in the Dashboard (or `lithium-easytrader verify-selectors --symbol فولاد`) and update any `[VERIFY_AGAINST_LIVE_SESSION]` selectors in `selectors.yaml` to match the current EasyTrader UI.
3. **Run a Dry-Run Order**: Schedule a test order 2–3 minutes ahead with `dry_run: true`, confirm the pre-warm screenshot shows the exact right symbol, side, quantity, and price, and confirm `DRY_RUN_DONE` completes cleanly near `0 ms` drift.
4. **Confirm NTP Sync**: Verify the Dashboard **NTP Clock Sync** card reports `SYNCHRONIZED`.
5. Only then set `FORCE_DRY_RUN=false` in `.env` and restart (`docker compose up -d`), keeping `max_total_value` tight on every live order.
6. **Check Live Order Status & Queue (Read-Only)**: After an order runs, click **EasyTrader status** on the Orders panel (or run `lithium-easytrader broker-orders --user <username> [--symbol <symbol>] [--json]`) to inspect open orders, exact OMS registration time, and queue position / volume ahead without logging or displaying sensitive broker IDs/ISINs.

---

## Managing Multiple Users

1. **Sign in as Admin** using the initial account bootstrapped from `DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD_HASH` in `.env`.
2. **Add users** in the Dashboard under **Admin: Multi-Tenant User Management**, or via CLI:
   ```bash
   lithium-easytrader create-user --username alice --role user --telegram-chat-id 123456789
   lithium-easytrader list-users
   lithium-easytrader set-password --username alice
   lithium-easytrader set-user-status --username alice --disable
   ```
3. **Per-user EasyTrader session:** Each user signs into their own Dashboard account and clicks **Log in to EasyTrader** (no local Python or CLI install needed). If the VPS IP cannot reach `login.emofid.com` directly, configure `PLAYWRIGHT_PROXY_SERVER` in `.env` or fall back to uploading a locally captured `storage_state.json` via **Advanced**.
4. **Alerts & passwords:** Each user can set or clear their own **Personal Telegram Chat ID** and update their password from **Account & Telegram Alerts** (`TELEGRAM_BOT_TOKEN` must still be set in `.env` for Telegram delivery).

## Submission timing and outcome evidence

### First scheduled submission: not before `execute_at`

The scheduled `execute_at` stays the open instant. With no fresh edge sample the
first live click is gated by the timezone-aware **host clock** (no offset is
applied), which is a not-before time, not a broker-arrival promise. Preparation binds the normal
Playwright locator and prepares outcome evidence before waiting. The scheduler
waits cooperatively without busy-spinning, rechecks wall time after each monotonic
sleep (including after a backward clock step), and keeps the durable atomic claim
at or after the deadline. After any same-symbol pacing, a final time/policy gate
checks stop, kill switch, user/order enablement, and the prepared ticket again.
Changed ticket fields at claiming fail closed instead of submitting stale inputs.
Retries use the authoritative retry settings returned by the claim.

Live schedules require a verified synchronized host clock with no warning from
`check_clock_sync(MAX_CLOCK_DRIFT_MS)`. Inspection runs during prewarm, not at the
trigger, and does not change the clock or NTP configuration. Unsynchronized,
unavailable, or warning states fail with `clock_health_unverified`; dry runs still
proceed and record clock health. This is an admission check at prewarm, not
continuous monitoring or proof that the broker's clock agrees with the host.
Reported clock errors are estimates, not guaranteed error bounds.

For `*.easytrader.ir` hosts, `BROKER_SERVER_TIME_URL` defaults to the OMS
millisecond server-time endpoint
(`https://api-mts.orbis.easytrader.ir/easy/api/account/server-time/<epoch_ms>`,
returning 1 ms `oms-server-time` samples, or set `"off"` to disable) and
seamlessly falls back to HTTP `Date` (`http-date-edge` / `http-date`). HTTP
`Date` is a web-server clock observation, **not an exchange admission clock**.
A few minutes before the order's open, the scheduler runs several pre-open
round-trip checks, drops round-trip stalls and offset outliers,
and averages the rest. Only samples from that pre-open window
place the opening clicks. Pre-warm also passively logs `oms_server_time` when
observed in `order_prewarmed`. A dashboard **Probe Broker Clock** remains a check:
it still stores a ledger sample, and a coarse `http-date` probe still cannot
overwrite a fresh high-precision sample there, but the order does not read that sample.
The batch runs in the background, not on the scheduler loop, and it is skipped
when too little time remains before the open. A failed batch is tried once
more and logged as a warning.

`COMPENSATE_BROKER_CLOCK_OFFSET` (default `false`) is **always respected** across
all `OPEN_CLICK_MODE` values and is never silently overridden. When it is
enabled and a fresh pre-open `oms-server-time` or `http-date-edge` average exists, `center_at` is
shifted by the clamped offset; otherwise `center_at` stays on the host clock
(`execute_at`). Positive offset advances, negative delays. Average Playwright
click latency is not subtracted.

`OPEN_CLICK_MODE` controls how the opening click is dispatched for live
orders (`in_page` by default):

- `in_page` (default): one click pre-armed inside the page (`OPEN_CLICK_ARM_LEAD_MS` =
  200 ms early) using an absolute wall-epoch target (`targetEpochMs - Date.now()`
  plus a `performance.now()` rearm loop and a bounded final short spin) so claim,
  policy checks, Playwright IPC latency, and timer coalescing do not delay dispatch.
- `in_page_fetch` (opt-in): installs a pre-network `fetch`/`XMLHttpRequest` capture
  hook via `page.add_init_script`, clicks submit once during prewarm (returning a
  synthetic `8701` locally without touching the network) to capture EasyTrader's
  exact `POST /core/api/v2/order` template and safe headers in memory, and dispatches
  directly via `window.fetch` from the same bounded spin-timer (refreshing UTC
  `createDateTime` and any fresher in-memory `Authorization` header). Never subtracts
  Angular click-to-send lead (only optional `min(rtt/2, 50) - safety_margin_ms` when
  `OPEN_CLICK_LEAD_INCLUDE_ONE_WAY=true`). Keep `OPEN_CLICK_LEAD_ENABLED=true` to warm
  CORS `OPTIONS /core/api/v2/order` and populate fallback click lead. Automatically
  falls back to `in_page` if template/auth capture is unavailable; fails closed as
  `UNKNOWN` if a capture request ever escapes to the network or as `FAILED`
  (`order_fetch_template_restore_failed`) if ticket inputs cannot be verified/restored
  after capture. Templates stay strictly in memory and are cleared on page close.
- `direct_http` (opt-in): reuses the same pre-network template capture hook during
  Chromium prewarm (plus URL-matching cookies, `Origin`, `Referer`, and `User-Agent`
  held strictly in memory), skips `measure_click_to_send` when the template is ready,
  warms a dedicated per-order keep-alive HTTP/1.1 `httpx.AsyncClient` against
  `GET /easy/api/account/server-time/<epoch_ms>` at `T - 5s`, and dispatches directly
  from Python using a bounded spin-timer (`SPIN_LEAD_MS = 5`, `MAX_SPIN_MS = 12`),
  bypassing Chromium and the Service Worker. If the `T - 5s` direct HTTP warmup fails,
  logs `direct_http_warmup_unavailable` and automatically falls back to `in_page_fetch`
  (`fallback_reason: "direct_http_warmup_failed"`); if template capture failed, falls
  back to `in_page` (`fallback_reason: "fetch_template_unavailable"`). Retries only on
  explicit retryable rejections (`8701`), failing closed to `UNKNOWN` on timeouts,
  network errors, HTTP `5xx`, or ambiguous payloads.
- `single` (fallback): one Playwright `loc.click()` at/after `center_at` (if
  `isTrusted: true` is ever required).

`OPEN_TARGET_BIAS_MS` (default `0`, range `-200..200`) applies a signed millisecond
shift across all opening modes (`click_moment = center_at - lead_ms + bias_ms`):
negative values fire earlier (advance) and positive values fire later (delay). Using
negative bias with `retry_max_attempts < 2` logs `open_target_bias_with_single_attempt`.

Right before live opening dispatch (`T - 5s`), the scheduler runs a warm authenticated
`GET /easy/api/account/server-time/<epoch_ms>` probe (directly on each order's
`httpx.AsyncClient` in `direct_http` mode, or in-page otherwise, reusing EasyTrader's
same-origin `Authorization` header passively captured in memory during prewarm — never
logged or persisted — to upgrade `http-date-edge` to `oms-server-time` when
RTT-compensated samples succeed, or issuing a single keep-alive for subsequent orders
sharing the open) to keep the connection hot into `08:45:00`.

An admin can change `OPEN_CLICK_MODE`, `COMPENSATE_BROKER_CLOCK_OFFSET`,
`OPEN_TARGET_BIAS_MS`, `OPEN_CLICK_LEAD_ENABLED`, `OPEN_CLICK_LEAD_SAFETY_MARGIN_MS`,
`OPEN_CLICK_LEAD_ESTIMATOR` (`min` or `median`), and `OPEN_CLICK_LEAD_INCLUDE_ONE_WAY`
from Diagnostics → Safety settings (`OPEN_CLICK_LEAD_ENABLED` is automatically
turned off and disabled when `OPEN_CLICK_MODE` is `single`). Choices are
stored in the ledger and override `.env` until changed again, including after a
process restart. The running scheduler reads them when it plans the next open,
so no restart is required for changes to take effect.

When opt-in `OPEN_CLICK_LEAD_ENABLED=true` is enabled for `in_page` / `in_page_fetch`
(or `direct_http` when template capture fell back) orders scheduled on or after
`08:45:00` Tehran time, the scheduler waits until shortly before
`08:45:00 - OPEN_CLICK_LEAD_GUARD_S`, runs `1` warmup click plus `OPEN_CLICK_LEAD_PROBES`
(default `3`) pre-open clicks using a tick-aligned out-of-band `probe_price`, verifies
`isSuccessful=false` and full ticket restoration (failing closed if restore fails or a
probe is ever accepted), and for `in_page` (or fallback) shifts the planned click earlier by
`max(0, estimator(kept_warm) + one_way_lead - OPEN_CLICK_LEAD_SAFETY_MARGIN_MS)`
(where `estimator` is `min` or `median`, and optional `one_way_lead` is half of measured
pre-open RTT capped at `50 ms`). When `in_page_fetch` or `direct_http` is active,
dispatch skips `estimator(kept_warm)` and applies only `0 ms` or optional
`max(0, one_way_lead - OPEN_CLICK_LEAD_SAFETY_MARGIN_MS)` (plus `OPEN_TARGET_BIAS_MS`).

Playwright actionability, durable safety checks, OS scheduling, browser
processing, and network transit still cause positive lateness. Exact broker
receipt, acceptance, and queue position cannot be guaranteed by this
implementation.

`order_execution_summary` records `scheduled_not_before_at`, `effective_target_at`,
clock health/source/observation time, requested/clamped/applied compensation with
selected `source` / decision `reason`, `open_click_fresh`, `open_click_mode`,
`open_click_configured_mode`, `open_click_fallback_reason`, `open_click_at`,
`open_click_rtt_ms`, `open_click_one_way_ms`, `open_click_sample_at`,
`open_click_center_reason`, `open_click_lead_ms`, `open_click_lead_sample_at`,
`open_click_lead_fresh`, `open_click_lead_reason`, `open_click_lead_estimator`,
`open_click_lead_one_way_ms`,
`claim_started_at`, `claim_completed_at`,
`claim_duration_ms`, `final_gate_completed_at`, `click_started_at`,
`planned_click_at`, `planned_click_drift_ms`, `observed_order_post_sent_at`, and
`observed_click_to_send_ms`. `click_start_drift_ms` is relative to the original entered time, not a
compensated deadline. `first_browser_event_ms`, when observed, is page-relative
`performance.now()`, **not host time**. These non-authoritative diagnostics are
persisted after finalization; their failure cannot change the finalized
execution result.

### Retry spacing and result detection

`retry_interval_ms=350` is a **minimum spacing**, not a promise of one accepted
order every 350 ms. Browser actionability, same-symbol contention, confirmation,
and broker response time can delay a click. Independently scheduled orders run
concurrently on separate pages; waiting for one result does not hold another
order's response path. Same-user/symbol pacing still applies.

Safety retries of one intended order require fresh rejection evidence and remaining
attempt/time budget. Later retry clicks also wait while a prior
`POST /core/api/v2/order` is still in flight (up to `retry_window_ms`) and halt
safely if that request times out unresolved, fails at the network layer, or
returns an ambiguous response (`HTTP 5xx` / unparseable body) without risking
duplicate orders. The retry window is rechecked after pacing, immediately
before those later clicks. There are no catch-up bursts. A raised submit click is ambiguous:
it may have dispatched, so it is not followed by a fallback click. `UNKNOWN` is
never automatically retried. Later retries still do not overlap.

For live orders, `POST /core/api/v2/order` JSON responses are parsed asynchronously
(`evidence_source="broker_api"`) for `isSuccessful`, `omsError[].code`/`name`, and
truncated `message` as authoritative acceptance/rejection evidence (never logging IDs,
tokens, cookies, auth headers, or request payloads). HTTP `5xx` responses without
explicit JSON `isSuccessful: false` or `omsError` stay `UNKNOWN` and are never
auto-retried. Alongside API evidence, the adapter arms a bounded DOM mutation journal
during prewarm. The actual submit click starts a new evidence generation. Fresh
notifications—including reused nodes and short-lived contextual CSS notifications—can be retained while the
click/confirmation call is still running. Unchanged pre-existing messages are
ignored. Native Playwright text selectors remain supported as a bounded fallback;
a contextual `CSS:has-text('literal')` subset is also observed in-browser.
Generic text-only error matches, conflicting evidence, and journal overflow stay
`UNKNOWN`. Navigation/closed pages and missing signals are not proof of rejection.
A message with no observable DOM change can still be missed. Selectors must still
be verified against the actual broker UI; this is not broker response/history
reconciliation. `SUBMITTED` means observed submission acceptance, **not a fill**.

Inspect structured `open_edge_average_ready`, `open_oms_clock_ready`,
`open_oms_clock_unavailable`, `click_to_send_ready`, `order_fetch_template_ready`,
`order_fetch_template_unavailable`, `order_fetch_template_escaped`,
`order_fetch_template_restore_failed`, `broker_clock_probed`,
`order_attempt_timing`, and `order_execution_summary` audit events through
the dashboard **Activity** panel or admin CSV export (`/activity/export`).
They distinguish scheduler claim drift from first click-call drift and include
phase durations, click-call gaps, dispatch method, button-disable transitions,
matched selector and truncated matched text, up to 8 observed DOM/API signals with
post-click elapsed times, retry-window remaining, non-sensitive mutating HTTP
request/response metadata (host, path without query strings, status, `Date`
header, response RTT, `isSuccessful`, `oms_errors`, and truncated `message`),
and reason/retry-stop codes. Examples include
`fresh_indicator`, `broker_api_accepted`, `broker_api_rejected`,
`no_fresh_signal`, `weak_error_indicator`,
`conflicting_or_overflowed_evidence`, `observer_unavailable`,
`click_call_exception`, `inflight_order_post_unresolved`,
`ambiguous_order_post_response`, `retry_aborted`, and `retry_window_expired`.

Python wall-clock timestamps label application calls; monotonic offsets measure
elapsed durations. Browser `performance.now()` values label DOM events in a
separate clock domain. **None is a broker receipt or network-send timestamp.**
Diagnostic audit records are persisted after order finalization, so their
`observed_at`/captured timestamps—not the later audit creation time—describe the
event. Buffered diagnostics may be lost on a process crash; durable ledger claims
and UNKNOWN recovery remain the execution safeguards. Request/response bodies,
order/account IDs, cookies, auth headers, and query strings are not persisted.

### Browser resources

The server defaults to `PLAYWRIGHT_HEADLESS=true`: one shared on-demand Chromium
browser instance, isolated per-user contexts, and one page per active order.
Chromium can have multiple child processes even with one browser instance.
Dashboard login is a CDP stream from the same headless browser, not another GUI
browser. Only the optional local `login` CLI helper explicitly opens a headful
browser. Do not launch that helper as a persistent production service.

Order pages stay resident through prewarm and result detection for timing
reliability, then close. Immediate cleanup never closes another active lease;
otherwise `BROWSER_IDLE_CLOSE_SECONDS` bounds idle retention. Acquisition failures,
cancellation, and idle shutdown release owned resources. `browser_resources` logs
report context/page/lease counts at lifecycle boundaries. Container memory limits
and idle defaults are unchanged; actual production RAM savings must be measured
rather than inferred from local tests.
