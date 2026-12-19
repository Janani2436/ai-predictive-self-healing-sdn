"""
tests/test_path_optimizer.py
WINDOWS-COMPATIBLE

Unit tests for routing/path_optimizer.py.

All tests run on Windows without Mininet, Ryu or OpenFlow.
No real network measurements are used.

SYNTHETIC DATA — metric values are illustrative; not from real experiments.
"""

from datetime import datetime, timedelta, timezone

import pytest

from routing.path_optimizer import (
    CAMPUS_LINKS,
    DPID_A1,
    DPID_A2,
    DPID_A3,
    DPID_A4,
    DPID_C1,
    DPID_D1,
    DPID_D2,
    SWITCH_NAMES,
    CostWeights,
    LinkMetrics,
    PathOptimizer,
    PathResult,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_T0 = datetime(2026, 11, 8, 16, 0, 0, tzinfo=timezone.utc)
_T_AFTER_HOLDDOWN = _T0 + timedelta(seconds=30)


def _opt(
    min_improvement_pct: float = 0.0,
    hold_down_seconds: float = 0.0,
    weights: CostWeights | None = None,
) -> PathOptimizer:
    """Return a fresh PathOptimizer with hysteresis disabled by default."""
    return PathOptimizer(
        weights=weights,
        min_improvement_pct=min_improvement_pct,
        hold_down_seconds=hold_down_seconds,
    )


def _set_all_links_known(opt: PathOptimizer, utilization_pct: float = 1.0) -> None:
    """Give every campus link a known, uniform, low-cost metric."""
    # SYNTHETIC DATA — uniform values to establish a baseline.
    for u, v in CAMPUS_LINKS:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=utilization_pct,
            delay_ms=1.0,
            packet_loss_pct=0.0,
            congestion_risk=0.0,
        ))


# ---------------------------------------------------------------------------
# Graph structure
# ---------------------------------------------------------------------------


def test_graph_has_seven_switches():
    opt = _opt()
    # Access the graph indirectly via SWITCH_NAMES
    assert len(SWITCH_NAMES) == 7


def test_campus_links_count():
    # Topology has exactly 7 switch-to-switch links as specified.
    assert len(CAMPUS_LINKS) == 7


def test_switch_name_map_complete():
    expected = {1: "C1", 2: "D1", 3: "D2", 4: "A1", 5: "A2", 6: "A3", 7: "A4"}
    assert SWITCH_NAMES == expected


# ---------------------------------------------------------------------------
# Invalid node validation
# ---------------------------------------------------------------------------


def test_best_path_invalid_src_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="Source node 99"):
        opt.best_path(src=99, dst=DPID_A4)


def test_best_path_invalid_dst_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="Destination node 42"):
        opt.best_path(src=DPID_A1, dst=42)


def test_update_metrics_nonexistent_edge_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="does not exist"):
        opt.update_link_metrics(DPID_A1, DPID_A4, LinkMetrics())


# ---------------------------------------------------------------------------
# LinkMetrics validation
# ---------------------------------------------------------------------------


def test_link_metrics_negative_delay_raises():
    m = LinkMetrics(delay_ms=-1.0)
    with pytest.raises(ValueError, match="delay_ms must be non-negative"):
        m.validate()


def test_link_metrics_utilization_over_100_raises():
    m = LinkMetrics(utilization_pct=101.0)
    with pytest.raises(ValueError, match="utilization_pct must be in"):
        m.validate()


def test_link_metrics_negative_loss_raises():
    m = LinkMetrics(packet_loss_pct=-0.1)
    with pytest.raises(ValueError, match="packet_loss_pct must be in"):
        m.validate()


def test_link_metrics_risk_over_1_raises():
    m = LinkMetrics(congestion_risk=1.1)
    with pytest.raises(ValueError, match="congestion_risk must be in"):
        m.validate()


def test_link_metrics_none_values_pass_validation():
    # None means unknown — should never raise.
    m = LinkMetrics(utilization_pct=None, delay_ms=None, packet_loss_pct=None, congestion_risk=None)
    m.validate()  # Must not raise.


# ---------------------------------------------------------------------------
# CostWeights validation
# ---------------------------------------------------------------------------


def test_cost_weights_negative_weight_raises():
    w = CostWeights(utilization=-0.1)
    with pytest.raises(ValueError, match="must be non-negative"):
        w.validate()


def test_cost_weights_unknown_penalty_out_of_range_raises():
    w = CostWeights(unknown_penalty=1.5)
    with pytest.raises(ValueError, match="unknown_penalty must be in"):
        w.validate()


