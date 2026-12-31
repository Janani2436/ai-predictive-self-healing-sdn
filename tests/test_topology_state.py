"""
tests/test_topology_state.py
WINDOWS-COMPATIBLE

Unit tests for routing/topology_state.py.

No Ryu, Mininet or OpenFlow is required.  All state is constructed and
manipulated in-process.

SYNTHETIC DATA — DPIDs and port numbers are illustrative.
"""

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
)
from routing.topology_state import LinkRecord, LinkState, TopologyState


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _two_switch_state(
    state: LinkState = LinkState.UNKNOWN,
) -> TopologyState:
    """Return a TopologyState with two switches and one bidirectional link."""
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    ts.add_bidirectional_link(DPID_A1, 2, DPID_D1, 1, state=state)
    return ts


def _full_campus_state(
    state: LinkState = LinkState.UNKNOWN,
) -> TopologyState:
    """
    Register all seven campus switches and all seven physical links.

    Port assignments match the convention used in test_route_manager.py:
      A1: port 2 → D1       D1: port 1 ← A1
      A2: port 2 → D2       D2: port 1 ← A2
      A3: port 2 → D1       D1: port 2 ← A3
      A4: port 1 → D2       D2: port 2 ← A4
      D1: port 4 → C1       C1: port 1 ← D1
      C1: port 2 → D2       D2: port 4 ← C1
      D1: port 3 → D2       D2: port 3 ← D1
    """
    ts = TopologyState()
    for dpid in SWITCH_NAMES:
        ts.register_switch(dpid)

    links = [
        (DPID_A1, 2, DPID_D1, 1),
        (DPID_A2, 2, DPID_D2, 1),
        (DPID_A3, 2, DPID_D1, 2),
        (DPID_A4, 1, DPID_D2, 2),
        (DPID_D1, 4, DPID_C1, 1),
        (DPID_C1, 2, DPID_D2, 4),
        (DPID_D1, 3, DPID_D2, 3),
    ]
    for a, pa, b, pb in links:
        ts.add_bidirectional_link(a, pa, b, pb, state=state)
    return ts


# ---------------------------------------------------------------------------
# Switch registration
# ---------------------------------------------------------------------------


def test_register_switch_records_dpid():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    assert ts.has_switch(DPID_A1)


def test_register_multiple_switches():
    ts = TopologyState()
    for dpid in SWITCH_NAMES:
        ts.register_switch(dpid)
    assert ts.switches == frozenset(SWITCH_NAMES.keys())


def test_register_switch_idempotent():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_A1)   # second call must not raise
    assert ts.has_switch(DPID_A1)


def test_register_switch_zero_raises():
    ts = TopologyState()
    with pytest.raises(ValueError, match="positive integer"):
        ts.register_switch(0)


def test_register_switch_negative_raises():
    ts = TopologyState()
    with pytest.raises(ValueError, match="positive integer"):
        ts.register_switch(-1)


def test_register_switch_bool_raises():
    ts = TopologyState()
    with pytest.raises(ValueError, match="positive integer"):
        ts.register_switch(True)   # bool is a subclass of int — must be rejected


def test_switches_property_is_frozenset():
    ts = TopologyState()
    ts.register_switch(DPID_D1)
    result = ts.switches
    assert isinstance(result, frozenset)


def test_switches_snapshot_is_copy():
    """Modifying the returned frozenset must not affect internal state."""
    ts = TopologyState()
    ts.register_switch(DPID_D1)
    snap = ts.switches
    # frozenset is immutable by definition — the key test is that the
    # property does not return the internal set itself.
    assert snap is not ts._switches


# ---------------------------------------------------------------------------
# Switch removal
# ---------------------------------------------------------------------------


def test_remove_switch_clears_dpid():
    ts = _two_switch_state()
    ts.remove_switch(DPID_A1)
    assert not ts.has_switch(DPID_A1)


def test_remove_switch_removes_associated_links():
    ts = _two_switch_state()
    ts.remove_switch(DPID_A1)
    assert not ts.has_link(DPID_A1, DPID_D1)
    assert not ts.has_link(DPID_D1, DPID_A1)


