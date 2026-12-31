"""
routing/route_manager.py
WINDOWS-COMPATIBLE

Converts a switch path produced by PathOptimizer into an ordered sequence
of per-switch forwarding instructions, ready for OpenFlow rule installation.

This module does NOT import Ryu or Mininet and does NOT install flow rules.
Its sole responsibility is to validate a path against a supplied port map
and produce a deterministic, immutable list of ForwardingInstruction objects.

Responsibilities
----------------
- Accept a path (list of switch DPIDs) from PathOptimizer.
- Accept a topology port map supplied externally, mapping
  (source_dpid, neighbor_dpid) -> output_port_number on source_dpid.
- Accept host attachment entries: host_id -> (access_switch_dpid, port_number).
- Validate that every consecutive switch pair in the path has a usable
  port mapping entry.
- Determine ingress port for every switch (from the upstream link, or from
  host attachment at the first switch).
- Determine egress port for every switch (from the downstream link, or from
  host attachment at the last switch).
- Build ForwardingInstruction objects in both forward and reverse directions.
- Reject missing, inconsistent or invalid mappings explicitly.
- Handle unreachable or incomplete paths safely.

What this module does NOT do
-----------------------------
- Install OpenFlow flow rules (pending Linux/Ryu integration).
- Discover topology or port numbers autonomously.
- Verify RSTP forwarding state (requires OVS on Linux).
- Claim successful packet rerouting or self-healing.

Integration notes
-----------------
Port maps and host attachment tables are supplied by the caller.  In a
running system the monitoring controller will discover these dynamically
via OpenFlow port-description replies and LLDP.  On Windows, they are
supplied from unit tests or configuration files.

Usage
-----
    from routing.route_manager import RouteManager, ForwardingInstruction
    from routing.path_optimizer import DPID_A1, DPID_D1, DPID_D2, DPID_A4

    port_map = {
        (DPID_A1, DPID_D1): 2,
        (DPID_D1, DPID_A1): 1,
        (DPID_D1, DPID_D2): 3,
        (DPID_D2, DPID_D1): 3,
        (DPID_D2, DPID_A4): 2,
        (DPID_A4, DPID_D2): 1,
    }
    host_ports = {
        "h1": (DPID_A1, 1),
        "h4": (DPID_A4, 2),
    }

    rm = RouteManager(port_map=port_map, host_ports=host_ports)
    instructions = rm.build_instructions(
        path=[DPID_A1, DPID_D1, DPID_D2, DPID_A4],
        src_host="h1",
        dst_host="h4",
    )
"""

import logging
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# Sentinel value used internally to indicate that a port is not known.
_UNKNOWN_PORT: int = -1


# ---------------------------------------------------------------------------
# Validation helpers (module-level)
# ---------------------------------------------------------------------------


def _require_dpid(value: object, label: str) -> None:
    """
    Raise ValueError if *value* is not a plain positive integer DPID.

    Booleans and floats are explicitly rejected even when their numeric
    value would otherwise appear valid (e.g. ``True == 1`` or ``1.0 == 1``).

    Args:
        value: Candidate DPID value.
        label: Parameter name used in the error message.

    Raises:
        ValueError: If value is a bool, non-integer, or non-positive.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"[OPTIMIZER] {label} must be a positive integer DPID, "
            f"got {value!r} ({type(value).__name__})."
        )


def _require_port(value: object, label: str) -> None:
    """
    Raise ValueError if *value* is not a plain positive integer port number.

    Args:
        value: Candidate port value.
        label: Parameter name used in the error message.

    Raises:
        ValueError: If value is a bool, non-integer, zero, or negative.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"[OPTIMIZER] {label} must be a positive integer port number, "
            f"got {value!r} ({type(value).__name__})."
        )


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ForwardingInstruction:
    """
    A single per-switch forwarding instruction.

    Attributes:
        switch_dpid:  Integer DPID of the switch this instruction targets.
        in_port:      Port number on which traffic enters this switch.
                      None for the first switch when ingress comes from a host
                      and no host-attachment port was supplied.
        out_port:     Port number on which traffic leaves this switch.
        switch_index: Zero-based position of this switch in the path
                      (0 = first / ingress switch).
        is_ingress:   True if this is the first switch on the path.
        is_egress:    True if this is the last switch on the path.
    """

    switch_dpid: int
    in_port: Optional[int]
    out_port: int
    switch_index: int
    is_ingress: bool
    is_egress: bool


