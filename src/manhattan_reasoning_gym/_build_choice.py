"""Where ``mrg run`` builds the bitstream: on this machine or in the cloud.

``App(local=...)`` / ``mrg run --local|--cloud`` choose; without a choice,
``$MRG_BUILD`` (``local``, ``cloud`` or ``auto``); without that, auto:

- build locally when Docker answers (single- and multi-file designs alike:
  a multi-file design goes into the same source bundle a cloud build gets);
- otherwise fail with ``LocalBuildUnavailable``, saying why and how to fix
  it: install or start Docker, or ask for the cloud (``--cloud``,
  ``local=False``, ``MRG_BUILD=cloud``). ``App._program_local`` fails the
  same way when the build image can't be pulled or can't build a source
  bundle. The cloud builds only when asked for.

Auto never pulls the build image or prompts before deciding: the check is
one ``docker info`` call with a timeout. A caller without Docker (a hosted
service using the SDK, CI) must ask for the cloud.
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

#: How to build in the cloud instead, for auto-mode errors.
CLOUD_HINT = (
    "Please fix this rather than switching to the cloud: local builds are "
    "preferred, as they are usually much faster and don't wait in the shared "
    "cloud build queue. Only if Docker can't be used on this machine, build "
    "in the cloud with --cloud (App(..., local=False)) or MRG_BUILD=cloud."
)


class LocalBuildUnavailable(RuntimeError):
    """Auto mode (no build location chosen) can't build on this machine.

    The message says why and how to fix it; the cloud is used only when
    asked for (``--cloud``, ``local=False``, ``MRG_BUILD=cloud``).
    """


def unavailable(why: str) -> LocalBuildUnavailable:
    """The auto-mode error for ``why``, with the cloud hint appended."""
    return LocalBuildUnavailable(f"{why.rstrip('. ')}. {CLOUD_HINT}")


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


def choose(local: bool | None, *, probe=probe_docker) -> BuildChoice:
    """Where to build: see the module docstring for the rules."""
    want = requested(local)
    if want is False:
        return BuildChoice(local=False, auto=False)
    if want is True:
        mem = _docker.memory_mb()
        warn = memory_warning(mem)
        return BuildChoice(local=True, auto=False, notes=(warn,) if warn else ())
    docker = probe()
    if not docker.usable:
        hint = (
            "install Docker (https://docs.docker.com/get-docker/) and run "
            "this again"
            if docker.reason == "Docker not found"
            else "start Docker and run this again"
        )
        raise unavailable(
            f"{docker.reason}. mrg run builds on this machine by default: "
            f"{hint}"
        )
    warn = memory_warning(docker.memory_mb)
    return BuildChoice(local=True, auto=True, notes=(warn,) if warn else ())
