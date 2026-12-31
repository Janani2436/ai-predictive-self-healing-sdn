"""
routing/path_optimizer.py
WINDOWS-COMPATIBLE

Standalone intelligent routing optimizer for the smart-campus SDN topology.

Builds a NetworkX DiGraph of the seven-switch campus topology and selects
the lowest-cost directed path between any two switches.  The optimizer is
completely independent of Ryu, Mininet and OpenFlow; it can be developed
and unit-tested on Windows.

Directed graph
--------------
Each physical link is represented as two directed edges (u→v and v→u) so
that directional metrics — e.g. the asymmetric utilization observed on the
A1–D1 link (≈96 Mbps outbound, ≈0.55 Mbps inbound at 100 Mbps capacity)
— can be captured and used independently in each direction.

Cost function
-------------
Edge cost combines four metrics using configurable non-negative weights:

    cost = (w_util  * utilization_pct  / 100)
         + (w_delay * min(delay_ms, MAX_DELAY_MS) / MAX_DELAY_MS)
         + (w_loss  * packet_loss_pct  / 100)
         + (w_risk  * congestion_risk)

Each term is bounded to [0, weight].  Delay is clamped to MAX_DELAY_MS
before normalisation so the term remains in [0, w_delay].

Unknown metrics
---------------
Absent or None metric values are treated as genuinely unknown and
assigned a configurable penalty cost (default: half the per-metric
weight).  They are NEVER silently interpreted as zero.

Proposal / confirmation lifecycle
----------------------------------
``best_path()`` evaluates the topology and returns a *proposed* path.  It
does NOT automatically mark the path as installed.  A path becomes the
confirmed installed route only after the caller explicitly calls
``confirm_installed_path()``, which should be called after a successful
OpenFlow flow-rule installation.

Installed-route hysteresis applies only to confirmed installed paths.
Abandoned or failed proposals never influence hysteresis state.

Hold-down timing starts at confirmation time, not evaluation time.

Directional hysteresis
-----------------------
Hysteresis state is keyed by the ordered pair (src, dst).  The A→B state
is entirely independent of the B→A state.  ``reset_hysteresis(src, dst)``
affects only that direction.

RSTP / forwarding eligibility
-------------------------------
When ``eligible_edges`` is supplied, only those directed edges may be used.
An explicitly empty set means no edges are eligible — routing is not
unrestricted in that case.  When ``eligible_edges`` is omitted, the full
graph is used for standalone / testing use.  Live integration must supply
verified forwarding-eligible edges from the topology state module.

RSTP state can change between network sessions; do not hardcode any link
as blocked.

Integration notes
-----------------
- RSTP and actual OpenFlow port availability require Linux integration
  testing (Mininet/OVS/Ryu).
- Actual packet rerouting is performed by the Ryu controller.
  This module only selects paths; it never installs flow rules.
- Confirmation of a path is a caller responsibility after successful
  OpenFlow installation.

Usage
-----
    from routing.path_optimizer import PathOptimizer, LinkMetrics

    optimizer = PathOptimizer()
    result = optimizer.best_path(src=4, dst=7)   # A1 → A4
    # After successful flow installation:
    optimizer.confirm_installed_path(src=4, dst=7, path=result.path)
"""

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import networkx as nx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Campus switch DPIDs (integer node IDs in the graph)
DPID_C1 = 1
DPID_D1 = 2
DPID_D2 = 3
DPID_A1 = 4
DPID_A2 = 5
DPID_A3 = 6
DPID_A4 = 7

SWITCH_NAMES: dict[int, str] = {
    DPID_C1: "C1",
    DPID_D1: "D1",
    DPID_D2: "D2",
    DPID_A1: "A1",
    DPID_A2: "A2",
    DPID_A3: "A3",
    DPID_A4: "A4",
}

# Physical inter-switch links (undirected representation; each becomes two
# directed edges in the DiGraph).
CAMPUS_LINKS: list[tuple[int, int]] = [
    (DPID_A1, DPID_D1),
    (DPID_A2, DPID_D2),
    (DPID_A3, DPID_D1),
    (DPID_A4, DPID_D2),
    (DPID_D1, DPID_C1),
    (DPID_C1, DPID_D2),
    (DPID_D1, DPID_D2),
]

# Normalisation ceiling for delay.  Delay values above this are clamped
# before normalisation so the per-edge cost term stays in [0, w_delay].
MAX_DELAY_MS: float = 1000.0

