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
- `OPEN_CLICK_MODE=in_page` (default; `pair` removed, `single` retained as Playwright fallback) and `COMPENSATE_BROKER_CLOCK_OFFSET=false` initially until live `activity.csv` exports confirm how `oms-server-time` aligns with the OMS exchange open window (`8701`).
- Phase 1 single-click calibration uses an absolute-epoch in-page timer (`targetEpochMs - Date.now()` with `OPEN_CLICK_ARM_LEAD_MS=80`) and logs `planned_click_at`, `planned_click_drift_ms`, `observed_order_post_sent_at`, and `observed_click_to_send_ms` in `order_execution_summary`.

### Verification progress (updated after live VPS tests)
1. **Confirm live order JSON envelopes (verified `2026-12-16`):** Live acceptance returns `{"isSuccessful": true}`; out-of-band price rejection returns `HTTP 200` `{"isSuccessful": false, "omsError": [{"code": 7003, "name": "PriceIsNotInRangeError"}], "message": "7003: قیمت خارج از محدوده مجاز می‌باشد"}`. Remaining: confirm additional rejection codes (SEO 300 ms rate limit, insufficient balance) as encountered.
2. **Test Broker Clock Probe from production VPS (verified `2026-12-16`):** Unauthenticated VPS `Probe broker clock` falls back to `http-date-edge` (`~5.6–6.9 ms` RTT), while `GET /easy/api/account/server-time/<ms>` succeeds (`HTTP 200`) inside the authenticated browser prewarm session.
3. **Fix `weak_error_indicator` vs `broker_api` race (fixed — `2026-12-16`):** `_poll_submission_outcome` in `src/lithium_easytrader/adapter.py` now keeps polling across `confirm_wait_ms` on `weak_error_indicator` (and weak fallback error matches) so `broker_api` outcomes and strong DOM signals are not preempted, re-checks `_ApiOutcomeBuffer` immediately after DOM reads, and passes `since_ver` captured right after `_eval_api()` into wait helpers to prevent missed wakeups.
4. **Check VPS NTP tracking & DOM toast selectors (open):** Inspect `chronyc tracking` / `timedatectl timesync-status` on the VPS regarding the `16–94 ms` `linux-adjtimex` swing, inspect result screenshots to tighten `selectors.yaml` contextual CSS toast selectors, and optionally add warm in-page `fetch()` sampling for `/easy/api/account/server-time/<ms>`.

---

## 6. Production VPS Live Market-Hours Test Findings (`2026-12-16 09:14–09:33 Asia/Tehran`)

Sanitized summary of live production VPS runs executed during TSE market hours with `OPEN_CLICK_MODE=in_page` and `COMPENSATE_BROKER_CLOCK_OFFSET=false` (data extracted from `activity.csv` across `3-Scheduled`, `Guaranteed-Rejection-Live-Order`, and `Tiny-Limit-Order`).

### Admin UI & Persistence
- Switching **Open click mode** to `in_page` (`09:14:22`) and **Clock compensation** to `off` (`09:14:24`) emitted `open_click_mode_changed` and `execution_settings_updated`, took effect immediately without restart, and persisted across browser reload and container restart via SQLite `app_state`.

### VPS Clock & Network Latency Observations
- **Ultra-low Iran-VPS latency (`http-date-edge`):**
  - Dashboard probes (`09:16:32`, `09:16:58`): `rtt_ms` = `6.18 ms` and `5.63 ms`; offsets = `+10.39 ms` and `+16.85 ms`.
  - Pre-open `open_edge_average_ready` batches (`T-3m` / `T-1m`): averaged `rtt_ms` = `6.13–6.91 ms` (`one_way_ms` = `3.06–3.45 ms`) and offsets = `-0.95 ms`, `+4.40 ms`, and `+6.36 ms`. The outlier filter cleanly rejected a `188.92 ms` RTT stall on the `09:23:45` dry-run batch (`probes_kept: 4`, `probes_dropped: 1`).
- **Authenticated `oms_server_time` in prewarm vs `diff_ms` cold-latency trap:**
  - During `order_prewarmed` (authenticated Service Worker context), `GET /easy/api/account/server-time/<client_ms>` succeeded with `HTTP 200` on both live runs while unauthenticated VPS `httpx` GET fell back to `http-date-edge`:
    - `09:30:05.054`: `diff_ms: 313.0`, `observed_at - client_ms = +503.2 ms`, `serverTimestamp - observed_at = -190.2 ms`
    - `09:32:05.586`: `diff_ms: 678.0`, `observed_at - client_ms = +762.7 ms`, `serverTimestamp - observed_at = -84.7 ms`
  - **Key takeaway:** EasyTrader's `diff` value (`serverTimestamp - client_ms`) includes cold connection/TLS/CORS/Service Worker queuing latency and **must never be used raw as a clock offset**. Only symmetric, warm RTT-compensated probes (`serverTimestamp - (t0 + rtt/2)`) are accurate.
- **Host OS NTP (`linux-adjtimex`):** Reported `synchronized: true` and `estimated_error_ms: 0.0`, while `offset_ms` drifted across `16.31 ms` (`09:24`) → `93.77 ms` (`09:30`) → `74.16 ms` (`09:32`). Check `chronyc tracking` / `timedatectl timesync-status` on the VPS so host kernel drift stays tightly bounded (`< 1–5 ms`).

### Live Execution Runs (`in_page`, `COMPENSATE_BROKER_CLOCK_OFFSET=false`)
- **Scheduled Dry-Run (`3-Scheduled`, `09:25:00`):**
  - Completed `DRY_RUN_DONE` cleanly with `claim_duration_ms: 6.583 ms`, `trigger_drift_ms: +6.92 ms`, `exec_duration_ms: 192.4 ms`.
