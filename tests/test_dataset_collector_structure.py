import csv
import json
from types import SimpleNamespace

import pytest

from experiments.dataset_collector import (
    PORT_METRICS_COLUMNS,
    FLOW_MEASUREMENTS_COLUMNS,
    DATASET_COLUMNS,
    build_port_metrics_rows,
    build_flow_measurement_row,
    create_experiment_id,
    parse_ping_output,
    write_dataset,
    write_metadata,
    collect_experiment,
)


def test_port_metrics_schema():
    assert DATASET_COLUMNS == PORT_METRICS_COLUMNS
    assert PORT_METRICS_COLUMNS == [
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


def test_flow_measurements_schema():
    assert FLOW_MEASUREMENTS_COLUMNS == [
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


def test_create_experiment_id():
    experiment_id = create_experiment_id("normal")
    assert experiment_id.endswith("_normal")


def test_parse_ping_output():
    output = """
    5 packets transmitted, 5 received, 0% packet loss, time 4004ms
    rtt min/avg/max/mdev = 1.100/2.200/3.300/0.400 ms
    """
    delay_ms, packet_loss_pct = parse_ping_output(output)
    assert delay_ms == 2.2
    assert packet_loss_pct == 0.0


def test_build_port_metrics_rows_preserves_observations():
    monitoring_rows = [
        {
            "timestamp": "2026-11-06T10:00:00+00:00",
            "switch": "0000000000000004",
            "port": "1",
            "tx_bytes": "1000",
            "rx_bytes": "2000",
            "tx_throughput_mbps": "5.0",
            "rx_throughput_mbps": "4.5",
            "utilization_pct": "5.0",
        },
        {
            "timestamp": "2026-11-06T10:00:05+00:00",
            "switch": "0000000000000004",
            "port": "1",
            "tx_bytes": "2000",
            "rx_bytes": "3000",
            "tx_throughput_mbps": "6.0",
            "rx_throughput_mbps": "5.5",
            "utilization_pct": "6.0",
        },
    ]

    rows = build_port_metrics_rows(monitoring_rows, "exp_test")

    assert len(rows) == 2
    assert all(row["experiment_id"] == "exp_test" for row in rows)
    assert rows[0]["tx_bytes"] == "1000"
    assert rows[1]["tx_bytes"] == "2000"
    assert rows[0]["timestamp"] != rows[1]["timestamp"]


def test_build_flow_measurement_row_creates_one_record():
    row = build_flow_measurement_row(
        experiment_id="exp_test",
        scenario="normal_h1_h2",
        source="h1",
        destination="h2",
        measurement_start_time=100.0,
        measurement_end_time=110.0,
        traffic_rate_mbps=5.0,
        receiver_stats={
            "throughput_mbps": 4.9,
            "packet_loss_pct": 0.0,
            "jitter_ms": 0.2,
        },
        ping_result={
            "delay_ms": 2.2,
            "packet_loss_pct": 0.0,
        },
        label="NORMAL",
    )

    assert row["experiment_id"] == "exp_test"
    assert row["duration_seconds"] == 10.0
    assert row["receiver_throughput_mbps"] == 4.9
    assert row["post_scenario_ping_delay_ms"] == 2.2
    assert row["label"] == "NORMAL"


def test_build_flow_measurement_row_rejects_invalid_window():
    with pytest.raises(ValueError, match="Invalid flow measurement window"):
        build_flow_measurement_row(
            experiment_id="exp_test",
            scenario="normal",
            source="h1",
            destination="h2",
            measurement_start_time=110.0,
            measurement_end_time=100.0,
            traffic_rate_mbps=5.0,
            receiver_stats={
                "throughput_mbps": 4.9,
                "packet_loss_pct": 0.0,
                "jitter_ms": 0.2,
            },
            ping_result={
                "delay_ms": 2.2,
                "packet_loss_pct": 0.0,
            },
            label="NORMAL",
        )


def test_write_port_metrics_dataset(tmp_path):
    output_file = tmp_path / "port_metrics.csv"
    row = {
        "experiment_id": "exp_test",
        "timestamp": "2026-11-06T10:00:00+00:00",
        "switch": "0000000000000004",
        "port": "1",
        "tx_bytes": "1000",
        "rx_bytes": "2000",
        "tx_throughput_mbps": "5.0",
        "rx_throughput_mbps": "4.5",
        "utilization_pct": "5.0",
    }

    write_dataset(str(output_file), [row])

    with open(output_file, newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        results = list(reader)

    assert reader.fieldnames == PORT_METRICS_COLUMNS
    assert len(results) == 1
    assert results[0]["experiment_id"] == "exp_test"


def test_write_flow_measurements_dataset(tmp_path):
    output_file = tmp_path / "flow_measurements.csv"
    row = {
        "experiment_id": "exp_test",
        "scenario": "normal_h1_h2",
        "source": "h1",
        "destination": "h2",
        "measurement_start_time": "2026-11-06T10:00:00+00:00",
        "measurement_end_time": "2026-11-06T10:00:10+00:00",
        "duration_seconds": 10.0,
        "traffic_rate_mbps": 5.0,
        "receiver_throughput_mbps": 4.9,
        "receiver_packet_loss_pct": 0.0,
        "receiver_jitter_ms": 0.2,
        "post_scenario_ping_delay_ms": 2.2,
        "post_scenario_ping_packet_loss_pct": 0.0,
        "label": "NORMAL",
    }

    write_dataset(
        str(output_file),
        [row],
        columns=FLOW_MEASUREMENTS_COLUMNS,
    )

    with open(output_file, newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        results = list(reader)

    assert reader.fieldnames == FLOW_MEASUREMENTS_COLUMNS
    assert len(results) == 1
    assert results[0]["experiment_id"] == "exp_test"


def test_write_metadata(tmp_path):
    output_file = tmp_path / "experiment_meta.json"
    metadata = {
        "source": "mininet_experiment",
        "experiment_id": "exp_test",
        "scenario": "normal",
    }

    write_metadata(str(output_file), metadata)

    with open(output_file, encoding="utf-8") as file:
        result = json.load(file)

    assert result["experiment_id"] == "exp_test"


def test_collect_experiment_writes_separate_files(tmp_path, monkeypatch):
    import experiments.dataset_collector as collector

    source = SimpleNamespace(name="h1")
    destination = SimpleNamespace(name="h2", IP=lambda: "10.0.0.2")

    monitoring_rows = [{
        "timestamp": "2026-11-06T10:00:05+00:00",
        "switch": "0000000000000004",
        "port": "1",
        "tx_bytes": "1000",
        "rx_bytes": "2000",
        "tx_throughput_mbps": "5.0",
        "rx_throughput_mbps": "4.5",
        "utilization_pct": "5.0",
    }]

    monkeypatch.setattr(
        collector,
        "read_monitoring_rows",
        lambda **kwargs: monitoring_rows,
    )
    monkeypatch.setattr(
        collector,
        "measure_ping",
        lambda **kwargs: {
            "delay_ms": 2.2,
            "packet_loss_pct": 0.0,
        },
    )

    port_file, metadata_file = collect_experiment(
        network=None,
        scenario="normal_h1_h2",
        source=source,
        destination=destination,
        monitoring_file="unused.csv",
        output_dir=str(tmp_path),
        traffic_result={
            "rate_mbps": 5.0,
            "receiver_stats": {
                "throughput_mbps": 4.9,
                "loss_pct": 0.0,
                "jitter_ms": 0.2,
            },
        },
        traffic_rate_mbps=5.0,
        label="NORMAL",
        wait_seconds=0,
        measurement_start_time=100.0,
        measurement_end_time=110.0,
    )

    flow_file = next(tmp_path.glob("*_flow_measurements.csv"))

    with open(port_file, newline="", encoding="utf-8") as file:
        port_rows = list(csv.DictReader(file))

    with open(flow_file, newline="", encoding="utf-8") as file:
        flow_rows = list(csv.DictReader(file))

    with open(metadata_file, encoding="utf-8") as file:
        metadata = json.load(file)

    assert len(port_rows) == 1
    assert len(flow_rows) == 1
    assert port_rows[0]["experiment_id"] == flow_rows[0]["experiment_id"]
    assert flow_rows[0]["label"] == "NORMAL"
    assert metadata["flow_measurement_rows"] == 1
    assert metadata["port_metrics_file"] == port_file
    assert metadata["flow_measurements_file"] == str(flow_file)


def test_collect_experiment_requires_actual_flow_timestamps():
    with pytest.raises(ValueError, match="Actual traffic start_time and end_time"):
        collect_experiment(
            network=None,
            scenario="normal",
            source=None,
            destination=None,
        )


@pytest.mark.parametrize(
    "stats",
    [
        {"throughput_mbps": 4.9, "loss_pct": 0.0, "jitter_ms": 0.2},
        {"throughput_mbps": 40.0, "loss_pct": 45.5, "jitter_ms": 1.2},
    ],
)
def test_get_receiver_stats_accepts_valid_measurements(stats):
    from experiments.dataset_collector import get_receiver_stats

    result = get_receiver_stats({"receiver_stats": stats})

    assert result["throughput_mbps"] == stats["throughput_mbps"]
    assert result["packet_loss_pct"] == stats["loss_pct"]


@pytest.mark.parametrize(
    "traffic_result",
    [
        None,
        {},
        {"receiver_stats": None},
        {"receiver_stats": {"throughput_mbps": 4.9}},
        {"receiver_stats": {"throughput_mbps": float("nan"), "loss_pct": 0}},
        {"receiver_stats": {"throughput_mbps": 4.9, "loss_pct": 101}},
        {"receiver_stats": {"throughput_mbps": 4.9, "loss_pct": -1}},
        {"receiver_stats": {"throughput_mbps": 4.9, "loss_pct": 0, "jitter_ms": float("inf")}},
    ],
)
def test_get_receiver_stats_rejects_missing_or_invalid_measurements(
    traffic_result,
):
    from experiments.dataset_collector import get_receiver_stats

    with pytest.raises(ValueError):
        get_receiver_stats(traffic_result)
