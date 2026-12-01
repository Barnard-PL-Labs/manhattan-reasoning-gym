"""The BuildReport the SDK hands back from ``mrg.build.synth`` / ``pnr``.

The JSON emitted by the toolchain (``mrg_build``) is the contract; this is the
SDK-owned typed view of it, so the return type is the same whether the build ran
in-process (in the sandbox image) or via the Docker backend on a user's machine —
and the SDK never has to import the image-only ``mrg_build``.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field

#: The FPGA every board carries and every SoC build targets: a Lattice ECP5-5G
#: LFE5UM5G-85F, speed grade 8, CABGA381 package (the LFE5UM5G-85F-EVN board).
#: The sandbox image's SoC platform (``cloud_fpga_firmware.platform``) names
#: this part, and LiteX passes nextpnr ``--um5g-85k --package CABGA381
#: --speed 8`` from it. To reproduce timing outside the SDK, use the same
#: flags: nextpnr-ecp5's default speed grade is 6, which reports a much lower
#: Fmax for the same design.
FPGA_PART = "LFE5UM5G-85F-8BG381"
FPGA_DEVICE = "LFE5UM5G-85F"
FPGA_SPEED_GRADE = 8
FPGA_PACKAGE = "CABGA381"
#: One-line description for reports.
FPGA_PART_DESCRIPTION = (
    f"Lattice ECP5-5G {FPGA_DEVICE}, speed grade {FPGA_SPEED_GRADE}, "
    f"{FPGA_PACKAGE} ({FPGA_PART})"
)


@dataclass
class ResourceUse:
    used: int = 0
    available: int = 0

    @property
    def pct(self) -> float:
        return round(100.0 * self.used / self.available, 2) if self.available else 0.0


@dataclass
class Utilization:
    logic: ResourceUse
    ff: ResourceUse
    bram: ResourceUse
    dsp: ResourceUse


@dataclass
class BuildReport:
    mode: str  # "synth" | "pnr"
    ok: bool
    scope: str = "core"  # "core" | "soc"
    fits: bool | None = None
    fmax_mhz: float | None = None
    sys_clk_mhz: float | None = None
    target_mhz: float | None = None
    timing_met: bool | None = None
    clock: str | None = None
    util: Utilization | None = None
    synth_cells: dict[str, int] | None = None
    warnings: list[str] = field(default_factory=list)
    design_hash: str | None = None
    toolchain: str | None = None
    log_tail: str | None = None
    #: The FPGA part timing was computed for. Full-SoC (``scope="soc"``)
    #: reports always target ``FPGA_PART``; None for a core-only report.
    part: str | None = None
    #: Docker platform the toolchain ran on (``linux/arm64``, ``linux/amd64``).
    #: The cloud builds on linux/amd64; another platform's binaries can give a
    #: different Fmax. Set by the SDK.
    platform: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> BuildReport:
        u = d.get("util") or {}
        util = None
        if u:
            classes = ("logic", "ff", "bram", "dsp")
            util = Utilization(**{k: ResourceUse(**u.get(k, {})) for k in classes})
        scope = d.get("scope", "core")
        part = d.get("part") or (FPGA_PART if scope == "soc" else None)
        return cls(
            mode=d["mode"], ok=d["ok"], scope=scope, part=part,
            platform=d.get("platform"),
            fits=d.get("fits"), fmax_mhz=d.get("fmax_mhz"),
            sys_clk_mhz=d.get("sys_clk_mhz"),
            target_mhz=d.get("target_mhz"), timing_met=d.get("timing_met"),
            clock=d.get("clock"), util=util, synth_cells=d.get("synth_cells"),
            warnings=d.get("warnings", []), design_hash=d.get("design_hash"),
            toolchain=d.get("toolchain"), log_tail=d.get("log_tail"),
        )

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)
