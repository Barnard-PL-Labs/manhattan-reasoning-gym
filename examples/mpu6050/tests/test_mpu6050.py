"""Tests for the mpu6050 example, no hardware.

- The I2cSequencer in the Amaranth simulator against a pad model: playback,
  sampling, and the open-drain guarantee (only SCL/SDA, never driven high).
- i2c.py's transactions against a bit-level software MPU-6050.
"""

import importlib.util
from pathlib import Path

from amaranth.hdl import Elaboratable, Module, Signal
from amaranth.sim import Simulator

_here = Path(__file__).resolve().parents[1]


def _load(name):
    path = _here / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mpu6050_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


design = _load("design")
i2c = _load("i2c")
SCL, SDA, ADDR = design.SCL_BIT, design.SDA_BIT, 0x68


# --- Software MPU-6050: watches SCL/SDA edges step by step ------------------


class FakeMpu6050:
    def __init__(self, addr=ADDR):
        self.addr = addr
        self.regs = {0x75: 0x68, 0x6B: 0x40}
        for i in range(14):
            self.regs[0x3B + i] = 0x10 + i
        self.state, self.bits, self.n, self.low = "idle", [], 0, False
        self.ptr = self.out = self.rw = 0
        self.after = None

    def _rx(self, byte):
        if self.state == "addr":
            ok = byte >> 1 == self.addr
            self.rw = byte & 1
            nxt = ("tx" if self.rw else "reg") if ok else None
        elif self.state == "reg":
            self.ptr, ok, nxt = byte, True, "data"
        else:
            self.regs[self.ptr] = byte
            self.ptr, ok, nxt = self.ptr + 1, True, "data"
        return ok, nxt

    def run(self, steps):
        samples, pscl, psda = [], 1, 1
        for st in steps:
            scl = not st >> SCL & 1
            msda = not st >> SDA & 1
            sda = msda and not self.low
            if scl and pscl and psda and not sda and not self.low:
                self.state, self.bits, self.n = "addr", [], 0  # START
            elif scl and pscl and not psda and sda:
                self.state, self.low = "idle", False  # STOP
            if scl and not pscl and self.state != "idle":  # rising edge
                self.n += 1
                if self.state != "tx" and self.n <= 8:
                    self.bits.append(int(sda))
                elif self.state == "tx" and self.n == 9 and sda:
                    self.state = "idle"  # master NACK
            if pscl and not scl and self.state != "idle":  # falling edge
                if self.state != "tx":
                    if self.n == 8:
                        ok, self.after = self._rx(int("".join(map(str, self.bits)), 2))
                        self.low = ok
                    elif self.n == 9:
                        self.low, self.bits, self.n = False, [], 0
                        self.state = self.after or "idle"
                        if self.state == "tx":
                            self._load()
                else:
                    if self.n < 8:
                        self.low = not self.out >> (7 - self.n) & 1
                    elif self.n == 8:
                        self.low = False
                    elif self.n == 9:
                        self.n = 0
                        self._load()
            sda = msda and not self.low
            samples.append((1 << SCL if scl else 0) | (1 << SDA if sda else 0))
            pscl, psda = scl, sda
        return samples

    def _load(self):
        self.out = self.regs.get(self.ptr, 0)
        self.ptr += 1
        self.low = not self.out >> 7 & 1


def _run(dev, t):
    return t.decode(dev.run(t.steps))


def test_who_am_i():
    acks, data = _run(FakeMpu6050(), i2c.read_regs(SCL, SDA, ADDR, 0x75, 1))
    assert acks == [True, True, True] and data == [0x68]


def test_wrong_address_is_not_acked():
    acks, _ = _run(FakeMpu6050(), i2c.read_regs(SCL, SDA, 0x69, 0x75, 1))
    assert acks[0] is False


def test_write_then_burst_read():
    dev = FakeMpu6050()
    acks, _ = _run(dev, i2c.write_reg(SCL, SDA, ADDR, 0x6B, 0x00))
    assert all(acks) and dev.regs[0x6B] == 0
    _, data = _run(dev, i2c.read_regs(SCL, SDA, ADDR, 0x3B, 2))
    assert data == [0x10, 0x11]


def test_transactions_fit_the_sequencer():
    for t in (
        i2c.recover(SCL, SDA),
        i2c.read_regs(SCL, SDA, ADDR, 0x3B, 2),
        i2c.write_reg(SCL, SDA, ADDR, 0x6B, 0),
    ):
        assert len(t.steps) <= design.DEPTH
        assert t.steps[-1] == 0  # every transaction ends with the bus released


def test_recover_releases_a_stuck_device():
    dev = FakeMpu6050()
    t = i2c.read_regs(SCL, SDA, ADDR, 0x3B, 2)
    dev.run(t.steps[: len(t.steps) // 2])  # cut off mid-read: device may hold SDA
    dev.run(i2c.recover(SCL, SDA).steps)
    assert dev.state == "idle" and not dev.low
    acks, data = _run(dev, i2c.read_regs(SCL, SDA, ADDR, 0x75, 1))
    assert all(acks) and data == [0x68]


# --- The sequencer in simulation ---------------------------------------------


class Board(Elaboratable):
    """Sequencer plus pads: every pin pulled up externally, so a released pin
    reads 1 and a pin the design pulls low reads 0."""

    def __init__(self):
        self.dut = design.I2cSequencer()

    def elaborate(self, platform):
        m = Module()
        m.submodules.dut = dut = self.dut
        pads = Signal(design.WIDTH)
        all_ones = (1 << design.WIDTH) - 1
        m.d.comb += pads.eq((all_ones & ~dut.gpio_oe) | (dut.gpio_oe & dut.gpio_o))
        s1 = Signal(design.WIDTH)
        m.d.sync += [s1.eq(pads), dut.gpio_i.eq(s1)]
        return m


def test_sequencer_plays_samples_and_stays_open_drain():
    board = Board()
    dut = board.dut
    all_ones = (1 << design.WIDTH) - 1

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
                raise AssertionError(f"no ack at {adr}")
            val = ctx.get(dut.wb_dat_r)
            ctx.set(dut.wb_cyc, 0)
            ctx.set(dut.wb_stb, 0)
            await ctx.tick()
            return val

        assert await access(design.ID) == design.I2CS_ID
        await access(design.DIV, 8)
        # The 0x1 bit asks for pin 0, which the design must refuse to touch.
        steps = [0, 1 << SCL, (1 << SCL) | (1 << SDA) | 0x1, 1 << SDA, 0]
        for k, s in enumerate(steps):
            await access(k, s)
        await access(design.PLAY, len(steps))
        seen_oe = set()
        while await access(design.PLAY):
            seen_oe.add(ctx.get(dut.gpio_oe))
            assert ctx.get(dut.gpio_o) == 0
        assert seen_oe <= {s & design.LINES for s in steps}
        got = [await access(k) for k in range(len(steps))]
        assert got == [all_ones & ~(s & design.LINES) for s in steps]
        assert ctx.get(dut.gpio_oe) == 0

    sim = Simulator(board)
    sim.add_clock(1 / 50e6)
    sim.add_testbench(bench)
    sim.run()
