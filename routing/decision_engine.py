"""
routing/decision_engine.py
WINDOWS-COMPATIBLE

Dry-run routing decision engine.

Integrates validated PortMeasurement observations, a verified TopologyState
snapshot, a PathOptimizer and a runtime inference object to produce proposed
bidirectional forwarding plans.

This module does NOT install OpenFlow rules. Every result is explicitly
labelled as a dry-run proposal. Actual installation remains a Ryu/Linux
responsibility.

Design constraints
------------------
- Serialized evaluation only. TopologyState must not be mutated concurrently.
- eligible_edges is always passed explicitly to best_path(); None is never
  used as a fallback.
- Metrics are cleared before any validation logic, so stale values cannot
  survive missing observations, early exits or topology changes.
- Missing or invalid measurements leave measurement diagnostic fields as None
  rather than fabricated 0.0. Genuine zero measurements are preserved.
- ML inference scores are retained as diagnostics only. congestion_risk,
  delay_ms and packet_loss_pct are NOT populated in LinkMetrics.
- utilization_pct passed to LinkMetrics uses the capped value (<=100).
- Delay, packet loss and queue length are not fabricated.
- confirm_installed_path(), invalidate_installed_path() and reset_hysteresis()
  are not called during evaluation.

Freshness / synchronization
----------------------------
- require_fresh() is used for per-observation freshness so the full interval
  is validated, not just the endpoint timestamp.
- Synchronization compares sampling-window overlap using datetime arithmetic,
  not floating-point Unix epoch subtraction.
- max_sync_gap_seconds: maximum tolerated difference between the END timestamps
  of the two endpoint observations. This confirms both counters were read in
  approximately the same wall-clock window.

Topology timestamps
-------------------
- topology_valid_from: the earliest time from which the current topology
  state is considered valid. Measurements whose sampling interval started
  before this boundary are rejected.
- topology_verified_at: the timestamp at which the topology was most recently
  confirmed as current (e.g. via LLDP poll or operator verification). The
  topology snapshot is accepted if topology_verified_at is within
  max_topology_age_seconds of evaluation_time, even when topology_valid_from
  is older. This allows a stable topology to remain usable across consecutive
  evaluations without requiring a fresh LLDP scan each time.

Label note
----------
The runtime model classifies the current scenario as NORMAL or CONGESTION
based on experiment-associated training labels. The score is not an
independently validated directional link risk or future congestion probability.

Topology note
-------------
Topology and host attachments are treated as caller-verified. The engine does
not independently verify live RSTP or LLDP state.
"""

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from monitoring.measurement import PortMeasurement, normalize_timestamp
from routing.path_optimizer import (
    CAMPUS_LINKS,
    SWITCH_NAMES,
    LinkMetrics,
    PathOptimizer,
)
from routing.route_manager import ForwardingPlan, RouteManager
from routing.topology_state import TopologyState

logger = logging.getLogger(__name__)

# 64-bit DPID maximum (exclusive). OpenFlow DPIDs are 64-bit unsigned integers.
_MAX_DPID = (1 << 64) - 1

# Reserved OpenFlow port number boundary (OFPP_MAX). Host attachment ports
# must be below this value.
_OFPP_MAX = 0xFFFFFF00

# Valid inference labels.
_VALID_LABELS = frozenset({"NORMAL", "CONGESTION"})

# Directed edges that exist in the campus DiGraph, derived from CAMPUS_LINKS.
_CAMPUS_DIRECTED: frozenset[tuple[int, int]] = frozenset(
    [(u, v) for u, v in CAMPUS_LINKS] + [(v, u) for u, v in CAMPUS_LINKS]
)