def test_remove_switch_leaves_unrelated_links():
    ts = _full_campus_state()
    # Remove A2; check that A1-D1 link still exists.
    ts.remove_switch(DPID_A2)
    assert ts.has_link(DPID_A1, DPID_D1)
    assert ts.has_link(DPID_D1, DPID_A1)


def test_remove_switch_idempotent():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.remove_switch(DPID_A1)
    ts.remove_switch(DPID_A1)   # second call must not raise


def test_remove_switch_clears_all_its_links():
    ts = _full_campus_state()
    ts.remove_switch(DPID_D1)
    # D1 appeared in links with A1, A3, C1, D2.
    for other in (DPID_A1, DPID_A3, DPID_C1, DPID_D2):
        assert not ts.has_link(DPID_D1, other), f"D1→{other} should be gone"
        assert not ts.has_link(other, DPID_D1), f"{other}→D1 should be gone"


# ---------------------------------------------------------------------------
# Link addition
# ---------------------------------------------------------------------------


def test_add_link_records_directed_link():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    ts.add_link(DPID_A1, 2, DPID_D1, 1)
    assert ts.has_link(DPID_A1, DPID_D1)
    assert not ts.has_link(DPID_D1, DPID_A1)   # only one direction


def test_add_bidirectional_link_adds_both_directions():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    ts.add_bidirectional_link(DPID_A1, 2, DPID_D1, 1)
    assert ts.has_link(DPID_A1, DPID_D1)
    assert ts.has_link(DPID_D1, DPID_A1)


def test_add_link_self_loop_raises():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    with pytest.raises(ValueError, match="Self-links are not valid"):
        ts.add_link(DPID_A1, 1, DPID_A1, 2)


def test_add_link_unregistered_src_raises():
    ts = TopologyState()
    ts.register_switch(DPID_D1)
    with pytest.raises(ValueError, match="src_dpid=.*not registered"):
        ts.add_link(DPID_A1, 2, DPID_D1, 1)


def test_add_link_unregistered_dst_raises():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    with pytest.raises(ValueError, match="dst_dpid=.*not registered"):
        ts.add_link(DPID_A1, 2, DPID_D1, 1)


def test_add_link_zero_src_port_raises():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    with pytest.raises(ValueError, match="src_port.*positive integer"):
        ts.add_link(DPID_A1, 0, DPID_D1, 1)


def test_add_link_zero_dst_port_raises():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    with pytest.raises(ValueError, match="dst_port.*positive integer"):
        ts.add_link(DPID_A1, 2, DPID_D1, 0)


def test_add_link_conflict_raises():
    """Re-adding with different ports must raise, not silently reassign."""
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    ts.add_link(DPID_A1, 2, DPID_D1, 1)
    with pytest.raises(ValueError, match="conflicting port assignment"):
        ts.add_link(DPID_A1, 3, DPID_D1, 1)   # different src_port


def test_add_link_idempotent_same_ports_updates_state():
    """Re-adding with identical ports must only update state, not raise."""
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    ts.add_link(DPID_A1, 2, DPID_D1, 1, state=LinkState.UNKNOWN)
    ts.add_link(DPID_A1, 2, DPID_D1, 1, state=LinkState.FORWARDING)
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.FORWARDING


def test_add_link_default_state_is_unknown():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    ts.add_link(DPID_A1, 2, DPID_D1, 1)
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.UNKNOWN


def test_link_count_bidirectional():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    ts.add_bidirectional_link(DPID_A1, 2, DPID_D1, 1)
    assert ts.link_count == 2


# ---------------------------------------------------------------------------
# Link removal
# ---------------------------------------------------------------------------


def test_remove_link_removes_one_direction():
    ts = _two_switch_state()
    ts.remove_link(DPID_A1, DPID_D1)
    assert not ts.has_link(DPID_A1, DPID_D1)
    assert ts.has_link(DPID_D1, DPID_A1)   # reverse still present


