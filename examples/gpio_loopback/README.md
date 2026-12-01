# gpio_loopback

Registers in front of the board's eight user GPIO pins (the PMOD header J31):
drive any pin, release it, and read the level on every pad. With nothing
attached it proves the pads work on their own, because a pin's input buffer
stays live while its output drives: what you write to `OUT` with `OE` set is
what `IN` reads back. Released pins read their pull resistors.

The GPIO contract (the `gpio_i` / `gpio_o` / `gpio_oe` ports, the pin map,
pull resistors) is documented in the hardware reference, under "User GPIO".

## Contents

- `design.py` — `GpioRegisters`: the registers, a pin 0 toggler and an edge
  counter, with pins 0-3 pulled down and 4-7 pulled up
- `client_sdk.py` — reads the pulls, drives four patterns, measures the toggle
- `tests/` — simulation tests against a model of the pads (no hardware)

## Run

```sh
# Simulation (no hardware)
pytest examples/gpio_loopback

# On a board
mrg run examples/gpio_loopback/client_sdk.py
```

## Register map

| Word | Byte | Name | Access | Meaning |
| --- | --- | --- | --- | --- |
| 0 | 0x00 | OUT | RW | `gpio_o`: level driven while the OE bit is set |
| 1 | 0x04 | OE | RW | `gpio_oe`: 1 = drive the pin |
| 2 | 0x08 | IN | RO | `gpio_i`: level on each pad |
| 3 | 0x0C | ID | RO | `0x6770696F` ("gpio") |
| 4 | 0x10 | TOGGLE | RW | bit 0 toggles pin 0 every 2**DIV cycles; bits 12:8 = DIV |
| 5 | 0x14 | EDGES | RO | level changes seen on pin 0 since TOGGLE was written |
| 6 | 0x18 | CYCLES | RO | cycles from the TOGGLE write to the last EDGES read |

## Before you attach something

Released pins pull down (0-3) or up (4-7) weakly. Check what a peripheral
drives before you set its OE bits, so two drivers never fight over a pin.
