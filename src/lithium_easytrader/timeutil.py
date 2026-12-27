"""Timezone, precision timestamp, and Linux NTP clock-sync utilities."""

from __future__ import annotations

import asyncio
import ctypes
import email.utils
import math
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

TEHRAN_TZ = ZoneInfo("Asia/Tehran")
STA_UNSYNC = 0x0040
STA_NANO = 0x2000
# Shared freshness for Comp apply + coarse-vs-edge ledger protection (seconds).
BROKER_CLOCK_STATUS_FRESHNESS_S = 1800
DEFAULT_EASYTRADER_SERVER_TIME_URL = (
    "https://api-mts.orbis.easytrader.ir/easy/api/account/server-time"
)
BrokerClockSource = Literal["oms-server-time", "http-date-edge", "http-date", "unavailable"]
HIGH_PRECISION_CLOCK_SOURCES = ("oms-server-time", "http-date-edge")


@dataclass(frozen=True, slots=True)
class ClockSyncStatus:
    """Represents host/kernel NTP clock synchronization status."""

    synchronized: bool | None
    estimated_error_ms: float | None
    offset_ms: float | None
    source: str
    warning: str | None = None


@dataclass(frozen=True, slots=True)
class BrokerClockStatus:
    """Represents measured clock offset between local host and EasyTrader server."""

    offset_ms: float | None
    rtt_ms: float | None
    source: BrokerClockSource
    checked_at: str
    warning: str | None = None


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def filter_edge_samples(samples: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return non-outlier (offset_ms, rtt_ms) edge samples, or [] if fewer than 2 stay."""
    valid = [
        (float(offset), float(rtt))
        for offset, rtt in samples
        if math.isfinite(offset) and math.isfinite(rtt) and rtt > 0
    ]
    if len(valid) < 2:
        return []
    kept: list[tuple[float, float]] = []
    for index, sample in enumerate(valid):
        others = [item[1] for other, item in enumerate(valid) if other != index]
        if sample[1] > 2 * _median(others):
            continue
        kept.append(sample)
    if len(kept) >= 3:
        kept_rtts = [item[1] for item in kept]
        threshold = max(50.0, _median(kept_rtts))
        offset_kept: list[tuple[float, float]] = []
        for index, sample in enumerate(kept):
            other_offsets = [item[0] for other, item in enumerate(kept) if other != index]
            if abs(sample[0] - _median(other_offsets)) > threshold:
                continue
            offset_kept.append(sample)
        kept = offset_kept
    if len(kept) < 2:
        return []
    return kept


def average_edge_samples(samples: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Mean (offset_ms, rtt_ms) after dropping stalled round-trips and offset outliers.

    A sample whose RTT is more than twice the median of the others is a stall.
    Fewer than two kept samples cannot set the opening gap.
    """
    kept = filter_edge_samples(samples)
    if not kept:
        return None
    return (
        sum(item[0] for item in kept) / len(kept),
        sum(item[1] for item in kept) / len(kept),
    )


@dataclass(frozen=True, slots=True)
class ClickToSendLeadEstimate:
    """Click-to-send lead computed from warm pre-open samples."""

    lead_ms: float | None
    warmup_ms: float | None
    warm_samples_ms: tuple[float, ...]
    kept_ms: tuple[float, ...]
    dropped_ms: tuple[float, ...]
    min_warm_ms: float | None
    safety_margin_ms: float
    reason: str
    median_warm_ms: float | None = None
    base_warm_ms: float | None = None
    estimator: Literal["min", "median"] = "min"


def compute_click_to_send_lead(
    warm_samples_ms: list[float],
    *,
    warmup_ms: float | None = None,
    safety_margin_ms: float = 15.0,
    max_ms: float = 500.0,
    estimator: Literal["min", "median"] = "min",
) -> ClickToSendLeadEstimate:
    """Estimate click-to-send lead using min(kept) or median(kept) minus safety margin.

    Excludes the cold warmup sample, drops stalls > 2x the median of other warm
    samples, requires >= 2 kept warm samples, and rejects (returns None) instead
    of clamping when base_warm_ms > max_ms.
    """
    if estimator not in ("min", "median"):
        raise ValueError(f"Unsupported click-to-send estimator: {estimator!r}")
    warmup_clean = (
        round(float(warmup_ms), 2)
        if isinstance(warmup_ms, (int, float))
        and not isinstance(warmup_ms, bool)
        and math.isfinite(float(warmup_ms))
        and float(warmup_ms) > 0
        else None
    )
    valid = [
        round(float(v), 2)
        for v in warm_samples_ms
        if isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(float(v))
        and float(v) > 0
    ]
    warm_tuple = tuple(valid)
    margin = float(safety_margin_ms)
    if len(valid) < 2:
        return ClickToSendLeadEstimate(
            lead_ms=None,
            warmup_ms=warmup_clean,
            warm_samples_ms=warm_tuple,
            kept_ms=(),
            dropped_ms=warm_tuple,
            min_warm_ms=None,
            safety_margin_ms=margin,
            reason="insufficient_samples",
            median_warm_ms=None,
            base_warm_ms=None,
            estimator=estimator,
        )

    kept: list[float] = []
    dropped: list[float] = []
    for index, sample in enumerate(valid):
        others = [item for other, item in enumerate(valid) if other != index]
        if sample > 2.0 * _median(others):
            dropped.append(sample)
        else:
            kept.append(sample)

    if len(kept) < 2:
        return ClickToSendLeadEstimate(
            lead_ms=None,
            warmup_ms=warmup_clean,
            warm_samples_ms=warm_tuple,
            kept_ms=tuple(kept),
            dropped_ms=tuple(dropped),
            min_warm_ms=None,
            safety_margin_ms=margin,
            reason="insufficient_samples",
            median_warm_ms=None,
            base_warm_ms=None,
            estimator=estimator,
        )

    min_warm = round(min(kept), 2)
    median_warm = round(_median(kept), 2)
    base_warm = min_warm if estimator == "min" else median_warm
    if base_warm > max_ms:
        return ClickToSendLeadEstimate(
            lead_ms=None,
            warmup_ms=warmup_clean,
            warm_samples_ms=warm_tuple,
            kept_ms=tuple(kept),
            dropped_ms=tuple(dropped),
            min_warm_ms=min_warm,
            safety_margin_ms=margin,
            reason="exceeds_max_ms",
            median_warm_ms=median_warm,
            base_warm_ms=base_warm,
            estimator=estimator,
        )

    lead_ms = round(max(0.0, base_warm - margin), 2)
    return ClickToSendLeadEstimate(
        lead_ms=lead_ms,
        warmup_ms=warmup_clean,
        warm_samples_ms=warm_tuple,
        kept_ms=tuple(kept),
        dropped_ms=tuple(dropped),
        min_warm_ms=min_warm,
        safety_margin_ms=margin,
        reason="ok",
        median_warm_ms=median_warm,
        base_warm_ms=base_warm,
        estimator=estimator,
    )


def derive_probe_price(price: int, side: Literal["buy", "sell"]) -> int | None:
    """Derive a tick-aligned out-of-band probe price for pre-open sampling."""
    if price <= 0:
        return None
    tick = 100 if price % 100 == 0 else (10 if price % 10 == 0 else 1)
    if side == "buy":
        candidate = (price // (2 * tick)) * tick
        return candidate if tick <= candidate < price else None
    if side == "sell":
        candidate = price * 2
        return candidate if price < candidate <= 1_000_000_000 else None
    return None


_PERSIAN_CHAR_MAP = str.maketrans("يك", "یک")


def normalize_symbol_key(symbol: str) -> str:
    """Normalize ticker string (Arabic/Persian Yeh/Kaf & whitespace) for pacing keys."""
    collapsed = re.sub(r"\s+", " ", symbol.strip())
    return collapsed.translate(_PERSIAN_CHAR_MAP)


def now_tehran() -> datetime:
    """Return current timezone-aware datetime in Asia/Tehran."""
    return datetime.now(TEHRAN_TZ)


def now_utc() -> datetime:
    """Return current timezone-aware datetime in UTC."""
    return datetime.now(UTC)


def parse_execute_at(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp or datetime into Asia/Tehran aware datetime."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("execute_at cannot be empty")
        dt = datetime.fromisoformat(text)
    elif isinstance(value, datetime):
        dt = value
    else:
        raise TypeError("execute_at must be an ISO-8601 string or datetime")

    if dt.tzinfo is None:
        return dt.replace(tzinfo=TEHRAN_TZ)
    return dt.astimezone(TEHRAN_TZ)


def to_epoch_ms(dt: datetime) -> int:
    """Convert an aware datetime to UTC milliseconds since Unix epoch."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TEHRAN_TZ)
    return int(round(dt.timestamp() * 1000))


def format_tehran(dt: datetime | None) -> str:
    """Format a datetime cleanly in Asia/Tehran ISO-like notation."""
    if dt is None:
        return "-"
    aware = dt.replace(tzinfo=TEHRAN_TZ) if dt.tzinfo is None else dt.astimezone(TEHRAN_TZ)
    return aware.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " +03:30"


class _Timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class _Timex(ctypes.Structure):
    _fields_ = [
        ("modes", ctypes.c_uint),
        ("offset", ctypes.c_long),
        ("freq", ctypes.c_long),
        ("maxerror", ctypes.c_long),
        ("esterror", ctypes.c_long),
        ("status", ctypes.c_int),
        ("constant", ctypes.c_long),
        ("precision", ctypes.c_long),
        ("tolerance", ctypes.c_long),
        ("time", _Timeval),
        ("tick", ctypes.c_long),
        ("ppsfreq", ctypes.c_long),
        ("jitter", ctypes.c_long),
        ("shift", ctypes.c_int),
        ("stabil", ctypes.c_long),
        ("jitcnt", ctypes.c_long),
        ("calcnt", ctypes.c_long),
        ("errcnt", ctypes.c_long),
        ("stbcnt", ctypes.c_long),
        ("tai", ctypes.c_int),
        ("_pad1", ctypes.c_int),
        ("_pad2", ctypes.c_int),
        ("_pad3", ctypes.c_int),
        ("_pad4", ctypes.c_int),
        ("_pad5", ctypes.c_int),
        ("_pad6", ctypes.c_int),
        ("_pad7", ctypes.c_int),
        ("_pad8", ctypes.c_int),
        ("_pad9", ctypes.c_int),
        ("_pad10", ctypes.c_int),
        ("_pad11", ctypes.c_int),
    ]


def _check_linux_adjtimex(max_drift_ms: int) -> ClockSyncStatus | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        tx = _Timex()
        tx.modes = 0
        rc = libc.adjtimex(ctypes.byref(tx))
        if rc < 0:
            return None
        unsync = bool(tx.status & STA_UNSYNC) or rc == 5  # TIME_ERROR == 5
        # esterror is always in microseconds; offset is in nanoseconds when STA_NANO is set.
        est_ms = round(abs(tx.esterror) / 1000.0, 2)
        offset_divisor = 1_000_000.0 if (tx.status & STA_NANO) else 1000.0
        off_ms = round(tx.offset / offset_divisor, 3)
        warning = None
        if unsync:
            warning = "Kernel reports clock is NOT NTP-synchronized (STA_UNSYNC)"
        elif est_ms > max_drift_ms:
            warning = f"Estimated clock error ({est_ms} ms) exceeds threshold ({max_drift_ms} ms)"
        return ClockSyncStatus(
            synchronized=not unsync,
            estimated_error_ms=est_ms,
            offset_ms=off_ms,
            source="linux-adjtimex",
            warning=warning,
        )
    except Exception:
        return None


def _check_timedatectl() -> ClockSyncStatus | None:
    try:
        proc = subprocess.run(
            ["timedatectl", "show", "--property=NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        val = proc.stdout.strip().lower()
        synced = val == "yes"
        return ClockSyncStatus(
            synchronized=synced,
            estimated_error_ms=None,
            offset_ms=None,
            source="timedatectl",
            warning=None if synced else "timedatectl reports NTPSynchronized=no",
        )
    except Exception:
        return None


def check_clock_sync(max_drift_ms: int = 500) -> ClockSyncStatus:
    """Inspect kernel/OS NTP clock synchronization status safely."""
    status = _check_linux_adjtimex(max_drift_ms)
    if status is not None:
        return status
    td = _check_timedatectl()
    if td is not None:
        return td
    return ClockSyncStatus(
        synchronized=None,
        estimated_error_ms=None,
        offset_ms=None,
        source="unavailable",
        warning="Unable to verify OS NTP sync status",
    )


def _parse_http_date_header(date_value: str | None) -> datetime | None:
    if not date_value or not date_value.strip():
        return None
    try:
        dt = email.utils.parsedate_to_datetime(date_value.strip())
    except Exception:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def _probe_http_date_once(
    client: httpx.AsyncClient, url: str, *, use_get: bool = False
) -> tuple[datetime, float, float, float, bool] | None:
    """Perform one HTTP Date probe.

    Returns ``(broker_dt, offset_ms, rtt_ms, local_mid_epoch, switch_to_get)``.
    """
    t0_mono = time.perf_counter()
    t0_utc = datetime.now(UTC)
    if use_get:
        resp = await client.get(url)
        switch_to_get = True
    else:
        resp = await client.head(url)
        if resp.status_code in (405, 501) or not resp.headers.get("date"):
            t0_mono = time.perf_counter()
            t0_utc = datetime.now(UTC)
            resp = await client.get(url)
            switch_to_get = True
        else:
            switch_to_get = "close" in resp.headers.get("connection", "").lower()
    t1_mono = time.perf_counter()

    broker_dt = _parse_http_date_header(resp.headers.get("date"))
    if broker_dt is None:
        return None

    rtt_ms = (t1_mono - t0_mono) * 1000.0
    local_mid_epoch = t0_utc.timestamp() + (rtt_ms / 2000.0)
    offset_ms = (broker_dt.timestamp() - local_mid_epoch) * 1000.0
    return broker_dt, offset_ms, rtt_ms, local_mid_epoch, switch_to_get


def resolve_broker_server_time_url(base_url: str, configured_url: str = "") -> str | None:
    """Resolve the EasyTrader millisecond server-time endpoint, or None to disable."""
    raw = configured_url.strip()
    if raw.lower() in ("off", "none", "false", "disabled"):
        return None
    if raw:
        return raw
    host = (urlparse(base_url).hostname or "").strip().lower()
    if host == "easytrader.ir" or host.endswith(".easytrader.ir"):
        return DEFAULT_EASYTRADER_SERVER_TIME_URL
    return None


async def _probe_oms_server_time_once(
    client: httpx.AsyncClient, server_time_url: str
) -> tuple[float, float] | None:
    """Probe EasyTrader OMS millisecond server-time endpoint -> (offset_ms, rtt_ms)."""
    t0_mono = time.perf_counter()
    t0_utc = datetime.now(UTC)
    client_ms = int(t0_utc.timestamp() * 1000)
    resp = await client.get(
        f"{server_time_url.rstrip('/')}/{client_ms}",
        headers={"Accept": "application/json"},
    )
    t1_mono = time.perf_counter()
    rtt_ms = (t1_mono - t0_mono) * 1000.0
    if resp.status_code != 200 or rtt_ms <= 0:
        return None
    payload = resp.json()
    if not isinstance(payload, dict):
        return None
    raw_ts = payload.get("serverTimestamp")
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
        return None
    server_ts = float(raw_ts)
    if not math.isfinite(server_ts) or server_ts <= 1_500_000_000_000.0:
        return None
    local_mid_ms = t0_utc.timestamp() * 1000.0 + (rtt_ms / 2.0)
    return server_ts - local_mid_ms, rtt_ms


async def measure_broker_clock_offset(
    url: str,
    *,
    timeout_s: float = 3.0,
    sample_second_edge: bool = False,
    server_time_url: str | None = None,
) -> BrokerClockStatus:
    """Measure local vs EasyTrader offset (prefers 1ms OMS server-time, falls back to HTTP Date)."""
    checked_at = now_tehran().isoformat()
    if server_time_url is None:
        st_url = resolve_broker_server_time_url(url, "")
    elif not server_time_url.strip():
        st_url = None
    else:
        st_url = resolve_broker_server_time_url(url, server_time_url)
    try:
        async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=True) as client:
            if st_url is not None:
                st_samples: list[tuple[float, float]] = []
                for _ in range(3):
                    try:
                        st_probe = await _probe_oms_server_time_once(client, st_url)
                    except Exception:
                        st_probe = None
                    if st_probe is None:
                        break
                    st_samples.append(st_probe)
                if st_samples:
                    warm_st = st_samples[1:] if len(st_samples) > 1 else st_samples
                    best_st_offset, best_st_rtt = min(warm_st, key=lambda item: item[1])
                    return BrokerClockStatus(
                        offset_ms=round(best_st_offset, 2),
                        rtt_ms=round(best_st_rtt, 2),
                        source="oms-server-time",
                        checked_at=now_tehran().isoformat(),
                        warning=None,
                    )

            samples: list[tuple[datetime, float, float, float]] = []
            use_get = False
            for _ in range(3):
                probe = await _probe_http_date_once(client, url, use_get=use_get)
                if probe is not None:
                    broker_dt, offset_ms, rtt_ms, local_mid_epoch, switch_to_get = probe
                    use_get = use_get or switch_to_get
                    samples.append((broker_dt, offset_ms, rtt_ms, local_mid_epoch))

            if not samples:
                return BrokerClockStatus(
                    offset_ms=None,
                    rtt_ms=None,
                    source="unavailable",
                    checked_at=checked_at,
                    warning="Broker HTTP response did not include a valid Date header",
                )

            # Ignore the cold first sample when selecting lowest RTT if warm samples exist
            warm = samples[1:] if len(samples) > 1 else samples
            best_dt, best_offset, best_rtt, best_mid = min(warm, key=lambda item: item[2])

            if not sample_second_edge:
                return BrokerClockStatus(
                    offset_ms=round(best_offset, 2),
                    rtt_ms=round(best_rtt, 2),
                    source="http-date",
                    checked_at=checked_at,
                    warning=None,
                )

            # Second-edge calibration: watch for a clean 1-second HTTP Date rollover
            prev_dt, _, prev_rtt, prev_mid = samples[-1]
            prev_sec = int(prev_dt.timestamp())
            deadline = time.perf_counter() + 1.35
            while time.perf_counter() < deadline:
                await asyncio.sleep(0.03)
                probe = await _probe_http_date_once(client, url, use_get=use_get)
                if probe is None:
                    continue
                cur_dt, _, cur_rtt, cur_mid, switch_to_get = probe
                use_get = use_get or switch_to_get
                cur_sec = int(cur_dt.timestamp())
                if cur_sec == prev_sec + 1:
                    edge_local_epoch = (prev_mid + cur_mid) / 2.0
                    edge_offset_ms = (float(cur_sec) - edge_local_epoch) * 1000.0
                    avg_rtt = (prev_rtt + cur_rtt) / 2.0
                    return BrokerClockStatus(
                        offset_ms=round(edge_offset_ms, 2),
                        rtt_ms=round(avg_rtt, 2),
                        source="http-date-edge",
                        checked_at=now_tehran().isoformat(),
                        warning=None,
                    )
                prev_sec = cur_sec
                prev_mid = cur_mid
                prev_rtt = cur_rtt

            return BrokerClockStatus(
                offset_ms=round(best_offset, 2),
                rtt_ms=round(best_rtt, 2),
                source="http-date",
                checked_at=checked_at,
                warning="HTTP Date second boundary did not advance within 1.35s",
            )
    except Exception as exc:
        return BrokerClockStatus(
            offset_ms=None,
            rtt_ms=None,
            source="unavailable",
            checked_at=checked_at,
            warning=f"Broker clock probe failed: {exc}",
        )
