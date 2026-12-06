"""Timezone, precision timestamp, and Linux NTP clock-sync utilities."""

from __future__ import annotations

import ctypes
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

TEHRAN_TZ = ZoneInfo("Asia/Tehran")
STA_UNSYNC = 0x0040


@dataclass(frozen=True, slots=True)
class ClockSyncStatus:
    """Represents host/kernel NTP clock synchronization status."""

    synchronized: bool | None
    estimated_error_ms: float | None
    offset_ms: float | None
    source: str
    warning: str | None = None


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
        # adjtimex offset/esterror are in microseconds (unless STA_NANO, still bounded check)
        est_ms = round(abs(tx.esterror) / 1000.0, 2)
        off_ms = round(tx.offset / 1000.0, 2)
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
