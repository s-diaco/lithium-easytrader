# Plan: Automated pre-open click-to-send lead (no manual timing)

Status: proposal — not yet implemented. Open questions are listed at the end (section 8).

## 1. Goal

Remove the hand-set "click ~80–90 ms early" step. A few minutes before each open, the app measures **click-to-send** (submit-button click dispatch → `POST /core/api/v2/order` observed) on the host it runs on, averages multiple pre-open samples with outlier rejection, and shifts the real in-page click earlier by that average so the POST leaves near `execute_at`. All time adjustments get documented in `docs/easytrader-live-findings.md`.

Why this is host-specific: today's figures — manual in-page samples 61/91 ms (lead ≈ 80–90 ms), live single path slower at ~135–160 ms, PaaS historically faster on the wire. Nothing about that is a shared constant, so the lead must be re-measured per host per open instant.

## 2. What already exists (verified in code)

- **Edge-sample machinery to mirror:** `scheduler._collect_open_edge` (scheduler.py:380) samples at T−180s→T−20s (`OPEN_EDGE_PROBES=5`), filters with `timeutil.filter_edge_samples` (drop any sample >2× the median of the others), averages, stores per `open_at` in `_open_edges`, audit-logs `open_edge_average_ready`.
- **The metric is already measured live:** in `adapter.py`, `AttemptTiming.click_calls[].started_offset_ms` and `http_events[].sent_offset_ms` are both offsets from the same `_ExecutionTrace.started_mono`. **Click-to-send = `sent_offset_ms − started_offset_ms`** — you can already read it in `activity.csv`/`order_execution_summary`. That's just not *used* to schedule anything.
- **The page is already held pre-open:** `_execute_order_lifecycle` keeps a page lease from prewarm (T−60s) until the click; the form is filled and readback-verified (`_prewarm_order_body`). The sampling clicks run inside that same lease, right after prewarm.
- **Pre-open clicks are inherently safe:** OMS rejects *every* submission before 08:45 with `8701` (outside trading hours, HTTP 200 envelope) — plus `Guaranteed-Rejection-Live-Order` proved out-of-band price → guaranteed `7003` even mid-session.

## 3. Design

### a) Metric

`click_to_send_ms = t(POST /core/api/v2/order request observed) − t(click dispatched)`, via a `page.on("request")` listener + the existing `PAIR_CLICK_JS` single-click dispatch. Measures the exact live path (Service Worker intercept + CORS + connection pool), not probe RTT.

### b) Scheduler sampling phase

New concept keyed by `open_at` (same shape as `_open_edges`), pruned in `_prune_open_edges`:

- **Trigger:** after prewarm, when `now < target − CLICK_LEAD_GUARD_S` (~15 s), not dry-run, kill-switch off, and `open_click_lead_enabled`. One batch per `open_at`.
- **Adapter method** `measure_click_to_send(page, order, prepared, probe_price)`: for each of `OPEN_CLICK_LEAD_PROBES` (default 3) samples ≥1.5 s apart — fill probe price → dispatch click → capture send-minus-dispatch → wait for the HTTP 200 (8701/7003) response (rejection code irrelevant) → refill real price + verify readback. Returns `(samples_ms, details)`.
- **Aggregation:** new `timeutil.average_click_to_send_samples` — same median-outlier rule (drop >2× median; need ≥2 kept), clamp to `[0, open_click_lead_max_ms]`.
- **Telemetry:** `click_to_send_ready` / `click_to_send_unavailable` audit logs with per-sample ms and kept/dropped counts (mirrors `open_edge_average_ready`).
- **Failure = no lead:** log and continue exactly as today; never block the order.

### c) Applying the lead

- `_plan_open_clicks` fetches a fresh lead (`_fresh_open_lead`, same freshness window as `_fresh_open_edge`) and sets `click_at = center_at − lead`; pair mode uses `center_at − lead − one_way` and `center_at − lead + one_way`. **Only for `in_page`/`pair`** — the measured path. Composes additively with `COMPENSATE_BROKER_CLOCK_OFFSET` (applied first to `center_at`).
- `dispatch_at` stays `click_at[0] − OPEN_CLICK_ARM_LEAD_MS`; the two leads compose, POST leaves ≈ `center_at`.
- `OpenClickPlan` gains `lead_ms` / `lead_sample_at` / `lead_fresh`; add `open_click_lead_ms` etc. to `order_execution_summary`. `click_start_drift_ms` will now be negative by the lead — recorded explicitly so it stays explainable.

## 4. Safety

