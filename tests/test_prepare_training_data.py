"""
tests/test_prepare_training_data.py
WINDOWS-COMPATIBLE

Unit tests for ml/prepare_training_data.py.

All tests use synthetic in-memory DataFrames or temporary CSV files.
No real experimental data is read; no real output files are written.

SYNTHETIC DATA — do not use for final model evaluation.
"""

import io
import textwrap
from pathlib import Path

import pandas as pd
import pytest

from ml.prepare_training_data import (
    EXPECTED_CONGESTION_PER_GROUP,
    EXPECTED_NORMAL_PER_GROUP,
    FEATURE_COLUMNS,
    HOLDOUT_GROUP,
    SESSION_TO_GROUP,
    assign_group,
    build_experiment_label_map,
    prepare_training_data,
    resolve_label,
    _validate_group_composition,
    _validate_no_leakage,
)


# ---------------------------------------------------------------------------
# Minimal synthetic helpers
# ---------------------------------------------------------------------------

# SYNTHETIC DATA — experiment IDs that mirror the real session prefixes but
# are used only within this test module.

_LABEL_MAP: dict[str, str] = {
    "20261108_163448_normal_h1_h2": "NORMAL",
    "20261108_163452_normal_h3_h4": "NORMAL",
    "20261108_163510_congestion_h1_h4": "CONGESTION",
    "20261108_163514_congestion_h2_h4": "CONGESTION",
    "20261108_173256_normal_h1_h2": "NORMAL",
    "20261108_173301_normal_h3_h4": "NORMAL",
    "20261108_173319_congestion_h1_h4": "CONGESTION",
    "20261108_173323_congestion_h2_h4": "CONGESTION",
    "20261108_180511_normal_h1_h2": "NORMAL",
    "20261108_180515_normal_h3_h4": "NORMAL",
    "20261108_180533_congestion_h1_h4": "CONGESTION",
    "20261108_180537_congestion_h2_h4": "CONGESTION",
    "20261110_034440_normal_h1_h2": "NORMAL",
    "20261110_034444_normal_h3_h4": "NORMAL",
    "20261110_034500_congestion_h1_h4": "CONGESTION",
    "20261110_034504_congestion_h2_h4": "CONGESTION",
}


def _make_port_row(
    experiment_ids: str,
    tx: float = 1.0,
    rx: float = 1.0,
    util: float = 1.0,
    switch: str = "0000000000000001",
    port: int = 1,
    timestamp: str = "2026-11-08T16:34:28.000000+00:00",
) -> dict:
    """Return a single synthetic port observation dict."""
    # SYNTHETIC DATA — values are placeholders, not real network measurements.
    return {
        "timestamp": timestamp,
        "switch": switch,
        "port": port,
        "tx_bytes": 100000,
        "rx_bytes": 100000,
        "tx_throughput_mbps": tx,
        "rx_throughput_mbps": rx,
        "utilization_pct": util,
        "experiment_ids": experiment_ids,
        "shared_experiment_count": experiment_ids.count(";") + 1,
    }


