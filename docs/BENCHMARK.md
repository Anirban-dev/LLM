# Inference Benchmarking

`server/benchmark.py` measures how fast a checkpoint generates tokens and how
much memory it uses: FP32 or quantized, with or without the KV cache, over a
grid of prompt and generation lengths. It uses the server's own
`app.inference.load_model()` and `MiniGPT` forward pass, so it measures the
code that actually serves requests.

---

## Running it

From inside `server/` (after `uv sync`):

```bash
# FP32 model_best.pt from ../training/checkpoints, default grid
uv run python benchmark.py

# Quantized checkpoints (made by training/quantize.py)
uv run python benchmark.py --quantized --bits 8
uv run python benchmark.py --quantized --bits 4

# Full example: custom grid, KV-cache on/off comparison, saved reports
uv run python benchmark.py --prompt-lens 16,128,448 --gen-lens 32,128 \
    --warmup 1 --repeats 3 --compare-no-cache \
    --output bench.json --csv bench.csv
```

| Flag | Default | Meaning |
|---|---|---|
| `--checkpoint_dir` | `../training/checkpoints` | Folder with `meta.json`, `tokenizer.json`, checkpoints |
| `--quantized --bits {2,4,8}` | off | Load `model_int{bits}.pt` instead of `model_best.pt` |
| `--device` | `cpu` | `cuda` is supported for FP32; quantized always runs on CPU |
| `--prompt-lens` | `16,64,256` | Prompt lengths in tokens (must be `<= block_size`) |
| `--gen-lens` | `32,128` | Tokens to generate per run |
| `--warmup` / `--repeats` | `1` / `3` | Untimed warm-up runs, then timed runs per config |
| `--compare-no-cache` | off | Also run every config with the KV cache disabled |
| `--threads` | torch default | `torch.set_num_threads()` |
| `--output` / `--csv` | none | Full JSON report / one row per config |

## What is measured

| Metric | Definition |
|---|---|
| `load_time_s` | `load_tokenizer()` + `load_model()`, measured once |
| `ttft_s` | Time to first token: prefill forward pass over the prompt + choosing token 1 |
| `total_s` | Prefill + all decode steps |
| `decode_tok_per_s` | `(generated - 1) / (total_s - ttft_s)`: steady-state decode, prefill excluded |
| `e2e_tok_per_s` | `generated / total_s` |
| `kv_cache_bytes` | Bytes held by the K/V tensors at the end of a run |
| `weight_bytes` | Every state_dict tensor, shared storage counted once (includes packed INT4/INT8 weights, which `parameters()` misses) |
| `peak_rss_bytes` | Process peak resident memory (Windows working set; Linux `ru_maxrss`). Process-lifetime, so it never decreases between configs |

The JSON report also records host/torch metadata, model shape, every raw
run, and mean/median/min/max/stdev per metric. The table and CSV show medians.

**Methodology choices:**

- **Synthetic prompts.** Token ids are drawn uniformly from the non-special
  vocabulary with a fixed seed, so prompt lengths are exact and runs are
  reproducible.
- **Greedy decoding, EOS ignored.** Every run generates exactly
  `max_new_tokens`, so configs are comparable. Top-k/top-p sampling cost is
  not included.
- **Same decode loop as the model.** It mirrors `MiniGPT.generate()`,
  including the full re-prefill once the cache reaches `block_size`. The
  test suite checks that cached and uncached decoding produce identical
  tokens and matching logits.

## Example results

> **These numbers come from a randomly initialised, untrained checkpoint**
> with `train.py`'s default architecture. Latency and memory depend on
> tensor shapes, not learned values, so they are representative of a
> trained model of that size. Output quality is meaningless.

**Host:** AMD Ryzen 7 8840HS (8 cores / 16 threads), 32 GB RAM, Windows 11,
Python 3.12.10, torch 2.13.0+cpu, 8 torch threads (default), no GPU.
**Model:** 23,117,696 params, `embed_dim=448, n_heads=8, n_layers=8,
block_size=512, vocab_size=8000`.
**Settings:** `--warmup 1 --repeats 3`, medians shown.

