"""Checkpoint metadata independent of engine integration."""

import math
from pathlib import Path
from typing import Any, Literal

import msgspec


class OutputSpec(msgspec.Struct, frozen=True):
    name: str
    score_type: str


class ModelIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    id: str | None
    revision: str | None = None

    def __post_init__(self):
        if self.id == "" or self.revision == "":
            raise ValueError("Explicit model IDs and revisions must be nonempty")


def validate_monitor_specs(
    tap_ids: tuple[str, ...], output_specs: tuple[OutputSpec, ...]
) -> None:
    if not tap_ids or len(set(tap_ids)) != len(tap_ids):
        raise ValueError("Activation monitor taps must be nonempty and unique")
    names = [output.name for output in output_specs]
    if (
        not names
        or len(set(names)) != len(names)
        or any(not output.name or not output.score_type for output in output_specs)
    ):
        raise ValueError("Activation monitor outputs must be nonempty and unique")


class RMSNormalization(msgspec.Struct, forbid_unknown_fields=True):
    type: Literal["rms_norm"]
    epsilon: float
    input_dtype: Literal["float32", "float16", "bfloat16"]
    output_dtype: Literal["float32", "float16", "bfloat16"]

    def __post_init__(self):
        if not math.isfinite(self.epsilon) or self.epsilon <= 0:
            raise ValueError("RMS normalization epsilon must be finite and positive")


TokenMatcher = int | tuple[int, ...]


def _validate_token_pattern(pattern: tuple[TokenMatcher, ...], label: str) -> None:
    if not pattern:
        raise ValueError(f"Span {label} pattern must be nonempty")
    for item in pattern:
        if type(item) is int:
            if item < 0:
                raise ValueError(
                    f"Span {label} pattern token IDs must be nonnegative ints"
                )
        elif isinstance(item, tuple):
            if (
                not item
                or any(type(token) is not int or token < 0 for token in item)
                or len(set(item)) != len(item)
            ):
                raise ValueError(
                    f"Span {label} alternatives must be unique nonnegative ints"
                )
        else:
            raise ValueError(
                f"Span {label} pattern entries must be int or tuple of ints"
            )


