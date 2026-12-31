"""
routing/topology_state.py
WINDOWS-COMPATIBLE

Dynamic topology state manager for the smart-campus SDN.

Maintains the set of registered switches and the directed physical links
between them, together with per-link forwarding-eligibility state.  The
module is completely independent of Ryu, Mininet and OpenFlow, so it can
be developed and unit-tested on Windows.

Design notes
------------
Physical discovery vs forwarding eligibility
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Ryu LLDP topology discovery identifies physical connectivity: when switch A
hears an LLDP packet from switch B on port p, it knows a cable exists
between them.  That physical fact does NOT imply the link is currently
forwarding traffic: RSTP may be blocking the port to prevent L2 loops.

Accordingly, every link record carries a ``LinkState`` value that starts at
``UNKNOWN`` and must be explicitly set to ``FORWARDING`` by an external
source (e.g. an RSTP-state-change event from OVS) before this module will
include the link in its forwarding-eligible snapshot.

Forwarding snapshot
~~~~~~~~~~~~~~~~~~~
``TopologyState.forwarding_port_map()`` returns a plain ``dict`` mapping
``(src_dpid, dst_dpid) -> src_output_port`` for every directed link whose
state is currently ``FORWARDING``.  The result is a fresh copy on every
call; callers cannot inadvertently modify internal state.

The snapshot is directly consumable by ``RouteManager`` and
``PathOptimizer``.

This module does NOT
--------------------
- Install OpenFlow flow rules.
- Discover topology autonomously (that requires Ryu LLDP on Linux).
- Verify RSTP state internally (that requires OVS on Linux).
- Perform packet rerouting.

LINUX integration notes
-----------------------
A future Ryu adapter will call:
  - ``register_switch`` / ``remove_switch``  on EventOFPSwitchFeatures /
    EventOFPStateChange(DEAD_DISPATCHER).
  - ``add_link`` / ``set_link_state``        on LLDP EventSwitchEnter /
    EventLinkAdd and OVS port-state-change notifications.
  - ``remove_link``                          on EventLinkDelete.
  - ``forwarding_port_map``                  to feed RouteManager.

Usage
-----
    from routing.topology_state import TopologyState, LinkState

    ts = TopologyState()
    ts.register_switch(1)
    ts.register_switch(2)
    ts.add_bidirectional_link(1, 4, 2, 1)
    ts.set_link_state(src_dpid=1, dst_dpid=2, state=LinkState.FORWARDING)
    ts.set_link_state(src_dpid=2, dst_dpid=1, state=LinkState.FORWARDING)
    port_map = ts.forwarding_port_map()
    # {(1, 2): 4, (2, 1): 1}
"""

import logging
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public enumerations
# ---------------------------------------------------------------------------

class LinkState(Enum):
    """
    Forwarding-eligibility state of a directed link.

    Attributes:
        UNKNOWN:    Physical link discovered but forwarding eligibility has
                    not been confirmed.  RSTP or other state has not been
                    reported.  The link MUST NOT be used for forwarding.
        FORWARDING: The link is confirmed forwarding-eligible (RSTP port in
                    forwarding state, or RSTP disabled).
        BLOCKED:    The link exists physically but RSTP is currently
                    preventing it from forwarding traffic.
        DOWN:       The link has been reported as administratively or
                    operationally down.
    """
    UNKNOWN    = auto()
    FORWARDING = auto()
    BLOCKED    = auto()
    DOWN       = auto()


# ---------------------------------------------------------------------------
# Link record
# ---------------------------------------------------------------------------

@dataclass
class LinkRecord:
    """
    One directed physical link: src_dpid:src_port → dst_dpid:dst_port.

    Attributes:
        src_dpid:  DPID of the switch that sends on this link.
        src_port:  Output port number on src_dpid.
        dst_dpid:  DPID of the switch at the far end.
        dst_port:  Input port number on dst_dpid.
        state:     Current ``LinkState``.
    """
    src_dpid: int
    src_port: int
    dst_dpid: int
    dst_port: int
    state: LinkState = LinkState.UNKNOWN

    def is_forwarding(self) -> bool:
        """Return True only when the link state is FORWARDING."""
        return self.state is LinkState.FORWARDING


