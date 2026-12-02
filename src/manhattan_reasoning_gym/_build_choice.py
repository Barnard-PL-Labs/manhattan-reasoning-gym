"""Where ``mrg run`` builds the bitstream: on this machine or in the cloud.

``App(local=...)`` / ``mrg run --local|--cloud`` choose; without a choice,
``$MRG_BUILD`` (``local``, ``cloud`` or ``auto``); without that, auto:

- build locally when Docker answers (single- and multi-file designs alike:
  a multi-file design goes into the same source bundle a cloud build gets);
- otherwise fail with ``LocalBuildUnavailable``, saying why and how to fix
  it: install or start Docker (or fix ``$DOCKER_HOST``/``$DOCKER_CONTEXT``),
  or, only if Docker can't be used here, ask for the cloud (``--cloud``,
  ``local=False``, ``MRG_BUILD=cloud``). ``App._program_local`` fails the
  same way when the build image can't be pulled or can't build a source
  bundle. The cloud builds only when asked for.

Auto never pulls the build image or prompts before deciding: the check is
one ``docker info`` call with a timeout. A caller without Docker (a hosted
service using the SDK, CI) must ask for the cloud.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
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

#: How to build in the cloud instead, for auto-mode errors: ``mrg run``'s
#: words first on the command line, ``App``'s first in Python.
_HINT = (
    "Please fix this rather than switching to the cloud: local builds are "
    "preferred, as they are usually much faster and don't wait in the shared "
    "cloud build queue. Only if Docker can't be used on this machine, build "
    "in the cloud with {how}."
)
CLOUD_HINT = _HINT.format(how="--cloud (App(..., local=False)) or MRG_BUILD=cloud")
PYTHON_CLOUD_HINT = _HINT.format(
    how="App(..., local=False) (mrg run --cloud) or MRG_BUILD=cloud"
)


class LocalBuildUnavailable(RuntimeError):
    """Auto mode (no build location chosen) can't build on this machine.

    The message says why and how to fix it; the cloud is used only when
    asked for (``local=False``, ``--cloud``, ``MRG_BUILD=cloud``).
    ``str()`` names ``local=False`` first; ``cli_message()`` is the same
    with ``--cloud`` first, for ``mrg run``.
    """

    def __init__(self, why: str) -> None:
        self.why = why.rstrip(". ")
        super().__init__(f"{self.why}. {PYTHON_CLOUD_HINT}")

    def __reduce__(self):
        return (type(self), (self.why,))

    def cli_message(self) -> str:
        return f"{self.why}. {CLOUD_HINT}"


class BuildModeError(ValueError):
    """``$MRG_BUILD`` holds something other than local, cloud or auto."""


def unavailable(why: str) -> LocalBuildUnavailable:
    """The auto-mode error for ``why``, with the cloud hint appended."""
    return LocalBuildUnavailable(why)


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
    #: How to fix it, when that isn't the usual "start Docker".
    hint: str | None = None


def requested(local: bool | None) -> bool | None:
    """The explicit choice: the argument, else ``$MRG_BUILD``; None is auto."""
    if local is not None:
        return bool(local)
    raw = os.environ.get("MRG_BUILD", "").strip().lower()
    if raw not in ENV_VALUES:
        raise BuildModeError(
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
        why, hint = _why_unusable(proc.stderr or proc.stdout or "")
        return DockerProbe(False, why, hint=hint)
    return DockerProbe(True, memory_mb=_docker._mem_total_mb(proc.stdout))


NOT_RUNNING = "Docker isn't running"

#: The daemon address in docker's "can't connect" errors.
_DAEMON_AT = re.compile(r"docker daemon at (\S+?)\.?(?:\s|$)", re.IGNORECASE)


def _why_unusable(stderr: str) -> tuple[str, str | None]:
    """Why ``docker info`` failed, from its output, and how to fix it (None:
    the caller's default).

    A daemon that doesn't answer reads the same whether Docker is stopped or
    the client was pointed elsewhere, so the client's own settings tell them
    apart: with ``$DOCKER_HOST`` or ``$DOCKER_CONTEXT`` set, the message names
    where it looked and that setting.
    """
    err = stderr.lower()
    if "permission denied" in err:
        return "no permission to use Docker", None
    context = os.environ.get("DOCKER_CONTEXT", "").strip()
    if "context" in err and "not found" in err:
        named = f" {context!r}" if context else ""
        return (
            f"the Docker context{named} doesn't exist",
            "pick one that does ('docker context ls'; $DOCKER_CONTEXT or "
            "'docker context use') and run this again",
        )
    host = os.environ.get("DOCKER_HOST", "").strip()
    if host:
        return (
            f"can't reach the Docker daemon at {host} (from $DOCKER_HOST)",
            "start the Docker daemon there, or correct $DOCKER_HOST, and run "
            "this again",
        )
    if context and context != "default":
        m = _DAEMON_AT.search(stderr)
        at = f" at {m.group(1)}" if m else ""
        return (
            f"can't reach the Docker daemon{at} (Docker context {context!r}, "
            "from $DOCKER_CONTEXT)",
            "start that Docker, or correct $DOCKER_CONTEXT, and run this again",
        )
    return NOT_RUNNING, None


def start_docker_hint() -> str:
    """How to start Docker on this machine."""
    if sys.platform == "darwin":
        how = " (macOS: open -a Docker)"
    elif sys.platform.startswith("linux"):
        how = " (Linux: sudo systemctl start docker)"
    else:
        how = ""
    return f"start Docker{how} and run this again"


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
        if docker.hint:
            hint = docker.hint
        elif docker.reason == "Docker not found":
            hint = (
                "install Docker (https://docs.docker.com/get-docker/) and run "
                "this again"
            )
        elif docker.reason == NOT_RUNNING:
            hint = start_docker_hint()
        else:
            hint = "start Docker and run this again"
        raise unavailable(
            f"{docker.reason}. mrg run builds on this machine by default: "
            f"{hint}"
        )
    warn = memory_warning(docker.memory_mb)
    return BuildChoice(local=True, auto=True, notes=(warn,) if warn else ())