# ---------------------------------------------------------------------------
# Output data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EdgeDiagnostic:
    """
    Per-directed-edge measurement and ML classification diagnostics.

    Measurement fields (tx_throughput_mbps, rx_throughput_mbps,
    utilization_pct_raw, utilization_pct_capped) are Optional[float].
    None indicates the value was not available, not that it was zero.
    Genuine zero measurements are represented as 0.0.

    All fields are read-only. Not suitable for flow installation.

    Attributes:
        src_dpid:              Source switch DPID.
        dst_dpid:              Destination switch DPID.
        src_port:              Source output port (from topology).
        tx_throughput_mbps:    A's TX throughput on this edge, or None.
        rx_throughput_mbps:    B's RX throughput (diagnostic cross-check), or None.
        utilization_pct_raw:   Uncapped TX utilization (may exceed 100), or None.
        utilization_pct_capped: Capped utilization passed to optimizer (<=100), or None.
        ml_label:              Inference label ('NORMAL'/'CONGESTION'), or None.
        ml_congestion_score:   Congestion probability from inference, or None.
        ml_degraded:           True when inference was attempted but failed.
        excluded:              True if the edge was excluded from routing.
        exclusion_reason:      Human-readable exclusion reason, or empty string.
    """

    src_dpid: int
    dst_dpid: int
    src_port: int
    tx_throughput_mbps: Optional[float]
    rx_throughput_mbps: Optional[float]
    utilization_pct_raw: Optional[float]
    utilization_pct_capped: Optional[float]
    ml_label: Optional[str]
    ml_congestion_score: Optional[float]
    ml_degraded: bool
    excluded: bool
    exclusion_reason: str


@dataclass(frozen=True)
class DecisionResult:
    """
    Structured output from one dry-run evaluation.

    Clearly marked as a proposal only — no flow rules have been installed.
    """

    success: bool
    reason: str
    evaluation_time: datetime
    src_host: str
    dst_host: str
    forward_path: tuple[int, ...]
    reverse_path: tuple[int, ...]
    forward_plan: Optional[ForwardingPlan]
    reverse_plan: Optional[ForwardingPlan]
    edge_diagnostics: tuple[EdgeDiagnostic, ...]
    is_dry_run: bool = True


def _failed(
    reason: str,
    evaluation_time: datetime,
    src_host: str,
    dst_host: str,
    diagnostics: tuple[EdgeDiagnostic, ...] = (),
) -> DecisionResult:
    return DecisionResult(
        success=False,
        reason=reason,
        evaluation_time=evaluation_time,
        src_host=src_host,
        dst_host=dst_host,
        forward_path=(),
        reverse_path=(),
        forward_plan=None,
        reverse_plan=None,
        edge_diagnostics=diagnostics,
    )


# ---------------------------------------------------------------------------
# Decision engine
# ---------------------------------------------------------------------------


