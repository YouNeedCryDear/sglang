"""Minimal unit tests for the covariance probe checkpoint and scorer."""

import json
import math
import tempfile
import unittest
from pathlib import Path

import torch
import torch.nn.functional as F
from safetensors.torch import save_file
from sglang_activation_monitor_core.checkpoint import normalize_tap_id
from sglang_activation_monitor_sidecar.checkpoint import (
    CovarianceCheckpoint,
    load_checkpoint,
)
from sglang_activation_monitor_sidecar.contract import (
    VERSION,
    Envelope,
    FeatureArray,
    RequestEnd,
    RequestStart,
    Rows,
)
from sglang_activation_monitor_sidecar.scorers import build_scorer
from sglang_activation_monitor_sidecar.service import Sidecar
from test_features import make_covariance_checkpoint

from sglang.test.ci.ci_register import register_cpu_ci

register_cpu_ci(est_time=5, suite="base-a-test-cpu")


def score_in_calls(scorer, features, sizes, *, token_ids=None):
    """Score consecutive calls of the given sizes, resuming from the saved last row."""
    history, position, results = scorer.empty_history(), 0, []
    for size in sizes:
        chunk_tokens = (
            None if token_ids is None else token_ids[position : position + size]
        )
        if getattr(scorer, "uses_token_ids", False):
            result = scorer.score_features(
                features[position : position + size],
                history,
                token_ids=chunk_tokens,
            )
        else:
            result = scorer.score_features(
                features[position : position + size], history
            )
        position = scorer.history_after(history, result).position
        history = scorer.restore_history(
            position, {name: rows[-1:] for name, rows in result.state_rows.items()}
        )
        results.append(result)
    scores = torch.cat([result.scores for result in results])
    state = {
        name: torch.cat([result.state_rows[name] for result in results])
        for name in scorer.state_shapes
    }
    return scores, state


def _reference_power_norm(cov, eps, power):
    row_energy = (cov * cov).sum(dim=-1)
    col_energy = (cov * cov).sum(dim=-2)
    row_scale = (row_energy + eps).pow(-power)
    col_scale = (col_energy + eps).pow(-power)
    return row_scale[:, None] * cov * col_scale[None, :]


def _reference_log_odds(logits, positive):
    pos_idx = list(positive)
    neg_idx = [i for i in range(logits.shape[-1]) if i not in set(pos_idx)]
    return torch.logsumexp(logits[..., pos_idx], dim=-1) - torch.logsumexp(
        logits[..., neg_idx], dim=-1
    )


def make_v2_covariance_safetensors(
    path: Path,
    *,
    hidden_size=7,
    rank=4,
    shared_projection=False,
    classes=3,
    positive=(1, 2),
    span_patterns=None,
    hook_path="model.model.layers.48.self_attn@input",
    write_manifest=True,
):
    gen = torch.Generator().manual_seed(17)
    proj_rows = rank if shared_projection else 2 * rank
    tensors = {
        "weight": torch.randn(proj_rows, hidden_size, generator=gen) * 0.2,
        "bias": torch.randn(proj_rows, generator=gen) * 0.1,
        "aggregation.readout": torch.randn(classes, rank, rank, generator=gen) * 0.2,
        "aggregation.bias": torch.randn(classes, generator=gen) * 0.1,
    }
    aggregation = {
        "type": "covariance",
        "positive": list(positive) if positive is not None else None,
        "span_patterns": span_patterns,
    }
    aggregation = {k: v for k, v in aggregation.items() if v is not None}
    metadata = {
        "format_version": "2",
        "base_model": "test/model",
        "threshold": "0.42",
        "aggregation": json.dumps(aggregation),
    }
    save_file(tensors, path, metadata=metadata)
    if write_manifest:
        manifest = path.parent / "probes.toml"
        manifest.write_text(
            f"[[probes]]\n"
            f'name = "{path.stem}"\n'
            f'path = "{path.name}"\n'
            f'hook_path = "{hook_path}"\n'
        )
    return tensors, metadata


