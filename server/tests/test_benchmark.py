"""
Tests for benchmark.py and the KV-cache decode path it measures.

Run from inside server/:   uv run python -m unittest discover -s tests -v

Everything runs on CPU against a tiny randomly-initialised model written to
a temp directory, so no trained checkpoint is required.
"""

import csv
import json
import os
import shutil
import sys
import tempfile
import unittest

import torch
from tokenizers import ByteLevelBPETokenizer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import benchmark  # noqa: E402
from app.inference import load_tokenizer  # noqa: E402
from app.model import MiniGPT  # noqa: E402
from app.quant_utils import quantize_model_  # noqa: E402

CFG = {"embed_dim": 32, "n_heads": 4, "n_layers": 2}
BLOCK_SIZE = 24


def make_checkpoint_dir() -> str:
    d = tempfile.mkdtemp(prefix="minillm-bench-test-")
    tok = ByteLevelBPETokenizer()
    corpus = ["the quick brown fox jumps over the lazy dog"] * 50
    tok.train_from_iterator(corpus, vocab_size=300, min_frequency=1,
                            special_tokens=["<|pad|>", "<|endoftext|>"])
    tok.save(os.path.join(d, "tokenizer.json"))
    meta = {"vocab_size": tok.get_vocab_size(), "block_size": BLOCK_SIZE,
            "pad_id": tok.token_to_id("<|pad|>"), "eos_id": tok.token_to_id("<|endoftext|>")}
    with open(os.path.join(d, "meta.json"), "w") as f:
        json.dump(meta, f)

    torch.manual_seed(0)
    model = MiniGPT(meta["vocab_size"], CFG["embed_dim"], CFG["n_heads"], CFG["n_layers"],
                    BLOCK_SIZE, dropout=0.0)
    model.eval()
    torch.save({"model": model.state_dict(), "config": CFG, "val_loss": 1.0},
               os.path.join(d, "model_best.pt"))

    quantize_model_(model, bits=4, group_size=16)
    torch.save({"model": model.state_dict(), "config": CFG, "group_size": 16, "val_loss": 1.0},
               os.path.join(d, "model_int4.pt"))
    return d


class BenchmarkTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ckpt_dir = make_checkpoint_dir()
        cls.tokenizer = load_tokenizer(cls.ckpt_dir)
        cls.model, cls.meta, _ = benchmark.load_model(cls.ckpt_dir, "cpu")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.ckpt_dir, ignore_errors=True)


class TestKVCacheCorrectness(BenchmarkTestBase):
    def test_incremental_decode_matches_full_forward(self):
        """Logits from cached one-token decode steps == logits of a full recompute."""
        torch.manual_seed(1)
        ids = torch.randint(2, self.meta["vocab_size"], (1, BLOCK_SIZE))
        prefill = 5
        with torch.no_grad():
            logits, _, past = self.model(ids[:, :prefill], use_cache=True)
            for t in range(prefill, BLOCK_SIZE):
                full, _ = self.model(ids[:, :t])
                torch.testing.assert_close(logits[:, -1], full[:, -1], atol=1e-5, rtol=1e-5)
                logits, _, past = self.model(ids[:, t:t + 1], past_kv=past, use_cache=True)

    def test_cached_and_uncached_greedy_tokens_identical(self):
        # 10 + 30 > BLOCK_SIZE exercises the sliding-window re-prefill branch.
        for prompt_len, gen in [(4, 10), (10, 30)]:
            prompt = benchmark.synthetic_prompt(self.tokenizer, prompt_len, seed=3)
            a = benchmark.timed_generate(self.model, prompt, gen, use_cache=True)
            b = benchmark.timed_generate(self.model, prompt, gen, use_cache=False)
            self.assertEqual(a["token_ids"], b["token_ids"], f"prompt={prompt_len} gen={gen}")


