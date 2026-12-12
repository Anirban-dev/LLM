"""
benchmark.py — reproducible CPU/GPU inference benchmark for the Mini LLM.

Run from inside server/:

    uv run python benchmark.py                                  # FP32, defaults
    uv run python benchmark.py --quantized --bits 8             # INT8 checkpoint
    uv run python benchmark.py --prompt-lens 16,128 --gen-lens 32,128 \
        --repeats 5 --compare-no-cache --output results.json --csv results.csv

What is measured (all wall-clock, time.perf_counter):

* load_time_s      — load_tokenizer() + load_model() from app.inference, once.
* ttft_s           — time to first token: prefill forward pass over the prompt
                     + selecting the first token.
* total_s          — prefill + every decode step until max_new_tokens.
* decode_tok_per_s — (generated_tokens - 1) / (total_s - ttft_s): steady-state
                     decode throughput, excluding prefill.
* e2e_tok_per_s    — generated_tokens / total_s.
* kv_cache_bytes   — bytes held by the KV cache tensors at the end of a run
                     (0 with --compare-no-cache's uncached mode).
* rss / peak RSS   — process resident memory (Windows: working set, Linux:
                     /proc + getrusage). Peak is process-lifetime, so it is
                     monotonic across configs.

Methodology notes:

* Prompts are synthetic: token ids drawn uniformly (seeded) from the vocab,
  excluding special tokens, so prompt token counts are exact.
* Token selection is greedy (argmax) and EOS is ignored, so every run
  generates exactly max_new_tokens and timings isolate model compute from
  sampling randomness. Sampling (top-k/top-p) cost is not included.
* The decode loop mirrors MiniGPT.generate(): cached prefill, one-token
  decode steps with past_kv, and a full re-prefill of the last block_size
  tokens once the cache reaches block_size.
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import json
import os
import platform
import random
import statistics
import sys
import time
from typing import Any

import torch

from app.inference import load_model, load_tokenizer

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CHECKPOINT_DIR = os.path.normpath(os.path.join(_THIS_DIR, "..", "training", "checkpoints"))

SPECIAL_TOKENS = ("<|pad|>", "<|endoftext|>")
METRICS = ("ttft_s", "total_s", "decode_tok_per_s", "e2e_tok_per_s")


# ── Process memory ─────────────────────────────────────────────────────────

def process_memory() -> dict[str, int | None]:
    """Current and peak resident memory of this process, in bytes.

    Returns None for a value the platform cannot report.
    """
    if sys.platform == "win32":
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        psapi = ctypes.WinDLL("psapi")
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), ctypes.c_ulong,
        ]
        ok = psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        )
        if not ok:
            return {"rss_bytes": None, "peak_rss_bytes": None}
        return {"rss_bytes": counters.WorkingSetSize,
                "peak_rss_bytes": counters.PeakWorkingSetSize}

    rss = peak = None
    try:
        with open("/proc/self/statm") as f:
            rss = int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource
        maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak = maxrss if sys.platform == "darwin" else maxrss * 1024  # macOS: bytes, Linux: KiB
    except (ImportError, OSError):
        pass
    return {"rss_bytes": rss, "peak_rss_bytes": peak}


# ── Measurement ────────────────────────────────────────────────────────────

def _sync(device: str) -> None:
    if str(device).startswith("cuda"):
        torch.cuda.synchronize()


def kv_cache_nbytes(past_kv) -> int:
    if not past_kv:
        return 0
    return sum(t.numel() * t.element_size() for layer in past_kv for t in layer)


@torch.no_grad()
def timed_generate(model, prompt_ids: list[int], max_new_tokens: int,
                   use_cache: bool = True, device: str = "cpu") -> dict[str, Any]:
    """Greedy generation of exactly max_new_tokens tokens, with timings.

    Returns a dict with ttft_s, total_s, generated_tokens, the generated
    token ids, and kv_cache_bytes.
    """
    if max_new_tokens < 1:
        raise ValueError("max_new_tokens must be >= 1")
    if not prompt_ids:
        raise ValueError("prompt_ids must be non-empty")

    block_size = model.block_size
    idx = torch.tensor([prompt_ids], dtype=torch.long, device=device)
    generated: list[int] = []
    past_kv = None

    _sync(device)
    t0 = time.perf_counter()

    # Prefill
    if use_cache:
        logits, _, past_kv = model(idx[:, -block_size:], use_cache=True)
    else:
        logits, _ = model(idx[:, -block_size:])
    next_token = logits[:, -1, :].argmax(dim=-1, keepdim=True)
    _sync(device)
    ttft = time.perf_counter() - t0
    generated.append(next_token.item())
    idx = torch.cat([idx, next_token], dim=1)

    # Decode
    for _ in range(max_new_tokens - 1):
        if use_cache:
            if past_kv[0][0].shape[2] >= block_size:
                logits, _, past_kv = model(idx[:, -block_size:], use_cache=True)
            else:
                logits, _, past_kv = model(next_token, past_kv=past_kv, use_cache=True)
        else:
            logits, _ = model(idx[:, -block_size:])
        next_token = logits[:, -1, :].argmax(dim=-1, keepdim=True)
        generated.append(next_token.item())
        idx = torch.cat([idx, next_token], dim=1)

    _sync(device)
    total = time.perf_counter() - t0

    return {
        "ttft_s": ttft,
        "total_s": total,
        "generated_tokens": len(generated),
        "token_ids": generated,
        "kv_cache_bytes": kv_cache_nbytes(past_kv),
    }


def synthetic_prompt(tokenizer, length: int, seed: int) -> list[int]:
    """`length` token ids sampled uniformly from the non-special vocabulary."""
    if length < 1:
        raise ValueError("prompt length must be >= 1")
    special = {tokenizer.token_to_id(t) for t in SPECIAL_TOKENS} - {None}
    candidates = [i for i in range(tokenizer.get_vocab_size()) if i not in special]
    rng = random.Random(seed)
    return [rng.choice(candidates) for _ in range(length)]


def summarize(values: list[float]) -> dict[str, float]:
    return {
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
    }


def run_config(model, tokenizer, prompt_len: int, gen_len: int, use_cache: bool,
               warmup: int, repeats: int, seed: int, device: str) -> dict[str, Any]:
    if prompt_len > model.block_size:
        raise ValueError(
            f"prompt length {prompt_len} exceeds the model's block_size "
            f"({model.block_size}); it would be silently truncated."
        )
    prompt = synthetic_prompt(tokenizer, prompt_len, seed)

    for _ in range(warmup):
        timed_generate(model, prompt, gen_len, use_cache=use_cache, device=device)

    runs = []
    for _ in range(repeats):
        r = timed_generate(model, prompt, gen_len, use_cache=use_cache, device=device)
        decode_s = r["total_s"] - r["ttft_s"]
        runs.append({
            "ttft_s": r["ttft_s"],
            "total_s": r["total_s"],
            "decode_tok_per_s": (r["generated_tokens"] - 1) / decode_s if decode_s > 0 else None,
            "e2e_tok_per_s": r["generated_tokens"] / r["total_s"],
            "generated_tokens": r["generated_tokens"],
            "kv_cache_bytes": r["kv_cache_bytes"],
        })

    stats = {}
    for m in METRICS:
        vals = [r[m] for r in runs if r[m] is not None]
        if vals:
            stats[m] = summarize(vals)
    mem = process_memory()
    return {
        "prompt_tokens": prompt_len,
        "max_new_tokens": gen_len,
        "generated_tokens": runs[0]["generated_tokens"],
        "use_cache": use_cache,
        "warmup": warmup,
        "repeats": repeats,
        "kv_cache_bytes": runs[-1]["kv_cache_bytes"],
        "rss_bytes_after": mem["rss_bytes"],
        "peak_rss_bytes": mem["peak_rss_bytes"],
        "stats": stats,
        "runs": runs,
    }


# ── Metadata ───────────────────────────────────────────────────────────────

def environment_metadata(device: str) -> dict[str, Any]:
    meta = {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "logical_cpus": os.cpu_count(),
        "python": platform.python_version(),
        "torch": torch.__version__,
        "torch_threads": torch.get_num_threads(),
        "device": str(device),
    }
    if str(device).startswith("cuda"):
        meta["gpu"] = torch.cuda.get_device_name(0)
    return meta


def weight_nbytes(model) -> int:
    """Bytes of every tensor in the state_dict, counting shared storage once.

    Unlike model.parameters(), this includes INT4/INT2 packed buffers and
    torch's INT8 packed params, so precisions are comparable.
    """
    seen, total = set(), 0

    def add(t):
        nonlocal total
        if isinstance(t, (tuple, list)):
            for x in t:
                add(x)
            return
        if not isinstance(t, torch.Tensor):
            return
        key = (t.data_ptr(), t.numel(), t.dtype)
        if key in seen:
            return
        seen.add(key)
        total += t.numel() * t.element_size()

    for v in model.state_dict().values():
        add(v)
    return total


def model_metadata(model, meta: dict, checkpoint_dir: str, quantized: bool, bits: int) -> dict[str, Any]:
    ckpt_name = f"model_int{bits}.pt" if quantized else "model_best.pt"
    ckpt_path = os.path.join(checkpoint_dir, ckpt_name)
    first_attn = model.blocks[0].attn
    return {
        "checkpoint": ckpt_name,
        "checkpoint_file_bytes": os.path.getsize(ckpt_path) if os.path.exists(ckpt_path) else None,
        "precision": f"int{bits}" if quantized else "fp32",
        # nn.Parameter count only: quantized Linear weights live in buffers.
        "trainable_params": sum(p.numel() for p in model.parameters()),
        "weight_bytes": weight_nbytes(model),
        "n_layers": len(model.blocks),
        "n_heads": first_attn.n_heads,
        "embed_dim": first_attn.n_heads * first_attn.head_dim,
        "block_size": model.block_size,
        "vocab_size": meta["vocab_size"],
    }


# ── Output ─────────────────────────────────────────────────────────────────

CSV_FIELDS = [
    "precision", "use_cache", "prompt_tokens", "generated_tokens", "repeats",
    "ttft_ms_median", "total_ms_median", "decode_tok_per_s_median",
    "e2e_tok_per_s_median", "kv_cache_mib", "peak_rss_mib",
]


def to_csv_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    precision = report["model"]["precision"]
    for r in report["results"]:
        s = r["stats"]
        peak = r["peak_rss_bytes"]
        rows.append({
            "precision": precision,
            "use_cache": r["use_cache"],
            "prompt_tokens": r["prompt_tokens"],
            "generated_tokens": r["generated_tokens"],
            "repeats": r["repeats"],
            "ttft_ms_median": round(s["ttft_s"]["median"] * 1e3, 3),
            "total_ms_median": round(s["total_s"]["median"] * 1e3, 3),
            "decode_tok_per_s_median": round(s["decode_tok_per_s"]["median"], 2) if "decode_tok_per_s" in s else "",
            "e2e_tok_per_s_median": round(s["e2e_tok_per_s"]["median"], 2),
            "kv_cache_mib": round(r["kv_cache_bytes"] / 2**20, 3),
            "peak_rss_mib": round(peak / 2**20, 1) if peak else "",
        })
    return rows


def print_table(rows: list[dict[str, Any]]) -> None:
    cols = ["precision", "use_cache", "prompt_tokens", "generated_tokens", "ttft_ms_median",
            "total_ms_median", "decode_tok_per_s_median", "kv_cache_mib", "peak_rss_mib"]
    head = ["prec", "cache", "prompt", "gen", "TTFT ms", "total ms", "decode tok/s", "KV MiB", "peak MiB"]
    widths = [max(len(h), *(len(str(r[c])) for r in rows)) for h, c in zip(head, cols)]
    print("  ".join(h.rjust(w) for h, w in zip(head, widths)))
    for r in rows:
        print("  ".join(str(r[c]).rjust(w) for c, w in zip(cols, widths)))


# ── CLI ────────────────────────────────────────────────────────────────────

def _int_list(s: str) -> list[int]:
    try:
        vals = [int(x) for x in s.split(",") if x.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected comma-separated integers, got {s!r}")
    if not vals or any(v < 1 for v in vals):
        raise argparse.ArgumentTypeError("values must be positive integers")
    return vals


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Benchmark Mini LLM inference latency, throughput and memory.")
    ap.add_argument("--checkpoint_dir", default=DEFAULT_CHECKPOINT_DIR)
    ap.add_argument("--quantized", action="store_true", help="Load model_int{bits}.pt instead of model_best.pt")
    ap.add_argument("--bits", type=int, choices=(2, 4, 8), default=4)
    ap.add_argument("--device", default="cpu", help="cpu (default) or cuda. Quantized models always run on CPU.")
    ap.add_argument("--prompt-lens", type=_int_list, default=[16, 64, 256])
    ap.add_argument("--gen-lens", type=_int_list, default=[32, 128])
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--compare-no-cache", action="store_true",
                    help="Also run every config with the KV cache disabled (full recompute per token).")
    ap.add_argument("--threads", type=int, default=None, help="torch.set_num_threads() value")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--output", default=None, help="Write the full JSON report here")
    ap.add_argument("--csv", default=None, help="Write a one-row-per-config CSV summary here")
    return ap


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    if args.repeats < 1 or args.warmup < 0:
        raise ValueError("--repeats must be >= 1 and --warmup >= 0")
    if args.threads:
        torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)

    mem_before = process_memory()
    t0 = time.perf_counter()
    tokenizer = load_tokenizer(args.checkpoint_dir)
    model, meta, device = load_model(args.checkpoint_dir, args.device,
                                     quantized=args.quantized, bits=args.bits)
    load_time = time.perf_counter() - t0
    mem_after = process_memory()

    results = []
    modes = [True, False] if args.compare_no_cache else [True]
    for use_cache in modes:
        for p in args.prompt_lens:
            for g in args.gen_lens:
                results.append(run_config(model, tokenizer, p, g, use_cache,
                                          args.warmup, args.repeats, args.seed, device))

    return {
        "schema_version": 1,
        "created_unix": int(time.time()),
        "environment": environment_metadata(device),
        "model": model_metadata(model, meta, args.checkpoint_dir, args.quantized, args.bits),
        "load": {
            "load_time_s": load_time,
            "rss_bytes_before": mem_before["rss_bytes"],
            "rss_bytes_after": mem_after["rss_bytes"],
        },
        "methodology": {
            "prompts": "synthetic, uniform over non-special vocab, seeded",
            "sampling": "greedy argmax, EOS ignored (exactly max_new_tokens generated)",
            "seed": args.seed,
        },
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = run_benchmark(args)
    rows = to_csv_rows(report)

    m, e = report["model"], report["environment"]
    print(f"\nModel : {m['precision']} | weights {m['weight_bytes']/2**20:.2f} MiB in memory "
          f"(L={m['n_layers']} H={m['n_heads']} D={m['embed_dim']} ctx={m['block_size']} "
          f"vocab={m['vocab_size']})")
    print(f"Host  : {e['processor'] or e['machine']} | {e['logical_cpus']} logical CPUs | "
          f"torch {e['torch']} ({e['torch_threads']} threads) | {e['device']}")
    print(f"Load  : {report['load']['load_time_s']*1e3:.1f} ms\n")
    print_table(rows)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        print(f"\nJSON report -> {args.output}")
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            w.writeheader()
            w.writerows(rows)
        print(f"CSV summary -> {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
