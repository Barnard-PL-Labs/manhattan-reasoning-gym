"""SAT solver example using the Cloud FPGA SDK.

Run with:
    mrg run examples/sat_solver/client_sdk.py

Solves: (x1 ∨ x2) ∧ (¬x1 ∨ x3), then the unsatisfiable (x1) ∧ (¬x1)
"""

import time

import manhattan_reasoning_gym

MAX_VARS = 10
MAX_CLAUSES = 20
CLAUSE_LEN = 10
LIT_BASE_WORD = 8  # first literal register is at word offset 8


class Regs(manhattan_reasoning_gym.cloud.RegisterMap):
    # word 0: W bit0=start (auto-clears), R bit0=done bit1=sat
    CTRL      = 0x0000
    N_VARS    = 0x0004   # word 1
    N_CLAUSES = 0x0008   # word 2
    MODEL     = 0x000C   # word 3 (valid when sat=1)
    CYCLES    = 0x0010   # word 4
    LITERALS  = LIT_BASE_WORD * 4  # words 8..207, one per (clause, slot)


def encode_lit(var: int, negated: bool) -> int:
    """Pack a literal as the register expects: bits[3:0]=var, bit4=neg, bit5=used."""
    return (1 << 5) | ((1 if negated else 0) << 4) | (var & 0xF)


def encode_literals(clauses: list[list[tuple[int, bool]]]) -> list[int]:
    """The whole literal register block for a formula.

    One word per (clause, slot), MAX_CLAUSES * CLAUSE_LEN in all. Slots the
    formula doesn't use are 0 (the `used` bit clear), so writing the block
    also erases whatever an earlier formula left in the registers.
    """
    words = [0] * (MAX_CLAUSES * CLAUSE_LEN)
    for c, lits in enumerate(clauses):
        for slot, (var, neg) in enumerate(lits):
            words[c * CLAUSE_LEN + slot] = encode_lit(var, neg)
    return words


app = manhattan_reasoning_gym.cloud.App(
    "sat_solver",
    design="examples/sat_solver/design.py",
    registers=Regs,
)


def solve(n_vars: int, clauses: list[list[tuple[int, bool]]]) -> tuple[bool, int, int]:
    """Load a formula, run the solver, return (sat, model, cycles).

    Variables are 0-based; each literal is (var, negated).
    """
    if not 1 <= n_vars <= MAX_VARS:
        raise ValueError(f"n_vars must be 1..{MAX_VARS}, got {n_vars}")
    if not 1 <= len(clauses) <= MAX_CLAUSES:
        raise ValueError(f"need 1..{MAX_CLAUSES} clauses, got {len(clauses)}")
    if any(len(lits) > CLAUSE_LEN for lits in clauses):
        raise ValueError(f"clauses are limited to {CLAUSE_LEN} literals")

    # Literal registers keep their value between solves: write the full block
    # (one burst) so no slot from a previous formula is left behind.
    app.write(Regs.LITERALS, encode_literals(clauses))
    app.write(Regs.N_VARS, n_vars)
    app.write(Regs.N_CLAUSES, len(clauses))
    app.write(Regs.CTRL, 1)  # start

    while True:
        ctrl = app.read(Regs.CTRL)
        if ctrl & 1:  # done
            break
        time.sleep(0.005)

    sat = bool(ctrl & 2)
    model = app.read(Regs.MODEL) if sat else 0
    return sat, model, app.read(Regs.CYCLES)


def report(n_vars: int, sat: bool, model: int, cycles: int) -> None:
    if sat:
        assignment = {f"x{i+1}": bool((model >> i) & 1) for i in range(n_vars)}
        print(f"SAT  ({cycles} cycles)  model={assignment}")
    else:
        print(f"UNSAT  ({cycles} cycles)")


# FPGA BRUTE FORCE SAT SOLVER (for demonstration purposes only; not efficient!)

@app.local_entrypoint()
def main():
    with app:
        # Formula: (x1 ∨ x2) ∧ (¬x1 ∨ x3)   [0-based vars: 0=x1, 1=x2, 2=x3]
        clauses = [
            [(0, False), (1, False)],   # x1 ∨ x2
            [(0, True),  (2, False)],   # ¬x1 ∨ x3
        ]
        print("solving ...")
        report(3, *solve(3, clauses))

        # UNSAT example: (x1) ∧ (¬x1)   — trivially contradictory
        clauses_unsat = [
            [(0, False)],   # x1
            [(0, True)],    # ¬x1
        ]
        print("solving (x1) ∧ (¬x1) ...")
        report(1, *solve(1, clauses_unsat))