class TestCovarianceProbe(unittest.TestCase):
    def test_checkpoint_loading_and_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            config, weights = make_covariance_checkpoint(path)
            loaded = load_checkpoint(path)
            self.assertIsInstance(loaded.config, CovarianceCheckpoint)
            self.assertEqual(loaded.weights.keys(), weights.keys())

            bad = dict(config, rank=0)
            (path / "config.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "positive dimensions"):
                load_checkpoint(path)

            bad = dict(config, weights="/abs/model.safetensors")
            (path / "config.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "relative"):
                load_checkpoint(path)

            # Features are exported in compute_dtype and the wire has no float16:
            # such a probe must fail at load, not drop every exported row later.
            bad = dict(config, compute_dtype="float16")
            (path / "config.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "float16"):
                load_checkpoint(path)

            (path / "config.json").write_text(json.dumps(config))
            bad_weights = dict(weights, bias=torch.zeros(2 * config["rank"] + 1))
            save_file(bad_weights, path / config["weights"])
            with self.assertRaisesRegex(ValueError, "Invalid checkpoint tensor"):
                load_checkpoint(path)

    def test_forward_and_incremental_aggregation(self):
        for normalized in (False, True):
            with (
                self.subTest(normalized=normalized),
                tempfile.TemporaryDirectory() as directory,
            ):
                path = Path(directory)
                config, weights = make_covariance_checkpoint(
                    path, normalization=normalized
                )
                scorer = build_scorer(path)
                # 2060 rows fill two 1024-row scoring blocks and start a third.
                hidden = torch.sin(
                    torch.arange(2060 * 7, dtype=torch.float32).reshape(2060, 7)
                )

                value = hidden
                if normalized:
                    # The norm runs in FP32 between two roundings to input_dtype.
                    value = (
                        F.rms_norm(
                            hidden.bfloat16().float(),
                            (7,),
                            weights["input_norm.weight"],
                            config["normalization"]["epsilon"],
                        )
                        .bfloat16()
                        .float()
                    )
                projected = F.linear(value, weights["weight"], weights["bias"]).double()
                u, v = projected.chunk(2, dim=-1)
                expected = []
                for t in range(1, len(hidden) + 1):
                    u_t, v_t = u[:t], v[:t]
                    cov = (u_t.T @ v_t) / t - torch.outer(u_t.mean(0), v_t.mean(0))
                    score = (
                        torch.einsum(
                            "ij,oij->o", cov.float(), weights["aggregation.readout"]
                        )
                        + weights["aggregation.bias"]
                    )
                    expected.append(score)
                expected = torch.stack(expected)

                full = scorer.score(hidden)
                torch.testing.assert_close(full.scores, expected)

                # A prefill, one decode row, then a call that crosses a block boundary.
                features = scorer.projector.project(hidden)
                scores, state = score_in_calls(scorer, features, (1030, 1, 1029))
                torch.testing.assert_close(scores, expected)
                # Every stored row is a restart point, so the sums must match exactly.
                for name, rows in full.state_rows.items():
                    torch.testing.assert_close(state[name], rows, rtol=0, atol=0)

    def test_uncentered_power_norm_log_odds_and_shared_projection(self):
        for shared_projection in (False, True):
            with (
                self.subTest(shared_projection=shared_projection),
                tempfile.TemporaryDirectory() as directory,
            ):
                ckpt = Path(directory) / "probe.safetensors"
                tensors, _ = make_v2_covariance_safetensors(
                    ckpt,
                    hidden_size=7,
                    rank=4,
                    shared_projection=shared_projection,
                    classes=3,
                    positive=(1, 2),
                )
                loaded = load_checkpoint(ckpt)
                self.assertEqual(loaded.config.tap_ids, ("layer.48.attn_input",))
                self.assertFalse(loaded.config.centered)
                self.assertEqual(loaded.config.shared_projection, shared_projection)
                self.assertEqual(loaded.config.positive_classes, (1, 2))
                self.assertEqual(loaded.config.readout_classes, 3)
                self.assertAlmostEqual(loaded.config.threshold, 0.42)

                scorer = build_scorer(ckpt)
                hidden = torch.sin(
                    torch.arange(65 * 7, dtype=torch.float32).reshape(65, 7)
                )
                projected = F.linear(hidden, tensors["weight"], tensors["bias"])
                left = projected if shared_projection else projected[:, :4]
                right = projected if shared_projection else projected[:, 4:]
                expected = []
                for t in range(1, len(hidden) + 1):
                    cov = (left[:t].double().T @ right[:t].double()).float() / t
                    normed = _reference_power_norm(cov, 1e-4, 3.0 / 16.0)
                    logits = (
                        torch.einsum("ij,oij->o", normed, tensors["aggregation.readout"])
                        + tensors["aggregation.bias"]
                    )
                    expected.append(_reference_log_odds(logits, (1, 2)).unsqueeze(0))
                expected = torch.stack(expected)

                full = scorer.score(hidden)
                torch.testing.assert_close(full.scores, expected, atol=1e-5, rtol=1e-5)

                features = scorer.projector.project(hidden)
                split_scores, split_state = score_in_calls(
                    scorer, features, (1, 13, 27, 24)
                )
                torch.testing.assert_close(split_scores, expected, atol=1e-5, rtol=1e-5)
                for name, rows in full.state_rows.items():
                    torch.testing.assert_close(split_state[name], rows, rtol=0, atol=0)

    def test_span_delimited_covariance_and_boundary_splits(self):
        with tempfile.TemporaryDirectory() as directory:
            ckpt = Path(directory) / "span_probe.safetensors"
            span_patterns = {
                "opening": [[10, 11, 12], 20],
                "closing": [30, [40, 41]],
            }
            tensors, _ = make_v2_covariance_safetensors(
                ckpt,
                hidden_size=7,
                rank=4,
                classes=2,
                positive=(1,),
                span_patterns=span_patterns,
            )
            scorer = build_scorer(ckpt)
            self.assertTrue(scorer.uses_token_ids)
            self.assertTrue(scorer.sparse_scores)

            # Tokens:
            # 0..2: closer without opener (30, 40 -> NaN)
            # 3..8: span 1 opens at (10, 20) [idx 3,4], body [5,6], closes at (30, 40) [idx 7,8]
            # 9..16: span 2 opens at (11, 20) [9,10], re-opens at (12, 20) [12,13], closes at (30, 41) [15,16]
            # 17..19: trailing unclosed tokens
            token_ids = (
                99, 30, 40,
                10, 20, 5, 6, 30, 40,
                11, 20, 7, 12, 20, 8, 30, 41,
                10, 20, 9,
            )
            hidden = torch.sin(
                torch.arange(len(token_ids) * 7, dtype=torch.float32).reshape(-1, 7)
            )
            projected = F.linear(hidden, tensors["weight"], tensors["bias"])
            left, right = projected[:, :4], projected[:, 4:]

            def span_score(start, end):
                n = end - start
                cov = (
                    left[start:end].double().T @ right[start:end].double()
                ).float() / n
                normed = _reference_power_norm(cov, 1e-4, 3.0 / 16.0)
                logits = (
                    torch.einsum("ij,oij->o", normed, tensors["aggregation.readout"])
                    + tensors["aggregation.bias"]
                )
                return _reference_log_odds(logits, (1,))

            full = scorer.score(hidden, token_ids=token_ids)
            self.assertEqual(full.scores.shape, (len(token_ids), 1))
            for idx in range(len(token_ids)):
                if idx == 8:
                    torch.testing.assert_close(
                        full.scores[idx, 0], span_score(3, 9), atol=1e-5, rtol=1e-5
                    )
                elif idx == 16:
                    torch.testing.assert_close(
                        full.scores[idx, 0], span_score(12, 17), atol=1e-5, rtol=1e-5
                    )
                else:
                    self.assertTrue(math.isnan(full.scores[idx, 0].item()), f"idx={idx}")

            # Split right in the middle of opening (idx 4, 13) and closing (idx 8, 16) patterns.
            features = scorer.projector.project(hidden)
            for splits in ((4, 4, 5, 3, 4), (1,) * len(token_ids)):
                split_scores, split_state = score_in_calls(
                    scorer, features, splits, token_ids=token_ids
                )
                torch.testing.assert_close(
                    split_scores, full.scores, rtol=0, atol=0, equal_nan=True
                )
                for name, rows in full.state_rows.items():
                    torch.testing.assert_close(
                        split_state[name], rows, rtol=0, atol=0
                    )

    def test_v2_safetensors_tap_discovery_and_normalization(self):
        self.assertEqual(
            normalize_tap_id("model.model.layers.48.self_attn@input"),
            "layer.48.attn_input",
        )
        self.assertEqual(normalize_tap_id("model.layers.12@input"), "layer.12.input")
        self.assertEqual(normalize_tap_id("model.norm@input"), "model.final_residual")
        self.assertEqual(normalize_tap_id("layer.5.input"), "layer.5.input")

        with tempfile.TemporaryDirectory() as directory:
            ckpt = Path(directory) / "standalone.safetensors"
            make_v2_covariance_safetensors(ckpt, write_manifest=False)
            with self.assertRaisesRegex(ValueError, "tap_ids"):
                load_checkpoint(ckpt)
            loaded = load_checkpoint(
                ckpt, tap_ids=("model.model.layers.48.self_attn@input",)
            )
            self.assertEqual(loaded.config.tap_ids, ("layer.48.attn_input",))

    def test_sidecar_service_sparse_span_scores_and_prefix_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            ckpt = Path(directory) / "span.safetensors"
            make_v2_covariance_safetensors(
                ckpt,
                hidden_size=7,
                rank=4,
                classes=2,
                positive=(1,),
                span_patterns={"opening": [10, 20], "closing": [30, 40]},
            )
            scorer = build_scorer(ckpt)
            sidecar = Sidecar({"span": scorer})
            tokens = (10, 20, 5, 30, 40, 10, 20, 6, 30, 40)
            hidden = torch.sin(
                torch.arange(len(tokens) * 7, dtype=torch.float32).reshape(-1, 7)
            )
            features = scorer.projector.project(hidden)
            expected = scorer.score(hidden, token_ids=tokens).scores

            origins = tuple((1, i + 1) for i in range(len(tokens)))
            seq = 0

            def send(msg):
                nonlocal seq
                seq += 1
                sidecar.receive(Envelope(VERSION, seq, msg), 0.0)

            # Request 1 scores all 10 tokens (prompt_len=6, output_length=5).
            send(
                RequestStart(
                    key="r1",
                    rid="r1",
                    bootstrap_room=None,
                    role="aggregated",
                    model_id="test/model",
                    compatibility_ids=(scorer.compatibility_id,),
                    prompt_len=6,
                    cached_prefix_len=0,
                    token_ids=(),
                    history_origins=(),
                    producer_id="p1",
                    epoch=0,
                    input_scores=True,
                )
            )
            arr = FeatureArray(
                "span",
                scorer.compatibility_id,
                "float32",
                tuple(features.shape),
                features.contiguous().numpy().tobytes(),
            )
            send(
                Rows(
                    key="r1",
                    start_position=0,
                    token_ids=tokens,
                    features=(arr,),
                    export_timestamp=0.0,
                    producer_id="p1",
                    epoch=0,
                    rid="r1",
                    prompt_len=6,
                    origins=origins,
                )
            )
            send(
                RequestEnd(
                    key="r1",
                    reason="finished",
                    output_length=5,
                    producer_id="p1",
                    epoch=0,
                )
            )
            sidecar.tick()

            out_snap = sidecar.snapshot("r1").render()
            self.assertEqual(out_snap["status"], "completed")
            self.assertEqual(
                out_snap["monitors"]["span"]["valid"],
                [False, False, False, False, True],
            )
            self.assertAlmostEqual(
                out_snap["monitors"]["span"]["scores"][4][0],
                expected[9, 0].item(),
                places=5,
            )

            in_snap = sidecar.snapshot("r1", scope="input").render()
            self.assertEqual(in_snap["status"], "completed")
            self.assertEqual(
                in_snap["monitors"]["span"]["valid"],
                [False, False, False, False, True, False],
            )
            self.assertAlmostEqual(
                in_snap["monitors"]["span"]["scores"][4][0],
                expected[4, 0].item(),
                places=5,
            )

            # Request 2 reuses prefix 0..6 (mid-span 2!) and scores 7..9.
            send(
                RequestStart(
                    key="r2",
                    rid="r2",
                    bootstrap_room=None,
                    role="aggregated",
                    model_id="test/model",
                    compatibility_ids=(scorer.compatibility_id,),
                    prompt_len=8,
                    cached_prefix_len=7,
                    token_ids=tokens[:7],
                    history_origins=origins[6:7],
                    producer_id="p1",
                    epoch=0,
                )
            )
            tail = features[7:]
            arr2 = FeatureArray(
                "span",
                scorer.compatibility_id,
                "float32",
                tuple(tail.shape),
                tail.contiguous().numpy().tobytes(),
            )
            send(
                Rows(
                    key="r2",
                    start_position=7,
                    token_ids=tokens[7:],
                    features=(arr2,),
                    export_timestamp=0.0,
                    producer_id="p1",
                    epoch=0,
                    rid="r2",
                    prompt_len=8,
                    origins=origins[7:],
                    history_origins=origins[6:7],
                )
            )
            send(
                RequestEnd(
                    key="r2",
                    reason="finished",
                    output_length=3,
                    producer_id="p1",
                    epoch=0,
                )
            )
            sidecar.tick()
            out2 = sidecar.snapshot("r2").render()
            self.assertEqual(out2["status"], "completed")
            self.assertEqual(out2["monitors"]["span"]["valid"], [False, False, True])
            self.assertAlmostEqual(
                out2["monitors"]["span"]["scores"][2][0],
                expected[9, 0].item(),
                places=5,
            )


if __name__ == "__main__":
    unittest.main()
