"""Small Docker helpers shared by the local build paths.

* ``pull_image``: ``docker pull`` that stays silent when the image is already
  current, and shows which image is downloading, roughly how big it is and a
  live progress line when it isn't (the sandbox image is ~1.7 GB, so a first
  pull takes minutes).
* ``emulation_note``: a one-line warning when Docker will run the image under
  CPU emulation (an amd64 image on Apple silicon), which makes builds several
  times slower.

``build_platform()`` is the single platform all local build containers run.
"""

from __future__ import annotations

import json
import queue
import re
import subprocess
import threading
from typing import TextIO

from . import _progress

# `docker version`/`docker info` report the daemon's machine as either Go
# (amd64/arm64) or uname (x86_64/aarch64) names.
_ARCH_ALIASES = {"x86_64": "amd64", "aarch64": "arm64", "arm64/v8": "arm64"}

# One line of non-TTY `docker pull` output about a layer:
# "2f990bb0b794: Pulling fs layer", "...: Download complete", "...: Pull complete".
_LAYER_RE = re.compile(r"^([0-9a-f]{12}): (.+)$")
_LAYER_DONE = ("Pull complete", "Already exists", "Download complete")

#: How long the best-effort size lookup may take (it runs while the pull
#: continues, so it only delays the first progress line).
_SIZE_TIMEOUT = 10

#: See ``build_platform()``.
BUILD_PLATFORM = "linux/amd64"


def _norm_arch(arch: str) -> str:
    arch = arch.strip().lower()
    return _ARCH_ALIASES.get(arch, arch)


def daemon_arch() -> str | None:
    """CPU architecture of the Docker daemon's machine (``amd64``, ``arm64``)."""
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Arch}}"],
            capture_output=True, text=True,
        )
    except OSError:
        return None
    arch = (proc.stdout or "").strip()
    if proc.returncode != 0 or not arch or not re.fullmatch(r"[\w/]+", arch):
        return None
    return _norm_arch(arch)


def _inspect_arch(image: str, platform: str | None = None) -> str | None:
    cmd = ["docker", "image", "inspect", "--format", "{{.Architecture}}"]
    if platform:
        cmd += ["--platform", platform]
    try:
        proc = subprocess.run([*cmd, image], capture_output=True, text=True)
    except OSError:
        return None
    arch = (proc.stdout or "").strip()
    if proc.returncode != 0 or not re.fullmatch(r"[\w/]+", arch):
        return None
    return _norm_arch(arch)


def build_platform() -> str:
    """The one platform every local build container runs (``linux/amd64``).

    ``mrg synth``/``mrg pnr`` and ``mrg run --local`` all pass it, so their
    numbers come from the same toolchain binaries: amd64 and arm64 builds can
    differ in placement, Fmax and bitstream. amd64 is what the cloud builds
    on. Changing this one line switches every local build.
    """
    return BUILD_PLATFORM


def build_arch() -> str:
    """CPU architecture of ``build_platform()`` (``amd64``)."""
    return _norm_arch(build_platform().split("/")[1])


def emulation_note(arch: str | None = None) -> str | None:
    """A one-line note if an ``arch`` container runs emulated on this machine.

    ``arch`` defaults to ``build_arch()``. None when it runs natively or the
    daemon's architecture is unknown.
    """
    arch = _norm_arch(arch or build_arch())
    native = daemon_arch()
    if native is None or arch == native:
        return None
    return (
        f"Docker runs the {arch} build image under emulation on this {native} "
        "machine, so this build will be much slower than on a native one."
    )


def image_present(image: str, platform: str | None = None) -> bool:
    """True if ``image`` is here (for ``platform``, when given).

    Newer Docker answers ``image inspect --platform`` directly (needed for a
    multi-platform image in the containerd store, which reports no
    architecture of its own); older Docker has no such flag but reports the
    one architecture it stores.
    """
    if platform is None:
        try:
            proc = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", image],
                capture_output=True, text=True,
            )
        except OSError:
            return False
        return proc.returncode == 0 and bool((proc.stdout or "").strip())
    want = _norm_arch(platform.split("/")[1])
    return want in (_inspect_arch(image, platform), _inspect_arch(image))


def _repository(image: str) -> str:
    """``image`` without its tag or digest.

    ``host:port/name:tag`` -> ``host:port/name``.
    """
    name = image.split("@", 1)[0]
    head, _, last = name.rpartition("/")
    if ":" in last:
        last = last.split(":", 1)[0]
    return f"{head}/{last}" if head else last


def _manifest(ref: str) -> dict | None:
    try:
        proc = subprocess.run(
            ["docker", "manifest", "inspect", ref],
            capture_output=True, text=True, timeout=_SIZE_TIMEOUT,
        )
        doc = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def download_size(image: str, arch: str | None) -> int | None:
    """Compressed size in bytes of ``image`` for ``arch``, from the registry.

    Best effort (two registry round trips): None if it can't be found out.
    """
    doc = _manifest(image)
    if doc is None:
        return None
    if "manifests" in doc:
        if arch is None:
            return None
        digest = next(
            (
                m.get("digest") for m in doc["manifests"]
                if (m.get("platform") or {}).get("os") == "linux"
                and _norm_arch((m.get("platform") or {}).get("architecture", ""))
                == arch
            ),
            None,
        )
        if not digest:
            return None
        doc = _manifest(f"{_repository(image)}@{digest}")
        if doc is None:
            return None
    try:
        total = sum(int(layer["size"]) for layer in doc.get("layers", []))
    except (KeyError, TypeError, ValueError):
        return None
    return total or None


def pull_image(
    image: str, *, platform: str | None = None, stream: TextIO | None = None
) -> subprocess.CompletedProcess:
    """``docker pull`` with progress shown only if it downloads anything.

    An image that is already current prints nothing. When layers start to
    download, a note names the image and its download size, then a live line
    counts layers. Returns the finished process (its ``stdout`` holds the
    combined docker output, for error messages).
    """
    cmd = ["docker", "pull", *(["--platform", platform] if platform else []), image]
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, str(exc), "")

    lines: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    out: list[str] = []
    layers: dict[str, str] = {}
    bar: _progress.PullProgress | None = None
    try:
        while True:
            try:
                line = lines.get(timeout=0.1)
            except queue.Empty:
                if bar is not None:
                    bar.tick()
                continue
            if line is None:
                break
            out.append(line)
            m = _LAYER_RE.match(line.strip())
            if not m:
                continue
            layers[m[1]] = m[2]
            if bar is None:
                arch = platform.split("/")[1] if platform else daemon_arch()
                bar = _progress.PullProgress(
                    image, download_size(image, arch), stream=stream
                )
            done = sum(1 for s in layers.values() if s.startswith(_LAYER_DONE))
            bar.update(done, len(layers))
        rc = proc.wait()
    except BaseException:
        proc.kill()
        if bar is not None:
            bar.abort()
        raise
    if bar is not None:
        if rc == 0:
            bar.finish()
        else:
            bar.abort()
    return subprocess.CompletedProcess(cmd, rc, "".join(out), "")