class TestTimedGenerate(BenchmarkTestBase):
    def test_exact_token_count_and_timing_order(self):
        prompt = benchmark.synthetic_prompt(self.tokenizer, 6, seed=0)
        r = benchmark.timed_generate(self.model, prompt, 9)
        self.assertEqual(r["generated_tokens"], 9)
        self.assertEqual(len(r["token_ids"]), 9)
        self.assertGreater(r["ttft_s"], 0)
        self.assertGreaterEqual(r["total_s"], r["ttft_s"])

    def test_kv_cache_bytes(self):
        prompt = benchmark.synthetic_prompt(self.tokenizer, 6, seed=0)
        r = benchmark.timed_generate(self.model, prompt, 5)
        # Cache holds prompt + all generated tokens except the last one sampled.
        seq = 6 + 5 - 1
        expected = 2 * CFG["n_layers"] * 1 * seq * CFG["embed_dim"] * 4  # K+V, fp32
        self.assertEqual(r["kv_cache_bytes"], expected)
        self.assertEqual(benchmark.timed_generate(self.model, prompt, 5, use_cache=False)["kv_cache_bytes"], 0)

    def test_invalid_arguments(self):
        with self.assertRaises(ValueError):
            benchmark.timed_generate(self.model, [], 4)
        with self.assertRaises(ValueError):
            benchmark.timed_generate(self.model, [5], 0)
        with self.assertRaises(ValueError):
            benchmark.run_config(self.model, self.tokenizer, BLOCK_SIZE + 1, 4, True, 0, 1, 0, "cpu")


class TestHelpers(BenchmarkTestBase):
    def test_synthetic_prompt_is_deterministic_and_excludes_specials(self):
        a = benchmark.synthetic_prompt(self.tokenizer, 200, seed=7)
        self.assertEqual(a, benchmark.synthetic_prompt(self.tokenizer, 200, seed=7))
        self.assertEqual(len(a), 200)
        self.assertNotIn(self.meta["pad_id"], a)
        self.assertNotIn(self.meta["eos_id"], a)

    def test_weight_nbytes_counts_tied_weights_once(self):
        n_params = sum(p.numel() for p in self.model.parameters())  # parameters() dedups ties
        self.assertEqual(benchmark.weight_nbytes(self.model), n_params * 4)

    def test_process_memory(self):
        mem = benchmark.process_memory()
        if sys.platform in ("win32", "linux"):
            self.assertGreater(mem["rss_bytes"], 0)
            self.assertGreaterEqual(mem["peak_rss_bytes"], mem["rss_bytes"])

    def test_int_list_parser(self):
        self.assertEqual(benchmark._int_list("1,2, 3"), [1, 2, 3])
        for bad in ("", "a,b", "0", "-4"):
            with self.assertRaises(Exception):
                benchmark._int_list(bad)


class TestEndToEnd(BenchmarkTestBase):
    def _run(self, *extra):
        out_json = os.path.join(self.ckpt_dir, "r.json")
        out_csv = os.path.join(self.ckpt_dir, "r.csv")
        rc = benchmark.main(["--checkpoint_dir", self.ckpt_dir, "--prompt-lens", "4,8",
                             "--gen-lens", "3", "--warmup", "1", "--repeats", "2",
                             "--output", out_json, "--csv", out_csv, *extra])
        self.assertEqual(rc, 0)
        with open(out_json) as f:
            report = json.load(f)
        with open(out_csv, newline="") as f:
            rows = list(csv.DictReader(f))
        return report, rows

    def test_fp32_report_with_no_cache_comparison(self):
        report, rows = self._run("--compare-no-cache")
        self.assertEqual(report["model"]["precision"], "fp32")
        self.assertEqual(report["model"]["block_size"], BLOCK_SIZE)
        self.assertGreater(report["load"]["load_time_s"], 0)
        self.assertEqual(len(report["results"]), 4)  # 2 prompt lens x 1 gen len x 2 modes
        self.assertEqual([r["use_cache"] for r in report["results"]], [True, True, False, False])
        for r in report["results"]:
            self.assertEqual(r["generated_tokens"], 3)
            self.assertEqual(len(r["runs"]), 2)
            self.assertEqual(set(r["stats"]), set(benchmark.METRICS))
        self.assertEqual(len(rows), 4)
        self.assertEqual(list(rows[0]), benchmark.CSV_FIELDS)

    def test_int4_quantized_checkpoint(self):
        report, rows = self._run("--quantized", "--bits", "4")
        fp32_bytes = benchmark.weight_nbytes(self.model)
        self.assertEqual(report["model"]["precision"], "int4")
        # Packed INT4 buffers are counted, and are smaller than the fp32 weights.
        self.assertLess(report["model"]["weight_bytes"], fp32_bytes)
        self.assertGreater(report["model"]["weight_bytes"], report["model"]["trainable_params"] * 4)
        self.assertEqual(report["model"]["checkpoint"], "model_int4.pt")
        self.assertTrue(all(r["precision"] == "int4" for r in rows))


if __name__ == "__main__":
    unittest.main()
