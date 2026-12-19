"""
routing/path_optimizer.py
WINDOWS-COMPATIBLE

Standalone intelligent routing optimizer for the smart-campus SDN topology.

Builds a NetworkX weighted graph of the seven-switch campus topology and
selects the lowest-cost path between any two switches.  The optimizer is
completely independent of Ryu, Mininet and OpenFlow; it can be developed
and unit-tested on Windows.

Cost function
-------------
Edge cost combines four metrics using configurable non-negative weights:

    cost = (w_util  * normalised_utilization_pct / 100)
         + (w_delay * normalised_delay_ms        / MAX_DELAY_MS)
         + (w_loss  * packet_loss_pct            / 100)
         + (w_risk  * congestion_risk            )

where each normalised term is in [0, 1] and congestion_risk is an
externally supplied value in [0, 1] (e.g. the probability returned by
the ML classifier).

Unknown metrics
---------------
Absent or None metric values are treated as genuinely unknown and
assigned a configurable penalty cost (default: half the per-metric
weight).  They are NEVER silently interpreted as zero.

Hysteresis
----------
A route switch is accepted only when the new path's cost is at least
`min_improvement_pct` percent lower than the current path's cost, AND
the hold-down period (seconds since last switch) has elapsed.  An
explicit `evaluation_time` argument allows deterministic testing
without real-time dependencies.

Integration notes
-----------------
- RSTP and actual OpenFlow port availability require Linux integration
  testing (Mininet/OVS/Ryu).  This module models link availability via
  the `failed_links` argument only; it does not query OVS port state.
- Actual packet rerouting is performed by route_manager.py (Ryu side).
  This module only selects the path; it does not install flow rules.

Usage
-----
    from routing.path_optimizer import PathOptimizer, LinkMetrics

    optimizer = PathOptimizer()
    result = optimizer.best_path(src=4, dst=7)   # A1 → A4
"""

import logging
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

# Campus switch-to-switch links (undirected)
CAMPUS_LINKS: list[tuple[int, int]] = [
    (DPID_A1, DPID_D1),
    (DPID_A2, DPID_D2),
    (DPID_A3, DPID_D1),
    (DPID_A4, DPID_D2),
    (DPID_D1, DPID_C1),
    (DPID_C1, DPID_D2),
    (DPID_D1, DPID_D2),
]

# Normalisation ceiling for delay
MAX_DELAY_MS: float = 1000.0

# Default penalty applied when a metric value is unknown (None).
# Using half-weight treats unknown links as moderately penalised rather
# than either ignored (0) or fully penalised (1).
DEFAULT_UNKNOWN_METRIC_PENALTY: float = 0.5


# ---------------------------------------------------------------------------
# Public data structures
# ---------------------------------------------------------------------------

