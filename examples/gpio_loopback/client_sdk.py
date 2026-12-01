"""gpio_loopback: drive the user GPIO pins and read them back.

Run with:
    mrg run examples/gpio_loopback/client_sdk.py

With nothing attached to the J31 pads, each pin reads its pull level while
released (pins 0-3 pull down, 4-7 pull up: 0xF0) and whatever it drives while
its OE bit is set, because a pin's input stays live while it drives. If a
peripheral is wired to the pins, check what it drives before enabling OE.
"""

import time

import manhattan_reasoning_gym as mrg


class Regs(mrg.cloud.RegisterMap):
    OUT = 0x00
    OE = 0x04
    IN = 0x08
    ID = 0x0C
    TOGGLE = 0x10
    EDGES = 0x14
    CYCLES = 0x18


app = mrg.cloud.App(
    "gpio_loopback",
    design="examples/gpio_loopback/design.py",
    registers=Regs,
)


@app.local_entrypoint()
def main():
    with app:
        assert app.read(Regs.ID) == 0x6770696F, "gpio_loopback is not on the board"

        released = app.read(Regs.IN)
        print(f"released pins read {released:#04x} (pulls: expect 0xf0)")
        if released != 0xF0:
            print("something external drives the pins; not enabling the drivers")
            return

        app.write(Regs.OE, 0xFF)
        for pattern in (0x00, 0xFF, 0xA5, 0x5A):
            app.write(Regs.OUT, pattern)
            got = app.read(Regs.IN)
            print(f"  drive {pattern:#04x} -> read {got:#04x}",
                  "OK" if got == pattern else "MISMATCH")

        # Toggle pin 0 every 2**10 cycles and count the edges on its input.
        app.write(Regs.OE, 0x01)
        app.write(Regs.TOGGLE, 1 | (10 << 8))
        time.sleep(0.5)
        edges, cycles = app.read(Regs.EDGES), app.read(Regs.CYCLES)
        print(f"toggle: {edges} edges in {cycles} cycles "
              f"({edges / cycles * 2**10:.3f} x the expected rate)")

        app.write(Regs.TOGGLE, 0)
        app.write(Regs.OE, 0x00)
