"""
ml/prepare_training_data.py
WINDOWS-COMPATIBLE

Prepare a reproducible ML training dataset from the processed port-metrics and
flow-measurements CSVs.

This module reads the existing processed datasets (read-only), assigns
experiment-level NORMAL/CONGESTION labels derived from the flow-measurements
manifest, groups observations into four experiment groups by measurement
session, validates group composition, and writes two output CSVs:

  dataset/processed/ml_training_development.csv   — groups 1-3
  dataset/processed/ml_training_holdout.csv        — group 4

Label provenance
----------------
Labels are taken from the flow-measurements CSV, which records the scenario
injected during each experiment (normal vs congestion).  They represent the
experiment-associated congestion state of the network at collection time, NOT
independently verified per-port congestion and NOT predictions of future
congestion.

LINUX-TESTED (source data); WINDOWS-DEV-TESTED (this processing script).

Usage:
    python -m ml.prepare_training_data
    python ml/prepare_training_data.py
"""

import logging
import sys
from pathlib import Path

import pandas as pd

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PORT_METRICS_PATH = Path("dataset/processed/processed_port_metrics.csv")
FLOW_MEASUREMENTS_PATH = Path("dataset/processed/processed_flow_measurements.csv")
OUTPUT_DIR = Path("dataset/processed")

DEVELOPMENT_OUTPUT = OUTPUT_DIR / "ml_training_development.csv"
HOLDOUT_OUTPUT = OUTPUT_DIR / "ml_training_holdout.csv"

# Candidate numerical features derived from port-level measurements.
# tx_bytes and rx_bytes are raw cumulative counters; they are excluded as
# predictive features because they carry no instantaneous rate information
# on their own.  Receiver packet-loss, jitter and post-scenario ping values
# come from the flow-measurements CSV and are excluded per requirements.
FEATURE_COLUMNS: list[str] = [
    "tx_throughput_mbps",
    "rx_throughput_mbps",
    "utilization_pct",
]

# Metadata / identifier columns preserved alongside features.
METADATA_COLUMNS: list[str] = [
    "timestamp",
    "switch",
    "port",
    "experiment_ids",
    "shared_experiment_count",
    "experiment_group",
    "label",
]

# Expected composition of each experiment group (port observations).
EXPECTED_NORMAL_PER_GROUP = 72
EXPECTED_CONGESTION_PER_GROUP = 36

# Group assignment: group IDs are derived from the session prefix embedded in
# experiment IDs.  The four sessions are identified by their HH:MM prefix on
# the date they were collected.  Group 4 (the November-10 session) is the
# held-out test set; groups 1-3 are the development set.
# Mapping: session_prefix -> group number
SESSION_TO_GROUP: dict[str, int] = {
    "20261108_163": 1,
    "20261108_173": 2,
    "20261108_180": 3,
    "20261110_034": 4,
}

HOLDOUT_GROUP = 4

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Label resolution
# ---------------------------------------------------------------------------


def build_experiment_label_map(flow_path: Path) -> dict[str, str]:
    """
    Build a mapping from experiment_id to label from the flow-measurements CSV.

    Args:
        flow_path: Path to processed_flow_measurements.csv.

    Returns:
        Dict mapping each experiment_id string to 'NORMAL' or 'CONGESTION'.

    Raises:
        FileNotFoundError: If the CSV does not exist.
        ValueError: If any label is not one of the expected values.
    """
    if not flow_path.exists():
        raise FileNotFoundError(
            f"[ML] Flow measurements CSV not found: {flow_path}. "
            "Run the dataset processing pipeline first."
        )

    df = pd.read_csv(flow_path)
    expected_labels = {"NORMAL", "CONGESTION"}
    invalid = set(df["label"].unique()) - expected_labels
    if invalid:
        raise ValueError(
            f"[ML] Unexpected label values in flow measurements: {invalid}. "
            f"Expected one of {expected_labels}."
        )

    label_map = dict(zip(df["experiment_id"], df["label"]))
    logger.info("[ML] Loaded %d experiment labels from %s", len(label_map), flow_path)
    return label_map


# ---------------------------------------------------------------------------
# Group assignment
# ---------------------------------------------------------------------------


def _session_prefix_of(experiment_id: str) -> str | None:
    """Return the 12-character session prefix (YYYYMMDD_HHH) if recognised."""
    for prefix in SESSION_TO_GROUP:
        if experiment_id.startswith(prefix):
            return prefix
    return None


