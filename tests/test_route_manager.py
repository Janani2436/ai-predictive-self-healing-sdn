"""
tests/test_route_manager.py
WINDOWS-COMPATIBLE

Unit tests for routing/route_manager.py.

No Ryu, Mininet or OpenFlow is required.  Port maps and host-attachment
tables are constructed synthetically in each test.

SYNTHETIC DATA — port numbers are illustrative; not from real experiments.
"""

import pytest

from routing.path_optimizer import (
    DPID_A1,
    DPID_A2,
    DPID_A3,
    DPID_A4,
    DPID_C1,
    DPID_D1,
    DPID_D2,
)
from routing.route_manager import (
    ForwardingInstruction,
    ForwardingPlan,
    RouteManager,
)

# ---------------------------------------------------------------------------
# Synthetic port maps
# ---------------------------------------------------------------------------
# SYNTHETIC DATA — port assignments are illustrative.
#
# Campus link port conventions used throughout this test suite:
#
#   A1: port 1 = H1,  port 2 = D1
#   A4: port 1 = D2,  port 2 = H4
#   A2: port 1 = H2,  port 2 = D2
#   A3: port 1 = H3,  port 2 = D1
#
#   D1: port 1 = A1,  port 2 = A3,  port 3 = D2,  port 4 = C1
#   D2: port 1 = A2,  port 2 = A4,  port 3 = D1,  port 4 = C1
#
#   C1: port 1 = D1,  port 2 = D2


# Full port map for all campus inter-switch links (both directions).
FULL_PORT_MAP: dict[tuple[int, int], int] = {
    # A1 ↔ D1
    (DPID_A1, DPID_D1): 2,
    (DPID_D1, DPID_A1): 1,
    # A2 ↔ D2
    (DPID_A2, DPID_D2): 2,
    (DPID_D2, DPID_A2): 1,
    # A3 ↔ D1
    (DPID_A3, DPID_D1): 2,
    (DPID_D1, DPID_A3): 2,
    # A4 ↔ D2
    (DPID_A4, DPID_D2): 1,
    (DPID_D2, DPID_A4): 2,
    # D1 ↔ C1
    (DPID_D1, DPID_C1): 4,
    (DPID_C1, DPID_D1): 1,
    # C1 ↔ D2
    (DPID_C1, DPID_D2): 2,
    (DPID_D2, DPID_C1): 4,
    # D1 ↔ D2  (direct link)
    (DPID_D1, DPID_D2): 3,
    (DPID_D2, DPID_D1): 3,
}

HOST_PORTS: dict[str, tuple[int, int]] = {
    "h1": (DPID_A1, 1),
    "h2": (DPID_A2, 1),
    "h3": (DPID_A3, 1),
    "h4": (DPID_A4, 2),
}


def _rm(
    port_map: dict | None = None,
    host_ports: dict | None = None,
) -> RouteManager:
    """Return a RouteManager with the full or supplied maps."""
    return RouteManager(
        port_map=port_map if port_map is not None else FULL_PORT_MAP,
        host_ports=host_ports if host_ports is not None else HOST_PORTS,
    )


# ---------------------------------------------------------------------------
# RouteManager construction validation
# ---------------------------------------------------------------------------


def test_construction_with_valid_maps_succeeds():
    rm = _rm()
    assert rm is not None


def test_construction_non_tuple_key_raises():
    with pytest.raises(ValueError, match="must be a 2-tuple"):
        RouteManager(port_map={"bad_key": 1})


def test_construction_non_integer_dpid_raises():
    with pytest.raises(ValueError, match="DPIDs must be integers"):
        RouteManager(port_map={("a", 2): 1})


def test_construction_self_loop_key_raises():
    with pytest.raises(ValueError, match="self-loops are not valid"):
        RouteManager(port_map={(DPID_A1, DPID_A1): 1})


def test_construction_zero_port_raises():
    with pytest.raises(ValueError, match="port number must be a positive integer"):
        RouteManager(port_map={(DPID_A1, DPID_D1): 0})


