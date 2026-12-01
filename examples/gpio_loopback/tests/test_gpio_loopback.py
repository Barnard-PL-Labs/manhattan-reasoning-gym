"""Simulation tests for the gpio_loopback registers.

A small board model stands in for the pads: each pin reads what the design
drives while its OE bit is set, and its pull level otherwise; the level then
passes two flip-flops, as the SoC's synchroniser does.
"""

import importlib.util
from pathlib import Path

from amaranth.hdl import Elaboratable, Module, Signal
from amaranth.sim import Simulator

_spec = importlib.util.spec_from_file_location(
    "gpio_loopback_design", Path(__file__).resolve().parents[1] / "design.py"
)
_design = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_design)

WIDTH = _design.WIDTH
OUT, OE, IN, ID = _design.OUT, _design.OE, _design.IN, _design.ID
TOGGLE, EDGES, CYCLES = _design.TOGGLE, _design.EDGES, _design.CYCLES
# Pins whose pull is UP read 1 while released.
PULLUP_MASK = sum(
    1 << n for n, mode in enumerate(_design.PULL.split()) if mode == "UP"
)


class Board(Elaboratable):
    """The design plus pads: open pins sit at their pull level."""

    def __init__(self):
        self.dut = _design.GpioRegisters()

    def elaborate(self, platform):
        m = Module()
        m.submodules.dut = dut = self.dut
        pad = Signal(WIDTH)
        sync1 = Signal(WIDTH)
        m.d.comb += pad.eq((dut.gpio_o & dut.gpio_oe) | (PULLUP_MASK & ~dut.gpio_oe))
        m.d.sync += [sync1.eq(pad), dut.gpio_i.eq(sync1)]
        return m


def run(body):
    board = Board()
    dut = board.dut

    async def bench(ctx):
        async def access(adr, dat=None):
            ctx.set(dut.wb_cyc, 1)
            ctx.set(dut.wb_stb, 1)
            ctx.set(dut.wb_we, dat is not None)
            ctx.set(dut.wb_adr, adr)
            ctx.set(dut.wb_dat_w, dat or 0)
            for _ in range(8):
                await ctx.tick()
                if ctx.get(dut.wb_ack):
                    break
            else:
                raise AssertionError(f"no ack at adr={adr}")
            val = ctx.get(dut.wb_dat_r)
            ctx.set(dut.wb_stb, 0)
            ctx.set(dut.wb_cyc, 0)
            await ctx.tick().repeat(3)  # let the synchroniser settle
            return val

        await ctx.tick().repeat(3)  # synchroniser fills from power-on zeros
        await body(access, ctx)

    sim = Simulator(board)
    sim.add_clock(1 / 50e6)
    sim.add_testbench(bench)
    sim.run()


def test_id():
    async def body(access, ctx):
        assert await access(ID) == _design.GPIO_ID

    run(body)


def test_released_pins_read_their_pulls():
    async def body(access, ctx):
        assert await access(IN) == PULLUP_MASK

    run(body)


def test_drive_both_levels_and_read_back():
    async def body(access, ctx):
        await access(OE, 0xFF)
        for pattern in (0x00, 0xFF, 0xA5, 0x5A):
            await access(OUT, pattern)
            assert await access(IN) == pattern
        await access(OE, 0x00)
        assert await access(IN) == PULLUP_MASK

    run(body)


def test_partial_oe_mixes_driven_and_pulled_pins():
    async def body(access, ctx):
        await access(OUT, 0x0F)
        await access(OE, 0x81)  # drive pins 0 (1) and 7 (0)
        assert await access(IN) == (PULLUP_MASK & ~0x81) | 0x01

    run(body)


def test_toggle_counts_edges():
    async def body(access, ctx):
        await access(OE, 0x01)
        await access(TOGGLE, 1 | (2 << 8))  # flip every 4 cycles
        await ctx.tick().repeat(80)
        edges = await access(EDGES)
        cycles = await access(CYCLES)
        assert 15 <= edges <= 30, edges
        assert abs(edges - cycles / 4) <= 1, (edges, cycles)
        # Stopping clears the count; pin 0 may fall back to OUT once more.
        await access(TOGGLE, 0)
        settled = await access(EDGES)
        assert settled <= 1
        await ctx.tick().repeat(40)
        assert await access(EDGES) == settled

    run(body)
