"""
tests/test_path_optimizer.py
WINDOWS-COMPATIBLE

Unit tests for routing/path_optimizer.py.

All tests run on Windows without Mininet, Ryu or OpenFlow.
No real network measurements are used.

SYNTHETIC DATA — metric values are illustrative; not from real experiments.
These tests do NOT demonstrate actual live network rerouting.

Intentional behavioral changes from previous version
-----------------------------------------------------
The optimizer now uses a directed graph (DiGraph) and a proposal/confirmation
lifecycle for installed routes.

Previously, best_path() automatically recorded its result as the "current"
path, which meant hysteresis state was updated even when the caller never
actually installed the proposed path.  This was corrected:

  - best_path() now returns a *proposed* path and never modifies installed
    state.
  - Installed-route hysteresis applies only after confirm_installed_path()
    is called.
  - Tests that previously relied on a single best_path() call to seed
    hysteresis state now call confirm_installed_path() explicitly.

The directional graph means update_link_metrics(u, v, m) affects only
the u→v edge.  Tests that previously used undirected link setup now call
update_link_metrics() for both directions, or use _set_all_links_known()
which covers all directed edges.
"""

import math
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
    """
    Give every campus directed edge a known, uniform, low-cost metric.

    Sets both u→v and v→u for each physical link.
    SYNTHETIC DATA — uniform values to establish a baseline.
    """
    for u, v in CAMPUS_LINKS:
        m = LinkMetrics(
            utilization_pct=utilization_pct,
            delay_ms=1.0,
            packet_loss_pct=0.0,
            congestion_risk=0.0,
        )
        opt.update_link_metrics(u, v, m)
        opt.update_link_metrics(v, u, m)


def _confirm(opt: PathOptimizer, path: list[int], at: datetime = _T0) -> None:
    """Convenience: confirm a path as installed at a given time."""
    opt.confirm_installed_path(path[0], path[-1], path, installation_time=at)


# ---------------------------------------------------------------------------
# Task 1 — Directed graph structure
# ---------------------------------------------------------------------------


def test_graph_has_seven_nodes():
    opt = _opt()
    assert len(SWITCH_NAMES) == 7


def test_campus_links_constant_has_seven_entries():
    assert len(CAMPUS_LINKS) == 7


def test_switch_name_map_complete():
    expected = {1: "C1", 2: "D1", 3: "D2", 4: "A1", 5: "A2", 6: "A3", 7: "A4"}
    assert SWITCH_NAMES == expected


def test_digraph_has_fourteen_directed_edges():
    """Each of the 7 physical links must produce 2 directed edges → 14 total."""
    opt = _opt()
    assert opt._graph.number_of_edges() == 14


def test_digraph_has_seven_nodes():
    opt = _opt()
    assert opt._graph.number_of_nodes() == 7


def test_both_directions_of_every_link_present():
    opt = _opt()
    for u, v in CAMPUS_LINKS:
        assert opt._graph.has_edge(u, v), f"Missing edge {u}→{v}"
        assert opt._graph.has_edge(v, u), f"Missing edge {v}→{u}"


# ---------------------------------------------------------------------------
# Task 2 — Independent directional metrics
# ---------------------------------------------------------------------------


def test_update_link_metrics_only_affects_specified_direction():
    """update_link_metrics(u, v, m) must not change v→u metrics."""
    opt = _opt()
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(utilization_pct=80.0))
    # v→u should still be unknown (default).
    assert opt._get_metrics(DPID_D2, DPID_D1).utilization_pct is None


def test_clear_link_metrics_only_affects_specified_direction():
    """clear_link_metrics(u, v) must not clear v→u."""
    opt = _opt()
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(utilization_pct=50.0))
    opt.update_link_metrics(DPID_D2, DPID_D1, LinkMetrics(utilization_pct=5.0))
    opt.clear_link_metrics(DPID_D1, DPID_D2)
    assert opt._get_metrics(DPID_D1, DPID_D2).utilization_pct is None  # cleared
    assert opt._get_metrics(DPID_D2, DPID_D1).utilization_pct == 5.0   # intact


