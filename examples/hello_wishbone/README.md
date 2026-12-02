# Hello Wishbone

The minimal smoke test, the "hello world" of the platform. The design
exposes a 512-word (2 KB) **echo RAM** over Wishbone: write any word, read
it back. No registers, no logic, no surprises. The app writes a pattern and
reads it back, confirming the full path (build → program → write → read)
works end to end. If this design works on a board, everything below it
(network path, bridge firmware, bus wiring, client plumbing) is proven, so
when your own design misbehaves you debug its logic, not the plumbing.

Source: [`examples/hello_wishbone/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/hello_wishbone)
in the `manhattan-reasoning-sdk` repo.

## Run it

From the root of the SDK repo, after `mrg login`:

```bash
# Optional: the interface contract in simulation (no board needed)
pytest examples/hello_wishbone

# On real hardware
mrg run examples/hello_wishbone/client_sdk.py
```

`mrg run` builds the bitstream on your machine in Docker (without Docker it
stops and says how to fix that; `--cloud` builds in the cloud instead), then
programs a board and runs the app:

```text
writing pattern ...
reading back ...
  [0] 0xdeadbeef → OK
  [1] 0xcafebabe → OK
  [2] 0x12345678 → OK
  [3] 0xabcdef01 → OK
burst write + read-back ...
  wrote ['0x1111', '0x2222', '0x3333', '0x4444']
  read  ['0x1111', '0x2222', '0x3333', '0x4444'] → OK
fixed-address burst write ...
  pushed 8 words, read back 0xaaaa0007 → OK (last word won)
```

## The whole app

It's about as small as an `mrg.cloud.App` gets:

```python
import manhattan_reasoning_gym as mrg


class Regs(mrg.cloud.RegisterMap):
    # The EchoSlave exposes a 512-word (2 KB) echo RAM starting at byte 0.
    ECHO = 0x0000


app = mrg.cloud.App(
    "hello_wishbone",
    design="examples/hello_wishbone/design.py",
    registers=Regs,
)


@app.local_entrypoint()
def main():
    with app:
        pattern = [0xDEADBEEF, 0xCAFEBABE, 0x12345678, 0xABCDEF01]

        print("writing pattern ...")
        for i, word in enumerate(pattern):
            app.write(Regs.ECHO + i * 4, word)

        print("reading back ...")
        for i, expected in enumerate(pattern):
            got = app.read(Regs.ECHO + i * 4)
            status = "OK" if got == expected else f"MISMATCH (got {got:#010x})"
            print(f"  [{i}] {expected:#010x} → {status}")

        print("burst write + read-back ...")
        burst = [0x1111, 0x2222, 0x3333, 0x4444]
        app.write(Regs.ECHO, burst)
        got_burst = app.read(Regs.ECHO, count=len(burst))
        status = "OK" if got_burst == burst else "MISMATCH"
        print(f"  wrote {[hex(w) for w in burst]}")
        print(f"  read  {[hex(w) for w in got_burst]} → {status}")

        # fixed_address=True repeats the address for every word (a FIFO /
        # push-register port); on this plain memory the last word wins.
        print("fixed-address burst write ...")
        pushed = [0xAAAA0000 | i for i in range(8)]
        app.write(Regs.ECHO, pushed, fixed_address=True)
        got_fixed = app.read(Regs.ECHO)
        status = "OK (last word won)" if got_fixed == pushed[-1] else "MISMATCH"
        print(f"  pushed {len(pushed)} words, read back {got_fixed:#010x} → {status}")
```

`with app:` releases the board when `main()` returns. This is the best
starting point for [writing your own app](https://docs.manhattanreasoning.com/guides/sdk/):
swap in your own design and register map, and replace `main()` with your
logic.

## Address map

Nothing to document: byte offsets 0x000–0x7FC are 512 plain words of
storage. Reads return whatever was last written.

## Contents

- `design.py`: `EchoSlave`, the memory behind the Wishbone B4 slave
  contract (registered single-cycle ack)
- `client_sdk.py`: the `mrg run` app above
- `client.py`: the same smoke test over the raw bridge protocol, for a
  board you can reach directly on its LAN (writes a 512-word pattern,
  reads it back, verifies it word for word):
  `python examples/hello_wishbone/client.py --host 192.168.1.101`
  prints `OK: 512 words written and read back intact`
- `tests/`: simulation tests of the interface contract (pytest + the
  Amaranth simulator, no hardware)

Ported from the ecp5-ethernet-soc prototype, where it was the
hardware-verified echo workload used for the original latency
measurements.
