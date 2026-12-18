"""Checkpoint primitives independent of schemas and serving integration."""

from __future__ import annotations

import hashlib
import json
import math
import re
import tomllib
from pathlib import Path
from typing import Any

import msgspec
import torch
from safetensors import safe_open
from safetensors.torch import load_file
from sglang_activation_monitor_core.schemas import (
    CovarianceCheckpoint,
    CovariancePowerNormalization,
    MeanMaxCheckpoint,
    ModelIdentity,
    OutputSpec,
    SpanPatterns,
)

_HOOK_PATTERNS = (
    # Post-input-layernorm attention input: e.g. model.model.layers.48.self_attn@input
    (
        re.compile(r"^(?:.+\.)?layers\.(\d+)\.(?:self_attn@input|input_layernorm@output)$"),
        lambda m: f"layer.{m.group(1)}.attn_input",
    ),
    # Pre-layer residual stream: e.g. model.model.layers.48@input
    (
        re.compile(r"^(?:.+\.)?layers\.(\d+)@input$"),
        lambda m: f"layer.{m.group(1)}.input",
    ),
    # Final pre-norm residual stream: e.g. model.model.norm@input
    (
        re.compile(r"^(?:.+\.)?norm@input$"),
        lambda _m: "model.final_residual",
    ),
)


def normalize_tap_id(raw: str) -> str:
    """Normalize a canonical tap ID or PyTorch/HF module hook path to a tap ID."""
    value = raw.strip()
    if not value:
        raise ValueError("Activation tap ID must be nonempty")
    for pattern, formatter in _HOOK_PATTERNS:
        match = pattern.fullmatch(value)
        if match is not None:
            return formatter(match)
    return value


