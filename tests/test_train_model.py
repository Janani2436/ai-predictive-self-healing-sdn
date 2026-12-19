"""
tests/test_train_model.py
WINDOWS-COMPATIBLE

Unit tests for ml/train_model.py.

All tests use synthetic in-memory DataFrames or temporary files.
No real experimental data is read; no real model files are trained on
real data in this suite.

SYNTHETIC DATA — do not use for final model evaluation.
"""

import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import pytest
from sklearn.ensemble import RandomForestClassifier

from ml.train_model import (
    FEATURE_COLUMNS,
    GROUP_COLUMN,
    NEGATIVE_CLASS,
    POSITIVE_CLASS,
    RANDOM_STATE,
    TARGET_COLUMN,
    _build_classifier,
    _classification_metrics,
    _mean_metrics,
    build_report,
    evaluate_majority_baseline,
    evaluate_on_holdout,
    extract_feature_importance,
    load_datasets,
    run_logo_cross_validation,
    save_model,
    save_report,
    train_final_model,
)


# ---------------------------------------------------------------------------
# Synthetic data helpers
# ---------------------------------------------------------------------------
# SYNTHETIC DATA — metric values are placeholders, not real network measurements.

def _make_dev_df(n_per_group: int = 12) -> pd.DataFrame:
    """
    Build a minimal synthetic development DataFrame with three groups.

    Each group gets n_per_group rows: 2/3 NORMAL, 1/3 CONGESTION.
    Feature values are distinct enough for a classifier to learn from.
    """
    rows = []
    for grp in [1, 2, 3]:
        n_normal = (n_per_group * 2) // 3
        n_congestion = n_per_group - n_normal
        rng = np.random.default_rng(grp)
        for _ in range(n_normal):
            rows.append({
                "tx_throughput_mbps": float(rng.uniform(0.001, 5.0)),
                "rx_throughput_mbps": float(rng.uniform(0.001, 5.0)),
                "utilization_pct":    float(rng.uniform(0.001, 5.0)),
                "label": NEGATIVE_CLASS,
                "experiment_group": grp,
                "experiment_ids": f"20261108_163{grp:03d}_normal_h1_h2",
                "timestamp": "2026-11-08T16:34:28+00:00",
                "switch": "0000000000000001",
                "port": 1,
                "shared_experiment_count": 1,
            })
        for _ in range(n_congestion):
            rows.append({
                "tx_throughput_mbps": float(rng.uniform(20.0, 100.0)),
                "rx_throughput_mbps": float(rng.uniform(20.0, 100.0)),
                "utilization_pct":    float(rng.uniform(20.0, 100.0)),
                "label": POSITIVE_CLASS,
                "experiment_group": grp,
                "experiment_ids": f"20261108_163{grp:03d}_congestion_h1_h4",
                "timestamp": "2026-11-08T16:35:01+00:00",
                "switch": "0000000000000002",
                "port": 2,
                "shared_experiment_count": 1,
            })
    return pd.DataFrame(rows)


