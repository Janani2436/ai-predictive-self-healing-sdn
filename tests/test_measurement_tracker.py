"""Behavioral tests for the Ryu-independent measurement tracker."""

from datetime import datetime, timezone, timedelta

import pytest

from monitoring.measurement import PortCounterSample
from monitoring.measurement_tracker import MeasurementTracker


T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)


def sample(seconds=0, tx=1000, rx=2000, dpid=4, port=2):
    return PortCounterSample(
        dpid=dpid,
        port_no=port,
        timestamp=T0 + timedelta(seconds=seconds),
        monotonic_time=100.0 + seconds,
        tx_bytes=tx,
        rx_bytes=rx,
    )


def populated_tracker():
    tracker = MeasurementTracker()
    tracker.observe(sample())
    tracker.observe(sample(5, 60001000, 345750))
    return tracker


def test_first_sample_only_establishes_baseline():
    tracker = MeasurementTracker()
    assert tracker.observe(sample()) is None
    assert tracker.fresh_snapshot(T0) == []


def test_second_sample_produces_measurement():
    tracker = MeasurementTracker()
    tracker.observe(sample())

    result = tracker.observe(sample(5, 60001000, 345750))

    assert result is not None
    assert result.tx_throughput_mbps == pytest.approx(96.0)
    assert result.rx_throughput_mbps == pytest.approx(0.55)
    assert result.tx_utilization_pct == pytest.approx(96.0)


def test_latest_measurement_is_cached():
    tracker = populated_tracker()
    snapshot = tracker.fresh_snapshot(T0 + timedelta(seconds=5))

    assert len(snapshot) == 1
    assert snapshot[0].tx_throughput_mbps == pytest.approx(96.0)


def test_latest_measurement_replaces_previous():
    tracker = populated_tracker()
    result = tracker.observe(sample(10, 62501000, 970750))

    snapshot = tracker.fresh_snapshot(T0 + timedelta(seconds=10))
    assert snapshot == [result]
    assert result.tx_throughput_mbps == pytest.approx(4.0)


def test_zero_traffic_is_valid():
    tracker = MeasurementTracker()
    tracker.observe(sample())

    result = tracker.observe(sample(5))

    assert result is not None
    assert result.tx_throughput_mbps == 0.0
    assert result.rx_throughput_mbps == 0.0


@pytest.mark.parametrize("tx,rx", [
    (10, 345750),
    (60001000, 10),
    (10, 10),
])
def test_counter_reset_invalidates_cached_measurement(tx, rx):
    tracker = populated_tracker()

    assert tracker.observe(sample(10, tx, rx)) is None
    assert tracker.fresh_snapshot(T0 + timedelta(seconds=10)) == []


def test_recovery_after_counter_reset():
    tracker = populated_tracker()
    tracker.observe(sample(10, 100, 200))

    result = tracker.observe(sample(15, 625100, 625200))

    assert result is not None
    assert result.tx_throughput_mbps == pytest.approx(1.0)
    assert result.rx_throughput_mbps == pytest.approx(1.0)


def test_duplicate_sample_rejected():
    tracker = populated_tracker()

    assert tracker.observe(sample(5, 60001000, 345750)) is None
    assert tracker.fresh_snapshot(T0 + timedelta(seconds=5)) == []


def test_out_of_order_sample_rejected():
    tracker = populated_tracker()

    assert tracker.observe(sample(3, 1000, 2000)) is None
    assert tracker.fresh_snapshot(T0 + timedelta(seconds=5)) == []


def test_out_of_order_sample_does_not_replace_baseline():
    tracker = populated_tracker()
    tracker.observe(sample(3, 1000, 2000))

    result = tracker.observe(sample(10, 62501000, 970750))

    assert result is not None
    assert result.interval_seconds == 5.0
    assert result.tx_throughput_mbps == pytest.approx(4.0)


