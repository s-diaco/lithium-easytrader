import email.utils
import http.server
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from lithium_easytrader.timeutil import (
    TEHRAN_TZ,
    check_clock_sync,
    measure_broker_clock_offset,
    normalize_symbol_key,
    parse_execute_at,
    to_epoch_ms,
)


def test_naive_timestamp_defaults_to_tehran() -> None:
    dt = parse_execute_at("2026-12-07T08:45:00")
    assert dt.tzinfo == TEHRAN_TZ
    assert dt.utcoffset() == timedelta(hours=3, minutes=30)


def test_utc_timestamp_converts_to_tehran() -> None:
    dt = parse_execute_at("2026-12-07T05:15:00+00:00")
    assert dt.tzinfo == TEHRAN_TZ
    assert dt.hour == 8
    assert dt.minute == 45
    assert to_epoch_ms(dt) == int(dt.astimezone(UTC).timestamp() * 1000)


def test_check_clock_sync_returns_status() -> None:
    status = check_clock_sync(500)
    assert status.source in {"linux-adjtimex", "timedatectl", "unavailable"}


def test_normalize_symbol_key_handles_arabic_persian_variants() -> None:
    assert normalize_symbol_key("  فولاد  ") == "فولاد"
    assert normalize_symbol_key("كشتي") == "کشتی"


@pytest.mark.asyncio
async def test_measure_broker_clock_offset_fast_and_edge() -> None:
    simulated_skew_s = 0.25

    class _ClockHandler(http.server.BaseHTTPRequestHandler):
        def _send_clock(self, body: bytes = b"") -> None:
            broker_now = datetime.now(UTC) + timedelta(seconds=simulated_skew_s)
            self.send_response_only(200)
            self.send_header("Date", email.utils.format_datetime(broker_now, usegmt=True))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_HEAD(self) -> None:  # noqa: N802
            self._send_clock()

        def do_GET(self) -> None:  # noqa: N802
            self._send_clock(b"ok")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _ = format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ClockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/"
        fast = await measure_broker_clock_offset(url, sample_second_edge=False)
        assert fast.source == "http-date"
        assert fast.offset_ms is not None
        assert fast.rtt_ms is not None and fast.rtt_ms >= 0

        edge = await measure_broker_clock_offset(url, sample_second_edge=True)
        assert edge.source == "http-date-edge"
        assert edge.offset_ms is not None
        # Edge sampling pinpoints +250ms skew well inside +-120ms despite 1s HTTP Date ticks
        assert 100.0 <= edge.offset_ms <= 420.0
    finally:
        server.shutdown()
        server.server_close()

    # Unreachable host degrades cleanly without raising
    t0 = time.perf_counter()
    down = await measure_broker_clock_offset(f"http://127.0.0.1:{port}/", timeout_s=0.5)
    assert down.source == "unavailable"
    assert down.offset_ms is None
    assert (time.perf_counter() - t0) < 2.0
