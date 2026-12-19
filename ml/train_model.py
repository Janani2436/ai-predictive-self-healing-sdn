"""
ml/train_model.py
WINDOWS-COMPATIBLE

Random Forest baseline training and evaluation for SDN congestion-state
classification.

Pipeline
--------
1. Load development and holdout CSVs produced by ml/prepare_training_data.py.
2. Run LeaveOneGroupOut cross-validation over development groups 1–3.
   Report per-fold and mean accuracy, precision, recall, F1 and confusion
   matrix, with CONGESTION as the positive class.
3. Run a majority-class baseline for comparison.
4. Train a final Random Forest on all 324 development rows.
5. Evaluate exactly once on the 108-row holdout set.
6. Save the fitted model to ml/models/ with joblib.
7. Write a JSON evaluation report to ml/models/.

Scientific limitations (documented here and in the saved report)
---------------------------------------------------------------
- Labels represent the experiment-associated network scenario (NORMAL vs
  CONGESTION traffic injection), NOT independently verified per-port
  congestion measurements.
- Only four independent experimental groups exist.  With three folds the
  cross-validation estimate has high variance.
- Observations within each group are temporally correlated; they are not
  independent samples.
- Scenario labels do not prove that every switch port was congested during
  a CONGESTION experiment.
- tx_throughput_mbps and utilization_pct are perfectly collinear in this
  dataset (r ≈ 1.00).  All three features are retained to preserve the
  full feature vector for downstream use, but the model effectively
  receives two independent signals, not three.
- Results on this topology and traffic regime may not generalize to
  unseen network configurations or traffic patterns.

Usage
-----
    python -m ml.train_model
    python ml/train_model.py

LINUX-TESTED (source data); WINDOWS-DEV-TESTED (training and evaluation logic).
"""

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    accuracy_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
)
from sklearn.model_selection import LeaveOneGroupOut

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEVELOPMENT_CSV = Path("dataset/processed/ml_training_development.csv")
HOLDOUT_CSV = Path("dataset/processed/ml_training_holdout.csv")
MODELS_DIR = Path("ml/models")

FEATURE_COLUMNS: list[str] = [
    "tx_throughput_mbps",
    "rx_throughput_mbps",
    "utilization_pct",
]

TARGET_COLUMN = "label"
GROUP_COLUMN = "experiment_group"
POSITIVE_CLASS = "CONGESTION"
NEGATIVE_CLASS = "NORMAL"

# A modest configuration appropriate for a small dataset with three
# independent training folds.  Deep trees with many estimators would
# overfit within-group correlations without improving cross-group
# generalisation.
RF_N_ESTIMATORS = 100
RF_MAX_DEPTH = 6
RF_MIN_SAMPLES_LEAF = 4
RANDOM_STATE = 42

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------


