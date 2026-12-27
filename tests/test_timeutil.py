import email.utils
import http.server
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from lithium_easytrader.timeutil import (
    DEFAULT_EASYTRADER_SERVER_TIME_URL,
    TEHRAN_TZ,
    check_clock_sync,
    compute_click_to_send_lead,
    derive_probe_price,
    measure_broker_clock_offset,
    normalize_symbol_key,
    parse_execute_at,
    resolve_broker_server_time_url,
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


def test_resolve_broker_server_time_url() -> None:
    assert (
        resolve_broker_server_time_url("https://d.easytrader.ir/")
        == DEFAULT_EASYTRADER_SERVER_TIME_URL
    )
    assert (
        resolve_broker_server_time_url("https://easytrader.ir/")
        == DEFAULT_EASYTRADER_SERVER_TIME_URL
    )
    assert resolve_broker_server_time_url("http://127.0.0.1:8080/") is None
    assert resolve_broker_server_time_url("https://d.easytrader.ir/", "off") is None
    assert resolve_broker_server_time_url("https://d.easytrader.ir/", "DISABLED") is None
    assert (
        resolve_broker_server_time_url("http://127.0.0.1:8080/", "https://custom.local/st")
        == "https://custom.local/st"
    )


@pytest.mark.asyncio
async def test_measure_broker_clock_offset_oms_server_time_and_fallback() -> None:
    simulated_skew_ms = 185.0
    state = {"mode": "ok"}

    class _OmsClockHandler(http.server.BaseHTTPRequestHandler):
        def _send_date_headers(self, status: int, body: bytes, ctype: str = "text/plain") -> None:
            broker_now = datetime.now(UTC) + timedelta(milliseconds=simulated_skew_ms)
            self.send_response_only(status)
            self.send_header("Date", email.utils.format_datetime(broker_now, usegmt=True))
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_HEAD(self) -> None:  # noqa: N802
            self._send_date_headers(200, b"")

        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/easy/api/account/server-time/"):
                if state["mode"] == "error":
                    self._send_date_headers(503, b"unavailable")
                    return
                if state["mode"] == "malformed":
                    self._send_date_headers(200, b'{"serverTimestamp": "bad"}', "application/json")
                    return
                server_ts = int(datetime.now(UTC).timestamp() * 1000 + simulated_skew_ms)
                payload = json.dumps({"diff": int(simulated_skew_ms), "serverTimestamp": server_ts})
                self._send_date_headers(200, payload.encode(), "application/json")
                return
            self._send_date_headers(200, b"ok")

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _ = format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OmsClockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}/"
        st_url = f"http://127.0.0.1:{port}/easy/api/account/server-time"

        fast = await measure_broker_clock_offset(
            base_url, sample_second_edge=False, server_time_url=st_url
        )
        assert fast.source == "oms-server-time"
        assert fast.offset_ms is not None and 100.0 <= fast.offset_ms <= 280.0
        assert fast.rtt_ms is not None and fast.rtt_ms > 0

        edge = await measure_broker_clock_offset(
            base_url, sample_second_edge=True, server_time_url=st_url
        )
        assert edge.source == "oms-server-time"
        assert edge.offset_ms is not None and 100.0 <= edge.offset_ms <= 280.0

        state["mode"] = "error"
        fb_fast = await measure_broker_clock_offset(
            base_url, sample_second_edge=False, server_time_url=st_url
        )
        assert fb_fast.source == "http-date"

        state["mode"] = "malformed"
        fb_edge = await measure_broker_clock_offset(
            base_url, sample_second_edge=True, server_time_url=st_url
        )
        assert fb_edge.source == "http-date-edge"
    finally:
        server.shutdown()
        server.server_close()


def test_check_linux_adjtimex_handles_sta_nano_and_microseconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    import lithium_easytrader.timeutil as timeutil_mod

    state = {"status": timeutil_mod.STA_NANO | 0x0001, "offset": -12301, "esterror": 250}

    class _FakeLibc:
        def adjtimex(self, ptr: object) -> int:
            # ctypes.byref(tx) wraps tx in _obj
            tx = ptr._obj  # type: ignore[attr-defined]
            tx.status = state["status"]
            tx.offset = state["offset"]
            tx.esterror = state["esterror"]
            return 0

    monkeypatch.setattr(timeutil_mod.sys, "platform", "linux")
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: _FakeLibc())

    nano = timeutil_mod._check_linux_adjtimex(500)
    assert nano is not None
    assert nano.synchronized is True
    assert nano.offset_ms == -0.012
    assert nano.estimated_error_ms == 0.25

    state["status"] = 0x0001  # STA_NANO cleared -> offset in microseconds
    micro = timeutil_mod._check_linux_adjtimex(500)
    assert micro is not None
    assert micro.synchronized is True
    assert micro.offset_ms == -12.301
    assert micro.estimated_error_ms == 0.25