# Default penalty applied when a metric value is unknown (None).
DEFAULT_UNKNOWN_METRIC_PENALTY: float = 0.5


# ---------------------------------------------------------------------------
# Public data structures
# ---------------------------------------------------------------------------

@dataclass
class LinkMetrics:
    """
    Observed or estimated metrics for a single *directed* link (u → v).

    All numerical fields are optional.  None means the value is genuinely
    unknown.  Do NOT substitute 0 for an unknown measurement; use None.

    ``utilization_pct`` for a directed edge should come from the transmitting
    endpoint's TX utilization for that direction.  The optimizer consumes
    supplied metrics; it does not calculate them from raw OpenFlow counters.

    Attributes:
        utilization_pct: Link utilization as a percentage (0–100).
        delay_ms:        One-way propagation + queuing delay in milliseconds
                         (finite and non-negative).
        packet_loss_pct: Packet loss percentage (0–100).
        congestion_risk: Externally supplied congestion probability (0–1),
                         e.g. from the ML classifier.  Not loaded here.
        is_up:           False if this directed edge is known to be down or
                         otherwise unavailable.
    """

    utilization_pct: Optional[float] = None
    delay_ms: Optional[float] = None
    packet_loss_pct: Optional[float] = None
    congestion_risk: Optional[float] = None
    is_up: bool = True

    def validate(self) -> None:
        """
        Raise ValueError for any out-of-range or non-finite metric value.

        None values pass validation; they represent unknown measurements.
        Boolean values are rejected where floats are expected.

        Raises:
            ValueError: If any provided metric is outside its valid range or
                        is non-finite (NaN, ±infinity).
        """
        def _check_finite(val: Optional[float], name: str) -> None:
            if val is not None and (isinstance(val, bool) or not math.isfinite(val)):
                raise ValueError(
                    f"[OPTIMIZER] {name} must be a finite number or None, "
                    f"got {val!r}."
                )

        _check_finite(self.utilization_pct, "utilization_pct")
        _check_finite(self.delay_ms, "delay_ms")
        _check_finite(self.packet_loss_pct, "packet_loss_pct")
        _check_finite(self.congestion_risk, "congestion_risk")

        if self.utilization_pct is not None and not (0.0 <= self.utilization_pct <= 100.0):
            raise ValueError(
                f"[OPTIMIZER] utilization_pct must be in [0, 100], "
                f"got {self.utilization_pct}."
            )
        if self.delay_ms is not None and self.delay_ms < 0.0:
            raise ValueError(
                f"[OPTIMIZER] delay_ms must be non-negative, got {self.delay_ms}."
            )
        if self.packet_loss_pct is not None and not (0.0 <= self.packet_loss_pct <= 100.0):
            raise ValueError(
                f"[OPTIMIZER] packet_loss_pct must be in [0, 100], "
                f"got {self.packet_loss_pct}."
            )
        if self.congestion_risk is not None and not (0.0 <= self.congestion_risk <= 1.0):
            raise ValueError(
                f"[OPTIMIZER] congestion_risk must be in [0, 1], "
                f"got {self.congestion_risk}."
            )


@dataclass
class CostWeights:
    """
    Non-negative weights controlling the contribution of each metric to
    edge cost.

    Attributes:
        utilization:      Weight for link utilization term.
        delay:            Weight for delay term.
        packet_loss:      Weight for packet-loss term.
        congestion_risk:  Weight for ML-supplied congestion-risk term.
        unknown_penalty:  Fraction of a metric's weight charged when the
                          metric value is unknown (None).  Must be in [0, 1].
    """

    utilization: float = 1.0
    delay: float = 0.5
    packet_loss: float = 2.0
    congestion_risk: float = 1.5
    unknown_penalty: float = DEFAULT_UNKNOWN_METRIC_PENALTY

    def validate(self) -> None:
        """
        Raise ValueError if any weight is negative or non-finite.

        Raises:
            ValueError: If a weight is negative, non-finite, or if
                        unknown_penalty is outside [0, 1].
        """
        for name in ("utilization", "delay", "packet_loss", "congestion_risk",
                     "unknown_penalty"):
            val = getattr(self, name)
            if isinstance(val, bool) or not math.isfinite(val):
                raise ValueError(
                    f"[OPTIMIZER] CostWeights.{name} must be a finite number, "
                    f"got {val!r}."
                )
        for name in ("utilization", "delay", "packet_loss", "congestion_risk"):
            val = getattr(self, name)
            if val < 0.0:
                raise ValueError(
                    f"[OPTIMIZER] CostWeights.{name} must be non-negative, "
                    f"got {val}."
                )
        if not (0.0 <= self.unknown_penalty <= 1.0):
            raise ValueError(
                f"[OPTIMIZER] CostWeights.unknown_penalty must be in [0, 1], "
                f"got {self.unknown_penalty}."
            )


