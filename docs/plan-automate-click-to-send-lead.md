# Plan: Single-Click Open Timing & Automated Click-to-Send Lead

Status: **Approved design (2-phase rollout) — ready for Phase 1 implementation.**

This plan supersedes the earlier pre-open lead proposal and resolves all findings from the codebase review and the third-party review. Code and tests have not been modified yet.

---

## 1. Goals & Verified Baseline (`docs/easytrader-live-findings.md`)

### Verified production VPS baseline

Live market-hours runs on the Iran production VPS (`2026-12-16`, `OPEN_CLICK_MODE=in_page`, `COMPENSATE_BROKER_CLOCK_OFFSET=false`) established two separate latency components between scheduled target time and `POST /core/api/v2/order` leaving the browser:

- **`Guaranteed-Rejection-Live-Order` (`09:31:00`, `in_page`, out-of-band price → `7003`):**
  - Claimed at `09:30:59.971` (`claim_duration_ms = 10.18 ms`).
  - In-page click dispatched at `09:31:00.012` (`click_start_drift_ms = +12.40 ms`, JS click handler `49.7 ms`).
  - `POST /core/api/v2/order` observed at `09:31:00.073` (**click-to-send = 61 ms**; `sent_offset_ms = 101.78 ms` from `_ExecutionTrace.started_mono`).
  - Response completed at `09:31:00.156` (`response_rtt_ms = 83.16 ms`).
- **`Tiny-Limit-Order` (`09:33:00`, `in_page`, live fill):**
  - Claimed at `09:32:59.970` (`claim_duration_ms = 9.26 ms`).
  - In-page click dispatched at `09:33:00.033` (`click_start_drift_ms = +32.52 ms`, JS click handler `65.0 ms`).
  - `POST /core/api/v2/order` observed at `09:33:00.124` (**click-to-send = 91 ms**; `sent_offset_ms = 154.25 ms` from `_ExecutionTrace.started_mono`).
  - Response completed at `09:33:00.217` (`response_rtt_ms = 93.05 ms`).
- **Iran VPS network RTT (`http-date-edge`):** averaged `6.13–6.91 ms` (`one_way_ms = 3.06–3.45 ms`); `filter_edge_samples` rejected a `188.92 ms` RTT stall.

*(Correction from the earlier draft: `61 ms` and `91 ms` were the live VPS `in_page` runs; `101.8–154.3 ms` was `sent_offset_ms` measured from `_ExecutionTrace.started_mono`, not click-to-send.)*

### Separating the two timing components

1. **In-page arm/IPC drift (`+12.4` to `+32.5 ms` late):**
   `performance_click_targets` (`adapter.py`) currently computes relative `delays` in Python *before* `submit_loc.evaluate(PAIR_CLICK_JS, delays)`, and `PAIR_CLICK_JS` computes `target = performance.now() + delay` *after* the CDP IPC call arrives in Chromium. Combined with a tight `OPEN_CLICK_ARM_LEAD_MS = 40`, Python→Chromium IPC latency shifts the actual click late by `12–33 ms`. Fixing this requires zero pre-open probing.
2. **Click-to-send (`61–91 ms`):**
   Time from `btn.click()` dispatch (`started`) until Playwright's `page.on("request")` fires for `POST /core/api/v2/order` (dominated by the `50–65 ms` synchronous EasyTrader JS click handler plus async fetch initiation).
   - **Measurement semantics:** `page.on("request")` is browser-side fetch initiation observed over CDP, *not* the TCP wire write. Service Worker→network queuing and any uncached `OPTIONS` CORS preflight (`~260.7 ms` in HAR diagnostics) happen downstream of page fetch initiation — though pre-open clicks also warm the `BrowserContext`'s CORS cache, Service Worker, and connection pool.

### Why `pair` mode is dropped