def test_remove_link_idempotent():
    ts = _two_switch_state()
    ts.remove_link(DPID_A1, DPID_D1)
    ts.remove_link(DPID_A1, DPID_D1)   # must not raise


# ---------------------------------------------------------------------------
# Link state management
# ---------------------------------------------------------------------------


def test_set_link_state_to_forwarding():
    ts = _two_switch_state(state=LinkState.UNKNOWN)
    ts.set_link_state(DPID_A1, DPID_D1, LinkState.FORWARDING)
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.FORWARDING


def test_set_link_state_to_blocked():
    ts = _two_switch_state(state=LinkState.FORWARDING)
    ts.set_link_state(DPID_A1, DPID_D1, LinkState.BLOCKED)
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.BLOCKED


def test_set_link_state_to_down():
    ts = _two_switch_state(state=LinkState.FORWARDING)
    ts.set_link_state(DPID_A1, DPID_D1, LinkState.DOWN)
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.DOWN


def test_set_link_state_nonexistent_raises():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    with pytest.raises(KeyError, match="no link record"):
        ts.set_link_state(DPID_A1, DPID_D1, LinkState.FORWARDING)


def test_get_link_state_nonexistent_returns_none():
    ts = TopologyState()
    assert ts.get_link_state(DPID_A1, DPID_D1) is None


def test_independent_state_per_direction():
    """Each directed link maintains its own state independently."""
    ts = _two_switch_state(state=LinkState.UNKNOWN)
    ts.set_link_state(DPID_A1, DPID_D1, LinkState.FORWARDING)
    # Reverse direction stays UNKNOWN.
    assert ts.get_link_state(DPID_D1, DPID_A1) is LinkState.UNKNOWN


# ---------------------------------------------------------------------------
# Unknown and blocked links excluded from forwarding snapshot
# ---------------------------------------------------------------------------


def test_unknown_link_not_in_forwarding_snapshot():
    ts = _two_switch_state(state=LinkState.UNKNOWN)
    pm = ts.forwarding_port_map()
    assert (DPID_A1, DPID_D1) not in pm
    assert (DPID_D1, DPID_A1) not in pm


def test_blocked_link_not_in_forwarding_snapshot():
    ts = _two_switch_state(state=LinkState.BLOCKED)
    pm = ts.forwarding_port_map()
    assert (DPID_A1, DPID_D1) not in pm


def test_down_link_not_in_forwarding_snapshot():
    ts = _two_switch_state(state=LinkState.DOWN)
    pm = ts.forwarding_port_map()
    assert (DPID_A1, DPID_D1) not in pm


def test_forwarding_link_appears_in_snapshot():
    ts = _two_switch_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    assert (DPID_A1, DPID_D1) in pm
    assert (DPID_D1, DPID_A1) in pm