class SpanPatterns(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Token-ID sequence patterns that open and close a scoring span.

    Each position matches either one token ID or any ID in a tuple of
    alternatives. Matching an opening pattern starts a new span from the
    opener's rows; matching a closing pattern folds through the closer, emits
    the span score, and closes the span.
    """

    opening: tuple[TokenMatcher, ...]
    closing: tuple[TokenMatcher, ...]

    def __post_init__(self):
        _validate_token_pattern(self.opening, "opening")
        _validate_token_pattern(self.closing, "closing")


class CovariancePowerNormalization(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """Row/column energy power normalization: F_ij = C_ij / ((a_i + eps)(b_j + eps))^p."""

    type: Literal["row_col_energy"] = "row_col_energy"
    epsilon: float = 1e-4
    power: float = 0.1875

    def __post_init__(self):
        if not math.isfinite(self.epsilon) or self.epsilon <= 0:
            raise ValueError("Matrix normalization epsilon must be finite and positive")
        if not math.isfinite(self.power) or self.power < 0:
            raise ValueError(
                "Matrix normalization power must be finite and nonnegative"
            )


class MLPCheckpoint(msgspec.Struct, forbid_unknown_fields=True):
    format_version: Literal[1]
    architecture: Literal["mlp"]
    base_model: ModelIdentity
    weights: str
    tap_ids: tuple[str, ...]
    outputs: tuple[OutputSpec, ...]
    hidden_size: int
    feature_size: int
    normalization: RMSNormalization | None = None
    compute_dtype: Literal["float32", "float16", "bfloat16"] = "float32"
    weights_dtype: Literal["float32"] = "float32"
    weights_sha256: str | None = None

    def __post_init__(self):
        validate_monitor_specs(self.tap_ids, self.outputs)
        if len(self.tap_ids) != 1 or min(self.hidden_size, self.feature_size) <= 0:
            raise ValueError("MLP monitor needs one tap and positive dimensions")
        if Path(self.weights).is_absolute():
            raise ValueError("Monitor weights must be relative to the checkpoint")


class LinearCheckpoint(msgspec.Struct, forbid_unknown_fields=True):
    format_version: Literal[1]
    architecture: Literal["linear"]
    base_model: ModelIdentity
    weights: str
    tap_ids: tuple[str, ...]
    outputs: tuple[OutputSpec, ...]
    hidden_size: int | None = None
    weights_sha256: str | None = None
    weights_dtype: Literal["float32"] = "float32"
    normalization: dict[str, Any] = msgspec.field(default_factory=dict)

    def __post_init__(self):
        validate_monitor_specs(self.tap_ids, self.outputs)
        normalization = self.normalization.get("type", "none")
        if normalization not in ("none", "per_tap_standardization", "rms_norm"):
            raise ValueError(f"Unsupported linear normalization: {normalization!r}")
        if Path(self.weights).is_absolute():
            raise ValueError("Monitor weights must be relative to the checkpoint")


class CovarianceCheckpoint(msgspec.Struct, forbid_unknown_fields=True):
    format_version: Literal[1]
    architecture: Literal["covariance"]
    base_model: ModelIdentity
    weights: str
    tap_ids: tuple[str, ...]
    outputs: tuple[OutputSpec, ...]
    hidden_size: int
    rank: int
    normalization: RMSNormalization | None = None
    # [u, v] features cross the sidecar wire in this dtype;
    # FeatureArray has no float16, so a float16 probe would load and never be scored.
    compute_dtype: Literal["float32", "bfloat16"] = "float32"
    weights_dtype: Literal["float32"] = "float32"
    weights_sha256: str | None = None
    centered: bool = True
    shared_projection: bool = False
    matrix_normalization: CovariancePowerNormalization | None = None
    positive_classes: tuple[int, ...] | None = None
    readout_classes: int | None = None
    span_patterns: SpanPatterns | None = None
    threshold: float | None = None

    @property
    def num_readout_classes(self) -> int:
        return (
            self.readout_classes
            if self.readout_classes is not None
            else len(self.outputs)
        )

    @property
    def projection_size(self) -> int:
        return self.rank if self.shared_projection else 2 * self.rank

    def __post_init__(self):
        validate_monitor_specs(self.tap_ids, self.outputs)
        if len(self.tap_ids) != 1 or min(self.hidden_size, self.rank) <= 0:
            raise ValueError("Covariance monitor needs one tap and positive dimensions")
        if Path(self.weights).is_absolute():
            raise ValueError("Monitor weights must be relative to the checkpoint")
        if self.threshold is not None and not math.isfinite(self.threshold):
            raise ValueError("Monitor threshold must be finite")
        classes = self.num_readout_classes
        if classes <= 0:
            raise ValueError("Covariance readout_classes must be positive")
        if self.positive_classes is None:
            if self.readout_classes is not None and self.readout_classes != len(
                self.outputs
            ):
                raise ValueError(
                    "readout_classes must match outputs length when positive_classes is unset"
                )
        else:
            if len(self.outputs) != 1:
                raise ValueError(
                    "Covariance log-odds reduction requires exactly one declared output"
                )
            pos = self.positive_classes
            if (
                classes < 2
                or not 0 < len(set(pos)) == len(pos) < classes
                or any(type(c) is not int or not 0 <= c < classes for c in pos)
            ):
                raise ValueError(
                    f"positive_classes must be a nonempty proper subset of 0..{classes - 1}"
                )


class MeanMaxCheckpoint(msgspec.Struct, forbid_unknown_fields=True):
    format_version: Literal[1]
    architecture: Literal["meanmax"]
    base_model: ModelIdentity
    weights: str
    tap_ids: tuple[str, ...]
    outputs: tuple[OutputSpec, ...]
    hidden_size: int
    window: int
    normalization: RMSNormalization | None = None
    span_patterns: SpanPatterns | None = None
    compute_dtype: Literal["float32", "bfloat16"] = "float32"
    weights_dtype: Literal["float32"] = "float32"
    weights_sha256: str | None = None
    threshold: float | None = None

    def __post_init__(self):
        validate_monitor_specs(self.tap_ids, self.outputs)
        if len(self.tap_ids) != 1 or min(self.hidden_size, self.window) <= 0:
            raise ValueError("MeanMax monitor needs one tap and positive dimensions")
        if Path(self.weights).is_absolute():
            raise ValueError("Monitor weights must be relative to the checkpoint")
        if self.threshold is not None and not math.isfinite(self.threshold):
            raise ValueError("Monitor threshold must be finite")
