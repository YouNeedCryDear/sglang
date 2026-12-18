"""Dense request-local stateful probe math, independent of the serving engine.

The CPU path matches the checkpoint reference computation. CUDA uses portable
copies of the engine probe kernels over sidecar-owned dense history.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import accumulate

import torch
import torch.nn.functional as F
from sglang_activation_monitor_core.covariance import (
    covariance_scores,
    span_covariance_scores,
)
from sglang_activation_monitor_core.meanmax import meanmax_scores
from sglang_activation_monitor_core.spans import CompiledSpanPatterns
from sglang_activation_monitor_sidecar.checkpoint import (
    LoadedCheckpoint,
    load_checkpoint,
)
from sglang_activation_monitor_sidecar.features import FeatureProjector


@dataclass(frozen=True)
class MinGRUHistory:
    position: int
    memory: torch.Tensor
    raw_scores: torch.Tensor


@dataclass(frozen=True)
class AttentionHistory:
    position: int
    features: torch.Tensor
    keys: torch.Tensor
    values: torch.Tensor
    memory: torch.Tensor


@dataclass(frozen=True)
class CovarianceHistory:
    position: int
    memory: torch.Tensor
    span_count: torch.Tensor | None = None
    kept_ids: torch.Tensor | None = None
    kept_rows: torch.Tensor | None = None


@dataclass(frozen=True)
class MeanMaxHistory:
    position: int
    window_rows: torch.Tensor
    running_max: torch.Tensor
    pool_count: torch.Tensor
    kept_ids: torch.Tensor | None = None
    kept_rows: torch.Tensor | None = None


@dataclass(frozen=True)
class ScoreResult:
    scores: torch.Tensor
    state_rows: dict[str, torch.Tensor]
    terminal_memory: torch.Tensor | None = None

    def memory_after(self):
        if self.terminal_memory is not None:
            return self.terminal_memory
        return self.state_rows["memory"][-1].clone()


class _Scorer:
    uses_token_ids = False
    sparse_scores = False

    def __init__(self, checkpoint, device="cpu", *, tap_ids=None):
        self.projector = FeatureProjector(checkpoint, device, tap_ids=tap_ids)
        self.checkpoint, self.config = self.projector.checkpoint, self.projector.config
        self.compatibility_id = self.projector.compatibility_id
        self.device, self.dtype = self.projector.device, self.projector.dtype
        self.outputs = [
            {"name": output.name, "score_type": output.score_type}
            for output in self.config.outputs
        ]

    def _validate_features(self, features):
        if (
            features.ndim != 2
            or features.shape[1] != self.projector.output_width
            or features.dtype != self.dtype
            or features.device != self.device
        ):
            raise ValueError("Probe features do not match the checkpoint layout")

    def _validate_rows(self, position, rows):
        count = min(position, self.history_window)
        shapes = self.state_shapes
        if position < 0 or rows.keys() != shapes.keys():
            raise ValueError("Probe history has invalid position or state names")
        for name, (shape, dtype) in shapes.items():
            value = rows[name]
            if (
                value.shape != (count, *shape)
                or value.dtype != dtype
                or value.device != self.device
            ):
                raise ValueError(f"Invalid history tensor {name!r}")

    def score(self, hidden, history=None, *, token_ids=None):
        projected = self.projector.project(hidden)
        if self.uses_token_ids:
            return self.score_features(projected, history, token_ids=token_ids)
        return self.score_features(projected, history)

    def score_batch(self, features, histories, *, token_ids=None):
        if len(features) != len(histories):
            raise ValueError("One history is required per feature sequence")
        if token_ids is not None:
            if len(token_ids) != len(features):
                raise ValueError("One token sequence is required per feature sequence")
            return [
                self.score_features(value, history, token_ids=tokens)
                for value, history, tokens in zip(
                    features, histories, token_ids, strict=True
                )
            ]
        return [
            self.score_features(value, history)
            for value, history in zip(features, histories, strict=True)
        ]


class StatelessScorer(_Scorer):
    """The engine exports completed scores; no prefix state is required."""

    history_window = 0

    def __init__(self, checkpoint, device="cpu"):
        super().__init__(checkpoint, device)
        if self.config.architecture not in ("linear", "mlp"):
            raise ValueError("Expected a stateless checkpoint")
        self.state_shapes = {}

    def empty_history(self):
        return 0

    def restore_history(self, position, rows):
        if position < 0 or rows:
            raise ValueError("Stateless scoring has no recurrent state")
        return position

    def history_after(self, history, result):
        return history + len(result.scores)

    def score_features(self, features, history=None):
        if (
            features.ndim != 2
            or features.shape[1] != len(self.outputs)
            or features.dtype != torch.float32
        ):
            raise ValueError("Stateless features must contain FP32 output scores")
        return ScoreResult(features, {})


class MinGRUCore:
    def __init__(self, weights, epsilon):
        self.weights, self.epsilon = weights, epsilon

    def terms(self, features):
        value = (
            F.rms_norm(
                features.float(),
                (features.shape[-1],),
                self.weights["memory.input_norm.weight"],
                self.epsilon,
            )
            .to(features.dtype)
            .float()
        )
        gates = F.linear(
            value, self.weights["memory.gate.weight"], self.weights["memory.gate.bias"]
        ).double()
        candidates = F.linear(
            value,
            self.weights["memory.candidate.weight"],
            self.weights["memory.candidate.bias"],
        ).double()
        candidate = torch.where(
            candidates >= 0,
            (candidates.clamp_min(0) + 0.5).log(),
            -F.softplus(-candidates),
        )
        return -F.softplus(gates), -F.softplus(-gates) + candidate

    def advance(self, features, initial):
        decay, write = self.terms(features)
        if features.is_cuda:
            from sglang_activation_monitor_sidecar.cuda import scan

            return scan(decay.exp(), write.exp(), initial)
        prefix = decay.cumsum(dim=0)
        return (
            prefix.exp() * initial.double()
            + (prefix + torch.logcumsumexp(write - prefix, dim=0)).exp()
        ).float()


class _MinGRUBase(_Scorer):
    def __init__(self, checkpoint, device="cpu"):
        super().__init__(checkpoint, device)
        self.weights = {
            k: v.to(self.device) for k, v in self.checkpoint.weights.items()
        }
        self._memory = MinGRUCore(self.weights, self.config.rms_epsilon)

    @torch.no_grad()
    def score_batch(self, features, histories):
        if len(features) < 2 or not features[0].is_cuda:
            return super().score_batch(features, histories)
        for value, history in zip(features, histories, strict=True):
            self._validate_features(value)
            self._validate_history(value, history)
        lengths = [len(value) for value in features]
        with torch.autocast("cuda", enabled=False):
            result = self._score_cuda_batch(torch.cat(features), histories, lengths)
        terminal_memory = None
        if len(result.scores):
            memory = result.state_rows["memory"]
            terminal_memory = [
                memory.new_empty(memory.shape[1:]) if length else None
                for length in lengths
            ]
            copies = [
                (target, memory[end - 1])
                for target, end in zip(terminal_memory, accumulate(lengths))
                if target is not None
            ]
            destinations, sources = zip(*copies)
            torch._foreach_copy_(destinations, sources)
        output, start = [], 0
        for i, length in enumerate(lengths):
            end = start + length
            output.append(
                ScoreResult(
                    result.scores[start:end],
                    {name: rows[start:end] for name, rows in result.state_rows.items()},
                    terminal_memory[i] if length else None,
                )
            )
            start = end
        return output


class MinGRUScorer(_MinGRUBase):
    def __init__(self, checkpoint, device="cpu"):
        super().__init__(checkpoint, device)
        if self.config.architecture != "mingru":
            raise ValueError("Expected a minGRU checkpoint")
        self.history_window = max(1, self.config.pool_window - 1)
        self.state_shapes = {
            "memory": ((self.config.memory_size,), torch.float32),
            "raw_scores": ((len(self.config.outputs),), torch.float32),
        }

    def empty_history(self):
        return MinGRUHistory(
            0,
            torch.zeros(self.config.memory_size, device=self.device),
            torch.empty(0, len(self.config.outputs), device=self.device),
        )

    def restore_history(self, position, rows):
        self._validate_rows(position, rows)
        if not position:
            return self.empty_history()
        suffix = min(position, self.config.pool_window - 1)
        return MinGRUHistory(
            position,
            rows["memory"][-1],
            rows["raw_scores"][-suffix:] if suffix else rows["raw_scores"][:0],
        )

    def history_after(self, history, result):
        if not result.scores.shape[0]:
            return history
        if self.config.pool_window == 1:
            return MinGRUHistory(
                history.position + result.scores.shape[0],
                result.memory_after(),
                history.raw_scores,
            )
        raw = torch.cat((history.raw_scores, result.state_rows["raw_scores"]))
        count = min(raw.shape[0], self.config.pool_window - 1)
        return MinGRUHistory(
            history.position + result.scores.shape[0],
            result.memory_after(),
            (raw[-count:] if count else raw[:0]).clone(),
        )

    def _validate_history(self, features, history):
        c = self.config
        if (
            history.position < 0
            or history.memory.shape != (c.memory_size,)
            or history.memory.dtype != torch.float32
            or history.memory.device != features.device
            or history.raw_scores.shape
            != (min(history.position, c.pool_window - 1), len(c.outputs))
            or history.raw_scores.dtype != torch.float32
            or history.raw_scores.device != features.device
        ):
            raise ValueError("minGRU history does not match its position and layout")

    @torch.no_grad()
    def score_features(self, features, history=None):
        self._validate_features(features)
        history = self.empty_history() if history is None else history
        self._validate_history(features, history)
        c = self.config
        with torch.autocast(features.device.type, enabled=False):
            memory = self._memory.advance(features, history.memory)
            raw = (
                F.linear(memory, self.weights["readout.weight"])
                + self.weights["readout.bias"]
            )
            scores = raw
            if c.pool_window > 1 and features.is_cuda:
                from sglang_activation_monitor_sidecar.cuda import pool

                scores = pool(raw, history.raw_scores, c.pool_window)
            elif c.pool_window > 1 and features.shape[0]:
                joined = torch.cat((history.raw_scores, raw))
                window = min(c.pool_window, joined.shape[0])
                values = F.pad(joined, (0, 0, window - 1, 0)).unfold(0, window, 1)
                retained = history.raw_scores.shape[0]
                counts = torch.arange(
                    retained + 1, joined.shape[0] + 1, device=self.device
                ).clamp_max(window)
                scores = values[retained:].sum(dim=-1) / counts[:, None]
        return ScoreResult(scores, {"memory": memory, "raw_scores": raw})

    def _score_cuda_batch(self, features, histories, lengths):
        from sglang_activation_monitor_sidecar.cuda import PackedRows, pool, scan

        layout = PackedRows.build(
            lengths,
            [len(h.raw_scores) for h in histories],
            [h.position for h in histories],
            features.device,
        )
        decay, write = self._memory.terms(features)
        initial = torch.stack([h.memory for h in histories])[layout.sequences]
        memory = scan(decay.exp(), write.exp(), initial, layout.starts)
        raw = (
            F.linear(memory, self.weights["readout.weight"])
            + self.weights["readout.bias"]
        )
        scores = raw
        if self.config.pool_window > 1:
            scores = pool(
                raw,
                torch.cat([h.raw_scores for h in histories]),
                self.config.pool_window,
                layout,
            )
        return ScoreResult(scores, {"memory": memory, "raw_scores": raw})


class LocalAttentionScorer(_MinGRUBase):
    def __init__(self, checkpoint, device="cpu"):
        super().__init__(checkpoint, device)
        c = self.config
        if c.architecture != "local_attention_mingru":
            raise ValueError("Expected a local-attention checkpoint")
        self.history_window = c.window_size
        self.state_shapes = {
            "features": ((c.feature_size,), self.dtype),
            "keys": ((c.num_heads, c.head_size), self.dtype),
            "values": ((c.num_heads, c.head_size), self.dtype),
            "memory": ((c.memory_size,), torch.float32),
        }
        self._projections = {
            name: self.weights[name + ".weight"].to(self.dtype)
            for name in (
                "attention.qkv",
                "attention.output",
                "memory.key",
                "memory.value",
            )
        }

    def _norm(self, value, name):
        return F.rms_norm(
            value.float(),
            (value.shape[-1],),
            self.weights[name + ".weight"],
            self.config.rms_epsilon,
        ).to(value.dtype)

    def _project(self, value, name):
        return F.linear(value.to(self.dtype), self._projections[name])

    def empty_history(self):
        c = self.config
        return AttentionHistory(
            0,
            torch.empty(0, c.feature_size, dtype=self.dtype, device=self.device),
            torch.empty(
                0, c.num_heads, c.head_size, dtype=self.dtype, device=self.device
            ),
            torch.empty(
                0, c.num_heads, c.head_size, dtype=self.dtype, device=self.device
            ),
            torch.zeros(c.memory_size, device=self.device),
        )

    def restore_history(self, position, rows):
        self._validate_rows(position, rows)
        if not position:
            return self.empty_history()
        return AttentionHistory(
            position, rows["features"], rows["keys"], rows["values"], rows["memory"][-1]
        )

    def history_after(self, history, result):
        if not result.scores.shape[0]:
            return history
        suffix = {
            name: torch.cat((getattr(history, name), result.state_rows[name]))[
                -self.history_window :
            ]
            for name in ("features", "keys", "values")
        }
        return AttentionHistory(
            history.position + result.scores.shape[0],
            **suffix,
            memory=result.memory_after(),
        )

    def _validate_history(self, features, history):
        c = self.config
        suffix_count = min(history.position, c.window_size)
        if history.position < 0 or any(
            value.shape != shape
            or value.dtype != dtype
            or value.device != features.device
            for value, shape, dtype in (
                (history.features, (suffix_count, c.feature_size), self.dtype),
                (history.keys, (suffix_count, c.num_heads, c.head_size), self.dtype),
                (history.values, (suffix_count, c.num_heads, c.head_size), self.dtype),
                (history.memory, (c.memory_size,), torch.float32),
            )
        ):
            raise ValueError("Attention history does not match its position and layout")

    @torch.no_grad()
    def score_features(self, features, history=None):
        self._validate_features(features)
        history = self.empty_history() if history is None else history
        self._validate_history(features, history)
        with torch.autocast(features.device.type, enabled=False):
            if features.is_cuda:
                return self._score_cuda(features, history)
            return self._score(features, history)

    def _score(self, features, history):
        c, count = self.config, features.shape[0]
        positions = torch.arange(
            history.position, history.position + count, device=self.device
        )
        packed = self._project(
            self._norm(features, "attention.input_norm"), "attention.qkv"
        )
        query, gate, keys, values = packed.reshape(
            count, 4, c.num_heads, c.head_size
        ).unbind(dim=1)
        scale = (
            c.query_scale_exponent
            * torch.log1p((positions.float() + 1) / c.query_scale_reference)
        ).exp()
        query = (self._norm(query, "attention.query_norm") * scale[:, None, None]).to(
            self.dtype
        )
        keys = self._norm(keys, "attention.key_norm")
        pending = torch.cat((history.features, features))
        evicted = max(0, pending.shape[0] - c.window_size)
        trajectories, carry = [], history.memory
        for block in pending[:evicted].split(c.window_size):
            if block.shape[0]:
                trajectory = self._memory.advance(block, carry)
                trajectories.append(trajectory)
                carry = trajectory[-1]
        memory = torch.cat([history.memory.expand(count - evicted, -1), *trajectories])
        memory_keys = self._norm(
            self._project(memory, "memory.key").reshape(
                count, c.num_heads, c.head_size
            ),
            "attention.key_norm",
        )
        memory_values = self._project(memory, "memory.value").reshape(
            count, c.num_heads, c.head_size
        )
        all_keys, all_values = (
            torch.cat((history.keys, keys)),
            torch.cat((history.values, values)),
        )
        context = torch.empty_like(query)
        prefix_count = history.keys.shape[0]
        for start in range(0, count, 128):
            end = min(start + 128, count)
            left, right = (
                max(0, prefix_count + start + 1 - c.window_size),
                prefix_count + end,
            )
            q = query[start:end].float().transpose(0, 1)
            logits = q @ all_keys[left:right].float().permute(1, 2, 0)
            logits /= math.sqrt(c.head_size)
            query_positions = (
                torch.arange(start, end, device=self.device) + prefix_count
            )
            key_positions = torch.arange(left, right, device=self.device)
            visible = (key_positions[None] <= query_positions[:, None]) & (
                key_positions[None] > query_positions[:, None] - c.window_size
            )
            logits.masked_fill_(~visible, -torch.inf)
            local_lse = torch.logsumexp(logits, dim=-1).transpose(0, 1)
            local = (
                (
                    logits.softmax(dim=-1)
                    @ all_values[left:right].float().transpose(0, 1)
                )
                .transpose(0, 1)
                .to(self.dtype)
            )
            memory_logits = (
                query[start:end].float() * memory_keys[start:end].float()
            ).sum(dim=-1) / math.sqrt(c.head_size)
            memory_logits += (
                (positions[start:end] + 1)
                .clamp_max(c.window_size)
                .float()
                .log()[:, None]
            )
            memory_logits += self.weights["memory.boost"]
            memory_logits.masked_fill_(
                positions[start:end, None] < c.window_size, -torch.inf
            )
            normalizer = torch.logaddexp(local_lse, memory_logits)
            merged = (local_lse - normalizer).exp()[..., None] * local.float()
            merged += (memory_logits - normalizer).exp()[..., None] * memory_values[
                start:end
            ].float()
            context[start:end] = merged.to(self.dtype)
        gate = torch.sigmoid(
            gate.float() + self.weights["attention.gate_bias"][:, None]
        )
        gated = (
            (context * gate).to(self.dtype).reshape(count, c.num_heads * c.head_size)
        )
        output = self._norm(
            self._project(gated, "attention.output"), "attention.output_norm"
        )
        scores = F.linear(
            F.gelu(output.float()),
            self.weights["readout.weight"],
            self.weights["readout.bias"],
        )
        return ScoreResult(
            scores,
            {"features": features, "keys": keys, "values": values, "memory": memory},
        )

    def _score_cuda_batch(self, features, histories, lengths):
        from sglang_activation_monitor_sidecar.cuda import PackedRows

        c = self.config
        layout = PackedRows.build(
            lengths,
            [len(h.features) for h in histories],
            [h.position for h in histories],
            features.device,
        )
        delayed = []
        for value, history in zip(features.split(lengths), histories, strict=True):
            indices = (
                torch.arange(len(value), device=features.device)
                + len(history.features)
                - c.window_size
            )
            pending = torch.cat((history.features, value))
            delayed.append(pending[indices.clamp_min(0)])
        history = AttentionHistory(
            0,
            torch.cat([h.features for h in histories]),
            torch.cat([h.keys for h in histories]),
            torch.cat([h.values for h in histories]),
            torch.stack([h.memory for h in histories])[layout.sequences],
        )
        return self._score_cuda(features, history, layout, torch.cat(delayed))

    def _score_cuda(self, features, history, layout=None, inputs=None):
        from sglang_activation_monitor_sidecar.cuda import local_attention, scan

        c, count = self.config, features.shape[0]
        positions = (
            torch.arange(history.position, history.position + count, device=self.device)
            if layout is None
            else layout.positions
        )
        packed = self._project(
            self._norm(features, "attention.input_norm"), "attention.qkv"
        )
        query, gate, keys, values = packed.reshape(
            count, 4, c.num_heads, c.head_size
        ).unbind(dim=1)
        scale = (
            c.query_scale_exponent
            * torch.log1p((positions.float() + 1) / c.query_scale_reference)
        ).exp()
        query = (self._norm(query, "attention.query_norm") * scale[:, None, None]).to(
            self.dtype
        )
        keys = self._norm(keys, "attention.key_norm")
        if not count:
            return ScoreResult(
                features.new_empty((0, len(c.outputs)), dtype=torch.float32),
                {
                    "features": features,
                    "keys": keys,
                    "values": values,
                    "memory": features.new_empty(
                        (0, c.memory_size), dtype=torch.float32
                    ),
                },
            )
        # Retain only the local window; delayed recurrence reads each evicted
        # feature once, with identity transitions before the first eviction.
        advance = positions >= c.window_size
        if inputs is None:
            pending = torch.cat((history.features, features))
            delayed = (
                torch.arange(count, device=self.device)
                + len(history.features)
                - c.window_size
            )
            inputs = pending[delayed.clamp_min(0)]
        inputs = torch.where(advance[:, None], inputs, 0)
        log_decay, log_write = self._memory.terms(inputs)
        memory = scan(
            torch.where(advance[:, None], log_decay.exp(), 1),
            torch.where(advance[:, None], log_write.exp(), 0),
            history.memory,
            None if layout is None else layout.starts,
        )
        local, lse = local_attention(
            query, keys, values, history, c.window_size, layout
        )
        scores = []
        # Match the serving head's readout partition and rounding boundaries.
        for start in range(0, count, 128):
            end = min(start + 128, count)
            state, q = memory[start:end], query[start:end]
            memory_keys = self._norm(
                self._project(state, "memory.key").reshape(
                    -1, c.num_heads, c.head_size
                ),
                "attention.key_norm",
            )
            memory_values = self._project(state, "memory.value").reshape(
                -1, c.num_heads, c.head_size
            )
            memory_logits = (q.float() * memory_keys.float()).sum(dim=-1) / math.sqrt(
                c.head_size
            )
            memory_logits = (
                memory_logits
                + (positions[start:end] + 1)
                .clamp_max(c.window_size)
                .float()
                .log()[:, None]
            )
            memory_logits = memory_logits + self.weights["memory.boost"]
            memory_logits.masked_fill_(
                positions[start:end, None] < c.window_size, -torch.inf
            )
            normalizer = torch.logaddexp(lse[start:end], memory_logits)
            merged = (lse[start:end] - normalizer).exp()[..., None] * local[
                start:end
            ].float()
            merged += (memory_logits - normalizer).exp()[
                ..., None
            ] * memory_values.float()
            context = merged.to(self.dtype)
            gates = torch.sigmoid(
                gate[start:end].float() + self.weights["attention.gate_bias"][:, None]
            )
            gated = (
                (context * gates)
                .to(self.dtype)
                .reshape(end - start, c.num_heads * c.head_size)
            )
            output = self._norm(
                self._project(gated, "attention.output"), "attention.output_norm"
            )
            scores.append(
                F.linear(
                    F.gelu(output.float()),
                    self.weights["readout.weight"],
                    self.weights["readout.bias"],
                )
            )
        return ScoreResult(
            torch.cat(scores),
            {"features": features, "keys": keys, "values": values, "memory": memory},
        )


class CovarianceScorer(_Scorer):
    """Cumulative or span-delimited second-moment / cross-covariance scorer."""

    history_window = 1

    def __init__(self, checkpoint, device="cpu", *, tap_ids=None):
        super().__init__(checkpoint, device, tap_ids=tap_ids)
        if self.config.architecture != "covariance":
            raise ValueError("Expected a covariance checkpoint")
        weights = self.checkpoint.weights
        self.readout_weight = weights["aggregation.readout"].to(self.device)
        self.readout_bias = weights["aggregation.bias"].to(self.device)
        self.centered = self.config.centered
        self.shared_projection = self.config.shared_projection
        self.matrix_normalization = self.config.matrix_normalization
        self.positive_classes = self.config.positive_classes
        self.patterns = (
            CompiledSpanPatterns(self.config.span_patterns)
            if self.config.span_patterns is not None
            else None
        )
        self.uses_token_ids = self.patterns is not None
        self.sparse_scores = self.patterns is not None
        rank = self.config.rank
        memory_width = rank * (rank + 2) if self.centered else rank * rank
        shapes: dict[str, tuple[tuple[int, ...], torch.dtype]] = {
            "memory": ((memory_width,), torch.float64)
        }
        if self.patterns is not None:
            shapes["span_count"] = ((1,), torch.int64)
            if self.patterns.kept_ids:
                shapes["kept_ids"] = ((self.patterns.kept_ids,), torch.int64)
            if self.patterns.kept_rows:
                shapes["kept_rows"] = (
                    (self.patterns.kept_rows, self.projector.output_width),
                    self.dtype,
                )
        self.state_shapes = shapes

    def empty_history(self):
        mem_shape, mem_dtype = self.state_shapes["memory"]
        memory = torch.zeros(mem_shape, dtype=mem_dtype, device=self.device)
        if self.patterns is None:
            return CovarianceHistory(0, memory)
        span_count = torch.zeros((1,), dtype=torch.int64, device=self.device)
        kept_ids = (
            torch.full(
                (self.patterns.kept_ids,), -1, dtype=torch.int64, device=self.device
            )
            if self.patterns.kept_ids
            else None
        )
        kept_rows = (
            torch.zeros(
                (self.patterns.kept_rows, self.projector.output_width),
                dtype=self.dtype,
                device=self.device,
            )
            if self.patterns.kept_rows
            else None
        )
        return CovarianceHistory(0, memory, span_count, kept_ids, kept_rows)

    def restore_history(self, position, rows):
        self._validate_rows(position, rows)
        if not position:
            return self.empty_history()
        return CovarianceHistory(
            position,
            rows["memory"][-1],
            rows["span_count"][-1] if "span_count" in rows else None,
            rows["kept_ids"][-1] if "kept_ids" in rows else None,
            rows["kept_rows"][-1] if "kept_rows" in rows else None,
        )

    def history_after(self, history, result):
        if not result.scores.shape[0]:
            return history
        rows = result.state_rows
        return CovarianceHistory(
            history.position + result.scores.shape[0],
            result.memory_after(),
            rows["span_count"][-1].clone() if "span_count" in rows else None,
            rows["kept_ids"][-1].clone() if "kept_ids" in rows else None,
            rows["kept_rows"][-1].clone() if "kept_rows" in rows else None,
        )

    def _validate_history(self, history):
        if history.position < 0:
            raise ValueError(
                "Covariance history does not match its position and layout"
            )
        fields = {
            "memory": history.memory,
            "span_count": history.span_count,
            "kept_ids": history.kept_ids,
            "kept_rows": history.kept_rows,
        }
        for name, value in fields.items():
            expected = self.state_shapes.get(name)
            if expected is None:
                if value is not None:
                    raise ValueError(f"Unexpected covariance history tensor {name!r}")
                continue
            shape, dtype = expected
            if (
                value is None
                or value.shape != shape
                or value.dtype != dtype
                or value.device != self.device
            ):
                raise ValueError(
                    "Covariance history does not match its position and layout"
                )

    @torch.no_grad()
    def score_features(self, features, history=None, *, token_ids=None):
        self._validate_features(features)
        history = self.empty_history() if history is None else history
        self._validate_history(history)
        with torch.autocast(features.device.type, enabled=False):
            if self.patterns is None:
                scores, memory = covariance_scores(
                    features,
                    readout_weight=self.readout_weight,
                    readout_bias=self.readout_bias,
                    position=history.position,
                    memory=history.memory,
                    centered=self.centered,
                    shared_projection=self.shared_projection,
                    matrix_normalization=self.matrix_normalization,
                    positive_classes=self.positive_classes,
                )
                return ScoreResult(scores, {"memory": memory})
            if token_ids is None:
                raise ValueError(
                    "token_ids are required for span-delimited covariance scoring"
                )
            scores, state = span_covariance_scores(
                features,
                token_ids=token_ids,
                patterns=self.patterns,
                readout_weight=self.readout_weight,
                readout_bias=self.readout_bias,
                memory=history.memory,
                span_count=history.span_count,
                kept_ids=history.kept_ids,
                kept_rows=history.kept_rows,
                centered=self.centered,
                shared_projection=self.shared_projection,
                matrix_normalization=self.matrix_normalization,
                positive_classes=self.positive_classes,
            )
            return ScoreResult(scores, state)


class MeanMaxScorer(_Scorer):
    """Rolling-window mean-max scorer, whole-sequence or span-delimited."""

    history_window = 1

    def __init__(self, checkpoint, device="cpu", *, tap_ids=None):
        super().__init__(checkpoint, device, tap_ids=tap_ids)
        if self.config.architecture != "meanmax":
            raise ValueError("Expected a meanmax checkpoint")
        self.window = self.config.window
        self.patterns = (
            CompiledSpanPatterns(self.config.span_patterns)
            if self.config.span_patterns is not None
            else None
        )
        self.uses_token_ids = self.patterns is not None
        self.sparse_scores = self.patterns is not None
        width = self.projector.output_width
        shapes: dict[str, tuple[tuple[int, ...], torch.dtype]] = {
            "window_rows": ((self.window, width), torch.float32),
            "running_max": ((width,), torch.float32),
            "pool_count": ((1,), torch.int64),
        }
        if self.patterns is not None:
            if self.patterns.kept_ids:
                shapes["kept_ids"] = ((self.patterns.kept_ids,), torch.int64)
            if self.patterns.kept_rows:
                shapes["kept_rows"] = (
                    (self.patterns.kept_rows, width),
                    self.dtype,
                )
        self.state_shapes = shapes

    def empty_history(self):
        width = self.projector.output_width
        window_rows = torch.zeros(
            (self.window, width), dtype=torch.float32, device=self.device
        )
        running_max = torch.full(
            (width,), -torch.inf, dtype=torch.float32, device=self.device
        )
        pool_count = torch.zeros((1,), dtype=torch.int64, device=self.device)
        kept_ids = (
            torch.full(
                (self.patterns.kept_ids,), -1, dtype=torch.int64, device=self.device
            )
            if self.patterns is not None and self.patterns.kept_ids
            else None
        )
        kept_rows = (
            torch.zeros(
                (self.patterns.kept_rows, width),
                dtype=self.dtype,
                device=self.device,
            )
            if self.patterns is not None and self.patterns.kept_rows
            else None
        )
        return MeanMaxHistory(
            0, window_rows, running_max, pool_count, kept_ids, kept_rows
        )

    def restore_history(self, position, rows):
        self._validate_rows(position, rows)
        if not position:
            return self.empty_history()
        return MeanMaxHistory(
            position,
            rows["window_rows"][-1],
            rows["running_max"][-1],
            rows["pool_count"][-1],
            rows["kept_ids"][-1] if "kept_ids" in rows else None,
            rows["kept_rows"][-1] if "kept_rows" in rows else None,
        )

    def history_after(self, history, result):
        if not result.scores.shape[0]:
            return history
        rows = result.state_rows
        return MeanMaxHistory(
            history.position + result.scores.shape[0],
            rows["window_rows"][-1].clone(),
            rows["running_max"][-1].clone(),
            rows["pool_count"][-1].clone(),
            rows["kept_ids"][-1].clone() if "kept_ids" in rows else None,
            rows["kept_rows"][-1].clone() if "kept_rows" in rows else None,
        )

    def _validate_history(self, history):
        if history.position < 0:
            raise ValueError("MeanMax history does not match its position and layout")
        fields = {
            "window_rows": history.window_rows,
            "running_max": history.running_max,
            "pool_count": history.pool_count,
            "kept_ids": history.kept_ids,
            "kept_rows": history.kept_rows,
        }
        for name, value in fields.items():
            expected = self.state_shapes.get(name)
            if expected is None:
                if value is not None:
                    raise ValueError(f"Unexpected meanmax history tensor {name!r}")
                continue
            shape, dtype = expected
            if (
                value is None
                or value.shape != shape
                or value.dtype != dtype
                or value.device != self.device
            ):
                raise ValueError(
                    "MeanMax history does not match its position and layout"
                )

    @torch.no_grad()
    def score_features(self, features, history=None, *, token_ids=None):
        self._validate_features(features)
        history = self.empty_history() if history is None else history
        self._validate_history(history)
        if self.patterns is not None and token_ids is None:
            raise ValueError(
                "token_ids are required for span-delimited meanmax scoring"
            )
        with torch.autocast(features.device.type, enabled=False):
            scores, state = meanmax_scores(
                features,
                window=self.window,
                window_rows=history.window_rows,
                running_max=history.running_max,
                pool_count=history.pool_count,
                token_ids=token_ids,
                patterns=self.patterns,
                kept_ids=history.kept_ids,
                kept_rows=history.kept_rows,
            )
        return ScoreResult(scores, state)


def build_scorer(checkpoint, device="cpu", *, tap_ids=None):
    loaded = (
        checkpoint
        if isinstance(checkpoint, LoadedCheckpoint)
        else load_checkpoint(checkpoint, tap_ids=tap_ids)
    )
    cls = {
        "linear": StatelessScorer,
        "mlp": StatelessScorer,
        "covariance": CovarianceScorer,
        "meanmax": MeanMaxScorer,
        "mingru": MinGRUScorer,
        "local_attention_mingru": LocalAttentionScorer,
    }[loaded.config.architecture]
    return cls(loaded, device)
