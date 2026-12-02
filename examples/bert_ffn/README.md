# BERT feed-forward

A small but **architecturally faithful BERT encoder block** whose
**feed-forward network runs entirely on the FPGA**. The pipeline is a real
transformer:

```text
text → WordPiece tokenizer → embeddings → multi-head self-attention
     → FEED-FORWARD (on the FPGA) → residual + LayerNorm → block output
```

The feed-forward network is the classic BERT FFN, `GELU(x·W₁)·W₂` with the
4× hidden expansion, and **the whole sublayer executes in a single hardware
call** using the [`ffn_accel`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/ffn_accel)
INT8 accelerator: both projections, the int8 requantization between them,
and GELU all run on-chip. Everything else (attention, LayerNorm, softmax)
runs in float NumPy on the host.

Source: [`examples/bert_ffn/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/bert_ffn)
in the `manhattan-reasoning-sdk` repo.

## Why it's small

The accelerator's hardware shape is fixed at **8→32→8** (`d_model=8`,
`d_ff=32`), so the block is configured to match and sequences are capped at
the hardware's `M=4` (zero-padded inside the driver). This isn't a tiling
limit, it's the on-chip dimensions the bitstream was built for; the engine
itself tiles internally for any size. Scaling up is a
re-parameterize-and-rebuild of `ffn_accel`, bounded by the board's BRAM and
the MMIO load path, not by correctness.

## Run it

From the root of the SDK repo. The smoke test and the hardware run need
`pip install numpy transformers` (the tokenizer is `bert-base-uncased` from
Hugging Face, downloaded on first use); the unit tests need only numpy:

```bash
# Optional: unit tests (no board needed)
pytest examples/bert_ffn

# Hardware-free smoke test (golden backend, real tokenizer)
python examples/bert_ffn/client_sdk.py --sim --text "fpga runs bert"

# On real hardware (after mrg login, or with MRG_API_KEY set)
mrg run examples/bert_ffn/client_sdk.py
```

`mrg run` builds the bitstream on your machine in Docker (without Docker it
stops and says how to fix that; `--cloud` builds in the cloud instead), then
programs a board and runs the pipeline. Abridged output:

```text
  input    : 'fpga runs bert'
  tokens   : ['[CLS]', 'f', '##pg', '##a']
  ...
  config   : d_model=8  d_ff=32  heads=2  seq=4
  feed-forward backend: FPGA bert_ffn (session 5f0c6f1e)
  running the FFN sublayer on the accelerator ...
  ...
  FPGA vs golden FFN  : max abs diff = 0.000e+00 (EXACT MATCH)
  int8 FFN vs float   : relative L2 error = 0.83%
```

The full output also prints the token ids, the block output matrix and the
`[CLS]` sentence embedding. With `--sim` the backend line reads
`golden sim (no hardware)`.

## How the FFN reaches the FPGA

The FFN sublayer is injected into the block as a backend `ffn_fn(x, W1, W2)`:

1. **Quantize** `x`, `W1`, `W2` to per-tensor int8 and derive the requant
   constants + GELU table (`ffn_accel/golden.py`, `build_plan`).
2. **Stream** them through the 2 KB MMIO window and run the whole pipeline
   on-chip (`ffn_accel/accel.py`, `run_ffn`): the engine tiles, accumulates,
   requants, and applies GELU itself.
3. **Read back** the int8 result, check it's **bit-exact** against the
   golden model, and dequantize.

## Verification

The run cross-checks the hardware two ways: the FPGA output must be
**bit-exact** against the golden FFN backend (proving the hardware is
correct, and the run fails otherwise), and the int8 FFN is compared against
an exact-float forward to report the quantization error (typically a few
percent).

## Contents

- `client_sdk.py`: the SDK app and `@app.local_entrypoint()`; uses
  `ffn_accel/design.py` as the FPGA design and `ffn_accel/accel.py` as the
  host driver, unchanged
- `model.py`: the BERT block in NumPy (embeddings, attention, FFN seam,
  LayerNorm). The FFN sublayer calls an injected `ffn_fn` backend
- `tests/unit/`: pure-Python checks of the FFN backend, block forward, and
  the register map

## Recovery

`with app:` releases the session on exit, reflashing the base SoC back to
`idle`. If a board ever gets stuck in `error`, recover it with `mrg reset`.