def test_construction_negative_port_raises():
    with pytest.raises(ValueError, match="port number must be a positive integer"):
        RouteManager(port_map={(DPID_A1, DPID_D1): -3})


def test_construction_host_port_non_integer_dpid_raises():
    with pytest.raises(ValueError, match="switch_dpid must be an integer"):
        RouteManager(
            port_map=FULL_PORT_MAP,
            host_ports={"h1": ("notanint", 1)},
        )


def test_construction_host_port_zero_port_raises():
    with pytest.raises(ValueError, match="port must be a positive integer"):
        RouteManager(
            port_map=FULL_PORT_MAP,
            host_ports={"h1": (DPID_A1, 0)},
        )


# ---------------------------------------------------------------------------
# build_instructions — H1→H4 direct path (A1-D1-D2-A4)
# ---------------------------------------------------------------------------

DIRECT_PATH = [DPID_A1, DPID_D1, DPID_D2, DPID_A4]
VIA_C1_PATH = [DPID_A1, DPID_D1, DPID_C1, DPID_D2, DPID_A4]


def test_direct_h1_h4_instruction_count():
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert len(plan.instructions) == 4


def test_direct_h1_h4_switch_sequence():
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.path_dpids == tuple(DIRECT_PATH)


def test_direct_h1_h4_direction_label():
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.direction == "forward"


def test_direct_h1_h4_ingress_switch():
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    first = plan.instructions[0]
    assert first.switch_dpid == DPID_A1
    assert first.is_ingress is True
    assert first.is_egress is False
    assert first.switch_index == 0


def test_direct_h1_h4_egress_switch():
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    last = plan.instructions[-1]
    assert last.switch_dpid == DPID_A4
    assert last.is_ingress is False
    assert last.is_egress is True


def test_direct_h1_h4_no_intermediate_switch_is_ingress_or_egress():
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    for instr in plan.instructions[1:-1]:
        assert not instr.is_ingress
        assert not instr.is_egress


def test_direct_h1_h4_ingress_port_from_host():
    """in_port at A1 must be H1's attachment port (1)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[0].in_port == 1   # H1 → A1 port 1


def test_direct_h1_h4_a1_egress_port_to_d1():
    """out_port at A1 must be A1's port toward D1 (2)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[0].out_port == 2  # A1 → D1 port 2


def test_direct_h1_h4_d1_in_port_from_a1():
    """in_port at D1 must be D1's port facing A1 (1)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[1].in_port == 1   # D1 ← A1 port 1


def test_direct_h1_h4_d1_out_port_to_d2():
    """out_port at D1 must be D1's port toward D2 (3)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[1].out_port == 3  # D1 → D2 port 3


def test_direct_h1_h4_d2_in_port_from_d1():
    """in_port at D2 must be D2's port facing D1 (3)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[2].in_port == 3   # D2 ← D1 port 3


def test_direct_h1_h4_d2_out_port_to_a4():
    """out_port at D2 must be D2's port toward A4 (2)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[2].out_port == 2  # D2 → A4 port 2


def test_direct_h1_h4_egress_port_to_host():
    """out_port at A4 must be H4's attachment port (2)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[3].out_port == 2  # A4 → H4 port 2


def test_direct_h1_h4_a4_in_port_from_d2():
    """in_port at A4 must be A4's port facing D2 (1)."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[3].in_port == 1   # A4 ← D2 port 1


# ---------------------------------------------------------------------------
# build_instructions — H1→H4 via-C1 path (A1-D1-C1-D2-A4)
# ---------------------------------------------------------------------------


def test_via_c1_instruction_count():
    rm = _rm()
    plan = rm.build_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    assert len(plan.instructions) == 5


def test_via_c1_d1_out_port_to_c1():
    """out_port at D1 must be D1's port toward C1 (4)."""
    rm = _rm()
    plan = rm.build_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    d1_instr = plan.instructions[1]
    assert d1_instr.switch_dpid == DPID_D1
    assert d1_instr.out_port == 4   # D1 → C1 port 4