def config_digest(raw: bytes) -> str:
    # Hash the original JSON, retaining explicit defaults and artifact metadata.
    return hashlib.sha256(
        json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def load_weights(path: Path, expected_digest: str | None, *, description: str):
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if expected_digest and digest != expected_digest.lower():
        raise ValueError(f"{description} weights do not match their SHA-256 digest")
    return load_file(path, device="cpu"), digest


def load_checkpoint(
    path: Path, schema, *, raw: bytes | None = None, description="Monitor"
):
    if raw is None:
        raw = (path / "config.json").read_bytes()
    config = msgspec.json.decode(raw, type=schema)
    weights_path = Path(config.weights)
    if weights_path.is_absolute() or ".." in weights_path.parts:
        raise ValueError(
            f"{description} weights must remain inside the checkpoint directory"
        )
    # Reject manifest traversal, not trusted artifact symlinks (e.g. HF snapshots).
    weights, digest = load_weights(
        path / weights_path, config.weights_sha256, description=description
    )
    return config, weights, config_digest(raw), digest


def _parse_span_patterns(raw: Any) -> SpanPatterns:
    if not isinstance(raw, dict) or "opening" not in raw or "closing" not in raw:
        raise ValueError("span_patterns must be an object with 'opening' and 'closing'")

    def _convert_seq(seq: Any, label: str) -> tuple[int | tuple[int, ...], ...]:
        if not isinstance(seq, list) or not seq:
            raise ValueError(f"span_patterns.{label} must be a nonempty list")
        out: list[int | tuple[int, ...]] = []
        for item in seq:
            if type(item) is int:
                out.append(item)
            elif isinstance(item, list):
                out.append(tuple(item))
            else:
                raise ValueError(
                    f"span_patterns.{label} entries must be int or list of ints"
                )
        return tuple(out)

    return SpanPatterns(
        opening=_convert_seq(raw["opening"], "opening"),
        closing=_convert_seq(raw["closing"], "closing"),
    )


def _discover_tap_from_manifest(file_path: Path) -> str | None:
    """Resolve tap/hook path from a sibling or parent probes.toml manifest, if any."""
    resolved = file_path.resolve()
    for base in (file_path.parent, file_path.parent.parent):
        manifest = base / "probes.toml"
        if not manifest.is_file():
            continue
        try:
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        for entry in data.get("probes", ()):
            if not isinstance(entry, dict) or "path" not in entry:
                continue
            entry_path = (base / entry["path"]).resolve()
            if entry_path == resolved:
                raw_tap = entry.get("tap_id") or entry.get("hook_path")
                if isinstance(raw_tap, str) and raw_tap.strip():
                    return normalize_tap_id(raw_tap)
    return None


def _resolve_safetensors_taps(
    path: Path,
    metadata: dict[str, str],
    explicit_tap_ids: tuple[str, ...] | None,
) -> tuple[str, ...]:
    if explicit_tap_ids is not None:
        return tuple(normalize_tap_id(t) for t in explicit_tap_ids)
    if "tap_ids" in metadata:
        parsed = json.loads(metadata["tap_ids"])
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ValueError("Safetensors 'tap_ids' metadata must be a JSON string list")
        return tuple(normalize_tap_id(t) for t in parsed)
    for key in ("tap_id", "hook_path"):
        if key in metadata and metadata[key].strip():
            return (normalize_tap_id(metadata[key]),)
    discovered = _discover_tap_from_manifest(path)
    if discovered is not None:
        return (discovered,)
    raise ValueError(
        f"Standalone safetensors checkpoint {path} declares no tap_ids/hook_path "
        "and has no matching probes.toml entry; supply tap_ids explicitly"
    )


def load_safetensors_checkpoint(
    path: Path,
    *,
    covariance_schema=CovarianceCheckpoint,
    meanmax_schema=MeanMaxCheckpoint,
    output_spec_type=OutputSpec,
    tap_ids: tuple[str, ...] | None = None,
    description: str = "Monitor",
):
    """Load a self-contained format_version=2 .safetensors checkpoint.

    Reads embedded ``__metadata__`` (``format_version``, ``aggregation``,
    optional ``base_model``, ``threshold``, ``tap_ids`` / ``hook_path``) and
    infers tensor dimensions directly from the stored weights.
    """
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    with safe_open(str(path), framework="pt", device="cpu") as handle:
        metadata = handle.metadata() or {}
        weights = {key: handle.get_tensor(key) for key in handle.keys()}

    raw_version = metadata.get("format_version")
    if raw_version != "2":
        raise ValueError(
            f"{description} standalone safetensors checkpoint requires "
            f"format_version='2', got {raw_version!r}"
        )
    if "aggregation" not in metadata:
        raise ValueError(
            f"{description} safetensors checkpoint is missing 'aggregation' metadata"
        )
    aggregation = json.loads(metadata["aggregation"])
    if not isinstance(aggregation, dict):
        raise ValueError(
            f"{description} safetensors 'aggregation' metadata must be a JSON object"
        )
    agg_type = aggregation.get("type")
    resolved_taps = _resolve_safetensors_taps(path, metadata, tap_ids)
    base_model_id = metadata.get("base_model") or None
    threshold = None
    if "threshold" in metadata:
        threshold = float(metadata["threshold"])
        if not math.isfinite(threshold):
            raise ValueError(f"{description} threshold must be finite")
    span_patterns = (
        _parse_span_patterns(aggregation["span_patterns"])
        if aggregation.get("span_patterns") is not None
        else None
    )

    if "weight" not in weights or weights["weight"].ndim != 2:
        raise ValueError(f"{description} safetensors checkpoint requires 2D 'weight'")
    proj_rows, hidden_size = weights["weight"].shape

    if agg_type == "covariance":
        readout = weights.get("aggregation.readout")
        if readout is None or readout.ndim != 3 or readout.shape[1] != readout.shape[2]:
            raise ValueError(
                f"{description} covariance checkpoint requires 3D square 'aggregation.readout'"
            )
        classes, rank, _ = readout.shape
        if proj_rows == 2 * rank:
            shared_projection = False
        elif proj_rows == rank:
            shared_projection = True
        else:
            raise ValueError(
                f"{description} weight rows ({proj_rows}) must be {rank} or {2 * rank} for rank {rank}"
            )
        centered = bool(aggregation.get("centered", False))
        mat_norm_raw = aggregation.get("matrix_normalization")
        if mat_norm_raw is None and "matrix_normalization" not in aggregation:
            # v2 standalone covariance checkpoints default to row/column energy power scaling.
            matrix_normalization: CovariancePowerNormalization | None = (
                CovariancePowerNormalization()
            )
        elif mat_norm_raw is None:
            matrix_normalization = None
        else:
            matrix_normalization = msgspec.convert(
                mat_norm_raw, type=CovariancePowerNormalization
            )
        positive_raw = aggregation.get("positive")
        if positive_raw is not None:
            positive_classes = tuple(positive_raw)
            outputs = (output_spec_type("score", "logit"),)
            readout_classes: int | None = classes
        else:
            positive_classes = None
            outputs = tuple(
                output_spec_type(f"class_{i}", "logit") for i in range(classes)
            )
            readout_classes = None

        config = covariance_schema(
            format_version=1,
            architecture="covariance",
            base_model=ModelIdentity(id=base_model_id, revision=None),
            weights=path.name,
            tap_ids=resolved_taps,
            outputs=outputs,
            hidden_size=hidden_size,
            rank=rank,
            normalization=None,
            compute_dtype="float32",
            weights_dtype="float32",
            centered=centered,
            shared_projection=shared_projection,
            matrix_normalization=matrix_normalization,
            positive_classes=positive_classes,
            readout_classes=readout_classes,
            span_patterns=span_patterns,
            threshold=threshold,
        )
    elif agg_type == "meanmax":
        window = aggregation.get("window")
        if type(window) is not int or window <= 0:
            raise ValueError(
                f"{description} meanmax checkpoint requires positive integer 'window'"
            )
        outputs = (
            (output_spec_type("score", "logit"),)
            if proj_rows == 1
            else tuple(
                output_spec_type(f"score_{i}", "logit") for i in range(proj_rows)
            )
        )
        config = meanmax_schema(
            format_version=1,
            architecture="meanmax",
            base_model=ModelIdentity(id=base_model_id, revision=None),
            weights=path.name,
            tap_ids=resolved_taps,
            outputs=outputs,
            hidden_size=hidden_size,
            window=window,
            normalization=None,
            span_patterns=span_patterns,
            compute_dtype="float32",
            weights_dtype="float32",
            threshold=threshold,
        )
    else:
        raise ValueError(
            f"Unsupported standalone safetensors aggregation type: {agg_type!r}"
        )

    canonical = msgspec.json.encode(config)
    return config, weights, config_digest(canonical), digest


def validate_tensors(tensors, shapes):
    if tensors.keys() != shapes.keys():
        raise ValueError("Checkpoint tensor names do not match its architecture")
    for name, shape in shapes.items():
        tensor = tensors[name]
        if (
            tensor.shape != shape
            or tensor.dtype != torch.float32
            or not torch.isfinite(tensor).all()
        ):
            raise ValueError(
                f"Invalid checkpoint tensor {name!r}; expected float32 {shape}"
            )


def mlp_tensor_shapes(config):
    shapes = {
        "feature.weight": (config.feature_size, config.hidden_size),
        "feature.bias": (config.feature_size,),
        "readout.weight": (len(config.outputs), config.feature_size),
        "readout.bias": (len(config.outputs),),
    }
    if config.normalization is not None:
        shapes["input_norm.weight"] = (config.hidden_size,)
    return shapes


def covariance_tensor_shapes(config):
    shapes = {
        "weight": (config.projection_size, config.hidden_size),
        "bias": (config.projection_size,),
        "aggregation.readout": (
            config.num_readout_classes,
            config.rank,
            config.rank,
        ),
        "aggregation.bias": (config.num_readout_classes,),
    }
    if config.normalization is not None:
        shapes["input_norm.weight"] = (config.hidden_size,)
    return shapes


def meanmax_tensor_shapes(config):
    shapes = {
        "weight": (len(config.outputs), config.hidden_size),
        "bias": (len(config.outputs),),
    }
    if config.normalization is not None:
        shapes["input_norm.weight"] = (config.hidden_size,)
    return shapes