def test_path_optimizer_invalid_min_improvement_raises():
    with pytest.raises(ValueError, match="min_improvement_pct must be non-negative"):
        PathOptimizer(min_improvement_pct=-1.0)


def test_path_optimizer_invalid_hold_down_raises():
    with pytest.raises(ValueError, match="hold_down_seconds must be non-negative"):
        PathOptimizer(hold_down_seconds=-5.0)


# ---------------------------------------------------------------------------
# H1→H4 path selection (via access switches A1 and A4)
# ---------------------------------------------------------------------------
# Host attachment: H1-A1, H4-A4.
# Two switch-level paths from A1 to A4:
#   Direct:  A1 → D1 → D2 → A4          (3 hops, no C1)
#   Via C1:  A1 → D1 → C1 → D2 → A4    (4 hops)


def test_h1_h4_direct_path_found_all_metrics_known():
    """With uniform low-cost metrics, the shorter (3-hop) path should be preferred."""
    opt = _opt()
    _set_all_links_known(opt, utilization_pct=1.0)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert result.path[0] == DPID_A1
    assert result.path[-1] == DPID_A4
    # Direct 3-hop path: A1-D1-D2-A4
    assert result.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]


def test_h1_h4_via_c1_path_found():
    """The 4-hop via-C1 path is reachable."""
    opt = _opt()
    _set_all_links_known(opt, utilization_pct=1.0)
    # Force the D1-D2 direct link to be very expensive.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0,
        delay_ms=500.0,
        packet_loss_pct=50.0,
        congestion_risk=1.0,
    ))
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert DPID_C1 in result.path, (
        f"Expected via-C1 path but got: {opt.path_names(result.path)}"
    )


def test_h1_h4_path_contains_no_host_nodes():
    """The path must only contain switch DPIDs."""
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    for node in result.path:
        assert node in SWITCH_NAMES, f"Non-switch node {node} found in path."


# ---------------------------------------------------------------------------
# Congestion-aware path selection
# ---------------------------------------------------------------------------


def test_congestion_on_direct_link_redirects_via_c1():
    """
    When the D1-D2 link has high congestion risk, the optimizer should
    prefer the longer but healthier via-C1 route.
    """
    # Use high congestion_risk weight to amplify the signal.
    weights = CostWeights(
        utilization=0.5,
        delay=0.1,
        packet_loss=0.5,
        congestion_risk=5.0,  # Heavy penalty for congestion risk.
        unknown_penalty=0.5,
    )
    opt = _opt(weights=weights)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Mark D1-D2 as highly congested.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=1.0,
        delay_ms=1.0,
        packet_loss_pct=0.0,
        congestion_risk=0.95,  # Externally supplied ML risk score.
    ))

    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert DPID_C1 in result.path, (
        f"Expected via-C1 path given high congestion risk on D1-D2, "
        f"got: {opt.path_names(result.path)}"
    )


def test_congestion_risk_zero_on_direct_link_prefers_direct():
    """With zero congestion risk everywhere, direct path is cheapest."""
    weights = CostWeights(
        utilization=1.0, delay=0.5, packet_loss=1.0, congestion_risk=5.0,
        unknown_penalty=0.5,
    )
    opt = _opt(weights=weights)
    _set_all_links_known(opt, utilization_pct=1.0)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert result.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]


# ---------------------------------------------------------------------------
# Failed link exclusion
# ---------------------------------------------------------------------------


def test_failed_d1_d2_link_forces_via_c1():
    """Explicitly failing D1-D2 must force the via-C1 path."""
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=_T0,
    )
    assert result.found
    assert DPID_D2 not in result.path[1:-1] or DPID_C1 in result.path, (
        "Failed D1-D2 link must not appear on a path that bypasses C1."
    )
    # Canonical via-C1 path: A1-D1-C1-D2-A4
    assert result.path == [DPID_A1, DPID_D1, DPID_C1, DPID_D2, DPID_A4]


def test_failed_link_symmetry():
    """Failing (D2, D1) should be identical to failing (D1, D2)."""
    opt1 = _opt()
    _set_all_links_known(opt1)
    r1 = opt1.best_path(DPID_A1, DPID_A4, failed_links=[(DPID_D1, DPID_D2)], evaluation_time=_T0)

    opt2 = _opt()
    _set_all_links_known(opt2)
    r2 = opt2.best_path(DPID_A1, DPID_A4, failed_links=[(DPID_D2, DPID_D1)], evaluation_time=_T0)

    assert r1.path == r2.path


