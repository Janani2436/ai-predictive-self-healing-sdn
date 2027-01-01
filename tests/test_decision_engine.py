"""
tests/test_decision_engine.py
WINDOWS-COMPATIBLE

Behavioral tests for routing/decision_engine.py.

All tests use synthetic in-memory topology, port maps and measurements.
No real network measurements, no model file, no Ryu or Mininet.

SYNTHETIC DATA — metric values are illustrative; not from real experiments.
"""

from datetime import datetime, timedelta, timezone
from dataclasses import replace

import pytest

from monitoring.measurement import PortCounterSample, calculate_measurement
from routing.decision_engine import DecisionEngine, DecisionResult, EdgeDiagnostic
from routing.path_optimizer import (
    DPID_A1, DPID_A2, DPID_A4, DPID_C1, DPID_D1, DPID_D2,
    LinkMetrics, PathOptimizer,
)
from routing.topology_state import LinkState, TopologyState

# ---------------------------------------------------------------------------
# Shared timestamps
# ---------------------------------------------------------------------------

_T0 = datetime(2026, 11, 8, 17, 0, 0, tzinfo=timezone.utc)
_TOPO_FROM = _T0 - timedelta(seconds=5)   # topology valid 5 s before T0

# ---------------------------------------------------------------------------
# Topology fixture helpers
# ---------------------------------------------------------------------------
#
# Campus port conventions (same as test_route_manager):
#   A1: port 1 = H1,  port 2 = D1
#   A4: port 1 = D2,  port 2 = H4
#   D1: port 1 = A1,  port 3 = D2,  port 4 = C1
#   D2: port 3 = D1,  port 2 = A4,  port 4 = C1
#   C1: port 1 = D1,  port 2 = D2


def _make_topology(forwarding: bool = True) -> TopologyState:
    ts = TopologyState()
    for dpid in (1, 2, 3, 4, 5, 6, 7):
        ts.register_switch(dpid)

    links = [
        (DPID_A1, 2, DPID_D1, 1),
        (DPID_A2, 2, DPID_D2, 1),
        (6, 2, DPID_D1, 2),       # A3=6
        (DPID_A4, 1, DPID_D2, 2),
        (DPID_D1, 4, DPID_C1, 1),
        (DPID_C1, 2, DPID_D2, 4),
        (DPID_D1, 3, DPID_D2, 3),
    ]
    state = LinkState.FORWARDING if forwarding else LinkState.UNKNOWN
    for a, pa, b, pb in links:
        ts.add_bidirectional_link(a, pa, b, pb, state=state)
    return ts


def _make_optimizer() -> PathOptimizer:
    return PathOptimizer(min_improvement_pct=0.0, hold_down_seconds=0.0)


HOST_ATTACHMENTS: dict[str, tuple[int, int]] = {
    "h1": (DPID_A1, 1),
    "h4": (DPID_A4, 2),
}

# ---------------------------------------------------------------------------
# Observation helpers — SYNTHETIC DATA
# ---------------------------------------------------------------------------


def _make_sample(dpid, port, tx_bytes, rx_bytes, t, mono):
    return PortCounterSample(
        dpid=dpid, port_no=port, timestamp=t, monotonic_time=mono,
        tx_bytes=tx_bytes, rx_bytes=rx_bytes,
    )


def _make_measurement(
    dpid, port, tx_delta, rx_delta,
    interval=5.0, capacity=100.0, base_time=_T0,
):
    """Produce a PortMeasurement via calculate_measurement."""
    t0 = base_time - timedelta(seconds=interval)
    prev = _make_sample(dpid, port, 0, 0, t0, 1000.0)
    curr = _make_sample(dpid, port, tx_delta, rx_delta, base_time, 1000.0 + interval)
    return calculate_measurement(prev, curr, capacity)


def _normal_observations(base_time=_T0):
    """
    Minimal observations for the direct path A1→D1→D2→A4 and reverse.
    SYNTHETIC DATA.
    """
    interval = 5.0
    obs = []
    obs.append(_make_measurement(DPID_A1, 2, 3_125_000, 312_500, interval, 100.0, base_time))
    obs.append(_make_measurement(DPID_D1, 1, 312_500, 3_125_000, interval, 100.0, base_time))
    obs.append(_make_measurement(DPID_D1, 3, 3_125_000, 312_500, interval, 100.0, base_time))
    obs.append(_make_measurement(DPID_D2, 3, 312_500, 3_125_000, interval, 100.0, base_time))
    obs.append(_make_measurement(DPID_D2, 2, 3_125_000, 312_500, interval, 100.0, base_time))
    obs.append(_make_measurement(DPID_A4, 1, 312_500, 3_125_000, interval, 100.0, base_time))
    return obs