def test_via_c1_c1_in_port_from_d1():
    """in_port at C1 must be C1's port facing D1 (1)."""
    rm = _rm()
    plan = rm.build_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    c1_instr = plan.instructions[2]
    assert c1_instr.switch_dpid == DPID_C1
    assert c1_instr.in_port == 1    # C1 ← D1 port 1


def test_via_c1_c1_out_port_to_d2():
    """out_port at C1 must be C1's port toward D2 (2)."""
    rm = _rm()
    plan = rm.build_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    c1_instr = plan.instructions[2]
    assert c1_instr.out_port == 2   # C1 → D2 port 2


def test_via_c1_d2_in_port_from_c1():
    """in_port at D2 must be D2's port facing C1 (4)."""
    rm = _rm()
    plan = rm.build_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    d2_instr = plan.instructions[3]
    assert d2_instr.switch_dpid == DPID_D2
    assert d2_instr.in_port == 4    # D2 ← C1 port 4


def test_via_c1_path_dpids_preserved():
    rm = _rm()
    plan = rm.build_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    assert plan.path_dpids == tuple(VIA_C1_PATH)


# ---------------------------------------------------------------------------
# Reverse direction
# ---------------------------------------------------------------------------


def test_reverse_direction_label():
    rm = _rm()
    plan = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.direction == "reverse"


def test_reverse_path_dpids_are_inverted():
    rm = _rm()
    fwd = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    rev = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert rev.path_dpids == tuple(reversed(fwd.path_dpids))


def test_reverse_instruction_count_matches_forward():
    rm = _rm()
    fwd = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    rev = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert len(rev.instructions) == len(fwd.instructions)


def test_reverse_first_switch_is_a4():
    """Reversed path starts at A4 (original destination)."""
    rm = _rm()
    plan = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[0].switch_dpid == DPID_A4
    assert plan.instructions[0].is_ingress is True


def test_reverse_last_switch_is_a1():
    """Reversed path ends at A1 (original source)."""
    rm = _rm()
    plan = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[-1].switch_dpid == DPID_A1
    assert plan.instructions[-1].is_egress is True


def test_reverse_ingress_port_at_a4_from_h4():
    """in_port at A4 (reversed ingress) must be H4's attachment port (2)."""
    rm = _rm()
    plan = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[0].in_port == 2   # H4 → A4 port 2


def test_reverse_egress_port_at_a1_to_h1():
    """out_port at A1 (reversed egress) must be H1's attachment port (1)."""
    rm = _rm()
    plan = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[-1].out_port == 1  # A1 → H1 port 1


def test_reverse_src_dst_hosts_swapped():
    rm = _rm()
    plan = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    # In the reversed plan, h4 is now the source and h1 the destination.
    assert plan.src_host == "h4"
    assert plan.dst_host == "h1"


def test_reverse_via_c1_instruction_count():
    rm = _rm()
    plan = rm.build_reverse_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    assert len(plan.instructions) == 5


def test_reverse_via_c1_c1_in_port_from_d2():
    """In the reversed path, C1's in_port comes from D2 side (port 2)."""
    rm = _rm()
    plan = rm.build_reverse_instructions(VIA_C1_PATH, src_host="h1", dst_host="h4")
    # Reversed: A4-D2-C1-D1-A1; C1 is index 2.
    c1_instr = plan.instructions[2]
    assert c1_instr.switch_dpid == DPID_C1
    assert c1_instr.in_port == 2    # C1 ← D2 port 2


# ---------------------------------------------------------------------------
# Missing port map entries
# ---------------------------------------------------------------------------


def test_missing_port_map_entry_raises_key_error():
    """Omitting A1→D1 from the port map must cause a KeyError."""
    incomplete = dict(FULL_PORT_MAP)
    del incomplete[(DPID_A1, DPID_D1)]
    rm = RouteManager(port_map=incomplete, host_ports=HOST_PORTS)
    with pytest.raises(KeyError, match=r"dpid=4.*dpid=2|Port-map entry missing"):
        rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")


