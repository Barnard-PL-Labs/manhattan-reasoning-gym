"""Local build feedback — fast synth/PnR reports, no cloud and no board.

Auto-selects its backend: runs the FPGA toolchain **in-process** inside the
sandbox image, or transparently runs the **pinned Docker image** on a user's
machine. So ``pip install`` + Docker is all a user needs — they never install
yosys/nextpnr/LiteX. Raises ``SandboxUnavailableError`` if neither the toolchain
nor Docker is available.

Every full-SoC report targets the boards' FPGA, ``FPGA_PART``
(LFE5UM5G-85F-8BG381: ECP5-5G, speed grade 8). Timing from nextpnr's default
speed grade 6 is much lower; pass ``--um5g-85k --package CABGA381 --speed 8``
to reproduce these numbers by hand.
"""

from __future__ import annotations

from ._local_build import SandboxUnavailableError, pnr, synth
from ._report import (
    FPGA_PART,
    FPGA_PART_DESCRIPTION,
    FPGA_SPEED_GRADE,
    BuildReport,
    ResourceUse,
    Utilization,
)

__all__ = [
    "synth",
    "pnr",
    "BuildReport",
    "Utilization",
    "ResourceUse",
    "SandboxUnavailableError",
    "FPGA_PART",
    "FPGA_PART_DESCRIPTION",
    "FPGA_SPEED_GRADE",
]
