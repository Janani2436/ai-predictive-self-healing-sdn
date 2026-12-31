"""Behavioral tests for validated port measurements."""

from datetime import datetime, timedelta, timezone
from dataclasses import replace

import pytest

from monitoring.measurement import (
    PortCounterSample,
    calculate_measurement,
    normalize_dpid,
    normalize_timestamp,
)


START = datetime(2026, 12, 31, tzinfo=timezone.utc)


@pytest.fixture
def previous():
    return PortCounterSample(
        dpid=4,
        port_no=2,
        timestamp=START,
        monotonic_time=100.0,
        tx_bytes=1000,
        rx_bytes=2000,
    )


@pytest.fixture
def current(previous):
    return replace(
        previous,
        timestamp=START + timedelta(seconds=5),
        monotonic_time=105.0,
        tx_bytes=previous.tx_bytes + 60_000_000,
        rx_bytes=previous.rx_bytes + 343_750,
    )


@pytest.fixture
def measurement(previous, current):
    return calculate_measurement(previous, current, 100)


def test_directional_throughput(measurement):
    assert measurement.tx_throughput_mbps == pytest.approx(96)
    assert measurement.rx_throughput_mbps == pytest.approx(0.55)


def test_directional_utilization(measurement):
    assert measurement.tx_utilization_pct == pytest.approx(96)
    assert measurement.rx_utilization_pct == pytest.approx(0.55)
    assert measurement.utilization_pct == pytest.approx(96)


def test_reverse_heavy_traffic(previous, current):
    current = replace(
        current,
        tx_bytes=previous.tx_bytes + 343_750,
        rx_bytes=previous.rx_bytes + 60_000_000,
    )

    result = calculate_measurement(previous, current, 100)

    assert result.tx_utilization_pct == pytest.approx(0.55)
    assert result.rx_utilization_pct == pytest.approx(96)


def test_capacity_is_explicit(previous, current):
    result = calculate_measurement(previous, current, 200)

    assert result.tx_utilization_pct == pytest.approx(48)
    assert result.rx_utilization_pct == pytest.approx(0.275)


def test_zero_traffic(previous, current):
    current = replace(
        current,
        tx_bytes=previous.tx_bytes,
        rx_bytes=previous.rx_bytes,
    )

    result = calculate_measurement(previous, current, 100)

    assert result.tx_throughput_mbps == 0
    assert result.rx_throughput_mbps == 0


def test_uncapped_diagnostic_utilization(previous, current):
    result = calculate_measurement(previous, current, 50)

    assert result.tx_utilization_pct == pytest.approx(192)
    assert result.utilization_pct == 100
    assert result.ml_features()["utilization_pct"] == 100


def test_ml_feature_compatibility(measurement):
    assert measurement.ml_features() == {
        "tx_throughput_mbps": 96.0,
        "rx_throughput_mbps": 0.55,
        "utilization_pct": 96.0,
    }


def test_csv_compatibility(measurement, current):
    assert measurement.csv_row() == [
        current.timestamp.isoformat(),
        "0000000000000004",
        2,
        current.tx_bytes,
        current.rx_bytes,
        96.0,
        0.55,
        96.0,
    ]


@pytest.mark.parametrize("field", ["tx_bytes", "rx_bytes"])
def test_counter_reset_rejected(previous, current, field):
    current = replace(
        current, **{field: getattr(previous, field) - 1}
    )

    with pytest.raises(ValueError, match="Counter reset"):
        calculate_measurement(previous, current, 100)


@pytest.mark.parametrize("time", [100, 99])
def test_invalid_interval(previous, current, time):
    current = replace(current, monotonic_time=time)

    with pytest.raises(ValueError, match="sampling interval"):
        calculate_measurement(previous, current, 100)


@pytest.mark.parametrize("capacity", [
    0, -1, True, None, "100",
    float("nan"), float("inf"),
])
def test_invalid_capacity(previous, current, capacity):
    with pytest.raises(ValueError):
        calculate_measurement(previous, current, capacity)


@pytest.mark.parametrize("field,value", [
    ("dpid", 5),
    ("port_no", 3),
])
def test_different_ports_rejected(previous, current, field, value):
    current = replace(current, **{field: value})

    with pytest.raises(ValueError, match="different ports"):
        calculate_measurement(previous, current, 100)


@pytest.mark.parametrize("field,value", [
    ("dpid", True),
    ("dpid", 0),
    ("port_no", 0),
    ("port_no", True),
    ("port_no", 0xFFFFFF00),
    ("tx_bytes", -1),
    ("rx_bytes", -1),
    ("tx_bytes", True),
    ("rx_bytes", 1.5),
    ("tx_bytes", (1 << 64) - 1),
    ("rx_bytes", 1 << 64),
    ("monotonic_time", float("nan")),
    ("monotonic_time", float("inf")),
    ("monotonic_time", -1),
])
def test_invalid_sample(previous, field, value):
    with pytest.raises(ValueError):
        replace(previous, **{field: value})


@pytest.mark.parametrize("value,expected", [
    (4, 4),
    ("0000000000000004", 4),
    ("000000000000000a", 10),
    ("000000000000000A", 10),
    ("0000000000000010", 16),
])
def test_dpid_normalization(value, expected):
    assert normalize_dpid(value) == expected


@pytest.mark.parametrize("value", [
    "4", "xyz", True, 4.0, -1, 0, 1 << 64,
])
def test_invalid_dpid(value):
    with pytest.raises(ValueError):
        normalize_dpid(value)


def test_timestamp_normalization():
    assert normalize_timestamp(
        "2026-12-31T05:30:00+05:30"
    ) == START

    assert normalize_timestamp(
        "2026-12-31T00:00:00Z"
    ) == START


@pytest.mark.parametrize("value", [
    datetime(2026, 12, 31),
    "2026-12-31T00:00:00",
    "invalid",
    None,
])
def test_invalid_timestamp(value):
    with pytest.raises(ValueError):
        normalize_timestamp(value)


def test_non_increasing_timestamp(previous, current):
    current = replace(current, timestamp=previous.timestamp)

    with pytest.raises(ValueError, match="timestamps"):
        calculate_measurement(previous, current, 100)


def test_fresh_measurement(measurement):
    measurement.require_fresh(
        measurement.timestamp + timedelta(seconds=2), 15
    )


def test_freshness_boundary(measurement):
    measurement.require_fresh(
        measurement.timestamp + timedelta(seconds=10), 15
    )


def test_stale_measurement(measurement):
    with pytest.raises(ValueError, match="stale"):
        measurement.require_fresh(
            measurement.timestamp + timedelta(seconds=16), 15
        )


def test_future_measurement(measurement):
    with pytest.raises(ValueError, match="future"):
        measurement.require_fresh(
            measurement.timestamp - timedelta(seconds=1), 15
        )


def test_old_interval_rejected(measurement):
    with pytest.raises(ValueError, match="interval"):
        measurement.require_fresh(
            measurement.timestamp + timedelta(seconds=12), 15
        )


@pytest.mark.parametrize("max_age", [
    0, -1, True, float("nan"), float("inf"),
])
def test_invalid_freshness_limit(measurement, max_age):
    with pytest.raises(ValueError):
        measurement.require_fresh(
            measurement.timestamp, max_age
        )


def test_invalid_calculated_measurement(previous, current):
    with pytest.raises(ValueError, match="Non-finite"):
        calculate_measurement(previous, current, 1e-320)
