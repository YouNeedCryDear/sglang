"""Rolling-window mean-max aggregation, whole-sequence or span-delimited."""

from __future__ import annotations

from collections.abc import Sequence

import torch
from sglang_activation_monitor_core.spans import CompiledSpanPatterns


def _pool_step_update(
    x_row: torch.Tensor,
    window_rows: torch.Tensor,
    running_max: torch.Tensor,
    pool_count: int,
    window: int,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, int]:
    """Fold one feature row into a mean-max pool; return (score, rows, max, count)."""
    if window == 1:
        next_rows = x_row.unsqueeze(0)
        next_count = pool_count + 1
        next_max = torch.maximum(running_max, x_row)
        return next_max, next_rows, next_max, next_count

    next_rows = torch.cat((window_rows[1:], x_row.unsqueeze(0)), dim=0)
    next_count = pool_count + 1
    if next_count < window:
        score = next_rows[-next_count:].sum(dim=0) / float(next_count)
        return score, next_rows, running_max, next_count
    win_mean = next_rows.mean(dim=0)
    next_max = torch.maximum(running_max, win_mean)
    return next_max, next_rows, next_max, next_count


def _fold_contiguous_pool(
    rows: torch.Tensor,
    window_rows: torch.Tensor,
    running_max: torch.Tensor,
    pool_count: int,
    window: int,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
    """Vectorized fold of a contiguous segment into an active pool.

    Returns ``(scores[N, W], state_rows[N, window, W], state_max[N, W], state_count[N, 1])``.
    Each window's mean is summed directly over its own ``min(count, window)`` rows
    so there is no rolling-subtraction rounding drift.
    """
    n, width = rows.shape
    device = rows.device
    if n == 0:
        return (
            rows.new_empty((0, width), dtype=torch.float32),
            rows.new_empty((0, window, width), dtype=torch.float32),
            rows.new_empty((0, width), dtype=torch.float32),
            torch.empty((0, 1), dtype=torch.int64, device=device),
        )
    rows_f32 = rows.float()
    extended = torch.cat((window_rows, rows_f32), dim=0)  # [window + n, width]
    # After step i (0..n-1), the last `window` rows are extended[i+1 : i+1+window].
    state_rows = extended[1:].unfold(0, window, 1).movedim(-1, 1).contiguous()
    counts = torch.arange(
        pool_count + 1, pool_count + n + 1, device=device, dtype=torch.int64
    )
    eff = counts.clamp(max=window)
    # Mask out padded leading slots when pool_count < window.
    slots = torch.arange(window, device=device, dtype=torch.int64)
    in_pool = slots[None, :] >= (window - eff[:, None])
    masked_sum = (state_rows * in_pool.unsqueeze(-1)).sum(dim=1)
    means = masked_sum / eff[:, None].float()

    complete = counts >= window
    complete_means = torch.where(
        complete[:, None], means, torch.full_like(means, -float("inf"))
    )
    cum_max = torch.cummax(complete_means, dim=0).values
    state_max = torch.maximum(running_max.unsqueeze(0), cum_max)
    scores = torch.where(complete[:, None], state_max, means)
    return scores, state_rows, state_max, counts.unsqueeze(1)


def meanmax_scores(
    features: torch.Tensor,
    *,
    window: int,
    window_rows: torch.Tensor,
    running_max: torch.Tensor,
    pool_count: torch.Tensor,
    patterns: CompiledSpanPatterns | None = None,
    token_ids: Sequence[int] | None = None,
    kept_ids: torch.Tensor | None = None,
    kept_rows: torch.Tensor | None = None,
) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
    """Score a sequence with rolling-window mean-max pooling.

    Without ``patterns``, every token joins the sequence pool and emits a score.
    With ``patterns``, pooling restarts on each opening boundary, emits on each
    closing boundary (and resets), and sets all other token scores to ``NaN``.
    """
    count, width = features.shape
    device = features.device
    init_count = int(pool_count.item())

    if patterns is None:
        scores, st_rows, st_max, st_count = _fold_contiguous_pool(
            features, window_rows, running_max, init_count, window
        )
        return scores, {
            "window_rows": st_rows,
            "running_max": st_max,
            "pool_count": st_count,
        }

    if token_ids is None or len(token_ids) != count:
        raise ValueError("Span-delimited meanmax scoring requires matching token_ids")

    opens, closes, next_kept_ids = patterns.match(token_ids, kept_ids)
    next_kept_rows = patterns.rolling_kept_rows(features, kept_rows)

    scores = torch.full((count, width), float("nan"), dtype=torch.float32, device=device)
    st_rows = torch.zeros((count, window, width), dtype=torch.float32, device=device)
    st_max = torch.full((count, width), -float("inf"), dtype=torch.float32, device=device)
    st_count = torch.zeros((count, 1), dtype=torch.int64, device=device)

    empty_rows = torch.zeros((window, width), dtype=torch.float32, device=device)
    empty_max = torch.full((width,), -float("inf"), dtype=torch.float32, device=device)

    cur_rows = window_rows
    cur_max = running_max
    cur_count = init_count

    extended_feats = (
        torch.cat((kept_rows, features), dim=0)
        if patterns.kept_rows
        else features
    )
    feat_offset = patterns.kept_rows

    boundaries = [i for i in range(count) if opens[i] or closes[i]]
    cursor = 0

    for boundary in boundaries:
        # Fold interior segment [cursor, boundary) if a span is currently open.
        if cursor < boundary and cur_count > 0:
            _, seg_rows, seg_max, seg_cnt = _fold_contiguous_pool(
                features[cursor:boundary], cur_rows, cur_max, cur_count, window
            )
            st_rows[cursor:boundary] = seg_rows
            st_max[cursor:boundary] = seg_max
            st_count[cursor:boundary] = seg_cnt
            cur_rows, cur_max, cur_count = (
                seg_rows[-1],
                seg_max[-1],
                int(seg_cnt[-1].item()),
            )
        if opens[boundary]:
            # New span initialized with the opening pattern's rows.
            start_ext = feat_offset + boundary - patterns.opening_len + 1
            opener_rows = extended_feats[start_ext : start_ext + patterns.opening_len]
            _, op_rows, op_max, op_cnt = _fold_contiguous_pool(
                opener_rows, empty_rows, empty_max, 0, window
            )
            cur_rows, cur_max, cur_count = (
                op_rows[-1],
                op_max[-1],
                int(op_cnt[-1].item()),
            )
            st_rows[boundary] = cur_rows
            st_max[boundary] = cur_max
            st_count[boundary] = cur_count
        else:
            # Closing boundary: if a span is open, fold this row, emit score, reset.
            if cur_count > 0:
                score, _, _, _ = _pool_step_update(
                    features[boundary].float(), cur_rows, cur_max, cur_count, window
                )
                scores[boundary] = score
            cur_rows, cur_max, cur_count = empty_rows, empty_max, 0
            # st_rows / st_max / st_count at `boundary` already hold empty state.
        cursor = boundary + 1

    # Fold trailing interior segment [cursor, count) if a span remains open.
    if cursor < count and cur_count > 0:
        _, seg_rows, seg_max, seg_cnt = _fold_contiguous_pool(
            features[cursor:count], cur_rows, cur_max, cur_count, window
        )
        st_rows[cursor:count] = seg_rows
        st_max[cursor:count] = seg_max
        st_count[cursor:count] = seg_cnt

    state: dict[str, torch.Tensor] = {
        "window_rows": st_rows,
        "running_max": st_max,
        "pool_count": st_count,
    }
    if next_kept_ids is not None:
        state["kept_ids"] = next_kept_ids
    if next_kept_rows is not None:
        state["kept_rows"] = next_kept_rows
    return scores, state