def test_compute_click_to_send_lead_estimator_and_rejections() -> None:
    # Excludes warmup, drops >2x stall, uses min(kept) - margin
    est = compute_click_to_send_lead(
        [68.0, 220.0, 62.0, 70.0],
        warmup_ms=260.0,
        safety_margin_ms=15.0,
        max_ms=500.0,
    )
    assert est.reason == "ok"
    assert est.warmup_ms == 260.0
    assert est.kept_ms == (68.0, 62.0, 70.0)
    assert est.dropped_ms == (220.0,)
    assert est.min_warm_ms == 62.0
    assert est.median_warm_ms == 68.0
    assert est.base_warm_ms == 62.0
    assert est.estimator == "min"
    assert est.lead_ms == 47.0

    # Median estimator uses median(kept) - margin
    est_med = compute_click_to_send_lead(
        [27.61, 43.49, 34.02],
        warmup_ms=31.23,
        safety_margin_ms=5.0,
        max_ms=500.0,
        estimator="median",
    )
    assert est_med.reason == "ok"
    assert est_med.estimator == "median"
    assert est_med.min_warm_ms == 27.61
    assert est_med.median_warm_ms == 34.02
    assert est_med.base_warm_ms == 34.02
    assert est_med.lead_ms == 29.02

    # Lower bound floors at 0.0 when min(kept) <= safety_margin_ms
    floored = compute_click_to_send_lead([10.0, 12.0], safety_margin_ms=15.0, max_ms=500.0)
    assert floored.reason == "ok"
    assert floored.lead_ms == 0.0

    # Filters non-finite / <= 0 values and rejects < 2 kept
    too_few = compute_click_to_send_lead([0.0, -5.0, float("nan"), 65.0], estimator="median")
    assert too_few.reason == "insufficient_samples"
    assert too_few.estimator == "median"
    assert too_few.median_warm_ms is None
    assert too_few.base_warm_ms is None
    assert too_few.lead_ms is None

    # Rejects when base_warm_ms exceeds max_ms instead of clamping
    too_high = compute_click_to_send_lead([540.0, 560.0, 550.0], max_ms=500.0)
    assert too_high.reason == "exceeds_max_ms"
    assert too_high.min_warm_ms == 540.0
    assert too_high.base_warm_ms == 540.0
    assert too_high.lead_ms is None

    # Median exceeds max_ms even when min is <= max_ms
    med_too_high = compute_click_to_send_lead(
        [450.0, 520.0, 530.0], max_ms=500.0, estimator="median"
    )
    assert med_too_high.reason == "exceeds_max_ms"
    assert med_too_high.min_warm_ms == 450.0
    assert med_too_high.median_warm_ms == 520.0
    assert med_too_high.base_warm_ms == 520.0
    assert med_too_high.lead_ms is None

    with pytest.raises(ValueError, match="Unsupported click-to-send estimator"):
        compute_click_to_send_lead([30.0, 40.0], estimator="mean")  # type: ignore[arg-type]


def test_derive_probe_price_respects_side_and_tick_alignment() -> None:
    assert derive_probe_price(6800, "buy") == 3400
    assert derive_probe_price(6810, "buy") == 3400
    assert derive_probe_price(6805, "buy") == 3402
    assert derive_probe_price(6800, "sell") == 13600
    assert derive_probe_price(6810, "sell") == 13620
    assert derive_probe_price(0, "buy") is None
    assert derive_probe_price(100, "buy") is None  # == tick 100, cannot halve cleanly
    assert derive_probe_price(600_000_000, "sell") is None


@pytest.mark.asyncio
async def test_measure_broker_clock_offset_switches_to_get_on_head_connection_close() -> None:
    methods: list[str] = []

    class _HeadCloseHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self) -> None:  # noqa: N802
            methods.append("HEAD")
            self.send_response_only(200)
            self.send_header("Date", email.utils.format_datetime(datetime.now(UTC), usegmt=True))
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

        def do_GET(self) -> None:  # noqa: N802
            methods.append("GET")
            body = b"ok"
            self.send_response_only(200)
            self.send_header("Date", email.utils.format_datetime(datetime.now(UTC), usegmt=True))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            _ = format, args

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HeadCloseHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{port}/"
        fast = await measure_broker_clock_offset(url, sample_second_edge=False)
        assert fast.source == "http-date"
        assert fast.offset_ms is not None
        assert methods == ["HEAD", "GET", "GET"]

        methods.clear()
        edge = await measure_broker_clock_offset(url, sample_second_edge=True)
        assert edge.source == "http-date-edge"
        assert edge.offset_ms is not None
        assert methods[0] == "HEAD"
        assert len(methods) >= 3
        assert all(m == "GET" for m in methods[1:])
    finally:
        server.shutdown()
        server.server_close()