def test_is_up_false_excludes_link():
    """A link with is_up=False should be treated as failed."""
    opt = _opt()
    _set_all_links_known(opt)
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=1.0, delay_ms=1.0, packet_loss_pct=0.0,
        congestion_risk=0.0, is_up=False,
    ))
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert DPID_C1 in result.path


# ---------------------------------------------------------------------------
# No available path
# ---------------------------------------------------------------------------


def test_no_path_when_all_routes_blocked():
    """
    Failing both D1-D2 and D1-C1 cuts A1 off from A4 entirely,
    because A1 is only reachable from D1 and D1 can then reach nothing.
    """
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2), (DPID_D1, DPID_C1)],
        evaluation_time=_T0,
    )
    assert not result.found
    assert result.path == []
    assert result.total_cost == float("inf")
    assert result.reason  # Non-empty explanation.


def test_no_path_result_has_inf_cost():
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2), (DPID_D1, DPID_C1)],
        evaluation_time=_T0,
    )
    assert result.total_cost == float("inf")


def test_path_found_after_connectivity_restored():
    """After losing connectivity, a fresh call with no failures finds a path."""
    opt = _opt()
    _set_all_links_known(opt)
    # First call: no path.
    opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2), (DPID_D1, DPID_C1)],
        evaluation_time=_T0,
    )
    # Second call: failures cleared.
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T_AFTER_HOLDDOWN)
    assert result.found


# ---------------------------------------------------------------------------
# Unknown / missing metrics
# ---------------------------------------------------------------------------


def test_unknown_metrics_not_treated_as_zero():
    """
    A link with all metrics None must have higher cost than a link with all
    metrics at zero — unknown is never the same as perfect.
    """
    opt = _opt()
    # Edge cost with all unknown metrics.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics())  # All None.
    unknown_cost = opt.link_cost(DPID_D1, DPID_D2)

    # Edge cost with all metrics at their best values.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=0.0, delay_ms=0.0, packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    perfect_cost = opt.link_cost(DPID_D1, DPID_D2)

    assert unknown_cost > perfect_cost, (
        f"Unknown metric cost ({unknown_cost}) should exceed perfect-metric "
        f"cost ({perfect_cost})."
    )


def test_partial_metrics_still_selects_path():
    """A mix of known and unknown metrics must not prevent path selection."""
    opt = _opt()
    # Give only utilization_pct; leave others None.
    for u, v in CAMPUS_LINKS:
        opt.update_link_metrics(u, v, LinkMetrics(utilization_pct=5.0))
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found


def test_fully_unknown_metrics_selects_path():
    """With no metrics at all (all None), the optimizer must still find a path."""
    opt = _opt()
    # No metrics stored — all links are fully unknown.
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found


def test_link_cost_all_known_zero():
    """All-zero known metrics should give exactly zero edge cost."""
    opt = _opt(weights=CostWeights(
        utilization=1.0, delay=1.0, packet_loss=1.0, congestion_risk=1.0,
        unknown_penalty=0.5,
    ))
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=0.0, delay_ms=0.0, packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    assert opt.link_cost(DPID_D1, DPID_D2) == pytest.approx(0.0)


def test_link_cost_down_link_is_infinite():
    opt = _opt()
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(is_up=False))
    assert opt.link_cost(DPID_D1, DPID_D2) == float("inf")


# ---------------------------------------------------------------------------
# Hysteresis — improvement threshold
# ---------------------------------------------------------------------------


def test_hysteresis_suppresses_marginal_improvement():
    """
    A candidate that is only slightly cheaper than the current path must be
    suppressed when min_improvement_pct is set above that margin.

    Strategy: start with the via-C1 path as current (by blocking direct),
    then restore direct with only a tiny cost advantage.  With a 90%
    improvement threshold the marginal saving is not enough to trigger a
    switch back.
    """
    opt = _opt(min_improvement_pct=90.0, hold_down_seconds=0.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Force via-C1 to be selected first by failing the direct link.
    r1 = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=_T0,
    )
    assert DPID_C1 in r1.path
    via_c1_path = r1.path

    # Restore D1-D2 with slightly lower cost than via-C1 — but far less
    # than the 90% improvement threshold requires.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=0.5, delay_ms=0.5, packet_loss_pct=0.0, congestion_risk=0.0,
    ))

    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T_AFTER_HOLDDOWN)
    # Improvement is real but below 90% — keep via-C1.
    assert r2.path == via_c1_path
    assert "threshold" in r2.reason.lower() or "improvement" in r2.reason.lower()