def test_missing_mid_path_port_raises():
    """Omitting D1→D2 from the map must fail even when other links are present."""
    incomplete = dict(FULL_PORT_MAP)
    del incomplete[(DPID_D1, DPID_D2)]
    rm = RouteManager(port_map=incomplete, host_ports=HOST_PORTS)
    with pytest.raises(KeyError, match=r"dpid=2.*dpid=3|Port-map entry missing"):
        rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")


def test_missing_port_map_entry_in_reverse_raises():
    """In the reverse direction, omitting D2→D1 must fail."""
    incomplete = dict(FULL_PORT_MAP)
    del incomplete[(DPID_D2, DPID_D1)]
    rm = RouteManager(port_map=incomplete, host_ports=HOST_PORTS)
    with pytest.raises(KeyError, match="Port-map entry missing"):
        rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")


# ---------------------------------------------------------------------------
# Host attachment validation
# ---------------------------------------------------------------------------


def test_host_on_wrong_switch_raises():
    """H1 registered on A2 instead of A1 must be rejected."""
    wrong_host = dict(HOST_PORTS)
    wrong_host["h1"] = (DPID_A2, 1)   # H1 is attached to A2, not A1.
    rm = RouteManager(port_map=FULL_PORT_MAP, host_ports=wrong_host)
    with pytest.raises(ValueError, match="inconsistent with the selected path"):
        rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")


def test_dst_host_on_wrong_switch_raises():
    """H4 registered on A3 instead of A4 must be rejected."""
    wrong_host = dict(HOST_PORTS)
    wrong_host["h4"] = (DPID_A3, 2)
    rm = RouteManager(port_map=FULL_PORT_MAP, host_ports=wrong_host)
    with pytest.raises(ValueError, match="inconsistent with the selected path"):
        rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")


def test_unknown_dst_host_raises():
    """A dst_host not in host_ports must raise because egress port is unknown."""
    rm = RouteManager(port_map=FULL_PORT_MAP, host_ports=HOST_PORTS)
    with pytest.raises(ValueError, match="egress port"):
        rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h99")


def test_unknown_src_host_in_port_is_none_now_rejected():
    """Missing source attachment must reject the plan."""
    rm = _rm()
    with pytest.raises(ValueError, match="ingress port"):
        rm.build_instructions(DIRECT_PATH, src_host=None, dst_host="h4")


def test_no_src_host_supplied_in_port_is_none_now_rejected():
    """Missing source attachment must reject the plan."""
    rm = _rm()
    with pytest.raises(ValueError, match="ingress port"):
        rm.build_instructions(DIRECT_PATH, src_host=None, dst_host="h4")


# ---------------------------------------------------------------------------
# Empty and single-switch paths
# ---------------------------------------------------------------------------


def test_empty_path_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="empty path"):
        rm.build_instructions([], src_host="h1", dst_host="h4")


def test_single_switch_path_with_known_ports():
    """
    Single-switch path: both hosts attached to the same switch.
    H2 and H3 are both on switches behind D1 — but here we simulate a
    degenerate case where src and dst are on the same access switch.
    """
    local_map: dict[str, tuple[int, int]] = {
        "hA": (DPID_A1, 1),
        "hB": (DPID_A1, 3),
    }
    rm = RouteManager(port_map=FULL_PORT_MAP, host_ports=local_map)
    plan = rm.build_instructions([DPID_A1], src_host="hA", dst_host="hB")
    assert len(plan.instructions) == 1
    instr = plan.instructions[0]
    assert instr.switch_dpid == DPID_A1
    assert instr.is_ingress is True
    assert instr.is_egress is True
    assert instr.in_port == 1
    assert instr.out_port == 3


def test_single_switch_path_missing_dst_port_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="egress port"):
        rm.build_instructions([DPID_A1], src_host="h1", dst_host="h99")


# ---------------------------------------------------------------------------
# Failed link reflected in port map removal
# ---------------------------------------------------------------------------


def test_remove_port_map_entry_causes_key_error():
    """
    After removing the D1→D2 entry, building the direct path must fail.
    This simulates a link failure detected by the monitoring controller.
    """
    rm = _rm()
    rm.remove_port_map_entry(DPID_D1, DPID_D2)
    with pytest.raises(KeyError, match="Port-map entry missing"):
        rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")


