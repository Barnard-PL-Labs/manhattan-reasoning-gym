"""Local synth / PnR — fast, no-cloud, no-board build feedback.

Auto-selects a backend so the *same call* works everywhere:

  * inside the sandbox image (the FPGA toolchain is present) -> run in-process.
  * on a user's machine (toolchain absent)                   -> transparently
    run the pinned Docker image and parse its JSON report.

So a plain ``pip install`` user needs only Docker — they never install
yosys/nextpnr/LiteX. Either way a ``BuildReport`` comes back.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import _docker, _progress
from ._report import BuildReport

#: Pinned by digest per SDK release (``_docker.SANDBOX_IMAGE``);
#: ``$MRG_SANDBOX_IMAGE`` overrides it.
DEFAULT_SANDBOX_IMAGE = _docker.SANDBOX_IMAGE


class SandboxUnavailableError(RuntimeError):
    """No way to run a local build: neither the toolchain nor Docker is available."""


def _image() -> str:
    return os.environ.get("MRG_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE)


def _have_local_toolchain() -> bool:
    """True inside the sandbox image (mrg_build importable); False on a plain host."""
    try:
        import mrg_build  # noqa: F401
    except ImportError:
        return False
    return True


def synth(
    design: str | Path,
    *,
    top: str | None = None,
    work: str | Path | None = None,
    platform: str | None = None,
) -> BuildReport:
    """Synthesis report for a design.py or design.v: resource util, fast, no timing.

    ``top`` is a plain-Verilog-only disambiguator (ignored for Amaranth
    designs) — only needed when the file has more than one module exposing
    the required Wishbone contract; the top module is otherwise auto-detected.

    ``platform`` is the Docker platform to build on (see
    ``_docker.build_platform``: default ``$MRG_BUILD_PLATFORM``, else native).
    """
    return _build("synth", design, top=top, work=work, platform=platform)


def pnr(
    design: str | Path,
    *,
    top: str | None = None,
    target_mhz: float | None = None,
    sys_clk_mhz: float | None = None,
    timing_target_mhz: float | None = None,
    seed: int = 1,
    work: str | Path | None = None,
    platform: str | None = None,
) -> BuildReport:
    """Full-SoC place-and-route report: Fmax, timing-met, SoC-wide util.

    ``top`` is the same optional Verilog disambiguator as ``synth``.
    ``sys_clk_mhz`` re-clocks the SoC (PLL output); ``timing_target_mhz`` is the
    constraint PnR optimizes against and ``timing_met`` is graded on, defaulting
    to the sys clock. ``target_mhz`` is a legacy alias that sets both — passing it
    alongside either new knob is rejected by the toolchain. ``platform`` is
    as for ``synth``; the report's ``platform`` says which one ran.
    """
    return _build(
        "pnr", design, top=top, target_mhz=target_mhz, sys_clk_mhz=sys_clk_mhz,
        timing_target_mhz=timing_target_mhz, seed=seed, work=work,
        platform=platform,
    )


def _build(
    mode, design, *, top=None, target_mhz=None, sys_clk_mhz=None,
    timing_target_mhz=None, seed=1, work=None, platform=None,
) -> BuildReport:
    if _have_local_toolchain():
        return _build_in_process(
            mode, design, top, target_mhz, sys_clk_mhz, timing_target_mhz, seed, work
        )
    return _build_in_docker(
        mode, design, top, target_mhz, sys_clk_mhz, timing_target_mhz,
        platform=platform,
    )


def _build_in_process(
    mode, design, top, target_mhz, sys_clk_mhz, timing_target_mhz, seed, work
) -> BuildReport:
    import mrg_build

    rep = mrg_build.build(
        mode=mode, design=design, top=top, target_mhz=target_mhz,
        sys_clk_mhz=sys_clk_mhz, timing_target_mhz=timing_target_mhz,
        seed=seed, work=work,
    )
    report = BuildReport.from_dict(rep.to_dict())
    # Running in the image itself: it is whatever this machine is.
    if report.platform is None:
        report.platform = _docker.machine_platform()
    return report


def _build_in_docker(
    mode, design, top=None, target_mhz=None, sys_clk_mhz=None,
    timing_target_mhz=None, *, platform=None,
) -> BuildReport:
    if shutil.which("docker") is None:
        raise SandboxUnavailableError(
            "local synth/pnr needs the FPGA toolchain. Install Docker so mrg can "
            "run the pinned sandbox image, or run inside the mrg-sandbox image."
        )
    design = Path(design).resolve()
    if not design.exists():
        raise FileNotFoundError(f"design not found: {design}")

    platform, line = _docker.resolve_build_platform(_image(), platform)
    _prepare_image(_image(), platform, line)
    cmd = [
        "docker", "run", "--rm", "--platform", platform,
        "--network=none",
        "-v", f"{design.parent}:/work:ro",
        _image(), "mrg", mode, f"/work/{design.name}",
    ]
    if top:
        cmd += ["--top", top]
    if target_mhz:
        cmd += ["--target-mhz", str(target_mhz)]
    # Only forward the new flags when explicitly set — a published image may
    # predate them, and the toolchain rejects mixing them with --target-mhz.
    if sys_clk_mhz:
        cmd += ["--sys-clk-mhz", str(sys_clk_mhz)]
    if timing_target_mhz:
        cmd += ["--timing-target-mhz", str(timing_target_mhz)]

    proc = subprocess.run(cmd, capture_output=True, text=True)
    out = proc.stdout.strip()
    if not out:
        raise SandboxUnavailableError(
            f"sandbox image {_image()!r} could not run for {platform} "
            f"(rc={proc.returncode}). Is it built/pulled, and does it have a "
            f"{platform} variant? (--platform / $MRG_BUILD_PLATFORM pick "
            f"another, e.g. {_docker.CLOUD_PLATFORM}) "
            f"{proc.stderr.strip()[-300:]}"
        )
    # `mrg synth/pnr` prints the JSON report even on a failed build (ok=False),
    # so parse stdout regardless of return code.
    report = BuildReport.from_dict(json.loads(out))
    report.platform = platform
    return report


def _prepare_image(image: str, platform: str, line: str | None = None) -> None:
    """Pull ``image`` if it isn't here yet; show ``line`` (from
    ``_docker.resolve_build_platform``: a platform fallback or emulation note).

    Both go to stderr: stdout carries the JSON report. Without this,
    ``docker run`` pulls a missing image itself, silently, for minutes. An
    image that is already here for ``platform`` is used as is: no pull,
    nothing printed.
    """
    if not _docker.image_present(image, platform):
        # Best effort: if the pull fails, ``docker run`` below reports why.
        _docker.pull_image(image, platform=platform, stream=sys.stderr)
    if line:
        _progress.note(line, stream=sys.stderr)
