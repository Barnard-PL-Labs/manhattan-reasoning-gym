# MPU-6050 over I2C

Read an MPU-6050 accelerometer/gyro (a GY-521 breakout) over I2C, from a
design that reaches the board's header J39 through the
[user GPIO](https://docs.manhattanreasoning.com/reference/hardware/#user-gpio)
ports. The app asks for a board with the sensor wired to it
(`peripherals=["mpu6050"]`, see
[Board peripherals](https://docs.manhattanreasoning.com/guides/peripherals/)).

The design is a small open-drain I2C sequencer. The host composes each I2C
transaction (`i2c.py`) as a list of steps, the design plays them at 100 kHz
and records the bus at each step, and the host decodes ACKs and data from
that record. Bit-level I2C stays in Python, where it's easy to read and
change. The FPGA only does the timing.

Source: [`examples/mpu6050/`](https://github.com/ManhattanReasoning/manhattan-reasoning-sdk/tree/main/examples/mpu6050)
in the `manhattan-reasoning-sdk` repo.

## Run it

From the root of the SDK repo, after `mrg login`:

```bash
# Optional: check the design in simulation first (no board needed)
pytest examples/mpu6050
# Run on real hardware: the board with the MPU-6050 on J39
mrg run examples/mpu6050/client_sdk.py
```

`mrg run` builds the bitstream on your machine in Docker (without Docker it
stops and says how to fix that; `--cloud` builds in the cloud instead),
then programs a board that has the sensor. `client_sdk.py` reads WHO_AM_I,
wakes the sensor, takes five accel/gyro/temperature samples, and puts it
back to sleep. On a board without the module wired, the address isn't
ACKed and the client says so.

The client sends a bus recovery (nine SCL clocks, then STOP) before its
first transaction. Right after the FPGA is flashed, the sensor can be stuck
mid-byte from whatever last talked to it, and the first transaction fails
without it.

## Wiring

| GY-521 | J39 pin | FPGA ball | GPIO bit |
| --- | --- | --- | --- |
| SCL | 17 | E13 | 13 |
| SDA | 16 | D13 | 12 |
| VCC | 3.3 V pin (25, 27, 35, 37 or 39) | | |
| GND | any GND pin | | |

Address 0x68 (AD0 low, the module's default). This is how the GY-521 in
the lab is wired. J39 pins 16 and 17 are 2.5 V FPGA I/O; the module pulls
SCL and SDA up to 3.3 V itself, which they tolerate as inputs, and the
design only ever pulls them low.

## Safety by construction

`gpio_o` is the constant 0 and only the SCL and SDA bits of `gpio_oe` can
ever be set, so the design can't drive a pin high and can't touch any other
J39 pin, whatever the host sends.

## Register map

| Word | Byte | Access | Meaning |
| --- | --- | --- | --- |
| 0-255 | 0x000-0x3FC | W / R | step k (bit n = pull GPIO pin n low) / pins sampled at step k |
| 256 | 0x400 | W / R | play steps 0..N-1 / 1 while playing |
| 257 | 0x404 | RW | clock cycles per step (default 125 = 2.5 us) |
| 258 | 0x408 | R | ID `0x49324353` ("I2CS") |

## Contents

- `design.py`: `I2cSequencer`, step memory, playback, sampling
- `i2c.py`: I2C transactions as step lists: start, stop, bytes, ACKs, and
  bus recovery (nine SCL clocks, then STOP)
- `client_sdk.py`: WHO_AM_I, wake, five accel/gyro/temperature samples,
  sleep
- `tests/`: the sequencer in simulation, and the transactions against a
  software MPU-6050 (no hardware)