1. Pre-08:45 `8701` rejection is the primary guarantee; the guard window (finish ≥15 s before T) is a second one.
2. **Belt-and-braces:** sample clicks use an out-of-band probe price (guaranteed `7003` even if a clock error lands a sample inside the window); the real price is re-filled and readback-verified before the live click — the real order never leaves with the probe price.
3. No samples for dry-runs, kill-switched users, or if the batch would end inside the guard.
4. Clamped + fresh-only; wild or stale values ⇒ fall back to no lead.

## 5. Config / UI / docs

- Env settings: `open_click_lead_enabled` (default `false` — opt-in, mirroring how `COMPENSATE_BROKER_CLOCK_OFFSET` shipped), `open_click_lead_probes=3`, `open_click_lead_max_ms=500`, `open_click_lead_guard_s=15`. Persist via `app_state` (ledger.py:767 pattern) + Diagnostics form + i18n.
- `docs/easytrader-live-findings.md`: new "Pre-open click-to-send lead (automated)" section — metric definition (vs probe RTT / response RTT), why host-specific, sampling method with the 188.92 ms-stall-rejected example as the outlier analog, application formula (`click_at = center_at − lead`), composition with the arm lead and clock compensation, fallback rules, config table; update §5.1 starting config.

## 6. Implementation order

1. `timeutil.average_click_to_send_samples` + tests (pure).
2. Adapter `measure_click_to_send` + tests.
3. Scheduler `_collect_click_to_send` / freshness / prune / lifecycle hook + audit logs + tests.
4. Apply lead in `_plan_open_clicks` + warnings + telemetry; update existing `_plan_open_clicks` tests.
5. Config + `app_state` + `/diagnostics/execution-settings` + UI/i18n + tests.
6. Docs + changelog. PR title per AGENTS.md: `feat: automate pre-open click-to-send lead sampling`.

## 7. Risks

- A sample-click rejection toast (`:text('خطا')`) could theoretically be misread at T — sampling finishes ≥15 s earlier; verify/poll monitor state is reset before the live dispatch.
- Form state after a rejected sample — mitigated by refill + readback; failure ⇒ no lead.
- Multiple orders at the same instant — one batch per `open_at`, reused.

## 8. Open decisions (before implementing)

Two decisions need to be made before implementation starts:

1. **Default state** — opt-in (`OPEN_CLICK_LEAD_ENABLED=false`, enable from Diagnostics after live verification; matches how clock compensation was introduced) vs. default-on for `in_page`/`pair` vs. always-on?
2. **Sample payload** — out-of-band probe price with restore (belt-and-braces, recommended) vs. rely purely on the pre-open `8701` rejection vs. make it configurable?

## 9. Third party plan review by Deepseek

### Verdict

Direction is sound — host-specific pre-open measurement, median/outlier averaging, clamped lead, opt-in rollout, and failure fallback are the right shape. But the plan is **not ready to implement as written**; several safety and measurement assertions are wrong or underspecified.

### Blocking issues

1. **The primary safety guarantee only exists before 08:45.** The app allows arbitrary `execute_at` values — the live findings show orders at `09:31` and `09:33` (`docs/easytrader-live-findings.md:135-143`). Sampling after prewarm for such an order happens during trading hours, where `8701` does not apply and the probe price (`7003`) is the only protection. Needed: explicitly gate sampling to outside trading hours (or explicitly accept the `7003`-only risk after proving it across symbols/sides/price bands); define how `probe_price` is derived (tick size, side, daily band, avoiding client-side form rejection where no request is emitted, handling orders that are already out-of-band tests); and verify the sample response is actually a rejection (`isSuccessful is False`), not just "wait for HTTP 200 (rejection code irrelevant)". If ever accepted, abort/alert immediately.

2. **"Failure = no lead, never block the order" is unsafe after a sample click.** If the form restore (real price refill + readback) fails, continuing with "no lead" risks clicking with the probe price or a half-reset form. Restore failure must **fail closed**: verify the full ticket (symbol, side, quantity, price) after sampling and before live dispatch; if verification cannot be restored, finalize/fail the order rather than submit unknown state. This is separate from measurement failure (no POST/response), which can safely mean "no lead".

3. **Outcome-monitor / page-state side effects are understated.** Prewarm installs the outcome monitor (`adapter.py:1029`), and `execute_prepared_order` skips reinstalling it when the page is already monitored (`adapter.py:1473-1477`, early return at `1120-1122`). Sample clicks will advance monitor generations/journal and can leave rejection toasts, React error/loading state, or a cleared form. "Reset before live dispatch" needs a concrete mechanism: close/reinstall the monitor, wait for/clear stale toast state, re-verify DOM/form state, and confirm the submit button is still connected/enabled. Ideally also test live whether repeated clicks after a rejection behave identically.

