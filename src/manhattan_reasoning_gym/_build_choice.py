"""Where ``mrg run`` builds the bitstream: on this machine or in the cloud.

``App(local=...)`` / ``mrg run --local|--cloud`` choose; without a choice,
``$MRG_BUILD`` (``local``, ``cloud`` or ``auto``); without that, auto:

- build locally when Docker answers and the design is one file (what a local
  build supports);
- otherwise build in the cloud, with one line saying why and how to build
  locally (or how to silence the line).

Auto never pulls the build image or prompts: the check is one
``docker info`` call with a timeout, so a caller without Docker (a hosted
service using the SDK, CI) gets a cloud build and one printed line.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass

from . import _docker

#: Values ``$MRG_BUILD`` accepts, and what each means for ``App.local``.
ENV_VALUES = {"local": True, "cloud": False, "auto": None, "": None}

#: How long the "is Docker usable?" check may take. ``docker info`` answers in
#: well under a second when the daemon is up and fails at once when it is
#: down; the timeout only guards a wedged daemon.
PROBE_TIMEOUT_S = 10

#: Below this much Docker memory (``docker info`` MemTotal, the Docker VM's
#: on macOS/Windows) a local build risks being killed for lack of memory, so
#: a warning names the setting to raise. A full local build of the example
#: SoC (``examples/design.py``, 6% of the FPGA) peaked at about 0.55 GB in the
#: container; nextpnr's use grows with the design, and the pipeline lets each
#: stage before place-and-route use up to 8 GB of address space. A Docker VM
#: set to 4 GB reports a little less than that (the kernel keeps some), so the
#: line sits below 4 GB: 4 GB passes, 2-3 GB (older Docker Desktop defaults)
#: warns.
MIN_BUILD_MEMORY_MB = 3584

#: Silences the auto-mode notice and always builds in the cloud.
_SILENCE = "--cloud or MRG_BUILD=cloud skips this check"


@dataclass(frozen=True)
class BuildChoice:
    """Where to build, whether the user asked for it, and lines to print."""

    local: bool
    auto: bool
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DockerProbe:
    """What one ``docker info`` call says: usable or not (and why), memory."""

    usable: bool
    reason: str | None = None
    memory_mb: int | None = None


def requested(local: bool | None) -> bool | None:
    """The explicit choice: the argument, else ``$MRG_BUILD``; None is auto."""
    if local is not None:
        return bool(local)
    raw = os.environ.get("MRG_BUILD", "").strip().lower()
    if raw not in ENV_VALUES:
        raise ValueError(
            f"$MRG_BUILD must be local, cloud or auto, got {raw!r}"
        )
    return ENV_VALUES[raw]


def probe_docker() -> DockerProbe:
    """Whether Docker can run a build here, without pulling anything."""
    if shutil.which("docker") is None:
        return DockerProbe(False, "Docker not found")
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.MemTotal}}"],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return DockerProbe(False, f"Docker didn't answer within {PROBE_TIMEOUT_S} s")
    except OSError as exc:
        return DockerProbe(False, f"Docker can't be run ({exc.strerror or exc})")
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").lower()
        if "permission denied" in err:
            why = "no permission to use Docker"
        else:
            why = "Docker isn't running"
        return DockerProbe(False, why)
    return DockerProbe(True, memory_mb=_docker._mem_total_mb(proc.stdout))


def memory_warning(memory_mb: int | None) -> str | None:
    """A line when Docker has too little memory for a typical build."""
    if memory_mb is None or memory_mb >= MIN_BUILD_MEMORY_MB:
        return None
    return (
        f"Docker has {memory_mb / 1024:.1f} GB of memory; larger designs can "
        "run out and the build be killed. Give Docker 4 GB or more (Docker "
        "Desktop: Settings > Resources > Memory limit)."
    )


def _single_file(design: str, sources, include_dir) -> str | None:
    """None if a local build can take the design; else why not."""
    if sources or include_dir is not None:
        return "the design has several files (sources/include_dir)"
    if sources is not None:  # sources=[]: discovery off, one file by request
        return None
    from ._discovery import discover

    try:
        files = discover(design).files
    except (OSError, ValueError):
        # The cloud submit reports the same problem with its usual message.
        return None
    if len(files) > 1:
        return f"the design uses {len(files) - 1} other file(s)"
    return None


def choose(
    local: bool | None, *, design: str, sources=None, include_dir=None,
    probe=probe_docker,
) -> BuildChoice:
    """Where to build: see the module docstring for the rules."""
    want = requested(local)
    if want is False:
        return BuildChoice(local=False, auto=False)
    if want is True:
        mem = _docker.memory_mb()
        warn = memory_warning(mem)
        return BuildChoice(local=True, auto=False, notes=(warn,) if warn else ())
    why = _single_file(design, sources, include_dir)
    if why:
        return BuildChoice(local=False, auto=True, notes=(
            f"{why}, which local builds don't support yet: building in the "
            f"cloud ({_SILENCE}).",
        ))
    docker = probe()
    if not docker.usable:
        hint = (
            "Install Docker to build locally"
            if docker.reason == "Docker not found"
            else "Start Docker to build locally"
        )
        return BuildChoice(local=False, auto=True, notes=(
            f"{docker.reason}: building in the cloud. {hint} "
            f"({_SILENCE}).",
        ))
    warn = memory_warning(docker.memory_mb)
    return BuildChoice(local=True, auto=True, notes=(warn,) if warn else ())
