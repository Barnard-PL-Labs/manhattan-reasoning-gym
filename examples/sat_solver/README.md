# SAT solver

A **brute-force boolean satisfiability solver** in hardware, the primary
research target workload. Every clock cycle it evaluates all clauses
combinationally in parallel against the current candidate assignment, while
a binary counter sweeps the assignment space. Worst case is `2^n_vars`
cycles, 2^10 = 1024 cycles ≈ 20 µs for 10 variables at 50 MHz.

It's deliberately the naive baseline: a fast, verifiable reward signal that
an agent is meant to *improve on* (toward DPLL/CDCL-style reasoning).

Source: [`examples/sat_solver/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/sat_solver)
in the `manhattan-reasoning-sdk` repo.

## Run it

From the root of the SDK repo, after `mrg login`:

```bash
# Optional: unit + Amaranth simulation tests (no board needed)
pytest examples/sat_solver

# On real hardware
mrg run examples/sat_solver/client_sdk.py
```

`mrg run` builds the bitstream on your machine in Docker (without Docker it
stops and says how to fix that; `--cloud` builds in the cloud instead), then
programs a board and runs the app:

```text
solving ...
SAT  (3 cycles)  model={'x1': False, 'x2': True, 'x3': False}
solving (x1) ∧ (¬x1) ...
UNSAT  (2 cycles)
```

`client_sdk.py` writes a small satisfiable formula,
`(x1 ∨ x2) ∧ (¬x1 ∨ x3)`, then an unsatisfiable one, `x1 ∧ ¬x1`, directly
demonstrating the write-formula → start → poll → read-model sequence. The
counter starts at the all-false assignment, so the first formula is solved
on the third candidate (`x2` true, the rest false).

## Limits

The design is sized at synthesis time:

| Parameter | Max | Constant |
| --- | --- | --- |
| Variables | 10 | `MAX_VARS` |
| Clauses | 20 | `MAX_CLAUSES` |
| Literals per clause | 10 | `CLAUSE_LEN` |

So this build solves formulas of **up to 10 variables**. Raising `MAX_VARS`
alone tops out at **15**: `n_vars` is written as a 4-bit field (0..15), and
so is each literal's variable index, so going further means widening both
register encodings. Beyond that, brute force itself is the wall: the search
is `2^n`, so it gets impractical well before that.

## Register map

32-bit registers; byte offset = 4 × word offset, relative to the design's
Wishbone region.

| Word | Byte | Access | Contents |
| --- | --- | --- | --- |
| 0 | `0x000` | W | bit 0 = start (auto-clears next cycle) |
| 0 | `0x000` | R | bit 0 = done, bit 1 = sat |
| 1 | `0x004` | W | `n_vars` (4 bits) |
| 2 | `0x008` | W | `n_clauses` (5 bits) |
| 3 | `0x00C` | R | model, bit *i* = value of variable *i+1* (valid when sat) |
| 4 | `0x010` | R | cycles taken (20 bits, diagnostic) |
| 8 + c·10 + l | `0x020 + 4·(c·10+l)` | W | literal for clause *c*, slot *l*: bits[3:0] = variable (0-based), bit 4 = negated, bit 5 = slot used |

Writing 0 to a literal register clears its `used` bit. Literal registers
keep their value between solves, so clear any slot a new formula doesn't
use. `client_sdk.py` and `client.py` both do this by always writing all 200
literal words in one burst.

Solve sequence (what `client.py` does):

1. Write 200 words at byte offset `0x020`: the encoded literal block
2. Write 2 words at `0x004`: `n_vars`, `n_clauses`
3. Write 1 word at `0x000`: start
4. Read `0x000` until bit 0 (done) is set
5. If bit 1 (sat) is set, read the model from `0x00C`

## Contents

- `design.py`: the Amaranth design, the `BruteForceSAT` core plus the
  `SATSlave` Wishbone B4 slave register file, in a single file
- `client_sdk.py`: the `mrg run` app above
- `client.py`: reference client for a board you can reach directly on its
  LAN. It encodes CNF formulas into register-level Wishbone transactions
  over the generic bridge wire protocol (codec included, so the file is
  self-contained), runs the solver, and decodes the results
- `tests/sim/`: Amaranth clock-cycle simulations of `SATSlave`, and of
  `client_sdk.py` driving it (no hardware)
- `tests/unit/`: Python unit tests for the design constants and Wishbone
  address map (`test_soc_parameters.py`), and C tests of the bridge
  firmware's request framing (`test_network_stack.c`, functions copied
  from the firmware's `wishbone_tcp.c`)

## Without the cloud

```bash
# Bare-metal C framing tests (no hardware, no cross-compiler)
gcc -std=c11 -Wall -Wextra -g examples/sat_solver/tests/unit/test_network_stack.c -o /tmp/test_network_stack
/tmp/test_network_stack

# Against a board on your LAN running the Wishbone-bridge firmware
python examples/sat_solver/client.py                     # built-in test formulas
python examples/sat_solver/client.py myformula.cnf       # DIMACS CNF file
python examples/sat_solver/client.py --host 192.168.1.101 --port 1234 myformula.cnf
```
