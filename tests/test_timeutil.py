from datetime import UTC, timedelta

from lithium_easytrader.timeutil import TEHRAN_TZ, check_clock_sync, parse_execute_at, to_epoch_ms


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