def assign_group(experiment_ids_field: str, label_map: dict[str, str]) -> int:
    """
    Determine the experiment group for a port observation.

    A port row may be associated with one or two experiment IDs (semicolon-
    separated).  All IDs in the field must belong to the same session prefix
    (and therefore the same group).  Simultaneous congestion experiments share
    the same measurement window and are always assigned to the same group.

    Args:
        experiment_ids_field: The raw 'experiment_ids' cell value.
        label_map: Mapping from experiment_id to label (used only for
                   validation — group is derived from session prefix).

    Returns:
        Integer group number (1–4).

    Raises:
        ValueError: If any experiment ID is unknown, or if IDs in the same
                    field map to different groups.
    """
    ids = [eid.strip() for eid in experiment_ids_field.split(";")]

    groups_found: set[int] = set()
    for eid in ids:
        if eid not in label_map:
            raise ValueError(
                f"[ML] Unknown experiment ID '{eid}' in port metrics. "
                "It has no entry in the flow-measurements label map."
            )
        prefix = _session_prefix_of(eid)
        if prefix is None:
            raise ValueError(
                f"[ML] Experiment ID '{eid}' does not match any known "
                f"session prefix. Known prefixes: {list(SESSION_TO_GROUP)}."
            )
        groups_found.add(SESSION_TO_GROUP[prefix])

    if len(groups_found) != 1:
        raise ValueError(
            f"[ML] experiment_ids field '{experiment_ids_field}' maps to "
            f"multiple groups {groups_found}. Cross-group sharing is not "
            "expected and would indicate a data integrity problem."
        )

    return groups_found.pop()


# ---------------------------------------------------------------------------
# Label assignment
# ---------------------------------------------------------------------------


def resolve_label(experiment_ids_field: str, label_map: dict[str, str]) -> str:
    """
    Resolve the label for a port observation from its experiment IDs.

    If a row is associated with multiple experiment IDs (simultaneous
    congestion flows), all IDs must carry the same label.

    Args:
        experiment_ids_field: The raw 'experiment_ids' cell value.
        label_map: Mapping from experiment_id to label.

    Returns:
        Label string ('NORMAL' or 'CONGESTION').

    Raises:
        ValueError: If the experiment IDs carry conflicting labels.
    """
    ids = [eid.strip() for eid in experiment_ids_field.split(";")]

    unknown = [eid for eid in ids if eid not in label_map]
    if unknown:
        raise ValueError(
            f"[ML] Unknown experiment ID(s) {unknown} in port metrics field "
            f"'{experiment_ids_field}'. Each ID must have an entry in the "
            "flow-measurements label map."
        )

    labels_found = {label_map[eid] for eid in ids}

    if len(labels_found) != 1:
        raise ValueError(
            f"[ML] Conflicting labels for experiment_ids '{experiment_ids_field}': "
            f"{labels_found}. Each port observation must map to exactly one label."
        )

    return labels_found.pop()


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------