class DecisionEngine:
    """
    Dry-run routing decision engine.

    Parameters
    ----------
    optimizer : PathOptimizer
        Shared instance. Confirmed-installation state is never modified here.
    inference : object
        Duck-typed: must expose predict(**kwargs) returning an object with
        .label (str) and .congestion_score (float). Injected for testability.
    max_age_seconds : float
        Maximum acceptable measurement age in seconds. Default 30.
    max_sync_gap_seconds : float
        Maximum tolerated difference between the END timestamps of the two
        endpoint observations for a directed edge. Both observations must have
        been sampled in approximately the same wall-clock window. Default 10.
    max_topology_age_seconds : float
        Maximum acceptable age of topology_verified_at relative to
        evaluation_time. Default 60.
    """

    def __init__(
        self,
        optimizer: PathOptimizer,
        inference: object,
        max_age_seconds: float = 30.0,
        max_sync_gap_seconds: float = 10.0,
        max_topology_age_seconds: float = 60.0,
    ) -> None:
        if not isinstance(optimizer, PathOptimizer):
            raise TypeError("optimizer must be a PathOptimizer instance.")
        if not hasattr(inference, "predict") or not callable(
            getattr(inference, "predict")
        ):
            raise TypeError("inference must expose a predict() method.")
        if not math.isfinite(max_age_seconds) or max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be a positive finite number.")
        if not math.isfinite(max_sync_gap_seconds) or max_sync_gap_seconds <= 0:
            raise ValueError("max_sync_gap_seconds must be a positive finite number.")
        if not math.isfinite(max_topology_age_seconds) or max_topology_age_seconds <= 0:
            raise ValueError(
                "max_topology_age_seconds must be a positive finite number."
            )
        self._optimizer = optimizer
        self._inference = inference
        self._max_age = max_age_seconds
        self._max_sync_gap = max_sync_gap_seconds
        self._max_topo_age = max_topology_age_seconds

    # ------------------------------------------------------------------
    # Public evaluation method
    # ------------------------------------------------------------------

    def evaluate(
        self,
        *,
        topology: TopologyState,
        host_attachments: dict[str, tuple[int, int]],
        observations: list[PortMeasurement],
        src_host: str,
        dst_host: str,
        evaluation_time: datetime,
        topology_valid_from: datetime,
        topology_verified_at: Optional[datetime] = None,
    ) -> DecisionResult:
        """
        Produce a dry-run bidirectional forwarding proposal.

        Optimizer metrics are cleared unconditionally before any validation
        so stale values cannot survive early returns.

        Confirmed installed-path state in the optimizer is preserved and may
        influence hysteresis proposals, but is never modified here.

        Args:
            topology:               Caller-verified TopologyState snapshot.
            host_attachments:       Mapping host_id -> (access_switch_dpid, port).
            observations:           Fresh PortMeasurement observations.
            src_host:               Source host identifier.
            dst_host:               Destination host identifier.
            evaluation_time:        Timezone-aware UTC evaluation timestamp.
            topology_valid_from:    Earliest time from which this topology state
                                    is valid. Measurements whose sampling interval
                                    started before this boundary are rejected.
            topology_verified_at:   When the topology was most recently confirmed
                                    as current. Defaults to topology_valid_from
                                    when omitted (backward-compatible). The
                                    snapshot is accepted when this is within
                                    max_topology_age_seconds of evaluation_time.

        Returns:
            DecisionResult (always is_dry_run=True).

        Raises:
            TypeError:  If topology is not a TopologyState instance.
            ValueError: If any timestamp lacks timezone info.
        """
        self._clear_all_metrics()

        if not isinstance(topology, TopologyState):
            raise TypeError("topology must be a TopologyState instance.")

        eval_time = normalize_timestamp(evaluation_time)
        topo_from = normalize_timestamp(topology_valid_from)
        topo_verified = (
            normalize_timestamp(topology_verified_at)
            if topology_verified_at is not None
            else topo_from
        )

        # --- Topology timestamp validation ---
        if topo_from > eval_time:
            return _failed(
                "topology_valid_from is in the future.",
                eval_time, src_host, dst_host,
            )
        if topo_verified > eval_time:
            return _failed(
                "topology_verified_at is in the future.",
                eval_time, src_host, dst_host,
            )
        if topo_verified < topo_from:
            return _failed(
                "topology_verified_at predates topology_valid_from.",
                eval_time, src_host, dst_host,
            )
        topo_age = (eval_time - topo_verified).total_seconds()
        if topo_age > self._max_topo_age:
            return _failed(
                "Topology snapshot is stale.",
                eval_time, src_host, dst_host,
            )

        # --- Host attachment validation ---
        host_check = self._validate_host_attachments(
            host_attachments, src_host, dst_host, topology, eval_time,
        )
        if host_check is not None:
            return host_check

        src_dpid, _ = host_attachments[src_host]
        dst_dpid, _ = host_attachments[dst_host]

        # --- Topology snapshot ---
        forwarding_map = topology.forwarding_port_map()
        eligible_edges = list(forwarding_map.keys())

        # --- Build observation index ---
        obs_index = self._index_observations(observations, eval_time, topo_from)

        # --- Apply directional metrics and collect diagnostics ---
        diagnostics, excluded_edges = self._apply_metrics(
            forwarding_map, obs_index, eval_time,
        )

        # --- Eligible edges after excluding those without valid measurements ---
        measurable_eligible = [
            e for e in eligible_edges if e not in excluded_edges
        ]

        # --- Path optimization ---
        fwd_result = self._optimizer.best_path(
            src=src_dpid,
            dst=dst_dpid,
            evaluation_time=eval_time,
            eligible_edges=measurable_eligible,
        )
        rev_result = self._optimizer.best_path(
            src=dst_dpid,
            dst=src_dpid,
            evaluation_time=eval_time,
            eligible_edges=measurable_eligible,
        )

        if not fwd_result.found:
            return _failed(
                f"No forward path from {src_host} to {dst_host}: "
                f"{fwd_result.reason}",
                eval_time, src_host, dst_host,
                tuple(diagnostics),
            )
        if not rev_result.found:
            return _failed(
                f"No reverse path from {dst_host} to {src_host}: "
                f"{rev_result.reason}",
                eval_time, src_host, dst_host,
                tuple(diagnostics),
            )

        # --- Forwarding plans ---
        port_map = dict(forwarding_map)
        host_pm = dict(host_attachments)
        try:
            rm = RouteManager(port_map=port_map, host_ports=host_pm)
            fwd_plan = rm.build_instructions(
                fwd_result.path, src_host=src_host, dst_host=dst_host,
            )
            rev_plan = rm.build_reverse_instructions(
                fwd_result.path,
                src_host=src_host,
                dst_host=dst_host,
                reverse_path=rev_result.path,
            )
        except (KeyError, ValueError) as exc:
            return _failed(
                f"Forwarding plan construction failed: {exc}",
                eval_time, src_host, dst_host,
                tuple(diagnostics),
            )

        return DecisionResult(
            success=True,
            reason="Bidirectional dry-run proposal ready. No flow rules installed.",
            evaluation_time=eval_time,
            src_host=src_host,
            dst_host=dst_host,
            forward_path=tuple(fwd_result.path),
            reverse_path=tuple(rev_result.path),
            forward_plan=fwd_plan,
            reverse_plan=rev_plan,
            edge_diagnostics=tuple(diagnostics),
        )

    # ------------------------------------------------------------------
    # Host attachment validation
    # ------------------------------------------------------------------

    def _validate_host_attachments(
        self,
        host_attachments: dict[str, tuple[int, int]],
        src_host: str,
        dst_host: str,
        topology: TopologyState,
        eval_time: datetime,
    ) -> Optional[DecisionResult]:
        """Validate all supplied host attachment entries. Return failure or None."""

        # Validate all entries for malformed tuples first.
        for host_id, entry in host_attachments.items():
            if not (isinstance(entry, tuple) and len(entry) == 2):
                return _failed(
                    f"Host attachment for '{host_id}' is malformed: {entry!r}.",
                    eval_time, src_host, dst_host,
                )
            dpid, port = entry
            if (
                isinstance(dpid, bool)
                or not isinstance(dpid, int)
                or dpid < 1
                or dpid > _MAX_DPID
            ):
                return _failed(
                    f"Host '{host_id}' has invalid DPID {dpid!r}.",
                    eval_time, src_host, dst_host,
                )
            if (
                isinstance(port, bool)
                or not isinstance(port, int)
                or port < 1
                or port >= _OFPP_MAX
            ):
                return _failed(
                    f"Host '{host_id}' has invalid port {port!r}.",
                    eval_time, src_host, dst_host,
                )
            if not topology.has_switch(dpid):
                return _failed(
                    f"Host '{host_id}' references unregistered switch dpid={dpid}.",
                    eval_time, src_host, dst_host,
                )
            # Reject host attachments to switches not in the campus DiGraph.
            if dpid not in SWITCH_NAMES:
                return _failed(
                    f"Host '{host_id}' references switch dpid={dpid} which is "
                    f"not a supported campus switch.",
                    eval_time, src_host, dst_host,
                )

        # Check src and dst are present.
        for role, host in (("Source", src_host), ("Destination", dst_host)):
            if host not in host_attachments:
                return _failed(
                    f"{role} host '{host}' has no attachment entry.",
                    eval_time, src_host, dst_host,
                )

        # Reject duplicate host attachment ports on the same switch.
        seen: dict[tuple[int, int], str] = {}
        for host_id, (dpid, port) in host_attachments.items():
            key = (dpid, port)
            if key in seen:
                return _failed(
                    f"Hosts '{seen[key]}' and '{host_id}' share the same "
                    f"attachment port (dpid={dpid}, port={port}).",
                    eval_time, src_host, dst_host,
                )
            seen[key] = host_id

        # Reject host ports overlapping any discovered inter-switch port
        # (including blocked/down links — all_links_snapshot covers all states).
        inter_switch_ports: set[tuple[int, int]] = set()
        for rec in topology.all_links_snapshot():
            inter_switch_ports.add((rec.src_dpid, rec.src_port))
            inter_switch_ports.add((rec.dst_dpid, rec.dst_port))

        for host_id, (dpid, port) in host_attachments.items():
            if (dpid, port) in inter_switch_ports:
                return _failed(
                    f"Host '{host_id}' attachment port (dpid={dpid}, port={port}) "
                    f"overlaps a discovered inter-switch port.",
                    eval_time, src_host, dst_host,
                )

        return None

    # ------------------------------------------------------------------
    # Metric management
    # ------------------------------------------------------------------

    def _clear_all_metrics(self) -> None:
        """Clear all directed campus metrics from the optimizer."""
        for u, v in _CAMPUS_DIRECTED:
            self._optimizer.clear_link_metrics(u, v)

    # ------------------------------------------------------------------
    # Observation indexing
    # ------------------------------------------------------------------

    def _index_observations(
        self,
        observations: list[PortMeasurement],
        eval_time: datetime,
        topo_from: datetime,
    ) -> dict[tuple[int, int], PortMeasurement]:
        """
        Index observations by (dpid, port_no), applying validity checks.

        Duplicate detection runs over all observations before freshness
        checks so that input ordering does not affect duplicate rejection.
        Both entries for any duplicated key are discarded regardless of
        their individual validity.

        Returns:
            obs_index mapping (dpid, port_no) -> PortMeasurement for
            entries that pass all checks.
        """
        # --- Pass 1: identify all duplicated keys ---
        seen_keys: dict[tuple[int, int], int] = {}
        for obs in observations:
            key = (obs.dpid, obs.port_no)
            seen_keys[key] = seen_keys.get(key, 0) + 1
        duplicated: set[tuple[int, int]] = {
            k for k, count in seen_keys.items() if count > 1
        }

        index: dict[tuple[int, int], PortMeasurement] = {}

        for obs in observations:
            key = (obs.dpid, obs.port_no)

            # Discard all occurrences of duplicated keys.
            if key in duplicated:
                logger.debug(
                    "[DECISION] Duplicate key dpid=%d port=%d — discarded.",
                    obs.dpid, obs.port_no,
                )
                continue

            # Use require_fresh() to validate the full measurement interval.
            try:
                obs.require_fresh(eval_time, self._max_age)
            except ValueError as exc:
                logger.debug(
                    "[DECISION] Observation dpid=%d port=%d rejected: %s",
                    obs.dpid, obs.port_no, exc,
                )
                continue

            # Interval start must not predate topology validity boundary.
            # Use datetime arithmetic: interval_start = timestamp - interval.
            interval_start = obs.timestamp - timedelta(seconds=obs.interval_seconds)
            if interval_start < topo_from:
                logger.debug(
                    "[DECISION] Observation dpid=%d port=%d interval predates "
                    "topology validity boundary.",
                    obs.dpid, obs.port_no,
                )
                continue

            index[key] = obs

        return index

    # ------------------------------------------------------------------
    # Metric application and diagnostics
    # ------------------------------------------------------------------

    def _apply_metrics(
        self,
        forwarding_map: dict[tuple[int, int], int],
        obs_index: dict[tuple[int, int], PortMeasurement],
        eval_time: datetime,
    ) -> tuple[list[EdgeDiagnostic], set[tuple[int, int]]]:
        """
        For each forwarding-eligible directed edge A→B:
        - Identify A's source port from forwarding_map.
        - Use A's TX throughput and TX utilization (capped) as routing metrics.
        - Use B's RX throughput on the reciprocal port as a diagnostic only.
        - Validate sampling-window overlap between A and B observations.
        - Run inference via src_obs.ml_features() (uses capped utilization).
        - Apply only utilization_pct to LinkMetrics; no delay/loss/risk.

        Unavailable measurement fields are set to None, not 0.0.

        Synchronization: the end timestamps of A and B must be within
        max_sync_gap_seconds. Both observations must cover overlapping
        sampling windows to confirm they represent the same traffic epoch.
        """
        diagnostics: list[EdgeDiagnostic] = []
        excluded: set[tuple[int, int]] = set()

        for (src_dpid, dst_dpid), src_port in forwarding_map.items():

            # Reject edges not in the campus DiGraph.
            if (src_dpid, dst_dpid) not in _CAMPUS_DIRECTED:
                excluded.add((src_dpid, dst_dpid))
                diagnostics.append(EdgeDiagnostic(
                    src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                    tx_throughput_mbps=None, rx_throughput_mbps=None,
                    utilization_pct_raw=None, utilization_pct_capped=None,
                    ml_label=None, ml_congestion_score=None, ml_degraded=False,
                    excluded=True,
                    exclusion_reason="Edge not in campus graph.",
                ))
                continue

            # Reciprocal port for B's observation.
            recip_port = forwarding_map.get((dst_dpid, src_dpid))
            if recip_port is None:
                excluded.add((src_dpid, dst_dpid))
                diagnostics.append(EdgeDiagnostic(
                    src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                    tx_throughput_mbps=None, rx_throughput_mbps=None,
                    utilization_pct_raw=None, utilization_pct_capped=None,
                    ml_label=None, ml_congestion_score=None, ml_degraded=False,
                    excluded=True,
                    exclusion_reason="No reciprocal forwarding entry.",
                ))
                continue

            src_obs = obs_index.get((src_dpid, src_port))
            dst_obs = obs_index.get((dst_dpid, recip_port))

            if src_obs is None:
                excluded.add((src_dpid, dst_dpid))
                diagnostics.append(EdgeDiagnostic(
                    src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                    tx_throughput_mbps=None, rx_throughput_mbps=None,
                    utilization_pct_raw=None, utilization_pct_capped=None,
                    ml_label=None, ml_congestion_score=None, ml_degraded=False,
                    excluded=True,
                    exclusion_reason=(
                        f"Missing observation for source dpid={src_dpid} "
                        f"port={src_port}."
                    ),
                ))
                continue

            if dst_obs is None:
                excluded.add((src_dpid, dst_dpid))
                diagnostics.append(EdgeDiagnostic(
                    src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                    tx_throughput_mbps=src_obs.tx_throughput_mbps,
                    rx_throughput_mbps=None,
                    utilization_pct_raw=src_obs.tx_utilization_pct,
                    utilization_pct_capped=min(100.0, src_obs.tx_utilization_pct),
                    ml_label=None, ml_congestion_score=None, ml_degraded=False,
                    excluded=True,
                    exclusion_reason=(
                        f"Missing reciprocal observation for dpid={dst_dpid} "
                        f"port={recip_port}."
                    ),
                ))
                continue

            # Synchronization: compare end timestamps using datetime subtraction.
            end_gap: timedelta = abs(src_obs.timestamp - dst_obs.timestamp)
            if end_gap.total_seconds() > self._max_sync_gap:
                excluded.add((src_dpid, dst_dpid))
                diagnostics.append(EdgeDiagnostic(
                    src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                    tx_throughput_mbps=src_obs.tx_throughput_mbps,
                    rx_throughput_mbps=dst_obs.rx_throughput_mbps,
                    utilization_pct_raw=src_obs.tx_utilization_pct,
                    utilization_pct_capped=min(100.0, src_obs.tx_utilization_pct),
                    ml_label=None, ml_congestion_score=None, ml_degraded=False,
                    excluded=True,
                    exclusion_reason=(
                        f"Endpoint observations unsynchronized "
                        f"(end-timestamp gap={end_gap.total_seconds():.1f}s "
                        f"> {self._max_sync_gap}s)."
                    ),
                ))
                continue

            # Sampling-window overlap check.
            # src window: [src_start, src_end]; dst window: [dst_start, dst_end]
            src_start = src_obs.timestamp - timedelta(seconds=src_obs.interval_seconds)
            dst_start = dst_obs.timestamp - timedelta(seconds=dst_obs.interval_seconds)
            overlap_start = max(src_start, dst_start)
            overlap_end = min(src_obs.timestamp, dst_obs.timestamp)
            start_gap = abs((src_start - dst_start).total_seconds())
            duration_gap = abs(
                src_obs.interval_seconds - dst_obs.interval_seconds
            )

            if (
                overlap_end <= overlap_start
                or start_gap > self._max_sync_gap
                or duration_gap > self._max_sync_gap
            ):
                excluded.add((src_dpid, dst_dpid))
                diagnostics.append(EdgeDiagnostic(
                    src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                    tx_throughput_mbps=src_obs.tx_throughput_mbps,
                    rx_throughput_mbps=dst_obs.rx_throughput_mbps,
                    utilization_pct_raw=src_obs.tx_utilization_pct,
                    utilization_pct_capped=min(100.0, src_obs.tx_utilization_pct),
                    ml_label=None, ml_congestion_score=None, ml_degraded=False,
                    excluded=True,
                    exclusion_reason=(
                        "Endpoint sampling windows do not overlap or are misaligned."
                    ),
                ))
                continue

            # All checks passed — extract metrics.
            tx_mbps = src_obs.tx_throughput_mbps
            rx_mbps = dst_obs.rx_throughput_mbps   # diagnostic only
            util_raw = src_obs.tx_utilization_pct
            util_capped = min(100.0, util_raw)

            # Run inference using src_obs.ml_features() — uses capped utilization.
            ml_label: Optional[str] = None
            ml_score: Optional[float] = None
            ml_degraded = False
            try:
                infer_result = self._inference.predict(**src_obs.ml_features())
                label = infer_result.label
                score = float(infer_result.congestion_score)
                if label not in _VALID_LABELS:
                    raise ValueError(
                        f"Unexpected inference label: {label!r}"
                    )
                if not math.isfinite(score) or score < 0.0 or score > 1.0:
                    raise ValueError(
                        f"Invalid congestion_score: {score!r}"
                    )
                ml_label = label
                ml_score = score
            except Exception as exc:
                ml_degraded = True
                logger.warning(
                    "[DECISION] Inference failed for dpid=%d→%d: %s",
                    src_dpid, dst_dpid, exc,
                )
                # Degraded ML: metrics still applied, score/label stay None.

            # Apply directional metrics to optimizer.
            # Only utilization_pct is populated. delay_ms, packet_loss_pct
            # and congestion_risk are left as None — not fabricated.
            metrics = LinkMetrics(utilization_pct=util_capped)
            try:
                self._optimizer.update_link_metrics(src_dpid, dst_dpid, metrics)
            except ValueError as exc:
                logger.warning(
                    "[DECISION] Could not apply metrics for dpid=%d→%d: %s",
                    src_dpid, dst_dpid, exc,
                )
                excluded.add((src_dpid, dst_dpid))
                diagnostics.append(EdgeDiagnostic(
                    src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                    tx_throughput_mbps=tx_mbps,
                    rx_throughput_mbps=rx_mbps,
                    utilization_pct_raw=util_raw,
                    utilization_pct_capped=util_capped,
                    ml_label=ml_label, ml_congestion_score=ml_score,
                    ml_degraded=ml_degraded,
                    excluded=True,
                    exclusion_reason=f"Metric application failed: {exc}",
                ))
                continue

            diagnostics.append(EdgeDiagnostic(
                src_dpid=src_dpid, dst_dpid=dst_dpid, src_port=src_port,
                tx_throughput_mbps=tx_mbps,
                rx_throughput_mbps=rx_mbps,
                utilization_pct_raw=util_raw,
                utilization_pct_capped=util_capped,
                ml_label=ml_label, ml_congestion_score=ml_score,
                ml_degraded=ml_degraded,
                excluded=False,
                exclusion_reason="",
            ))

        return diagnostics, excluded
