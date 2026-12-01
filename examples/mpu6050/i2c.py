"""I2C transactions as step lists for the I2cSequencer design.

A step is a bit mask of lines to pull low; a released line is high through
the device's pull-up. Every bit takes four steps (SCL low, SCL high, SCL
high, SCL low) and is read back at the third, while SCL is high.
"""

from dataclasses import dataclass, field


@dataclass
class Transaction:
    scl: int
    sda: int
    steps: list[int] = field(default_factory=list)
    marks: list[tuple[str, int]] = field(default_factory=list)  # (kind, step)

    def _step(self, scl_low, sda_low):
        self.steps.append(
            (1 << self.scl if scl_low else 0) | (1 << self.sda if sda_low else 0)
        )

    def recover(self):
        """Nine SCL clocks with SDA released, then STOP.

        Frees a device left mid-byte (holding SDA low) by a transfer that
        was cut short, e.g. by the FPGA being reflashed under it.
        """
        for _ in range(9):
            self._step(1, 0)
            self._step(0, 0)
        self._step(1, 1)
        self.stop()
        return self

    def start(self):
        self._step(0, 0)
        self._step(0, 1)
        self._step(1, 1)

    def repeated_start(self):
        self._step(1, 0)
        self._step(0, 0)
        self._step(0, 1)
        self._step(1, 1)

    def stop(self):
        self._step(1, 1)
        self._step(0, 1)
        self._step(0, 0)

    def bit(self, value, kind=None):
        low = not value
        self._step(1, low)
        self._step(0, low)
        self._step(0, low)
        if kind:
            self.marks.append((kind, len(self.steps) - 1))
        self._step(1, low)

    def write_byte(self, byte):
        for i in range(7, -1, -1):
            self.bit(byte >> i & 1)
        self.bit(1, "ack")  # released: the device ACKs by pulling SDA low

    def read_byte(self, last):
        for _ in range(8):
            self.bit(1, "data")
        self.bit(1 if last else 0)  # our ACK, or NACK after the last byte

    def decode(self, samples):
        """(acks, data bytes) from the pins sampled during playback."""
        acks, data, bits = [], [], []
        for kind, i in self.marks:
            level = samples[i] >> self.sda & 1
            if kind == "ack":
                acks.append(level == 0)
            else:
                bits.append(level)
                if len(bits) == 8:
                    data.append(int("".join(map(str, bits)), 2))
                    bits = []
        return acks, data


def read_regs(scl, sda, addr, reg, n):
    t = Transaction(scl, sda)
    t.start()
    t.write_byte(addr << 1)
    t.write_byte(reg)
    t.repeated_start()
    t.write_byte(addr << 1 | 1)
    for k in range(n):
        t.read_byte(last=k == n - 1)
    t.stop()
    return t


def write_reg(scl, sda, addr, reg, value):
    t = Transaction(scl, sda)
    t.start()
    t.write_byte(addr << 1)
    t.write_byte(reg)
    t.write_byte(value)
    t.stop()
    return t


def recover(scl, sda):
    return Transaction(scl, sda).recover()
