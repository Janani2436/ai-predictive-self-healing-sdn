"""Runtime congestion-state classification using a trusted local model."""

from dataclasses import dataclass
from pathlib import Path
from numbers import Real
import math

import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.utils.validation import check_is_fitted

from ml.train_model import (
    FEATURE_COLUMNS,
    POSITIVE_CLASS,
    NEGATIVE_CLASS,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POINTER = PROJECT_ROOT / "ml/models/current_model.txt"


@dataclass(frozen=True)
class InferenceResult:
    """Current scenario classification, not a future prediction."""

    label: str
    congestion_score: float


def _validate_feature(name, value, maximum=None):
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, Real):
        raise ValueError(f"{name} must be numeric.")

    value = float(value)

    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative.")

    if maximum is not None and value > maximum:
        raise ValueError(f"{name} must not exceed {maximum}.")

    return value


class RuntimeInference:
    """Load a fitted model once and classify validated measurements."""

    def __init__(self, model):
        if not isinstance(model, RandomForestClassifier):
            raise ValueError("Expected RandomForestClassifier.")

        check_is_fitted(model)

        if model.n_features_in_ != len(FEATURE_COLUMNS):
            raise ValueError("Model feature count mismatch.")

        classes = list(model.classes_)

        if len(classes) != 2 or set(classes) != {
            POSITIVE_CLASS, NEGATIVE_CLASS
        }:
            raise ValueError("Unexpected model classes.")

        if hasattr(model, "feature_names_in_"):
            if list(model.feature_names_in_) != list(FEATURE_COLUMNS):
                raise ValueError("Model feature order mismatch.")

        self._model = model
        self._congestion_index = classes.index(POSITIVE_CLASS)

    @classmethod
    def from_pointer(cls, pointer=DEFAULT_POINTER):
        """Load only a trusted, locally generated joblib artifact."""
        pointer = Path(pointer)

        reference = pointer.read_text(encoding="utf-8").strip()

        if not reference:
            raise ValueError("Model pointer is empty.")

        model_path = Path(reference)

        if not model_path.is_absolute():
            model_path = PROJECT_ROOT / model_path

        if model_path.suffix.lower() != ".joblib":
            raise ValueError("Expected a .joblib model file.")

        if not model_path.is_file():
            raise FileNotFoundError(model_path)

        return cls(joblib.load(model_path))

    def predict(
        self,
        *,
        tx_throughput_mbps,
        rx_throughput_mbps,
        utilization_pct,
    ):
        """Classify one validated port observation."""

        features = {
            "tx_throughput_mbps": _validate_feature(
                "tx_throughput_mbps", tx_throughput_mbps
            ),
            "rx_throughput_mbps": _validate_feature(
                "rx_throughput_mbps", rx_throughput_mbps
            ),
            "utilization_pct": _validate_feature(
                "utilization_pct", utilization_pct, maximum=100
            ),
        }

        row = np.array(
            [[features[name] for name in FEATURE_COLUMNS]],
            dtype=float,
        )

        if hasattr(self._model, "feature_names_in_"):
            import pandas as pd
            row = pd.DataFrame(row, columns=FEATURE_COLUMNS)

        labels = self._model.predict(row)
        probabilities = np.asarray(
            self._model.predict_proba(row), dtype=float
        )

        if len(labels) != 1:
            raise ValueError("Unexpected prediction shape.")

        if probabilities.shape != (1, 2):
            raise ValueError("Unexpected probability shape.")

        if (
            not np.isfinite(probabilities).all()
            or (probabilities < 0).any()
            or (probabilities > 1).any()
            or not np.isclose(probabilities.sum(), 1.0)
        ):
            raise ValueError("Invalid model probabilities.")

        label = str(labels[0])

        if label not in {POSITIVE_CLASS, NEGATIVE_CLASS}:
            raise ValueError("Unexpected prediction label.")

        return InferenceResult(
            label=label,
            congestion_score=float(
                probabilities[0, self._congestion_index]
            ),
        )