4. **The metric definition / evidence is inaccurate.**
   - `sent_offset_ms` is captured in Python when Playwright emits the request event (`adapter.py:1390-1413`), and live `started_offset_ms` is estimated via `ipc_half_ms` (`adapter.py:1861-1888`). `page.on("request")` is not "the wire send": it is browser-side request observation, and it likely does not include SW→network queue or the ~260 ms cold CORS preflight blocking shown in the HAR findings. The claim "measures the exact live path (Service Worker intercept + CORS + connection pool)" is unverified and probably wrong.
   - Sampling must reuse the same `ipc_half_ms` mapping from `PAIR_CLICK_JS`'s `events[].started`, not timestamp `time.perf_counter()` before `evaluate`, or sample and live metrics won't match.
   - §1's figures are inconsistent with the documented live runs: click→POST was `09:31:00.012 → .073` = **61 ms** and `09:33:00.033 → .124` = **91 ms**, matching the manual samples. The `135–160 ms` figure looks like `sent_offset_ms` measured from `_ExecutionTrace.started_mono` (which includes claim/gate/setup), not click-to-send. Fix the premise/figures.

5. **"One batch per `open_at`, reused" is invalid across users/contexts.** Sampling runs inside one order's page lease after prewarm. Pages belong to per-user `BrowserContext`s (`browser.py:299+`), and contexts/caches/connections are closed on release (`close_immediately=True`). Another user's live click does not get the warmed preflight/connection/SW path and may look different. Also, sampling itself **warms** the path it measures (likely a benefit, especially for the ~260 ms preflight) — this must be acknowledged and the measurement applied to the same context/page that will click. Needed: key by `(open_at, user/context)` (or sample per order page), plus an in-flight lock/dedupe for concurrent orders, and explicit handling when the first batch fails.

6. **Guard checks only batch start.** `now < target − guard` isn't enough: per-sample response waits/timeouts, a late prewarm, or concurrent work can push the batch inside the guard or past `dispatch_at`. Add a hard batch deadline, per-sample timeout, stop/kill-switch checks between samples, listener cleanup, and an absolute guarantee that sampling never delays the live dispatch.

### Important clarifications

- **Clamp vs fallback contradiction:** "clamp to `[0, max]`" and "wild values ⇒ fall back to no lead" conflict. Define whether values above `open_click_lead_max_ms` clamp to the cap or are rejected.
- **Averaging rule:** the edge filter's second-stage offset rule doesn't apply to a scalar; define the exact click-to-send filter and handling of `0`, negative, non-finite, and too-few-kept samples.
- **Freshness:** reusing `OPEN_EDGE_LEAD_S` / `_fresh_open_edge` semantics for leads couples unrelated windows; use dedicated lead freshness/guard constants.
- **Timing telemetry / semantics:** applying the lead moves claim/arm/click earlier by `lead + OPEN_CLICK_ARM_LEAD_MS` (~120 ms), so `claim_started_at`, `actual_trigger_at`, `trigger_drift_ms`, and `click_start_drift_ms` all go negative relative to target; the kill-switch cutoff effectively moves earlier. Document this. Also record actual vs planned click drift (`started_at − click_at[0]`) and actual live click-to-send in `order_execution_summary` so the predicted lead can be validated.
- **Sampling noise:** three samples at quiet T−55s may underestimate CPU/JS latency at 08:45:00 under quote rendering and concurrent orders. Consider more samples/closer to T or a conservative statistic, and use live telemetry to tune.
- **Operational risk:** three rejected submissions per order/open may hit broker rate limits or create audit noise; mention/mitigate.
- **Config scope:** §5 lists all four settings as env + `app_state` + Diagnostics form, but the implementation section implies mainly the enabled toggle is runtime-editable. Decide which are runtime-editable vs env-only and test loading precedence/persistence.
- **Tests:** add the matrix `single/in_page/pair × compensation off/on × lead fresh/stale/absent/outlier`, plus restore-failure fail-closed, monitor isolation, no-delay guarantee, concurrent-order dedupe, and sampling-disabled guards.

### Recommendation on §8 open decisions

1. **Default state:** keep `open_click_lead_enabled=false` opt-in. Given the mid-session safety gap, form-state/monitor side effects, and unverified metric semantics, default-on is premature.
2. **Sample payload:** use an out-of-band probe price with restore, but only as defense-in-depth behind an out-of-session gate; define the probe-price derivation, verify `isSuccessful is false`, and fail closed on restore failure. Do not make probe-vs-no-probe configurable.