def _build_full_port_df() -> pd.DataFrame:
    """
    Build a 432-row synthetic port DataFrame mirroring the real data structure.

    Each of the 4 groups contributes:
      - 72 NORMAL rows  (2 normal experiment IDs × 36 rows each)
      - 36 CONGESTION rows (1 shared-congestion ID × 36 rows)

    SYNTHETIC DATA — row counts match the real dataset structure but metric
    values are placeholders.
    """
    rows = []

    # Group 1
    for _ in range(36):
        rows.append(_make_port_row("20261108_163448_normal_h1_h2"))
    for _ in range(36):
        rows.append(_make_port_row("20261108_163452_normal_h3_h4"))
    for _ in range(36):
        rows.append(_make_port_row(
            "20261108_163510_congestion_h1_h4;20261108_163514_congestion_h2_h4",
            tx=50.0, rx=50.0, util=80.0,
        ))

    # Group 2
    for _ in range(36):
        rows.append(_make_port_row("20261108_173256_normal_h1_h2"))
    for _ in range(36):
        rows.append(_make_port_row("20261108_173301_normal_h3_h4"))
    for _ in range(36):
        rows.append(_make_port_row(
            "20261108_173319_congestion_h1_h4;20261108_173323_congestion_h2_h4",
            tx=50.0, rx=50.0, util=80.0,
        ))

    # Group 3
    for _ in range(36):
        rows.append(_make_port_row("20261108_180511_normal_h1_h2"))
    for _ in range(36):
        rows.append(_make_port_row("20261108_180515_normal_h3_h4"))
    for _ in range(36):
        rows.append(_make_port_row(
            "20261108_180533_congestion_h1_h4;20261108_180537_congestion_h2_h4",
            tx=50.0, rx=50.0, util=80.0,
        ))

    # Group 4 (holdout)
    for _ in range(36):
        rows.append(_make_port_row("20261110_034440_normal_h1_h2"))
    for _ in range(36):
        rows.append(_make_port_row("20261110_034444_normal_h3_h4"))
    for _ in range(36):
        rows.append(_make_port_row(
            "20261110_034500_congestion_h1_h4;20261110_034504_congestion_h2_h4",
            tx=50.0, rx=50.0, util=80.0,
        ))

    return pd.DataFrame(rows)


