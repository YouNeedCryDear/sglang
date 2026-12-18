"""Cumulative second-moment / cross-covariance over projected [u, v] pairs."""

from __future__ import annotations

from collections.abc import Sequence

import torch
from sglang_activation_monitor_core.schemas import CovariancePowerNormalization
from sglang_activation_monitor_core.spans import CompiledSpanPatterns

# Bound FP64 (rows, rank, rank) scratch independently of the scoring call size.
_BLOCK_ROWS = 1024


def _split_uv(
    features: torch.Tensor, *, shared_projection: bool
) -> tuple[torch.Tensor, torch.Tensor]:
    if shared_projection:
        return features, features
    return features.chunk(2, dim=1)


def _readout_scores(
    cov: torch.Tensor,
    *,
    readout_weight: torch.Tensor,
    readout_bias: torch.Tensor,
    matrix_normalization: CovariancePowerNormalization | None,
    positive_classes: tuple[int, ...] | None,
) -> torch.Tensor:
    """Apply optional row/column energy power scaling, linear readout, and log-odds."""
    mat = cov.float()
    if matrix_normalization is not None:
        eps = matrix_normalization.epsilon
        power = matrix_normalization.power
        row_scale = (mat.square().sum(dim=-1) + eps).pow(-power)
        col_scale = (mat.square().sum(dim=-2) + eps).pow(-power)
        mat = row_scale.unsqueeze(-1) * mat * col_scale.unsqueeze(-2)
    logits = torch.einsum("...ij,oij->...o", mat, readout_weight) + readout_bias
    if positive_classes is None:
        return logits
    pos_mask = torch.zeros(
        logits.shape[-1], dtype=torch.bool, device=logits.device
    )
    pos_mask[list(positive_classes)] = True
    return torch.logsumexp(
        logits[..., pos_mask], dim=-1, keepdim=True
    ) - torch.logsumexp(logits[..., ~pos_mask], dim=-1, keepdim=True)


def _scan_running_sums(
    features: torch.Tensor,
    *,
    rank: int,
    centered: bool,
    shared_projection: bool,
    memory: torch.Tensor,
    out: torch.Tensor,
) -> torch.Tensor:
    """Fill ``out`` with cumulative FP64 running sums seeded by ``memory``."""
    count = features.shape[0]
    if count == 0:
        return memory
    uv_offset = (2 * rank) if centered else 0
    for start in range(0, count, _BLOCK_ROWS):
        end = min(start + _BLOCK_ROWS, count)
        sums = out[start:end]
        block_f64 = features[start:end].to(torch.float64)
        u, v = _split_uv(block_f64, shared_projection=shared_projection)
        if centered:
            sums[:, :rank].copy_(u)
            sums[:, rank : 2 * rank].copy_(v)
        uv = sums[:, uv_offset:].unflatten(1, (rank, rank))
        torch.mul(u[:, :, None], v[:, None, :], out=uv)
        # Seed the scan before summing so rounding is independent of call boundaries.
        sums[0].add_(memory)
        sums.cumsum_(dim=0)
        memory = sums[-1]
    return memory


def _matrix_from_sums(
    sums: torch.Tensor,
    counts: torch.Tensor,
    *,
    rank: int,
    centered: bool,
) -> torch.Tensor:
    if centered:
        u = sums[..., :rank]
        v = sums[..., rank : 2 * rank]
        uv = sums[..., 2 * rank :].unflatten(-1, (rank, rank))
        mean_u = u / counts.unsqueeze(-1)
        mean_v = v / counts.unsqueeze(-1)
        return uv / counts.unsqueeze(-1).unsqueeze(-1) - (
            mean_u.unsqueeze(-1) * mean_v.unsqueeze(-2)
        )
    uv = sums.unflatten(-1, (rank, rank))
    return uv / counts.unsqueeze(-1).unsqueeze(-1)