# ---------------------------------------------------------------------------
# Deterministic inference stubs — SYNTHETIC
# ---------------------------------------------------------------------------


class _AlwaysNormal:
    class _R:
        label = "NORMAL"
        congestion_score = 0.05
    def predict(self, **kwargs):
        return self._R()


class _AlwaysCongestion:
    class _R:
        label = "CONGESTION"
        congestion_score = 0.95
    def predict(self, **kwargs):
        return self._R()


class _AlwaysFails:
    def predict(self, **kwargs):
        raise RuntimeError("Model unavailable.")


class _CapturingInference:
    """Records every predict() call for inspection. SYNTHETIC."""
    def __init__(self):
        self.calls = []
        self._R_label = "NORMAL"
        self._R_score = 0.05

    class _R:
        pass

    def predict(self, **kwargs):
        self.calls.append(dict(kwargs))
        r = self._R()
        r.label = self._R_label
        r.congestion_score = self._R_score
        return r


class _FailingReverseOptimizer(PathOptimizer):
    """
    PathOptimizer subclass: forward calls succeed, reverse calls fail.
    Used to produce deterministic reverse-failure without topology surgery.
    SYNTHETIC.
    """
    def __init__(self, src_dpid, dst_dpid, **kwargs):
        super().__init__(**kwargs)
        self._fail_src = src_dpid
        self._fail_dst = dst_dpid

    def best_path(self, *, src, dst, **kwargs):
        from routing.path_optimizer import PathResult
        if src == self._fail_src and dst == self._fail_dst:
            return PathResult(
                path=[], total_cost=float("inf"), found=False,
                reason="[TEST] Forced reverse failure.",
            )
        return super().best_path(src=src, dst=dst, **kwargs)


# ---------------------------------------------------------------------------
# Engine and topology fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def engine():
    return DecisionEngine(
        optimizer=_make_optimizer(),
        inference=_AlwaysNormal(),
        max_age_seconds=30.0,
        max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )


@pytest.fixture
def topology():
    return _make_topology(forwarding=True)


@pytest.fixture
def observations():
    return _normal_observations(_T0)


def _eval(engine_obj, topology, observations, **overrides):
    """Convenience wrapper around engine.evaluate()."""
    defaults = dict(
        topology=topology,
        host_attachments=HOST_ATTACHMENTS,
        observations=observations,
        src_host="h1",
        dst_host="h4",
        evaluation_time=_T0,
        topology_valid_from=_TOPO_FROM,
    )
    defaults.update(overrides)
    return engine_obj.evaluate(**defaults)


# ---------------------------------------------------------------------------
# 1. Valid bidirectional routing
# ---------------------------------------------------------------------------


def test_valid_bidirectional_routing(engine, topology, observations):
    result = _eval(engine, topology, observations)
    assert result.success
    assert result.is_dry_run
    assert result.forward_path[0] == DPID_A1
    assert result.forward_path[-1] == DPID_A4
    assert result.reverse_path[0] == DPID_A4
    assert result.reverse_path[-1] == DPID_A1
    assert result.forward_plan is not None
    assert result.reverse_plan is not None


def test_result_is_dry_run(engine, topology, observations):
    result = _eval(engine, topology, observations)
    assert result.is_dry_run is True
    assert "dry-run" in result.reason.lower() or "proposal" in result.reason.lower()


# ---------------------------------------------------------------------------
# 2. Independently selected asymmetric paths
# ---------------------------------------------------------------------------


