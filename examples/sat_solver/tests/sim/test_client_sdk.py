"""Run client_sdk.py against the simulated SATSlave (no board, no network).

`client_sdk.app` is swapped for a fake whose register file persists across
solves the way the hardware's does: every write the client has ever made is
replayed into a fresh SATSlave simulation each time it pulses start. So a
client that leaves stale literal slots behind from an earlier formula sees
them here too.
"""

import importlib.util
from pathlib import Path

import pytest
from amaranth.sim import Simulator

_HERE = Path(__file__).resolve().parents[2]


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pytest.importorskip("manhattan_reasoning_gym")
_design = _load("sat_solver_design_for_client", "design.py")
client_sdk = _load("sat_solver_client_sdk", "client_sdk.py")


class SimApp:
    """Stands in for `client_sdk.app`: write()/read() against SATSlave in sim."""

    def __init__(self):
        self.log: list[tuple[int, int]] = []  # (word, value), start pulses excluded
        self.ctrl = self.model = self.cycles = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, addr, value, fixed_address=False):
        assert addr % 4 == 0
        words = [value] if isinstance(value, int) else list(value)
        for i, v in enumerate(words):
            word = addr // 4 + (0 if fixed_address else i)
            if word == 0 and v & 1:
                self._run()
            else:
                self.log.append((word, v))

    def read(self, addr, count=1):
        assert count == 1
        return {0: self.ctrl, 3: self.model, 4: self.cycles}.get(addr // 4, 0)

    def _run(self):
        dut = _design.SATSlave()

        async def bench(ctx):
            async def wb(adr, dat=None):
                ctx.set(dut.wb_cyc, 1)
                ctx.set(dut.wb_stb, 1)
                ctx.set(dut.wb_we, dat is not None)
                ctx.set(dut.wb_adr, adr)
                ctx.set(dut.wb_dat_w, dat or 0)
                await ctx.tick()
                val = ctx.get(dut.wb_dat_r)
                ctx.set(dut.wb_stb, 0)
                ctx.set(dut.wb_we, 0)
                await ctx.tick()
                return val

            for word, v in self.log:  # the register file as the client left it
                await wb(word, v)
            await wb(0, 1)  # start
            for _ in range(2**_design.MAX_VARS + 64):
                ctrl = await wb(0)
                if ctrl & 1:
                    break
            else:
                raise AssertionError("solver never asserted done")
            self.ctrl, self.model, self.cycles = ctrl, await wb(3), await wb(4)

        sim = Simulator(dut)
        sim.add_clock(1 / 50e6)
        sim.add_testbench(bench)
        sim.run()


@pytest.fixture
def sim_app(monkeypatch):
    fake = SimApp()
    monkeypatch.setattr(client_sdk, "app", fake)
    return fake


def test_main_output(sim_app, capsys):
    """The output the README shows for `mrg run`."""
    client_sdk.main()
    assert capsys.readouterr().out.splitlines() == [
        "solving ...",
        "SAT  (3 cycles)  model={'x1': False, 'x2': True, 'x3': False}",
        "solving (x1) ∧ (¬x1) ...",
        "UNSAT  (2 cycles)",
    ]


def test_smaller_formula_after_larger(sim_app):
    """Slots a previous formula used must not leak into the next solve.

    After (x1 ∨ x2) ∧ (¬x1 ∨ x3), clause 0 slot 1 still holds x2 and clause 1
    slot 1 holds x3 unless the client clears them; with n_vars=3 those stale
    literals would make (x1) ∧ (¬x1) look satisfiable (x2 = x3 = true).
    """
    sat, _, _ = client_sdk.solve(
        3, [[(0, False), (1, False)], [(0, True), (2, False)]]
    )
    assert sat
    sat, _, cycles = client_sdk.solve(3, [[(0, False)], [(0, True)]])
    assert not sat
    assert cycles == 2**3  # every assignment tried


def test_fewer_clauses_then_more(sim_app):
    """A later formula with more clauses gets only its own literals."""
    sat, model, _ = client_sdk.solve(2, [[(0, False), (1, False)]])
    assert sat
    clauses = [[(0, True)], [(1, False)], [(2, True), (3, False)]]
    sat, model, _ = client_sdk.solve(4, clauses)
    assert sat
    assert not model & 1 and model & 2  # x1 false, x2 true
    assert not (model >> 2) & 1 or (model >> 3) & 1
