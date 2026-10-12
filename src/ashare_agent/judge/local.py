"""Trainable CPU baseline: character TF-IDF, logistic decision, time-held calibration."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import joblib
import numpy as np
from numpy.typing import NDArray
from scipy.optimize import minimize_scalar
from scipy.special import logsumexp
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression

from ashare_agent.domain import utc

from .core import (
    DecisionResult,
    Question,
    TrainingExample,
    abstention,
    decision_from_distribution,
)


def _logits(model: LogisticRegression, features: object) -> NDArray[np.float64]:
    raw = np.asarray(model.decision_function(features), dtype=np.float64)
    # sklearn binary log odds corresponds to softmax([0, log_odds]).
    return np.column_stack([np.zeros_like(raw), raw]) if raw.ndim == 1 else raw


def _softmax(logits: NDArray[np.float64], temperature: float) -> NDArray[np.float64]:
    scaled = logits / temperature
    return np.asarray(np.exp(scaled - logsumexp(scaled, axis=1, keepdims=True)), dtype=np.float64)


class LocalTextJudge:
    """One fitted classifier per immutable question/schema, without pretrained weights."""

    backend = "tfidf_char_logistic"

    def __init__(
        self, *, version: str = "local-judge-v1", minimum_probability: float = 0.0
    ) -> None:
        if not np.isfinite(minimum_probability) or not 0 <= minimum_probability <= 1:
            raise ValueError("minimum_probability must be in [0,1]")
        self.version = version
        self.minimum_probability = minimum_probability
        self.question: Question | None = None
        self.vectorizer: TfidfVectorizer | None = None
        self.classifier: LogisticRegression | None = None
        self.temperature: float | None = None
        self.metadata: dict[str, object] = {}

    def fit(
        self,
        examples: Sequence[TrainingExample],
        question: Question,
        *,
        calibration_start: datetime,
        cutoff: datetime,
        minimum_per_class: int = 2,
    ) -> LocalTextJudge:
        """Train on resolved pre-calibration examples, calibrate only on later labels.

        Train resolutions must predate calibration_start. Calibration resolutions
        must be <=cutoff. Unresolved/future labels never enter either fit.
        """
        start, end = utc(calibration_start), utc(cutoff)
        if start >= end or minimum_per_class < 1:
            raise ValueError("Invalid calibration interval/minimum class count")
        if len({example.id for example in examples}) != len(examples):
            raise ValueError("Duplicate training example identities")
        train = [
            example
            for example in examples
            if example.resolved_at is not None
            and example.label is not None
            and utc(example.observed_at) < start
            and utc(example.resolved_at) < start
        ]
        calibration = [
            example
            for example in examples
            if example.resolved_at is not None
            and example.label is not None
            and start <= utc(example.observed_at) < end
            and utc(example.resolved_at) <= end
        ]
        for stage, samples in (("train", train), ("calibration", calibration)):
            counts = Counter(example.label for example in samples)
            if set(counts) != set(question.labels) or any(
                count < minimum_per_class for count in counts.values()
            ):
                raise ValueError(f"{stage} needs every question class >= {minimum_per_class} times")
        # Identical text cannot appear on both sides of the calibration split.
        if {example.text for example in train} & {example.text for example in calibration}:
            raise ValueError(
                "Duplicate texts across train/calibration contaminate held-out evaluation"
            )
        vectorizer = TfidfVectorizer(analyzer="char", ngram_range=(2, 4), max_features=20000)
        classifier = LogisticRegression(max_iter=1000, random_state=7)
        classifier.fit(
            vectorizer.fit_transform([example.text for example in train]),
            [example.label for example in train],
        )
        classes = tuple(str(value) for value in classifier.classes_)
        targets = np.asarray([classes.index(str(example.label)) for example in calibration])
        logits = _logits(
            classifier, vectorizer.transform([example.text for example in calibration])
        )

        def objective(log_temperature: float) -> float:
            scaled = logits / np.exp(log_temperature)
            loss = logsumexp(scaled, axis=1) - scaled[np.arange(len(targets)), targets]
            return float(loss.mean())

        optimized = minimize_scalar(objective, bounds=(-3.0, 3.0), method="bounded")
        if not optimized.success or not np.isfinite(optimized.fun):
            raise ValueError("Independent temperature calibration failed")
        self.question, self.vectorizer, self.classifier = question, vectorizer, classifier
        self.temperature = float(np.exp(optimized.x))
        self.metadata = {
            "backend": self.backend,
            "backend_version": self.version,
            "calibration_status": "calibrated",
            "temperature": self.temperature,
            "train_ids": [example.id for example in train],
            "calibration_ids": [example.id for example in calibration],
            "excluded_examples": len(examples) - len(train) - len(calibration),
            "train_max_resolved_at": max(
                utc(example.resolved_at).isoformat()
                for example in train
                if example.resolved_at is not None
            ),
            "calibration_start": start.isoformat(),
            "fit_cutoff": end.isoformat(),
            "calibration_nll": float(optimized.fun),
            "financial_validity": "unestablished; needs financial-domain held-out labels",
        }
        return self

    def predict(self, text: str, question: Question) -> DecisionResult:
        if not text.strip():
            return abstention(question, self.backend, self.version, "empty_input")
        if (
            self.question is None
            or self.vectorizer is None
            or self.classifier is None
            or self.temperature is None
        ):
            return abstention(question, self.backend, self.version, "model_not_fitted")
        if question != self.question:
            return abstention(question, self.backend, self.version, "question_schema_not_trained")
        features = self.vectorizer.transform([text])
        if features.nnz == 0:
            return abstention(question, self.backend, self.version, "out_of_vocabulary_input")
        probabilities = _softmax(_logits(self.classifier, features), self.temperature)[0]
        distribution = {
            str(label): float(value)
            for label, value in zip(self.classifier.classes_, probabilities, strict=True)
        }
        return decision_from_distribution(
            question,
            distribution,
            backend=self.backend,
            version=self.version,
            calibration_status="calibrated",
            minimum_probability=self.minimum_probability,
        )

    def save(self, path: str | Path) -> None:
        if self.temperature is None:
            raise ValueError("Cannot save an unfitted judge")
        joblib.dump(self, Path(path))

    @classmethod
    def load(cls, path: str | Path, *, trusted: bool = False) -> LocalTextJudge:
        if not trusted:
            raise ValueError("joblib requires trusted=True")
        model: object = joblib.load(Path(path))
        if not isinstance(model, cls) or model.temperature is None:
            raise ValueError("Not a fitted LocalTextJudge artifact")
        return model