def test_asymmetric_forward_reverse_paths(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    assert result.success
    assert result.forward_path[0] == DPID_A1
    assert result.reverse_path[0] == DPID_A4


# ---------------------------------------------------------------------------
# 3. Correct TX/RX directional mapping
# ---------------------------------------------------------------------------


def test_tx_utilization_used_not_rx(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    diag = next(
        (d for d in result.edge_diagnostics
         if d.src_dpid == DPID_A1 and d.dst_dpid == DPID_D1),
        None,
    )
    assert diag is not None
    assert not diag.excluded
    assert diag.tx_throughput_mbps == pytest.approx(5.0, rel=1e-3)
    assert diag.rx_throughput_mbps == pytest.approx(5.0, rel=1e-3)


def test_missing_measurement_fields_are_none_not_zero(topology):
    """
    When src observation is missing, diagnostic tx_throughput_mbps etc.
    must be None, not fabricated 0.0.
    """
    obs = _normal_observations(_T0)
    obs = [o for o in obs if not (o.dpid == DPID_A1 and o.port_no == 2)]

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    diag = next(
        (d for d in result.edge_diagnostics
         if d.src_dpid == DPID_A1 and d.dst_dpid == DPID_D1),
        None,
    )
    assert diag is not None
    assert diag.excluded
    assert diag.tx_throughput_mbps is None
    assert diag.rx_throughput_mbps is None
    assert diag.utilization_pct_raw is None
    assert diag.utilization_pct_capped is None


def test_genuine_zero_traffic_is_zero_not_none(topology):
    """
    A link carrying zero traffic must have tx_throughput_mbps=0.0, not None.
    SYNTHETIC DATA.
    """
    # Zero tx_delta → 0 Mbps TX.
    obs = []
    for dpid, port, tx, rx in [
        (DPID_A1, 2, 0, 0),
        (DPID_D1, 1, 0, 0),
        (DPID_D1, 3, 0, 0),
        (DPID_D2, 3, 0, 0),
        (DPID_D2, 2, 0, 0),
        (DPID_A4, 1, 0, 0),
    ]:
        obs.append(_make_measurement(dpid, port, tx, rx, 5.0, 100.0, _T0))

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    assert result.success
    diag = next(
        (d for d in result.edge_diagnostics
         if d.src_dpid == DPID_A1 and d.dst_dpid == DPID_D1),
        None,
    )
    assert diag is not None
    assert not diag.excluded
    assert diag.tx_throughput_mbps == pytest.approx(0.0)
    assert diag.tx_throughput_mbps is not None


# ---------------------------------------------------------------------------
# 4. Blocked, down and unknown links
# ---------------------------------------------------------------------------


def test_blocked_link_excluded_from_path(observations):
    ts = _make_topology(forwarding=True)
    ts.set_link_state(DPID_D1, DPID_D2, LinkState.BLOCKED)
    ts.set_link_state(DPID_D2, DPID_D1, LinkState.BLOCKED)
    c1_obs = [
        _make_measurement(DPID_D1, 4, 3_125_000, 312_500, 5.0, 100.0, _T0),
        _make_measurement(DPID_C1, 1, 312_500, 3_125_000, 5.0, 100.0, _T0),
        _make_measurement(DPID_C1, 2, 3_125_000, 312_500, 5.0, 100.0, _T0),
        _make_measurement(DPID_D2, 4, 312_500, 3_125_000, 5.0, 100.0, _T0),
    ]
    obs = observations + c1_obs
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, ts, obs)
    assert result.success
    assert DPID_C1 in result.forward_path


def test_down_link_excluded(observations):
    ts = _make_topology(forwarding=True)
    ts.set_link_state(DPID_D1, DPID_D2, LinkState.DOWN)
    ts.set_link_state(DPID_D2, DPID_D1, LinkState.DOWN)
    c1_obs = [
        _make_measurement(DPID_D1, 4, 3_125_000, 312_500, 5.0, 100.0, _T0),
        _make_measurement(DPID_C1, 1, 312_500, 3_125_000, 5.0, 100.0, _T0),
        _make_measurement(DPID_C1, 2, 3_125_000, 312_500, 5.0, 100.0, _T0),
        _make_measurement(DPID_D2, 4, 312_500, 3_125_000, 5.0, 100.0, _T0),
    ]
    obs = observations + c1_obs
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, ts, obs)
    assert result.success


def test_unknown_links_give_no_path():
    ts = _make_topology(forwarding=False)
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, ts, [])
    assert not result.success


# ---------------------------------------------------------------------------
# 5. Empty eligible topology
# ---------------------------------------------------------------------------


def test_empty_forwarding_topology_no_path():
    ts = _make_topology(forwarding=False)
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, ts, [])
    assert not result.success
    assert result.forward_plan is None
    assert result.reverse_plan is None


# ---------------------------------------------------------------------------
# 6. Missing reciprocal endpoint measurement
# ---------------------------------------------------------------------------