- **Duplicate-order risk:** `selectors.yaml` and live captures show the submit button does not disable itself after a click (`disabled: false`, `aria-disabled: "false"` across `+57 ms`), and `POST /core/api/v2/order` carries no client idempotency UUID. If both clicks land after `08:45:00`, EasyTrader can submit two orders.
- **Physically starved on low-RTT hosts:** On the Iran VPS, `2 * one_way_ms` is `~6–7 ms`, while `btn.click()` blocks the main thread for `50–65 ms`. Click 2 cannot fire on schedule and risks violating the 300 ms SEO per-symbol rate limit.
- **Unneeded complexity:** Dropping `pair` removes `armPair`/`disarmPair` (`outcomes.py`), `_PREFER_SUBMITTED` and sibling `AttemptTiming` merging (`adapter.py`), `OPEN_EDGE_MAX_RTT_MS` fallback branches (`scheduler.py`), and warning clutter in the UI. Bounded SEO-safe retries (`retry_max_attempts >= 2`, `retry_interval_ms >= 350`) are much safer for early-`8701` recovery because they only fire after a confirmed rejection.

---

## 2. Locked-In Design Decisions

1. **Two-phase rollout:**
   - **Phase 1 (PR 1):** Drop `pair` mode, make `in_page` the default single-click mode (keeping `single` as fallback), eliminate `in_page` IPC drift, and record live `planned_click_drift_ms` and `observed_click_to_send_ms` in `order_execution_summary`. Verify on live VPS runs before proceeding.
   - **Phase 2 (PR 2):** Add opt-in (`OPEN_CLICK_LEAD_ENABLED=false`) pre-open click-to-send lead sampling once Phase 1 live telemetry confirms the residual latency distribution and live `probe_price` behavior.
2. **Execution modes retained:**
   - `in_page` (**new default**): single click armed `OPEN_CLICK_ARM_LEAD_MS` early and timed inside Chromium. Moves SQLite claim, policy gate, and Playwright actionability checks off the critical path.
   - `single` (fallback): Playwright `loc.click()` at `effective_target_dt` if EasyTrader ever requires `isTrusted: true`.
3. **Conservative lead estimator (asymmetric loss at `08:45:00`):**
   - At `08:45:00`, firing 10 ms late costs 10 ms of queue position; firing 10 ms early triggers `8701` (fatal if `retry_max_attempts == 1`, or a `>= 350 ms` `SymbolOrderPacer` penalty if retries are enabled).
   - Therefore, discard sample 1 (cold warmup), filter stalls (`> 2 × median` of other warm samples), take **`min(kept_warm) − safety_margin_ms`** (default `15 ms`), floor at `0.0 ms`, and **reject** (fall back to `0` lead) if `min(kept_warm) > open_click_lead_max_ms` (`500 ms`) rather than clamping wild values.
4. **Defense-in-depth sampling safety:**
   - Opt-in (`OPEN_CLICK_LEAD_ENABLED=false`).
   - Strict pre-`08:45:00` Tehran gate **plus** live-verified, side-aware out-of-band `probe_price`.
   - `try…finally` restore + full ticket readback verification (fail closed as `FAILED` if restore fails).
   - `_parse_oms_order_payload` verification requiring `isSuccessful is False` (abort and fail closed if ever accepted).
5. **Config split:**
   - Only `open_click_lead_enabled` is runtime-editable in Diagnostics and persisted in SQLite `app_state`.
   - Sampling tuning knobs (`PROBES`, `SAFETY_MARGIN_MS`, `MAX_MS`, `GUARD_S`) remain environment/settings-only.

---

## 3. Phase 1 — Drop `pair`, Fix `in_page` IPC Drift, Add Telemetry (PR 1)

### 3a. Drop `pair` mode & default to `in_page`

- **`src/lithium_easytrader/config.py`:**
  - Change `OpenClickMode = Literal["in_page", "single"]` and default `Settings.open_click_mode = "in_page"`.
  - In `Settings.normalize_open_click_mode`, coerce legacy `"pair"` to `"in_page"` with a logged deprecation warning so existing `.env` files do not crash on upgrade.
- **`src/lithium_easytrader/ledger.py`:**
  - In `get_runtime_execution_settings()`, map legacy stored `"pair"` to `"in_page"` (logging a warning).
  - In `set_runtime_execution_settings()`, accept only `("in_page", "single")`.
- **`src/lithium_easytrader/outcomes.py`:**
  - Remove `pairRemaining`, `pairStarted`, `armPair`, and `disarmPair` from `INSTALL_MONITOR` and simplify single-click journal handling (`prefer_submitted` no longer needed for opening pairs).
