"""
experiments/dataset_collector.py

LINUX-SIMULATION-REQUIRED

Phase 7 — Real experiment dataset collection.

Combines:
    - Ryu OpenFlow port statistics
    - Mininet end-to-end ping measurements
    - receiver-side iperf3 measurements

No performance values are fabricated.
Unavailable measurements are recorded as -1.
"""

import argparse
import csv
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Any


logger = logging.getLogger(__name__)


PORT_METRICS_COLUMNS = [
    "experiment_id",
    "timestamp",
    "switch",
    "port",
    "tx_bytes",
    "rx_bytes",
    "tx_throughput_mbps",
    "rx_throughput_mbps",
    "utilization_pct",
]

FLOW_MEASUREMENTS_COLUMNS = [
    "experiment_id",
    "scenario",
    "source",
    "destination",
    "measurement_start_time",
    "measurement_end_time",
    "duration_seconds",
    "traffic_rate_mbps",
    "receiver_throughput_mbps",
    "receiver_packet_loss_pct",
    "receiver_jitter_ms",
    "post_scenario_ping_delay_ms",
    "post_scenario_ping_packet_loss_pct",
    "label",
]

# Backward-compatible name for code importing the old constant.
DATASET_COLUMNS = PORT_METRICS_COLUMNS


def create_experiment_id(scenario: str) -> str:
    """Create a UTC timestamped experiment identifier."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"{timestamp}_{scenario}"


def parse_ping_output(output: str) -> tuple[float, float]:
    """
    Parse Linux ping output.

    Returns:
        (delay_ms, packet_loss_pct)
    """
    loss_match = re.search(
        r"(\d+(?:\.\d+)?)%\s*packet loss",
        output,
    )

    rtt_match = re.search(
        r"(?:rtt|round-trip).*=\s*"
        r"([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)\s*ms",
        output,
    )

    if loss_match is None:
        raise ValueError(
            "Could not parse packet loss from ping output"
        )

    if rtt_match is None:
        raise ValueError(
            "Could not parse RTT from ping output"
        )

    return (
        float(rtt_match.group(2)),
        float(loss_match.group(1)),
    )


def measure_ping(
    source: Any,
    destination_ip: str,
    count: int = 5,
) -> dict[str, float]:
    """
    Run ping from a Mininet host to another host.
    """
    if count <= 0:
        raise ValueError(
            "count must be greater than zero"
        )

    output = source.cmd(
        "ping",
        "-c",
        str(count),
        "-W",
        "1",
        destination_ip,
    )

    delay_ms, packet_loss_pct = parse_ping_output(output)

    logger.info(
        "[DATASET] Ping %s -> %s: delay=%.3fms loss=%.3f%%",
        source.name,
        destination_ip,
        delay_ms,
        packet_loss_pct,
    )

    return {
        "delay_ms": delay_ms,
        "packet_loss_pct": packet_loss_pct,
    }


def read_monitoring_rows(
    monitoring_file: str,
    start_time: float,
    end_time: float,
) -> list[dict[str, str]]:
    """
    Read OpenFlow monitoring rows whose timestamps fall inside
    the experiment measurement window.
    """
    if not os.path.exists(monitoring_file):
        raise FileNotFoundError(
            f"Monitoring file not found: {monitoring_file}"
        )

    rows = []

    with open(
        monitoring_file,
        "r",
        newline="",
        encoding="utf-8",
    ) as file:
        reader = csv.DictReader(file)

        for row in reader:
            timestamp_text = row.get("timestamp", "")

            if not timestamp_text:
                continue

            try:
                timestamp = datetime.fromisoformat(
                    timestamp_text
                ).timestamp()
            except ValueError:
                continue

            if start_time <= timestamp <= end_time:
                rows.append(row)

    return rows


def get_receiver_stats(
    traffic_result: dict[str, Any] | None,
) -> dict[str, float]:
    """Extract and validate essential receiver-side iperf3 statistics."""
    if not isinstance(traffic_result, dict):
        raise ValueError("Missing iperf3 traffic result")

    receiver_stats = traffic_result.get("receiver_stats")

    if not isinstance(receiver_stats, dict):
        raise ValueError("Missing receiver-side iperf3 statistics")

    try:
        throughput = float(receiver_stats["throughput_mbps"])
        packet_loss = float(receiver_stats["loss_pct"])
        jitter = float(receiver_stats.get("jitter_ms", -1.0))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "Missing or invalid essential receiver statistics"
        ) from exc

    if not math.isfinite(throughput) or throughput < 0:
        raise ValueError("Invalid receiver throughput")

    if not math.isfinite(packet_loss) or not 0.0 <= packet_loss <= 100.0:
        raise ValueError("Invalid receiver packet-loss percentage")

    if jitter != -1.0 and (not math.isfinite(jitter) or jitter < 0):
        raise ValueError("Invalid receiver jitter")

    return {
        "throughput_mbps": throughput,
        "packet_loss_pct": packet_loss,
        "jitter_ms": jitter,
    }



def build_port_metrics_rows(
    monitoring_rows: list[dict[str, str]],
    experiment_id: str,
) -> list[dict[str, Any]]:
    """Build timestamped port-level observations without flow-level duplication."""
    rows = []

    for monitoring_row in monitoring_rows:
        rows.append({
            "experiment_id": experiment_id,
            "timestamp": monitoring_row["timestamp"],
            "switch": monitoring_row["switch"],
            "port": monitoring_row["port"],
            "tx_bytes": monitoring_row["tx_bytes"],
            "rx_bytes": monitoring_row["rx_bytes"],
            "tx_throughput_mbps": monitoring_row["tx_throughput_mbps"],
            "rx_throughput_mbps": monitoring_row["rx_throughput_mbps"],
            "utilization_pct": monitoring_row["utilization_pct"],
        })

    return rows


def build_flow_measurement_row(
    experiment_id: str,
    scenario: str,
    source: str,
    destination: str,
    measurement_start_time: float,
    measurement_end_time: float,
    traffic_rate_mbps: float,
    receiver_stats: dict[str, float],
    ping_result: dict[str, float],
    label: str,
) -> dict[str, Any]:
    """Build one flow-level record for one actual traffic experiment."""
    if measurement_end_time < measurement_start_time:
        raise ValueError("Invalid flow measurement window")

    return {
        "experiment_id": experiment_id,
        "scenario": scenario,
        "source": source,
        "destination": destination,
        "measurement_start_time": datetime.fromtimestamp(
            measurement_start_time, timezone.utc
        ).isoformat(),
        "measurement_end_time": datetime.fromtimestamp(
            measurement_end_time, timezone.utc
        ).isoformat(),
        "duration_seconds": round(
            measurement_end_time - measurement_start_time, 6
        ),
        "traffic_rate_mbps": traffic_rate_mbps,
        "receiver_throughput_mbps": receiver_stats["throughput_mbps"],
        "receiver_packet_loss_pct": receiver_stats["packet_loss_pct"],
        "receiver_jitter_ms": receiver_stats["jitter_ms"],
        "post_scenario_ping_delay_ms": ping_result["delay_ms"],
        "post_scenario_ping_packet_loss_pct": ping_result["packet_loss_pct"],
        "label": label,
    }


def collect_experiment(
    network: Any,
    scenario: str,
    source: Any,
    destination: Any,
    monitoring_file: str = "logs/monitoring/port_stats.csv",
    output_dir: str = "dataset/raw",
    ping_count: int = 5,
    traffic_result: dict[str, Any] | None = None,
    traffic_rate_mbps: float = -1.0,
    label: str = "NORMAL",
    wait_seconds: float = 1.0,
    measurement_start_time: float | None = None,
    measurement_end_time: float | None = None,
) -> tuple[str, str]:
    """Collect separate port-level and flow-level experiment measurements."""
    del network

    if not scenario.strip():
        raise ValueError("scenario cannot be empty")
    if not label.strip():
        raise ValueError("label cannot be empty")
    if wait_seconds < 0:
        raise ValueError("wait_seconds cannot be negative")
    if measurement_start_time is None or measurement_end_time is None:
        raise ValueError("Actual traffic start_time and end_time are required")
    if measurement_end_time < measurement_start_time:
        raise ValueError(
            "measurement_end_time cannot precede measurement_start_time"
        )

    experiment_id = create_experiment_id(scenario)

    if wait_seconds:
        time.sleep(wait_seconds)

    ping_result = measure_ping(
        source=source,
        destination_ip=destination.IP(),
        count=ping_count,
    )

    monitoring_rows = read_monitoring_rows(
        monitoring_file=monitoring_file,
        start_time=measurement_start_time,
        end_time=measurement_end_time,
    )

    if not monitoring_rows:
        raise RuntimeError(
            "No monitoring samples found inside the experiment window. "
            "Check that Ryu is recording fresh port statistics. "
            "No dataset was saved."
        )

    receiver_stats = get_receiver_stats(traffic_result)

    if traffic_rate_mbps < 0 and traffic_result:
        result_rate = traffic_result.get("rate_mbps")
        if result_rate is not None:
            traffic_rate_mbps = float(result_rate)

    port_rows = build_port_metrics_rows(
        monitoring_rows=monitoring_rows,
        experiment_id=experiment_id,
    )

    flow_row = build_flow_measurement_row(
        experiment_id=experiment_id,
        scenario=scenario,
        source=source.name,
        destination=destination.name,
        measurement_start_time=measurement_start_time,
        measurement_end_time=measurement_end_time,
        traffic_rate_mbps=traffic_rate_mbps,
        receiver_stats=receiver_stats,
        ping_result=ping_result,
        label=label,
    )

    port_csv_file = os.path.join(
        output_dir,
        f"experiment_{experiment_id}_port_metrics.csv",
    )
    flow_csv_file = os.path.join(
        output_dir,
        f"experiment_{experiment_id}_flow_measurements.csv",
    )
    metadata_file = os.path.join(
        output_dir,
        f"experiment_{experiment_id}_meta.json",
    )

    write_dataset(port_csv_file, port_rows)
    write_dataset(
        flow_csv_file,
        [flow_row],
        columns=FLOW_MEASUREMENTS_COLUMNS,
    )

    metadata = {
        "source": "mininet_experiment",
        "experiment_id": experiment_id,
        "date": datetime.now(timezone.utc).isoformat(),
        "topology": "campus",
        "scenario": scenario,
        "controller": "monitoring_controller.py",
        "monitoring_file": monitoring_file,
        "source_host": source.name,
        "destination_host": destination.name,
        "destination_ip": destination.IP(),
        "measurement_start_time": flow_row["measurement_start_time"],
        "measurement_end_time": flow_row["measurement_end_time"],
        "duration_seconds": flow_row["duration_seconds"],
        "ping_count": ping_count,
        "post_scenario_ping_delay_ms": ping_result["delay_ms"],
        "post_scenario_ping_packet_loss_pct": ping_result["packet_loss_pct"],
        "receiver_throughput_mbps": receiver_stats["throughput_mbps"],
        "receiver_packet_loss_pct": receiver_stats["packet_loss_pct"],
        "receiver_jitter_ms": receiver_stats["jitter_ms"],
        "traffic_rate_mbps": traffic_rate_mbps,
        "label": label,
        "monitoring_rows": len(port_rows),
        "flow_measurement_rows": 1,
        "port_metrics_file": port_csv_file,
        "flow_measurements_file": flow_csv_file,
        "queue_length": -1,
        "link_status": -1,
        "feature_availability": {
            "tx_bytes": "Measured from Ryu OpenFlow port statistics",
            "rx_bytes": "Measured from Ryu OpenFlow port statistics",
            "tx_throughput_mbps": "Measured from Ryu OpenFlow port statistics",
            "rx_throughput_mbps": "Measured from Ryu OpenFlow port statistics",
            "utilization_pct": "Measured from Ryu OpenFlow port statistics",
            "receiver_throughput_mbps": "Measured from receiver-side iperf3; -1 means unavailable",
            "receiver_packet_loss_pct": "Measured from receiver-side iperf3; -1 means unavailable",
            "receiver_jitter_ms": "Measured from receiver-side iperf3; -1 means unavailable",
            "post_scenario_ping_delay_ms": "Average ping RTT measured after the traffic scenario",
            "post_scenario_ping_packet_loss_pct": "Ping packet loss measured after the traffic scenario",
            "queue_length": "Not measured; -1 means unavailable",
            "link_status": "Not measured; -1 means unavailable",
        },
        "notes": (
            "Port-level monitoring observations and flow-level measurements "
            "are stored separately. Both files share the experiment_id. "
            "Port rows contain actual OpenFlow monitoring samples inside "
            "the traffic measurement window. The flow CSV contains one "
            "record for this traffic flow. Ping measurements are collected "
            "after the traffic scenario and must not be interpreted as "
            "per-sample time-series latency. Queue length and link status "
            "are not measured and are recorded as -1."
        ),
    }

    write_metadata(metadata_file, metadata)

    return port_csv_file, metadata_file


def write_dataset(
    output_file: str,
    rows: list[dict[str, Any]],
    columns: list[str] = PORT_METRICS_COLUMNS,
) -> None:
    """Write rows using the explicitly selected dataset schema."""
    directory = os.path.dirname(output_file)

    if directory:
        os.makedirs(directory, exist_ok=True)

    with open(
        output_file,
        "w",
        newline="",
        encoding="utf-8",
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=columns,
            extrasaction="raise",
        )
        writer.writeheader()
        writer.writerows(rows)

    logger.info(
        "[DATASET] Wrote %d rows to %s",
        len(rows),
        output_file,
    )


def write_metadata(
    metadata_file: str,
    metadata: dict[str, Any],
) -> None:
    """Write experiment provenance metadata."""
    directory = os.path.dirname(metadata_file)

    if directory:
        os.makedirs(directory, exist_ok=True)

    with open(
        metadata_file,
        "w",
        encoding="utf-8",
    ) as file:
        json.dump(
            metadata,
            file,
            indent=2,
        )

    logger.info(
        "[DATASET] Wrote metadata to %s",
        metadata_file,
    )


def configure_logging() -> None:
    """Configure console logging."""
    logging.basicConfig(
        level=logging.INFO,
        format=(
            "%(asctime)s %(levelname)s "
            "%(name)s: %(message)s"
        ),
    )


def parse_arguments() -> argparse.Namespace:
    """Parse structural command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Collect real Mininet measurements into a Phase 7 "
            "dataset."
        )
    )

    parser.add_argument(
        "--monitoring-file",
        default="logs/monitoring/port_stats.csv",
    )

    parser.add_argument(
        "--output-dir",
        default="dataset/raw",
    )

    parser.add_argument(
        "--scenario",
        default="normal",
    )

    parser.add_argument(
        "--label",
        default="NORMAL",
    )

    parser.add_argument(
        "--ping-count",
        type=int,
        default=5,
    )

    return parser.parse_args()


def main() -> int:
    """
    Dataset collector entry point.

    Direct execution is intentionally not supported because
    an active CampusTopology network and traffic scenario are
    required.
    """
    configure_logging()
    parse_arguments()

    logger.info(
        "[DATASET] Dataset collector module loaded."
    )
    logger.info(
        "[DATASET] An active Mininet experiment is required "
        "for collection."
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
