# lithium-easytrader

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
  - `T - 60s`: Pre-warm page, select symbol/side, populate quantity & price, verify readback values, capture pre-warm screenshot.
  - `T`: Monotonic-clock precision wait and pre-bound submit click, logging millisecond drift and capturing result screenshot.
- **SEO 300 ms Rule & Fast-Open Execution**:
  - Enforces a strict `>= 300 ms` click-to-click minimum interval (`MIN_SYMBOL_ORDER_INTERVAL_MS=350` default with 50 ms jitter buffer) per `(user_id, symbol)` across both bounded early-rejection retries and concurrent same-symbol orders.
  - Supports bounded retries (`retry_max_attempts`, `retry_window_ms`, `retry_interval_ms`) only on explicit `error_indicators` matches—never after `UNKNOWN`.
  - Probes `d.easytrader.ir` HTTP `Date` headers (fast and second-edge modes) with optional clamped clock-offset compensation (`COMPENSATE_BROKER_CLOCK_OFFSET`).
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