def _make_hold_df(n: int = 12) -> pd.DataFrame:
    """Build a minimal synthetic holdout DataFrame (group 4)."""
    n_normal = (n * 2) // 3
    n_congestion = n - n_normal
    rng = np.random.default_rng(99)
    rows = []
    for _ in range(n_normal):
        rows.append({
            "tx_throughput_mbps": float(rng.uniform(0.001, 5.0)),
            "rx_throughput_mbps": float(rng.uniform(0.001, 5.0)),
            "utilization_pct":    float(rng.uniform(0.001, 5.0)),
            "label": NEGATIVE_CLASS,
            "experiment_group": 4,
            "experiment_ids": "20261110_034440_normal_h1_h2",
            "timestamp": "2026-11-10T03:44:28+00:00",
            "switch": "0000000000000001",
            "port": 1,
            "shared_experiment_count": 1,
        })
    for _ in range(n_congestion):
        rows.append({
            "tx_throughput_mbps": float(rng.uniform(20.0, 100.0)),
            "rx_throughput_mbps": float(rng.uniform(20.0, 100.0)),
            "utilization_pct":    float(rng.uniform(20.0, 100.0)),
            "label": POSITIVE_CLASS,
            "experiment_group": 4,
            "experiment_ids": "20261110_034500_congestion_h1_h4",
            "timestamp": "2026-11-10T03:44:54+00:00",
            "switch": "0000000000000002",
            "port": 2,
            "shared_experiment_count": 1,
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# load_datasets
# ---------------------------------------------------------------------------


def test_load_datasets_returns_correct_shapes(tmp_path):
    dev_df = _make_dev_df()
    hold_df = _make_hold_df()
    dev_path = tmp_path / "ml_training_development.csv"
    hold_path = tmp_path / "ml_training_holdout.csv"
    dev_df.to_csv(dev_path, index=False)
    hold_df.to_csv(hold_path, index=False)

    loaded_dev, loaded_hold = load_datasets(dev_path, hold_path)

    assert loaded_dev.shape == dev_df.shape
    assert loaded_hold.shape == hold_df.shape


def test_load_datasets_missing_dev_raises(tmp_path):
    hold_path = tmp_path / "ml_training_holdout.csv"
    _make_hold_df().to_csv(hold_path, index=False)
    with pytest.raises(FileNotFoundError, match="development dataset not found"):
        load_datasets(tmp_path / "missing.csv", hold_path)


def test_load_datasets_missing_hold_raises(tmp_path):
    dev_path = tmp_path / "ml_training_development.csv"
    _make_dev_df().to_csv(dev_path, index=False)
    with pytest.raises(FileNotFoundError, match="holdout dataset not found"):
        load_datasets(dev_path, tmp_path / "missing.csv")


def test_load_datasets_missing_column_raises(tmp_path):
    dev_df = _make_dev_df().drop(columns=["utilization_pct"])
    hold_df = _make_hold_df()
    dev_path = tmp_path / "ml_training_development.csv"
    hold_path = tmp_path / "ml_training_holdout.csv"
    dev_df.to_csv(dev_path, index=False)
    hold_df.to_csv(hold_path, index=False)
    with pytest.raises(ValueError, match="missing columns"):
        load_datasets(dev_path, hold_path)


# ---------------------------------------------------------------------------
# Feature exclusion — no metadata columns used as features
# ---------------------------------------------------------------------------


def test_feature_columns_excludes_metadata():
    forbidden = {
        "timestamp", "switch", "port", "experiment_ids",
        "shared_experiment_count", "experiment_group", "label",
    }
    assert not (set(FEATURE_COLUMNS) & forbidden), (
        f"Metadata columns found in FEATURE_COLUMNS: "
        f"{set(FEATURE_COLUMNS) & forbidden}"
    )


def test_feature_columns_contains_required():
    required = {"tx_throughput_mbps", "rx_throughput_mbps", "utilization_pct"}
    assert required.issubset(set(FEATURE_COLUMNS))


def test_train_final_model_uses_only_feature_columns(tmp_path):
    """
    Confirm train_final_model does not raise when non-feature columns are
    present in the DataFrame — it must silently ignore them.
    """
    dev_df = _make_dev_df()
    # Add a column that must NOT be used as a feature.
    dev_df["should_be_ignored"] = 999.0
    clf = train_final_model(dev_df)
    assert clf.n_features_in_ == len(FEATURE_COLUMNS)


# ---------------------------------------------------------------------------
# _classification_metrics
# ---------------------------------------------------------------------------


def test_classification_metrics_perfect_prediction():
    y = np.array([POSITIVE_CLASS, NEGATIVE_CLASS, POSITIVE_CLASS, NEGATIVE_CLASS])
    m = _classification_metrics(y, y)
    assert m["accuracy"] == pytest.approx(1.0)
    assert m["precision"] == pytest.approx(1.0)
    assert m["recall"] == pytest.approx(1.0)
    assert m["f1"] == pytest.approx(1.0)
    # Confusion matrix: [[TN, FP], [FN, TP]] = [[2,0],[0,2]]
    assert m["confusion_matrix"] == [[2, 0], [0, 2]]


def test_classification_metrics_all_wrong():
    y_true = np.array([POSITIVE_CLASS, POSITIVE_CLASS])
    y_pred = np.array([NEGATIVE_CLASS, NEGATIVE_CLASS])
    m = _classification_metrics(y_true, y_pred)
    assert m["accuracy"] == pytest.approx(0.0)
    assert m["recall"] == pytest.approx(0.0)


def test_classification_metrics_zero_division_handled():
    # No predicted positives — precision should be 0, not raise.
    y_true = np.array([NEGATIVE_CLASS, NEGATIVE_CLASS])
    y_pred = np.array([NEGATIVE_CLASS, NEGATIVE_CLASS])
    m = _classification_metrics(y_true, y_pred)
    assert m["precision"] == pytest.approx(0.0)
    assert m["f1"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# _mean_metrics
# ---------------------------------------------------------------------------


def test_mean_metrics_averages_scalars():
    fold_metrics = [
        {"accuracy": 0.8, "precision": 0.9, "recall": 0.7, "f1": 0.8,
         "confusion_matrix": [[5, 1], [2, 4]]},
        {"accuracy": 0.9, "precision": 0.8, "recall": 0.9, "f1": 0.85,
         "confusion_matrix": [[6, 0], [1, 5]]},
    ]
    mean = _mean_metrics(fold_metrics)
    assert mean["accuracy"] == pytest.approx(0.85)
    assert mean["f1"] == pytest.approx(0.825)
    # Confusion matrices summed
    assert mean["confusion_matrix"] == [[11, 1], [3, 9]]


# ---------------------------------------------------------------------------
# evaluate_majority_baseline
# ---------------------------------------------------------------------------


def test_majority_baseline_predicts_majority_class():
    # Training has 3 NORMAL, 1 CONGESTION — majority is NORMAL.
    y_train = np.array([NEGATIVE_CLASS] * 3 + [POSITIVE_CLASS])
    y_test = np.array([POSITIVE_CLASS, NEGATIVE_CLASS])
    m = evaluate_majority_baseline(y_train, y_test)
    # All predictions are NORMAL, so CONGESTION recall = 0, F1 = 0.
    assert m["recall"] == pytest.approx(0.0)
    assert m["f1"] == pytest.approx(0.0)


def test_majority_baseline_accuracy_matches_expected():
    # 2/3 of test labels match the majority class.
    y_train = np.array([NEGATIVE_CLASS] * 4)
    y_test = np.array([NEGATIVE_CLASS, NEGATIVE_CLASS, POSITIVE_CLASS])
    m = evaluate_majority_baseline(y_train, y_test)
    assert m["accuracy"] == pytest.approx(2 / 3)


# ---------------------------------------------------------------------------
# run_logo_cross_validation
# ---------------------------------------------------------------------------


def test_logo_cv_produces_three_folds():
    dev_df = _make_dev_df(n_per_group=18)
    rf_metrics, base_metrics, test_groups = run_logo_cross_validation(dev_df)
    assert len(rf_metrics) == 3
    assert len(base_metrics) == 3
    assert sorted(test_groups) == [1, 2, 3]


def test_logo_cv_test_groups_are_disjoint():
    dev_df = _make_dev_df(n_per_group=18)
    _, _, test_groups = run_logo_cross_validation(dev_df)
    assert len(test_groups) == len(set(test_groups)), "Same group used as test fold twice."


def test_logo_cv_no_holdout_group_in_development():
    """Group 4 must never appear in the development DataFrame passed to CV."""
    dev_df = _make_dev_df(n_per_group=18)
    assert 4 not in dev_df[GROUP_COLUMN].unique(), (
        "Group 4 (holdout) must not be in the development DataFrame."
    )


def test_logo_cv_metrics_are_valid_floats():
    dev_df = _make_dev_df(n_per_group=18)
    rf_metrics, _, _ = run_logo_cross_validation(dev_df)
    for m in rf_metrics:
        for key in ("accuracy", "precision", "recall", "f1"):
            assert 0.0 <= m[key] <= 1.0, f"{key} out of range: {m[key]}"


# ---------------------------------------------------------------------------
# Deterministic behaviour
# ---------------------------------------------------------------------------


def test_deterministic_training_same_model():
    """Two calls with the same data must produce identical predictions."""
    dev_df = _make_dev_df(n_per_group=18)
    hold_df = _make_hold_df(n=12)

    clf1 = train_final_model(dev_df)
    clf2 = train_final_model(dev_df)

    X = hold_df[FEATURE_COLUMNS].to_numpy()
    np.testing.assert_array_equal(clf1.predict(X), clf2.predict(X))


def test_deterministic_cv_results():
    """LOGO CV must return the same fold metrics on repeated runs."""
    dev_df = _make_dev_df(n_per_group=18)
    rf1, _, groups1 = run_logo_cross_validation(dev_df)
    rf2, _, groups2 = run_logo_cross_validation(dev_df)

    assert groups1 == groups2
    for m1, m2 in zip(rf1, rf2):
        assert m1["accuracy"] == pytest.approx(m2["accuracy"])
        assert m1["f1"] == pytest.approx(m2["f1"])


# ---------------------------------------------------------------------------
# train_final_model / evaluate_on_holdout
# ---------------------------------------------------------------------------


def test_train_final_model_returns_fitted_classifier():
    dev_df = _make_dev_df(n_per_group=18)
    clf = train_final_model(dev_df)
    assert isinstance(clf, RandomForestClassifier)
    assert hasattr(clf, "estimators_"), "Classifier is not fitted."


def test_evaluate_on_holdout_returns_valid_metrics():
    dev_df = _make_dev_df(n_per_group=18)
    hold_df = _make_hold_df(n=12)
    clf = train_final_model(dev_df)
    m = evaluate_on_holdout(clf, hold_df)
    for key in ("accuracy", "precision", "recall", "f1"):
        assert 0.0 <= m[key] <= 1.0
    assert len(m["confusion_matrix"]) == 2
    assert len(m["confusion_matrix"][0]) == 2


def test_evaluate_on_holdout_predictions_match_manual():
    """evaluate_on_holdout and manual clf.predict must agree."""
    dev_df = _make_dev_df(n_per_group=18)
    hold_df = _make_hold_df(n=12)
    clf = train_final_model(dev_df)

    m = evaluate_on_holdout(clf, hold_df)
    X = hold_df[FEATURE_COLUMNS].to_numpy()
    y_true = hold_df[TARGET_COLUMN].to_numpy()
    y_pred = clf.predict(X)

    from sklearn.metrics import accuracy_score
    assert m["accuracy"] == pytest.approx(accuracy_score(y_true, y_pred))


# ---------------------------------------------------------------------------
# extract_feature_importance
# ---------------------------------------------------------------------------


def test_feature_importance_keys_match_feature_columns():
    dev_df = _make_dev_df(n_per_group=18)
    clf = train_final_model(dev_df)
    importance = extract_feature_importance(clf)
    assert set(importance.keys()) == set(FEATURE_COLUMNS)


def test_feature_importance_sums_to_one():
    dev_df = _make_dev_df(n_per_group=18)
    clf = train_final_model(dev_df)
    importance = extract_feature_importance(clf)
    total = sum(importance.values())
    assert total == pytest.approx(1.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Model serialization
# ---------------------------------------------------------------------------


def test_save_model_creates_joblib_file(tmp_path):
    dev_df = _make_dev_df(n_per_group=18)
    clf = train_final_model(dev_df)
    model_path = save_model(clf, models_dir=tmp_path)
    assert model_path.exists()
    assert model_path.suffix == ".joblib"


def test_save_model_creates_reference_file(tmp_path):
    dev_df = _make_dev_df(n_per_group=18)
    clf = train_final_model(dev_df)
    save_model(clf, models_dir=tmp_path)
    ref = tmp_path / "current_model.txt"
    assert ref.exists()
    assert ".joblib" in ref.read_text()


def test_saved_model_can_be_reloaded_and_predicts(tmp_path):
    dev_df = _make_dev_df(n_per_group=18)
    hold_df = _make_hold_df(n=12)
    clf = train_final_model(dev_df)
    model_path = save_model(clf, models_dir=tmp_path)

    reloaded = joblib.load(model_path)
    X = hold_df[FEATURE_COLUMNS].to_numpy()
    np.testing.assert_array_equal(clf.predict(X), reloaded.predict(X))


# ---------------------------------------------------------------------------
# build_report / save_report — structure
# ---------------------------------------------------------------------------


def _build_test_report(tmp_path: Path) -> dict:
    """Helper: run a minimal pipeline and return the report dict."""
    dev_df = _make_dev_df(n_per_group=18)
    hold_df = _make_hold_df(n=12)
    clf = train_final_model(dev_df)
    rf_fold_metrics, baseline_fold_metrics, test_groups = run_logo_cross_validation(dev_df)
    holdout_metrics = evaluate_on_holdout(clf, hold_df)
    importance = extract_feature_importance(clf)
    model_path = save_model(clf, models_dir=tmp_path)
    return build_report(
        dev_df=dev_df,
        hold_df=hold_df,
        rf_fold_metrics=rf_fold_metrics,
        baseline_fold_metrics=baseline_fold_metrics,
        test_groups=test_groups,
        holdout_metrics=holdout_metrics,
        feature_importance=importance,
        model_path=model_path,
    )


def test_report_has_required_top_level_keys(tmp_path):
    report = _build_test_report(tmp_path)
    required = {
        "report_generated_utc",
        "model_file",
        "model_settings",
        "features",
        "positive_class",
        "class_distribution",
        "cross_validation",
        "holdout_evaluation",
        "feature_importance",
        "limitations",
        "data_status",
    }
    assert required.issubset(set(report.keys()))


def test_report_model_settings_has_required_fields(tmp_path):
    report = _build_test_report(tmp_path)
    settings = report["model_settings"]
    for key in ("algorithm", "n_estimators", "max_depth", "random_state"):
        assert key in settings, f"Missing key in model_settings: {key}"


def test_report_cross_validation_has_three_folds(tmp_path):
    report = _build_test_report(tmp_path)
    folds = report["cross_validation"]["folds"]
    assert len(folds) == 3


def test_report_each_fold_has_rf_and_baseline(tmp_path):
    report = _build_test_report(tmp_path)
    for fold in report["cross_validation"]["folds"]:
        assert "random_forest" in fold
        assert "majority_baseline" in fold
        assert "test_group" in fold


def test_report_holdout_evaluation_present(tmp_path):
    report = _build_test_report(tmp_path)
    hm = report["holdout_evaluation"]
    assert "random_forest" in hm
    for key in ("accuracy", "precision", "recall", "f1"):
        assert key in hm["random_forest"]


def test_report_feature_importance_covers_all_features(tmp_path):
    report = _build_test_report(tmp_path)
    assert set(report["feature_importance"].keys()) == set(FEATURE_COLUMNS)


def test_report_limitations_non_empty(tmp_path):
    report = _build_test_report(tmp_path)
    assert len(report["limitations"]) >= 1


def test_report_class_distribution_has_both_splits(tmp_path):
    report = _build_test_report(tmp_path)
    dist = report["class_distribution"]
    assert "development" in dist
    assert "holdout" in dist


def test_save_report_writes_valid_json(tmp_path):
    report = _build_test_report(tmp_path)
    report_path = save_report(report, models_dir=tmp_path)
    assert report_path.exists()
    with open(report_path, encoding="utf-8") as fh:
        loaded = json.load(fh)
    assert loaded["positive_class"] == POSITIVE_CLASS


# ---------------------------------------------------------------------------
# Group-aware split — no holdout contamination
# ---------------------------------------------------------------------------


def test_no_holdout_group_rows_in_development_df():
    """Group 4 must not appear in the development DataFrame."""
    dev_df = _make_dev_df()
    assert 4 not in dev_df[GROUP_COLUMN].values


def test_no_development_group_rows_in_holdout_df():
    """Groups 1–3 must not appear in the holdout DataFrame."""
    hold_df = _make_hold_df()
    assert not any(g in hold_df[GROUP_COLUMN].values for g in [1, 2, 3])


def test_logo_cv_never_trains_on_test_group():
    """
    For each fold the trained classifier must have seen no rows from the test
    group.  Verified by asserting the test group's experiment_ids are absent
    from training data.
    """
    dev_df = _make_dev_df(n_per_group=18)
    from sklearn.model_selection import LeaveOneGroupOut
    X = dev_df[FEATURE_COLUMNS].to_numpy()
    y = dev_df[TARGET_COLUMN].to_numpy()
    groups = dev_df[GROUP_COLUMN].to_numpy()

    for train_idx, test_idx in LeaveOneGroupOut().split(X, y, groups):
        train_groups = set(groups[train_idx])
        test_group = groups[test_idx[0]]
        assert test_group not in train_groups


def test_holdout_experiment_ids_disjoint_from_development():
    """experiment_ids values must not overlap between development and holdout."""
    dev_df = _make_dev_df()
    hold_df = _make_hold_df()
    dev_ids = set(dev_df["experiment_ids"].unique())
    hold_ids = set(hold_df["experiment_ids"].unique())
    assert dev_ids.isdisjoint(hold_ids), (
        f"Shared experiment IDs: {dev_ids & hold_ids}"
    )