def load_datasets(
    dev_path: Path = DEVELOPMENT_CSV,
    hold_path: Path = HOLDOUT_CSV,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Load development and holdout DataFrames from CSV.

    Args:
        dev_path:  Path to ml_training_development.csv.
        hold_path: Path to ml_training_holdout.csv.

    Returns:
        Tuple (dev_df, hold_df).

    Raises:
        FileNotFoundError: If either CSV is absent.
        ValueError: If required columns are missing.
    """
    for path, label in ((dev_path, "development"), (hold_path, "holdout")):
        if not path.exists():
            raise FileNotFoundError(
                f"[ML] {label} dataset not found: {path}. "
                "Run ml/prepare_training_data.py first."
            )

    dev_df = pd.read_csv(dev_path)
    hold_df = pd.read_csv(hold_path)

    required = set(FEATURE_COLUMNS) | {TARGET_COLUMN, GROUP_COLUMN}
    for name, df in (("development", dev_df), ("holdout", hold_df)):
        missing = required - set(df.columns)
        if missing:
            raise ValueError(
                f"[ML] {name} CSV is missing columns: {sorted(missing)}."
            )

    logger.info(
        "[ML] Loaded development set: %d rows, holdout set: %d rows.",
        len(dev_df),
        len(hold_df),
    )
    return dev_df, hold_df


# ---------------------------------------------------------------------------
# Metric helpers
# ---------------------------------------------------------------------------


def _classification_metrics(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    positive: str = POSITIVE_CLASS,
) -> dict:
    """
    Compute accuracy, precision, recall, F1 and confusion matrix.

    Args:
        y_true:   Ground-truth labels.
        y_pred:   Predicted labels.
        positive: Positive class name for binary metrics.

    Returns:
        Dict with keys accuracy, precision, recall, f1, confusion_matrix.
        confusion_matrix is [[TN, FP], [FN, TP]] (negative class first).
    """
    labels = [NEGATIVE_CLASS, POSITIVE_CLASS]
    return {
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "precision": float(
            precision_score(y_true, y_pred, pos_label=positive, zero_division=0)
        ),
        "recall": float(
            recall_score(y_true, y_pred, pos_label=positive, zero_division=0)
        ),
        "f1": float(
            f1_score(y_true, y_pred, pos_label=positive, zero_division=0)
        ),
        "confusion_matrix": confusion_matrix(
            y_true, y_pred, labels=labels
        ).tolist(),
    }


def _mean_metrics(fold_metrics: list[dict]) -> dict:
    """
    Average scalar metrics across folds.  Confusion matrices are summed.

    Args:
        fold_metrics: List of metric dicts, one per fold.

    Returns:
        Dict with mean accuracy/precision/recall/f1 and summed confusion matrix.
    """
    scalar_keys = ["accuracy", "precision", "recall", "f1"]
    result = {
        key: float(np.mean([m[key] for m in fold_metrics]))
        for key in scalar_keys
    }
    cm_sum = np.array(fold_metrics[0]["confusion_matrix"], dtype=int)
    for m in fold_metrics[1:]:
        cm_sum = cm_sum + np.array(m["confusion_matrix"], dtype=int)
    result["confusion_matrix"] = cm_sum.tolist()
    return result


# ---------------------------------------------------------------------------
# Majority-class baseline
# ---------------------------------------------------------------------------


def evaluate_majority_baseline(
    y_train: np.ndarray,
    y_test: np.ndarray,
) -> dict:
    """
    Predict the most frequent class in y_train for every sample in y_test.

    Args:
        y_train: Training labels for this fold.
        y_test:  Test labels for this fold.

    Returns:
        Metric dict from _classification_metrics.
    """
    classes, counts = np.unique(y_train, return_counts=True)
    majority = classes[np.argmax(counts)]
    y_pred = np.full_like(y_test, fill_value=majority)
    return _classification_metrics(y_test, y_pred)


# ---------------------------------------------------------------------------
# Cross-validation
# ---------------------------------------------------------------------------


def run_logo_cross_validation(
    dev_df: pd.DataFrame,
) -> tuple[list[dict], list[dict], list[int]]:
    """
    LeaveOneGroupOut cross-validation over development experiment groups.

    Each fold trains on two groups and tests on the third.

    Args:
        dev_df: Development DataFrame with features, labels and group column.

    Returns:
        Tuple (rf_fold_metrics, baseline_fold_metrics, test_groups):
          - rf_fold_metrics: list of metric dicts, one per fold.
          - baseline_fold_metrics: parallel list for the majority baseline.
          - test_groups: which group was the held-out fold in each iteration.
    """
    X = dev_df[FEATURE_COLUMNS].to_numpy()
    y = dev_df[TARGET_COLUMN].to_numpy()
    groups = dev_df[GROUP_COLUMN].to_numpy()

    logo = LeaveOneGroupOut()
    rf_fold_metrics: list[dict] = []
    baseline_fold_metrics: list[dict] = []
    test_groups: list[int] = []

    for fold_idx, (train_idx, test_idx) in enumerate(logo.split(X, y, groups)):
        test_group = int(groups[test_idx[0]])
        X_train, X_test = X[train_idx], X[test_idx]
        y_train, y_test = y[train_idx], y[test_idx]

        clf = _build_classifier()
        clf.fit(X_train, y_train)
        y_pred = clf.predict(X_test)

        rf_metrics = _classification_metrics(y_test, y_pred)
        base_metrics = evaluate_majority_baseline(y_train, y_test)

        rf_fold_metrics.append(rf_metrics)
        baseline_fold_metrics.append(base_metrics)
        test_groups.append(test_group)

        logger.info(
            "[ML] CV fold %d (test group=%d): "
            "RF acc=%.3f prec=%.3f rec=%.3f F1=%.3f | "
            "Baseline acc=%.3f F1=%.3f",
            fold_idx + 1,
            test_group,
            rf_metrics["accuracy"],
            rf_metrics["precision"],
            rf_metrics["recall"],
            rf_metrics["f1"],
            base_metrics["accuracy"],
            base_metrics["f1"],
        )

    return rf_fold_metrics, baseline_fold_metrics, test_groups


# ---------------------------------------------------------------------------
# Final model
# ---------------------------------------------------------------------------


def _build_classifier() -> RandomForestClassifier:
    """
    Construct a RandomForestClassifier with the project-fixed configuration.

    Returns:
        Unfitted RandomForestClassifier.
    """
    return RandomForestClassifier(
        n_estimators=RF_N_ESTIMATORS,
        max_depth=RF_MAX_DEPTH,
        min_samples_leaf=RF_MIN_SAMPLES_LEAF,
        random_state=RANDOM_STATE,
        class_weight="balanced",
    )


def train_final_model(dev_df: pd.DataFrame) -> RandomForestClassifier:
    """
    Train a Random Forest on all development data.

    Args:
        dev_df: Full development DataFrame.

    Returns:
        Fitted RandomForestClassifier.
    """
    X = dev_df[FEATURE_COLUMNS].to_numpy()
    y = dev_df[TARGET_COLUMN].to_numpy()
    clf = _build_classifier()
    clf.fit(X, y)
    logger.info("[ML] Final model trained on %d development rows.", len(dev_df))
    return clf


def evaluate_on_holdout(
    clf: RandomForestClassifier,
    hold_df: pd.DataFrame,
) -> dict:
    """
    Evaluate the final model on the holdout set exactly once.

    Args:
        clf:     Fitted classifier.
        hold_df: Holdout DataFrame.

    Returns:
        Metric dict from _classification_metrics.
    """
    X = hold_df[FEATURE_COLUMNS].to_numpy()
    y = hold_df[TARGET_COLUMN].to_numpy()
    y_pred = clf.predict(X)
    metrics = _classification_metrics(y, y_pred)
    logger.info(
        "[ML] Holdout evaluation: acc=%.3f prec=%.3f rec=%.3f F1=%.3f",
        metrics["accuracy"],
        metrics["precision"],
        metrics["recall"],
        metrics["f1"],
    )
    return metrics


# ---------------------------------------------------------------------------
# Feature importance
# ---------------------------------------------------------------------------


def extract_feature_importance(
    clf: RandomForestClassifier,
) -> dict[str, float]:
    """
    Return mean decrease in impurity importance for each feature.

    Args:
        clf: Fitted RandomForestClassifier.

    Returns:
        Dict mapping feature name to importance score.
    """
    return {
        name: float(imp)
        for name, imp in zip(FEATURE_COLUMNS, clf.feature_importances_)
    }


# ---------------------------------------------------------------------------
# Model persistence
# ---------------------------------------------------------------------------


def save_model(
    clf: RandomForestClassifier,
    models_dir: Path = MODELS_DIR,
) -> Path:
    """
    Persist the fitted model to ml/models/ using joblib.

    Filename format: rf_model_<UTC timestamp>.joblib
    A reference file current_model.txt is also written.

    Args:
        clf:        Fitted RandomForestClassifier.
        models_dir: Directory to write into.

    Returns:
        Path to the saved .joblib file.
    """
    models_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    model_path = models_dir / f"rf_model_{timestamp}.joblib"
    joblib.dump(clf, model_path)

    ref_path = models_dir / "current_model.txt"
    ref_path.write_text(str(model_path) + "\n", encoding="utf-8")

    logger.info("[ML] Model saved to %s", model_path)
    return model_path


# ---------------------------------------------------------------------------
# Evaluation report
# ---------------------------------------------------------------------------


def build_report(
    *,
    dev_df: pd.DataFrame,
    hold_df: pd.DataFrame,
    rf_fold_metrics: list[dict],
    baseline_fold_metrics: list[dict],
    test_groups: list[int],
    holdout_metrics: dict,
    feature_importance: dict[str, float],
    model_path: Path,
) -> dict:
    """
    Assemble a JSON-serialisable evaluation report.

    Args:
        dev_df:                 Development DataFrame.
        hold_df:                Holdout DataFrame.
        rf_fold_metrics:        Per-fold RF metrics.
        baseline_fold_metrics:  Per-fold baseline metrics.
        test_groups:            Group index for each fold's test set.
        holdout_metrics:        Final evaluation on holdout.
        feature_importance:     Feature importance scores from final model.
        model_path:             Path where the model was saved.

    Returns:
        Dict suitable for json.dump.
    """
    dev_dist = dev_df[TARGET_COLUMN].value_counts().to_dict()
    hold_dist = hold_df[TARGET_COLUMN].value_counts().to_dict()

    folds = []
    for i, (rf_m, base_m, grp) in enumerate(
        zip(rf_fold_metrics, baseline_fold_metrics, test_groups)
    ):
        folds.append({
            "fold": i + 1,
            "test_group": grp,
            "random_forest": rf_m,
            "majority_baseline": base_m,
        })

    return {
        "report_generated_utc": datetime.now(timezone.utc).isoformat(),
        "model_file": str(model_path),
        "model_settings": {
            "algorithm": "RandomForestClassifier",
            "n_estimators": RF_N_ESTIMATORS,
            "max_depth": RF_MAX_DEPTH,
            "min_samples_leaf": RF_MIN_SAMPLES_LEAF,
            "class_weight": "balanced",
            "random_state": RANDOM_STATE,
        },
        "features": FEATURE_COLUMNS,
        "positive_class": POSITIVE_CLASS,
        "class_distribution": {
            "development": dev_dist,
            "holdout": hold_dist,
        },
        "cross_validation": {
            "strategy": "LeaveOneGroupOut",
            "n_folds": len(folds),
            "group_column": GROUP_COLUMN,
            "folds": folds,
            "mean_random_forest": _mean_metrics(rf_fold_metrics),
            "mean_majority_baseline": _mean_metrics(baseline_fold_metrics),
        },
        "holdout_evaluation": {
            "group": 4,
            "random_forest": holdout_metrics,
            "note": (
                "Holdout evaluated exactly once after cross-validation "
                "configuration was fixed."
            ),
        },
        "feature_importance": feature_importance,
        "limitations": [
            "Labels represent the experiment-associated traffic scenario "
            "(NORMAL or CONGESTION injection), not independently verified "
            "per-port congestion measurements.",
            "Only four independent experimental groups exist. "
            "Cross-validation uses three folds; the variance of the "
            "estimate is high.",
            "Observations within each group are temporally correlated "
            "and are not independent samples.",
            "Scenario labels do not prove that every switch port was "
            "congested during a CONGESTION experiment.",
            "tx_throughput_mbps and utilization_pct are perfectly "
            "collinear in this dataset (r ≈ 1.00). The model effectively "
            "receives two independent signals, not three.",
            "Results apply only to this topology and traffic regime. "
            "Do not claim generalisation to unseen configurations.",
        ],
        "data_status": "LINUX-TESTED (source data); WINDOWS-DEV-TESTED (pipeline logic)",
    }


def save_report(report: dict, models_dir: Path = MODELS_DIR) -> Path:
    """
    Write the evaluation report as JSON.

    Filename: rf_evaluation_<UTC timestamp>.json

    Args:
        report:     Dict from build_report.
        models_dir: Directory to write into.

    Returns:
        Path to the written JSON file.
    """
    models_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    report_path = models_dir / f"rf_evaluation_{timestamp}.json"
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    logger.info("[ML] Evaluation report saved to %s", report_path)
    return report_path


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the full training and evaluation pipeline."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    # 1. Load data
    dev_df, hold_df = load_datasets()

    # 2. Cross-validation
    logger.info("[ML] Starting LeaveOneGroupOut cross-validation.")
    rf_fold_metrics, baseline_fold_metrics, test_groups = run_logo_cross_validation(dev_df)
    mean_rf = _mean_metrics(rf_fold_metrics)
    mean_base = _mean_metrics(baseline_fold_metrics)

    # 3. Train final model on all development data
    clf = train_final_model(dev_df)

    # 4. Holdout evaluation (once only)
    holdout_metrics = evaluate_on_holdout(clf, hold_df)

    # 5. Feature importance
    importance = extract_feature_importance(clf)

    # 6. Save model
    model_path = save_model(clf)

    # 7. Save report
    report = build_report(
        dev_df=dev_df,
        hold_df=hold_df,
        rf_fold_metrics=rf_fold_metrics,
        baseline_fold_metrics=baseline_fold_metrics,
        test_groups=test_groups,
        holdout_metrics=holdout_metrics,
        feature_importance=importance,
        model_path=model_path,
    )
    save_report(report)

    # 8. Console summary
    print("\n=== Random Forest Baseline — Evaluation Summary ===")
    print(f"Features : {FEATURE_COLUMNS}")
    print(f"Positive class : {POSITIVE_CLASS}")
    print()
    print("--- LeaveOneGroupOut cross-validation (development groups 1–3) ---")
    for fold_info in report["cross_validation"]["folds"]:
        rf_m = fold_info["random_forest"]
        b_m = fold_info["majority_baseline"]
        print(
            f"  Fold {fold_info['fold']} (test group={fold_info['test_group']}): "
            f"RF  acc={rf_m['accuracy']:.3f}  prec={rf_m['precision']:.3f}  "
            f"rec={rf_m['recall']:.3f}  F1={rf_m['f1']:.3f}  |  "
            f"Baseline acc={b_m['accuracy']:.3f}  F1={b_m['f1']:.3f}"
        )
    print(
        f"  Mean RF : acc={mean_rf['accuracy']:.3f}  prec={mean_rf['precision']:.3f}  "
        f"rec={mean_rf['recall']:.3f}  F1={mean_rf['f1']:.3f}"
    )
    print(
        f"  Mean baseline: acc={mean_base['accuracy']:.3f}  F1={mean_base['f1']:.3f}"
    )
    print()
    print("--- Holdout evaluation (group 4, evaluated once) ---")
    hm = holdout_metrics
    print(
        f"  acc={hm['accuracy']:.3f}  prec={hm['precision']:.3f}  "
        f"rec={hm['recall']:.3f}  F1={hm['f1']:.3f}"
    )
    print(f"  Confusion matrix [[TN FP] [FN TP]]: {hm['confusion_matrix']}")
    print()
    print("--- Feature importance (mean decrease in impurity) ---")
    for feat, imp in importance.items():
        print(f"  {feat}: {imp:.4f}")
    print()
    print("--- Limitations ---")
    for lim in report["limitations"]:
        print(f"  * {lim}")
    print()
    print(f"Model saved : {model_path}")
    print(f"Report saved: {MODELS_DIR}/rf_evaluation_<timestamp>.json")


if __name__ == "__main__":
    sys.exit(main())