@dataclass
class LinkMetrics:
    """
    Observed or estimated metrics for a single undirected link.

    All fields are optional.  None means the value is genuinely unknown.
    Do NOT substitute 0 for an unknown measurement; use None.

    Attributes:
        utilization_pct: Link utilization as a percentage (0–100).
        delay_ms:        One-way propagation + queuing delay in milliseconds.
        packet_loss_pct: Packet loss percentage (0–100).
        congestion_risk: Externally supplied probability of congestion (0–1),
                         e.g. from the ML classifier.  Not loaded here.
        is_up:           False if the link is known to be down.
    """

    utilization_pct: Optional[float] = None
    delay_ms: Optional[float] = None
    packet_loss_pct: Optional[float] = None
    congestion_risk: Optional[float] = None
    is_up: bool = True

    def validate(self) -> None:
        """
        Raise ValueError for any out-of-range metric value.

        None values pass validation; they represent unknown measurements.

        Raises:
            ValueError: If any provided metric is outside its valid range.
        """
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
        Raise ValueError if any weight is negative.

        Raises:
            ValueError: If a weight is negative or unknown_penalty is outside [0, 1].
        """
        for name in ("utilization", "delay", "packet_loss", "congestion_risk"):
            val = getattr(self, name)
            if val < 0.0:
                raise ValueError(
                    f"[OPTIMIZER] CostWeights.{name} must be non-negative, got {val}."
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
                     Empty if no path is available.
        total_cost:  Summed edge cost along the path. Positive infinity if
                     no path is available.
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
    Maintains a weighted NetworkX graph of the campus topology and selects
    the lowest-cost switch-to-switch path.

    The graph models switch-level connectivity only.  Host attachment
    (H1→A1, H2→A2, H3→A3, H4→A4) is documented but not represented as
    graph nodes; callers should map host endpoints to their access switch.

    Parameters
    ----------
    weights : CostWeights, optional
        Cost function weights.  Default weights favour loss avoidance.
    min_improvement_pct : float
        Minimum percentage by which a candidate path's cost must beat the
        current path's cost before a route switch is accepted.
        Default 5.0 (5 %).
    hold_down_seconds : float
        Minimum time in seconds between consecutive route switches.
        Default 10.0.
    """

    def __init__(
        self,
        weights: Optional[CostWeights] = None,
        min_improvement_pct: float = 5.0,
        hold_down_seconds: float = 10.0,
    ) -> None:
        """
        Initialise the optimizer and build the campus graph.

        Args:
            weights:              Edge cost weights.
            min_improvement_pct:  Hysteresis improvement threshold (%).
            hold_down_seconds:    Hold-down period in seconds.

        Raises:
            ValueError: If min_improvement_pct or hold_down_seconds is negative.
        """
        if min_improvement_pct < 0.0:
            raise ValueError(
                f"[OPTIMIZER] min_improvement_pct must be non-negative, "
                f"got {min_improvement_pct}."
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

        # Hysteresis state keyed by (src, dst) pair (canonical: src < dst).
        self._current_path: dict[tuple[int, int], list[int]] = {}
        self._current_cost: dict[tuple[int, int], float] = {}
        self._last_switch_time: dict[tuple[int, int], Optional[datetime]] = {}

        # Per-link metrics store, keyed by canonical (u, v) with u < v.
        self._link_metrics: dict[tuple[int, int], LinkMetrics] = {}

        self._graph = nx.Graph()
        self._build_campus_graph()

        logger.info(
            "[OPTIMIZER] PathOptimizer initialised. "
            "Nodes: %d, Edges: %d, min_improvement=%.1f%%, hold_down=%.1fs.",
            self._graph.number_of_nodes(),
            self._graph.number_of_edges(),
            self._min_improvement_pct,
            self._hold_down_seconds,
        )

    # ------------------------------------------------------------------
    # Graph construction
    # ------------------------------------------------------------------

    def _build_campus_graph(self) -> None:
        """Add all campus switches and links to the internal graph."""
        for dpid, name in SWITCH_NAMES.items():
            self._graph.add_node(dpid, name=name)

        for u, v in CAMPUS_LINKS:
            self._graph.add_edge(u, v)
            logger.debug(
                "[OPTIMIZER] Added edge %s-%s.",
                SWITCH_NAMES[u],
                SWITCH_NAMES[v],
            )

    # ------------------------------------------------------------------
    # Metric management
    # ------------------------------------------------------------------

    @staticmethod
    def _canonical(u: int, v: int) -> tuple[int, int]:
        """Return the canonical (smaller, larger) edge key."""
        return (u, v) if u < v else (v, u)

    def update_link_metrics(self, u: int, v: int, metrics: LinkMetrics) -> None:
        """
        Store or replace observed metrics for the link (u, v).

        Args:
            u:       One endpoint DPID.
            v:       Other endpoint DPID.
            metrics: LinkMetrics instance for this link.

        Raises:
            ValueError: If the edge does not exist in the campus graph,
                        or if any metric value is out of range.
        """
        if not self._graph.has_edge(u, v):
            raise ValueError(
                f"[OPTIMIZER] Edge ({u}, {v}) does not exist in the campus graph. "
                f"Known edges: {list(self._graph.edges())}."
            )
        metrics.validate()
        key = self._canonical(u, v)
        self._link_metrics[key] = metrics
        logger.debug(
            "[OPTIMIZER] Updated metrics for edge %s-%s: %s",
            SWITCH_NAMES.get(u, str(u)),
            SWITCH_NAMES.get(v, str(v)),
            metrics,
        )

    def clear_link_metrics(self, u: int, v: int) -> None:
        """
        Remove stored metrics for a link, reverting it to fully unknown.

        Args:
            u: One endpoint DPID.
            v: Other endpoint DPID.
        """
        key = self._canonical(u, v)
        self._link_metrics.pop(key, None)

    def _get_metrics(self, u: int, v: int) -> LinkMetrics:
        """Return stored metrics for (u, v), or a fully-unknown default."""
        return self._link_metrics.get(self._canonical(u, v), LinkMetrics())

    # ------------------------------------------------------------------
    # Cost calculation
    # ------------------------------------------------------------------

    def _edge_cost(self, u: int, v: int) -> float:
        """
        Compute the cost of traversing edge (u, v).

        Unknown metric values are charged unknown_penalty * weight, not zero.
        A link that is explicitly marked down (is_up=False) is assigned
        infinite cost.

        Args:
            u: Source switch DPID.
            v: Destination switch DPID.

        Returns:
            Non-negative float edge cost, or +inf if the link is down.
        """
        m = self._get_metrics(u, v)
        w = self._weights

        if not m.is_up:
            return float("inf")

        def _term(value: Optional[float], normaliser: float, weight: float) -> float:
            if value is None:
                return weight * w.unknown_penalty
            return weight * (value / normaliser)

        cost = (
            _term(m.utilization_pct, 100.0, w.utilization)
            + _term(m.delay_ms,       MAX_DELAY_MS, w.delay)
            + _term(m.packet_loss_pct, 100.0, w.packet_loss)
            + _term(m.congestion_risk, 1.0,   w.congestion_risk)
        )
        return cost

    def _path_cost(
        self,
        path: list[int],
        failed_links: Optional[set[tuple[int, int]]] = None,
    ) -> float:
        """
        Sum edge costs along a path, treating failed links as infinite.

        Args:
            path:         Ordered list of switch DPIDs.
            failed_links: Set of (u, v) pairs (either order) that are failed.

        Returns:
            Total path cost.
        """
        failed = failed_links or set()
        total = 0.0
        for u, v in zip(path[:-1], path[1:]):
            if self._canonical(u, v) in {self._canonical(a, b) for a, b in failed}:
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
    ) -> PathResult:
        """
        Find the lowest-cost path from src to dst, respecting failed links,
        link availability flags, and hysteresis constraints.

        The function evaluates all simple paths between src and dst in the
        graph (with failed links and down-flagged links removed), selects
        the minimum-cost one, and then applies the hysteresis / hold-down
        logic before deciding whether to accept or suppress the switch.

        Args:
            src:             Source switch DPID.
            dst:             Destination switch DPID.
            failed_links:    List of (u, v) DPID pairs to treat as unavailable
                             for this call, in addition to any link whose
                             stored metrics have is_up=False.
            evaluation_time: Timestamp for hold-down comparison.  Defaults to
                             the current UTC time.  Pass an explicit value in
                             tests to get deterministic behaviour.

        Returns:
            PathResult with path, total_cost, found and reason fields.

        Raises:
            ValueError: If src or dst is not a node in the campus graph.
        """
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
        failed_set: set[tuple[int, int]] = set()
        if failed_links:
            for u, v in failed_links:
                failed_set.add(self._canonical(u, v))

        # Build a subgraph excluding failed and explicitly-down links.
        active_graph = self._graph.copy()
        edges_to_remove: list[tuple[int, int]] = []
        for u, v in list(active_graph.edges()):
            if self._canonical(u, v) in failed_set:
                edges_to_remove.append((u, v))
            elif not self._get_metrics(u, v).is_up:
                edges_to_remove.append((u, v))
        active_graph.remove_edges_from(edges_to_remove)

        if not nx.has_path(active_graph, src, dst):
            self._clear_hysteresis_state(src, dst)
            reason = (
                f"[OPTIMIZER] No path available from "
                f"{SWITCH_NAMES.get(src, str(src))} to "
                f"{SWITCH_NAMES.get(dst, str(dst))} "
                f"(failed/down links: {len(failed_set) + len(edges_to_remove)})."
            )
            logger.warning(reason)
            return PathResult(path=[], total_cost=float("inf"), found=False, reason=reason)

        # Evaluate all simple paths and pick the minimum-cost one.
        best: list[int] = []
        best_cost = float("inf")

        for candidate in nx.all_simple_paths(active_graph, src, dst):
            cost = self._path_cost(candidate, failed_links=failed_links)
            if cost < best_cost:
                best_cost = cost
                best = candidate

        if not best:
            reason = (
                f"[OPTIMIZER] All paths from "
                f"{SWITCH_NAMES.get(src, str(src))} to "
                f"{SWITCH_NAMES.get(dst, str(dst))} have infinite cost."
            )
            logger.warning(reason)
            return PathResult(path=[], total_cost=float("inf"), found=False, reason=reason)

        key = self._canonical(src, dst)

        # --- First-time request (no current path stored) ---
        if key not in self._current_path:
            self._accept_path(key, best, best_cost, now)
            reason = (
                f"[OPTIMIZER] Initial path selected: "
                f"{self._path_names(best)}, cost={best_cost:.4f}."
            )
            logger.info(reason)
            return PathResult(path=best, total_cost=best_cost, found=True, reason=reason)

        current_path = self._current_path[key]
        current_cost = self._current_cost[key]
        current_path_still_valid = self._path_cost(current_path, failed_links=failed_links)

        # If current path has become invalid, force a switch.
        if current_path_still_valid == float("inf"):
            self._accept_path(key, best, best_cost, now)
            reason = (
                f"[OPTIMIZER] Current path became unavailable; switched to "
                f"{self._path_names(best)}, cost={best_cost:.4f}."
            )
            logger.info(reason)
            return PathResult(path=best, total_cost=best_cost, found=True, reason=reason)

        # Recalculate current path cost with up-to-date metrics.
        updated_current_cost = current_path_still_valid
        self._current_cost[key] = updated_current_cost

        # Same path as already installed — just refresh cost.
        if best == current_path:
            self._current_cost[key] = best_cost
            reason = (
                f"[OPTIMIZER] Current path {self._path_names(best)} "
                f"remains optimal, cost={best_cost:.4f}."
            )
            logger.debug(reason)
            return PathResult(path=best, total_cost=best_cost, found=True, reason=reason)

        # --- Hysteresis: improvement threshold ---
        if updated_current_cost > 0:
            improvement_pct = (
                (updated_current_cost - best_cost) / updated_current_cost * 100.0
            )
        else:
            improvement_pct = float("inf") if best_cost < updated_current_cost else 0.0

        if improvement_pct < self._min_improvement_pct:
            reason = (
                f"[OPTIMIZER] Candidate path {self._path_names(best)} "
                f"(cost={best_cost:.4f}) offers only {improvement_pct:.1f}% improvement "
                f"over current path {self._path_names(current_path)} "
                f"(cost={updated_current_cost:.4f}); "
                f"threshold is {self._min_improvement_pct:.1f}%. Keeping current path."
            )
            logger.info(reason)
            return PathResult(
                path=current_path,
                total_cost=updated_current_cost,
                found=True,
                reason=reason,
            )

        # --- Hysteresis: hold-down period ---
        last_switch = self._last_switch_time.get(key)
        if last_switch is not None:
            elapsed = (now - last_switch).total_seconds()
            if elapsed < self._hold_down_seconds:
                reason = (
                    f"[OPTIMIZER] Hold-down active for "
                    f"{SWITCH_NAMES.get(src, str(src))}→"
                    f"{SWITCH_NAMES.get(dst, str(dst))}: "
                    f"{elapsed:.1f}s elapsed of {self._hold_down_seconds:.1f}s required. "
                    f"Keeping current path {self._path_names(current_path)}."
                )
                logger.info(reason)
                return PathResult(
                    path=current_path,
                    total_cost=updated_current_cost,
                    found=True,
                    reason=reason,
                )

        # --- Accept the switch ---
        self._accept_path(key, best, best_cost, now)
        reason = (
            f"[OPTIMIZER] Switched path: {self._path_names(best)}, "
            f"cost={best_cost:.4f} "
            f"(improvement={improvement_pct:.1f}% over "
            f"{self._path_names(current_path)} cost={updated_current_cost:.4f})."
        )
        logger.info(reason)
        return PathResult(path=best, total_cost=best_cost, found=True, reason=reason)

    # ------------------------------------------------------------------
    # Hysteresis helpers
    # ------------------------------------------------------------------

    def _accept_path(
        self,
        key: tuple[int, int],
        path: list[int],
        cost: float,
        now: datetime,
    ) -> None:
        """Record a newly accepted path and update hysteresis state."""
        self._current_path[key] = path
        self._current_cost[key] = cost
        self._last_switch_time[key] = now

    def _clear_hysteresis_state(self, src: int, dst: int) -> None:
        """Remove hysteresis state for a src/dst pair (e.g. after path loss)."""
        key = self._canonical(src, dst)
        self._current_path.pop(key, None)
        self._current_cost.pop(key, None)
        self._last_switch_time.pop(key, None)

    def reset_hysteresis(self, src: int, dst: int) -> None:
        """
        Explicitly clear hysteresis state for a (src, dst) pair.

        Useful when the network topology has changed significantly and
        stale hysteresis state should not constrain future selections.

        Args:
            src: Source switch DPID.
            dst: Destination switch DPID.
        """
        self._clear_hysteresis_state(src, dst)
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
        Return the computed cost for a single link.

        Args:
            u: One endpoint DPID.
            v: Other endpoint DPID.

        Returns:
            Non-negative float, or +inf if the link is down.

        Raises:
            ValueError: If the edge does not exist.
        """
        if not self._graph.has_edge(u, v):
            raise ValueError(
                f"[OPTIMIZER] Edge ({u}, {v}) does not exist in the campus graph."
            )
        return self._edge_cost(u, v)