def test_stale_measurement_excluded():
    tracker = populated_tracker()

    assert tracker.fresh_snapshot(
        T0 + timedelta(seconds=40), 30.0
    ) == []


def test_stale_interval_start_excluded():
    tracker = populated_tracker()

    assert tracker.fresh_snapshot(
        T0 + timedelta(seconds=31), 30.0
    ) == []


def test_freshness_boundary_accepted():
    tracker = populated_tracker()

    assert len(tracker.fresh_snapshot(
        T0 + timedelta(seconds=30), 30.0
    )) == 1


def test_future_measurement_excluded():
    tracker = populated_tracker()

    assert tracker.fresh_snapshot(T0) == []


def test_port_invalidation_clears_measurement_and_baseline():
    tracker = populated_tracker()
    tracker.invalidate_port(4, 2)

    assert tracker.fresh_snapshot(T0 + timedelta(seconds=5)) == []
    assert tracker.observe(sample(10, 70001000, 500000)) is None


def test_switch_invalidation_preserves_other_switches():
    tracker = populated_tracker()

    tracker.observe(sample(dpid=2))
    tracker.observe(sample(5, 60001000, 345750, dpid=2))

    tracker.invalidate_switch(4)

    snapshot = tracker.fresh_snapshot(T0 + timedelta(seconds=5))

    assert len(snapshot) == 1
    assert snapshot[0].dpid == 2
    assert tracker.observe(sample(10, 70001000, 500000)) is None


def test_ports_are_tracked_independently():
    tracker = populated_tracker()

    tracker.observe(sample(port=3))
    tracker.observe(sample(5, 60001000, 345750, port=3))

    tracker.invalidate_port(4, 2)

    snapshot = tracker.fresh_snapshot(T0 + timedelta(seconds=5))

    assert len(snapshot) == 1
    assert snapshot[0].port_no == 3


def test_clear_removes_all_state():
    tracker = populated_tracker()
    tracker.clear()

    assert tracker.fresh_snapshot(T0 + timedelta(seconds=5)) == []
    assert tracker.observe(sample(10, 70001000, 500000)) is None


def test_snapshot_list_is_independent():
    tracker = populated_tracker()

    snapshot = tracker.fresh_snapshot(T0 + timedelta(seconds=5))
    snapshot.clear()

    assert len(tracker.fresh_snapshot(
        T0 + timedelta(seconds=5)
    )) == 1


def test_custom_capacity():
    tracker = MeasurementTracker(capacity_mbps=200.0)
    tracker.observe(sample())

    result = tracker.observe(sample(5, 60001000, 345750))

    assert result.tx_utilization_pct == pytest.approx(48.0)


@pytest.mark.parametrize("capacity", [
    0, -1, float("nan"), float("inf"), True, "100", None
])
def test_invalid_capacity_rejected(capacity):
    with pytest.raises(ValueError):
        MeasurementTracker(capacity_mbps=capacity)


@pytest.mark.parametrize("age", [
    0, -1, float("nan"), float("inf"), True, "30", None
])
def test_invalid_max_age_rejected(age):
    tracker = MeasurementTracker()

    with pytest.raises(ValueError):
        tracker.fresh_snapshot(T0, age)


def test_invalid_sample_type_rejected():
    tracker = MeasurementTracker()

    with pytest.raises(TypeError):
        tracker.observe(object())


def test_naive_snapshot_timestamp_rejected():
    tracker = MeasurementTracker()

    with pytest.raises(ValueError):
        tracker.fresh_snapshot(datetime(2027, 1, 1))


@pytest.mark.parametrize("port", [0, -1, True, 0xFFFFFF00])
def test_invalid_port_rejected(port):
    tracker = MeasurementTracker()

    with pytest.raises(ValueError):
        tracker.invalidate_port(4, port)


def test_invalid_switch_rejected():
    tracker = MeasurementTracker()

    with pytest.raises(ValueError):
        tracker.invalidate_switch(0)
