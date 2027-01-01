"""Ryu-independent lifecycle management for port measurements."""

import logging
import math
from numbers import Real
from typing import Optional

from monitoring.measurement import (
    PortCounterSample,
    PortMeasurement,
    calculate_measurement,
    normalize_dpid,
    normalize_timestamp,
    OFPP_MAX,
)

logger = logging.getLogger(__name__)


class MeasurementTracker:
    """Track cumulative counters and latest validated measurements."""

    def __init__(self, capacity_mbps: float = 100.0):
        if (
            isinstance(capacity_mbps, bool)
            or not isinstance(capacity_mbps, Real)
            or not math.isfinite(capacity_mbps)
            or capacity_mbps <= 0
        ):
            raise ValueError("Capacity must be positive and finite.")

        self.capacity_mbps = float(capacity_mbps)
        self._previous = {}
        self._latest = {}

    def observe(
        self, sample: PortCounterSample
    ) -> Optional[PortMeasurement]:
        """Accept one validated cumulative counter sample."""

        if not isinstance(sample, PortCounterSample):
            raise TypeError("Expected PortCounterSample.")

        key = (sample.dpid, sample.port_no)
        previous = self._previous.get(key)

        if previous is None:
            self._previous[key] = sample
            self._latest.pop(key, None)
            return None

        # Reject duplicate or out-of-order samples.
        if (
            sample.monotonic_time <= previous.monotonic_time
            or sample.timestamp <= previous.timestamp
        ):
            self._latest.pop(key, None)
            logger.warning(
                "[MONITOR] Non-increasing sample: %s", key
            )
            return None

        # A valid current sample becomes the next baseline,
        # including after a counter reset.
        self._previous[key] = sample

        try:
            measurement = calculate_measurement(
                previous,
                sample,
                self.capacity_mbps,
            )
        except ValueError as exc:
            self._latest.pop(key, None)
            logger.warning(
                "[MONITOR] Rejected measurement %s: %s",
                key,
                exc,
            )
            return None

        self._latest[key] = measurement
        return measurement

    def invalidate_port(self, dpid, port_no):
        """Remove both baseline and cached measurement."""

        dpid = normalize_dpid(dpid)

        if (
            isinstance(port_no, bool)
            or not isinstance(port_no, int)
            or not 1 <= port_no < OFPP_MAX
        ):
            raise ValueError("Invalid port number.")

        key = (dpid, port_no)
        self._previous.pop(key, None)
        self._latest.pop(key, None)

    def invalidate_switch(self, dpid):
        """Remove all state associated with a switch."""

        dpid = normalize_dpid(dpid)

        keys = set(self._previous) | set(self._latest)

        for key in keys:
            if key[0] == dpid:
                self._previous.pop(key, None)
                self._latest.pop(key, None)

    def fresh_snapshot(
        self, now, max_age_seconds: float = 30.0
    ) -> list[PortMeasurement]:
        """Return only fresh, validated interval measurements."""

        now = normalize_timestamp(now)

        if (
            isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, Real)
            or not math.isfinite(max_age_seconds)
            or max_age_seconds <= 0
        ):
            raise ValueError("Maximum age must be positive and finite.")

        result = []

        for measurement in self._latest.values():
            try:
                measurement.require_fresh(now, max_age_seconds)
            except ValueError:
                continue

            result.append(measurement)

        return result

    def clear(self):
        """Remove all stored counter and measurement state."""

        self._previous.clear()
        self._latest.clear()