def test_remove_then_restore_port_map():
    """Restoring an entry after removal must allow plan construction again."""
    rm = _rm()
    rm.remove_port_map_entry(DPID_D1, DPID_D2)
    rm.update_port_map(DPID_D1, DPID_D2, 3)   # Restore port 3.
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[1].out_port == 3


def test_update_port_map_self_loop_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="must differ"):
        rm.update_port_map(DPID_A1, DPID_A1, 2)


def test_update_port_map_zero_port_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="positive integer"):
        rm.update_port_map(DPID_A1, DPID_D1, 0)


# ---------------------------------------------------------------------------
# Immutability of ForwardingPlan
# ---------------------------------------------------------------------------


def test_forwarding_plan_instructions_are_immutable():
    """The instructions tuple and each ForwardingInstruction must be frozen."""
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    # ForwardingPlan is a frozen dataclass.
    with pytest.raises((AttributeError, TypeError)):
        plan.instructions = ()  # type: ignore[misc]


def test_forwarding_instruction_is_frozen():
    rm = _rm()
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    instr = plan.instructions[0]
    with pytest.raises((AttributeError, TypeError)):
        instr.out_port = 99  # type: ignore[misc]


# ---------------------------------------------------------------------------
# update_host_port
# ---------------------------------------------------------------------------


def test_update_host_port_changes_in_port():
    rm = _rm()
    rm.update_host_port("h1", DPID_A1, 5)
    plan = rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert plan.instructions[0].in_port == 5


def test_update_host_port_bad_port_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="positive integer"):
        rm.update_host_port("h1", DPID_A1, 0)


# ---------------------------------------------------------------------------
# Integration: optimizer path fed directly into route manager
# ---------------------------------------------------------------------------


def test_optimizer_path_to_route_manager_direct():
    """
    Smoke test: PathOptimizer result can be fed directly into RouteManager.
    Uses synthetic metrics; not a real network measurement.
    """
    from routing.path_optimizer import LinkMetrics, PathOptimizer
    from datetime import datetime, timezone

    opt = PathOptimizer()
    for u, v in [
        (DPID_A1, DPID_D1), (DPID_A2, DPID_D2), (DPID_A3, DPID_D1),
        (DPID_A4, DPID_D2), (DPID_D1, DPID_C1), (DPID_C1, DPID_D2),
        (DPID_D1, DPID_D2),
    ]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=1.0, delay_ms=1.0,
            packet_loss_pct=0.0, congestion_risk=0.0,
        ))

    t0 = datetime(2026, 11, 8, 16, 0, 0, tzinfo=timezone.utc)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t0)
    assert result.found

    rm = _rm()
    plan = rm.build_instructions(result.path, src_host="h1", dst_host="h4")
    assert len(plan.instructions) == len(result.path)
    assert plan.instructions[0].switch_dpid == DPID_A1
    assert plan.instructions[-1].switch_dpid == DPID_A4


def test_optimizer_via_c1_path_to_route_manager():
    """
    Optimizer path via C1 is correctly translated into forwarding instructions.
    SYNTHETIC DATA — not a real network measurement.
    """
    from routing.path_optimizer import LinkMetrics, PathOptimizer
    from datetime import datetime, timezone

    opt = PathOptimizer()
    for u, v in [
        (DPID_A1, DPID_D1), (DPID_A2, DPID_D2), (DPID_A3, DPID_D1),
        (DPID_A4, DPID_D2), (DPID_D1, DPID_C1), (DPID_C1, DPID_D2),
    ]:
        opt.update_link_metrics(u, v, LinkMetrics(
            utilization_pct=1.0, delay_ms=1.0,
            packet_loss_pct=0.0, congestion_risk=0.0,
        ))
    # Mark the direct link as down.
    opt.update_link_metrics(DPID_D1, DPID_D2, LinkMetrics(is_up=False))

    t0 = datetime(2026, 11, 8, 16, 0, 0, tzinfo=timezone.utc)
    result = opt.best_path(DPID_A1, DPID_A4, evaluation_time=t0)
    assert result.found
    assert DPID_C1 in result.path

    rm = _rm()
    plan = rm.build_instructions(result.path, src_host="h1", dst_host="h4")
    assert plan.instructions[2].switch_dpid == DPID_C1