- **`src/lithium_easytrader/adapter.py`:**
  - Remove `_PREFER_SUBMITTED`, `is_pair` branching, sibling `AttemptTiming` merging, and `PAIR_CLICK_JS`.
  - Replace `PAIR_CLICK_JS` with single-click `IN_PAGE_CLICK_JS` and simplify `execute_prepared_order` / `_execute_prepared_order` `initial_click_at` to `datetime | None`.
- **`src/lithium_easytrader/scheduler.py`:**
  - Remove `OPEN_EDGE_MAX_RTT_MS` and all `pair` fallback/warning branches in `_plan_open_clicks` and `_apply_plan_warnings`.
  - Keep pre-open `_open_edges` sampling for `COMPENSATE_BROKER_CLOCK_OFFSET` and RTT/one-way diagnostics.
- **`src/lithium_easytrader/web/app.py`, `_diag_cards.html`, `ui_text.py`:**
  - Remove the `pair` radio button, `pair_host_centered_warning`, and `diag_pair_host_center` / `open_click_pair` UI text.
  - Fix `/diagnostics/execution-settings` (`update_execution_settings_route`): change `compensate_broker_clock_offset: str = Form("")` to `str | None = Form(None)` and preserve the existing value when omitted, matching `open_click_mode: str | None = Form(None)`. This prevents partial/independent HTMX forms from resetting sibling boolean settings to `False`.
- **Docs & tests:**
  - Update `.env.example`, `README.md`, `docs/easytrader-live-findings.md`, and affected tests (`tests/test_scheduler.py`, `tests/test_adapter.py`, `tests/test_attempt_timing.py`, `tests/test_config.py`, `tests/test_ledger.py`, `tests/test_web.py`).

### 3b. Fix `in_page` timer IPC lag

- Replace `performance_click_targets` relative delays with an absolute wall target `target_epoch_ms = click_at.timestamp() * 1000.0` passed to `IN_PAGE_CLICK_JS`:
  - Inside Chromium at call arrival: capture `origin = performance.now()`, compute `delay = Math.max(0, targetEpochMs - Date.now())`, and wait until `origin + delay` using the existing monotonic `performance.now()` rearm loop.
  - Why this works: host NTP keeps `Date.now()` in Chromium synced with Python's `now_tehran()`, so Python→Chromium CDP IPC transit time (`~12–33 ms`) is absorbed inside `targetEpochMs - Date.now()` instead of shifting the fire time late.
- Raise `OPEN_CLICK_ARM_LEAD_MS` in `scheduler.py` from `40` to `80` ms so SQLite claim (`~10 ms`) + policy gate (`~5 ms`) + CDP IPC (`~15–35 ms`) reliably complete before `target_epoch_ms` with margin.
- Keep the existing `ipc_half_ms` reconstruction in `adapter.py` to populate `ClickTiming.started_at` and `started_offset_ms`.

### 3c. Live click-to-send & drift telemetry

Add the following fields to `order_execution_summary` in `scheduler.py`:

- `planned_click_at`: ISO timestamp of `click_plan.click_at[0]` (when `in_page`).
- `planned_click_drift_ms`: `(datetime.fromisoformat(first_call.started_at) - click_plan.click_at[0]).total_seconds() * 1000.0` (rounded to `3` decimals) — directly verifies whether `IN_PAGE_CLICK_JS` fires at `~0 ms` relative to plan.
- `observed_order_post_sent_at`: `sent_at` of the first `http_events` entry matching `method == "POST"` and `ORDER_API_PATH_RE.search(path)` (strictly excluding Elastic RUM `POST /intake/v2/rum/events` or non-order mutations).
- `observed_click_to_send_ms`: `round(order_post["sent_offset_ms"] - first_call.started_offset_ms, 3)` when both `first_call` and the matching `POST /core/api/v2/order` event exist.

### 3d. Phase 1 exit criteria (before starting Phase 2)

