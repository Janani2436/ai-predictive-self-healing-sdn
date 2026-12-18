import argparse
import csv
import glob
import json
import os
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW_DIR = os.path.join(ROOT, "dataset", "raw")
OUTPUT_DIR = os.path.join(ROOT, "dataset", "processed")

PORT_COLUMNS = [
    "timestamp",
    "switch",
    "port",
    "tx_bytes",
    "rx_bytes",
    "tx_throughput_mbps",
    "rx_throughput_mbps",
    "utilization_pct",
]

FLOW_COLUMNS = [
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
def load_port_observations():
    groups = defaultdict(list)
    files = sorted(glob.glob(
        os.path.join(RAW_DIR, "*_port_metrics.csv")
    ))

    if len(files) != 16:
        raise ValueError(
            f"Expected 16 port files, found {len(files)}"
        )

    total_rows = 0

    for path in files:
        with open(path, newline="", encoding="utf-8") as file:
            reader = csv.DictReader(file)

            if reader.fieldnames != [
                "experiment_id", "timestamp", "switch", "port",
                "tx_bytes", "rx_bytes", "tx_throughput_mbps",
                "rx_throughput_mbps", "utilization_pct"
            ]:
                raise ValueError(f"Unexpected schema: {path}")

            for row in reader:
                total_rows += 1
                key = (
                    row["timestamp"],
                    row["switch"],
                    row["port"],
                )
                metrics = tuple(row[column] for column in PORT_COLUMNS[3:])
                groups[key].append((row["experiment_id"], metrics, row))

    processed = []

    for key, entries in sorted(groups.items()):
        metric_values = {entry[1] for entry in entries}

        if len(metric_values) != 1:
            raise ValueError(
                f"Conflicting duplicate observations: {key}"
            )

        row = dict(entries[0][2])
        row.pop("experiment_id", None)
        experiment_ids = sorted({entry[0] for entry in entries})

        row["experiment_ids"] = ";".join(experiment_ids)
        row["shared_experiment_count"] = len(experiment_ids)
        processed.append(row)

    return processed, {
        "input_files": len(files),
        "input_rows": total_rows,
        "unique_rows": len(processed),
        "duplicate_rows_removed": total_rows - len(processed),
        "conflicting_groups": 0,
    }
def load_flow_measurements():
    files = sorted(glob.glob(
        os.path.join(RAW_DIR, "*_flow_measurements.csv")
    ))

    if len(files) != 16:
        raise ValueError(
            f"Expected 16 flow files, found {len(files)}"
        )

    rows = []
    experiment_ids = set()

    for path in files:
        with open(path, newline="", encoding="utf-8") as file:
            reader = csv.DictReader(file)

            if reader.fieldnames != FLOW_COLUMNS:
                raise ValueError(
                    f"Unexpected flow schema: {path}"
                )

            file_rows = list(reader)

            if len(file_rows) != 1:
                raise ValueError(
                    f"Expected one flow record: {path}"
                )

            row = file_rows[0]

            if row["experiment_id"] in experiment_ids:
                raise ValueError(
                    f"Duplicate experiment ID: {row['experiment_id']}"
                )

            experiment_ids.add(row["experiment_id"])

            if row["label"] not in ("NORMAL", "CONGESTION"):
                raise ValueError(
                    f"Invalid label: {row['label']}"
                )

            rows.append(row)

    return rows, {
        "input_files": len(files),
        "flow_records": len(rows),
        "unique_experiment_ids": len(experiment_ids),
    }
def validate_port_rows(rows):
    for row in rows:
        datetime.fromisoformat(row["timestamp"])

        for field in (
            "tx_bytes",
            "rx_bytes",
            "tx_throughput_mbps",
            "rx_throughput_mbps",
            "utilization_pct",
        ):
            value = float(row[field])

            if value < 0:
                raise ValueError(
                    f"Invalid {field}: {value}"
                )

        if not row["experiment_ids"]:
            raise ValueError("Missing experiment provenance")


def validate_flow_rows(rows):
    numeric_fields = [
        "duration_seconds",
        "traffic_rate_mbps",
        "receiver_throughput_mbps",
        "receiver_packet_loss_pct",
        "receiver_jitter_ms",
        "post_scenario_ping_delay_ms",
        "post_scenario_ping_packet_loss_pct",
    ]

    for row in rows:
        datetime.fromisoformat(row["measurement_start_time"])
        datetime.fromisoformat(row["measurement_end_time"])

        for field in numeric_fields:
            value = float(row[field])

            if value < -1:
                raise ValueError(
                    f"Invalid {field}: {value}"
                )


def write_csv(path, rows, columns):
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=columns,
            extrasaction="raise",
        )
        writer.writeheader()
        writer.writerows(rows)
def main():
    parser = argparse.ArgumentParser(
        description="Prepare validated November SDN datasets"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting existing processed outputs",
    )
    args = parser.parse_args()

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    port_path = os.path.join(
        OUTPUT_DIR, "processed_port_metrics.csv"
    )
    flow_path = os.path.join(
        OUTPUT_DIR, "processed_flow_measurements.csv"
    )
    manifest_path = os.path.join(
        OUTPUT_DIR, "processing_manifest.json"
    )

    output_paths = [port_path, flow_path, manifest_path]

    if not args.force and any(os.path.exists(p) for p in output_paths):
        raise FileExistsError(
            "Processed output already exists. "
            "Inspect it before using --force."
        )

    port_rows, port_audit = load_port_observations()
    flow_rows, flow_audit = load_flow_measurements()

    validate_port_rows(port_rows)
    validate_flow_rows(flow_rows)

    port_columns = PORT_COLUMNS + [
        "experiment_ids",
        "shared_experiment_count",
    ]

    write_csv(port_path, port_rows, port_columns)
    write_csv(flow_path, flow_rows, FLOW_COLUMNS)

    manifest = {
        "created_utc": datetime.utcnow().isoformat() + "Z",
        "source_directory": "dataset/raw",
        "output_directory": "dataset/processed",
        "port_metrics": port_audit,
        "flow_measurements": flow_audit,
        "validation": {
            "port_rows_validated": len(port_rows),
            "flow_rows_validated": len(flow_rows),
            "conflicting_duplicate_groups": 0,
            "raw_files_modified": False,
        },
        "processing_notes": [
            "Port observations deduplicated by timestamp, switch and port.",
            "All duplicate metric values were required to match.",
            "All associated experiment IDs were retained.",
            "Independent flow records were not deduplicated.",
            "October legacy data was excluded.",
        ],
    }

    with open(manifest_path, "w", encoding="utf-8") as file:
        json.dump(manifest, file, indent=2)

    print("Dataset processing completed.")
    print("Port observations:", len(port_rows))
    print("Flow records:", len(flow_rows))
    print("Duplicate port rows removed:",
          port_audit["duplicate_rows_removed"])
    print("Manifest:", manifest_path)


if __name__ == "__main__":
    main()