@dataclass
class PathResult:
    """
    Result returned by PathOptimizer.best_path().

    Attributes:
        path:        Ordered list of switch DPIDs from src to dst inclusive.
                     Empty if no path is available.  This is a *proposed*
                     path; it is not automatically confirmed as installed.
        total_cost:  Summed directed edge cost along the path.  Positive
                     infinity if no path is available.
        found:       True if a valid path was found.
        reason:      Human-readable explanation, especially when found=False
                     or hysteresis suppressed a switch.
    """

    path: list[int] = field(default_factory=list)
    total_cost: float = float("inf")
    found: bool = False
    reason: str = ""


# ---------------------------------------------------------------------------
# Optimizer
# ---------------------------------------------------------------------------

class PathOptimizer:
    """
    Maintains a weighted NetworkX DiGraph of the campus topology and selects
    the lowest-cost directed switch-to-switch path.

    The graph models switch-level connectivity only.  Host attachment
    (H1→A1, H2→A2, H3→A3, H4→A4) is documented but not represented as
    graph nodes; callers should map host endpoints to their access switch.

    Proposal / confirmation lifecycle
    ----------------------------------
    ``best_path()`` proposes a path.  Hysteresis for installed-route
    switching is based on the *confirmed* installed path, set via
    ``confirm_installed_path()``.  This separation means an abandoned or
    failed proposal never corrupts the installed-route record.

    Parameters
    ----------
    weights : CostWeights, optional
        Cost function weights.  Default weights favour loss avoidance.
    min_improvement_pct : float
        Minimum percentage by which a candidate path's cost must beat the
        installed path's cost before a route switch is proposed.
        Default 5.0 (5 %).
    hold_down_seconds : float
        Minimum time in seconds between consecutive confirmed installations.
        Default 10.0.
    """

    def __init__(
        self,
        weights: Optional[CostWeights] = None,
        min_improvement_pct: float = 5.0,
        hold_down_seconds: float = 10.0,
    ) -> None:
        """
        Initialise the optimizer and build the campus DiGraph.

        Args:
            weights:              Edge cost weights.
            min_improvement_pct:  Hysteresis improvement threshold (%).
            hold_down_seconds:    Hold-down period in seconds.

        Raises:
            ValueError: If min_improvement_pct or hold_down_seconds is
                        negative or non-finite.
        """
        if isinstance(min_improvement_pct, bool) or not math.isfinite(min_improvement_pct):
            raise ValueError(
                f"[OPTIMIZER] min_improvement_pct must be a finite number, "
                f"got {min_improvement_pct!r}."
            )
        if min_improvement_pct < 0.0:
            raise ValueError(
                f"[OPTIMIZER] min_improvement_pct must be non-negative, "
                f"got {min_improvement_pct}."
            )
        if isinstance(hold_down_seconds, bool) or not math.isfinite(hold_down_seconds):
            raise ValueError(
                f"[OPTIMIZER] hold_down_seconds must be a finite number, "
                f"got {hold_down_seconds!r}."
            )
        if hold_down_seconds < 0.0:
            raise ValueError(
                f"[OPTIMIZER] hold_down_seconds must be non-negative, "
                f"got {hold_down_seconds}."
            )

        self._weights = weights or CostWeights()
        self._weights.validate()

        self._min_improvement_pct = min_improvement_pct
        self._hold_down_seconds = hold_down_seconds

        # --- Confirmed installed-route state, keyed by ordered (src, dst). ---
        # Only populated via confirm_installed_path(); never by best_path().
        self._installed_path: dict[tuple[int, int], list[int]] = {}
        self._installed_cost: dict[tuple[int, int], float] = {}
        self._installed_time: dict[tuple[int, int], Optional[datetime]] = {}

        # --- Per-directed-edge metrics store, keyed by (u, v). ---
        self._link_metrics: dict[tuple[int, int], LinkMetrics] = {}

        self._graph: nx.DiGraph = nx.DiGraph()
        self._build_campus_graph()

        logger.info(
            "[OPTIMIZER] PathOptimizer initialised. "
            "Nodes: %d, Directed edges: %d, "
            "min_improvement=%.1f%%, hold_down=%.1fs.",
            self._graph.number_of_nodes(),
            self._graph.number_of_edges(),
            self._min_improvement_pct,
            self._hold_down_seconds,
        )

    # ------------------------------------------------------------------
    # Graph construction
    # ------------------------------------------------------------------

    def _build_campus_graph(self) -> None:
        """Add all campus switches and both directed edges for each link."""
        for dpid, name in SWITCH_NAMES.items():
            self._graph.add_node(dpid, name=name)

        for u, v in CAMPUS_LINKS:
            self._graph.add_edge(u, v)
            self._graph.add_edge(v, u)
            logger.debug(
                "[OPTIMIZER] Added directed edges %s↔%s.",
                SWITCH_NAMES[u], SWITCH_NAMES[v],
            )

    # ------------------------------------------------------------------
    # Metric management
    # ------------------------------------------------------------------

    def update_link_metrics(self, u: int, v: int, metrics: LinkMetrics) -> None:
        """
        Store or replace observed metrics for the directed edge u → v.

        Only u → v is affected; v → u is unchanged.

        Args:
            u:       Source endpoint DPID.
            v:       Destination endpoint DPID.
            metrics: LinkMetrics instance for this directed edge.

        Raises:
            ValueError: If the directed edge u → v does not exist in the
                        campus graph, or if any metric value is out of range.
        """
        _require_valid_dpid(u, "u")
        _require_valid_dpid(v, "v")
        if not self._graph.has_edge(u, v):
            raise ValueError(
                f"[OPTIMIZER] Directed edge ({u} → {v}) does not exist in "
                f"the campus graph. Known directed edges: "
                f"{list(self._graph.edges())}."
            )
        metrics.validate()
        # Store a copy so external mutation of the passed-in object cannot
        # alter internal state.
        self._link_metrics[(u, v)] = LinkMetrics(
            utilization_pct=metrics.utilization_pct,
            delay_ms=metrics.delay_ms,
            packet_loss_pct=metrics.packet_loss_pct,
            congestion_risk=metrics.congestion_risk,
            is_up=metrics.is_up,
        )
        logger.debug(
            "[OPTIMIZER] Updated metrics for edge %s→%s: %s",
            SWITCH_NAMES.get(u, str(u)),
            SWITCH_NAMES.get(v, str(v)),
            metrics,
        )

    def clear_link_metrics(self, u: int, v: int) -> None:
        """
        Remove stored metrics for the directed edge u → v, reverting it to
        fully unknown.  v → u is not affected.

        Args:
            u: Source endpoint DPID.
            v: Destination endpoint DPID.
        """
        _require_valid_dpid(u, 'u')
        _require_valid_dpid(v, 'v')
        self._link_metrics.pop((u, v), None)

    def _get_metrics(self, u: int, v: int) -> LinkMetrics:
        """Return stored metrics for directed edge u → v, or unknown default."""
        return self._link_metrics.get((u, v), LinkMetrics())

    # ------------------------------------------------------------------
    # Cost calculation
    # ------------------------------------------------------------------

    def _edge_cost(self, u: int, v: int) -> float:
        """
        Compute the directed cost of traversing edge u → v.

        Unknown metric values are charged unknown_penalty * weight, not zero.
        A directed edge that is explicitly marked down (is_up=False) is
        assigned infinite cost.

        Delay is clamped to MAX_DELAY_MS before normalisation so the delay
        contribution is bounded to [0, w_delay].

        Args:
            u: Source switch DPID.
            v: Destination switch DPID.

        Returns:
            Non-negative float edge cost, or +inf if the edge is down.
        """
        m = self._get_metrics(u, v)
        w = self._weights

        if not m.is_up:
            return float("inf")

        def _term(value: Optional[float], normaliser: float, weight: float) -> float:
            if value is None:
                return weight * w.unknown_penalty
            return weight * (value / normaliser)

        # Clamp delay to MAX_DELAY_MS so the normalised term stays in [0, 1].
        delay_clamped = (
            None if m.delay_ms is None
            else min(m.delay_ms, MAX_DELAY_MS)
        )

        cost = (
            _term(m.utilization_pct,  100.0,        w.utilization)
            + _term(delay_clamped,    MAX_DELAY_MS,  w.delay)
            + _term(m.packet_loss_pct, 100.0,        w.packet_loss)
            + _term(m.congestion_risk, 1.0,          w.congestion_risk)
        )
        return cost

    def _path_cost(
        self,
        path: list[int],
        failed_links: Optional[set[tuple[int, int]]] = None,
        unavailable_edges: Optional[set[tuple[int, int]]] = None,
    ) -> float:
        """
        Sum directed edge costs along a path.

        Failed links exclude both directions; unavailable_edges exclude only
        the specified directed edge.

        Args:
            path:              Ordered list of switch DPIDs.
            failed_links:      Set of canonical (smaller, larger) DPID pairs
                               representing physically failed links.
            unavailable_edges: Set of directed (u, v) pairs to exclude.

        Returns:
            Total path cost, or +inf if any edge is failed/unavailable/down.
        """
        failed = failed_links or set()
        unavail = unavailable_edges or set()
        total = 0.0
        for u, v in zip(path[:-1], path[1:]):
            if _canonical(u, v) in failed:
                return float("inf")
            if (u, v) in unavail:
                return float("inf")
            total += self._edge_cost(u, v)
        return total

    # ------------------------------------------------------------------
    # Path selection
    # ------------------------------------------------------------------

    def best_path(
        self,
        src: int,
        dst: int,
        failed_links: Optional[list[tuple[int, int]]] = None,
        evaluation_time: Optional[datetime] = None,
        unavailable_edges: Optional[list[tuple[int, int]]] = None,
        eligible_edges: Optional[list[tuple[int, int]]] = None,
    ) -> PathResult:
        """
        Find the lowest-cost directed path from src to dst and return it as
        a *proposal*.  The returned path is NOT automatically confirmed as
        installed.  Call ``confirm_installed_path()`` after a successful
        OpenFlow installation.

        Hysteresis applies against the confirmed installed path only.

        Args:
            src:               Source switch DPID.
            dst:               Destination switch DPID.
            failed_links:      Physical link failures — each (u, v) pair
                               removes both directions from the working graph.
            evaluation_time:   Timestamp for hold-down comparison.  Defaults
                               to current UTC time.  Pass an explicit value in
                               tests for deterministic behaviour.
            unavailable_edges: Directed edges to exclude in addition to
                               failed_links and is_up=False edges.
            eligible_edges:    When supplied, ONLY these directed edges may
                               be used.  An explicitly empty list means no
                               edges are eligible (routing is not unrestricted
                               when this parameter is provided).  When None,
                               the full graph is used (standalone / test mode).
                               Live integration must supply verified forwarding-
                               eligible edges from topology_state.py.

        Returns:
            PathResult with path, total_cost, found and reason fields.

        Raises:
            ValueError: If src or dst is not a node in the campus graph.
        """
        _require_valid_dpid(src, "src")
        _require_valid_dpid(dst, "dst")

        if src not in self._graph:
            raise ValueError(
                f"[OPTIMIZER] Source node {src} is not in the campus graph. "
                f"Valid DPIDs: {sorted(self._graph.nodes())}."
            )
        if dst not in self._graph:
            raise ValueError(
                f"[OPTIMIZER] Destination node {dst} is not in the campus graph. "
                f"Valid DPIDs: {sorted(self._graph.nodes())}."
            )

        now = evaluation_time or datetime.now(timezone.utc)

        # Build sets for quick membership testing.
        failed_set: set[tuple[int, int]] = set()
        if failed_links:
            for u, v in failed_links:
                failed_set.add(_canonical(u, v))

        unavail_set: set[tuple[int, int]] = set()
        if unavailable_edges:
            for u, v in unavailable_edges:
                unavail_set.add((u, v))

        # Build the working subgraph.
        active_graph = self._graph.copy()
        edges_to_remove: list[tuple[int, int]] = []

        for u, v in list(active_graph.edges()):
            # Physical failures: remove both directions.
            if _canonical(u, v) in failed_set:
                edges_to_remove.append((u, v))
            # Directional is_up=False.
            elif not self._get_metrics(u, v).is_up:
                edges_to_remove.append((u, v))
            # Directional unavailability.
            elif (u, v) in unavail_set:
                edges_to_remove.append((u, v))

        # Forwarding eligibility filter.
        if eligible_edges is not None:
            eligible_set: set[tuple[int, int]] = set(eligible_edges)
            for u, v in list(active_graph.edges()):
                if (u, v) not in edges_to_remove and (u, v) not in eligible_set:
                    edges_to_remove.append((u, v))

        active_graph.remove_edges_from(edges_to_remove)

        if src != dst and not nx.has_path(active_graph, src, dst):
            # Do NOT clear installed state here.  A no-path evaluation result
            # does not mean existing OpenFlow rules have been removed.  Only
            # explicit confirm, invalidate or reset operations change the
            # confirmed route identity.
            reason = (
                f"[OPTIMIZER] No path available from "
                f"{SWITCH_NAMES.get(src, str(src))} to "
                f"{SWITCH_NAMES.get(dst, str(dst))}."
            )
            logger.warning(reason)
            return PathResult(path=[], total_cost=float("inf"), found=False, reason=reason)

        # Trivial same-node path.
        if src == dst:
            reason = (
                f"[OPTIMIZER] Trivial path: {SWITCH_NAMES.get(src, str(src))}."
            )
            return PathResult(path=[src], total_cost=0.0, found=True, reason=reason)

        # Find the minimum-cost simple path.
        best: list[int] = []
        best_cost = float("inf")

        for candidate in nx.all_simple_paths(active_graph, src, dst):
            cost = self._path_cost(
                candidate,
                failed_links=failed_set,
                unavailable_edges=unavail_set,
            )
            if cost < best_cost:
                best_cost = cost
                best = list(candidate)

        if not best:
            reason = (
                f"[OPTIMIZER] All paths from "
                f"{SWITCH_NAMES.get(src, str(src))} to "
                f"{SWITCH_NAMES.get(dst, str(dst))} have infinite cost."
            )
            logger.warning(reason)
            return PathResult(path=[], total_cost=float("inf"), found=False, reason=reason)

        # --- Hysteresis against confirmed installed path ---
        key = (src, dst)

        if key not in self._installed_path:
            # No confirmed path installed yet — propose freely.
            reason = (
                f"[OPTIMIZER] Proposed initial path: "
                f"{self._path_names(best)}, cost={best_cost:.4f}. "
                f"Awaiting confirmation."
            )
            logger.info(reason)
            return PathResult(path=list(best), total_cost=best_cost,
                              found=True, reason=reason)

        installed_path = self._installed_path[key]
        installed_cost = self._installed_cost[key]

        # Check whether every edge of the installed path still exists in the
        # active_graph (i.e. is not failed, is_up=False, unavailable, or
        # outside the eligible set).  A path that uses an ineligible edge
        # cannot be retained regardless of cost or hold-down.
        installed_path_eligible = all(
            active_graph.has_edge(u, v)
            for u, v in zip(installed_path[:-1], installed_path[1:])
        )

        if not installed_path_eligible:
            reason = (
                f"[OPTIMIZER] Installed path {self._path_names(installed_path)} "
                f"contains an ineligible edge. Proposing failover: "
                f"{self._path_names(best)}, cost={best_cost:.4f}."
            )
            logger.info(reason)
            return PathResult(path=list(best), total_cost=best_cost,
                              found=True, reason=reason)

        # Recompute cost of installed path with current metrics.
        current_cost = self._path_cost(
            installed_path,
            failed_links=failed_set,
            unavailable_edges=unavail_set,
        )

        # If the installed path is no longer usable, force a failover proposal.
        if current_cost == float("inf"):
            reason = (
                f"[OPTIMIZER] Installed path {self._path_names(installed_path)} "
                f"became unavailable. Proposing failover: "
                f"{self._path_names(best)}, cost={best_cost:.4f}."
            )
            logger.info(reason)
            return PathResult(path=list(best), total_cost=best_cost,
                              found=True, reason=reason)

        # Refresh stored cost to reflect current metrics.
        self._installed_cost[key] = current_cost

        # Same path as installed — confirm it remains optimal.
        if best == installed_path:
            self._installed_cost[key] = best_cost
            reason = (
                f"[OPTIMIZER] Installed path {self._path_names(best)} "
                f"remains optimal, cost={best_cost:.4f}."
            )
            logger.debug(reason)
            return PathResult(path=list(best), total_cost=best_cost,
                              found=True, reason=reason)

        # --- Hysteresis: improvement threshold ---
        if current_cost > 0:
            improvement_pct = (
                (current_cost - best_cost) / current_cost * 100.0
            )
        else:
            improvement_pct = float("inf") if best_cost < current_cost else 0.0

        if improvement_pct < self._min_improvement_pct:
            reason = (
                f"[OPTIMIZER] Candidate path {self._path_names(best)} "
                f"(cost={best_cost:.4f}) offers only {improvement_pct:.1f}% "
                f"improvement over installed path "
                f"{self._path_names(installed_path)} "
                f"(cost={current_cost:.4f}); "
                f"threshold is {self._min_improvement_pct:.1f}%. "
                f"Keeping installed path."
            )
            logger.info(reason)
            return PathResult(
                path=list(installed_path),
                total_cost=current_cost,
                found=True,
                reason=reason,
            )

        # --- Hysteresis: hold-down period ---
        last_install = self._installed_time.get(key)
        if last_install is not None:
            elapsed = (now - last_install).total_seconds()
            if elapsed < self._hold_down_seconds:
                reason = (
                    f"[OPTIMIZER] Hold-down active for "
                    f"{SWITCH_NAMES.get(src, str(src))}→"
                    f"{SWITCH_NAMES.get(dst, str(dst))}: "
                    f"{elapsed:.1f}s elapsed of "
                    f"{self._hold_down_seconds:.1f}s required. "
                    f"Keeping installed path "
                    f"{self._path_names(installed_path)}."
                )
                logger.info(reason)
                return PathResult(
                    path=list(installed_path),
                    total_cost=current_cost,
                    found=True,
                    reason=reason,
                )

        # Improvement and hold-down both satisfied — propose the switch.
        reason = (
            f"[OPTIMIZER] Proposing path switch: {self._path_names(best)}, "
            f"cost={best_cost:.4f} "
            f"(improvement={improvement_pct:.1f}% over "
            f"{self._path_names(installed_path)} "
            f"cost={current_cost:.4f}). Awaiting confirmation."
        )
        logger.info(reason)
        return PathResult(path=list(best), total_cost=best_cost,
                          found=True, reason=reason)

    # ------------------------------------------------------------------
    # Confirmation API
    # ------------------------------------------------------------------

    def confirm_installed_path(
        self,
        src: int,
        dst: int,
        path: list[int],
        installation_time: Optional[datetime] = None,
    ) -> None:
        """
        Record a successfully installed path as the confirmed active route.

        Call this after the Ryu controller has successfully installed the
        corresponding OpenFlow flow rules.  Hold-down timing starts from
        ``installation_time``.

        This module does NOT install flow rules.  Confirmation is a caller
        responsibility.

        Args:
            src:               Source switch DPID (must equal path[0]).
            dst:               Destination switch DPID (must equal path[-1]).
            path:              Ordered list of switch DPIDs, as returned by
                               best_path().  Must start at src, end at dst,
                               and contain only valid DPIDs with no repeats.
            installation_time: Timestamp of successful installation.  Defaults
                               to current UTC time.

        Raises:
            ValueError: If path is invalid (wrong endpoints, unknown DPIDs,
                        repeated switches, or invalid directed edges).
        """
        _require_valid_dpid(src, "src")
        _require_valid_dpid(dst, "dst")
        self._validate_path_for_confirmation(src, dst, path)
        key = (src, dst)
        path_copy = list(path)
        cost = self._path_cost(path_copy)
        now = installation_time or datetime.now(timezone.utc)
        self._installed_path[key] = path_copy
        self._installed_cost[key] = cost
        self._installed_time[key] = now
        logger.info(
            "[OPTIMIZER] Installed path confirmed: %s, cost=%.4f.",
            self._path_names(path_copy), cost,
        )

    def _validate_path_for_confirmation(
        self, src: int, dst: int, path: list[int]
    ) -> None:
        """
        Validate a path before confirming it as installed.

        Raises:
            ValueError: If the path is empty, has wrong endpoints, contains
                        unknown DPIDs, has repeated switches, or contains
                        directed edges that are not in the campus graph.
        """
        if not path:
            raise ValueError("[OPTIMIZER] confirm_installed_path: path is empty.")
        if path[0] != src:
            raise ValueError(
                f"[OPTIMIZER] confirm_installed_path: path[0]={path[0]} "
                f"does not match src={src}."
            )
        if path[-1] != dst:
            raise ValueError(
                f"[OPTIMIZER] confirm_installed_path: path[-1]={path[-1]} "
                f"does not match dst={dst}."
            )
        for dpid in path:
            _require_valid_dpid(dpid, "path node")
            if dpid not in self._graph:
                raise ValueError(
                    f"[OPTIMIZER] confirm_installed_path: DPID {dpid} "
                    f"is not in the campus graph."
                )
        if len(path) != len(set(path)):
            raise ValueError(
                f"[OPTIMIZER] confirm_installed_path: path contains repeated "
                f"switches: {path}."
            )
        for u, v in zip(path[:-1], path[1:]):
            if not self._graph.has_edge(u, v):
                raise ValueError(
                    f"[OPTIMIZER] confirm_installed_path: directed edge "
                    f"({u} → {v}) is not in the campus graph."
                )

    def invalidate_installed_path(self, src: int, dst: int) -> None:
        """
        Remove the confirmed installed path record for (src, dst).

        Call this when the controller reports that the installed route no
        longer exists (e.g. flow expiry, switch reconnection, or explicit
        deletion).

        Args:
            src: Source switch DPID.
            dst: Destination switch DPID.
        """
        _require_valid_dpid(src, 'src')
        _require_valid_dpid(dst, 'dst')
        key = (src, dst)
        removed = self._installed_path.pop(key, None)
        self._installed_cost.pop(key, None)
        self._installed_time.pop(key, None)
        if removed is not None:
            logger.info(
                "[OPTIMIZER] Installed path invalidated for %s→%s.",
                SWITCH_NAMES.get(src, str(src)),
                SWITCH_NAMES.get(dst, str(dst)),
            )

    def get_installed_path(self, src: int, dst: int) -> Optional[list[int]]:
        """
        Return a copy of the confirmed installed path for (src, dst), or None.

        Args:
            src: Source switch DPID.
            dst: Destination switch DPID.

        Returns:
            List of switch DPIDs or None if no confirmed path is recorded.
        """
        _require_valid_dpid(src, 'src')
        _require_valid_dpid(dst, 'dst')
        path = self._installed_path.get((src, dst))
        return list(path) if path is not None else None

    # ------------------------------------------------------------------
    # Installed state management
    # ------------------------------------------------------------------

    def _clear_installed_state(self, src: int, dst: int) -> None:
        """Remove installed-route state for (src, dst) after path loss."""
        key = (src, dst)
        self._installed_path.pop(key, None)
        self._installed_cost.pop(key, None)
        self._installed_time.pop(key, None)

    def reset_hysteresis(self, src: int, dst: int) -> None:
        """
        Explicitly clear installed-route hysteresis state for the ordered
        (src, dst) pair only.

        Only the specified direction is cleared.  The reverse (dst, src)
        state is unaffected.

        Args:
            src: Source switch DPID.
            dst: Destination switch DPID.
        """
        _require_valid_dpid(src, 'src')
        _require_valid_dpid(dst, 'dst')
        self._clear_installed_state(src, dst)
        logger.info(
            "[OPTIMIZER] Hysteresis state cleared for %s→%s.",
            SWITCH_NAMES.get(src, str(src)),
            SWITCH_NAMES.get(dst, str(dst)),
        )

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    def _path_names(self, path: list[int]) -> str:
        """Return a human-readable path string using switch names."""
        return "→".join(SWITCH_NAMES.get(n, str(n)) for n in path)

    def path_names(self, path: list[int]) -> str:
        """
        Return the human-readable switch-name representation of a path.

        Args:
            path: Ordered list of switch DPIDs.

        Returns:
            String such as 'A1→D1→D2→A4'.
        """
        return self._path_names(path)

    def link_cost(self, u: int, v: int) -> float:
        """
        Return the computed directed cost for edge u → v.

        Args:
            u: Source switch DPID.
            v: Destination switch DPID.

        Returns:
            Non-negative float, or +inf if the edge is down.

        Raises:
            ValueError: If the directed edge does not exist.
        """
        _require_valid_dpid(u, "u")
        _require_valid_dpid(v, "v")
        if not self._graph.has_edge(u, v):
            raise ValueError(
                f"[OPTIMIZER] Directed edge ({u} → {v}) does not exist "
                f"in the campus graph."
            )
        return self._edge_cost(u, v)


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

def _canonical(u: int, v: int) -> tuple[int, int]:
    """Return (smaller, larger) DPID pair for physical-link keying."""
    return (u, v) if u < v else (v, u)


def _require_valid_dpid(value: object, name: str) -> None:
    """
    Raise ValueError if *value* is not a plain positive integer DPID.

    Booleans, floats and other non-int types are explicitly rejected even
    when their numeric value would otherwise appear valid (e.g. ``True == 1``
    or ``1.0 == 1``).

    Args:
        value: Candidate DPID value.
        name:  Parameter name used in the error message.

    Raises:
        ValueError: If value is a bool, non-integer or non-positive.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"[OPTIMIZER] {name} must be a positive integer DPID, "
            f"got {value!r} ({type(value).__name__})."
        )