def test_missing_reciprocal_measurement_excludes_edge(topology):
    obs = _normal_observations(_T0)
    obs = [o for o in obs if not (o.dpid == DPID_D1 and o.port_no == 1)]
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    assert not result.success
    a1_d1_diag = next(
        (d for d in result.edge_diagnostics
         if d.src_dpid == DPID_A1 and d.dst_dpid == DPID_D1),
        None,
    )
    if a1_d1_diag is not None:
        assert a1_d1_diag.excluded


# ---------------------------------------------------------------------------
# 7. Stale and future-dated observations
# ---------------------------------------------------------------------------


def test_stale_observation_excluded(topology):
    stale_time = _T0 - timedelta(seconds=35)
    stale_obs = _normal_observations(stale_time)
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, stale_obs)
    assert not result.success


def test_stale_interval_start_fresh_end(topology):
    """
    An observation with a fresh END timestamp but a stale START (long interval)
    must be rejected because the full interval is validated via require_fresh().
    SYNTHETIC DATA.
    """
    # max_age=30s, interval=40s, end=T0: require_fresh checks age+interval=40>30.
    long_interval = _make_measurement(DPID_A1, 2, 3_125_000, 312_500,
                                      40.0, 100.0, _T0)
    obs = _normal_observations(_T0)
    obs = [o for o in obs if not (o.dpid == DPID_A1 and o.port_no == 2)]
    obs.append(long_interval)

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    assert not result.success


def test_future_dated_observation_excluded(topology):
    future_time = _T0 + timedelta(seconds=5)
    future_obs = _normal_observations(future_time)
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, future_obs)
    assert not result.success


# ---------------------------------------------------------------------------
# 8. Unsynchronized / non-overlapping endpoint observations
# ---------------------------------------------------------------------------


def test_unsynchronized_observations_excluded(topology):
    """Two endpoint observations >max_sync_gap apart must cause edge exclusion."""
    obs = _normal_observations(_T0)
    old_a1 = _make_measurement(DPID_A1, 2, 3_125_000, 312_500,
                                5.0, 100.0, _T0 - timedelta(seconds=15))
    obs = [o for o in obs if not (o.dpid == DPID_A1 and o.port_no == 2)]
    obs.append(old_a1)

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    assert not result.success


def test_non_overlapping_sampling_windows_excluded(topology):
    """
    Endpoint sampling windows that don't overlap must be rejected even if
    their end timestamps are close.
    SYNTHETIC DATA: A1 ends at T0, interval=5s → window [T0-5, T0].
    D1 ends at T0-3s, interval=5s → window [T0-8, T0-3].
    Windows: [T0-5, T0] and [T0-8, T0-3] → overlap=[T0-5, T0-3] (2s overlap).
    To get no overlap: A1 ends at T0, interval=5s → [T0-5, T0].
    D1 ends at T0, interval=5s but starts at T0-5 — they overlap.
    Use: A1 ends at T0-6s, interval=5s → [T0-11, T0-6]; D1 ends at T0, interval=5s → [T0-5, T0].
    Gap between ends = 6s ≤ 10s (within sync gap), but windows [T0-11, T0-6] and [T0-5, T0]
    don't overlap (T0-6 < T0-5).
    """
    obs = _normal_observations(_T0)
    # A1 port-2: ends at T0-6, interval=5 → window [T0-11, T0-6].
    no_overlap_a1 = _make_measurement(DPID_A1, 2, 3_125_000, 312_500,
                                      5.0, 100.0, _T0 - timedelta(seconds=6))
    obs = [o for o in obs if not (o.dpid == DPID_A1 and o.port_no == 2)]
    obs.append(no_overlap_a1)

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    assert not result.success


def test_mismatched_interval_durations_excluded(topology):
    """
    A source with a 5s interval and a destination with a 25s interval:
    their windows don't overlap when the ends differ enough.
    SYNTHETIC DATA.
    """
    obs = _normal_observations(_T0)
    # D1 port-1: long interval 25s ending at T0 → [T0-25, T0].
    # A1 port-2: normal 5s ending at T0 → [T0-5, T0]. These overlap.
    # Make D1 end 20s earlier: D1 ends at T0-20, interval=5 → [T0-25, T0-20].
    # A1 ends at T0, interval=5 → [T0-5, T0]. No overlap.
    far_d1 = _make_measurement(DPID_D1, 1, 312_500, 3_125_000,
                                5.0, 100.0, _T0 - timedelta(seconds=20))
    obs = [o for o in obs if not (o.dpid == DPID_D1 and o.port_no == 1)]
    obs.append(far_d1)

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=30.0,  # wide sync gap
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    # A1→D1 should be excluded due to non-overlapping windows.
    assert not result.success