@dataclass(frozen=True)
class ForwardingPlan:
    """
    A complete, immutable forwarding plan for one direction of a path.

    Attributes:
        instructions:  Tuple of ForwardingInstruction, one per switch on the
                       path, in traversal order.
        src_host:      Source host identifier (e.g. 'h1'), or None.
        dst_host:      Destination host identifier (e.g. 'h4'), or None.
        path_dpids:    Tuple of switch DPIDs in traversal order.
        direction:     'forward' or 'reverse'.
    """

    instructions: tuple[ForwardingInstruction, ...]
    src_host: Optional[str]
    dst_host: Optional[str]
    path_dpids: tuple[int, ...]
    direction: str


# ---------------------------------------------------------------------------
# Port map type alias
# ---------------------------------------------------------------------------

# Maps (source_dpid, neighbor_dpid) -> output_port_number on source_dpid.
# Both keys must be integer DPIDs; the value is a positive integer port number.
PortMap = dict[tuple[int, int], int]

# Maps host_id (str) -> (access_switch_dpid, port_number_on_that_switch).
HostPortMap = dict[str, tuple[int, int]]


# ---------------------------------------------------------------------------
# RouteManager
# ---------------------------------------------------------------------------


class RouteManager:
    """
    Converts optimizer paths into validated per-switch forwarding instructions.

    Parameters
    ----------
    port_map : PortMap
        Maps (src_dpid, dst_dpid) -> output_port on src_dpid.  Both
        directions of every link must be present independently (i.e. if
        A→B uses port 2 on A, then B→A uses a separate entry for B's port).
    host_ports : HostPortMap, optional
        Maps host identifiers to (access_switch_dpid, port_number).
        Required to determine ingress port at the first switch and egress
        port at the last switch when hosts are attached.
    """

    def __init__(
        self,
        port_map: PortMap,
        host_ports: Optional[HostPortMap] = None,
    ) -> None:
        """
        Initialise the RouteManager.

        Args:
            port_map:   See class docstring.
            host_ports: See class docstring.

        Raises:
            ValueError: If port_map contains non-positive port numbers or
                        non-integer keys/values where integers are expected.
        """
        self._port_map = self._validate_port_map(port_map)
        self._host_ports: HostPortMap = dict(host_ports) if host_ports else {}
        self._validate_host_ports(self._host_ports)
        logger.info(
            "[OPTIMIZER] RouteManager initialised. "
            "Port-map entries: %d, host-attachment entries: %d.",
            len(self._port_map),
            len(self._host_ports),
        )

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_port_map(port_map: PortMap) -> PortMap:
        """
        Validate all entries in the port map.

        Raises:
            ValueError: For boolean or non-integer DPIDs, non-positive or
                        boolean port numbers, or self-loop keys.
        """
        validated: PortMap = {}
        for key, port in port_map.items():
            if not (isinstance(key, tuple) and len(key) == 2):
                raise ValueError(
                    f"[OPTIMIZER] Port-map key {key!r} must be a 2-tuple "
                    f"(src_dpid, dst_dpid)."
                )
            src, dst = key
            # Reject booleans before the int check (bool is a subclass of int).
            if isinstance(src, bool) or not isinstance(src, int) or src < 1:
                raise ValueError(
                    f"[OPTIMIZER] Port-map key {key!r}: DPIDs must be integers."
                )
            if isinstance(dst, bool) or not isinstance(dst, int) or dst < 1:
                raise ValueError(
                    f"[OPTIMIZER] Port-map key {key!r}: DPIDs must be integers."
                )
            if src == dst:
                raise ValueError(
                    f"[OPTIMIZER] Port-map key {key!r}: src and dst DPIDs "
                    f"must differ (self-loops are not valid links)."
                )
            if isinstance(port, bool) or not isinstance(port, int) or port < 1:
                raise ValueError(
                    f"[OPTIMIZER] Port-map entry ({src}, {dst}) -> {port!r}: "
                    f"port number must be a positive integer."
                )
            validated[key] = port
        return validated

    @staticmethod
    def _validate_host_ports(host_ports: HostPortMap) -> None:
        """
        Validate host attachment entries.

        Raises:
            ValueError: For boolean or non-integer DPIDs, or non-positive
                        or boolean port numbers.
        """
        for host_id, (switch_dpid, port) in host_ports.items():
            if isinstance(switch_dpid, bool) or not isinstance(switch_dpid, int) or switch_dpid < 1:
                raise ValueError(
                    f"[OPTIMIZER] Host attachment for '{host_id}': "
                    f"switch_dpid must be an integer, got {switch_dpid!r}."
                )
            if isinstance(port, bool) or not isinstance(port, int) or port < 1:
                raise ValueError(
                    f"[OPTIMIZER] Host attachment for '{host_id}': "
                    f"port must be a positive integer, got {port!r}."
                )

    # ------------------------------------------------------------------
    # Port lookup
    # ------------------------------------------------------------------

    def _lookup_port(self, src_dpid: int, dst_dpid: int) -> int:
        """
        Look up the output port on src_dpid for reaching dst_dpid.

        Args:
            src_dpid: Switch whose port we are querying.
            dst_dpid: Neighbor switch being reached.

        Returns:
            Positive integer port number.

        Raises:
            KeyError: If the (src_dpid, dst_dpid) pair is absent from the map.
        """
        key = (src_dpid, dst_dpid)
        if key not in self._port_map:
            raise KeyError(
                f"[OPTIMIZER] No port-map entry for "
                f"(dpid={src_dpid} → dpid={dst_dpid}). "
                f"The topology port map is incomplete or the link is unavailable."
            )
        return self._port_map[key]

    def _host_port(self, host_id: str, expected_switch: int) -> Optional[int]:
        """
        Return the port number for a host's attachment to expected_switch.

        Args:
            host_id:         Host identifier string.
            expected_switch: DPID of the switch the host should be attached to.

        Returns:
            Port number, or None if the host is not in the host-port map.

        Raises:
            ValueError: If the host is registered but attached to a different
                        switch than expected_switch.
        """
        if host_id not in self._host_ports:
            return None
        switch_dpid, port = self._host_ports[host_id]
        if switch_dpid != expected_switch:
            raise ValueError(
                f"[OPTIMIZER] Host '{host_id}' is registered as attached to "
                f"switch dpid={switch_dpid}, but the path starts at "
                f"dpid={expected_switch}. "
                f"The host-attachment map is inconsistent with the selected path."
            )
        return port

    # ------------------------------------------------------------------
    # Core builder
    # ------------------------------------------------------------------

    def build_instructions(
        self,
        path: list[int],
        src_host: Optional[str] = None,
        dst_host: Optional[str] = None,
    ) -> ForwardingPlan:
        """
        Build a ForwardingPlan for the forward direction of a path.

        Args:
            path:     Ordered list of switch DPIDs from PathOptimizer.
            src_host: Source host identifier (e.g. 'h1').  Used to find the
                      ingress port at the first switch.  Required.
            dst_host: Destination host identifier (e.g. 'h4').  Used to find
                      the egress port at the last switch.  Required.

        Returns:
            ForwardingPlan with one ForwardingInstruction per switch.

        Raises:
            ValueError: If the path is empty, contains fewer than one switch,
                        or if host attachment is inconsistent.
            KeyError:   If any consecutive switch pair lacks a port-map entry.
        """
        return self._build_plan(path, src_host, dst_host, direction="forward")

    def build_reverse_instructions(
        self,
        path: list[int],
        src_host: Optional[str] = None,
        dst_host: Optional[str] = None,
        *,
        reverse_path: Optional[list[int]] = None,
    ) -> ForwardingPlan:
        """
        Build a ForwardingPlan for the reverse direction of a path.

        When ``reverse_path`` is omitted, the supplied ``path`` is reversed
        internally (legacy behaviour).  When ``reverse_path`` is provided, it
        is used exactly as supplied without any reversal — it must already be
        ordered from the original destination switch to the original source
        switch.  This supports independently optimized return routes from
        PathOptimizer.

        In both cases, the host roles are swapped: ``dst_host`` becomes the
        traffic source and ``src_host`` becomes the traffic destination.

        Args:
            path:         Forward-direction path (used when ``reverse_path``
                          is not supplied).
            src_host:     Original source host (becomes the egress/destination
                          of the reverse plan).
            dst_host:     Original destination host (becomes the
                          ingress/source of the reverse plan).
            reverse_path: Optional independently optimized reverse path,
                          provided by PathOptimizer.  When supplied, ``path``
                          is ignored for routing purposes but the endpoint
                          validation still checks that ``reverse_path[0]``
                          matches the access switch of ``dst_host`` and
                          ``reverse_path[-1]`` matches the access switch of
                          ``src_host``.

        Returns:
            ForwardingPlan for the reverse direction (direction="reverse").

        Raises:
            ValueError: If endpoint switches are inconsistent with host
                        attachment, path is empty, or other safety checks fail.
            KeyError:   If any inter-switch port mapping is missing.
        """
        if reverse_path is not None:
            return self._build_plan(
                reverse_path, dst_host, src_host, direction="reverse"
            )
        return self._build_plan(
            list(reversed(path)), dst_host, src_host, direction="reverse"
        )

    def _build_plan(
        self,
        path: list[int],
        src_host: Optional[str],
        dst_host: Optional[str],
        direction: str,
    ) -> ForwardingPlan:
        """
        Internal plan builder used by both build_instructions and
        build_reverse_instructions.

        Args:
            path:      Ordered list of switch DPIDs in the traversal direction.
            src_host:  Source host in this traversal direction.
            dst_host:  Destination host in this traversal direction.
            direction: 'forward' or 'reverse'.

        Returns:
            ForwardingPlan.

        Raises:
            ValueError: For empty paths, single-node paths without host ports,
                        or inconsistent host attachment.
            KeyError:   For missing port-map entries.
        """
        if not path:
            raise ValueError(
                "[OPTIMIZER] Cannot build forwarding instructions for an empty path. "
                "No path was available between source and destination."
            )

        # Reject non-integer or boolean DPID values in the path.
        for node in path:
            if isinstance(node, bool) or not isinstance(node, int) or node < 1:
                raise ValueError(
                    f"[OPTIMIZER] Path contains invalid DPID {node!r} "
                    f"({type(node).__name__}). DPIDs must be positive integers."
                )

        # Reject paths with repeated switches (cycles).
        if len(path) != len(set(path)):
            raise ValueError(
                f"[OPTIMIZER] Path contains repeated switches: {path}. "
                f"Cyclic paths cannot be used for forwarding."
            )

        if not src_host or self._host_port(src_host, path[0]) is None:
            raise ValueError(
                f"[OPTIMIZER] Source host '{src_host}' has no valid "
                "attachment. Cannot determine ingress port."
            )

        if len(path) == 1:
            # Single-switch path: src and dst are both directly attached to the
            # same switch.  Both host attachment ports must be known.
            switch = path[0]
            in_p = self._host_port(src_host, switch) if src_host else None
            out_p = self._host_port(dst_host, switch) if dst_host else None
            if out_p is None:
                raise ValueError(
                    f"[OPTIMIZER] Single-switch path at dpid={switch}: "
                    f"destination host '{dst_host}' has no port-map entry for "
                    f"this switch. Cannot determine egress port."
                )
            if in_p is not None and in_p == out_p:
                raise ValueError(
                    f"[OPTIMIZER] Single-switch path at dpid={switch}: "
                    f"ingress port ({in_p}) and egress port ({out_p}) are identical. "
                    f"This would create a forwarding loop."
                )
            instruction = ForwardingInstruction(
                switch_dpid=switch,
                in_port=in_p,
                out_port=out_p,
                switch_index=0,
                is_ingress=True,
                is_egress=True,
            )
            return ForwardingPlan(
                instructions=(instruction,),
                src_host=src_host,
                dst_host=dst_host,
                path_dpids=tuple(path),
                direction=direction,
            )

        # --- Multi-switch path ---
        # Validate all inter-switch links up front before building anything.
        self._validate_path_links(path)

        instructions: list[ForwardingInstruction] = []
        last_idx = len(path) - 1

        for idx, switch_dpid in enumerate(path):
            is_ingress = idx == 0
            is_egress = idx == last_idx

            # Determine in_port -------------------------------------------
            if is_ingress:
                # Traffic arrives from the source host.
                in_p: Optional[int] = (
                    self._host_port(src_host, switch_dpid)
                    if src_host
                    else None
                )
            else:
                # Traffic arrives from the previous switch.
                prev_dpid = path[idx - 1]
                in_p = self._lookup_port(switch_dpid, prev_dpid)

            # Determine out_port ------------------------------------------
            if is_egress:
                # Traffic leaves toward the destination host.
                out_p = self._host_port(dst_host, switch_dpid) if dst_host else None
                if out_p is None:
                    raise ValueError(
                        f"[OPTIMIZER] Last switch dpid={switch_dpid}: "
                        f"destination host '{dst_host}' has no port-map entry "
                        f"for this switch. Cannot determine egress port."
                    )
            else:
                # Traffic leaves toward the next switch.
                next_dpid = path[idx + 1]
                out_p = self._lookup_port(switch_dpid, next_dpid)

            # Reject identical ingress and egress ports (would create a loop).
            if in_p is not None and in_p == out_p:
                raise ValueError(
                    f"[OPTIMIZER] Switch dpid={switch_dpid} (index {idx}): "
                    f"ingress port ({in_p}) and egress port ({out_p}) are "
                    f"identical. This would create a forwarding loop."
                )

            instructions.append(ForwardingInstruction(
                switch_dpid=switch_dpid,
                in_port=in_p,
                out_port=out_p,
                switch_index=idx,
                is_ingress=is_ingress,
                is_egress=is_egress,
            ))

            logger.debug(
                "[OPTIMIZER] Instruction[%d] dpid=%d in_port=%s out_port=%d "
                "ingress=%s egress=%s",
                idx, switch_dpid, in_p, out_p, is_ingress, is_egress,
            )

        logger.info(
            "[OPTIMIZER] ForwardingPlan built (%s): %d switches, "
            "src_host=%s dst_host=%s.",
            direction,
            len(instructions),
            src_host,
            dst_host,
        )

        return ForwardingPlan(
            instructions=tuple(instructions),
            src_host=src_host,
            dst_host=dst_host,
            path_dpids=tuple(path),
            direction=direction,
        )

    # ------------------------------------------------------------------
    # Link validation
    # ------------------------------------------------------------------

    def _validate_path_links(self, path: list[int]) -> None:
        """
        Confirm that every consecutive (switch, next_switch) pair in the path
        has an entry in the port map.

        Args:
            path: Ordered list of switch DPIDs.

        Raises:
            KeyError: If any consecutive pair is absent from the port map.
        """
        for idx in range(len(path) - 1):
            src = path[idx]
            dst = path[idx + 1]
            if (src, dst) not in self._port_map:
                raise KeyError(
                    f"[OPTIMIZER] Port-map entry missing for hop "
                    f"dpid={src} → dpid={dst} "
                    f"(hop {idx}→{idx + 1} in path {path}). "
                    f"The topology port map is incomplete for this path."
                )

    # ------------------------------------------------------------------
    # Port map management
    # ------------------------------------------------------------------

    def update_port_map(self, src_dpid: int, dst_dpid: int, port: int) -> None:
        """
        Add or update a single port-map entry.

        Args:
            src_dpid: Source switch DPID (positive integer, not bool).
            dst_dpid: Neighbor switch DPID (positive integer, not bool).
            port:     Output port number on src_dpid (positive integer, not bool).

        Raises:
            ValueError: If port is invalid, DPIDs are invalid, or
                        src_dpid == dst_dpid.
        """
        # Validate before any mutation.
        _require_dpid(src_dpid, "src_dpid")
        _require_dpid(dst_dpid, "dst_dpid")
        if src_dpid == dst_dpid:
            raise ValueError(
                f"[OPTIMIZER] update_port_map: src_dpid and dst_dpid must "
                f"differ (got {src_dpid})."
            )
        _require_port(port, "port")
        self._port_map[(src_dpid, dst_dpid)] = port
        logger.debug(
            "[OPTIMIZER] Port-map updated: dpid=%d → dpid=%d = port %d.",
            src_dpid, dst_dpid, port,
        )

    def remove_port_map_entry(self, src_dpid: int, dst_dpid: int) -> None:
        """
        Remove a port-map entry, e.g. when a link goes down.

        A missing entry is silently ignored.

        Args:
            src_dpid: Source switch DPID.
            dst_dpid: Neighbor switch DPID.
        """
        _require_dpid(src_dpid, 'src_dpid')
        _require_dpid(dst_dpid, 'dst_dpid')
        removed = self._port_map.pop((src_dpid, dst_dpid), None)
        if removed is not None:
            logger.info(
                "[OPTIMIZER] Port-map entry removed: dpid=%d → dpid=%d.",
                src_dpid, dst_dpid,
            )

    def update_host_port(self, host_id: str, switch_dpid: int, port: int) -> None:
        """
        Add or update a host-attachment entry.

        Args:
            host_id:     Host identifier string.
            switch_dpid: DPID of the access switch (positive integer, not bool).
            port:        Port number on that switch (positive integer, not bool).

        Raises:
            ValueError: If switch_dpid or port is invalid.
        """
        # Validate before any mutation.
        _require_dpid(switch_dpid, "switch_dpid")
        _require_port(port, "port")
        self._host_ports[host_id] = (switch_dpid, port)
        logger.debug(
            "[OPTIMIZER] Host-port updated: '%s' → dpid=%d port=%d.",
            host_id, switch_dpid, port,
        )