# ---------------------------------------------------------------------------
# Phase 3D.2 regression tests
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 1 & 2 — Independent directional paths / build_reverse_instructions
# ---------------------------------------------------------------------------


def test_reverse_path_explicit_independent_path():
    """
    When reverse_path is supplied, it must be used exactly as provided
    without being reversed internally.
    SYNTHETIC DATA.
    """
    rm = _rm()
    # Independently computed reverse path (A4→D2→C1→D1→A1) — via-C1.
    rev = [DPID_A4, DPID_D2, DPID_C1, DPID_D1, DPID_A1]
    plan = rm.build_reverse_instructions(
        DIRECT_PATH, src_host="h1", dst_host="h4",
        reverse_path=rev,
    )
    assert plan.path_dpids == tuple(rev)
    assert plan.direction == "reverse"
    assert plan.instructions[0].switch_dpid == DPID_A4
    assert plan.instructions[-1].switch_dpid == DPID_A1


def test_reverse_path_explicit_does_not_reverse_internally():
    """
    With reverse_path supplied, the forward path argument must be ignored
    for routing; the plan must reflect the explicit reverse path, not its
    mirror.
    """
    rm = _rm()
    rev = [DPID_A4, DPID_D2, DPID_C1, DPID_D1, DPID_A1]
    plan = rm.build_reverse_instructions(
        DIRECT_PATH, src_host="h1", dst_host="h4",
        reverse_path=rev,
    )
    # Path dpids must match rev exactly, not reversed(DIRECT_PATH).
    assert list(plan.path_dpids) == rev


def test_reverse_path_explicit_host_roles_swapped():
    """
    With an explicit reverse_path, dst_host becomes the source and
    src_host becomes the destination.
    """
    rm = _rm()
    rev = [DPID_A4, DPID_D2, DPID_D1, DPID_A1]
    plan = rm.build_reverse_instructions(
        DIRECT_PATH, src_host="h1", dst_host="h4",
        reverse_path=rev,
    )
    assert plan.src_host == "h4"
    assert plan.dst_host == "h1"


def test_reverse_path_explicit_direction_label():
    """direction must be 'reverse' even with an explicit reverse_path."""
    rm = _rm()
    rev = [DPID_A4, DPID_D2, DPID_D1, DPID_A1]
    plan = rm.build_reverse_instructions(
        DIRECT_PATH, src_host="h1", dst_host="h4",
        reverse_path=rev,
    )
    assert plan.direction == "reverse"


def test_reverse_path_explicit_wrong_start_raises():
    """
    When reverse_path is supplied, its first node must be the access switch
    for dst_host.  A mismatched start raises ValueError.
    """
    rm = _rm()
    # Starts at A1 instead of A4 — wrong endpoint for dst_host="h4".
    bad_rev = [DPID_A1, DPID_D1, DPID_D2, DPID_A4]
    with pytest.raises(ValueError, match="inconsistent with the selected path"):
        rm.build_reverse_instructions(
            DIRECT_PATH, src_host="h1", dst_host="h4",
            reverse_path=bad_rev,
        )


def test_reverse_path_explicit_wrong_end_raises():
    """
    When reverse_path is supplied, its last node must be the access switch
    for src_host.  A mismatched end raises ValueError.
    """
    rm = _rm()
    # Ends at A4 instead of A1 — wrong endpoint for src_host="h1".
    bad_rev = [DPID_A4, DPID_D2, DPID_D1, DPID_A4]
    with pytest.raises((ValueError, KeyError)):
        rm.build_reverse_instructions(
            DIRECT_PATH, src_host="h1", dst_host="h4",
            reverse_path=bad_rev,
        )


