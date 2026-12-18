"""Portable, validated checkpoint metadata shared by export and scoring."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import msgspec
import torch
from sglang_activation_monitor_core.checkpoint import (
    config_digest as compute_config_digest,
)
from sglang_activation_monitor_core.checkpoint import (
    covariance_tensor_shapes,
)
from sglang_activation_monitor_core.checkpoint import load_checkpoint as load_artifact
from sglang_activation_monitor_core.checkpoint import (
    load_safetensors_checkpoint,
    meanmax_tensor_shapes,
    mlp_tensor_shapes,
    normalize_tap_id,
    validate_tensors,
)
from sglang_activation_monitor_core.linear import LinearProjection
from sglang_activation_monitor_core.schemas import (
    CovarianceCheckpoint as BaseCovarianceCheckpoint,
)
from sglang_activation_monitor_core.schemas import (
    LinearCheckpoint,
)
from sglang_activation_monitor_core.schemas import (
    MeanMaxCheckpoint as BaseMeanMaxCheckpoint,
)
from sglang_activation_monitor_core.schemas import MLPCheckpoint as BaseMLPCheckpoint
from sglang_activation_monitor_core.schemas import ModelIdentity as ModelIdentity
from sglang_activation_monitor_core.schemas import OutputSpec as BaseOutputSpec
from sglang_activation_monitor_core.schemas import RMSNormalization as RMSNormalization
from sglang_activation_monitor_core.schemas import (
    validate_monitor_specs,
)


class OutputSpec(BaseOutputSpec, forbid_unknown_fields=True):
    pass


def _validate_tap(tap_ids):
    if len(tap_ids) != 1 or not tap_ids[0]:
        raise ValueError("Sidecar probes require one nonempty activation tap")


class MLPCheckpoint(BaseMLPCheckpoint):
    """Keep the sidecar's strict output metadata and single nonempty tap."""

    outputs: tuple[OutputSpec, ...]

    def __post_init__(self):
        _validate_tap(self.tap_ids)
        super().__post_init__()

    def tensor_shapes(self):
        return mlp_tensor_shapes(self)


class CovarianceCheckpoint(BaseCovarianceCheckpoint):
    """Keep the sidecar's strict output metadata and single nonempty tap."""

    outputs: tuple[OutputSpec, ...]

    def __post_init__(self):
        _validate_tap(self.tap_ids)
        super().__post_init__()

    def tensor_shapes(self):
        return covariance_tensor_shapes(self)


class MeanMaxCheckpoint(BaseMeanMaxCheckpoint):
    """Keep the sidecar's strict output metadata and single nonempty tap."""

    outputs: tuple[OutputSpec, ...]

    def __post_init__(self):
        _validate_tap(self.tap_ids)
        super().__post_init__()

    def tensor_shapes(self):
        return meanmax_tensor_shapes(self)