### Precision and KV cache

| Precision | KV cache | Prompt | Gen | TTFT (ms) | Total (ms) | Decode tok/s | KV cache (MiB) |
|---|---|---:|---:|---:|---:|---:|---:|
| FP32 | on  | 16  | 128 | 16.7  | 2,085  | 61.4 | 3.9  |
| FP32 | off | 16  | 128 | 17.0  | 3,859  | 33.1 | 0    |
| FP32 | on  | 128 | 128 | 39.0  | 2,209  | 58.5 | 7.0  |
| FP32 | off | 128 | 128 | 38.2  | 6,759  | 18.9 | 0    |
| FP32 | on  | 448 | 32  | 108.3 | 670    | 55.2 | 13.1 |
| FP32 | off | 448 | 32  | 110.2 | 3,732  | 8.6  | 0    |
| FP32 | on  | 448 | 128 | 113.5 | 9,360  | 13.7 | 14.0 |
| INT8 | on  | 128 | 128 | 26.2  | 2,097  | 61.7 | 7.0  |
| INT8 | on  | 448 | 32  | 57.0  | 584    | 58.7 | 13.1 |
| INT4 | on  | 128 | 128 | 138.2 | 12,094 | 10.6 | 7.0  |
| INT4 | on  | 448 | 32  | 197.7 | 3,077  | 10.8 | 13.1 |

| Precision | Weights in memory | Checkpoint file | Load time | Peak RSS |
|---|---:|---:|---:|---:|
| FP32 | 88.2 MiB | 92.5 MB | 677 ms | 399 MiB |
| INT8 | 36.5 MiB | 38.3 MB | 1,207 ms | 479 MiB |
| INT4 | 28.3 MiB | 29.7 MB | 963 ms | 339 MiB |

### Thread scaling (FP32, prompt 128, gen 64, KV cache on)

| Threads | TTFT (ms) | Decode tok/s |
|---:|---:|---:|
| 1  | 142.0 | 44.8 |
| 4  | 61.8  | 58.1 |
| 8  | 38.2  | 62.5 |
| 16 | 72.4  | 51.1 |

### What these numbers show

1. **The KV cache works and pays off:** 1.9× faster decode at a 16-token
   prompt, rising to 6.5× at 448 tokens. Without the cache, every step
   recomputes attention over the whole context.
2. **There is a cliff at the context window.** Prompt 448 + 128 generated
   tokens passes `block_size=512`. From then on, `generate()` re-prefills the
   last 512 tokens on every step (`model.py`, the `cache_len >= block_size`
   branch), and decode falls from about 55 to 13.7 tok/s. Learned absolute
   position embeddings make a cheap sliding window impossible without
   re-encoding.
3. **INT4 is the smallest but the slowest:** decode is 5–6× slower than
   FP32 in every config. `QuantLinear.forward()` dequantizes the whole weight matrix on every
   call, using Python loops over bit-planes and groups.
4. **INT8 halves TTFT on long prompts** (native `quantize_dynamic` kernels)
   but decodes at FP32 speed. Its peak RSS is the highest, because the FP32
   model is materialised before conversion.
5. **Batch-1 decode barely scales with threads** (1 → 8 threads: 1.4×), while
   prefill scales 3.7×. Decode is bound by per-step overhead and memory
   traffic, not FLOPs. Using all 16 SMT threads is slower than 8.

## Tests

```bash
cd server
uv run python -m unittest discover -s tests -v
```

The tests use a tiny random model in a temp directory: no trained
checkpoint, no network, CPU only, about 4 s. They cover KV-cache
correctness, exact token counts, KV-cache byte accounting, report/CSV
schema, the INT4 load path, and input validation.

## Limitations

- Batch size 1 only. Concurrent-request throughput is not measured.
- Measures the model loop, not HTTP/SSE overhead or tokenizer decode.
- Peak RSS is per process. Run one precision per invocation to compare
  peaks, as the example above does.
- Wall-clock timings on a laptop vary with thermals and background load.
  Use `--repeats` and compare medians.