- **Guaranteed Rejection (`Guaranteed-Rejection-Live-Order`, `09:31:00`, out-of-band price):**
  - Claimed at `09:30:59.971` (`claim_duration_ms: 10.184 ms`); in-page click dispatched at `09:31:00.012` (`click_start_drift_ms: +12.404 ms`, JS handler duration `49.7 ms`, `button_disabled_before: false`, `button_disabled_after: false`).
  - `POST /core/api/v2/order` sent at `09:31:00.073` (`sent_offset_ms: 101.78 ms`) and completed at `09:31:00.156` (`response_rtt_ms: 83.16 ms`, `status: 200`, `date_header: null`).
  - `http_responses` cleanly captured the sanitized rejection: `isSuccessful: false`, `oms_errors: [{"code": 7003, "name": "PriceIsNotInRangeError"}]`, `message: "7003: قیمت خارج از محدوده مجاز می‌باشد"`.
  - **Race bug discovered (`weak_error_indicator` vs `broker_api`):** At `+194.0 ms` post-click, EasyTrader rendered `"خطا در سفارش"` matching weak selector `:text('خطا')`. Because `_poll_submission_outcome` returned immediately on `evidence.reason == "weak_error_indicator"` (`UNKNOWN`) before the async `resp.json()` task updated `_ApiOutcomeBuffer`, the order finalized as `UNKNOWN (weak_error_indicator)` despite OMS explicitly returning `isSuccessful: false` (`7003`). **Must fix before relying on retries at `08:45:00`** (or an `:text('خطا')` toast on `8701` will halt retries as `UNKNOWN`).
- **Minimal Acceptance (`Tiny-Limit-Order`, `09:33:00`):**
  - Claimed at `09:32:59.970` (`claim_duration_ms: 9.263 ms`); in-page click dispatched at `09:33:00.033` (`click_start_drift_ms: +32.52 ms`, JS handler duration `65.0 ms`, `button_disabled_before: false`, `button_disabled_after: false`).
  - `POST /core/api/v2/order` sent at `09:33:00.124` (`sent_offset_ms: 154.25 ms`) and completed at `09:33:00.217` (`response_rtt_ms: 93.05 ms`, `status: 200`, `date_header: null`).
  - Confirmed live acceptance JSON envelope is simply `{"isSuccessful": true}` (no `oms_errors` or `message` field). Finalized as `SUBMITTED` via `evidence_source: "broker_api"`, `reason: "broker_api_accepted"`, `matched_selector: "api:order:http_200:ok"` (`outcome_poll: 393.75 ms`).
  - **DOM selector gap confirmed:** None of `selectors.yaml`'s `success_indicators` matched EasyTrader's live success notification, and only weak `:text('خطا')` matched the rejection toast (`"خطا در سفارش"`), validating `broker_api` as primary detection while leaving `selectors.yaml` toast selectors in need of live markup tuning.

---

## 7. Off-Hours Phase 1 Verification & Automated Pre-Open Click-to-Send Lead (`2026-12-18`)

### Off-Hours VPS Calibration Findings (`00:52–01:02 Asia/Tehran`, `in_page`)
- **Absolute-epoch `IN_PAGE_CLICK_JS` drift:** `planned_click_drift_ms` landed at **`+1.398 ms`** (`00:54:00`) and **`+0.110 ms`** (`01:02:00`). An apparent `-9.788 ms` on the `00:52:00` run was traced to asymmetric CDP IPC reconstruction (`ipc_half_ms`); `IN_PAGE_CLICK_JS` now reports `started_epoch_ms: Date.now()` directly so `click_started_at` and `observed_click_to_send_ms` are not skewed by asymmetric IPC.
- **Measured `observed_click_to_send_ms`:** `73.28 ms` (true `~63.5 ms` after accounting for IPC skew, JS handler `56.8 ms`) and `77.66 ms` (`65.2 ms` JS handler), while non-order `POST t.clarity.ms/collect` was cleanly ignored.
- **Client-side validation & post-rejection DOM:**
  - Out-of-band tick-aligned prices (`6,810` and `6,800` vs day band `6,240–6,620`) highlighted red in the input, kept `ارسال خرید` enabled, and still dispatched `POST /core/api/v2/order`.
  - A non-tick-aligned price (`6,809` vs `ضریب قیمت: 10`) triggered a client-side toast (`"قیمت باید مضربی از 10 باشد."`) and suppressed the `POST`.
  - Rejected submissions preserved `quantity` and `price` inputs, while inserting a persistent `"خطا در سفارش"` card in the left order list — requiring `OutcomeMonitor` to be reinstalled *after* pre-open sampling + restore so pre-existing sample cards are baselined cleanly.
- **Kernel `STA_NANO` NTP fix:** `chronyc tracking` confirmed tight VPS sync (`Offset: -57 us`, `Jitter: 229 us`). Prior `16–94 ms` / `-31.5 ms` readings in `linux-adjtimex` came from `STA_NANO` (`0x2000`) reporting `tx.offset` in nanoseconds rather than microseconds; `_check_linux_adjtimex` now scales by `1_000_000` when `STA_NANO` is set.

### Pre-Open Click-to-Send Lead Architecture (Phase 2)
- **Metric & semantics:** Measures `t(POST /core/api/v2/order request observed) - t(in_page click dispatched)` via `page.on("request")` + `IN_PAGE_CLICK_JS` (`started_epoch_ms` / `ipc_half_ms`). Note that `page.on("request")` observes browser-side fetch initiation (not TCP wire write), while the pre-open clicks also warm the user's `BrowserContext` (CORS preflight, Service Worker, connection pool).
- **Conservative estimator (`compute_click_to_send_lead`):** Runs `1` discarded cold warmup click plus `OPEN_CLICK_LEAD_PROBES` (default `3`) warm clicks `>= 1.5 s` apart, drops warm stalls `> 2 × median(others)`, requires `>= 2` kept warm samples, rejects values where `min(kept) > OPEN_CLICK_LEAD_MAX_MS`, and sets `lead_ms = max(0.0, min(kept) - OPEN_CLICK_LEAD_SAFETY_MARGIN_MS)` (protecting against early `8701` rejection at `08:45:00`).
- **Application & drift semantics:** Applies `click_at = center_at - lead_ms` only for `in_page`, composing additively with `COMPENSATE_BROKER_CLOCK_OFFSET` (first) and `OPEN_CLICK_ARM_LEAD_MS = 80`. When active, `trigger_drift_ms` and `click_start_drift_ms` shift negative by `lead_ms`, while `planned_click_drift_ms` remains near `0 ms`.
- **Safety gates:** Opt-in (`OPEN_CLICK_LEAD_ENABLED=false`), strict pre-`08:45:00 - guard_s` gate (never samples intraday orders), tick-aligned side-aware `probe_price` (`derive_probe_price`), `try…finally` restore + full ticket readback (fail closed on restore failure), abort/fail-closed if any sample ever returns `isSuccessful=true`, per-`(open_at, user_id)` scoping/locking, and a hard `batch_deadline` guarantee.