def covariance_scores(
    features: torch.Tensor,
    *,
    readout_weight: torch.Tensor,
    readout_bias: torch.Tensor,
    position: int,
    memory: torch.Tensor,
    centered: bool = True,
    shared_projection: bool = False,
    matrix_normalization: CovariancePowerNormalization | None = None,
    positive_classes: tuple[int, ...] | None = None,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Return scores and one packed FP64 running-sum row per token.

    Packed state is ``[sum_u | sum_v | sum_uv]`` (width ``rank * (rank + 2)``)
    when ``centered=True``, or ``[sum_uv]`` (width ``rank * rank``) when
    ``centered=False``.
    """
    rank = readout_weight.shape[1]
    count = features.shape[0]
    out_width = 1 if positive_classes is not None else readout_weight.shape[0]
    scores = features.new_empty((count, out_width), dtype=torch.float32)
    state = memory.new_empty((count, memory.numel()))
    for start in range(0, count, _BLOCK_ROWS):
        end = min(start + _BLOCK_ROWS, count)
        memory = _scan_running_sums(
            features[start:end],
            rank=rank,
            centered=centered,
            shared_projection=shared_projection,
            memory=memory,
            out=state[start:end],
        )
        counts = torch.arange(
            position + start + 1,
            position + end + 1,
            device=features.device,
            dtype=torch.float64,
        )
        cov = _matrix_from_sums(
            state[start:end], counts, rank=rank, centered=centered
        )
        scores[start:end] = _readout_scores(
            cov,
            readout_weight=readout_weight,
            readout_bias=readout_bias,
            matrix_normalization=matrix_normalization,
            positive_classes=positive_classes,
        )
    return scores, state


def span_covariance_scores(
    features: torch.Tensor,
    *,
    token_ids: Sequence[int],
    patterns: CompiledSpanPatterns,
    readout_weight: torch.Tensor,
    readout_bias: torch.Tensor,
    memory: torch.Tensor,
    span_count: torch.Tensor,
    kept_ids: torch.Tensor | None,
    kept_rows: torch.Tensor | None,
    centered: bool = True,
    shared_projection: bool = False,
    matrix_normalization: CovariancePowerNormalization | None = None,
    positive_classes: tuple[int, ...] | None = None,
) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
    """Span-delimited covariance scoring over token-ID boundary patterns.

    An opening boundary starts a fresh span seeded with the opener's rows;
    a closing boundary folds through that row, emits the span score, and resets
    the span state. All non-closing rows (and closers without an open span)
    emit ``NaN``.
    """
    rank = readout_weight.shape[1]
    count = features.shape[0]
    if len(token_ids) != count:
        raise ValueError("Span-delimited covariance scoring requires matching token_ids")

    device = features.device
    out_width = 1 if positive_classes is not None else readout_weight.shape[0]
    opens, closes, next_kept_ids = patterns.match(token_ids, kept_ids)
    next_kept_rows = patterns.rolling_kept_rows(features, kept_rows)

    scores = torch.full(
        (count, out_width), float("nan"), dtype=torch.float32, device=device
    )
    state_memory = torch.zeros(
        (count, memory.numel()), dtype=torch.float64, device=device
    )
    state_count = torch.zeros((count, 1), dtype=torch.int64, device=device)

    zero_mem = torch.zeros_like(memory)
    cur_mem = memory
    cur_count = int(span_count.item())

    extended_feats = (
        torch.cat((kept_rows, features), dim=0)
        if patterns.kept_rows
        else features
    )
    feat_offset = patterns.kept_rows

    boundaries = [i for i in range(count) if opens[i] or closes[i]]
    cursor = 0

    for boundary in boundaries:
        if cursor < boundary and cur_count > 0:
            cur_mem = _scan_running_sums(
                features[cursor:boundary],
                rank=rank,
                centered=centered,
                shared_projection=shared_projection,
                memory=cur_mem,
                out=state_memory[cursor:boundary],
            )
            seg_counts = torch.arange(
                cur_count + 1,
                cur_count + (boundary - cursor) + 1,
                device=device,
                dtype=torch.int64,
            )
            state_count[cursor:boundary, 0] = seg_counts
            cur_count += boundary - cursor

        if opens[boundary]:
            start_ext = feat_offset + boundary - patterns.opening_len + 1
            opener_rows = extended_feats[start_ext : start_ext + patterns.opening_len]
            op_buf = zero_mem.new_empty((patterns.opening_len, memory.numel()))
            cur_mem = _scan_running_sums(
                opener_rows,
                rank=rank,
                centered=centered,
                shared_projection=shared_projection,
                memory=zero_mem,
                out=op_buf,
            )
            cur_count = patterns.opening_len
            state_memory[boundary] = cur_mem
            state_count[boundary, 0] = cur_count
        else:
            if cur_count > 0:
                one_buf = cur_mem.new_empty((1, memory.numel()))
                final_mem = _scan_running_sums(
                    features[boundary : boundary + 1],
                    rank=rank,
                    centered=centered,
                    shared_projection=shared_projection,
                    memory=cur_mem,
                    out=one_buf,
                )
                final_count = torch.tensor(
                    [float(cur_count + 1)], dtype=torch.float64, device=device
                )
                cov = _matrix_from_sums(
                    final_mem.unsqueeze(0),
                    final_count,
                    rank=rank,
                    centered=centered,
                )
                scores[boundary] = _readout_scores(
                    cov,
                    readout_weight=readout_weight,
                    readout_bias=readout_bias,
                    matrix_normalization=matrix_normalization,
                    positive_classes=positive_classes,
                )[0]
            cur_mem = zero_mem
            cur_count = 0
        cursor = boundary + 1

    if cursor < count and cur_count > 0:
        _scan_running_sums(
            features[cursor:count],
            rank=rank,
            centered=centered,
            shared_projection=shared_projection,
            memory=cur_mem,
            out=state_memory[cursor:count],
        )
        state_count[cursor:count, 0] = torch.arange(
            cur_count + 1,
            cur_count + (count - cursor) + 1,
            device=device,
            dtype=torch.int64,
        )

    state: dict[str, torch.Tensor] = {
        "memory": state_memory,
        "span_count": state_count,
    }
    if next_kept_ids is not None:
        state["kept_ids"] = next_kept_ids
    if next_kept_rows is not None:
        state["kept_rows"] = next_kept_rows
    return scores, state