1. All existing + new Phase 1 unit tests pass.
2. Live VPS test confirms `planned_click_drift_ms` drops from `+12..+33 ms` down to `~0–2 ms`.
3. Collect `observed_click_to_send_ms` across multiple live opens to inspect host variance (and see how much cold-vs-warm spread exists).
4. Live-verify a side-aware `probe_price` calculation for both `buy` and `sell` against `d.easytrader.ir` (confirming EasyTrader's client-side form validation does *not* block submit and `POST /core/api/v2/order` returns HTTP 200 `8701` pre-open and `7003` intraday).

### 3e. Phase 1 PR title

Per `AGENTS.md`: `feat: drop pair click mode and calibrate single in-page timing`

---

## 4. Phase 2 — Automated Pre-Open Click-to-Send Lead Sampling (PR 2)

### 4a. Metric & `EasyTraderAdapter.measure_click_to_send`

Add `EasyTraderAdapter.measure_click_to_send(page, order, prepared, *, probe_price, probe_count, min_interval_s, batch_deadline_mono, should_continue)` returning a structured result (`warmup_ms`, `samples_ms`, `details`, `restored_ok`, `unexpected_accept`, `abort_reason`):

- **Same dispatch & timestamp path as live:** dispatches each sample click through `IN_PAGE_CLICK_JS` (with `target_epoch_ms = now`) and maps `started_mono` via the exact same `ipc_half_ms` formula used in `_execute_prepared_order`, ensuring sample `click_to_send_ms` matches live `observed_click_to_send_ms`.
- **Strict request/response matching:** attaches temporary `page.on("request")` and `page.on("response")` listeners filtered strictly to `method == "POST"` and `ORDER_API_PATH_RE.search(urlparse(url).path)`. Listeners and pending JSON-parse tasks are always cleaned up in `finally`.
- **Warmup + samples:** executes `1` warmup click (recorded and logged as `warmup_ms`, excluded from the lead calculation) + `open_click_lead_probes` (default `3`, total `4` clicks) spaced `>= 1.5 s` apart (~5–7 s total), waiting for each `POST /core/api/v2/order` response before the next click.
- **Confirmation modal guard:** if `self.selectors.confirm_button` is non-empty, skip sampling cleanly (`confirm_button_configured`) since a bare click would not emit the POST.

### 4b. Safety invariants (all mandatory)

1. **Strict pre-`08:45` gate & mode gate:**
   Sample only when all of the following hold:
   - `settings.open_click_lead_enabled` is `True`.
   - `not effective_dry_run` and host `clock_health.synchronized is True` without warnings.
   - Resolved mode is `"in_page"` (never `single`).
   - `now_tehran()` is strictly before `08:45:00 − open_click_lead_guard_s` on `target_dt.date()`, and `target_dt >= 08:45:00` on that date. **Never sample intraday orders** (e.g., `09:31` / `09:33` tests) — even with `probe_price`, intraday behavior is never risked unnecessarily.
   - `batch_deadline` leaves enough time for the batch before both `08:45:00 − guard_s` and `pre_lead_dispatch_at − 2 s`.
2. **Live-verified out-of-band `probe_price`:**
   Derive a tick-safe, side-aware out-of-band `probe_price` verified in Phase 1 exit criteria (e.g., far below `order.price` for `buy`, far above `order.price` for `sell`, avoiding `<= 0` or client-side form rejections that suppress the POST). Read back `probe_price` before clicking; if client-side validation disables submit or no `POST` is emitted, restore and fall back to `lead = 0`.
3. **`try…finally` restore + fail-closed ticket verification:**
   Wrap probe-price mutation and the entire sampling loop in `try…finally` so any timeout, cancellation, or error still attempts restoration of `order.price` (and `order.quantity` if cleared by the SPA). After the loop/restore, verify full ticket readback (`quantity`, `price`, expected active `side` button/tab state, and enabled + connected `submit_button`).
   - Measurement failure (no POST, response timeout, too few kept samples, wild value) **after verified restore** → audit-log `click_to_send_unavailable` and continue with `lead = 0`.
   - **Any restore or readback failure** → **fail closed**: finalize the order as `FAILED` (`probe_restore_failed`), notify the user, and never click at `T`.
4. **Authoritative response check (`isSuccessful is False`):**
   Parse every sample response with `_parse_oms_order_payload`. If any sample ever returns `isSuccessful is True` (`SUBMITTED`) or an unexpected non-rejection status, abort sampling immediately, emit an `ERROR` audit log and urgent user notification, restore if needed, and **fail closed** (`FAILED`, `probe_unexpectedly_accepted`) rather than risking a duplicate live order at `T`.
5. **Hard deadline & per-sample abort checks:**
   Before *every* click, check `self._stop_event`, user kill-switch, user enabled, order enabled, and remaining time against `batch_deadline_mono`. Bound each click + response wait with `asyncio.timeout`, guaranteeing sampling can never delay `dispatch_at`.

### 4c. Lifecycle placement, `OutcomeMonitor` isolation, and per-user scoping

- **Pre-`mark_prewarmed` placement:**
  Run click-to-send sampling inside `_execute_order_lifecycle` *after* `_prewarm_order_body` fills and verifies the ticket, and *before*:
  1. `OutcomeMonitor` installation (`_prepare_outcome_monitor`) — or explicitly close and reinstall `OutcomeMonitor` after waiting for any sample rejection toast to settle/clear so `INSTALL_MONITOR`'s baseline `inspect()` starts cleanly at `generation = 0, journal = []`.
  2. Capturing the final `prewarm` screenshot (so the saved prewarm artifact proves the restored live ticket, not `probe_price`).
  3. `ledger.mark_prewarmed(...)`, `order_prewarmed` audit log, and `"Order Pre-warmed"` notification.
- **Per-`(open_at, user_id)` scoping & serialization:**
  Key cached leads in `OrderScheduler` by `(open_at.isoformat(), user_id)` (not globally by `open_at`) because each user has an isolated `BrowserContext` (`browser.py`) whose CORS/SW/connection state is warmed and measured independently.
  - Guard `(open_at.isoformat(), user_id)` with an `asyncio.Lock` so concurrent orders for the same user at the same `open_at` do not run duplicate probe batches or contend with each other's prewarm, and acquire `_symbol_pacer` if multiple same-symbol orders could ever probe within 300 ms.
  - Prune expired `(open_at, user_id)` entries alongside `_prune_open_edges`.

### 4d. Conservative estimator (`timeutil.compute_click_to_send_lead`)

Pure function returning a result dataclass (`lead_ms`, `warmup_ms`, `warm_samples_ms`, `kept_ms`, `dropped_ms`, `min_warm_ms`, `safety_margin_ms`, `reason`):

1. Exclude `warmup_ms` from the calculation (still preserve it in audit telemetry).
2. Keep finite `warm_samples_ms` with `v > 0`.
3. Drop stall outliers where `v > 2 * _median(others)` (mirroring `filter_edge_samples`, without the two-stage offset step).
4. Require `len(kept) >= 2`; otherwise return `lead_ms = None` (`insufficient_samples`).
5. Reject if `min(kept) > max_ms` (`500 ms`) — return `lead_ms = None` (`exceeds_max_ms`) rather than clamping.
6. Compute `lead_ms = round(max(0.0, min(kept) - safety_margin_ms), 2)`.

### 4e. Applying the lead & telemetry

- `_plan_open_clicks(open_at, *, retry_max_attempts=1, click_lead=None)`:
  - Applies `click_at = (center_at - timedelta(milliseconds=lead_ms),)` **only** when `mode == "in_page"` and `click_lead` is fresh and `> 0`.
  - Composes additively with `COMPENSATE_BROKER_CLOCK_OFFSET` (applied first to `center_at`) and `OPEN_CLICK_ARM_LEAD_MS` (`dispatch_at = click_at[0] - timedelta(milliseconds=OPEN_CLICK_ARM_LEAD_MS)`).
  - Never shifts `single` mode (`loc.click()`).
- **Telemetry & warnings:**
  - Emit `click_to_send_ready` / `click_to_send_unavailable` audit logs with `open_at`, `user_id`, `warmup_ms`, `warm_samples_ms`, `kept_ms`, `dropped_ms`, `min_warm_ms`, `safety_margin_ms`, `lead_ms`, and `reason`.
  - Add `open_click_lead_ms`, `open_click_lead_sample_at`, `open_click_lead_fresh` (and `open_click_lead_reason`) to `OpenClickPlan` and `order_execution_summary`.
  - Warn in logs / `compensation_details` when `open_click_lead_enabled` is enabled on an order with `retry_max_attempts < 2` (since any early `8701` rejection cannot be retried).
  - Document in `docs/easytrader-live-findings.md` that applying `lead_ms` intentionally shifts `trigger_drift_ms` and `click_start_drift_ms` negative by `lead_ms`, while `planned_click_drift_ms` stays `~0 ms` and `observed_click_to_send_ms` measures real live accuracy.

### 4f. Config, `app_state`, UI, docs

- **`config.py` (`Settings`):**
  - `open_click_lead_enabled: bool = False` (env `OPEN_CLICK_LEAD_ENABLED`)
  - `open_click_lead_probes: int = Field(default=3, ge=2, le=6)`
  - `open_click_lead_safety_margin_ms: int = Field(default=15, ge=0, le=200)`
  - `open_click_lead_max_ms: int = Field(default=500, ge=50, le=2000)`
  - `open_click_lead_guard_s: int = Field(default=15, ge=5, le=45)`
- **`ledger.py` & `web/`:**
  - Persist `open_click_lead_enabled` in `app_state` via `get_runtime_execution_settings` / `set_runtime_execution_settings` and load on startup in `AppServices`.
  - Expose the `open_click_lead_enabled` toggle in Diagnostics (`_diag_cards.html`, `web/app.py`, `web/ui_text.py`) using the `Form(None)` partial-update pattern fixed in Phase 1.
- **Docs:**
  - Add a "Single-click timing & pre-open click-to-send lead" section to `docs/easytrader-live-findings.md` (covering metric definition, `page.on("request")` semantics, conservative `min(warm) - margin` formula, `08:45:00` asymmetry, composition with `OPEN_CLICK_ARM_LEAD_MS` and clock compensation, and updated §5.1 config).
  - Update `.env.example`, `README.md`, and `CHANGELOG.md`.
- **Phase 2 PR title (per `AGENTS.md`):** `feat: automate pre-open click-to-send lead sampling`

---

## 5. Verification & Test Plan

### Phase 1 tests

- `tests/test_config.py`, `tests/test_ledger.py`: `OpenClickMode` defaults to `"in_page"`; legacy `"pair"` in env or `app_state` coerces cleanly to `"in_page"`; `set_runtime_execution_settings` rejects `"pair"`.
- `tests/test_adapter.py`, `tests/test_attempt_timing.py`: single `IN_PAGE_CLICK_JS` fires at absolute `target_epoch_ms` (`Date.now()` synced) without relative-delay IPC lag; no `armPair`/`disarmPair`/`_PREFER_SUBMITTED` references remain.
- `tests/test_scheduler.py`: `_plan_open_clicks` handles `in_page` and `single` with `OPEN_CLICK_ARM_LEAD_MS = 80`; `order_execution_summary` logs `planned_click_at`, `planned_click_drift_ms`, `observed_order_post_sent_at`, and `observed_click_to_send_ms` while ignoring non-order `POST`s (e.g. Elastic RUM).
- `tests/test_web.py`: Diagnostics renders only `in_page` and `single`; submitting `/diagnostics/execution-settings` with only one field preserves sibling runtime toggles.

### Phase 2 tests

- `tests/test_timeutil.py`: `compute_click_to_send_lead` covers warmup exclusion, `> 2×` stall rejection, `< 2` kept fallback, non-finite/`<= 0` filtering, `min(kept) > max_ms` rejection (not clamping), and `max(0.0, min(kept) - margin)` floor.
- `tests/test_adapter.py`: `measure_click_to_send` covers `1 + N` clicks, strict `POST /core/api/v2/order` filtering (ignoring RUM), `isSuccessful=false` check, abort + fail-closed on `isSuccessful=true`, `try…finally` restore on timeout/exception, fail-closed on restore/readback mismatch, `confirm_button` skip, and listener cleanup.
- `tests/test_scheduler.py`:
  - Decision matrix: `in_page` / `single` × clock-comp `off` / `on` × lead `fresh` / `absent` / `rejected`.
  - Pre-`08:45` gate rejects intraday orders (e.g. `09:31`) without clicking.
  - Restore failure finalizes order as `FAILED` before `T`; measurement failure with clean restore falls back to `lead = 0`.
  - `OutcomeMonitor` starts clean (`generation = 0, journal = []`) after sampling and `prewarm` screenshot reflects restored ticket.
  - Hard `batch_deadline` bounds sampling so `dispatch_at` is never delayed; kill-switch / `_stop_event` aborts between samples.
  - Per-`(open_at, user_id)` caching isolates different users' contexts while deduping/serializing concurrent orders for the same user.
- `tests/test_web.py` & `tests/test_ledger.py`: `open_click_lead_enabled` persistence in `app_state`, env-vs-DB startup override, and Diagnostics toggle round-trip without resetting `open_click_mode` or `compensate_broker_clock_offset`.