| Setting | Default | Scope | Purpose |
|---|---:|---|---|
| `OPEN_CLICK_LEAD_ENABLED` | `false` | Env + Diagnostics (`app_state`) | Enable pre-`08:45` click-to-send lead sampling |
| `OPEN_CLICK_LEAD_PROBES` | `3` | Env only | Warm probe clicks per batch (after 1 discarded warmup) |
| `OPEN_CLICK_LEAD_SAFETY_MARGIN_MS` | `15` | Env + Diagnostics (`app_state`) | Subtracted from `min(kept_warm)` to avoid early `8701` |
| `OPEN_CLICK_LEAD_MAX_MS` | `500` | Env only | Reject lead (fall back to `0`) if `min(kept_warm)` exceeds cap |
| `OPEN_CLICK_LEAD_GUARD_S` | `15` | Env only | Latest seconds before `08:45:00` that sampling may run |
| `OPEN_CLICK_LEAD_ESTIMATOR` | `min` | Env + Diagnostics (`app_state`) | Warm sample estimator (`min` or `median`) |
| `OPEN_CLICK_LEAD_INCLUDE_ONE_WAY` | `false` | Env + Diagnostics (`app_state`) | Add half of pre-open RTT (capped at `50 ms`) to lead |

---

## 8. Live `08:45:00` Open Telemetry & Follow-up Improvements (`2026-12-19`)

### Sanitized `2026-12-19` `08:45:00` open observations (`in_page`, `OPEN_CLICK_LEAD_ENABLED=true`, `safety_margin_ms=5`)
- **Pre-open edge & lead sampling:**
  - `T-3m` `open_edge_average_ready` fell back to `http-date-edge` (`offset_ms: -6.35 ms`, `rtt_ms: 7.63 ms`, `probes_kept: 4`, `probes_dropped: 1` rejecting a `199.27 ms` RTT stall).
  - Pre-open `click_to_send_ready` ran at `08:44:14.738` (~`45.3 s` before open): `warmup_ms: 31.23`, `warm_samples_ms: [27.61, 43.49, 34.02]`, `lead_ms: 22.61` (`min - 5 ms`).
- **Open execution & OMS congestion:**
  - Planned click `08:44:59.977390`, actual `in_page_js` click `08:44:59.981000` (`planned_click_drift_ms: +3.61 ms`, JS handler `36.2 ms`).
  - `POST /core/api/v2/order` (`seq: 1`) observed at **`08:45:00.021760`** (`+21.76 ms` vs `08:45:00.000`, `observed_click_to_send_ms: 40.745 ms`).
  - OMS responded `HTTP 200` `{"isSuccessful": true}` at `08:45:01.010053` (**`response_rtt_ms: 988.1 ms`**, >`10x` intraday `83–93 ms`). EasyTrader's UI displayed registration second `08:45:00`.
  - Attempt 2 fired blindly at `08:45:00.375844` while `seq: 1` was still in flight; EasyTrader suppressed a second `POST`, and Attempt 2 matched `seq: 1`.

### Four implemented improvements
1. **Warm authenticated in-page OMS clock probe + keep-alive (`T - 5s`):** `EasyTraderAdapter.probe_in_page_oms_clock` runs warm in-page `GET /easy/api/account/server-time/<epoch_ms>` calls (without `cache-control`/`pragma` headers so CORS preflights are not repeated), upgrades `_open_edges[open_at]` to `oms-server-time` when RTT-compensated samples succeed (or sends a single keep-alive for subsequent users sharing the open), and keeps the authenticated connection hot immediately before `08:45:00`.
2. **Tightened `IN_PAGE_CLICK_JS` dispatch:** Wakes `setTimeout` `5 ms` early (`SPIN_LEAD_MS = 5`) and finishes the final interval with a strictly bounded `performance.now()` spin (`MAX_SPIN_MS = 12`) to eliminate multi-ms `setTimeout` coalescing drift (`+3.61 ms` → sub-ms).
3. **Closer lead sampling, `min`/`median` estimator, and optional one-way RTT lead:** Delays pre-open `measure_click_to_send` until close to `08:45:00 - guard_s` (eliminating the `~45 s` idle gap), supports `OPEN_CLICK_LEAD_ESTIMATOR` (`min` or `median`, default `min`), and adds opt-in `OPEN_CLICK_LEAD_INCLUDE_ONE_WAY` (half of pre-open RTT, capped at `50 ms`), both persisted in `app_state` and editable in Diagnostics.
4. **In-flight & ambiguous `POST` retry guard:** `_ApiOutcomeBuffer` tracks `inflight_seqs`, `ambiguous_seqs`, and `failed_network_seqs` via `request`, `requestfailed`, and guaranteed `response` settlement (`finally`). Later retry attempts wait while a previous `POST /core/api/v2/order` is in flight (up to `retry_deadline`), retry only after an explicit rejection (`8701`), and halt retries safely on unresolved timeouts, `HTTP 5xx`/unparseable responses, or network failures (`ambiguous_order_post_response` / `inflight_order_post_unresolved`) while still letting Attempt 1's poll settle.

---

## 9. `2026-12-20` PaaS vs Production VPS Findings & Follow-up Fixes

