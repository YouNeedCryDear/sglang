"""Unit tests for the rolling-window meanmax probe checkpoint and scorer."""

import json
import math
import tempfile
import unittest
from pathlib import Path

import torch
import torch.nn.functional as F
from safetensors.torch import save_file
from sglang_activation_monitor_sidecar.checkpoint import (
    MeanMaxCheckpoint,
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
from test_covariance import score_in_calls

from sglang.test.ci.ci_register import register_cpu_ci

register_cpu_ci(est_time=3, suite="base-a-test-cpu")


def make_meanmax_checkpoint(
    directory: Path,
    *,
    hidden_size=7,
    outputs=1,
    window=4,
    dtype="float32",
    normalization=False,
    span_patterns=None,
):
    gen = torch.Generator().manual_seed(23)
    weights = {
        "weight": torch.randn(outputs, hidden_size, generator=gen) * 0.2,
        "bias": torch.randn(outputs, generator=gen) * 0.1,
    }
    config = {
        "format_version": 1,
        "architecture": "meanmax",
        "base_model": {"id": "model", "revision": "revision"},
        "weights": "model.safetensors",
        "tap_ids": ["layer.1.input"],
        "outputs": [
            {"name": f"score_{i}", "score_type": "logit"} for i in range(outputs)
        ],
        "hidden_size": hidden_size,
        "window": window,
        "compute_dtype": dtype,
        "weights_dtype": "float32",
    }
    if normalization:
        config["normalization"] = {
            "type": "rms_norm",
            "epsilon": 1e-6,
            "input_dtype": "bfloat16",
            "output_dtype": "bfloat16",
        }
        weights["input_norm.weight"] = torch.ones(hidden_size)
    if span_patterns is not None:
        config["span_patterns"] = span_patterns
    directory.mkdir(parents=True, exist_ok=True)
    save_file(weights, directory / config["weights"])
    (directory / "config.json").write_text(json.dumps(config))
    return config, weights


def make_v2_meanmax_safetensors(
    path: Path,
    *,
    hidden_size=7,
    window=4,
    span_patterns=None,
    hook_path="model.model.layers.48.self_attn@input",
):
    gen = torch.Generator().manual_seed(29)
    tensors = {
        "weight": torch.randn(1, hidden_size, generator=gen) * 0.2,
        "bias": torch.randn(1, generator=gen) * 0.1,
    }
    aggregation = {"type": "meanmax", "window": window}
    if span_patterns is not None:
        aggregation["span_patterns"] = span_patterns
    metadata = {
        "format_version": "2",
        "base_model": "test/model",
        "threshold": "0.75",
        "aggregation": json.dumps(aggregation),
    }
    save_file(tensors, path, metadata=metadata)
    (path.parent / "probes.toml").write_text(
        f"[[probes]]\n"
        f'name = "{path.stem}"\n'
        f'path = "{path.name}"\n'
        f'hook_path = "{hook_path}"\n'
    )
    return tensors, metadata


def _reference_meanmax_pool(values: torch.Tensor, window: int) -> torch.Tensor:
    out = []
    running_max = None
    for t in range(1, len(values) + 1):
        if t < window:
            out.append(values[:t].mean(dim=0))
        else:
            win_mean = values[t - window : t].mean(dim=0)
            running_max = (
                win_mean
                if running_max is None
                else torch.maximum(running_max, win_mean)
            )
            out.append(running_max)
    return torch.stack(out)


class TestMeanMaxProbe(unittest.TestCase):
    def test_checkpoint_loading_v1_and_v2(self):
        with tempfile.TemporaryDirectory() as directory:
            v1_dir = Path(directory) / "v1"
            config, weights = make_meanmax_checkpoint(v1_dir, outputs=2, window=5)
            loaded = load_checkpoint(v1_dir)
            self.assertIsInstance(loaded.config, MeanMaxCheckpoint)
            self.assertEqual(loaded.config.window, 5)
            self.assertEqual(loaded.weights.keys(), weights.keys())

            bad = dict(config, window=0)
            (v1_dir / "config.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "positive"):
                load_checkpoint(v1_dir)

            v2_file = Path(directory) / "meanmax_probe.safetensors"
            make_v2_meanmax_safetensors(v2_file, window=16)
            loaded_v2 = load_checkpoint(v2_file)
            self.assertIsInstance(loaded_v2.config, MeanMaxCheckpoint)
            self.assertEqual(loaded_v2.config.window, 16)
            self.assertEqual(loaded_v2.config.tap_ids, ("layer.48.attn_input",))
            self.assertAlmostEqual(loaded_v2.config.threshold, 0.75)

    def test_whole_sequence_meanmax_and_incremental_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            _, weights = make_meanmax_checkpoint(path, outputs=2, window=4)
            scorer = build_scorer(path)
            hidden = torch.sin(
                torch.arange(25 * 7, dtype=torch.float32).reshape(25, 7)
            )
            projected = F.linear(hidden, weights["weight"], weights["bias"])
            expected = _reference_meanmax_pool(projected, window=4)

            full = scorer.score(hidden)
            torch.testing.assert_close(full.scores, expected, atol=1e-6, rtol=1e-6)

            features = scorer.projector.project(hidden)
            for splits in ((1, 2, 1, 5, 16), (3, 1, 1, 20)):
                split_scores, split_state = score_in_calls(scorer, features, splits)
                torch.testing.assert_close(split_scores, expected, atol=1e-6, rtol=1e-6)
                for name, rows in full.state_rows.items():
                    torch.testing.assert_close(
                        split_state[name], rows, rtol=0, atol=0
                    )

    def test_span_delimited_meanmax_and_boundary_splits(self):
        with tempfile.TemporaryDirectory() as directory:
            ckpt = Path(directory) / "mm_span.safetensors"
            span_patterns = {
                "opening": [10, 20],
                "closing": [30, [40, 41]],
            }
            tensors, _ = make_v2_meanmax_safetensors(
                ckpt, window=4, span_patterns=span_patterns
            )
            scorer = build_scorer(ckpt)
            self.assertTrue(scorer.uses_token_ids)
            self.assertTrue(scorer.sparse_scores)

            # Span 1 (short, len=3 < window=4): idx 1..3 (opener 10,20 + closer 30,40 -> len 4 actually! Let's include a short span too!)
            # Actually:
            # idx 0: 99
            # idx 1..3: opener [10,20] at 1,2, then re-open at 3..4 [10,20] -> span 1 starts at 3, closes at 5,6 [30,40] (len=4 == window)
            # idx 7..13: opener [10,20] at 7,8, body 5,6,7 at 9,10,11, closer [30,41] at 12,13 (len=7 > window)
            token_ids = (
                99,
                10, 20,
                10, 20, 30, 40,
                10, 20, 5, 6, 7, 30, 41,
                30, 40,
            )
            hidden = torch.sin(
                torch.arange(len(token_ids) * 7, dtype=torch.float32).reshape(-1, 7)
            )
            projected = F.linear(hidden, tensors["weight"], tensors["bias"])

            expected_span1 = _reference_meanmax_pool(projected[3:7], 4)[-1]
            expected_span2 = _reference_meanmax_pool(projected[7:14], 4)[-1]

            full = scorer.score(hidden, token_ids=token_ids)
            for idx in range(len(token_ids)):
                if idx == 6:
                    torch.testing.assert_close(
                        full.scores[idx], expected_span1, atol=1e-6, rtol=1e-6
                    )
                elif idx == 13:
                    torch.testing.assert_close(
                        full.scores[idx], expected_span2, atol=1e-6, rtol=1e-6
                    )
                else:
                    self.assertTrue(math.isnan(full.scores[idx, 0].item()), f"idx={idx}")

            # Also test short span (< window) by setting window=8!
            ckpt_short = Path(directory) / "mm_short.safetensors"
            tensors_s, _ = make_v2_meanmax_safetensors(
                ckpt_short, window=8, span_patterns=span_patterns
            )
            scorer_s = build_scorer(ckpt_short)
            proj_s = F.linear(hidden, tensors_s["weight"], tensors_s["bias"])
            full_s = scorer_s.score(hidden, token_ids=token_ids)
            torch.testing.assert_close(
                full_s.scores[6], proj_s[3:7].mean(dim=0), atol=1e-6, rtol=1e-6
            )
            torch.testing.assert_close(
                full_s.scores[13], proj_s[7:14].mean(dim=0), atol=1e-6, rtol=1e-6
            )

            features = scorer.projector.project(hidden)
            for splits in ((2, 4, 3, 4, 3), (1,) * len(token_ids)):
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

    def test_sidecar_service_meanmax_prefix_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            ckpt = Path(directory) / "mm.safetensors"
            make_v2_meanmax_safetensors(
                ckpt,
                window=3,
                span_patterns={"opening": [10, 20], "closing": [30, 40]},
            )
            scorer = build_scorer(ckpt)
            sidecar = Sidecar({"mm": scorer})
            tokens = (10, 20, 5, 6, 30, 40)
            hidden = torch.sin(
                torch.arange(len(tokens) * 7, dtype=torch.float32).reshape(-1, 7)
            )
            features = scorer.projector.project(hidden)
            expected = scorer.score(hidden, token_ids=tokens).scores
            origins = tuple((2, i + 1) for i in range(len(tokens)))
            seq = 0

            def send(msg):
                nonlocal seq
                seq += 1
                sidecar.receive(Envelope(VERSION, seq, msg), 0.0)

            send(
                RequestStart(
                    key="m1",
                    rid="m1",
                    bootstrap_room=None,
                    role="aggregated",
                    model_id="test/model",
                    compatibility_ids=(scorer.compatibility_id,),
                    prompt_len=4,
                    cached_prefix_len=0,
                    token_ids=(),
                    history_origins=(),
                    producer_id="p1",
                    epoch=0,
                )
            )
            arr = FeatureArray(
                "mm",
                scorer.compatibility_id,
                "float32",
                tuple(features.shape),
                features.contiguous().numpy().tobytes(),
            )
            send(
                Rows(
                    key="m1",
                    start_position=0,
                    token_ids=tokens,
                    features=(arr,),
                    export_timestamp=0.0,
                    producer_id="p1",
                    epoch=0,
                    rid="m1",
                    prompt_len=4,
                    origins=origins,
                )
            )
            send(
                RequestEnd(
                    key="m1",
                    reason="finished",
                    output_length=3,
                    producer_id="p1",
                    epoch=0,
                )
            )
            sidecar.tick()
            snap = sidecar.snapshot("m1").render()
            self.assertEqual(snap["status"], "completed")
            self.assertEqual(snap["monitors"]["mm"]["valid"], [False, False, True])
            self.assertAlmostEqual(
                snap["monitors"]["mm"]["scores"][2][0], expected[5, 0].item(), places=5
            )


if __name__ == "__main__":
    unittest.main()