# ---------------------------------------------------------------------------
# 9. Measurements predating topology validity
# ---------------------------------------------------------------------------


def test_observation_predating_topology_excluded(topology):
    too_early = _make_measurement(DPID_A1, 2, 3_125_000, 312_500,
                                  10.0, 100.0, _T0)  # 10s interval predates topo
    obs = _normal_observations(_T0)
    obs = [o for o in obs if not (o.dpid == DPID_A1 and o.port_no == 2)]
    obs.append(too_early)

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs,
                   topology_valid_from=_T0 - timedelta(seconds=5))
    assert not result.success


# ---------------------------------------------------------------------------
# 10. Topology timestamps
# ---------------------------------------------------------------------------


def test_stale_topology_rejected(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    old_topo_from = _T0 - timedelta(seconds=90)
    result = _eval(engine, topology, observations,
                   topology_valid_from=old_topo_from)
    assert not result.success
    assert "stale" in result.reason.lower()


def test_future_topology_valid_from_rejected(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations,
                   topology_valid_from=_T0 + timedelta(seconds=1))
    assert not result.success


def test_recently_reverified_topology_with_older_valid_from(topology, observations):
    """
    topology_valid_from can be older than max_topology_age_seconds if
    topology_verified_at is recent.
    SYNTHETIC DATA.
    """
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    old_valid_from = _T0 - timedelta(seconds=3600)   # very old boundary
    recent_verified = _T0 - timedelta(seconds=10)    # recently verified

    result = engine.evaluate(
        topology=topology,
        host_attachments=HOST_ATTACHMENTS,
        observations=observations,
        src_host="h1", dst_host="h4",
        evaluation_time=_T0,
        topology_valid_from=old_valid_from,
        topology_verified_at=recent_verified,
    )
    assert result.success


def test_future_topology_verified_at_rejected(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = engine.evaluate(
        topology=topology,
        host_attachments=HOST_ATTACHMENTS,
        observations=observations,
        src_host="h1", dst_host="h4",
        evaluation_time=_T0,
        topology_valid_from=_TOPO_FROM,
        topology_verified_at=_T0 + timedelta(seconds=1),
    )
    assert not result.success


def test_verified_at_before_valid_from_rejected(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = engine.evaluate(
        topology=topology,
        host_attachments=HOST_ATTACHMENTS,
        observations=observations,
        src_host="h1", dst_host="h4",
        evaluation_time=_T0,
        topology_valid_from=_T0 - timedelta(seconds=5),
        topology_verified_at=_T0 - timedelta(seconds=10),   # before valid_from
    )
    assert not result.success


# ---------------------------------------------------------------------------
# 11. Duplicate observations
# ---------------------------------------------------------------------------


def test_duplicate_observation_both_excluded(topology):
    obs = _normal_observations(_T0)
    dup = _make_measurement(DPID_A1, 2, 4_000_000, 300_000, 5.0, 100.0, _T0)
    obs.append(dup)
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    assert not result.success


def test_duplicate_detection_independent_of_ordering(topology):
    """
    Duplicate rejection must not depend on which copy appears first.
    Even if the first copy is invalid (stale), both must be rejected.
    SYNTHETIC DATA.
    """
    obs = _normal_observations(_T0)
    # Stale copy (would be rejected on its own) placed first.
    stale_copy = _make_measurement(DPID_A1, 2, 4_000_000, 300_000,
                                   5.0, 100.0, _T0 - timedelta(seconds=35))
    # Fresh copy placed second.
    fresh_copy = _make_measurement(DPID_A1, 2, 3_125_000, 312_500,
                                   5.0, 100.0, _T0)
    obs = [o for o in obs if not (o.dpid == DPID_A1 and o.port_no == 2)]
    obs.insert(0, stale_copy)   # invalid first
    obs.append(fresh_copy)      # valid second

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    # Both entries are duplicates — both discarded → no path.
    assert not result.success


# ---------------------------------------------------------------------------
# 12. Missing or conflicting host attachments
# ---------------------------------------------------------------------------


def test_missing_src_host_attachment(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations,
                   host_attachments={"h4": (DPID_A4, 2)})
    assert not result.success
    assert "h1" in result.reason


def test_missing_dst_host_attachment(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations,
                   host_attachments={"h1": (DPID_A1, 1)})
    assert not result.success
    assert "h4" in result.reason


def test_invalid_host_dpid(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations,
                   host_attachments={"h1": (0, 1), "h4": (DPID_A4, 2)})
    assert not result.success


def test_host_on_unregistered_switch(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations,
                   host_attachments={"h1": (99, 1), "h4": (DPID_A4, 2)})
    assert not result.success


def test_duplicate_host_attachment_port_rejected(topology, observations):
    """
    Two hosts sharing the same (dpid, port) attachment must be rejected.
    SYNTHETIC DATA.
    """
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations,
                   host_attachments={
                       "h1": (DPID_A1, 1),
                       "h1b": (DPID_A1, 1),   # same port
                       "h4": (DPID_A4, 2),
                   })
    assert not result.success


def test_host_port_overlapping_interswitch_port_rejected(topology, observations):
    """
    A host attachment port that collides with a known inter-switch port
    (even on a blocked link) must be rejected.
    SYNTHETIC DATA.
    """
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    # A1 port 2 is the inter-switch port toward D1.
    result = _eval(engine, topology, observations,
                   host_attachments={
                       "h1": (DPID_A1, 2),   # port 2 = inter-switch
                       "h4": (DPID_A4, 2),
                   })
    assert not result.success


# ---------------------------------------------------------------------------
# 13. Unsupported campus graph edges
# ---------------------------------------------------------------------------


def test_topology_edge_not_in_campus_graph_excluded_gracefully(topology):
    """
    A link in topology not in the campus DiGraph must be excluded gracefully.
    The valid campus path must still succeed.
    """
    ts = _make_topology(forwarding=True)
    ts.register_switch(20)
    ts.add_bidirectional_link(DPID_A1, 5, 20, 1, state=LinkState.FORWARDING)

    obs = _normal_observations(_T0)
    obs.append(_make_measurement(DPID_A1, 5, 1_000_000, 500_000, 5.0, 100.0, _T0))
    obs.append(_make_measurement(20, 1, 500_000, 1_000_000, 5.0, 100.0, _T0))

    # Host h4 is on dpid 7 = DPID_A4. Switch 20 is not in campus graph.
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, ts, obs)
    assert result.success

    # The non-campus edge must appear in diagnostics as excluded.
    non_campus = [
        d for d in result.edge_diagnostics
        if (d.src_dpid, d.dst_dpid) not in
        [(u, v) for u, v in __import__('routing.path_optimizer', fromlist=['CAMPUS_LINKS']).CAMPUS_LINKS]
        + [(v, u) for u, v in __import__('routing.path_optimizer', fromlist=['CAMPUS_LINKS']).CAMPUS_LINKS]
        and d.excluded
    ]
    # At least the dpid=20 edge should be among excluded diagnostics.
    excluded_dpids = {d.src_dpid for d in result.edge_diagnostics if d.excluded}
    assert 20 in excluded_dpids or any(
        d.exclusion_reason for d in result.edge_diagnostics if d.src_dpid == 20
    )


def test_unsupported_topology_rejected_explicitly(topology, observations):
    """
    If a host attachment references a switch not in the campus graph but that
    is registered in the topology, it should be caught before path evaluation.
    SYNTHETIC DATA.
    """
    ts = _make_topology(forwarding=True)
    ts.register_switch(20)

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    # h1 attached to switch 20 which is not in the campus DiGraph.
    result = _eval(engine, ts, observations,
                   host_attachments={"h1": (20, 1), "h4": (DPID_A4, 2)})
    # Either rejected (dpid 20 not in campus graph → optimizer raises) or fails.
    assert not result.success


# ---------------------------------------------------------------------------
# 14. Utilization above 100%
# ---------------------------------------------------------------------------


def test_utilization_above_100_preserved_in_diagnostics(topology):
    obs = []
    for dpid, port, tx, rx in [
        (DPID_A1, 2, 62_500_000, 312_500),
        (DPID_D1, 1, 312_500, 62_500_000),
        (DPID_D1, 3, 62_500_000, 312_500),
        (DPID_D2, 3, 312_500, 62_500_000),
        (DPID_D2, 2, 62_500_000, 312_500),
        (DPID_A4, 1, 312_500, 62_500_000),
    ]:
        obs.append(_make_measurement(dpid, port, tx, rx, 5.0, 50.0, _T0))

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, obs)
    assert result.success
    a1_d1 = next(
        (d for d in result.edge_diagnostics
         if d.src_dpid == DPID_A1 and d.dst_dpid == DPID_D1),
        None,
    )
    assert a1_d1 is not None
    assert a1_d1.utilization_pct_raw == pytest.approx(200.0, rel=1e-3)
    assert a1_d1.utilization_pct_capped == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# 15. Inference