### Sanitized `2026-12-20` `08:45:00` telemetry (`in_page`, `estimator=min`, `margin=5`, `one_way=on`)
- **Queue & registration second:** PaaS landed `#11,578` (`08:45:00`), Production VPS landed `#15,201` (`08:45:01`).
- **Pre-open `oms-server-time` returned `http_401` on both hosts:** `credentials: "include"` alone did not satisfy `api-mts.orbis.easytrader.ir/easy/api/account/server-time` (EasyTrader's SPA attaches an `Authorization` header), leaving both hosts on `http-date-edge` (`d.easytrader.ir`). Even on the `401`, OMS RTT differed `2.4x`: **`8.3 ms`** on PaaS vs **`20.0 ms`** on VPS.
- **CPU / arming lead gap:** PaaS achieved `planned_click_drift_ms: +0.57 ms` (click handler `32.6 ms`, `POST` sent at `08:45:00.014490`, `response_rtt_ms: 1037.4 ms`), while contended VPS vCPU overshot `planned_click_at` by **`+19.11 ms`** (click handler `69.2 ms`, `POST` sent at `08:45:00.044147`, `response_rtt_ms: 1250.85 ms`). Both completed cleanly in `1` attempt with the in-flight retry guard (and the `08:31` pre-open test verified `inflight_order_post_unresolved` stopping Attempt 2 on `8006` during a `1448.62 ms` POST).

### Follow-up fixes
1. **In-memory same-origin `Authorization` capture for `probe_in_page_oms_clock`:** `EasyTraderAdapter._page_auth_headers` passively captures same-origin `Authorization` headers in memory from EasyTrader's own requests/responses (including `ctx.on("request")` for Service Worker fetches and `req.all_headers()` fallback) during `prewarm_order` and `measure_click_to_send`, clears entries on page close, forwards the matching-origin header into `IN_PAGE_OMS_CLOCK_PROBE_JS` (never adding `cache-control`/`pragma`), and exposes only the boolean `auth_header_used` in `OmsClockProbeResult` and audit logs — never persisting or logging token values.
2. **`OPEN_CLICK_ARM_LEAD_MS` raised from `80` to `200` ms:** Absorbs slower-vCPU SQLite claim, dispatch gate, and CDP IPC stalls so the in-page timer is reliably armed before `planned_click_at`.

---

## 10. `2026-12-21` Open Telemetry & Opt-In `in_page_fetch` Dispatch

### Sanitized `2026-12-21` `08:45:00` observations (`oms-server-time` + `200 ms` arm lead)
- **Both PR #54 fixes succeeded cleanly:**
  - `open_oms_clock_ready` returned `5/5` `HTTP 200` with `auth_header_used: true` on both hosts (PaaS: `offset: +2.03 ms`, `rtt: 17.45 ms`; Production VPS: `offset: +6.09 ms`, `rtt: 20.82 ms`).
  - `planned_click_drift_ms` dropped to **`+0.22 ms`** (PaaS) and **`+0.44 ms`** (VPS).
- **Remaining client-side bottleneck:** With timer drift and OMS clock offset both sub-millisecond/low-ms, Angular's `button.click()` handler remained `40–124 ms` (`40.5 ms` single-order PaaS on `2026-12-20`; `95.2–123.9 ms` with two concurrent orders on `2026-12-21`).

### Opt-in `OPEN_CLICK_MODE=in_page_fetch`
- Installs a pre-network `fetch`/`XMLHttpRequest` capture hook (`ORDER_CAPTURE_HOOK_INIT_JS`) via `page.add_init_script` before navigation.
- During prewarm, clicks submit once with `window.__leCaptureActive = true` to capture EasyTrader's exact `POST /core/api/v2/order` JSON template and safe headers locally (returning a synthetic `8701` response without touching the network). If any real order `POST` escapes during capture, the scheduler fails closed (`UNKNOWN`, never submitted).
- Dispatches the live order (and retries) via `IN_PAGE_FETCH_JS` using the same bounded `performance.now()` spin-timer (`SPIN_LEAD_MS = 5`, `MAX_SPIN_MS = 12`), refreshing UTC `createDateTime` and any fresher in-memory `Authorization` header, without adding `cache-control`/`pragma`.
- Never subtracts Angular click-to-send lead in `in_page_fetch` mode (uses `0 ms` or optional `max(0, min(rtt/2, 50) - safety_margin_ms)` when `OPEN_CLICK_LEAD_INCLUDE_ONE_WAY=true`). Keeping `OPEN_CLICK_LEAD_ENABLED=true` still warms CORS `OPTIONS /core/api/v2/order` and populates fallback `in_page` click lead.
- Falls back automatically to `in_page` click (`fallback_reason: "fetch_template_unavailable"`) if capture fails, template/order fields mismatch, or cross-origin auth is missing. All template payloads and headers stay strictly in memory and are cleared on page close.

---

## 11. `2026-12-26` Live `in_page_fetch` Open & Read-Only Queue Endpoint Findings

### Sanitized `2026-12-26` `08:45:00` open observations (`in_page_fetch`, `estimator=median`, `margin=0`, `one_way=on`)
- **Pre-open timing:**
  - `T - 3m` `open_edge_average_ready`: `http-date-edge`, `rtt: 6.66 ms`, `offset: -3.46 ms` (dropped 1 `124.33 ms` stall).
  - `order_fetch_template_ready`: `transport: "fetch"`, `has_auth_header: true`, `has_create_datetime: false` (harmless; OMS stamps `createDateTime` server-side).
  - `click_to_send_ready`: warmed CORS `OPTIONS /core/api/v2/order` (`warm_samples_ms: [57.93, 46.71, 41.94]`, median `46.71 ms`).
  - `T - 5s` `open_oms_clock_ready`: `5/5` `HTTP 200`, `auth_header_used: true`, `offset: +5.40 ms`, `rtt: 25.70 ms`, `one_way: 12.85 ms`.
- **Dispatch & OMS registration:**
  - `planned_click_drift_ms: +0.25 ms`, JS dispatch `1.6 ms`, `observed_click_to_send_ms: 9.27 ms` (`POST` initiated at `08:44:59.991285`).
  - `HTTP 200` `{"isSuccessful": true}` received at `08:45:00.847510` (`response_rtt_ms: 856.16 ms`), Attempt 1 `SUBMITTED` (in-flight retry guard prevented a duplicate).
  - OMS `createDateTime`: `2026-12-26T08:45:00.8180433+03:30` (`orderStateStr: "OnBoard"`), queue position **`#6,795`**, volume ahead **`496,507,602`** shares.

### Live-verified read-only order status & queue endpoints
- **`GET https://api-mts.orbis.easytrader.ir/core/api/order`** (`HTTP 200`): returns `{"orders": [...], "algoSuffixCharacters": "..."}`. Each row includes `id`, `hon`, `parentId`, `referenceId`, `symbolIsin` (**keep strictly in memory / never persist, log, or display**), `symbolName` (often `""`), `createDateTime`, `price`, `quantity`, `executedQuantity`, `side` (`0` = buy, `1` = sell), `orderState`, and `orderStateStr`.
- **Order-list DOM (`[data-cy='order-list-container']`):**
  - Row container: `div[data-cy="order-list-item-container-<orderId>"]` (`orderId` may include `@` and `~`, so always quote attribute selectors).
  - Symbol name element: `div[data-cy="oms-order-list-item-<symbol>"]` (strip prefix to resolve Persian symbol name when `symbolName` is blank).
  - Queue button: `ui-icon[data-cy="order-list-item-place-btn"]` (`aria-label="جایگاه سفارش"`).
  - Rendered queue text fallback: `[data-cy="order-list-item-orderPlace"]`.
- **`POST https://api-mts.orbis.easytrader.ir/ms/api/MarketSheet/order-place?actionType=...`** (`HTTP 200`): triggered by clicking `[data-cy="order-list-item-place-btn"]`; returns:
  ```json
  {
    "orderPlaces": [
      {
        "orderId": "<redacted>",
        "orderPlace": 6795,
        "volumeAhead": 496507602
      }
    ]
  }
  ```
- **Privacy & safety rule:** Never log, persist, print, or display `id`, `hon`, `parentId`, `referenceId`, `symbolIsin`, or `algoSuffixCharacters`. Always attach a read-only Playwright route guard aborting `DELETE`/`PUT`/`PATCH` and mutating order `POST` requests while checking status/queue.

---

## 12. `2026-12-27` PaaS vs VPS Telemetry, `direct_http`, and `open_target_bias_ms`

### Sanitized `2026-12-27` `08:45:00` observations (`in_page_fetch`)
- **PaaS (`سلیمان`, `BUY 100k @ 19,920`):** NTP `-0.027 ms`; `oms-server-time` `+6.69 ms` (`rtt: 24.62 ms`, `one_way: 12.31 ms`); `planned_click_drift_ms: 0.0 ms`; JS `1.2 ms`; `observed_click_to_send_ms: 3.85 ms` (`sent_at: 08:44:59.984863`); estimated OMS arrival `08:45:00.0039` (`+3.9 ms`); `response_rtt_ms: 1,217 ms`; `isSuccessful: true` (Attempt 1, no `8701`); registered `08:45:01`, queue **`#7,016`**.
- **Production VPS (`ختوسعه`, `BUY 18k @ 7,950`):** NTP `+0.066 ms`; `d.easytrader.ir` RTT `105.8 ms`; `oms-server-time` `+6.11 ms` (`rtt: 34.77 ms`, `one_way: 17.39 ms`, jitter `22.9–47.3 ms`); `planned_click_drift_ms: +0.5 ms`; JS `7.2 ms`; `observed_click_to_send_ms: 17.76 ms` (`sent_at: 08:44:59.994771`); estimated OMS arrival `08:45:00.0183` (`+18.3 ms`); `response_rtt_ms: 2,171 ms`; `isSuccessful: true` (Attempt 1, no `8701`); registered `08:45:02`, queue **`#16,570`**.
- **Takeaways:**
  1. `in_page_fetch` still incurs `3.85–17.76 ms` browser dispatch lag plus EasyTrader's Service Worker hop after `page.on("request")`.
  2. Across all 4 recent `in_page_fetch` opens (estimated arrivals `+18.3 ms`, `+9.5 ms`, `+7.5 ms`, `+3.9 ms`), **0 `8701` rejections** occurred, meaning EasyTrader's ingress/auth pipeline absorbs some latency ahead of `8701`.

### Opt-in `OPEN_CLICK_MODE=direct_http`
- Reuses the exact same pre-network `fetch`/`XHR` template capture hook during Chromium prewarm (plus matching-URL cookies via `page.context.cookies([url])`, `Origin`, `Referer`, and `User-Agent` kept strictly in memory — never logged or persisted).
- Skips `measure_click_to_send` when template capture succeeds (no browser CORS warmup needed on a Python socket); still runs it if template capture fails and `OPEN_CLICK_LEAD_ENABLED=true`.
- Allocates a dedicated per-order keep-alive HTTP/1.1 `httpx.AsyncClient` (`http2=False`, respecting `PLAYWRIGHT_PROXY_*`) and warms its TCP+TLS socket at `T - 5s` via `GET /easy/api/account/server-time/<epoch_ms>` directly on that client (full RTT-compensated clock sync for the first order per `(open_key, uid)`, 1-probe keep-alive for concurrent orders so every socket stays warm).
- Dispatches directly from Python at `click_at[0]` using a cooperative sleep + bounded spin (`SPIN_LEAD_MS = 5`, `MAX_SPIN_MS = 12`), bypassing Chromium and the Service Worker completely. Refreshes UTC `createDateTime` and any fresher in-memory `Authorization` header.
- **Safety & fallback:**
  - If the `T - 5s` direct HTTP warmup fails (e.g., `401`/`403`/TLS error), logs `direct_http_warmup_unavailable` (sanitized), closes the client, runs fallback `probe_in_page_oms_clock` if time remains, and automatically falls back to `in_page_fetch` (`fallback_reason: "direct_http_warmup_failed"`). If template capture failed, falls back to `in_page` (`fallback_reason: "fetch_template_unavailable"`).
  - Retries ONLY on explicit retryable rejections (e.g., `8701`) respecting `retry_max_attempts`, `retry_window_ms`, and `SymbolOrderPacer` (`>= 350 ms`). Timeouts, network errors, HTTP `5xx`, and unparseable responses immediately stop retries and mark `UNKNOWN` (`inflight_order_post_unresolved` / `ambiguous_order_post_response`). HTTP `401`/`403` fails immediately as `non_retryable_rejection`.

### Empirical calibration with `OPEN_TARGET_BIAS_MS`
- Signed integer bias (`-200..+200 ms`, default `0 ms`), configurable via `.env` and **Diagnostics → Safety settings** across all modes: `click_moment = center_at - lead_ms + open_target_bias_ms`.
- Negative values fire earlier (advance) to probe EasyTrader's true `8701` ingress cutoff; positive values fire later (delay).
- **Recommended calibration approach:** Use `retry_max_attempts >= 2` (with `retry_window_ms >= 5000` and `retry_interval_ms = 350`) when testing negative bias so an early `8701` rejection can retry safely; negative bias with `retry_max_attempts = 1` emits `open_target_bias_with_single_attempt`.

---

## 13. `2026-12-27` VPS vs PaaS Network Routing, DNS & CPU Latency Diagnosis

### Capture Scope
- **Window:** `2026-12-27 13:08–13:12 Asia/Tehran` (off-hours, read-only probes; zero `PENDING` orders on either host).
- **Hosts & ASNs:**
  - **Production VPS (`PS1741450680`, `193.111.234.251`, v`0.11.1`):** `AS43754` (Asiatech / `IR-ARAZ-DC-20191011`, `IR`), 2 shared KVM vCPUs (`Xeon E5-2680 v4 @ 2.40GHz`), 8 containers.
  - **PaaS (`lithiumv2`, `ProPlus` 2000m CPU / 4GiB RAM, v`0.12.0`):** `AS41227` (Sotoon Cloud Infrastructure, `IR`), egress `87.247.168.144`.
  - **Targets (`api-mts.orbis.easytrader.ir`, `d.easytrader.ir`):** `45.156.200.{64,97,129,145}` (`45.156.200.0/24`), `AS214277` (Mofid Brokerage PJSC / `MofidNet01`, `IR`). No `AAAA` records; identical IPv4 set across system, `1.1.1.1`, `8.8.8.8`, `178.22.122.100`, and `185.51.200.2`.

### Key Measured Baseline (Off-Hours)
- **Pure IPv4 TCP connect (no DNS):**
  - VPS container: `.97/.129/.145` `0.56–0.79 ms` (med `0.61–0.74 ms`); `.64` `0.64 ms` med (`12.4–13.5 ms` cold first-SYN spike).
  - PaaS container: `.97/.129/.145` `0.93–2.89 ms` (med `1.12–1.31 ms`); `.64` `1.34 ms` med (`19.2–20.2 ms` cold first-SYN spike).
- **Warm HTTP/1.1 keep-alive (`n=20`, TLSv1.3):**
  - VPS container: `api-mts` (`401`) **`4.66 / 5.56 / 6.24 / 6.46 ms`** (jitter `1.80 ms`, stdev `0.52 ms`); `d.easytrader.ir` (`GET 200`) **`6.55 / 7.37 / 9.30 / 15.33 ms`** (jitter `8.78 ms`, stdev `1.84 ms`). VPS host `curl -4` warm RTT was `3.73–5.75 ms` (Docker bridge overhead `~1.2–1.8 ms`).
  - PaaS container: `api-mts` (`401`) **`4.85 / 5.83 / 8.11 / 8.21 ms`** (jitter `3.36 ms`, stdev `0.84 ms`); `d.easytrader.ir` (`GET 200`) **`6.62 / 7.85 / 10.08 / 10.32 ms`** (jitter `3.70 ms`, stdev `1.10 ms`).
- **VPS `mtr -4 -r -c 20 -w`:** 6 domestic hops, **0 foreign hops**, `0.6–0.9 ms` avg, `0.0%` loss on hops 1–5 (`40–50%` ICMP rate-limiting on edge hop 6 only; `0%` TCP loss).
- **CPU, throttling & NTP:**
  - VPS historical `sar` (`08:40–08:50` on Dec 26 & 27): `%steal = 0.11–0.16%`, `%idle = 90–94%`; live `mpstat` `%steal = 0.00%`; container `nr_throttled = 0`; `sleep_jitter_ms` `0.11 / 0.29 / 0.59 ms`; NTP `offset = 0.005 ms` (`systemd-timesyncd` stratum 2: `-257 µs`, delay `851 µs`, jitter `260 µs`).
  - PaaS container: NTP `offset = -0.064 ms`, but **`nr_throttled = 67` (`throttled_usec = 6,086,430` ≈ `6.09 s`)** and `sleep_jitter_ms` `0.10 / 2.06 / 4.47 ms`.

### Root Causes Identified
1. **`d.easytrader.ir` `105.8 ms` / `check-clock` `102.28 ms` (compound DNS + `HEAD` bug):**
   - VPS `/run/systemd/resolve/resolv.conf` listed 3 foreign resolvers first (`8.8.8.8` `52–61 ms`, `1.1.1.1` `85–87 ms`, `9.9.9.9` `82–114 ms`), so glibc/Docker (`127.0.0.11`) ignored Iranian DNS (`217.218.155.155`, `1 ms`) past `MAXNS=3` and bypassed `systemd-resolved` caching (`87.9–178.4 ms` per container lookup). Clean official Iranian resolvers tested at `1–2 ms` for both `A` and `AAAA`: `217.218.155.155` (`1 ms`), `217.218.127.127` (`1 ms`), `194.225.62.80` (`2 ms`).
   - All 4 `d.easytrader.ir` IPs return **`Connection: close`** on HTTP/1.1 `HEAD` (while returning `Connection: keep-alive` on HTTP/1.1 `GET`). `timeutil._probe_http_date_once()` sent `HEAD` over HTTP/1.1, tearing down the socket on every probe and forcing a fresh foreign DNS + TCP + TLS handshake (`97.6–144.6 ms` VPS; `14.6–137.1 ms` PaaS with K8s CoreDNS `options ndots:5`).
2. **`api-mts` `34.77 ms` + `17.76 ms` `observed_click_to_send_ms` at `08:44:54–08:45:00`:**
   - Off-hours RTT is `5.6–5.8 ms` on both ASNs; both spiked together at `08:44:54` (`24.62 ms` PaaS vs `34.77 ms` VPS), isolating `~20 ms` to EasyTrader backend load rather than VPS WAN routing.
   - The remaining VPS excess (`+10 ms` jitter and `17.76 ms` vs `3.85 ms` `observed_click_to_send_ms`) aligns with Chromium + Service Worker contention on the 2-vCPU 8-container VPS (`0.11.1` vs PaaS `0.12.0`).

### Remediations Implemented
1. **Service-scoped Iranian DNS (`deploy/selfhost-overlay.yml`):** Set `dns: [217.218.155.155, 217.218.127.127, 194.225.62.80]` on `lithium-easytrader` (strictly Iranian-only TIC + IPM resolvers, fits `MAXNS=3`, avoids touching other containers or host DNS).
2. **Keep-alive `GET` switch on `HEAD` `Connection: close` (`src/lithium_easytrader/timeutil.py`):** `_probe_http_date_once()` detects `Connection: close` on `HEAD` and `measure_broker_clock_offset()` switches subsequent warmup and second-edge probes to keep-alive `GET`.
3. **Rollout of PR #63 (`OPEN_CLICK_MODE=direct_http`):** Enabled on both Production VPS and PaaS to remove Chromium + Service Worker from the `08:45:00` hot path.
4. **Follow-up items (deferred):** Phase 3 open-window benchmark (`08:35 / 08:43 / 08:45:10 Asia/Tehran`, Sat–Wed, on a host without a `PENDING` order), and PaaS plan sizing review (`proplus` → `ultra`) only if `nr_throttled` continues rising under `direct_http`.

---

## 14. `2026-12-28` First Live `direct_http` Open Telemetry & Queue Results

### Pre-Open Baseline (`08:28 Asia/Tehran`)
- **Production VPS (`AS43754`, Iranian-only DNS `[217.218.155.155, 217.218.127.127, 194.225.62.80]`):** DNS `d.easytrader.ir` `2.29 ms` v4 / `3.21 ms` v6, `api-mts` `14.91 ms` v4 / `3.23 ms` v6; cold `tcp_ms` incl. DNS `3.19 ms` (`api-mts`) / `2.39 ms` (`d.easytrader.ir`); warm `api-mts` keep-alive (`n=20`, `401`) `4.67 / 5.54 / 8.34 / 9.06 ms`; `sleep_jitter_ms` `0.11 / 0.14 / 1.57 ms`; `nr_throttled = 0`.
- **PaaS (`AS41227`, CoreDNS `ndots:5`):** DNS `63.85–91.90 ms`; warm `api-mts` keep-alive (`n=20`, `401`) `4.32 / 5.52 / 6.54 / 6.95 ms`; `sleep_jitter_ms` `0.08 / 0.19 / 0.20 ms`; `nr_throttled = 0` (`236,416` periods pre-open).

### Sanitized `2026-12-28` `08:45:00` observations (`direct_http`, `COMPENSATE_BROKER_CLOCK_OFFSET=true`, `include_one_way=true`, `safety_margin=0`, `open_target_bias_ms=0`, `retry_max_attempts=2`)
- **Production VPS (`ختوسعه`, `BUY 17k @ 8,340`):** NTP `+0.003 ms`; `T - 3m` `open_edge_average_ready` (`http-date-edge`) **`5.68 ms`** (`5/5` kept, `5.28–6.40 ms`, down from `105.82 ms`); `T - 5s` `open_oms_clock_ready` (`direct_http`) **`10.23 ms`** (`one_way: 5.12 ms`, offset `+2.54 ms`, `4/4` warm `9.52–11.39 ms`, jitter `1.87 ms`, cold #0 `20.08 ms`); `planned_click_drift_ms: +0.072 ms`; `observed_click_to_send_ms: 0.004 ms`; `POST` sent `08:44:59.992412` (est. OMS arrival `08:45:00.00007`); `response_rtt_ms: 1,113.79 ms`; `exec_duration_ms: 1,454.61 ms`; Attempt 1 `SUBMITTED` (`isSuccessful: true`, `0` `8701`, `0` fallback); OMS `createDateTime: 2026-12-28T08:45:00.8667247+03:30` (`OnBoard`), queue **`#12,463`** (volume ahead **`808,775,292`**); `nr_throttled = 0`.
- **PaaS (`سلیمان`, `BUY 100k @ 20,910`):** NTP `-0.022 ms`; `T - 3m` `open_edge_average_ready` (`http-date-edge`) **`6.11 ms`** (`4/5` kept, dropped `20.99 ms`); `T - 5s` `open_oms_clock_ready` (`direct_http`) **`8.95 ms`** (`one_way: 4.47 ms`, offset `+2.77 ms`, `3/4` warm `7.88–10.73 ms`, cold #0 `111.57 ms`, dropped `58.05 ms` spike); `planned_click_drift_ms: +0.065 ms`; `observed_click_to_send_ms: 0.002 ms`; `POST` sent `08:44:59.992825` (est. OMS arrival `08:45:00.00007`); `response_rtt_ms: 1,175.69 ms`; `exec_duration_ms: 1,557.06 ms`; Attempt 1 `SUBMITTED` (`isSuccessful: true`, `0` `8701`, `0` fallback); OMS `createDateTime: 2026-12-28T08:45:00.8955263+03:30` (`OnBoard`), queue **`#5,772`** (volume ahead **`388,700,813`**); `cgroup` `nr_throttled` jumped `0 → 70` (`+6.29 s` throttled during `08:35–08:45` Chromium precheck/prewarm).

### Post-Open Snapshot (`08:46:32–08:46:50 Asia/Tehran`)
- **VPS:** `api-mts` keep-alive `3.13 / 4.21 / 4.92 / 5.27 ms` (jitter `2.14 ms`), `d.easytrader.ir` keep-alive `5.94 / 6.42 / 7.83 / 392.66 ms` (1 outlier), `sleep_jitter_ms` `0.12 / 0.18 / 0.36 ms`, `vmstat 1 5` `%st = 0%`, `mtr -4 -c 10 api-mts` 6 domestic hops `0.3–0.9 ms` avg (`0%` loss hops 1–5; `20%` ICMP rate-limit hop 6).
- **PaaS:** `api-mts` keep-alive `4.01 / 4.67 / 7.43 / 12.40 ms` (jitter `8.39 ms`), `d.easytrader.ir` keep-alive `6.24 / 6.93 / 8.34 / 10.33 ms`, `sleep_jitter_ms` `0.07 / 1.24 / 2.56 ms`.

### Takeaways
1. Service-scoped Iranian DNS + `HEAD→GET` keep-alive cut VPS `open_edge_average_ready` from `105.82 ms` to **`5.68 ms`** (`18.6×` faster) and eliminated `~100 ms` cold lookup spikes seen on PaaS (`111.57 ms` vs `20.08 ms`).
2. `direct_http` eliminated Chromium + Service Worker dispatch lag (`17.76 ms → 0.004 ms` VPS; `3.85 ms → 0.002 ms` PaaS) and moved both hosts into `08:45:00.8xx` OMS registration (VPS `28.8 ms` ahead of PaaS with `0` CPU throttling).
3. `0` `8701` rejections at estimated arrival `08:45:00.00007` (`+0.07 ms`, `retry_max_attempts=2`) confirms room to test a small negative `open_target_bias_ms` (e.g. `-5` to `-10 ms` on one host with the other as `0 ms` control).
4. PaaS `ProPlus` still throttled `+70` periods (`6.29 s`) during the Chromium precheck/prewarm burst; VPS remains the cleaner unthrottled primary without upgrading PaaS to `ultra`.

---

## 15. `2026-12-29` `open_target_bias_ms` A/B Calibration (`-20 ms` vs `0 ms`)

### Configuration
- Both hosts ran `direct_http`, `COMPENSATE_BROKER_CLOCK_OFFSET=true`, `include_one_way=true`, `safety_margin=0`, `retry_max_attempts=2`, `retry_window_ms=5000`.
- **Probe (Production VPS):** `open_target_bias_ms = -20`.
- **Control (PaaS `lithiumv2`):** `open_target_bias_ms = 0`.

### Sanitized `2026-12-29` `08:45:00` observations
- **Production VPS (`ختوسعه`, `BUY 16k @ 8,750`, `bias = -20 ms`):** NTP `-0.089 ms`; `T - 3m` `open_edge_average_ready` (`http-date-edge`) `5.95 ms` (`5/5` kept); `T - 5s` `open_oms_clock_ready` (`direct_http`) `13.57 ms` (`one_way: 6.79 ms`, offset `+8.58 ms`, `4/4` warm `11.82–16.37 ms`, cold #0 `33.23 ms`); `planned_click_drift_ms: +0.085 ms`; `observed_click_to_send_ms: 0.004 ms`; `POST` sent `08:44:59.964715` (est. ingress arrival `08:44:59.98008`, `-19.9 ms`); `response_rtt_ms: 1,542.59 ms` (`received_at: 08:45:01.5073`); Attempt 1 `SUBMITTED` (`isSuccessful: true`, `0` `8701`, `0` fallback); OMS `createDateTime: 2026-12-29T08:45:01.0988093+03:30` (`OnBoard`), queue **`#12,176`** (volume ahead **`812,878,600`**); `nr_throttled = 0`.
- **PaaS (`سلیمان`, `BUY 100k @ 21,950`, `bias = 0 ms`):** NTP `-0.404 ms`; `T - 3m` `open_edge_average_ready` (`http-date-edge`) `6.60 ms` (`5/5` kept); `T - 5s` `open_oms_clock_ready` (`direct_http`) `11.01 ms` (`one_way: 5.50 ms`, offset `+5.98 ms`, `4/4` warm `8.99–13.08 ms`, cold #0 `91.94 ms`); `planned_click_drift_ms: +0.075 ms`; `observed_click_to_send_ms: 0.002 ms`; `POST` sent `08:44:59.988595` (est. ingress arrival `08:45:00.00008`); `response_rtt_ms: 1,694.68 ms` (`received_at: 08:45:01.6833`); Attempt 1 `SUBMITTED` (`isSuccessful: true`, `0` `8701`, `0` fallback); OMS `createDateTime: 2026-12-29T08:45:01.1592556+03:30` (`OnBoard`), queue **`#9,260`** (volume ahead **`629,061,755`**); `cgroup` `nr_throttled = 78` (`8.42 s` total).

### Takeaways & Next Step (`2026-12-30`)
1. **`-20 ms` passed cleanly on Attempt 1** with `0` `8701` rejections, widening VPS's OMS registration lead over PaaS from `28.8 ms` (at `0/0` on `2026-12-28`) to **`60.4 ms`** (`-176.0 ms` on HTTP response) and improving VPS queue (`#12,463 → #12,176`) despite ~250 ms heavier open load.
2. **Next binary-search step (`2026-12-30`):** Promote PaaS to the proven **`-20 ms`** and step VPS to **`-50 ms`** (keeping `retry_max_attempts >= 2`) to bracket EasyTrader's true `8701` ingress cutoff.

---

## 16. `2026-12-30` `open_target_bias_ms` A/B Calibration (`-50 ms` vs `-20 ms`)

### Configuration
- Both hosts ran `direct_http`, `COMPENSATE_BROKER_CLOCK_OFFSET=true`, `include_one_way=true`, `safety_margin=0`, `retry_max_attempts=2`, `retry_window_ms=5000`.
- **Probe (Production VPS):** `open_target_bias_ms = -50`.
- **Control (PaaS `lithiumv2`):** `open_target_bias_ms = -20`.

### Sanitized `2026-12-30` `08:45:00` observations
- **Production VPS (`کاوان`, `BUY 1k @ 80,540`, `bias = -50 ms`):** NTP `-0.002 ms`; `T - 3m` `open_edge_average_ready` (`http-date-edge`) `5.97 ms` (`4/5` kept); `T - 5s` `open_oms_clock_ready` (`direct_http`) `9.12 ms` (`one_way: 4.56 ms`, offset `+3.41 ms`, `4/4` warm `7.75–11.32 ms`, cold #0 `17.84 ms`); `planned_click_drift_ms: +0.104 ms`; `observed_click_to_send_ms: ~0 ms`; `POST` sent `08:44:59.942134` (est. ingress arrival `08:44:59.95010`, `-49.9 ms`); `response_rtt_ms: 297.73 ms` (`received_at: 08:45:00.2399`, `exec_duration_ms: 628.2 ms`); Attempt 1 `SUBMITTED` (`isSuccessful: true`, `0` `8701`, `0` fallback); OMS `createDateTime: 2026-12-30T08:45:00.0587365+03:30` (`OnBoard`), queue **`#837`** (volume ahead **`16,278,323`**); ingress → OMS `createDateTime` pipeline `108.6 ms`; `nr_throttled = 0`.
- **PaaS (`سلیمان`, `BUY 100k @ 23,040`, `bias = -20 ms`):** NTP `-0.336 ms`; `T - 3m` `open_edge_average_ready` (`http-date-edge`) `5.90 ms` (`5/5` kept); `T - 5s` `open_oms_clock_ready` (`direct_http`) `8.98 ms` (`one_way: 4.49 ms`, offset `+0.97 ms`, `4/4` warm `7.85–10.81 ms`, cold #0 `85.49 ms`); `planned_click_drift_ms: +0.071 ms`; `observed_click_to_send_ms: ~0 ms`; `POST` sent `08:44:59.974611` (est. ingress arrival `08:44:59.98007`, `-19.9 ms`); `response_rtt_ms: 428.34 ms` (`received_at: 08:45:00.4029`, `exec_duration_ms: 806.52 ms`); Attempt 1 `SUBMITTED` (`isSuccessful: true`, `0` `8701`, `0` fallback); OMS `createDateTime: 2026-12-30T08:45:00.0905292+03:30` (`OnBoard`), queue **`#2,844`** (volume ahead **`196,026,147`**); ingress → OMS `createDateTime` pipeline `110.5 ms`; `cgroup` `nr_throttled` jumped `31 → 80` (`+7.03 s` throttled during `08:36–08:46`).

### Takeaways & Next Step (`2027-01-02`)
1. **Exact 1:1 linear scaling & `~109 ms` pipeline delay:** Advancing `open_target_bias_ms` by `30 ms` (`-20 → -50 ms`) yielded **`31.8 ms` earlier OMS `createDateTime`** (`08:45:00.0905 → 08:45:00.0587`) and **`163.1 ms` earlier HTTP completion**. Both hosts showed an almost identical `108.6–110.5 ms` delay between estimated ingress arrival and OMS `createDateTime`, with `0` `8701` rejections at `-50 ms` (`+58.7 ms` margin still remaining).
2. **Next binary-search step (`2027-01-02`):** Promote PaaS to the proven **`-50 ms`** and step VPS to **`-85 ms`** (keeping `retry_max_attempts >= 2`) to probe near the `~100 ms` pipeline floor.