# ---------------------------------------------------------------------------
# Snapshot type alias (matches RouteManager's PortMap)
# ---------------------------------------------------------------------------

# (src_dpid, dst_dpid) -> src_output_port
ForwardingPortMap = dict[tuple[int, int], int]


# ---------------------------------------------------------------------------
# TopologyState
# ---------------------------------------------------------------------------

class TopologyState:
    """
    Tracks registered switches and directed link records for the SDN topology.

    All mutating operations validate their arguments before changing state.
    Snapshots returned by public methods are independent copies.

    Thread safety
    ~~~~~~~~~~~~~
    Not thread-safe.  In a Ryu application, calls originate from a single
    eventlet greenthread, so no locking is required there.  For testing on
    Windows, all calls are synchronous.
    """

    def __init__(self) -> None:
        """Initialise an empty topology state."""
        # Registered switch DPIDs.
        self._switches: set[int] = set()

        # Directed link records keyed by (src_dpid, dst_dpid).
        # A physical undirected link A↔B is represented as two records:
        # (A→B) and (B→A).
        self._links: dict[tuple[int, int], LinkRecord] = {}

        logger.debug("[OPTIMIZER] TopologyState initialised (empty).")

    # ------------------------------------------------------------------
    # Switch management
    # ------------------------------------------------------------------

    def register_switch(self, dpid: int) -> None:
        """
        Register a switch by its DPID.

        Re-registering an already-known switch is a no-op.

        Args:
            dpid: Integer datapath ID.

        Raises:
            ValueError: If dpid is not a positive integer.
        """
        _require_positive_int(dpid, "dpid")
        if dpid not in self._switches:
            self._switches.add(dpid)
            logger.info("[OPTIMIZER] Switch registered: dpid=%d.", dpid)
        else:
            logger.debug("[OPTIMIZER] Switch dpid=%d already registered.", dpid)

    def remove_switch(self, dpid: int) -> None:
        """
        Remove a switch and all links whose source or destination is that switch.

        Silently ignores an unknown DPID (idempotent removal).

        Args:
            dpid: Integer datapath ID.
        """
        _require_positive_int(dpid, "dpid")
        if dpid not in self._switches:
            logger.debug(
                "[OPTIMIZER] remove_switch: dpid=%d not registered; no-op.", dpid
            )
            return

        self._switches.discard(dpid)

        # Remove all directed links that involve this switch.
        to_remove = [
            key for key in self._links
            if key[0] == dpid or key[1] == dpid
        ]
        for key in to_remove:
            del self._links[key]

        logger.info(
            "[OPTIMIZER] Switch removed: dpid=%d. "
            "Removed %d associated link record(s).",
            dpid, len(to_remove),
        )

    def has_switch(self, dpid: int) -> bool:
        """Return True if the switch is currently registered."""
        _require_positive_int(dpid, "dpid")
        return dpid in self._switches

    @property
    def switches(self) -> frozenset[int]:
        """Return an immutable snapshot of registered switch DPIDs."""
        return frozenset(self._switches)

    # ------------------------------------------------------------------
    # Link management
    # ------------------------------------------------------------------

    def add_link(
        self,
        src_dpid: int,
        src_port: int,
        dst_dpid: int,
        dst_port: int,
        state: LinkState = LinkState.UNKNOWN,
    ) -> None:
        """
        Record a directed physical link src_dpid:src_port → dst_dpid:dst_port.

        Both switches must be registered before adding a link between them.

        If a link record for (src_dpid, dst_dpid) already exists and the port
        numbers match, the state is updated.  If the port numbers differ, a
        ``ValueError`` is raised to flag the conflict — topology state should
        not silently reassign ports.

        Args:
            src_dpid: Source switch DPID.
            src_port: Output port on src_dpid.
            dst_dpid: Destination switch DPID.
            dst_port: Input port on dst_dpid.
            state:    Initial ``LinkState`` (default UNKNOWN).

        Raises:
            ValueError: For invalid port numbers, self-links, unregistered
                        switches, or conflicting port assignments.
        """
        _require_positive_int(src_dpid, "src_dpid")
        _require_positive_int(dst_dpid, "dst_dpid")
        _require_positive_int(src_port, "src_port")
        _require_positive_int(dst_port, "dst_port")
        _require_link_state(state)

        if src_dpid == dst_dpid:
            raise ValueError(
                f"[OPTIMIZER] add_link: src_dpid and dst_dpid must differ "
                f"(got {src_dpid}). Self-links are not valid."
            )
        if src_dpid not in self._switches:
            raise ValueError(
                f"[OPTIMIZER] add_link: src_dpid={src_dpid} is not registered. "
                f"Call register_switch() first."
            )
        if dst_dpid not in self._switches:
            raise ValueError(
                f"[OPTIMIZER] add_link: dst_dpid={dst_dpid} is not registered. "
                f"Call register_switch() first."
            )

        key = (src_dpid, dst_dpid)
        existing = self._links.get(key)

        if existing is not None:
            if existing.src_port != src_port or existing.dst_port != dst_port:
                raise ValueError(
                    f"[OPTIMIZER] add_link: conflicting port assignment for "
                    f"dpid={src_dpid}→dpid={dst_dpid}. "
                    f"Existing: src_port={existing.src_port} dst_port={existing.dst_port}. "
                    f"Supplied: src_port={src_port} dst_port={dst_port}. "
                    f"Use update_link_ports() to change port assignments explicitly."
                )
            # Default discovery must not erase verified state.
            if state is LinkState.UNKNOWN:
                return
            existing.state = state
            logger.debug(
                "[OPTIMIZER] Link dpid=%d→dpid=%d already exists; state updated to %s.",
                src_dpid, dst_dpid, state.name,
            )
            return

        self._links[key] = LinkRecord(
            src_dpid=src_dpid,
            src_port=src_port,
            dst_dpid=dst_dpid,
            dst_port=dst_port,
            state=state,
        )
        logger.info(
            "[OPTIMIZER] Link added: dpid=%d(port=%d)→dpid=%d(port=%d) state=%s.",
            src_dpid, src_port, dst_dpid, dst_port, state.name,
        )

    def add_bidirectional_link(
        self,
        dpid_a: int,
        port_a: int,
        dpid_b: int,
        port_b: int,
        state: LinkState = LinkState.UNKNOWN,
    ) -> None:
        """
        Convenience wrapper: add both directed records for one physical link.

        Adds (dpid_a:port_a → dpid_b:port_b) and (dpid_b:port_b → dpid_a:port_a)
        with the same initial state.

        Args:
            dpid_a: One endpoint DPID.
            port_a: Port on dpid_a that connects to dpid_b.
            dpid_b: Other endpoint DPID.
            port_b: Port on dpid_b that connects to dpid_a.
            state:  Initial ``LinkState`` for both directions.

        Raises:
            ValueError: Same conditions as ``add_link``.
        """
        original = self._links
        self._links = {
            (r.src_dpid, r.dst_dpid): r
            for r in self.all_links_snapshot()
        }
        try:
            self.add_link(dpid_a, port_a, dpid_b, port_b, state)
            self.add_link(dpid_b, port_b, dpid_a, port_a, state)
        except Exception:
            self._links = original
            raise

    def remove_link(self, src_dpid: int, dst_dpid: int) -> None:
        """
        Remove a single directed link record.

        Silently ignores an unknown (src_dpid, dst_dpid) pair.

        Args:
            src_dpid: Source DPID.
            dst_dpid: Destination DPID.
        """
        _require_positive_int(src_dpid, "src_dpid")
        _require_positive_int(dst_dpid, "dst_dpid")
        key = (src_dpid, dst_dpid)
        removed = self._links.pop(key, None)
        if removed is not None:
            reverse = self._links.get((dst_dpid, src_dpid))
            if reverse is not None:
                reverse.state = LinkState.UNKNOWN
            logger.info(
                "[OPTIMIZER] Link removed: dpid=%d→dpid=%d.", src_dpid, dst_dpid
            )
        else:
            logger.debug(
                "[OPTIMIZER] remove_link: dpid=%d→dpid=%d not found; no-op.",
                src_dpid, dst_dpid,
            )

    def update_link_ports(
        self,
        src_dpid: int,
        src_port: int,
        dst_dpid: int,
        dst_port: int,
    ) -> None:
        """
        Update the port numbers for an existing directed link.

        Use this when a port-description event reveals that a previously
        recorded port number was incorrect or has changed.

        Args:
            src_dpid: Source DPID (must already have a link to dst_dpid).
            src_port: New output port on src_dpid.
            dst_dpid: Destination DPID.
            dst_port: New input port on dst_dpid.

        Raises:
            ValueError: For invalid ports or if the link does not exist.
        """
        _require_positive_int(src_dpid, "src_dpid")
        _require_positive_int(dst_dpid, "dst_dpid")
        _require_positive_int(src_port, "src_port")
        _require_positive_int(dst_port, "dst_port")
        key = (src_dpid, dst_dpid)
        record = self._links.get(key)
        if record is None:
            raise ValueError(
                f"[OPTIMIZER] update_link_ports: no link record for "
                f"dpid={src_dpid}→dpid={dst_dpid}. Add the link first."
            )
        old_src, old_dst = record.src_port, record.dst_port
        if (old_src, old_dst) == (src_port, dst_port):
            return
        record.src_port = src_port
        record.dst_port = dst_port
        record.state = LinkState.UNKNOWN
        reverse = self._links.get((dst_dpid, src_dpid))
        if reverse is not None:
            reverse.state = LinkState.UNKNOWN
        logger.info(
            "[OPTIMIZER] Link ports updated: dpid=%d→dpid=%d "
            "src_port %d→%d  dst_port %d→%d.",
            src_dpid, dst_dpid, old_src, src_port, old_dst, dst_port,
        )

    # ------------------------------------------------------------------
    # Link state management
    # ------------------------------------------------------------------

    def set_link_state(
        self, src_dpid: int, dst_dpid: int, state: LinkState
    ) -> None:
        """
        Set the forwarding-eligibility state of a directed link.

        Args:
            src_dpid: Source DPID.
            dst_dpid: Destination DPID.
            state:    New ``LinkState`` value.

        Raises:
            KeyError: If no link record exists for (src_dpid, dst_dpid).
        """
        _require_positive_int(src_dpid, "src_dpid")
        _require_positive_int(dst_dpid, "dst_dpid")
        _require_link_state(state)
        key = (src_dpid, dst_dpid)
        record = self._links.get(key)
        if record is None:
            raise KeyError(
                f"[OPTIMIZER] set_link_state: no link record for "
                f"dpid={src_dpid}→dpid={dst_dpid}. Add the link first."
            )
        old_state = record.state
        record.state = state
        logger.info(
            "[OPTIMIZER] Link state: dpid=%d→dpid=%d  %s → %s.",
            src_dpid, dst_dpid, old_state.name, state.name,
        )

    def get_link_state(self, src_dpid: int, dst_dpid: int) -> Optional[LinkState]:
        """
        Return the current state of a directed link, or None if not recorded.

        Args:
            src_dpid: Source DPID.
            dst_dpid: Destination DPID.

        Returns:
            ``LinkState`` or None.
        """
        _require_positive_int(src_dpid, "src_dpid")
        _require_positive_int(dst_dpid, "dst_dpid")
        record = self._links.get((src_dpid, dst_dpid))
        return record.state if record is not None else None

    def get_link(self, src_dpid: int, dst_dpid: int) -> Optional[LinkRecord]:
        """
        Return a copy of the link record, or None if not present.

        Returns a copy so that callers cannot modify internal state.

        Args:
            src_dpid: Source DPID.
            dst_dpid: Destination DPID.

        Returns:
            ``LinkRecord`` copy or None.
        """
        _require_positive_int(src_dpid, "src_dpid")
        _require_positive_int(dst_dpid, "dst_dpid")
        record = self._links.get((src_dpid, dst_dpid))
        if record is None:
            return None
        return LinkRecord(
            src_dpid=record.src_dpid,
            src_port=record.src_port,
            dst_dpid=record.dst_dpid,
            dst_port=record.dst_port,
            state=record.state,
        )

    def has_link(self, src_dpid: int, dst_dpid: int) -> bool:
        """Return True if a directed link record exists for (src_dpid, dst_dpid)."""
        _require_positive_int(src_dpid, "src_dpid")
        _require_positive_int(dst_dpid, "dst_dpid")
        return (src_dpid, dst_dpid) in self._links

    # ------------------------------------------------------------------
    # Forwarding snapshot
    # ------------------------------------------------------------------

    def _is_link_eligible(self, rec: LinkRecord) -> bool:
        reverse = self._links.get((rec.dst_dpid, rec.src_dpid))
        return (
            rec.is_forwarding()
            and reverse is not None
            and reverse.is_forwarding()
            and rec.src_port == reverse.dst_port
            and rec.dst_port == reverse.src_port
        )

    def forwarding_port_map(self) -> ForwardingPortMap:
        """
        Return a snapshot of all FORWARDING-eligible directed links.

        The result maps ``(src_dpid, dst_dpid) -> src_output_port`` and is
        directly usable as the ``port_map`` argument to ``RouteManager``.

        Both reciprocal records must be FORWARDING and their port
        mappings must agree. All other links are excluded.

        Returns:
            A fresh ``dict``; modifications do not affect internal state.
        """
        result: ForwardingPortMap = {
            (rec.src_dpid, rec.dst_dpid): rec.src_port
            for rec in self._links.values()
            if self._is_link_eligible(rec)
        }
        logger.debug(
            "[OPTIMIZER] forwarding_port_map(): %d forwarding link(s) of %d total.",
            len(result), len(self._links),
        )
        return result

    def all_links_snapshot(self) -> list[LinkRecord]:
        """
        Return copies of all link records regardless of state.

        Returns:
            List of ``LinkRecord`` copies in unspecified order.
        """
        return [
            LinkRecord(
                src_dpid=rec.src_dpid,
                src_port=rec.src_port,
                dst_dpid=rec.dst_dpid,
                dst_port=rec.dst_port,
                state=rec.state,
            )
            for rec in self._links.values()
        ]

    # ------------------------------------------------------------------
    # Convenience query
    # ------------------------------------------------------------------

    @property
    def link_count(self) -> int:
        """Total number of directed link records (including non-forwarding)."""
        return len(self._links)

    @property
    def forwarding_link_count(self) -> int:
        """Number of directed links eligible at both endpoints."""
        return len(self.forwarding_port_map())


# ---------------------------------------------------------------------------
# Module-level validation helper
# ---------------------------------------------------------------------------

def _require_positive_int(value: int, name: str) -> None:
    """
    Raise ValueError if *value* is not a positive integer.

    Args:
        value: Value to check.
        name:  Parameter name used in the error message.

    Raises:
        ValueError: If value is not an int or is less than 1.
    """
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(
            f"[OPTIMIZER] {name} must be a positive integer, got {value!r}."
        )


def _require_link_state(state: object) -> None:
    """Reject invalid link states before any mutation."""
    if not isinstance(state, LinkState):
        raise ValueError(f"Expected LinkState, got {state!r}.")
