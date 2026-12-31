"""Validated port measurements independent of Ryu and Mininet."""

from dataclasses import dataclass
from datetime import datetime, timezone
from numbers import Real
import math
import re


MAX_DPID = (1 << 64) - 1
MAX_COUNTER = (1 << 64) - 2
OFPP_MAX = 0xFFFFFF00


def _integer(name, value, minimum, maximum):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(f"Invalid {name}: {value!r}")

    return value


def _number(name, value, positive=False):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be numeric.")

    try:
        value = float(value)
    except OverflowError as exc:
        raise ValueError(f"Invalid {name}.") from exc

    if not math.isfinite(value) or value < 0:
        raise ValueError(f"Invalid {name}: {value!r}")

    if positive and value == 0:
        raise ValueError(f"{name} must be positive.")

    return value


def normalize_dpid(value):
    """Accept integer DPIDs or canonical 16-digit hexadecimal strings."""

    if isinstance(value, str):
        if re.fullmatch(r"[0-9a-fA-F]{16}", value) is None:
            raise ValueError("Expected a 16-digit hexadecimal DPID.")

        value = int(value, 16)

    return _integer("dpid", value, 1, MAX_DPID)


def normalize_timestamp(value):
    """Return a timezone-aware UTC datetime."""

    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError("Invalid timestamp.") from exc

    if not isinstance(value, datetime):
        raise ValueError("Expected datetime or ISO timestamp.")

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")

    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class PortCounterSample:
    """One cumulative counter observation."""

    dpid: int
    port_no: int
    timestamp: datetime
    monotonic_time: float
    tx_bytes: int
    rx_bytes: int

    def __post_init__(self):
        object.__setattr__(
            self, "dpid", normalize_dpid(self.dpid)
        )

        _integer("port_no", self.port_no, 1, OFPP_MAX - 1)

        object.__setattr__(
            self, "timestamp",
            normalize_timestamp(self.timestamp),
        )

        object.__setattr__(
            self, "monotonic_time",
            _number("monotonic_time", self.monotonic_time),
        )

        _integer("tx_bytes", self.tx_bytes, 0, MAX_COUNTER)
        _integer("rx_bytes", self.rx_bytes, 0, MAX_COUNTER)


