"""Unit tests for runtime ML inference using synthetic data."""

import joblib
import numpy as np
import pytest

from sklearn.ensemble import RandomForestClassifier
from sklearn.exceptions import NotFittedError

from ml.runtime_inference import RuntimeInference


@pytest.fixture
def model():
    X = np.array([
        [1, 1, 1],
        [5, 2, 5],
        [10, 3, 10],
        [85, 40, 85],
        [95, 50, 95],
        [99, 60, 99],
    ])

    y = [
        "NORMAL", "NORMAL", "NORMAL",
        "CONGESTION", "CONGESTION", "CONGESTION",
    ]

    return RandomForestClassifier(
        n_estimators=10,
        random_state=42,
    ).fit(X, y)


@pytest.fixture
def runtime(model):
    return RuntimeInference(model)


def test_prediction_matches_model(runtime, model):
    result = runtime.predict(
        tx_throughput_mbps=85,
        rx_throughput_mbps=40,
        utilization_pct=85,
    )

    row = np.array([[85, 40, 85]])
    index = list(model.classes_).index("CONGESTION")

    assert result.label == model.predict(row)[0]
    assert result.congestion_score == pytest.approx(
        model.predict_proba(row)[0][index]
    )


def test_feature_order(runtime, model, monkeypatch):
    captured = {}
    original = model.predict

    def capture(row):
        captured["row"] = row.copy()
        return original(row)

    monkeypatch.setattr(model, "predict", capture)

    runtime.predict(
        utilization_pct=75,
        rx_throughput_mbps=35,
        tx_throughput_mbps=80,
    )

    np.testing.assert_array_equal(
        captured["row"], [[80, 35, 75]]
    )


@pytest.mark.parametrize("feature", [
    "tx_throughput_mbps",
    "rx_throughput_mbps",
    "utilization_pct",
])
@pytest.mark.parametrize("bad_value", [
    -1, float("nan"), float("inf"),
    float("-inf"), True, "50", None,
])
def test_invalid_features(runtime, feature, bad_value):
    values = {
        "tx_throughput_mbps": 50,
        "rx_throughput_mbps": 20,
        "utilization_pct": 50,
    }

    values[feature] = bad_value

    with pytest.raises(ValueError):
        runtime.predict(**values)


def test_utilization_above_100_rejected(runtime):
    with pytest.raises(ValueError):
        runtime.predict(
            tx_throughput_mbps=100,
            rx_throughput_mbps=20,
            utilization_pct=101,
        )


@pytest.mark.parametrize("value", [0, 100])
def test_valid_boundary_values(runtime, value):
    result = runtime.predict(
        tx_throughput_mbps=value,
        rx_throughput_mbps=value,
        utilization_pct=value,
    )

    assert result.label in {"NORMAL", "CONGESTION"}
    assert 0 <= result.congestion_score <= 1


def test_unfitted_model_rejected():
    with pytest.raises(NotFittedError):
        RuntimeInference(RandomForestClassifier())


def test_wrong_model_type_rejected():
    with pytest.raises(ValueError):
        RuntimeInference(object())


def test_wrong_feature_count_rejected(model):
    model.n_features_in_ = 4

    with pytest.raises(ValueError, match="feature count"):
        RuntimeInference(model)


def test_wrong_classes_rejected(model):
    model.classes_ = np.array(["NORMAL", "OTHER"])

    with pytest.raises(ValueError, match="classes"):
        RuntimeInference(model)


def test_load_from_pointer(tmp_path, model):
    model_path = tmp_path / "model.joblib"
    joblib.dump(model, model_path)

    pointer = tmp_path / "current_model.txt"
    pointer.write_text(str(model_path), encoding="utf-8")

    runtime = RuntimeInference.from_pointer(pointer)

    result = runtime.predict(
        tx_throughput_mbps=90,
        rx_throughput_mbps=40,
        utilization_pct=90,
    )

    assert 0 <= result.congestion_score <= 1


def test_missing_pointer_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        RuntimeInference.from_pointer(tmp_path / "missing.txt")


def test_empty_pointer_rejected(tmp_path):
    pointer = tmp_path / "current_model.txt"
    pointer.write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="empty"):
        RuntimeInference.from_pointer(pointer)


def test_missing_model_rejected(tmp_path):
    pointer = tmp_path / "current_model.txt"
    pointer.write_text(
        str(tmp_path / "missing.joblib"), encoding="utf-8"
    )

    with pytest.raises(FileNotFoundError):
        RuntimeInference.from_pointer(pointer)


@pytest.mark.parametrize("probabilities", [
    [[float("nan"), 0.5]],
    [[-0.1, 1.1]],
    [[0.2, 0.2]],
    [[1.0]],
])
def test_invalid_probability_output_rejected(
    runtime, model, monkeypatch, probabilities
):
    monkeypatch.setattr(
        model, "predict_proba",
        lambda row: np.array(probabilities),
    )

    with pytest.raises(ValueError):
        runtime.predict(
            tx_throughput_mbps=50,
            rx_throughput_mbps=20,
            utilization_pct=50,
        )