def prepare_training_data(
    port_path: Path = PORT_METRICS_PATH,
    flow_path: Path = FLOW_MEASUREMENTS_PATH,
    output_dir: Path = OUTPUT_DIR,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Build development and holdout ML datasets from the processed CSVs.

    Steps:
      1. Load processed port metrics (read-only).
      2. Load experiment labels from flow measurements.
      3. Reject unknown or conflicting experiment IDs.
      4. Assign each row a group number and label.
      5. Validate that each group has 72 NORMAL and 36 CONGESTION observations.
      6. Split into development (groups 1-3) and holdout (group 4).
      7. Write output CSVs without overwriting source files.

    Args:
        port_path: Path to processed_port_metrics.csv.
        flow_path: Path to processed_flow_measurements.csv.
        output_dir: Directory for output CSVs.

    Returns:
        Tuple of (development_df, holdout_df).

    Raises:
        FileNotFoundError: If input CSVs are missing.
        ValueError: For unknown IDs, conflicting labels, or unexpected group
                    composition.
    """
    if not port_path.exists():
        raise FileNotFoundError(
            f"[ML] Port metrics CSV not found: {port_path}. "
            "Run the dataset processing pipeline first."
        )

    # --- Load inputs --------------------------------------------------------
    port_df = pd.read_csv(port_path)
    logger.info("[ML] Loaded %d port observations from %s", len(port_df), port_path)

    label_map = build_experiment_label_map(flow_path)

    # --- Assign labels and groups -------------------------------------------
    labels: list[str] = []
    groups: list[int] = []

    for idx, row in port_df.iterrows():
        eid_field: str = str(row["experiment_ids"])
        label = resolve_label(eid_field, label_map)
        group = assign_group(eid_field, label_map)
        labels.append(label)
        groups.append(group)

    port_df = port_df.copy()
    port_df["label"] = labels
    port_df["experiment_group"] = groups

    # --- Validate group composition -----------------------------------------
    _validate_group_composition(port_df)

    # --- Validate no cross-group leakage ------------------------------------
    _validate_no_leakage(port_df)

    # --- Build output frames ------------------------------------------------
    output_columns = METADATA_COLUMNS + FEATURE_COLUMNS

    dev_df = port_df[port_df["experiment_group"] != HOLDOUT_GROUP][output_columns].copy()
    hold_df = port_df[port_df["experiment_group"] == HOLDOUT_GROUP][output_columns].copy()

    dev_df = dev_df.reset_index(drop=True)
    hold_df = hold_df.reset_index(drop=True)

    logger.info(
        "[ML] Development set: %d rows (%d NORMAL, %d CONGESTION)",
        len(dev_df),
        (dev_df["label"] == "NORMAL").sum(),
        (dev_df["label"] == "CONGESTION").sum(),
    )
    logger.info(
        "[ML] Holdout set: %d rows (%d NORMAL, %d CONGESTION)",
        len(hold_df),
        (hold_df["label"] == "NORMAL").sum(),
        (hold_df["label"] == "CONGESTION").sum(),
    )

    # --- Write outputs -------------------------------------------------------
    output_dir.mkdir(parents=True, exist_ok=True)

    dev_out = output_dir / "ml_training_development.csv"
    hold_out = output_dir / "ml_training_holdout.csv"

    _guard_no_overwrite_source(dev_out, port_path, flow_path)
    _guard_no_overwrite_source(hold_out, port_path, flow_path)

    dev_df.to_csv(dev_out, index=False)
    hold_df.to_csv(hold_out, index=False)

    logger.info("[ML] Wrote development set to %s", dev_out)
    logger.info("[ML] Wrote holdout set to %s", hold_out)

    return dev_df, hold_df


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _validate_group_composition(df: pd.DataFrame) -> None:
    """
    Assert that every group contains exactly the expected number of NORMAL and
    CONGESTION observations.

    Raises:
        ValueError: With a clear description of which group failed and what
                    was found vs expected.
    """
    for group_id in sorted(df["experiment_group"].unique()):
        group_df = df[df["experiment_group"] == group_id]
        normal_count = (group_df["label"] == "NORMAL").sum()
        congestion_count = (group_df["label"] == "CONGESTION").sum()

        if normal_count != EXPECTED_NORMAL_PER_GROUP:
            raise ValueError(
                f"[ML] Group {group_id}: expected {EXPECTED_NORMAL_PER_GROUP} NORMAL "
                f"observations but found {normal_count}. "
                "Check that the port metrics CSV is complete and unmodified."
            )
        if congestion_count != EXPECTED_CONGESTION_PER_GROUP:
            raise ValueError(
                f"[ML] Group {group_id}: expected {EXPECTED_CONGESTION_PER_GROUP} CONGESTION "
                f"observations but found {congestion_count}. "
                "Check that the port metrics CSV is complete and unmodified."
            )

    logger.info(
        "[ML] Group composition validated: all groups have %d NORMAL and %d CONGESTION.",
        EXPECTED_NORMAL_PER_GROUP,
        EXPECTED_CONGESTION_PER_GROUP,
    )


def _validate_no_leakage(df: pd.DataFrame) -> None:
    """
    Confirm that no experiment_ids value appears in both development and
    holdout groups.  Since group assignment is deterministic from the session
    prefix, this should always pass; the check acts as a safety assertion.

    Raises:
        ValueError: If any experiment_ids value crosses the split boundary.
    """
    dev_ids = set(
        df.loc[df["experiment_group"] != HOLDOUT_GROUP, "experiment_ids"].unique()
    )
    hold_ids = set(
        df.loc[df["experiment_group"] == HOLDOUT_GROUP, "experiment_ids"].unique()
    )
    overlap = dev_ids & hold_ids
    if overlap:
        raise ValueError(
            f"[ML] Leakage detected: the following experiment_ids values appear "
            f"in both development and holdout sets: {overlap}."
        )
    logger.info("[ML] No cross-split leakage detected.")


def _guard_no_overwrite_source(
    output_path: Path, *source_paths: Path
) -> None:
    """
    Refuse to write if the output path matches any source path.

    Raises:
        ValueError: If the output path would overwrite a source file.
    """
    resolved_output = output_path.resolve()
    for src in source_paths:
        if src.resolve() == resolved_output:
            raise ValueError(
                f"[ML] Output path {output_path} would overwrite source file "
                f"{src}. Refusing to proceed."
            )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the training data preparation pipeline and report a summary."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    dev_df, hold_df = prepare_training_data()

    print("\n=== ML Training Dataset Summary ===")
    print(f"Development set  : {len(dev_df):4d} rows  "
          f"(NORMAL={( dev_df['label'] == 'NORMAL').sum()}, "
          f"CONGESTION={(dev_df['label'] == 'CONGESTION').sum()})")
    print(f"Holdout set      : {len(hold_df):4d} rows  "
          f"(NORMAL={(hold_df['label'] == 'NORMAL').sum()}, "
          f"CONGESTION={(hold_df['label'] == 'CONGESTION').sum()})")
    print(f"Features         : {FEATURE_COLUMNS}")
    print(f"Output files     : {DEVELOPMENT_OUTPUT}, {HOLDOUT_OUTPUT}")
    print()
    print("NOTE: Labels represent the experiment-associated network state")
    print("(NORMAL traffic scenario vs CONGESTION traffic scenario) at")
    print("the time each port observation was collected.  They are NOT")
    print("independently verified per-port congestion measurements and")
    print("are NOT predictions of future congestion.")
    print()
    print("Status: LINUX-TESTED (source data); WINDOWS-DEV-TESTED (pipeline logic)")


if __name__ == "__main__":
    sys.exit(main())