def _build_flow_csv_content() -> str:
    """Return minimal flow-measurements CSV content for all 16 experiment IDs."""
    # SYNTHETIC DATA — only experiment_id and label columns are needed.
    lines = ["experiment_id,scenario,source,destination,"
             "measurement_start_time,measurement_end_time,duration_seconds,"
             "traffic_rate_mbps,receiver_throughput_mbps,"
             "receiver_packet_loss_pct,receiver_jitter_ms,"
             "post_scenario_ping_delay_ms,post_scenario_ping_packet_loss_pct,"
             "label"]
    for eid, label in _LABEL_MAP.items():
        scenario = eid.split("_", 2)[2] if "_" in eid else eid
        lines.append(
            f"{eid},{scenario},h1,h2,"
            "2026-11-08T16:34:27+00:00,2026-11-08T16:34:37+00:00,"
            "10.0,5.0,4.97,0.0,0.03,11.0,0.0,"
            f"{label}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# build_experiment_label_map
# ---------------------------------------------------------------------------


def test_build_label_map_loads_all_ids(tmp_path):
    csv_path = tmp_path / "flows.csv"
    csv_path.write_text(_build_flow_csv_content())
    label_map = build_experiment_label_map(csv_path)
    assert len(label_map) == 16


def test_build_label_map_correct_labels(tmp_path):
    csv_path = tmp_path / "flows.csv"
    csv_path.write_text(_build_flow_csv_content())
    label_map = build_experiment_label_map(csv_path)
    assert label_map["20261108_163448_normal_h1_h2"] == "NORMAL"
    assert label_map["20261108_163510_congestion_h1_h4"] == "CONGESTION"


def test_build_label_map_missing_file_raises():
    with pytest.raises(FileNotFoundError, match="Flow measurements CSV not found"):
        build_experiment_label_map(Path("nonexistent/flows.csv"))


def test_build_label_map_invalid_label_raises(tmp_path):
    csv_path = tmp_path / "flows.csv"
    csv_path.write_text(
        "experiment_id,scenario,source,destination,"
        "measurement_start_time,measurement_end_time,duration_seconds,"
        "traffic_rate_mbps,receiver_throughput_mbps,"
        "receiver_packet_loss_pct,receiver_jitter_ms,"
        "post_scenario_ping_delay_ms,post_scenario_ping_packet_loss_pct,"
        "label\n"
        "20261108_163448_normal_h1_h2,normal_h1_h2,h1,h2,"
        "2026-11-08T16:34:27+00:00,2026-11-08T16:34:37+00:00,"
        "10.0,5.0,4.97,0.0,0.03,11.0,0.0,UNKNOWN\n"
    )
    with pytest.raises(ValueError, match="Unexpected label values"):
        build_experiment_label_map(csv_path)


# ---------------------------------------------------------------------------
# resolve_label
# ---------------------------------------------------------------------------


def test_resolve_label_single_normal():
    label = resolve_label("20261108_163448_normal_h1_h2", _LABEL_MAP)
    assert label == "NORMAL"


def test_resolve_label_single_congestion():
    label = resolve_label("20261108_163510_congestion_h1_h4", _LABEL_MAP)
    assert label == "CONGESTION"


def test_resolve_label_shared_congestion_consistent():
    # Both simultaneous congestion flows carry CONGESTION label.
    label = resolve_label(
        "20261108_163510_congestion_h1_h4;20261108_163514_congestion_h2_h4",
        _LABEL_MAP,
    )
    assert label == "CONGESTION"


def test_resolve_label_conflicting_raises():
    # Fabricate a scenario where the same field has NORMAL and CONGESTION.
    bad_map = {
        "exp_a": "NORMAL",
        "exp_b": "CONGESTION",
    }
    with pytest.raises(ValueError, match="Conflicting labels"):
        resolve_label("exp_a;exp_b", bad_map)


def test_resolve_label_unknown_id_raises_value_error():
    # An ID not in the map must be rejected with a clear ValueError.
    with pytest.raises(ValueError, match="Unknown experiment ID"):
        resolve_label("unknown_experiment_id", _LABEL_MAP)


# ---------------------------------------------------------------------------
# assign_group
# ---------------------------------------------------------------------------


def test_assign_group_known_sessions():
    assert assign_group("20261108_163448_normal_h1_h2", _LABEL_MAP) == 1
    assert assign_group("20261108_173256_normal_h1_h2", _LABEL_MAP) == 2
    assert assign_group("20261108_180511_normal_h1_h2", _LABEL_MAP) == 3
    assert assign_group("20261110_034440_normal_h1_h2", _LABEL_MAP) == 4


def test_assign_group_shared_congestion_same_group():
    group = assign_group(
        "20261108_163510_congestion_h1_h4;20261108_163514_congestion_h2_h4",
        _LABEL_MAP,
    )
    assert group == 1


def test_assign_group_unknown_id_raises():
    with pytest.raises(ValueError, match="Unknown experiment ID"):
        assign_group("20261108_163448_unknown_xyz", _LABEL_MAP)


def test_assign_group_cross_session_raises():
    # Build a label map with IDs from two different sessions in the same field.
    cross_map = {
        "20261108_163448_normal_h1_h2": "NORMAL",
        "20261110_034440_normal_h1_h2": "NORMAL",
    }
    with pytest.raises(ValueError, match="multiple groups"):
        assign_group(
            "20261108_163448_normal_h1_h2;20261110_034440_normal_h1_h2",
            cross_map,
        )


# ---------------------------------------------------------------------------
# _validate_group_composition
# ---------------------------------------------------------------------------


def test_validate_group_composition_passes_on_correct_data():
    # Build an annotated DataFrame with the correct structure.
    rows = []
    group_id_mapping = {1: "163", 2: "173", 3: "180", 4: "034"}
    for grp in range(1, 5):
        pfx = group_id_mapping[grp]
        for _ in range(EXPECTED_NORMAL_PER_GROUP):
            rows.append({"experiment_group": grp, "label": "NORMAL"})
        for _ in range(EXPECTED_CONGESTION_PER_GROUP):
            rows.append({"experiment_group": grp, "label": "CONGESTION"})
    df = pd.DataFrame(rows)
    _validate_group_composition(df)  # Must not raise.


def test_validate_group_composition_fails_wrong_normal_count():
    rows = []
    # Group 1 gets only 71 NORMAL instead of 72.
    for _ in range(71):
        rows.append({"experiment_group": 1, "label": "NORMAL"})
    for _ in range(EXPECTED_CONGESTION_PER_GROUP):
        rows.append({"experiment_group": 1, "label": "CONGESTION"})
    df = pd.DataFrame(rows)
    with pytest.raises(ValueError, match="Group 1.*NORMAL"):
        _validate_group_composition(df)


def test_validate_group_composition_fails_wrong_congestion_count():
    rows = []
    for _ in range(EXPECTED_NORMAL_PER_GROUP):
        rows.append({"experiment_group": 2, "label": "NORMAL"})
    for _ in range(35):  # One short.
        rows.append({"experiment_group": 2, "label": "CONGESTION"})
    df = pd.DataFrame(rows)
    with pytest.raises(ValueError, match="Group 2.*CONGESTION"):
        _validate_group_composition(df)


# ---------------------------------------------------------------------------
# _validate_no_leakage
# ---------------------------------------------------------------------------


def test_validate_no_leakage_passes_clean_split():
    rows = [
        {"experiment_group": 1, "experiment_ids": "20261108_163448_normal_h1_h2"},
        {"experiment_group": 4, "experiment_ids": "20261110_034440_normal_h1_h2"},
    ]
    df = pd.DataFrame(rows)
    _validate_no_leakage(df)  # Must not raise.


def test_validate_no_leakage_fails_on_overlap():
    rows = [
        {"experiment_group": 1, "experiment_ids": "shared_experiment"},
        {"experiment_group": 4, "experiment_ids": "shared_experiment"},
    ]
    df = pd.DataFrame(rows)
    with pytest.raises(ValueError, match="Leakage detected"):
        _validate_no_leakage(df)


# ---------------------------------------------------------------------------
# Full pipeline — prepare_training_data
# ---------------------------------------------------------------------------


def test_prepare_training_data_row_counts(tmp_path):
    """Development set has 324 rows (groups 1-3), holdout has 108 (group 4)."""
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    dev_df, hold_df = prepare_training_data(port_path, flow_path, tmp_path)

    assert len(dev_df) == 324   # 3 groups × (72 + 36)
    assert len(hold_df) == 108  # 1 group  × (72 + 36)


def test_prepare_training_data_label_distribution(tmp_path):
    """Each output set has the expected NORMAL/CONGESTION split."""
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    dev_df, hold_df = prepare_training_data(port_path, flow_path, tmp_path)

    # Development: 3 groups × 72 NORMAL + 3 groups × 36 CONGESTION
    assert (dev_df["label"] == "NORMAL").sum() == 216
    assert (dev_df["label"] == "CONGESTION").sum() == 108

    # Holdout: 1 group × 72 NORMAL + 1 group × 36 CONGESTION
    assert (hold_df["label"] == "NORMAL").sum() == 72
    assert (hold_df["label"] == "CONGESTION").sum() == 36


def test_prepare_training_data_holdout_is_group4_only(tmp_path):
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    _, hold_df = prepare_training_data(port_path, flow_path, tmp_path)

    assert set(hold_df["experiment_group"].unique()) == {HOLDOUT_GROUP}


def test_prepare_training_data_dev_excludes_group4(tmp_path):
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    dev_df, _ = prepare_training_data(port_path, flow_path, tmp_path)

    assert HOLDOUT_GROUP not in dev_df["experiment_group"].unique()


def test_prepare_training_data_no_id_overlap_between_splits(tmp_path):
    """No experiment_ids value appears in both development and holdout."""
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    dev_df, hold_df = prepare_training_data(port_path, flow_path, tmp_path)

    dev_ids = set(dev_df["experiment_ids"].unique())
    hold_ids = set(hold_df["experiment_ids"].unique())
    assert dev_ids.isdisjoint(hold_ids), (
        f"Leakage: {dev_ids & hold_ids} appear in both splits."
    )


def test_prepare_training_data_output_files_written(tmp_path):
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    prepare_training_data(port_path, flow_path, tmp_path)

    assert (tmp_path / "ml_training_development.csv").exists()
    assert (tmp_path / "ml_training_holdout.csv").exists()


def test_prepare_training_data_output_columns(tmp_path):
    """Output DataFrames contain exactly the expected metadata and feature columns."""
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    dev_df, hold_df = prepare_training_data(port_path, flow_path, tmp_path)

    expected_cols = {
        "timestamp", "switch", "port",
        "experiment_ids", "shared_experiment_count",
        "experiment_group", "label",
        "tx_throughput_mbps", "rx_throughput_mbps", "utilization_pct",
    }
    assert set(dev_df.columns) == expected_cols
    assert set(hold_df.columns) == expected_cols


def test_prepare_training_data_excludes_raw_counters(tmp_path):
    """tx_bytes and rx_bytes must not appear in output DataFrames."""
    port_path = tmp_path / "port_metrics.csv"
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    dev_df, hold_df = prepare_training_data(port_path, flow_path, tmp_path)

    assert "tx_bytes" not in dev_df.columns
    assert "rx_bytes" not in dev_df.columns
    assert "tx_bytes" not in hold_df.columns
    assert "rx_bytes" not in hold_df.columns


def test_prepare_training_data_missing_port_csv_raises(tmp_path):
    flow_path = tmp_path / "flow_measurements.csv"
    flow_path.write_text(_build_flow_csv_content())
    with pytest.raises(FileNotFoundError, match="Port metrics CSV not found"):
        prepare_training_data(tmp_path / "missing.csv", flow_path, tmp_path)


def test_prepare_training_data_missing_flow_csv_raises(tmp_path):
    port_path = tmp_path / "port_metrics.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    with pytest.raises(FileNotFoundError, match="Flow measurements CSV not found"):
        prepare_training_data(port_path, tmp_path / "missing.csv", tmp_path)


def test_prepare_training_data_unknown_experiment_id_raises(tmp_path):
    """A port observation with an experiment_id absent from the flow CSV must fail."""
    port_df = _build_full_port_df()
    # Inject an unknown ID into one row.
    port_df.at[0, "experiment_ids"] = "20261108_163448_unknown_xyz"
    port_path = tmp_path / "port_metrics.csv"
    port_df.to_csv(port_path, index=False)

    flow_path = tmp_path / "flow_measurements.csv"
    flow_path.write_text(_build_flow_csv_content())

    with pytest.raises(ValueError, match="Unknown experiment ID"):
        prepare_training_data(port_path, flow_path, tmp_path)


def test_prepare_training_data_conflicting_labels_raises(tmp_path):
    """A shared experiment_ids field with conflicting labels must fail."""
    port_df = _build_full_port_df()
    # Inject a field that pairs a NORMAL ID with a CONGESTION ID.
    port_df.at[0, "experiment_ids"] = (
        "20261108_163448_normal_h1_h2;20261108_163510_congestion_h1_h4"
    )
    port_path = tmp_path / "port_metrics.csv"
    port_df.to_csv(port_path, index=False)

    flow_path = tmp_path / "flow_measurements.csv"
    flow_path.write_text(_build_flow_csv_content())

    with pytest.raises(ValueError, match="Conflicting labels"):
        prepare_training_data(port_path, flow_path, tmp_path)


def test_prepare_training_data_wrong_group_count_raises(tmp_path):
    """Dropping rows so a group has the wrong composition must fail validation."""
    port_df = _build_full_port_df()
    # Remove one row from group 1 normal observations.
    idx_to_drop = port_df[
        port_df["experiment_ids"] == "20261108_163448_normal_h1_h2"
    ].index[0]
    port_df = port_df.drop(index=idx_to_drop).reset_index(drop=True)

    port_path = tmp_path / "port_metrics.csv"
    port_df.to_csv(port_path, index=False)

    flow_path = tmp_path / "flow_measurements.csv"
    flow_path.write_text(_build_flow_csv_content())

    with pytest.raises(ValueError, match="Group 1.*NORMAL"):
        prepare_training_data(port_path, flow_path, tmp_path)


def test_prepare_training_data_does_not_overwrite_source(tmp_path):
    """Writing output to the same path as a source file must be refused."""
    port_path = tmp_path / "ml_training_development.csv"  # collides with output name
    flow_path = tmp_path / "flow_measurements.csv"
    _build_full_port_df().to_csv(port_path, index=False)
    flow_path.write_text(_build_flow_csv_content())

    with pytest.raises(ValueError, match="would overwrite source"):
        prepare_training_data(port_path, flow_path, tmp_path)


# ---------------------------------------------------------------------------
# SESSION_TO_GROUP coverage
# ---------------------------------------------------------------------------


def test_session_to_group_has_four_entries():
    """There are exactly four known session prefixes."""
    assert len(SESSION_TO_GROUP) == 4


def test_holdout_group_is_in_session_map():
    """The holdout group constant matches one entry in SESSION_TO_GROUP."""
    assert HOLDOUT_GROUP in SESSION_TO_GROUP.values()