def test_mixed_states_snapshot_contains_only_forwarding():
    ts = _full_campus_state(state=LinkState.UNKNOWN)
    # Set only the direct D1-D2 link to FORWARDING (both directions).
    ts.set_link_state(DPID_D1, DPID_D2, LinkState.FORWARDING)
    ts.set_link_state(DPID_D2, DPID_D1, LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    assert set(pm.keys()) == {(DPID_D1, DPID_D2), (DPID_D2, DPID_D1)}


# ---------------------------------------------------------------------------
# Forwarding snapshot correctness (port values)
# ---------------------------------------------------------------------------


def test_forwarding_snapshot_correct_port_a1_to_d1():
    ts = _full_campus_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    assert pm[(DPID_A1, DPID_D1)] == 2   # A1's port toward D1


def test_forwarding_snapshot_correct_port_d1_to_a1():
    ts = _full_campus_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    assert pm[(DPID_D1, DPID_A1)] == 1   # D1's port toward A1


def test_forwarding_snapshot_correct_port_d1_to_d2():
    ts = _full_campus_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    assert pm[(DPID_D1, DPID_D2)] == 3   # D1's direct port toward D2


def test_forwarding_snapshot_correct_port_d1_to_c1():
    ts = _full_campus_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    assert pm[(DPID_D1, DPID_C1)] == 4


def test_forwarding_snapshot_all_entries_when_all_forwarding():
    ts = _full_campus_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    # 7 physical links × 2 directions = 14 directed entries.
    assert len(pm) == 14


# ---------------------------------------------------------------------------
# Snapshot immutability
# ---------------------------------------------------------------------------


def test_forwarding_snapshot_is_a_copy():
    """Mutating the returned dict must not affect internal state."""
    ts = _two_switch_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()
    pm[(DPID_A1, DPID_D1)] = 999
    # Fetch again — the internal record should still have the original port.
    pm2 = ts.forwarding_port_map()
    assert pm2[(DPID_A1, DPID_D1)] == 2


def test_all_links_snapshot_is_a_copy():
    """Mutating a returned LinkRecord must not affect internal state."""
    ts = _two_switch_state(state=LinkState.FORWARDING)
    records = ts.all_links_snapshot()
    # Pick the A1→D1 record and mutate it.
    for rec in records:
        if rec.src_dpid == DPID_A1:
            rec.state = LinkState.DOWN
    # Internal state must be unchanged.
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.FORWARDING


def test_get_link_returns_copy():
    """Mutating the LinkRecord from get_link() must not affect internal state."""
    ts = _two_switch_state(state=LinkState.FORWARDING)
    link = ts.get_link(DPID_A1, DPID_D1)
    assert link is not None
    link.state = LinkState.DOWN
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.FORWARDING


def test_get_link_nonexistent_returns_none():
    ts = TopologyState()
    assert ts.get_link(DPID_A1, DPID_D1) is None


# ---------------------------------------------------------------------------
# Port updates
# ---------------------------------------------------------------------------


def test_update_link_ports_changes_src_port():
    ts = _two_switch_state(state=LinkState.FORWARDING)
    ts.update_link_ports(DPID_A1, 5, DPID_D1, 1)
    assert ts.get_link(DPID_A1, DPID_D1).src_port == 5
    assert ts.forwarding_port_map() == {}
    assert ts.get_link_state(DPID_A1, DPID_D1) is LinkState.UNKNOWN
    assert ts.get_link_state(DPID_D1, DPID_A1) is LinkState.UNKNOWN


def test_update_link_ports_changes_dst_port():
    ts = _two_switch_state(state=LinkState.FORWARDING)
    ts.update_link_ports(DPID_A1, 2, DPID_D1, 7)
    link = ts.get_link(DPID_A1, DPID_D1)
    assert link is not None
    assert link.dst_port == 7


def test_update_link_ports_nonexistent_raises():
    ts = TopologyState()
    ts.register_switch(DPID_A1)
    ts.register_switch(DPID_D1)
    with pytest.raises(ValueError, match="no link record"):
        ts.update_link_ports(DPID_A1, 2, DPID_D1, 1)


def test_update_link_ports_zero_port_raises():
    ts = _two_switch_state()
    with pytest.raises(ValueError, match="positive integer"):
        ts.update_link_ports(DPID_A1, 0, DPID_D1, 1)


# ---------------------------------------------------------------------------
# Full campus forwarding snapshot feeds RouteManager
# ---------------------------------------------------------------------------


def test_forwarding_map_feeds_route_manager_direct_path():
    """
    Smoke test: forwarding_port_map() can be passed directly to RouteManager
    to build a forwarding plan for the direct H1→H4 path.
    SYNTHETIC DATA.
    """
    from routing.route_manager import RouteManager

    ts = _full_campus_state(state=LinkState.FORWARDING)
    pm = ts.forwarding_port_map()

    host_ports = {
        "h1": (DPID_A1, 1),
        "h4": (DPID_A4, 2),
    }
    rm = RouteManager(port_map=pm, host_ports=host_ports)
    plan = rm.build_instructions(
        path=[DPID_A1, DPID_D1, DPID_D2, DPID_A4],
        src_host="h1",
        dst_host="h4",
    )
    assert len(plan.instructions) == 4
    assert plan.instructions[0].switch_dpid == DPID_A1
    assert plan.instructions[-1].switch_dpid == DPID_A4


def test_forwarding_map_excludes_blocked_link_route_manager_error():
    """
    When D1-D2 is BLOCKED, the direct path is absent from the port map and
    RouteManager must raise KeyError for that path.
    SYNTHETIC DATA.
    """
    from routing.route_manager import RouteManager

    ts = _full_campus_state(state=LinkState.FORWARDING)
    ts.set_link_state(DPID_D1, DPID_D2, LinkState.BLOCKED)
    ts.set_link_state(DPID_D2, DPID_D1, LinkState.BLOCKED)

    pm = ts.forwarding_port_map()
    host_ports = {"h1": (DPID_A1, 1), "h4": (DPID_A4, 2)}
    rm = RouteManager(port_map=pm, host_ports=host_ports)

    with pytest.raises(KeyError):
        rm.build_instructions(
            path=[DPID_A1, DPID_D1, DPID_D2, DPID_A4],
            src_host="h1",
            dst_host="h4",
        )


def test_forwarding_map_after_switch_disconnect():
    """
    After D1 disconnects, its links vanish and the forwarding map contains
    no entries touching D1.
    """
    ts = _full_campus_state(state=LinkState.FORWARDING)
    ts.remove_switch(DPID_D1)
    pm = ts.forwarding_port_map()
    for (src, dst) in pm:
        assert src != DPID_D1 and dst != DPID_D1, (
            f"Link involving removed D1 found in forwarding map: {src}→{dst}"
        )


# ---------------------------------------------------------------------------
# forwarding_link_count
# ---------------------------------------------------------------------------


def test_forwarding_link_count_zero_when_all_unknown():
    ts = _full_campus_state(state=LinkState.UNKNOWN)
    assert ts.forwarding_link_count == 0


def test_forwarding_link_count_full_campus():
    ts = _full_campus_state(state=LinkState.FORWARDING)
    # 7 physical links × 2 directions = 14.
    assert ts.forwarding_link_count == 14


def test_forwarding_link_count_partial():
    ts = _two_switch_state(state=LinkState.UNKNOWN)
    assert ts.forwarding_link_count == 0
    ts.set_link_state(DPID_A1, DPID_D1, LinkState.FORWARDING)
    assert ts.forwarding_link_count == 0
    ts.set_link_state(DPID_D1, DPID_A1, LinkState.FORWARDING)
    assert ts.forwarding_link_count == 2


# ---------------------------------------------------------------------------
# LinkRecord.is_forwarding
# ---------------------------------------------------------------------------


def test_link_record_is_forwarding_true():
    rec = LinkRecord(
        src_dpid=1, src_port=1, dst_dpid=2, dst_port=1, state=LinkState.FORWARDING
    )
    assert rec.is_forwarding() is True


def test_link_record_is_forwarding_false_for_unknown():
    rec = LinkRecord(
        src_dpid=1, src_port=1, dst_dpid=2, dst_port=1, state=LinkState.UNKNOWN
    )
    assert rec.is_forwarding() is False


def test_link_record_is_forwarding_false_for_blocked():
    rec = LinkRecord(
        src_dpid=1, src_port=1, dst_dpid=2, dst_port=1, state=LinkState.BLOCKED
    )
    assert rec.is_forwarding() is False


def test_link_record_is_forwarding_false_for_down():
    rec = LinkRecord(
        src_dpid=1, src_port=1, dst_dpid=2, dst_port=1, state=LinkState.DOWN
    )
    assert rec.is_forwarding() is False

@pytest.mark.parametrize("bad_state", ["FORWARDING", None, True, 1])
def test_invalid_link_state_preserves_topology(bad_state):
    ts = _two_switch_state(LinkState.FORWARDING)
    before = ts.all_links_snapshot()

    with pytest.raises(ValueError):
        ts.set_link_state(DPID_A1, DPID_D1, bad_state)

    with pytest.raises(ValueError):
        ts.add_link(DPID_A1, 2, DPID_D1, 1, bad_state)

    assert ts.all_links_snapshot() == before


def test_bidirectional_registration_is_atomic():
    ts = TopologyState()
    ts.register_switch(1)
    ts.register_switch(2)
    ts.add_link(2, 7, 1, 8, LinkState.BLOCKED)
    before = ts.all_links_snapshot()

    with pytest.raises(ValueError):
        ts.add_bidirectional_link(1, 3, 2, 4)

    assert ts.all_links_snapshot() == before
    assert not ts.has_link(1, 2)


@pytest.mark.parametrize("state", [
    LinkState.FORWARDING,
    LinkState.BLOCKED,
    LinkState.DOWN,
])
def test_rediscovery_preserves_verified_state(state):
    ts = _two_switch_state(state)
    ts.add_bidirectional_link(DPID_A1, 2, DPID_D1, 1)
    assert ts.get_link_state(DPID_A1, DPID_D1) is state
    assert ts.get_link_state(DPID_D1, DPID_A1) is state


@pytest.mark.parametrize("state", [
    LinkState.UNKNOWN,
    LinkState.BLOCKED,
    LinkState.DOWN,
])
def test_unverified_endpoint_excludes_both_directions(state):
    ts = _two_switch_state(LinkState.FORWARDING)
    ts.set_link_state(DPID_D1, DPID_A1, state)
    assert ts.forwarding_port_map() == {}
    assert ts.forwarding_link_count == 0


def test_mismatched_reciprocal_ports_are_ineligible():
    ts = _two_switch_state(LinkState.FORWARDING)
    ts.update_link_ports(DPID_A1, 5, DPID_D1, 1)
    ts.set_link_state(DPID_A1, DPID_D1, LinkState.FORWARDING)
    ts.set_link_state(DPID_D1, DPID_A1, LinkState.FORWARDING)
    assert ts.forwarding_port_map() == {}

    ts.update_link_ports(DPID_D1, 1, DPID_A1, 5)
    ts.set_link_state(DPID_A1, DPID_D1, LinkState.FORWARDING)
    ts.set_link_state(DPID_D1, DPID_A1, LinkState.FORWARDING)
    assert ts.forwarding_port_map()[(DPID_A1, DPID_D1)] == 5


def test_unchanged_ports_preserve_eligibility():
    ts = _two_switch_state(LinkState.FORWARDING)
    before = ts.forwarding_port_map()
    ts.update_link_ports(DPID_A1, 2, DPID_D1, 1)
    assert ts.forwarding_port_map() == before


def test_removed_direction_invalidates_surviving_endpoint():
    ts = _two_switch_state(LinkState.FORWARDING)
    ts.remove_link(DPID_A1, DPID_D1)
    assert ts.forwarding_port_map() == {}
    assert ts.get_link_state(DPID_D1, DPID_A1) is LinkState.UNKNOWN


@pytest.mark.parametrize("bad_dpid", [True, 1.0, False, 0, -1, "1"])
def test_invalid_dpid_cannot_access_or_mutate_topology(bad_dpid):
    ts = TopologyState()
    ts.register_switch(1)
    ts.register_switch(2)
    ts.add_bidirectional_link(1, 3, 2, 4, LinkState.FORWARDING)
    before = ts.all_links_snapshot()

    operations = [
        lambda: ts.remove_switch(bad_dpid),
        lambda: ts.has_switch(bad_dpid),
        lambda: ts.remove_link(bad_dpid, 2),
        lambda: ts.update_link_ports(bad_dpid, 5, 2, 4),
        lambda: ts.set_link_state(bad_dpid, 2, LinkState.DOWN),
        lambda: ts.get_link_state(bad_dpid, 2),
        lambda: ts.get_link(bad_dpid, 2),
        lambda: ts.has_link(bad_dpid, 2),
    ]

    for operation in operations:
        with pytest.raises(ValueError):
            operation()

    assert ts.switches == frozenset({1, 2})
    assert ts.all_links_snapshot() == before
