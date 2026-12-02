"""Open-drain I2C sequencer on header J39: talk to an MPU-6050 (GY-521).

The design reaches J39 through the user GPIO ports. Bit n of gpio_* is user
GPIO pin n (the docs' hardware reference has the pin map). The GY-521 in the
lab sits on J39 pin 17 (bit 13, ball E13) for SCL and J39 pin 16 (bit 12,
ball D13) for SDA. Both are bank 1, 2.5 V I/O; the module's own pull-ups hold
the lines high.

I2C lines are open-drain: a device only ever pulls them low or lets go. This
design enforces that in hardware. gpio_o is the constant 0, and only the SCL
and SDA bits of gpio_oe can ever be set, so it can't drive any pin high or
touch any other pin. Their pull resistors are off (NONE), since the module
has its own; the other pins keep the default pull-down and are never driven.

The host builds each I2C transaction as a list of steps (see i2c.py). Each
step is a pattern of lines to pull low. The design plays the steps at a fixed
rate and records the level of the pins at the end of each step, which is
where the host reads ACKs and data bits.

Register map (32-bit words; byte offset = word * 4):

  0..255  W: step k (bit n = pull GPIO pin n low)   R: pins sampled at step k
  256     W: play steps 0..N-1 (N = 1..256)          R: 1 while playing
  257     RW: clock cycles per step (default 125: 2.5 us at 50 MHz, so the
          four steps of an I2C bit give 100 kHz)
  258     R: ID 0x49324353 ("I2CS")

After playback the lines stay as the last step left them; every transaction
from i2c.py ends with both lines released.

Requires Amaranth >= 0.5.
"""

from amaranth.hdl import Elaboratable, Module, Signal
from amaranth.lib.memory import Memory

SCL_BIT = 13  # J39 pin 17, ball E13
SDA_BIT = 12  # J39 pin 16, ball D13
WIDTH = 14  # GPIO bits 0..13; only SCL_BIT and SDA_BIT are ever pulled low
LINES = (1 << SCL_BIT) | (1 << SDA_BIT)
PULL = " ".join("NONE" if LINES >> n & 1 else "DOWN" for n in range(WIDTH))
DEPTH = 256
I2CS_ID = 0x49324353
PLAY, DIV, ID = 256, 257, 258


class I2cSequencer(Elaboratable):
    def __init__(self):
        self.wb_cyc = Signal()
        self.wb_stb = Signal()
        self.wb_we = Signal()
        self.wb_adr = Signal(9)
        self.wb_dat_w = Signal(32)
        self.wb_sel = Signal(4)
        self.wb_dat_r = Signal(32)
        self.wb_ack = Signal()

        self.gpio_i = Signal(WIDTH, attrs={"mrg_gpio_pull": PULL})
        self.gpio_o = Signal(WIDTH)
        self.gpio_oe = Signal(WIDTH)

    def elaborate(self, platform):
        m = Module()
        m.submodules.steps = steps = Memory(shape=WIDTH, depth=DEPTH, init=[])
        m.submodules.samples = samples = Memory(shape=WIDTH, depth=DEPTH, init=[])
        step_w = steps.write_port()
        step_r = steps.read_port(transparent_for=[])
        sample_w = samples.write_port()
        sample_r = samples.read_port(transparent_for=[])

        pull_low = Signal(WIDTH)
        # Open drain, enforced: never drive a 1, only ever the two I2C lines.
        m.d.comb += [self.gpio_o.eq(0), self.gpio_oe.eq(pull_low & LINES)]

        count = Signal(9)
        index = Signal(9)
        div = Signal(16, init=125)
        tick = Signal(16)
        busy = Signal()

        # Playback: load step[index] early in each step, sample the pins at
        # its last cycle (two-flop synchroniser latency is well inside that).
        m.d.comb += [
            step_r.addr.eq(index),
            sample_w.addr.eq(index),
            sample_w.data.eq(self.gpio_i),
        ]
        with m.If(busy):
            m.d.sync += tick.eq(tick + 1)
            with m.If(tick == 1):
                m.d.sync += pull_low.eq(step_r.data)
            with m.If(tick == div - 1):
                m.d.comb += sample_w.en.eq(1)
                m.d.sync += [tick.eq(0), index.eq(index + 1)]
                with m.If(index + 1 == count):
                    m.d.sync += busy.eq(0)

        # Wishbone: registered single-cycle ack.
        req = self.wb_cyc & self.wb_stb & ~self.wb_ack
        m.d.sync += self.wb_ack.eq(req)
        reg = self.wb_adr[8]
        m.d.comb += [
            step_w.addr.eq(self.wb_adr[:8]),
            step_w.data.eq(self.wb_dat_w),
            step_w.en.eq(req & self.wb_we & ~reg & ~busy),
            sample_r.addr.eq(self.wb_adr[:8]),
        ]
        with m.If(req & self.wb_we & reg & ~busy):
            with m.Switch(self.wb_adr):
                with m.Case(PLAY):
                    m.d.sync += [
                        count.eq(self.wb_dat_w),
                        index.eq(0),
                        tick.eq(0),
                        busy.eq(self.wb_dat_w[:9] != 0),
                    ]
                with m.Case(DIV):
                    m.d.sync += div.eq(self.wb_dat_w)

        read_reg = Signal()
        reg_value = Signal(32)
        m.d.sync += read_reg.eq(reg)
        with m.If(req & ~self.wb_we & reg):
            with m.Switch(self.wb_adr):
                with m.Case(PLAY):
                    m.d.sync += reg_value.eq(busy)
                with m.Case(DIV):
                    m.d.sync += reg_value.eq(div)
                with m.Case(ID):
                    m.d.sync += reg_value.eq(I2CS_ID)
                with m.Default():
                    m.d.sync += reg_value.eq(0)
        with m.If(self.wb_ack):
            with m.If(read_reg):
                m.d.comb += self.wb_dat_r.eq(reg_value)
            with m.Else():
                m.d.comb += self.wb_dat_r.eq(sample_r.data)

        return m
