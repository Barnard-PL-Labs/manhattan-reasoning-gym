"""GPIO registers: drive and read the board's user GPIO pins over Wishbone.

A design reaches the free header pins by adding up to three ports next to the
Wishbone contract (all the same width, at most 8; bit n is user GPIO pin n,
see the pin map in the docs' hardware reference):

    gpio_i   input   pad level, already synchronised into the design's clock
    gpio_o   output  level to drive
    gpio_oe  output  1 = drive gpio_o onto the pad, 0 = let it float

A pin's input side stays live while it drives, so reading gpio_i back after
setting gpio_oe shows the level actually on the pad. The pull resistor of each
pin is chosen at build time with the ``mrg_gpio_pull`` attribute: one of UP,
DOWN, NONE for all pins, or one value per pin (bit 0 first). Without it every
pin pulls down. Here pins 0-3 pull down and 4-7 pull up, so one build shows
both.

Register map (32-bit words; byte offset = word * 4):

  0  OUT     RW  gpio_o
  1  OE      RW  gpio_oe
  2  IN      RO  gpio_i
  3  ID      RO  0x6770696F ("gpio")
  4  TOGGLE  RW  bit 0: toggle pin 0's output every 2**DIV cycles;
                 bits 12:8 = DIV. Writing clears EDGES.
  5  EDGES   RO  level changes seen on gpio_i[0] since TOGGLE was written
  6  CYCLES  RO  clock cycles from the TOGGLE write to the last EDGES read
                 (a snapshot, so EDGES / CYCLES is the measured toggle rate
                 however slow the bus is; expect 1 / 2**DIV)

Requires Amaranth >= 0.5.
"""

from amaranth.hdl import Elaboratable, Module, Signal

WIDTH = 8
PULL = "DOWN DOWN DOWN DOWN UP UP UP UP"
GPIO_ID = 0x6770696F

OUT, OE, IN, ID, TOGGLE, EDGES, CYCLES = range(7)


class GpioRegisters(Elaboratable):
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

        out = Signal(WIDTH)
        oe = Signal(WIDTH)
        toggle_en = Signal()
        div = Signal(5)
        count = Signal(32)
        level = Signal()
        prev = Signal()
        edges = Signal(32)
        cycles = Signal(32)
        cycles_at_read = Signal(32)

        # Pin 0 toggler: flips `level` every 2**div cycles while enabled.
        m.d.sync += [count.eq(count + 1), cycles.eq(cycles + 1)]
        with m.If(toggle_en & (count == (1 << div) - 1)):
            m.d.sync += [level.eq(~level), count.eq(0)]

        m.d.comb += [
            self.gpio_o.eq(out),
            self.gpio_oe.eq(oe),
        ]
        with m.If(toggle_en):
            m.d.comb += self.gpio_o[0].eq(level)

        # Count level changes on pin 0's input.
        m.d.sync += prev.eq(self.gpio_i[0])
        with m.If(self.gpio_i[0] != prev):
            m.d.sync += edges.eq(edges + 1)

        # Wishbone: registered single-cycle ack.
        req = self.wb_cyc & self.wb_stb & ~self.wb_ack
        m.d.sync += self.wb_ack.eq(req)
        with m.If(req & self.wb_we):
            with m.Switch(self.wb_adr):
                with m.Case(OUT):
                    m.d.sync += out.eq(self.wb_dat_w)
                with m.Case(OE):
                    m.d.sync += oe.eq(self.wb_dat_w)
                with m.Case(TOGGLE):
                    m.d.sync += [
                        toggle_en.eq(self.wb_dat_w[0]),
                        div.eq(self.wb_dat_w[8:13]),
                        count.eq(0),
                        level.eq(0),
                        edges.eq(0),
                        cycles.eq(0),
                    ]
        with m.If(req & ~self.wb_we):
            with m.Switch(self.wb_adr):
                with m.Case(OUT):
                    m.d.sync += self.wb_dat_r.eq(out)
                with m.Case(OE):
                    m.d.sync += self.wb_dat_r.eq(oe)
                with m.Case(IN):
                    m.d.sync += self.wb_dat_r.eq(self.gpio_i)
                with m.Case(ID):
                    m.d.sync += self.wb_dat_r.eq(GPIO_ID)
                with m.Case(TOGGLE):
                    m.d.sync += self.wb_dat_r.eq(toggle_en | (div << 8))
                with m.Case(EDGES):
                    m.d.sync += [
                        self.wb_dat_r.eq(edges),
                        cycles_at_read.eq(cycles),
                    ]
                with m.Case(CYCLES):
                    m.d.sync += self.wb_dat_r.eq(cycles_at_read)
                with m.Default():
                    m.d.sync += self.wb_dat_r.eq(0)

        return m
