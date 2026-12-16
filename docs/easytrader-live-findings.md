# Live EasyTrader Console & Network Findings

Sanitized engineering record of live browser diagnostics captured against `https://d.easytrader.ir/` for future optimization, selector tuning, and live market-hours testing. All order IDs, account/session tokens, cookies, headers, query parameters, ISINs, and personal values are excluded or redacted.

---

## 1. Context & Capture Conditions

- **Date & time:** `2026-12-16` (`~04:45–04:47 UTC`, outside TSE trading hours `08:45–12:30 Asia/Tehran`).
- **Source artifacts analyzed:**
  - `console.txt`: Initial DevTools console script checking submit button clickability (`setTimeout`).
  - `console-v2.txt`: Async DevTools console harness testing two programmatic `btn.click()` calls `+57.0 ms` apart (`n=1` at `388011.9 ms`, `n=2` at `388068.9 ms`) and snapshotting button DOM state across six intervals (`before_1`, `sync_after_1`, `+10ms`, `before_2(+40ms)`, `sync_after_2`, `+50ms`).
  - `dev-network-har.txt`: Chrome DevTools Network HAR capture (`39` entries total).
- **DevTools cache header note:** Because DevTools sent `cache-control` / `pragma` headers (typical when *Disable cache* is enabled), CORS `OPTIONS` preflight requests repeated on requests even though responses returned `Access-Control-Max-Age: 1728000` (20 days).

---

## 2. Submit Button & Click Dispatch Findings (`console.txt`, `console-v2.txt`)

- **Matched selector & element metadata:**
  - Selector: `[data-cy^='oms-order-form-submit-button-'] button`
  - Parent attribute: `data-cy="oms-order-form-submit-button-buy"`
  - Button text: `"ارسال خرید"`
- **Programmatic click acceptance:** `btn.click()` (`isTrusted: false`) is accepted by the EasyTrader UI and dispatches `POST /core/api/v2/order`.
- **No self-disable transition:** Across all six snapshots (`before_1` through `+50ms`, spanning `+57.0 ms` between Click 1 and Click 2):
  - `disabled` stayed `false`
  - `aria-disabled` stayed `"false"`
  - CSS class list remained unchanged (`active:bg-green-700 ... disabled:cursor-not-allowed ...`)
- **Implication for `OPEN_CLICK_MODE`:** Because the submit button does not disable itself after a click and `POST /core/api/v2/order` carries no client-generated idempotency UUID, `OPEN_CLICK_MODE=pair` risks submitting duplicate orders if both clicks land after market open (only one logical `POST` appeared during this off-hours capture, so client-side throttling/deduplication during live market hours is unproven). Prefer `OPEN_CLICK_MODE=in_page` over `pair` until deduplication is verified live.

---

## 3. Order Submission Network Architecture (`POST /core/api/v2/order`)

- **Endpoint:** `POST https://api-mts.orbis.easytrader.ir/core/api/v2/order` (cross-origin from `https://d.easytrader.ir`).
- **Service Worker intercept:**
  - EasyTrader runs a Service Worker (`_workerStart: 0.003 ms`, `_workerFetchStart: 0.39 ms`) that intercepts API fetches and attaches auth credentials.
  - Each logical request appears twice in Chrome HAR captures: once for page → Service Worker, and once for Service Worker → network.
- **CORS preflight (`OPTIONS`):**
  - Request headers: `access-control-request-headers: authorization,content-type`, `access-control-request-method: POST`.
  - Response: `HTTP 204`, `Access-Control-Allow-Methods: GET, POST, OPTIONS, PUT, DELETE`, `Access-Control-Max-Age: 1728000`.
  - **Observed latency impact:** `OPTIONS /core/api/v2/order` took `260.7 ms` (`wait: 256.1 ms`), holding the `POST` in queue (`blocked: 267.8 ms`) before the `288.0 ms` OMS wait (`557.2 ms` network total / `562.2 ms` Service Worker total). On a fresh browser context at market open, an uncached CORS preflight adds ~`260 ms` to the very first order POST unless warmed beforehand.
- **Request JSON schema (keys & types only):**
  ```json
  {
    "order": {
      "price": "int",
      "quantity": "int",
      "side": "int",
      "validityType": "int",
      "createDateTime": "str",
      "commission": "float",
      "symbolIsin": "str",
      "symbolName": "str",
      "orderModelType": "int",
      "totalValue": "int",
      "orderFrom": "int"
    }
  }
  ```