@dataclass(frozen=True)
class PortMeasurement:
    """Validated interval measurement derived from two samples."""

    timestamp: datetime
    dpid: int
    port_no: int
    interval_seconds: float
    capacity_mbps: float
    tx_bytes: int
    rx_bytes: int
    tx_throughput_mbps: float
    rx_throughput_mbps: float
    tx_utilization_pct: float
    rx_utilization_pct: float

    def __post_init__(self):
        # --- identifiers and timestamp ---
        object.__setattr__(self, "dpid", normalize_dpid(self.dpid))
        _integer("port_no", self.port_no, 1, OFPP_MAX - 1)
        object.__setattr__(
            self, "timestamp", normalize_timestamp(self.timestamp)
        )

        # --- cumulative byte counters ---
        _integer("tx_bytes", self.tx_bytes, 0, MAX_COUNTER)
        _integer("rx_bytes", self.rx_bytes, 0, MAX_COUNTER)

        # --- interval and capacity (strictly positive) ---
        object.__setattr__(
            self,
            "interval_seconds",
            _number("interval_seconds", self.interval_seconds, positive=True),
        )
        object.__setattr__(
            self,
            "capacity_mbps",
            _number("capacity_mbps", self.capacity_mbps, positive=True),
        )

        # --- throughput (finite, non-negative) ---
        object.__setattr__(
            self,
            "tx_throughput_mbps",
            _number("tx_throughput_mbps", self.tx_throughput_mbps),
        )
        object.__setattr__(
            self,
            "rx_throughput_mbps",
            _number("rx_throughput_mbps", self.rx_throughput_mbps),
        )

        # --- utilization (finite, non-negative; uncapped above 100 is valid) ---
        object.__setattr__(
            self,
            "tx_utilization_pct",
            _number("tx_utilization_pct", self.tx_utilization_pct),
        )
        object.__setattr__(
            self,
            "rx_utilization_pct",
            _number("rx_utilization_pct", self.rx_utilization_pct),
        )

        # --- consistency: utilization must equal throughput / capacity * 100 ---
        # Uses relative tolerance 1e-9 and absolute tolerance 1e-9 to allow
        # for harmless IEEE 754 rounding while catching fabricated values.
        capacity = self.capacity_mbps
        for name, mbps, util in (
            ("tx", self.tx_throughput_mbps, self.tx_utilization_pct),
            ("rx", self.rx_throughput_mbps, self.rx_utilization_pct),
        ):
            expected = mbps / capacity * 100.0
            if not math.isclose(util, expected, rel_tol=1e-9, abs_tol=1e-9):
                raise ValueError(
                    f"{name}_utilization_pct ({util!r}) is inconsistent with "
                    f"{name}_throughput_mbps ({mbps!r}) and "
                    f"capacity_mbps ({capacity!r}). "
                    f"Expected {expected!r}."
                )

    @property
    def utilization_pct(self):
        """Legacy capped TX utilization used during ML training."""
        return min(100.0, self.tx_utilization_pct)

    def ml_features(self):
        """Preserve the historical ML feature definitions."""
        return {
            "tx_throughput_mbps": round(
                self.tx_throughput_mbps, 6
            ),
            "rx_throughput_mbps": round(
                self.rx_throughput_mbps, 6
            ),
            "utilization_pct": round(
                self.utilization_pct, 6
            ),
        }

    def csv_row(self):
        """Preserve the existing monitoring CSV schema."""
        features = self.ml_features()

        return [
            self.timestamp.isoformat(),
            f"{self.dpid:016x}",
            self.port_no,
            self.tx_bytes,
            self.rx_bytes,
            features["tx_throughput_mbps"],
            features["rx_throughput_mbps"],
            features["utilization_pct"],
        ]

    def require_fresh(self, now, max_age_seconds):
        """Reject stale, future-dated or excessively long intervals."""
        now = normalize_timestamp(now)

        max_age = _number(
            "max_age_seconds", max_age_seconds, positive=True
        )

        age = (now - self.timestamp).total_seconds()

        if age < 0:
            raise ValueError("Measurement is future-dated.")

        if age > max_age:
            raise ValueError("Measurement is stale.")

        if age + self.interval_seconds > max_age:
            raise ValueError("Measurement interval is too old.")


def calculate_measurement(previous, current, capacity_mbps):
    """Calculate throughput from cumulative byte counter deltas."""

    if not isinstance(previous, PortCounterSample):
        raise ValueError("Invalid previous counter sample.")

    if not isinstance(current, PortCounterSample):
        raise ValueError("Invalid current counter sample.")

    if (previous.dpid, previous.port_no) != (
        current.dpid, current.port_no
    ):
        raise ValueError("Counter samples belong to different ports.")

    capacity = _number(
        "capacity_mbps", capacity_mbps, positive=True
    )

    interval = current.monotonic_time - previous.monotonic_time

    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("Invalid sampling interval.")

    if current.timestamp <= previous.timestamp:
        raise ValueError("Counter timestamps are not increasing.")

    tx_delta = current.tx_bytes - previous.tx_bytes
    rx_delta = current.rx_bytes - previous.rx_bytes

    if tx_delta < 0 or rx_delta < 0:
        raise ValueError("Counter reset or wrap detected.")

    tx_mbps = tx_delta * 8.0 / interval / 1_000_000
    rx_mbps = rx_delta * 8.0 / interval / 1_000_000

    tx_util = tx_mbps / capacity * 100.0
    rx_util = rx_mbps / capacity * 100.0

    if not all(
        math.isfinite(v)
        for v in (tx_mbps, rx_mbps, tx_util, rx_util)
    ):
        raise ValueError("Non-finite calculated measurement.")

    return PortMeasurement(
        timestamp=current.timestamp,
        dpid=current.dpid,
        port_no=current.port_no,
        interval_seconds=interval,
        capacity_mbps=capacity,
        tx_bytes=current.tx_bytes,
        rx_bytes=current.rx_bytes,
        tx_throughput_mbps=tx_mbps,
        rx_throughput_mbps=rx_mbps,
        tx_utilization_pct=tx_util,
        rx_utilization_pct=rx_util,
    )