def test_legacy_mirror_reverse_still_works():
    """
    Calling build_reverse_instructions without reverse_path preserves the
    original mirroring behaviour.
    """
    rm = _rm()
    plan = rm.build_reverse_instructions(DIRECT_PATH, src_host="h1", dst_host="h4")
    assert list(plan.path_dpids) == list(reversed(DIRECT_PATH))
    assert plan.src_host == "h4"
    assert plan.dst_host == "h1"


def test_reverse_missing_port_for_explicit_path_raises():
    """
    When a reverse_path uses a hop not in the port map, KeyError is raised.
    """
    incomplete = dict(FULL_PORT_MAP)
    del incomplete[(DPID_D2, DPID_C1)]
    rm = RouteManager(port_map=incomplete, host_ports=HOST_PORTS)
    rev = [DPID_A4, DPID_D2, DPID_C1, DPID_D1, DPID_A1]
    with pytest.raises(KeyError, match="Port-map entry missing"):
        rm.build_reverse_instructions(
            DIRECT_PATH, src_host="h1", dst_host="h4",
            reverse_path=rev,
        )


# ---------------------------------------------------------------------------
# 2 — Forwarding safety
# ---------------------------------------------------------------------------


def test_cyclic_path_raises():
    """A path that revisits a switch must be rejected."""
    rm = _rm()
    cyclic = [DPID_A1, DPID_D1, DPID_D2, DPID_D1, DPID_A4]
    with pytest.raises(ValueError, match="repeated switches"):
        rm.build_instructions(cyclic, src_host="h1", dst_host="h4")


def test_missing_src_host_in_port_is_none_now_rejected():
    """Missing source attachment must reject the plan."""
    rm = _rm()
    with pytest.raises(ValueError, match="ingress port"):
        rm.build_instructions(DIRECT_PATH, src_host=None, dst_host="h4")


def test_missing_dst_host_raises():
    """dst_host not in host_ports → egress port unknown → ValueError."""
    rm = _rm()
    with pytest.raises(ValueError, match="egress port"):
        rm.build_instructions(DIRECT_PATH, src_host="h1", dst_host="h_unknown")


def test_identical_in_out_ports_single_switch_raises():
    """
    A single-switch path where ingress and egress ports are the same
    must be rejected.
    """
    local_map: dict[str, tuple[int, int]] = {
        "hA": (DPID_A1, 3),
        "hB": (DPID_A1, 3),   # same port as hA — would loop
    }
    rm = RouteManager(port_map=FULL_PORT_MAP, host_ports=local_map)
    with pytest.raises(ValueError, match="identical"):
        rm.build_instructions([DPID_A1], src_host="hA", dst_host="hB")


def test_valid_single_switch_different_ports():
    """Single-switch path with distinct ingress and egress ports succeeds."""
    local_map: dict[str, tuple[int, int]] = {
        "hA": (DPID_A1, 1),
        "hB": (DPID_A1, 3),
    }
    rm = RouteManager(port_map=FULL_PORT_MAP, host_ports=local_map)
    plan = rm.build_instructions([DPID_A1], src_host="hA", dst_host="hB")
    assert plan.instructions[0].in_port == 1
    assert plan.instructions[0].out_port == 3


# ---------------------------------------------------------------------------
# 3 — Consistent DPID/port validation
# ---------------------------------------------------------------------------


def test_construction_bool_dpid_in_port_map_raises():
    """Boolean DPIDs in port_map keys must be rejected at construction."""
    with pytest.raises(ValueError, match="DPIDs must be integers"):
        RouteManager(port_map={(True, DPID_D1): 2})


def test_construction_float_dpid_in_port_map_raises():
    """Float DPIDs in port_map keys must be rejected at construction."""
    with pytest.raises(ValueError, match="DPIDs must be integers"):
        RouteManager(port_map={(1.0, DPID_D1): 2})


def test_construction_bool_port_in_port_map_raises():
    """Boolean port numbers in port_map must be rejected at construction."""
    with pytest.raises(ValueError, match="port number must be a positive integer"):
        RouteManager(port_map={(DPID_A1, DPID_D1): True})