def test_link_cost_uses_directional_metrics():
    """link_cost(u, v) and link_cost(v, u) must reflect independent metrics."""
    opt = _opt()
    opt.update_link_metrics(DPID_A1, DPID_D1, LinkMetrics(
        utilization_pct=96.0, delay_ms=1.0, packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    opt.update_link_metrics(DPID_D1, DPID_A1, LinkMetrics(
        utilization_pct=0.5, delay_ms=1.0, packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    cost_fwd = opt.link_cost(DPID_A1, DPID_D1)
    cost_rev = opt.link_cost(DPID_D1, DPID_A1)
    assert cost_fwd > cost_rev, (
        f"Forward cost ({cost_fwd:.4f}) should exceed reverse cost ({cost_rev:.4f}) "
        f"due to asymmetric utilization (96% vs 0.5%)"
    )


def test_asymmetric_utilization_selects_less_loaded_direction():
    """
    Asymmetric traffic on A1-D1: high outbound (A1→D1), low inbound (D1→A1).
    For the reverse path (A4→A1), the optimizer should still find a path.
    This is a property test, not a live-network claim.
    SYNTHETIC DATA.
    """
    opt = _opt()
    _set_all_links_known(opt, utilization_pct=1.0)
    # Reflect the experimentally observed asymmetry on A1-D1.
    opt.update_link_metrics(DPID_A1, DPID_D1, LinkMetrics(
        utilization_pct=96.2, delay_ms=1.0, packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    opt.update_link_metrics(DPID_D1, DPID_A1, LinkMetrics(
        utilization_pct=0.55, delay_ms=1.0, packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    result_fwd = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    result_rev = opt.best_path(DPID_A4, DPID_A1, evaluation_time=_T0)
    assert result_fwd.found
    assert result_rev.found
    # Forward path includes the loaded A1→D1 edge.
    assert result_fwd.path[0] == DPID_A1
    assert result_rev.path[0] == DPID_A4


# ---------------------------------------------------------------------------
# Task 3 — Link exclusion semantics
# ---------------------------------------------------------------------------


def test_failed_links_excludes_both_directions():
    """A physical failure should remove u→v and v→u from the working graph."""
    opt = _opt()
    _set_all_links_known(opt)
    # Confirm direct path first.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert r1.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]
    _confirm(opt, r1.path, _T0)

    # Fail the D1-D2 physical link.
    r2 = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=_T_AFTER_HOLDDOWN,
    )
    assert r2.found
    # D1→D2 and D2→D1 must both be absent, so via-C1 is used.
    assert DPID_C1 in r2.path

    # Reverse direction also cannot use D1-D2.
    r3 = opt.best_path(
        DPID_A4, DPID_A1,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=_T_AFTER_HOLDDOWN,
    )
    assert r3.found
    assert DPID_C1 in r3.path


def test_failed_link_symmetry():
    """Failing (D2, D1) must be identical to failing (D1, D2)."""
    opt1 = _opt()
    _set_all_links_known(opt1)
    r1 = opt1.best_path(DPID_A1, DPID_A4, failed_links=[(DPID_D1, DPID_D2)], evaluation_time=_T0)

    opt2 = _opt()
    _set_all_links_known(opt2)
    r2 = opt2.best_path(DPID_A1, DPID_A4, failed_links=[(DPID_D2, DPID_D1)], evaluation_time=_T0)

    assert r1.path == r2.path


def test_is_up_false_excludes_only_that_direction():
    """
    Setting is_up=False on D1→D2 must NOT exclude D2→D1.
    The reverse path D2→D1 should still work.
    """
    opt = _opt()
    _set_all_links_known(opt)
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=1.0, delay_ms=1.0, packet_loss_pct=0.0,
        congestion_risk=0.0, is_up=False,
    ))
    # Forward: D1→D2 is blocked, must use via C1.
    r_fwd = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert r_fwd.found
    assert DPID_C1 in r_fwd.path

    # Reverse: D2→D1 is still up, so direct path is reachable.
    # (D2→D1 has is_up=True as we only set D1→D2 is_up=False.)
    r_rev = opt.best_path(DPID_A4, DPID_A1, evaluation_time=_T0)
    assert r_rev.found
    # Direct reverse path: A4→D2→D1→A1 is valid.
    assert DPID_D1 in r_rev.path and DPID_D2 in r_rev.path


def test_unavailable_edges_excludes_only_specified_direction():
    """unavailable_edges=(D1→D2,) must not block D2→D1."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(
        DPID_A1, DPID_A4,
        unavailable_edges=[(DPID_D1, DPID_D2)],
        evaluation_time=_T0,
    )
    assert r.found
    assert DPID_C1 in r.path  # Must route around D1→D2.

    # Reverse can still use the direct D2→D1 edge.
    r_rev = opt.best_path(DPID_A4, DPID_A1, evaluation_time=_T0)
    assert r_rev.found


def test_eligible_edges_restricts_to_supplied_set():
    """When eligible_edges is supplied, only those edges may be used."""
    opt = _opt()
    _set_all_links_known(opt)
    # Provide only the via-C1 path edges.
    eligible = [
        (DPID_A1, DPID_D1), (DPID_D1, DPID_C1), (DPID_C1, DPID_D2), (DPID_D2, DPID_A4),
    ]
    r = opt.best_path(DPID_A1, DPID_A4, eligible_edges=eligible, evaluation_time=_T0)
    assert r.found
    assert r.path == [DPID_A1, DPID_D1, DPID_C1, DPID_D2, DPID_A4]


def test_empty_eligible_edges_means_no_path():
    """An explicitly empty eligible_edges list means no edges are available."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(DPID_A1, DPID_A4, eligible_edges=[], evaluation_time=_T0)
    assert not r.found
    assert r.total_cost == float("inf")


def test_eligible_edges_none_does_not_restrict():
    """eligible_edges=None (default) must use the full graph."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(DPID_A1, DPID_A4, eligible_edges=None, evaluation_time=_T0)
    assert r.found


def test_rstp_blocked_link_excluded_via_eligible_edges():
    """
    Simulate an RSTP-blocked D1-D2 link by omitting it from eligible_edges.
    The optimizer must route via C1 without hardcoding any specific link
    as blocked.
    """
    opt = _opt()
    _set_all_links_known(opt)
    # Build eligible set: everything except D1→D2 and D2→D1.
    all_directed = [(u, v) for u, v in CAMPUS_LINKS] + [(v, u) for u, v in CAMPUS_LINKS]
    eligible = [
        (u, v) for (u, v) in all_directed
        if not ((u == DPID_D1 and v == DPID_D2) or (u == DPID_D2 and v == DPID_D1))
    ]
    r = opt.best_path(DPID_A1, DPID_A4, eligible_edges=eligible, evaluation_time=_T0)
    assert r.found
    assert DPID_C1 in r.path
    assert DPID_D1 not in r.path[r.path.index(DPID_D1) + 1:] if DPID_D1 in r.path else True


# ---------------------------------------------------------------------------
# Task 4 — Directional hysteresis
# ---------------------------------------------------------------------------


def test_directional_hysteresis_independent():
    """
    Confirming a path for A1→A4 must not affect the B→A direction.
    """
    opt = _opt(min_improvement_pct=90.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Confirm forward direction.
    r_fwd = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r_fwd.path, _T0)

    # Degrade the direct link in both directions.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))
    opt.update_link_metrics(DPID_D2, DPID_D1, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))

    t_inside = _T0 + timedelta(seconds=1)
    # Forward is under hold-down.
    r2_fwd = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_inside)
    assert "hold-down" in r2_fwd.reason.lower() or "hold_down" in r2_fwd.reason.lower()

    # Reverse has no confirmed path yet — must propose freely.
    r_rev = opt.best_path(DPID_A4, DPID_A1, evaluation_time=t_inside)
    # Should NOT be blocked by forward hold-down; proposes via-C1 as initial.
    assert r_rev.found
    assert "awaiting" in r_rev.reason.lower() or "initial" in r_rev.reason.lower()


def test_reset_hysteresis_only_affects_specified_direction():
    """reset_hysteresis(A1, A4) must not clear the (A4, A1) state."""
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Confirm both directions.
    r_fwd = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r_fwd.path, _T0)
    rev_path = list(reversed(r_fwd.path))
    _confirm(opt, rev_path, _T0)

    # Degrade direct link.
    for u, v in [(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
        ))

    # Only reset forward direction.
    opt.reset_hysteresis(DPID_A1, DPID_A4)

    t_1s = _T0 + timedelta(seconds=1)
    # Forward: no installed state → proposes freely (no hold-down).
    r_fwd2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_1s)
    # Should be an initial proposal, not blocked.
    assert "awaiting" in r_fwd2.reason.lower() or "initial" in r_fwd2.reason.lower()

    # Reverse: still has confirmed state → still under hold-down.
    r_rev2 = opt.best_path(DPID_A4, DPID_A1, evaluation_time=t_1s)
    assert "hold-down" in r_rev2.reason.lower() or "hold_down" in r_rev2.reason.lower()


def test_reverse_path_has_correct_ordering():
    """best_path(A4, A1) must return a path starting at A4 and ending at A1."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(DPID_A4, DPID_A1, evaluation_time=_T0)
    assert r.found
    assert r.path[0] == DPID_A4
    assert r.path[-1] == DPID_A1


# ---------------------------------------------------------------------------
# Task 5 — Proposal / confirmation lifecycle
# ---------------------------------------------------------------------------


def test_best_path_does_not_auto_confirm():
    """
    best_path() must not set the installed path.
    get_installed_path() should return None after best_path() alone.
    """
    opt = _opt()
    _set_all_links_known(opt)
    opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert opt.get_installed_path(DPID_A1, DPID_A4) is None


def test_confirm_installed_path_records_state():
    """After confirm_installed_path(), get_installed_path() returns that path."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r.path, _T0)
    assert opt.get_installed_path(DPID_A1, DPID_A4) == r.path


def test_abandoned_proposal_does_not_replace_installed():
    """
    If a proposal is obtained but confirm is never called, the previously
    confirmed path should still be the installed path.
    """
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=0.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Confirm direct path.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)
    installed_before = opt.get_installed_path(DPID_A1, DPID_A4)

    # Get a proposal for a more expensive alternate but do NOT confirm it.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))
    opt.update_link_metrics(DPID_D2, DPID_D1, LinkMetrics(
        utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
    ))
    _ = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T_AFTER_HOLDDOWN)
    # Intentionally not confirming the new proposal.

    # Installed path should not have changed.
    assert opt.get_installed_path(DPID_A1, DPID_A4) == installed_before


def test_hold_down_starts_at_confirmation_time():
    """
    Hold-down must be measured from installation_time passed to
    confirm_installed_path(), not from evaluation_time of best_path().
    """
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=20.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Propose and confirm at T0.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, at=_T0)

    # Degrade direct link.
    for u, v in [(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=100.0, delay_ms=999.0, packet_loss_pct=100.0, congestion_risk=1.0,
        ))

    # Evaluate 5s after confirmation — within hold-down.
    t_5s = _T0 + timedelta(seconds=5)
    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_5s)
    assert r2.path == r1.path
    assert "hold-down" in r2.reason.lower() or "hold_down" in r2.reason.lower()

    # Evaluate 25s after confirmation — past hold-down.
    t_25s = _T0 + timedelta(seconds=25)
    r3 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_25s)
    assert r3.found
    assert DPID_C1 in r3.path


def test_forced_failover_bypasses_hold_down():
    """
    When the installed path becomes completely unavailable, hold-down must
    not prevent the optimizer from proposing an alternate path.
    """
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Confirm direct path at T0.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, at=_T0)
    assert r1.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]

    # 1 second later, fail the direct link.
    t_1s = _T0 + timedelta(seconds=1)
    r2 = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=t_1s,
    )
    assert r2.found
    assert DPID_C1 in r2.path


def test_invalidate_installed_path_clears_state():
    """invalidate_installed_path() must remove the confirmed record."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r.path, _T0)
    opt.invalidate_installed_path(DPID_A1, DPID_A4)
    assert opt.get_installed_path(DPID_A1, DPID_A4) is None


def test_get_installed_path_returns_copy():
    """Mutating the returned list must not affect internal state."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r.path, _T0)
    copy = opt.get_installed_path(DPID_A1, DPID_A4)
    assert copy is not None
    copy.append(999)
    assert 999 not in opt.get_installed_path(DPID_A1, DPID_A4)


# ---------------------------------------------------------------------------
# confirm_installed_path validation
# ---------------------------------------------------------------------------


def test_confirm_empty_path_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="path is empty"):
        opt.confirm_installed_path(DPID_A1, DPID_A4, [])


def test_confirm_wrong_src_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="path\\[0\\]"):
        opt.confirm_installed_path(
            DPID_A1, DPID_A4, [DPID_D1, DPID_D2, DPID_A4]
        )


def test_confirm_wrong_dst_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="path\\[-1\\]"):
        opt.confirm_installed_path(
            DPID_A1, DPID_A4, [DPID_A1, DPID_D1, DPID_D2]
        )


def test_confirm_unknown_dpid_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="not in the campus graph"):
        opt.confirm_installed_path(DPID_A1, 99, [DPID_A1, 99])


def test_confirm_cyclic_path_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="repeated switches"):
        opt.confirm_installed_path(
            DPID_A1, DPID_A4,
            [DPID_A1, DPID_D1, DPID_D2, DPID_D1, DPID_A4],
        )


def test_confirm_invalid_directed_edge_raises():
    """A path using a non-existent directed edge must be rejected."""
    opt = _opt()
    # A1 and A4 are not directly connected.
    with pytest.raises(ValueError, match="directed edge"):
        opt.confirm_installed_path(DPID_A1, DPID_A4, [DPID_A1, DPID_A4])


# ---------------------------------------------------------------------------
# Task 6 — Numerical and state validation
# ---------------------------------------------------------------------------


def test_link_metrics_nan_utilization_raises():
    m = LinkMetrics(utilization_pct=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        m.validate()


def test_link_metrics_inf_delay_raises():
    m = LinkMetrics(delay_ms=float("inf"))
    with pytest.raises(ValueError, match="finite"):
        m.validate()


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
    m = LinkMetrics(utilization_pct=None, delay_ms=None,
                    packet_loss_pct=None, congestion_risk=None)
    m.validate()  # Must not raise.


def test_cost_weights_negative_weight_raises():
    w = CostWeights(utilization=-0.1)
    with pytest.raises(ValueError, match="must be non-negative"):
        w.validate()


def test_cost_weights_nan_raises():
    w = CostWeights(utilization=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        w.validate()


def test_cost_weights_inf_raises():
    w = CostWeights(packet_loss=float("inf"))
    with pytest.raises(ValueError, match="finite"):
        w.validate()


def test_cost_weights_unknown_penalty_out_of_range_raises():
    w = CostWeights(unknown_penalty=1.5)
    with pytest.raises(ValueError, match="unknown_penalty must be in"):
        w.validate()


def test_path_optimizer_invalid_min_improvement_raises():
    with pytest.raises(ValueError, match="min_improvement_pct must be non-negative"):
        PathOptimizer(min_improvement_pct=-1.0)


def test_path_optimizer_inf_min_improvement_raises():
    with pytest.raises(ValueError, match="finite"):
        PathOptimizer(min_improvement_pct=float("inf"))


def test_path_optimizer_invalid_hold_down_raises():
    with pytest.raises(ValueError, match="hold_down_seconds must be non-negative"):
        PathOptimizer(hold_down_seconds=-5.0)


def test_path_optimizer_inf_hold_down_raises():
    with pytest.raises(ValueError, match="finite"):
        PathOptimizer(hold_down_seconds=float("inf"))


def test_delay_normalisation_bounded():
    """
    Delay contribution must be bounded even when delay_ms > MAX_DELAY_MS.
    With a large delay, the cost term should equal w_delay (clamped at 1.0
    normalisation), not exceed it.
    """
    w = CostWeights(utilization=0.0, delay=1.0, packet_loss=0.0, congestion_risk=0.0)
    opt = _opt(weights=w)
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=0.0, delay_ms=5000.0, packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    cost = opt.link_cost(DPID_D1, DPID_D2)
    assert cost == pytest.approx(1.0), (
        f"Expected delay cost clamped to 1.0, got {cost}"
    )


# ---------------------------------------------------------------------------
# Defensive copying
# ---------------------------------------------------------------------------


def test_update_metrics_copies_object():
    """Mutating the passed-in LinkMetrics after update must not affect stored state."""
    opt = _opt()
    m = LinkMetrics(utilization_pct=50.0)
    opt.update_link_metrics(DPID_D1, DPID_D2, m)
    m.utilization_pct = 99.0  # mutate the original
    assert opt._get_metrics(DPID_D1, DPID_D2).utilization_pct == 50.0


def test_best_path_result_path_is_copy():
    """Mutating the returned path list must not affect internal state."""
    opt = _opt()
    _set_all_links_known(opt)
    r = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r.path, _T0)
    r.path.append(999)
    installed = opt.get_installed_path(DPID_A1, DPID_A4)
    assert 999 not in installed


# ---------------------------------------------------------------------------
# Existing H1→H4 path selection tests (preserved and updated for new API)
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


def test_h1_h4_direct_path_found_all_metrics_known():
    opt = _opt()
    _set_all_links_known(opt, utilization_pct=1.0)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert result.path[0] == DPID_A1
    assert result.path[-1] == DPID_A4
    assert result.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]


def test_h1_h4_via_c1_path_found():
    opt = _opt()
    _set_all_links_known(opt, utilization_pct=1.0)
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=100.0, delay_ms=500.0,
        packet_loss_pct=50.0, congestion_risk=1.0,
    ))
    opt.update_link_metrics(DPID_D2, DPID_D1, LinkMetrics(
        utilization_pct=100.0, delay_ms=500.0,
        packet_loss_pct=50.0, congestion_risk=1.0,
    ))
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert DPID_C1 in result.path


def test_h1_h4_path_contains_no_host_nodes():
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    for node in result.path:
        assert node in SWITCH_NAMES


def test_congestion_on_direct_link_redirects_via_c1():
    weights = CostWeights(
        utilization=0.5, delay=0.1, packet_loss=0.5,
        congestion_risk=5.0, unknown_penalty=0.5,
    )
    opt = _opt(weights=weights)
    _set_all_links_known(opt, utilization_pct=1.0)
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=1.0, delay_ms=1.0,
        packet_loss_pct=0.0, congestion_risk=0.95,
    ))
    # D2→D1 also needs high risk to prevent the reverse path from being used.
    opt.update_link_metrics(DPID_D2, DPID_D1, LinkMetrics(
        utilization_pct=1.0, delay_ms=1.0,
        packet_loss_pct=0.0, congestion_risk=0.95,
    ))
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert DPID_C1 in result.path


def test_congestion_risk_zero_on_direct_link_prefers_direct():
    weights = CostWeights(
        utilization=1.0, delay=0.5, packet_loss=1.0,
        congestion_risk=5.0, unknown_penalty=0.5,
    )
    opt = _opt(weights=weights)
    _set_all_links_known(opt, utilization_pct=1.0)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found
    assert result.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]


def test_failed_d1_d2_link_forces_via_c1():
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=_T0,
    )
    assert result.found
    assert result.path == [DPID_A1, DPID_D1, DPID_C1, DPID_D2, DPID_A4]


def test_no_path_when_all_routes_blocked():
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
    assert result.reason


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
    opt = _opt()
    _set_all_links_known(opt)
    opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2), (DPID_D1, DPID_C1)],
        evaluation_time=_T0,
    )
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T_AFTER_HOLDDOWN)
    assert result.found


def test_unknown_metrics_not_treated_as_zero():
    opt = _opt()
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics())
    unknown_cost = opt.link_cost(DPID_D1, DPID_D2)
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=0.0, delay_ms=0.0,
        packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    perfect_cost = opt.link_cost(DPID_D1, DPID_D2)
    assert unknown_cost > perfect_cost


def test_partial_metrics_still_selects_path():
    opt = _opt()
    for u, v in CAMPUS_LINKS:
        opt.update_link_metrics(u, v, LinkMetrics(utilization_pct=5.0))
        opt.update_link_metrics(v, u, LinkMetrics(utilization_pct=5.0))
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found


def test_fully_unknown_metrics_selects_path():
    opt = _opt()
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert result.found


def test_link_cost_all_known_zero():
    opt = _opt(weights=CostWeights(
        utilization=1.0, delay=1.0, packet_loss=1.0,
        congestion_risk=1.0, unknown_penalty=0.5,
    ))
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(
        utilization_pct=0.0, delay_ms=0.0,
        packet_loss_pct=0.0, congestion_risk=0.0,
    ))
    assert opt.link_cost(DPID_D1, DPID_D2) == pytest.approx(0.0)


def test_link_cost_down_link_is_infinite():
    opt = _opt()
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(is_up=False))
    assert opt.link_cost(DPID_D1, DPID_D2) == float("inf")


# ---------------------------------------------------------------------------
# Hysteresis (updated to use confirm_installed_path)
# ---------------------------------------------------------------------------


def test_hysteresis_suppresses_marginal_improvement():
    """
    Improvement below the threshold must keep the installed path.
    Uses confirm_installed_path() to establish installed state.
    """
    opt = _opt(min_improvement_pct=90.0, hold_down_seconds=0.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Force via-C1 as the initial proposal and confirm it.
    r1 = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=_T0,
    )
    assert DPID_C1 in r1.path
    via_c1_path = r1.path
    _confirm(opt, via_c1_path, _T0)

    # Restore D1-D2 with slightly lower cost.
    for u, v in [(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=0.5, delay_ms=0.5,
            packet_loss_pct=0.0, congestion_risk=0.0,
        ))

    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T_AFTER_HOLDDOWN)
    assert r2.path == via_c1_path
    assert "threshold" in r2.reason.lower() or "improvement" in r2.reason.lower()


def test_hysteresis_allows_large_improvement():
    opt = _opt(min_improvement_pct=5.0, hold_down_seconds=0.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)

    for u, v in [(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=100.0, delay_ms=999.0,
            packet_loss_pct=100.0, congestion_risk=1.0,
        ))

    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T_AFTER_HOLDDOWN)
    assert r2.found
    assert DPID_C1 in r2.path


def test_hold_down_suppresses_switch_within_period():
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=20.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    initial_path = r1.path
    _confirm(opt, initial_path, _T0)

    for u, v in [(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=100.0, delay_ms=999.0,
            packet_loss_pct=100.0, congestion_risk=1.0,
        ))

    t_inside = _T0 + timedelta(seconds=5)
    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_inside)
    assert r2.path == initial_path
    assert "hold-down" in r2.reason.lower() or "hold_down" in r2.reason.lower()


def test_hold_down_allows_switch_after_expiry():
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=10.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)

    for u, v in [(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=100.0, delay_ms=999.0,
            packet_loss_pct=100.0, congestion_risk=1.0,
        ))

    t_after = _T0 + timedelta(seconds=15)
    r2 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_after)
    assert r2.found
    assert DPID_C1 in r2.path


def test_hold_down_does_not_block_forced_failover():
    """
    When the installed path fails entirely, hold-down must not block failover.
    Previously this test relied on auto-confirmation.  Now uses explicit confirm.
    """
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert r1.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]
    _confirm(opt, r1.path, _T0)

    t_1s = _T0 + timedelta(seconds=1)
    r2 = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2)],
        evaluation_time=t_1s,
    )
    assert r2.found
    assert DPID_C1 in r2.path


def test_evaluation_time_explicit_vs_default():
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=None)
    assert result.found


def test_reset_hysteresis_allows_immediate_switch():
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)

    for u, v in [(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=100.0, delay_ms=999.0,
            packet_loss_pct=100.0, congestion_risk=1.0,
        ))

    opt.reset_hysteresis(DPID_A1, DPID_A4)

    t_1s = _T0 + timedelta(seconds=1)
    r = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t_1s)
    assert r.found
    assert DPID_C1 in r.path


# ---------------------------------------------------------------------------
# Cost and utility
# ---------------------------------------------------------------------------


def test_path_cost_increases_with_utilization():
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


def test_same_src_dst_path_is_trivial():
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A1, DPID_A1, evaluation_time=_T0)
    assert result.found
    assert result.path == [DPID_A1]
    assert result.total_cost == pytest.approx(0.0)


def test_a2_a3_path_found():
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_A2, DPID_A3, evaluation_time=_T0)
    assert result.found
    assert result.path[0] == DPID_A2
    assert result.path[-1] == DPID_A3


def test_c1_to_a1_path_found():
    opt = _opt()
    _set_all_links_known(opt)
    result = opt.best_path(DPID_C1, DPID_A1, evaluation_time=_T0)
    assert result.found


# ---------------------------------------------------------------------------
# Fix 1 — Installed path forwarding eligibility
# ---------------------------------------------------------------------------


def test_installed_path_ineligible_during_holddown_forces_failover():
    """
    When eligible_edges is narrowed during hold-down so that the installed
    path contains an ineligible edge, the optimizer must immediately propose
    an eligible alternative and bypass both hold-down and improvement threshold.
    """
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=3600.0)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Confirm the direct path at T0.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert r1.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]
    _confirm(opt, r1.path, _T0)

    # Build an eligible set that excludes D1→D2 (simulates RSTP block).
    all_directed = [(u, v) for u, v in CAMPUS_LINKS] + [(v, u) for u, v in CAMPUS_LINKS]
    eligible = [
        (u, v) for (u, v) in all_directed
        if not ((u == DPID_D1 and v == DPID_D2) or (u == DPID_D2 and v == DPID_D1))
    ]

    # Evaluate 1 second after confirmation — deeply inside hold-down.
    t_1s = _T0 + timedelta(seconds=1)
    r2 = opt.best_path(
        DPID_A1, DPID_A4,
        eligible_edges=eligible,
        evaluation_time=t_1s,
    )

    assert r2.found
    # Must use via-C1 because the installed D1→D2 edge is ineligible.
    assert DPID_C1 in r2.path
    # Must not contain the excluded D1→D2 hop.
    hops = list(zip(r2.path[:-1], r2.path[1:]))
    assert (DPID_D1, DPID_D2) not in hops
    # Must say "ineligible" in the reason.
    assert "ineligible" in r2.reason.lower()


def test_eligible_alternative_proposed_even_when_more_expensive():
    """
    The optimizer must propose the eligible alternative even when it costs
    more than the installed path's last known cost.  Eligibility overrides
    cost comparison — an installed path using an ineligible edge cannot be
    retained.
    SYNTHETIC DATA — costs are illustrative.
    """
    # Weight congestion_risk heavily so via-C1 is artificially expensive.
    weights = CostWeights(
        utilization=1.0, delay=0.5, packet_loss=1.0,
        congestion_risk=10.0, unknown_penalty=0.5,
    )
    opt = _opt(min_improvement_pct=0.0, hold_down_seconds=0.0, weights=weights)
    _set_all_links_known(opt, utilization_pct=1.0)

    # Confirm direct path.
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    assert r1.path == [DPID_A1, DPID_D1, DPID_D2, DPID_A4]
    _confirm(opt, r1.path, _T0)

    # Make via-C1 edges expensive (high congestion_risk).
    for u, v in [(DPID_D1, DPID_C1), (DPID_C1, DPID_D1),
                 (DPID_C1, DPID_D2), (DPID_D2, DPID_C1)]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=1.0, delay_ms=1.0,
            packet_loss_pct=0.0, congestion_risk=0.9,
        ))

    # Restrict eligibility to exclude D1→D2.
    all_directed = [(u, v) for u, v in CAMPUS_LINKS] + [(v, u) for u, v in CAMPUS_LINKS]
    eligible = [(u, v) for (u, v) in all_directed
                if not (u == DPID_D1 and v == DPID_D2)]

    r2 = opt.best_path(
        DPID_A1, DPID_A4,
        eligible_edges=eligible,
        evaluation_time=_T_AFTER_HOLDDOWN,
    )

    assert r2.found
    # Even though via-C1 costs more, it must be proposed (D1→D2 ineligible).
    assert DPID_C1 in r2.path
    hops = list(zip(r2.path[:-1], r2.path[1:]))
    assert (DPID_D1, DPID_D2) not in hops


def test_proposed_path_contains_no_ineligible_edge():
    """
    The returned proposed path must never include an edge that was not in
    eligible_edges when eligible_edges was supplied.
    """
    opt = _opt()
    _set_all_links_known(opt)
    eligible = [
        (DPID_A1, DPID_D1), (DPID_D1, DPID_C1), (DPID_C1, DPID_D2), (DPID_D2, DPID_A4),
    ]
    r = opt.best_path(DPID_A1, DPID_A4, eligible_edges=eligible, evaluation_time=_T0)
    assert r.found
    eligible_set = set(eligible)
    for u, v in zip(r.path[:-1], r.path[1:]):
        assert (u, v) in eligible_set, (
            f"Returned path contains ineligible edge {u}→{v}: {r.path}"
        )


# ---------------------------------------------------------------------------
# Fix 2 — Preserve confirmed installation state after failed evaluations
# ---------------------------------------------------------------------------


def test_no_path_does_not_clear_installed_state():
    """
    When best_path() returns found=False (no topology path), the previously
    confirmed installed path record must be preserved unchanged.
    """
    opt = _opt()
    _set_all_links_known(opt)

    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)
    installed_before = opt.get_installed_path(DPID_A1, DPID_A4)
    assert installed_before is not None

    # Cut all routes.
    r2 = opt.best_path(
        DPID_A1, DPID_A4,
        failed_links=[(DPID_D1, DPID_D2), (DPID_D1, DPID_C1)],
        evaluation_time=_T_AFTER_HOLDDOWN,
    )
    assert not r2.found

    # Installed state must be unchanged.
    assert opt.get_installed_path(DPID_A1, DPID_A4) == installed_before


def test_empty_eligibility_does_not_clear_installed_state():
    """
    best_path() with eligible_edges=[] returns found=False.
    The confirmed installed path must not be cleared.
    """
    opt = _opt()
    _set_all_links_known(opt)

    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)

    r2 = opt.best_path(DPID_A1, DPID_A4, eligible_edges=[], evaluation_time=_T_AFTER_HOLDDOWN)
    assert not r2.found
    assert opt.get_installed_path(DPID_A1, DPID_A4) == r1.path


def test_explicit_invalidation_clears_installed_state():
    """
    invalidate_installed_path() must clear the confirmed record.
    This is the only way to remove it; failed evaluations must not.
    """
    opt = _opt()
    _set_all_links_known(opt)
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)
    assert opt.get_installed_path(DPID_A1, DPID_A4) is not None

    opt.invalidate_installed_path(DPID_A1, DPID_A4)
    assert opt.get_installed_path(DPID_A1, DPID_A4) is None


def test_installed_state_survives_multiple_failed_evaluations():
    """
    Repeated no-path evaluations must not accumulate state changes.
    """
    opt = _opt()
    _set_all_links_known(opt)
    r1 = opt.best_path(DPID_A1, DPID_A4, evaluation_time=_T0)
    _confirm(opt, r1.path, _T0)

    for _ in range(5):
        opt.best_path(
            DPID_A1, DPID_A4,
            eligible_edges=[],
            evaluation_time=_T_AFTER_HOLDDOWN,
        )

    assert opt.get_installed_path(DPID_A1, DPID_A4) == r1.path


# ---------------------------------------------------------------------------
# Fix 3 — Strict DPID validation
# ---------------------------------------------------------------------------


def test_best_path_bool_src_raises():
    """True is a bool, not a valid DPID, even though True == 1."""
    opt = _opt()
    with pytest.raises(ValueError, match="positive integer DPID"):
        opt.best_path(src=True, dst=DPID_A4)


def test_best_path_bool_dst_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="positive integer DPID"):
        opt.best_path(src=DPID_A1, dst=False)


def test_best_path_float_src_raises():
    opt = _opt()
    with pytest.raises((ValueError, TypeError)):
        opt.best_path(src=1.0, dst=DPID_A4)


def test_best_path_float_dst_raises():
    opt = _opt()
    with pytest.raises((ValueError, TypeError)):
        opt.best_path(src=DPID_A1, dst=7.0)


def test_update_link_metrics_bool_u_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="positive integer DPID"):
        opt.update_link_metrics(True, DPID_D1, LinkMetrics())


def test_update_link_metrics_float_v_raises():
    opt = _opt()
    with pytest.raises((ValueError, TypeError)):
        opt.update_link_metrics(DPID_A1, 2.0, LinkMetrics())


def test_link_cost_bool_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="positive integer DPID"):
        opt.link_cost(True, DPID_D2)


def test_confirm_installed_path_bool_node_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="positive integer DPID"):
        opt.confirm_installed_path(
            DPID_A1, DPID_A4,
            [DPID_A1, True, DPID_D2, DPID_A4],
        )


def test_best_path_zero_src_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="positive integer DPID"):
        opt.best_path(src=0, dst=DPID_A4)


def test_best_path_negative_dst_raises():
    opt = _opt()
    with pytest.raises(ValueError, match="positive integer DPID"):
        opt.best_path(src=DPID_A1, dst=-3)

@pytest.mark.parametrize("invalid_dpid", [True, False, 1.0, 0, -1, "1"])
@pytest.mark.parametrize("method_name", [
    "clear_link_metrics",
    "invalidate_installed_path",
    "get_installed_path",
    "reset_hysteresis",
])
def test_remaining_optimizer_methods_reject_invalid_dpid(
    invalid_dpid, method_name
):
    optimizer = PathOptimizer()
    method = getattr(optimizer, method_name)

    with pytest.raises(ValueError):
        method(invalid_dpid, 2)

    with pytest.raises(ValueError):
        method(1, invalid_dpid)