- **Response JSON schema & HTTP 200 rejections:**
  - Even on business rejections, OMS returns `HTTP 200` with a JSON envelope:
    ```json
    {
      "isSuccessful": false,
      "id": "<redacted:str>",
      "message": "8701: ساعت مجاز ثبت سفارش از 08:45 تا 12:30 است. ",
      "omsError": [
        {
          "error": "ساعت مجاز ثبت سفارش از 08:45 تا 12:30 است. ",
          "code": 8701,
          "name": "OmsCustomError"
        }
      ]
    }
    ```
  - Error code `8701` (`OmsCustomError`) indicates submission outside allowed trading hours (`08:45–12:30`).
  - **Privacy rule:** Never persist `id`, order/account identifiers, tokens, cookies, auth headers, or request payloads in logs or CSV exports.

---

## 4. OMS Millisecond Server-Time & Other Observed Endpoints

- **OMS server-time endpoint (`GET`):**
  - Path: `GET https://api-mts.orbis.easytrader.ir/easy/api/account/server-time/<client_epoch_ms>`
  - Behavior: Polled automatically by the SPA roughly every `60 s` (`04:45:46Z`, `04:46:45Z`, `04:47:46Z`).
  - Response (`HTTP 200`): `{"diff": <int_ms>, "serverTimestamp": <int_epoch_ms>}` where `diff == serverTimestamp - client_epoch_ms` at 1 ms resolution (`+2833 ms`, `+2809 ms`, `+2850 ms` observed on the uncalibrated browser host; network `wait: 233.7–303.3 ms`).
- **Other observed endpoints (`39` HAR entries summary):**
  - `GET api-mts.orbis.easytrader.ir/core/api/order` (`HTTP 200`, `wait: 301.6 ms`): returns `{"orders": [...], "algoSuffixCharacters": "..."}` — candidate future read-only reconciliation endpoint for `UNKNOWN` execution outcomes.
  - `GET api-mts.orbis.easytrader.ir/easy/api/symbol-analysis/ind-inst` & `ind-trading-trend`: background market widgets polled every ~`60 s`.
  - `POST apm.easytrader.ir/intake/v2/rum/events` (`HTTP 202`): Elastic RUM browser telemetry; must never be treated as an order submission.

---

## 5. Implemented Changes (PR #37) & Next Live Checks

### Changes implemented from these findings (PR #37)
- **OMS Millisecond Clock Sync (`oms-server-time`):** Probes `BROKER_SERVER_TIME_URL` (defaulting to `/easy/api/account/server-time/<epoch_ms>` for `*.easytrader.ir`, `"off"` to disable) with fallback to `http-date-edge` / `http-date`, protects high-precision samples in the SQLite ledger, propagates `source` through pre-open averaging, and passively logs `oms_server_time` during `order_prewarmed`.
- **Authoritative Order API JSON Parsing (`broker_api`):** Asynchronously parses `POST /core/api/v2/order` responses (`isSuccessful`, `omsError[].code`/`name`, truncated `message` — excluding IDs/tokens/headers/cookies/query strings) for immediate acceptance/rejection detection (`api:order:...`), retry on `8701`, and sanitized telemetry in `activity.csv` while keeping ambiguous `5xx` responses without explicit API rejection as `UNKNOWN`.
- **Admin Web UI Execution Timing Settings:** Exposes `OPEN_CLICK_MODE` and `COMPENSATE_BROKER_CLOCK_OFFSET` in Diagnostics (`#exec-settings-form` -> `POST /diagnostics/execution-settings`), applying changes live and persisting them across restarts in SQLite `app_state`.

### Recommended starting configuration
- Set `OPEN_CLICK_MODE=in_page` and `COMPENSATE_BROKER_CLOCK_OFFSET=false` initially until live `activity.csv` exports confirm how `oms-server-time` aligns with the OMS exchange open window (`8701`).

### Checklist for future live market-hours (`08:45–12:30`) verification
1. **Confirm live order JSON envelopes:** Verify exact `POST /core/api/v2/order` JSON shapes on a real `isSuccessful: true` acceptance and on additional `omsError` rejection codes (SEO 300 ms rate limit, price tick/band errors, insufficient buying power).
2. **Test Broker Clock Probe from production VPS:** Click **Probe broker clock** in Dashboard Diagnostics on the deployment host to verify whether `GET /easy/api/account/server-time/<ms>` succeeds unauthenticated (`oms-server-time`) or falls back cleanly to `http-date-edge`.
3. **Verify DOM fallback selectors:** Capture live DOM toast notifications during submission to confirm/tune `success_indicators` and `error_indicators` in `selectors.yaml` alongside `broker_api`.
4. **Inspect `OPTIONS` preflight & evaluate read-only reconciliation:** Check `http_responses` in `activity.csv` for first-click `OPTIONS` latency on a fresh Playwright context, and consider adding read-only `GET /core/api/order` reconciliation for resolving `UNKNOWN` orders.