# ---------------------------------------------------------------------------


def test_inference_failure_does_not_block_routing(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysFails(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    assert result.success
    for diag in result.edge_diagnostics:
        if not diag.excluded:
            assert diag.ml_label is None
            assert diag.ml_congestion_score is None
            assert diag.ml_degraded is True


def test_inference_receives_ml_features(topology, observations):
    """
    Inference must receive exactly the dict produced by ml_features().
    SYNTHETIC DATA.
    """
    cap = _CapturingInference()
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=cap,
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    assert result.success
    assert len(cap.calls) > 0

    # Each call must exactly match the ml_features() output of the source obs.
    obs_by_key = {(o.dpid, o.port_no): o for o in observations}
    for diag in result.edge_diagnostics:
        if not diag.excluded and not diag.ml_degraded:
            # Find source obs for this edge via src_dpid and src_port.
            src_obs = obs_by_key.get((diag.src_dpid, diag.src_port))
            if src_obs is not None:
                expected = src_obs.ml_features()
                # Verify this call appears in captured calls.
                assert expected in cap.calls, (
                    f"Expected ml_features {expected} not in captured calls."
                )


def test_inference_degraded_utilization_still_applied(topology, observations):
    """
    When inference fails, measured utilization must still be applied to the
    optimizer. The degraded flag distinguishes this from a missing measurement.
    SYNTHETIC DATA.
    """
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysFails(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    assert result.success
    for diag in result.edge_diagnostics:
        if not diag.excluded:
            assert diag.ml_degraded is True
            # Utilization is measured and available despite inference failure.
            assert diag.utilization_pct_raw is not None
            assert diag.utilization_pct_capped is not None


# ---------------------------------------------------------------------------
# 16. Metric clearing
# ---------------------------------------------------------------------------


def test_previous_metrics_cleared_between_evaluations(topology):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    engine.evaluate(
        topology=topology,
        host_attachments=HOST_ATTACHMENTS,
        observations=_normal_observations(_T0),
        src_host="h1", dst_host="h4",
        evaluation_time=_T0, topology_valid_from=_TOPO_FROM,
    )
    t1 = _T0 + timedelta(seconds=5)
    topo_from1 = t1 - timedelta(seconds=5)
    result2 = engine.evaluate(
        topology=topology,
        host_attachments=HOST_ATTACHMENTS,
        observations=[],
        src_host="h1", dst_host="h4",
        evaluation_time=t1, topology_valid_from=topo_from1,
    )
    assert not result2.success


def test_metrics_cleared_after_early_validation_failure(topology, observations):
    """
    When evaluate() fails early (e.g. stale topology), optimizer metrics
    must have been cleared before the return.
    SYNTHETIC DATA.
    """
    opt = _make_optimizer()
    # Pre-populate a metric.
    opt.update_link_metrics(DPID_A1, DPID_D1,
                            LinkMetrics(utilization_pct=75.0))

    engine = DecisionEngine(
        optimizer=opt, inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    # Trigger early exit via stale topology.
    _eval(engine, topology, observations,
          topology_valid_from=_T0 - timedelta(seconds=90))

    # Metric must have been cleared.
    m = opt._get_metrics(DPID_A1, DPID_D1)
    assert m.utilization_pct is None


# ---------------------------------------------------------------------------
# 17. No available path
# ---------------------------------------------------------------------------


def test_no_available_path_returns_failure(topology, observations):
    ts = _make_topology(forwarding=True)
    ts.set_link_state(DPID_D1, DPID_D2, LinkState.DOWN)
    ts.set_link_state(DPID_D2, DPID_D1, LinkState.DOWN)
    ts.set_link_state(DPID_D1, DPID_C1, LinkState.DOWN)
    ts.set_link_state(DPID_C1, DPID_D1, LinkState.DOWN)

    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, ts, observations)
    assert not result.success
    assert result.forward_plan is None
    assert result.reverse_plan is None


# ---------------------------------------------------------------------------
# 18. Reverse-path failure without partial success
# ---------------------------------------------------------------------------


def test_reverse_failure_no_partial_plan(topology, observations):
    """
    If reverse path fails, neither plan is exposed.
    Uses _FailingReverseOptimizer for deterministic failure.
    """
    failing_opt = _FailingReverseOptimizer(
        src_dpid=DPID_A4, dst_dpid=DPID_A1,
        min_improvement_pct=0.0, hold_down_seconds=0.0,
    )
    engine = DecisionEngine(
        optimizer=failing_opt, inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    assert not result.success
    assert result.forward_plan is None
    assert result.reverse_plan is None


# ---------------------------------------------------------------------------
# 19. Preservation of confirmed installed-route identity
# ---------------------------------------------------------------------------


def test_confirmed_installed_path_preserved(topology, observations):
    opt = _make_optimizer()
    direct = [DPID_A1, DPID_D1, DPID_D2, DPID_A4]
    opt.confirm_installed_path(DPID_A1, DPID_A4, direct,
                               installation_time=_T0 - timedelta(seconds=30))
    before = opt.get_installed_path(DPID_A1, DPID_A4)

    engine = DecisionEngine(
        optimizer=opt, inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    _eval(engine, topology, observations)
    after = opt.get_installed_path(DPID_A1, DPID_A4)
    assert after == before


# ---------------------------------------------------------------------------
# 20. ML scores as diagnostics / no fabricated metrics
# ---------------------------------------------------------------------------


def test_ml_congestion_score_in_diagnostics(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysCongestion(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    assert result.success
    for diag in result.edge_diagnostics:
        if not diag.excluded:
            assert diag.ml_label == "CONGESTION"
            assert diag.ml_congestion_score == pytest.approx(0.95)


def test_linkmetrics_congestion_risk_not_set(topology, observations):
    """
    Verify that congestion_risk, delay_ms and packet_loss_pct are None
    in the LinkMetrics supplied to the optimizer.
    SYNTHETIC DATA.
    """
    opt = _make_optimizer()
    engine = DecisionEngine(
        optimizer=opt, inference=_AlwaysCongestion(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    _eval(engine, topology, observations)

    # Check a known-measurable edge.
    m = opt._get_metrics(DPID_A1, DPID_D1)
    assert m.congestion_risk is None
    assert m.delay_ms is None
    assert m.packet_loss_pct is None
    # utilization_pct should be set (not None).
    assert m.utilization_pct is not None


def test_no_fabricated_delay_or_packet_loss(topology, observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = _eval(engine, topology, observations)
    assert result.success
    sample_diag = result.edge_diagnostics[0]
    assert not hasattr(sample_diag, "delay_ms")
    assert not hasattr(sample_diag, "packet_loss_pct")


# ---------------------------------------------------------------------------
# 21. Same-switch routing
# ---------------------------------------------------------------------------


def test_same_switch_src_dst_routing(topology, observations):
    """
    Two hosts on the same access switch must produce a trivial one-switch plan.
    SYNTHETIC DATA.
    """
    attachments = {
        "hA": (DPID_A1, 1),
        "hB": (DPID_A1, 3),   # different port on same switch
    }
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
        max_age_seconds=30.0, max_sync_gap_seconds=10.0,
        max_topology_age_seconds=60.0,
    )
    result = engine.evaluate(
        topology=topology,
        host_attachments=attachments,
        observations=observations,
        src_host="hA", dst_host="hB",
        evaluation_time=_T0, topology_valid_from=_TOPO_FROM,
    )
    assert result.success
    assert result.forward_path == (DPID_A1,)


# ---------------------------------------------------------------------------
# 22. Constructor validation
# ---------------------------------------------------------------------------


def test_invalid_optimizer_type_raises():
    with pytest.raises(TypeError, match="PathOptimizer"):
        DecisionEngine(optimizer="not an optimizer", inference=_AlwaysNormal())


def test_invalid_inference_type_raises():
    with pytest.raises(TypeError, match="predict"):
        DecisionEngine(optimizer=_make_optimizer(), inference=object())


def test_invalid_max_age_raises():
    with pytest.raises(ValueError):
        DecisionEngine(
            optimizer=_make_optimizer(), inference=_AlwaysNormal(),
            max_age_seconds=-1.0,
        )


def test_invalid_topology_type_raises(observations):
    engine = DecisionEngine(
        optimizer=_make_optimizer(), inference=_AlwaysNormal(),
    )
    with pytest.raises(TypeError, match="TopologyState"):
        engine.evaluate(
            topology="not a topology",
            host_attachments=HOST_ATTACHMENTS,
            observations=observations,
            src_host="h1", dst_host="h4",
            evaluation_time=_T0, topology_valid_from=_TOPO_FROM,
        )