class ProbeCheckpoint(msgspec.Struct, forbid_unknown_fields=True):
    format_version: Literal[1]
    architecture: Literal["mingru", "local_attention_mingru"]
    base_model: ModelIdentity
    weights: str
    tap_ids: tuple[str, ...]
    outputs: tuple[OutputSpec, ...]
    hidden_size: int
    feature_size: int
    memory_size: int
    input_dtype: Literal["float32", "bfloat16"]
    compute_dtype: Literal["float32", "bfloat16"]
    weights_dtype: Literal["float32"] = "float32"
    weights_sha256: str | None = None
    rms_epsilon: float = 1e-6
    pool_window: int = 1
    num_heads: int = 0
    head_size: int = 0
    window_size: int = 0
    query_scale_reference: float = 2048.0
    query_scale_exponent: float = 0.1

    def __post_init__(self):
        _validate_tap(self.tap_ids)
        validate_monitor_specs(self.tap_ids, self.outputs)
        if Path(self.weights).is_absolute():
            raise ValueError("Probe weights must be relative to the checkpoint")
        if min(self.hidden_size, self.feature_size, self.memory_size) <= 0:
            raise ValueError("Probe dimensions must be positive")
        if not math.isfinite(self.rms_epsilon) or self.rms_epsilon <= 0:
            raise ValueError("RMS epsilon must be finite and positive")
        if self.pool_window <= 0:
            raise ValueError("Pooling window must be positive")
        if self.architecture == "local_attention_mingru":
            if min(self.num_heads, self.head_size, self.window_size) <= 0:
                raise ValueError("Attention dimensions must be positive")
            if (
                not math.isfinite(self.query_scale_reference)
                or self.query_scale_reference <= 0
                or not math.isfinite(self.query_scale_exponent)
                or self.pool_window != 1
            ):
                raise ValueError("Invalid attention scaling or pooling configuration")
        elif any((self.num_heads, self.head_size, self.window_size)):
            raise ValueError("minGRU checkpoints do not have an attention window")

    def tensor_shapes(self):
        c = self
        shapes = {
            "input_norm.weight": (c.hidden_size,),
            "feature.weight": (c.feature_size, c.hidden_size),
            "feature.bias": (c.feature_size,),
            "memory.input_norm.weight": (c.feature_size,),
            "memory.gate.weight": (c.memory_size, c.feature_size),
            "memory.gate.bias": (c.memory_size,),
            "memory.candidate.weight": (c.memory_size, c.feature_size),
            "memory.candidate.bias": (c.memory_size,),
            "readout.weight": (len(c.outputs), c.memory_size),
            "readout.bias": (len(c.outputs),),
        }
        if c.architecture == "local_attention_mingru":
            width = c.num_heads * c.head_size
            shapes.update(
                {
                    "attention.input_norm.weight": (c.feature_size,),
                    "attention.qkv.weight": (4 * width, c.feature_size),
                    "attention.query_norm.weight": (c.head_size,),
                    "attention.key_norm.weight": (c.head_size,),
                    "attention.gate_bias": (c.num_heads,),
                    "attention.output.weight": (c.feature_size, width),
                    "attention.output_norm.weight": (c.feature_size,),
                    "memory.key.weight": (width, c.memory_size),
                    "memory.value.weight": (width, c.memory_size),
                    "memory.boost": (c.num_heads,),
                    "readout.weight": (len(c.outputs), c.feature_size),
                }
            )
        return shapes


@dataclass(frozen=True)
class LoadedCheckpoint:
    config: (
        ProbeCheckpoint
        | MLPCheckpoint
        | LinearCheckpoint
        | CovarianceCheckpoint
        | MeanMaxCheckpoint
    )
    weights: dict[str, torch.Tensor]
    config_digest: str
    weights_digest: str

    @property
    def compatibility_id(self) -> str:
        # Include the precision policy and all trained semantics, not file paths.
        return hashlib.sha256(
            f"sidecar-probe-v1:{self.config_digest}:{self.weights_digest}".encode()
        ).hexdigest()


def load_checkpoint(
    path: str | Path, *, tap_ids: tuple[str, ...] | None = None
) -> LoadedCheckpoint:
    path = Path(path)
    if path.is_file() or path.suffix.lower() == ".safetensors":
        config, weights, cfg_digest, digest = load_safetensors_checkpoint(
            path,
            covariance_schema=CovarianceCheckpoint,
            meanmax_schema=MeanMaxCheckpoint,
            output_spec_type=OutputSpec,
            tap_ids=tap_ids,
            description="Probe",
        )
        validate_tensors(weights, config.tensor_shapes())
        return LoadedCheckpoint(config, weights, cfg_digest, digest)

    raw = (path / "config.json").read_bytes()
    metadata = msgspec.json.decode(raw, type=dict)
    schema = {
        "linear": LinearCheckpoint,
        "mlp": MLPCheckpoint,
        "covariance": CovarianceCheckpoint,
        "meanmax": MeanMaxCheckpoint,
    }.get(metadata.get("architecture"), ProbeCheckpoint)
    config, weights, cfg_digest, digest = load_artifact(
        path, schema, raw=raw, description="Probe"
    )
    if tap_ids is not None:
        normalized = tuple(normalize_tap_id(t) for t in tap_ids)
        config = msgspec.structs.replace(config, tap_ids=normalized)
        cfg_digest = compute_config_digest(msgspec.json.encode(config))
    if isinstance(config, LinearCheckpoint):
        LinearProjection(config, weights)
    else:
        validate_tensors(weights, config.tensor_shapes())
    return LoadedCheckpoint(config, weights, cfg_digest, digest)
