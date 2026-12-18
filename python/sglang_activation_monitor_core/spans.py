"""Model-agnostic token-ID span pattern matching for stateful probes."""

from __future__ import annotations

from collections.abc import Sequence

import torch
from sglang_activation_monitor_core.schemas import SpanPatterns, TokenMatcher


def _to_token_sets(pattern: tuple[TokenMatcher, ...]) -> tuple[frozenset[int], ...]:
    return tuple(
        frozenset((entry,)) if type(entry) is int else frozenset(entry)
        for entry in pattern
    )


class CompiledSpanPatterns:
    """Match multi-token opening/closing boundary patterns across chunk splits."""

    def __init__(self, patterns: SpanPatterns):
        self.opening = _to_token_sets(patterns.opening)
        self.closing = _to_token_sets(patterns.closing)
        self.opening_len = len(self.opening)
        self.closing_len = len(self.closing)
        self.kept_ids = max(self.opening_len, self.closing_len) - 1
        self.kept_rows = self.opening_len - 1

    @staticmethod
    def _completes(
        pattern: tuple[frozenset[int], ...],
        tokens: list[int],
        offset: int,
        count: int,
    ) -> list[bool]:
        length = len(pattern)
        last_set = pattern[-1]
        hits = [False] * count
        for i in range(count):
            pos = offset + i
            if tokens[pos] not in last_set:
                continue
            matched = True
            for lag in range(1, length):
                idx = pos - lag
                if idx < 0 or tokens[idx] not in pattern[length - 1 - lag]:
                    matched = False
                    break
            hits[i] = matched
        return hits

    def match(
        self,
        token_ids: Sequence[int],
        prev_ids: torch.Tensor | None,
    ) -> tuple[list[bool], list[bool], torch.Tensor | None]:
        """Return (opens, closes, next_kept_ids) for one sequence call.

        ``prev_ids`` is ``int64[kept_ids]`` (``-1`` where no prior token exists),
        or ``None`` when ``kept_ids == 0``. ``next_kept_ids`` is
        ``int64[T, kept_ids]`` on ``prev_ids.device``, or ``None``.
        """
        count = len(token_ids)
        prefix = prev_ids.tolist() if (self.kept_ids and prev_ids is not None) else []
        if len(prefix) != self.kept_ids:
            raise ValueError(
                f"Expected {self.kept_ids} kept token IDs, got {len(prefix)}"
            )
        combined = prefix + [int(t) for t in token_ids]
        opens = self._completes(self.opening, combined, self.kept_ids, count)
        closes = self._completes(self.closing, combined, self.kept_ids, count)
        if not self.kept_ids:
            return opens, closes, None
        assert prev_ids is not None
        device = prev_ids.device
        if count == 0:
            return opens, closes, torch.empty((0, self.kept_ids), dtype=torch.int64, device=device)
        full = torch.tensor(combined, dtype=torch.int64, device=device)
        # Window [1 .. kept_ids] after step 0, ..., [count .. count+kept_ids-1] after step count-1.
        next_kept = full[1:].unfold(0, self.kept_ids, 1).contiguous()
        return opens, closes, next_kept

    def rolling_kept_rows(
        self,
        features: torch.Tensor,
        prev_rows: torch.Tensor | None,
    ) -> torch.Tensor | None:
        """Return ``[T, kept_rows, width]`` trailing feature rows after each step."""
        if not self.kept_rows:
            return None
        assert prev_rows is not None
        count = features.shape[0]
        if count == 0:
            return features.new_empty((0, self.kept_rows, features.shape[1]))
        extended = torch.cat((prev_rows, features), dim=0)
        return (
            extended[1:]
            .unfold(0, self.kept_rows, 1)
            .movedim(-1, 1)
            .contiguous()
        )