def test_construction_bool_dpid_in_host_ports_raises():
    """Boolean DPID in host_ports must be rejected at construction."""
    with pytest.raises(ValueError, match="switch_dpid must be an integer"):
        RouteManager(
            port_map=FULL_PORT_MAP,
            host_ports={"h1": (True, 1)},
        )


def test_construction_bool_port_in_host_ports_raises():
    """Boolean port in host_ports must be rejected at construction."""
    with pytest.raises(ValueError, match="port must be a positive integer"):
        RouteManager(
            port_map=FULL_PORT_MAP,
            host_ports={"h1": (DPID_A1, True)},
        )


def test_update_port_map_bool_src_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="positive integer DPID"):
        rm.update_port_map(True, DPID_D1, 2)


def test_update_port_map_float_src_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="positive integer DPID"):
        rm.update_port_map(4.0, DPID_D1, 2)


def test_update_port_map_bool_port_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="positive integer port number"):
        rm.update_port_map(DPID_A1, DPID_D1, True)


def test_update_host_port_bool_dpid_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="positive integer DPID"):
        rm.update_host_port("h1", True, 1)


def test_update_host_port_bool_port_raises():
    rm = _rm()
    with pytest.raises(ValueError, match="positive integer port number"):
        rm.update_host_port("h1", DPID_A1, True)


def test_path_bool_node_raises():
    """Boolean values in the path list must be rejected."""
    rm = _rm()
    with pytest.raises(ValueError, match="invalid DPID"):
        rm.build_instructions([DPID_A1, True, DPID_D2, DPID_A4],
                               src_host="h1", dst_host="h4")


def test_path_float_node_raises():
    """Float values in the path list must be rejected."""
    rm = _rm()
    with pytest.raises(ValueError, match="invalid DPID"):
        rm.build_instructions([DPID_A1, 2.0, DPID_D2, DPID_A4],
                               src_host="h1", dst_host="h4")


def test_invalid_update_does_not_mutate_state():
    """
    A rejected update_port_map call must not partially change internal state.
    """
    rm = _rm()
    original_port = rm._port_map.get((DPID_A1, DPID_D1))
    with pytest.raises(ValueError):
        rm.update_port_map(DPID_A1, DPID_D1, True)   # bool port
    assert rm._port_map.get((DPID_A1, DPID_D1)) == original_port


def test_invalid_host_update_does_not_mutate_state():
    """
    A rejected update_host_port call must not partially change internal state.
    """
    rm = _rm()
    original = rm._host_ports.get("h1")
    with pytest.raises(ValueError):
        rm.update_host_port("h1", True, 1)   # bool dpid
    assert rm._host_ports.get("h1") == original

@pytest.mark.parametrize("invalid_dpid", [True, False, 1.0, 0, -1, "1"])
def test_remove_port_map_rejects_invalid_dpid(invalid_dpid):
    rm = _rm()

    with pytest.raises(ValueError):
        rm.remove_port_map_entry(invalid_dpid, 2)

    with pytest.raises(ValueError):
        rm.remove_port_map_entry(2, invalid_dpid)

    plan = rm.build_instructions(
        DIRECT_PATH, src_host="h1", dst_host="h4"
    )
    assert len(plan.instructions) == len(DIRECT_PATH)


@pytest.mark.parametrize("source", [None, "h_unknown"])
def test_missing_source_attachment_rejected(source):
    rm = _rm()
    with pytest.raises(ValueError, match="ingress port"):
        rm.build_instructions(
            DIRECT_PATH, src_host=source, dst_host="h4"
        )


def test_single_switch_missing_source_rejected():
    rm = RouteManager(
        port_map={},
        host_ports={"destination": (1, 3)}
    )
    with pytest.raises(ValueError, match="ingress port"):
        rm.build_instructions(
            [1], src_host=None, dst_host="destination"
        )


def test_reverse_missing_ingress_attachment_rejected():
    rm = _rm()
    with pytest.raises(ValueError, match="ingress port"):
        rm.build_reverse_instructions(
            DIRECT_PATH, src_host="h1", dst_host=None
        )