def test_hysteresis_allows_large_improvement():
    """A large improvement that exceeds the threshold must be accepted."""
    opt = _opt(min_improvement_pct=5.0, hold_down_seconds=0.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Establish direct path.
    opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)

    # Make direct path very expensive.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))

    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T_AFTER_HOLDDOWN)
    assert r2.found
    assert DPID_C1 in r2.path, (
        f"Expected via-C1 after large cost increase on D1-D2, "
        f"got: {opt.path_names(r2.path)}"
    )


# ---------------------------------------------------------------------------
# Hold-down period
# ---------------------------------------------------------------------------


def test_hold_down_suppresses_switch_within_period():
    """A route switch within the hold-down window must be suppressed."""
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=20.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Establish a path at T0.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    initial_path = r1.path

    # Degrade the direct link dramatically.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))

    # Evaluate 5 seconds later — well within the 20-second hold-down.
    t_inside = _T0 + timedelta(seconds=5)
    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_inside)
    assert r2.path == initial_path
    assert "hold-down" in r2.reason.lower() or "hold_down" in r2.reason.lower()


def test_hold_down_allows_switch_after_expiry():
    """After the hold-down period expires, an improvement must be accepted."""
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=10.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)

    # Degrade direct link.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))

    # Evaluate after hold-down has expired.
    t_after = _T0 + timedelta(seconds=15)
    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_after)
    assert r2.found
    assert DPID_C1 in r2.path


def test_hold_down_does_not_block_forced_failover():
    """
    When the current path becomes completely unavailable (failed link),
    the hold-down must NOT prevent selecting an alternate path.
    """
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Establish direct path at T0.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert r1.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]

    # 1 second later, fail the direct link.
    t_1s = _T0 + timedelta(seconds=1)
    r2 = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=t_1s,
    )
    # Must use via-C1 despite the hold-down.
    assert r2.found
    assert DPID_C1 in r2.path


def test_evaluation_time_explicit_vs_default():
    """
    Passing evaluation_time=None falls back to now() and must still find a path.
    This is a smoke test, not a timing assertion.
    """
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=None)
    assert result.found


# ---------------------------------------------------------------------------
# Reset hysteresis
# ---------------------------------------------------------------------------


def test_reset_hysteresis_allows_immediate_switch():
    """After reset_hysteresis, hold-down must not block a route change."""
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Establish direct path.
    opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)

    # Degrade direct link.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))

    # Reset to clear stale hold-down.
    opt.reset_hysteresis(DPID_A1, DPID_A4)

    t_1s = _T0 + timedelta(seconds=1)
    r = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_1s)
    assert r.found
    assert DPID_C1 in r.path


# ---------------------------------------------------------------------------
# Path cost and path_names
# ---------------------------------------------------------------------------


def test_path_cost_increases_with_utilization():
    """Higher utilization on a shared link must increase path cost."""
    opt_low = _opt()
    _set_all_links_known(opt_low, utilization_pct=1.0)
    r_low = opt_low.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)

    opt_high = _opt()
    _set_all_links_known(opt_high, utilization_pct=90.0)
    r_high = opt_high.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)

    assert r_high.total_cost > r_low.total_cost


def test_path_names_formats_correctly():
    opt = _opt()
    names = opt.path_names([DPID_A1, DPID_D1, DPID_D2, DPID_A4])
    assert names == "A1→D1→D2→A4"


def test_path_names_via_c1():
    opt = _opt()
    names = opt.path_names([DPID_A1, DPID_D1, DPID_C1, DPID_D2, DPID_A4])
    assert names == "A1→D1→C1→D2→A4"


def test_link_cost_nonexistent_edge_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="does not exist"):
        opt.link_cost(DPID_A1, DPID_A4)


# ---------------------------------------------------------------------------
# Same-node path (src == dst)
# ---------------------------------------------------------------------------


def test_same_src_dst_path_is_trivial():
    """Path from a node to itself must be the trivial single-node path."""
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A1, DPID_A1, evaluation_time=_T0)
    assert result.found
    assert result.path == [DPID_A1]
    assert result.total_cost == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Other switch pairs (non H1-H4)
# ---------------------------------------------------------------------------


def test_a2_a3_path_found():
    """H2 (A2) → H3 (A3): must find a path through D2–C1–D1 or similar."""
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A2, DPID_A3, evaluation_time=_T0)
    assert result.found
    assert result.path[0] == DPID_A2
    assert result.path[-1] == DPID_A3


def test_c1_to_a1_path_found():
    """Core switch C1 to access switch A1 must be reachable."""
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_C1, DPID_A1, evaluation_time=_T0)
    assert result.found
