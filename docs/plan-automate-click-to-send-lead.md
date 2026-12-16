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