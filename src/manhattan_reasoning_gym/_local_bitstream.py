"""Build a full, flashable ECP5 bitstream on this machine (``mrg run --local``).

Unlike ``synth``/``pnr`` (reports only), this produces the real ``.bit`` the
Cloud flashes: the same four-stage pipeline the build server runs (design
export, SoC headers, firmware, gateware).

A board's network identity (MAC/IP) gets into the bitstream one of two ways,
depending on the build image:

* **Flash-time identity** (newer images). The SoC carries a small identity
  ROM initialised with a fixed placeholder pattern, so every build is the same
  for every board and needs no slot. Whoever flashes the board swaps the
  placeholder for that board's identity (``ecpbram``): a few seconds of work
  on the finished bitstream, not a rebuild. The image ships the placeholder as
  ``cloud_fpga_firmware/identity_placeholder.hex``.
* **Build-time identity** (older images). The reserved build slot is compiled
  into the firmware as ``FPGA_ID``, so the slot must be known before building.

``identity_placeholder`` tells the two apart. With a flash-time image the SDK
builds first and reserves afterwards; if the server still hands out a build
slot (it predates flash-time identity), ``patch_identity`` writes that slot's
identity into the finished bitstream here -- the same swap the server's board
host makes once it assigns identity at flash time.

It runs in the build image, never on the host toolchain: the image pins the
toolchain the Cloud itself uses, and the manifest records that image's digest
so any run can be traced back to the exact build environment. The image is
``$MRG_LOCAL_BUILD_IMAGE``, by default the public mrg-sandbox image pinned by
digest for this SDK release (``_docker.SANDBOX_IMAGE``, the same digest the
cloud build pins), which carries the build pipeline
(``cloud_fpga_firmware.compiler``) the cloud builds run. Set it to another sha
tag (``...mrg-sandbox:<12-char commit>``), a digest or ``...:latest`` to run a
different one. An older private ``mrg-local-build`` image still works: the
build falls back to the pipeline's old import path.

The build containers share no folder with this machine (no bind mounts):
the inputs are copied into a fresh container, the build runs, and its
results are copied back out of the container's own ``/output`` into
``out_dir`` (``_run_container``). Whatever happens to ``out_dir`` while a
build runs, the build itself only ever writes inside the container.

Local builds have no time limit by default, and the place-and-route memory
ceiling follows the cloud's (capped at what Docker has); see
``build_bitstream``.

A successful build records what decided its bitstream (sources, image
digest, platform, settings, build script) as a key in ``build-cache.json``;
``find_reusable`` (or ``build_bitstream(reuse=True)``) returns that build
again instead of rebuilding when the key matches.

Two runs can build the same app at once (two ``mrg run`` side by side), and
builds aren't bit-for-bit reproducible, so neither ever writes straight into
``out_dir``: each builds in its own staging folder there
(``.staging-<random>``, ``_staging``) and then publishes the finished set of
files into ``out_dir`` in one step under a lock (``_publish``): the cache
record is removed first and written last, so a reader (``_reusable``, under
the same lock) sees one build's complete set or a miss, never a mix. Each run
keeps its own bitstream's bytes (``LocalBitstream.data``) and uploads those,
not whatever ``out_dir/design.bit`` holds by then.

Every build targets the boards' part, ``LFE5UM5G-85F-8BG381`` (ECP5-5G, speed
grade 8; see ``_report.FPGA_PART``), and the build summary says so. The caller
picks ``out_dir``; ``App`` uses ``./build/<app name>/`` by default.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from . import _docker, _progress
from ._local_build import SandboxUnavailableError
from ._report import FPGA_PART_DESCRIPTION

DEFAULT_LOCAL_BUILD_IMAGE = _docker.SANDBOX_IMAGE
DEFAULT_SYS_CLK_FREQ = 50_000_000
#: "No limit" for a build stage, sent as ``BUILD_TIMEOUT_SECONDS`` (gateware)
#: and ``BUILD_SYNTH_TIMEOUT_SECONDS`` (the three stages before it). Left
#: unset, the pipeline (mrg-sandbox ``compiler/stages.py``) applies its code
#: defaults, 1800 s and 600 s, which are stricter than the cloud's 5400 s and
#: 1800 s (the cloud's image sets those); 0 times out at once. The pipeline
#: hands the value to ``subprocess.run(timeout=...)``, whose poll() takes at
#: most 2**31-1 ms, so this (~24.8 days) is the largest value it accepts; one
#: more second raises OverflowError.
#:
#: mrg-sandbox commit 24e990e (``parse_timeout``) makes 0/"none" mean "no
#: limit" and clamps large values. The pinned image (``_docker.SANDBOX_IMAGE``)
#: predates it, so this sentinel stays until an image with that change is
#: published and pinned here; then send 0 instead.
NO_BUILD_TIMEOUT = 2_147_483
#: Place-and-route memory ceiling (``BUILD_MAX_MEMORY_MB``, the RLIMIT_AS the
#: pipeline puts on nextpnr) in the cloud: Manhattan-Reasoning-Cloud
#: ``infra/fargate/Dockerfile`` sets 26624 on a 30 GB task. The pipeline's own
#: default is 8192, so without it a local build ran out of memory on designs
#: the cloud builds. The other stages' ceiling (``BUILD_STAGE_MAX_MEMORY_MB``,
#: 8192) is the same locally and in the cloud, so it isn't sent.
CLOUD_BUILD_MAX_MEMORY_MB = 26_624

#: Size of the identity ROM: one DP16KD block in 512 x 36 mode.
IDENTITY_WORDS = 512
#: Identity image header (see ``identity_words``).
IDENTITY_MAGIC = 0x4D524749  # "MRGI"
IDENTITY_VERSION = 1
_IDENTITY_HEADER_WORDS = 7

# Where a flash-time-identity image keeps the placeholder. The SoC package is
# installed into the LiteX venv; the source tree is the fallback.
_PLACEHOLDER_GLOBS = (
    "/opt/venv/lib/python3*/site-packages/cloud_fpga_firmware/identity_placeholder.hex",
    "/opt/app/firmware/src/cloud_fpga_firmware/identity_placeholder.hex",
)
_PROBE_SCRIPT = (
    "for f in " + " ".join(_PLACEHOLDER_GLOBS) + "; do "
    '[ -f "$f" ] && { cat "$f"; exit 0; }; done; exit 3'
)
_PROBE_ABSENT = 3

#: sha256 of the one placeholder every flash-time-identity SoC bakes in
#: (mrg-sandbox ``cloud_fpga_firmware/identity_placeholder.hex``, generated
#: once with ``ecpbram -g ... -w 32 -d 512 -s 1296191305``). It is fixed
#: forever and the board host pins the same hash, so it refuses to flash a
#: bitstream carrying any other pattern: an image with a different placeholder
#: is refused here, before a build that could never be flashed.
PLACEHOLDER_SHA256 = (
    "e54a7cffc8d2a54a770774b89a03d968002ca0e68c7a33223a90e2660201a54d"
)

# Runs inside the image. Calls the build server's own pipeline -- the public
# cloud_fpga_firmware.compiler, or in an image from before it was public, the
# same code under its old private name; prints the failing stage and its log
# on error so the user sees why a build broke.
# Passes the slot only to a pipeline that still takes one (an empty slot means
# "none": a flash-time-identity build ignores it). Copies the PnR log and the
# stage timeline out either way so the SDK can summarise or explain the build.
_BUILD_SCRIPT = r"""
import inspect, shutil, sys
from pathlib import Path
from tempfile import TemporaryDirectory
try:
    from cloud_fpga_firmware.compiler import BuildError, run_pipeline
except ImportError:
    from cloud_fpga_orchestrator.compiler import BuildError, run_pipeline

import json
design, slot, clk, target, top = sys.argv[1:6]
counter = len(sys.argv) > 6 and sys.argv[6] == "1"
kwargs = dict(
    sys_clk_freq=int(clk),
    timing_target_mhz=float(target) if target else None,
    top=top or None,
)
params = inspect.signature(run_pipeline).parameters
if "fpga_id" in params:
    kwargs["fpga_id"] = int(slot or 0)
if counter and "solve_cycle_counter" in params:
    kwargs["solve_cycle_counter"] = True

def keep_logs(scratch):
    for name in ("litex.log", "stage_timeline.jsonl"):
        src = Path(scratch) / name
        if src.exists():
            shutil.copyfile(src, Path("/output") / name)

with TemporaryDirectory(prefix="mrg-local-") as scratch:
    try:
        result = run_pipeline(Path(design), Path(scratch), **kwargs)
    except BuildError as exc:
        keep_logs(scratch)
        print(f"Build failed at {exc.stage}: {exc}", file=sys.stderr)
        print(exc.log, file=sys.stderr)
        sys.exit(1)
    keep_logs(scratch)
    shutil.copyfile(result.bitstream_path, "/output/design.bit")
    # An image from before these fields reports neither (None).
    with open("/output/result.json", "w") as f:
        json.dump({
            "design_clock_hz": getattr(result, "design_clock_hz", None),
            "solve_cycle_counter": getattr(result, "solve_cycle_counter", None),
        }, f)
    print(result.logs.get("timeline", ""))
"""

# Picks the interpreter that has the pipeline and runs _BUILD_SCRIPT with it
# ($0 is the script, "$@" its arguments). The public image keeps it in the
# toolchain venv; an older private image kept it in a separate runner venv.
_LAUNCH = (
    'for py in /opt/venv/bin/python /opt/runner-venv/bin/python; do '
    '"$py" -c "import cloud_fpga_firmware.compiler" 2>/dev/null '
    '&& exec "$py" -c "$0" "$@"; '
    'done; exec /opt/runner-venv/bin/python -c "$0" "$@"'
)

# Runs inside the image: swap the placeholder identity for a board's identity.
# ecpbram exits 0 and changes nothing when the --from pattern is absent, so
# presence is checked by diffing the configs, never by its exit code. One
# DP16KD .bram_init block is 256 config lines: a correct patch touches at most
# that one block. Exit 2 = refused (placeholder absent or ambiguous, or the
# patched bitstream failed verification).
_PATCH_SCRIPT = r"""
set -euo pipefail
cd /output
IN=$1; PH=$2; ID=$3; OUT=$4
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
changed() { diff "$1" "$2" | grep -c '^>' || true; }
ecpunpack "$IN" "$T/in.config" >/dev/null 2>&1
ecpbram -i "$T/in.config" -o "$T/out.config" -f "$PH" -t "$ID"
n=$(changed "$T/in.config" "$T/out.config")
refuse() { echo "$1" >&2; exit 2; }
[ "$n" -eq 0 ] && refuse "placeholder identity not found in the bitstream"
[ "$n" -gt 256 ] && refuse "placeholder matched more than one BRAM ($n lines)"
ecppack --bootaddr 0 --compress "$T/out.config" "$OUT"
ecpunpack "$OUT" "$T/re.config" >/dev/null 2>&1
cmp -s "$T/out.config" "$T/re.config" || refuse "repacked bitstream does not round-trip"
ecpbram -i "$T/re.config" -o "$T/v1.config" -f "$ID" -t "$PH"
ecpbram -i "$T/re.config" -o "$T/v2.config" -f "$PH" -t "$ID"
v1=$(changed "$T/re.config" "$T/v1.config")
v2=$(changed "$T/re.config" "$T/v2.config")
[ "$v1" -gt 0 ] && [ "$v2" -eq 0 ] || refuse "verify failed (id=$v1 placeholder=$v2)"
echo "identity patched: $n config lines; verified"
"""


class LocalBuildError(RuntimeError):
    """The local bitstream build ran but did not produce a bitstream."""


class IdentityPatchError(RuntimeError):
    """Writing a board identity into a flash-time-identity bitstream failed."""


@dataclass
class LocalBitstream:
    path: Path
    manifest: dict
    #: Human-readable timing/utilisation summary ("" if the log had none).
    summary: str = field(default="")
    #: The files the build saw: ``[{"path", "sha256"}]``, paths as in the
    #: source bundle. Written to ``manifest.json`` on disk, but not part of
    #: the upload ``manifest``: the server refuses fields it doesn't know.
    sources: list = field(default_factory=list)
    #: When the build started (ISO 8601 UTC, like ``built_at``). Sent with the
    #: upload for the dashboard's build time, not in the manifest (see above).
    started_at: str | None = None
    #: True when this is a previous build of the same inputs, found in
    #: ``out_dir`` (``find_reusable``) instead of built now.
    reused: bool = False
    #: The bitstream's bytes, the ones ``manifest["bitstream_sha256"]``
    #: describes: what this run uploads. ``path`` is where they were
    #: published, which another run building the same app may have replaced
    #: since (with an equivalent build). None: read ``path``.
    data: bytes | None = None
    #: This run's build log (plus a slot patch's output), uploaded with the
    #: bitstream. None: read ``build.log`` beside ``path``.
    log: str | None = None

    def bitstream_bytes(self) -> bytes:
        """``data``, or ``path``'s contents for a bitstream made without it."""
        return self.data if self.data is not None else self.path.read_bytes()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _image() -> str:
    return os.environ.get("MRG_LOCAL_BUILD_IMAGE", DEFAULT_LOCAL_BUILD_IMAGE)


def local_max_memory_mb() -> int:
    """The place-and-route memory ceiling for a local build, in MB.

    ``$MRG_BUILD_MAX_MEMORY_MB`` if set; else the cloud's
    (``CLOUD_BUILD_MAX_MEMORY_MB``), capped at the memory Docker has (on
    macOS/Windows, the Docker VM's). The cap is the safer choice: the ceiling
    is an RLIMIT_AS, and above the machine's memory it can never bite, so a
    runaway nextpnr would be killed by the kernel's OOM killer instead, with
    no log saying why. At or under it, the build fails with the pipeline's
    "RLIMIT_AS=...MB" log line. When Docker can't say, the cloud's value.
    """
    raw = os.environ.get("MRG_BUILD_MAX_MEMORY_MB", "").strip()
    if raw:
        try:
            value = int(float(raw))
        except ValueError:
            value = 0
        if value <= 0:
            raise ValueError(
                f"$MRG_BUILD_MAX_MEMORY_MB must be a positive number of MB, got {raw!r}"
            )
        return value
    docker_mb = _docker.memory_mb()
    if docker_mb is None:
        return CLOUD_BUILD_MAX_MEMORY_MB
    return min(CLOUD_BUILD_MAX_MEMORY_MB, docker_mb)


def _require_docker() -> None:
    if shutil.which("docker") is None:
        raise SandboxUnavailableError(
            "a local bitstream build needs Docker to run the pinned build image."
        )


_from_registry = _docker.from_registry


def _image_digest(
    image: str, stream: TextIO | None = None, platform: str | None = None
) -> str:
    # A registry image is pulled (for the build platform) every time: cheap when it is
    # current (the default is pinned by digest), and an override such as
    # ``latest`` keeps meaning latest. Offline, a copy that is
    # already here is used as is. The pull is silent unless it downloads
    # something; then it says what and how big, and shows progress.
    pull_error = ""
    if _from_registry(image):
        platform = _docker.build_platform(platform)
        pull = _docker.pull_image(image, platform=platform, stream=stream)
        if pull.returncode != 0:
            pull_error = (pull.stderr or pull.stdout).strip()[-300:]
    proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True, text=True,
    )
    digest = proc.stdout.strip()
    if proc.returncode != 0 or not digest:
        why = f" (docker pull: {pull_error})" if pull_error else ""
        raise SandboxUnavailableError(
            f"local build image {image!r} is not available{why}. It is the "
            "public toolchain image: docker pull --platform "
            f"{_docker.build_platform(platform)} "
            f"{DEFAULT_LOCAL_BUILD_IMAGE} (or set $MRG_LOCAL_BUILD_IMAGE to "
            "another tag or digest)."
        )
    return digest


def resolve_image(
    stream: TextIO | None = None, platform: str | None = None
) -> str:
    """Digest of the local build image (``$MRG_LOCAL_BUILD_IMAGE``).

    Every container in one ``mrg run --local`` runs this digest, so a re-tag
    mid-run can't mix two toolchains. Pull progress, if any, goes to ``stream``.
    ``platform`` is the build platform (``_docker.build_platform``).
    """
    _require_docker()
    return _image_digest(_image(), stream, platform)


def image_name() -> str:
    """The local build image reference (``$MRG_LOCAL_BUILD_IMAGE`` or the default)."""
    return _image()


def _source_revision(design_dir: Path) -> str | None:
    """Git commit of the user's design, if it lives in a git checkout."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(design_dir), "rev-parse", "HEAD"],
            capture_output=True, text=True,
        )
    except OSError:
        return None
    rev = proc.stdout.strip()
    return rev if proc.returncode == 0 and rev else None


# -- identity --------------------------------------------------------------------


def parse_identity_hex(text: str) -> list[int]:
    """Parse a 512-line, 32-bit-per-line identity hex file.

    Raises ``ValueError`` unless it is exactly ``IDENTITY_WORDS`` words of at
    most 8 hex digits and every bit-column is distinct -- the property that
    lets ``ecpbram`` find the pattern in a bitstream unambiguously.
    """
    tokens = text.split()
    if len(tokens) != IDENTITY_WORDS:
        raise ValueError(
            f"identity placeholder has {len(tokens)} words, expected {IDENTITY_WORDS}"
        )
    words = []
    for tok in tokens:
        if not re.fullmatch(r"[0-9a-fA-F]{1,8}", tok):
            raise ValueError(f"identity placeholder word {tok!r} is not 32-bit hex")
        words.append(int(tok, 16))
    columns = {tuple((w >> bit) & 1 for w in words) for bit in range(32)}
    if len(columns) != 32:
        raise ValueError("identity placeholder bit-columns are not all distinct")
    return words


#: Where a multi-file build's source bundle goes in ``out_dir``.
BUNDLE_NAME = "project.zip"

# Runs inside the image: exit 0 if its pipeline builds .zip source bundles
# (compiler/project.py, added with bundle support to export_design).
_BUNDLE_PROBE = (
    "try:\n"
    "    from cloud_fpga_firmware.compiler.project import unpack_project\n"
    "except ImportError:\n"
    "    from cloud_fpga_orchestrator.compiler.project import unpack_project\n"
)


def supports_bundles(image: str, platform: str | None = None) -> bool:
    """True if ``image``'s pipeline builds multi-file source bundles.

    ``image`` is a digest from ``resolve_image``. One short container run,
    made only for a multi-file design.
    """
    proc = subprocess.run(
        [
            "docker", "run", "--rm",
            "--platform", _docker.build_platform(platform), "--network=none",
            "--entrypoint", "/bin/sh", image, "-c", _LAUNCH, _BUNDLE_PROBE,
        ],
        capture_output=True, text=True,
    )
    return proc.returncode == 0


def identity_placeholder(
    image: str, platform: str | None = None
) -> list[int] | None:
    """The image's identity placeholder, or None for a build-time-identity image.

    ``image`` is a digest from ``resolve_image``. A flash-time-identity image
    ships the placeholder its SoC bakes into every bitstream; an older image
    has none, and bakes the build slot into the firmware instead.
    """
    proc = subprocess.run(
        [
            "docker", "run", "--rm",
            "--platform", _docker.build_platform(platform), "--network=none",
            "--entrypoint", "/bin/sh", image, "-c", _PROBE_SCRIPT,
        ],
        capture_output=True, text=True,
    )
    if proc.returncode == _PROBE_ABSENT:
        return None
    if proc.returncode != 0:
        raise SandboxUnavailableError(
            f"could not inspect the local build image (rc={proc.returncode}): "
            f"{proc.stderr.strip()[-300:]}"
        )
    digest = hashlib.sha256(proc.stdout.encode()).hexdigest()
    if digest != PLACEHOLDER_SHA256:
        raise LocalBuildError(
            f"the local build image's identity placeholder (sha256 {digest}) "
            f"is not the pinned one ({PLACEHOLDER_SHA256}); the board host "
            "would refuse to flash its bitstreams. Use the current public "
            f"image ({DEFAULT_LOCAL_BUILD_IMAGE})."
        )
    return parse_identity_hex(proc.stdout)


def identity_words(
    board_id: int, ip: str, mac: str, placeholder: list[int]
) -> list[int]:
    """The identity ROM image for one board (``identity_<board>.hex``).

    Layout (512 x 32-bit words): magic "MRGI", version 1, board id, IPv4
    (big-endian), MAC bytes 0..1 (low 16 bits), MAC bytes 2..5 (big-endian),
    a check word ``~(w0 ^ ... ^ w5)``; words 7..511 are the bitwise NOT of
    the placeholder's, so the image's bit-columns are distinct too (``ecpbram``
    can't locate an image padded with zeros) and no half of it equals the
    placeholder. The firmware reads words 0..6 at boot and stays off the
    network unless magic, version and check word are right.
    """
    if len(placeholder) != IDENTITY_WORDS:
        raise ValueError(f"placeholder must have {IDENTITY_WORDS} words")
    if not 0 <= board_id <= 0xFFFFFFFF:
        raise ValueError(f"board id {board_id} out of range")
    ip_word = int(ipaddress.IPv4Address(ip))
    parts = mac.split(":")
    if len(parts) != 6:
        raise ValueError(f"MAC {mac!r} is not 6 bytes")
    mac_bytes = bytes(int(part, 16) for part in parts)
    header = [
        IDENTITY_MAGIC,
        IDENTITY_VERSION,
        board_id,
        ip_word,
        int.from_bytes(mac_bytes[:2], "big"),
        int.from_bytes(mac_bytes[2:], "big"),
    ]
    check = 0
    for word in header:
        check ^= word
    header.append(~check & 0xFFFFFFFF)
    return header + [~w & 0xFFFFFFFF for w in placeholder[_IDENTITY_HEADER_WORDS:]]


def _hex_lines(words: list[int]) -> str:
    return "".join(f"{w:08x}\n" for w in words)


# -- containers ------------------------------------------------------------------

#: Every container a local build or slot patch creates is named this, then
#: its kind and a random suffix (``mrg-local-build-1a2b3c4d5e6f``).
CONTAINER_PREFIX = "mrg-local-"
#: The container's own output directory (not a mount): the in-container
#: scripts write there, and ``_run_container`` copies the results out.
OUTPUT_DIR = "/output"


def _input_tar(files: dict[str, bytes]) -> bytes:
    """A tar for ``docker cp - CONTAINER:/``: ``OUTPUT_DIR`` and ``files``
    (absolute container path -> contents), with their folders. The folders
    are world-writable so an image that runs as a non-root user can still
    write its results (``docker cp`` makes everything root's)."""
    now = time.time()
    names = {OUTPUT_DIR.strip("/")}
    for path in files:
        parent = Path(path.strip("/")).parent
        while str(parent) != ".":
            names.add(str(parent))
            parent = parent.parent
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in sorted(names):
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.mtime = tarfile.DIRTYPE, 0o777, now
            tar.addfile(info)
        for path, data in files.items():
            info = tarfile.TarInfo(path.strip("/"))
            info.size, info.mode, info.mtime = len(data), 0o644, now
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _copy_out(name: str, wanted: tuple[str, ...], out_dir: Path) -> str:
    """Copy the files in ``wanted`` that the container left in ``OUTPUT_DIR``
    into ``out_dir`` (created if it is gone). Returns "" or why it couldn't."""
    proc = subprocess.run(
        ["docker", "cp", f"{name}:{OUTPUT_DIR}", "-"], capture_output=True
    )
    if proc.returncode != 0:
        return proc.stderr.decode(errors="replace").strip()[-300:]
    top = Path(OUTPUT_DIR).name
    try:
        with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:*") as tar:
            for member in tar.getmembers():
                parent, _, base = member.name.rstrip("/").rpartition("/")
                if parent != top or base not in wanted or not member.isfile():
                    continue
                data = tar.extractfile(member)
                if data is None:
                    continue
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / base).write_bytes(data.read())
    except tarfile.TarError as exc:
        return f"unreadable archive from docker cp: {exc}"
    return ""


def _run_container(
    kind: str,
    options: list[str],
    image: str,
    argv: list[str],
    *,
    inputs: dict[str, bytes],
    outputs: tuple[str, ...],
    out_dir: Path,
) -> subprocess.CompletedProcess:
    """Run ``image`` with ``argv`` in a fresh container that shares no folder
    with this machine, then copy its results into ``out_dir``.

    ``docker create`` (with ``options``: platform, network, entrypoint,
    environment), ``docker cp`` of ``inputs`` (container path -> contents)
    and an empty ``OUTPUT_DIR`` in, ``docker start -a`` (its stdout, stderr
    and exit code are the result), then ``docker cp`` of whichever of
    ``outputs`` exist in ``OUTPUT_DIR`` out -- after a failed run too, so its
    logs come back. The container is always removed (``docker rm -f``),
    also when this is interrupted.

    A bind mount of ``out_dir`` used to be the way back, and a build whose
    host folder was replaced while it ran lost its results to the old one
    (``FileNotFoundError: /output/...``). It also needs no filesystem shared
    with the Docker daemon.
    """
    name = f"{CONTAINER_PREFIX}{kind}-{uuid.uuid4().hex[:12]}"
    try:
        proc = subprocess.run(
            ["docker", "create", "--name", name, *options, image, *argv],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            return proc
        copy_in = subprocess.run(
            ["docker", "cp", "-", f"{name}:/"],
            input=_input_tar(inputs), capture_output=True,
        )
        if copy_in.returncode != 0:
            return subprocess.CompletedProcess(
                copy_in.args, copy_in.returncode, "",
                "could not copy the inputs into the container: "
                + copy_in.stderr.decode(errors="replace").strip()[-300:],
            )
        proc = subprocess.run(
            ["docker", "start", "-a", name], capture_output=True, text=True
        )
        if problem := _copy_out(name, outputs, out_dir):
            proc.stderr = (
                (proc.stderr or "")
                + f"\ncould not copy the results out of the container: {problem}\n"
            )
            if proc.returncode == 0:
                proc.returncode = 1
        return proc
    finally:
        # Not cut short by a second Ctrl-C: no container is ever left behind.
        with _progress.sigint_shielded():
            subprocess.run(
                ["docker", "rm", "-f", name], capture_output=True, text=True
            )


def patch_identity(
    built: LocalBitstream,
    *,
    image: str,
    placeholder: list[int],
    slot_id: int,
    ip: str,
    mac: str,
    platform: str | None = None,
) -> LocalBitstream:
    """Write a build slot's identity into a flash-time-identity bitstream.

    For a server that still reserves a build slot: the same swap its board
    host makes once identity is assigned at flash time. Leaves the pristine
    ``design.bit`` (and its ``manifest.json``) in place and publishes
    ``design.slot<N>.bit`` and ``manifest.slot<N>.json`` beside them (made
    in a staging folder, like a build); returns that bitstream, its bytes
    and the slot's manifest, with the patch's output added to the log.
    Refuses (``IdentityPatchError``) unless the placeholder is in the
    bitstream exactly once.
    """
    out_dir = built.path.parent
    data = built.bitstream_bytes()
    placeholder_text = _hex_lines(placeholder)
    ident = identity_words(slot_id, ip, mac, placeholder)
    ident_name = f"identity_{slot_id}.hex"
    ident_text = _hex_lines(ident)
    patched_name = f"design.slot{slot_id}.bit"
    manifest_name = f"manifest.slot{slot_id}.json"
    with _staging(out_dir) as stage:
        (stage / "identity_placeholder.hex").write_text(placeholder_text)
        (stage / ident_name).write_text(ident_text)
        proc = _run_container(
            "patch",
            [
                "--platform", _docker.build_platform(platform), "--network=none",
                "--entrypoint", "/bin/bash",
            ],
            image,
            [
                "-c", _PATCH_SCRIPT, "patch",
                built.path.name, "identity_placeholder.hex", ident_name,
                patched_name,
            ],
            inputs={
                f"{OUTPUT_DIR}/{built.path.name}": data,
                f"{OUTPUT_DIR}/identity_placeholder.hex": placeholder_text.encode(),
                f"{OUTPUT_DIR}/{ident_name}": ident_text.encode(),
            },
            outputs=(patched_name,),
            out_dir=stage,
        )
        patched = stage / patched_name
        if proc.returncode != 0 or not patched.exists():
            raise IdentityPatchError(
                f"could not write build slot {slot_id}'s identity into the "
                f"bitstream (rc={proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[-500:]}"
            )
        patched_data = patched.read_bytes()
        manifest = dict(built.manifest)
        manifest["slot_id"] = slot_id
        manifest["bitstream_sha256"] = _sha256(patched_data)
        # manifest.json keeps describing the pristine design.bit next to it.
        (stage / manifest_name).write_text(_manifest_text(manifest, built.sources))
        _publish(out_dir, stage, replace_build=False)
    log = built.log
    if log is None:
        try:
            log = (out_dir / "build.log").read_text(errors="replace")
        except OSError:
            log = ""
    return LocalBitstream(
        path=out_dir / patched_name, manifest=manifest, summary=built.summary,
        sources=built.sources, started_at=built.started_at, reused=built.reused,
        data=patched_data, log=log + proc.stdout + proc.stderr,
    )


# -- staging and publishing -------------------------------------------------------

#: A build's (or slot patch's) private folder inside ``out_dir`` while it
#: runs: ``.staging-<random>``. Same filesystem, so publishing is a rename.
STAGING_PREFIX = ".staging-"
#: A staging folder no live run holds (see ``_staging``) and older than this
#: is left over from a run that was killed: the next build removes it.
STALE_STAGING_SECONDS = 24 * 3600
#: The lock ``_publish`` and ``_reusable`` take in ``out_dir`` (and a staging
#: folder's own, held while its run is alive).
LOCK_NAME = ".lock"


@contextlib.contextmanager
def _locked(path: Path, *, blocking: bool = True):
    """Hold an exclusive ``flock`` on ``path`` (created if missing). Yields
    True; with ``blocking=False``, yields False at once if another process
    holds it. Where ``fcntl`` doesn't exist (Windows), yields True unlocked:
    the bitstream checks (sha256 against record and manifest) still keep a
    reader from taking a mixed set."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        yield True
        return
    with open(path, "a") as f:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(f, flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _remove_stale_staging(out_dir: Path) -> None:
    """Remove staging folders left by runs that were killed (no live run
    holds their lock) more than ``STALE_STAGING_SECONDS`` ago."""
    now = time.time()
    for path in out_dir.glob(STAGING_PREFIX + "*"):
        try:
            if not path.is_dir() or now - path.stat().st_mtime < STALE_STAGING_SECONDS:
                continue
            with _locked(path / LOCK_NAME, blocking=False) as free:
                if not free:
                    continue
        except OSError:
            continue
        shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def _staging(out_dir: Path):
    """A new private folder in ``out_dir`` for one build's files, removed
    when done (also on failure or Ctrl-C). Its lock is held meanwhile, so
    ``_remove_stale_staging`` never takes a live run's folder, however long
    the build runs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    _remove_stale_staging(out_dir)
    stage = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=out_dir))
    try:
        with _locked(stage / LOCK_NAME):
            yield stage
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _is_output(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _OUTPUT_GLOBS)


def _publish(
    out_dir: Path, stage: Path, *, record: dict | None = None,
    replace_build: bool = True,
) -> None:
    """Move the build outputs in ``stage`` into ``out_dir``, under its lock.

    ``replace_build``: first delete the previous build's files from
    ``out_dir`` (``clear_outputs``, the cache record first), so the folder
    holds this build's files and nothing of another's; a slot patch only adds
    its own files. ``record`` (the cache record) is written last: until then
    the folder offers nothing to reuse. Each file is an ``os.replace``, so a
    reader never sees half a file.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    with _locked(out_dir / LOCK_NAME):
        if replace_build:
            clear_outputs(out_dir)
        for path in sorted(stage.iterdir()):
            if path.is_file() and path.name != CACHE_NAME and _is_output(path.name):
                os.replace(path, out_dir / path.name)
        if record is not None:
            tmp = stage / CACHE_NAME
            tmp.write_text(json.dumps(record, indent=2) + "\n")
            os.replace(tmp, out_dir / CACHE_NAME)


# -- build -----------------------------------------------------------------------


#: What ``_BUILD_SCRIPT`` leaves in ``OUTPUT_DIR`` for ``out_dir``. A failed
#: build leaves only the logs it got to.
_BUILD_OUTPUTS = ("litex.log", "stage_timeline.jsonl", "design.bit", "result.json")


def build_bitstream(
    design: str | Path,
    *,
    slot_id: int | None = None,
    out_dir: str | Path,
    sys_clk_freq: int | None = None,
    timing_target_mhz: float | None = None,
    top: str | None = None,
    image: str | None = None,
    solve_cycle_counter: bool = False,
    build_timeout: int | None = None,
    platform: str | None = None,
    max_memory_mb: int | None = None,
    bundle: bytes | None = None,
    reuse: bool = False,
) -> LocalBitstream:
    """Build ``design`` into ``out_dir``.

    The build runs in a private staging folder in ``out_dir`` and its files
    replace the previous build's there only once it is done (``_publish``),
    so a concurrent run of the same app never sees, reuses or uploads a mix
    of two builds, and an interrupted build leaves ``out_dir`` as it was.
    The result's ``data`` holds this build's bitstream bytes: upload those.

    ``reuse=True``: if ``out_dir`` holds a finished build of exactly these
    inputs (``find_reusable``), return it (``reused`` set) without running
    the build. Every successful build records its inputs for that, whatever
    ``reuse`` is.

    ``bundle`` is a multi-file design's source bundle
    (``_project.source_bundle``, the zip a cloud build uploads). It is written
    to ``out_dir/project.zip`` and the pipeline builds that instead of
    ``design`` (``supports_bundles`` says whether the image can); ``design``
    still names the project for the manifest's git revision.

    The container sees only what the build needs, copied in: the bundle (in
    ``/output``), or for a single file just that file. Nothing else in the
    design's folder is visible to it, and no host folder is mounted: the
    results are copied out of the container when it ends
    (``_run_container``). ``manifest.json``
    lists those files with their sha256 under ``sources``.

    ``build_timeout`` caps the gateware stage (yosys + nextpnr), in seconds
    (the image's ``BUILD_TIMEOUT_SECONDS``). None or 0 means no limit. The
    three stages before it (design export, SoC headers, firmware) never have
    one locally. "No limit" is sent as ``NO_BUILD_TIMEOUT``, since the
    pipeline would otherwise apply its own defaults (see there). A cloud
    build keeps the cloud's limits: these settings only reach a local build.

    ``max_memory_mb`` is the place-and-route memory ceiling
    (``BUILD_MAX_MEMORY_MB``); None takes ``local_max_memory_mb()``.

    ``platform`` is the Docker platform to build on (``_docker.build_platform``:
    default ``$MRG_BUILD_PLATFORM``, else native). The summary names it.

    ``slot_id`` is the build slot to bake in as ``FPGA_ID`` for a
    build-time-identity image; leave it None for a flash-time-identity image
    (the bitstream then carries the placeholder and fits any board).
    ``image`` is a digest from ``resolve_image`` (resolved here if omitted).

    Returns the ``.bit`` path, the upload manifest (target, slot_id when
    given, bitstream_sha256, image_digest, sys_clk_freq, source_revision,
    built_at) and a timing/utilisation summary. ``build.log`` in ``out_dir``
    holds the stage timeline and summary on success, the failing stage's log
    on failure.

    ``solve_cycle_counter=True`` builds the SoC with the FPSAT solve-cycle
    counter (``MRG_SOLVE_CYCLE_COUNTER=1`` in the container). The manifest then
    carries ``solve_cycle_counter`` (false if the image's pipeline didn't
    build it) and ``design_clock_hz`` (the achieved clock, when reported).
    """
    _require_docker()
    design = Path(design).resolve()
    if not design.exists():
        raise FileNotFoundError(f"design not found: {design}")
    out_dir = Path(out_dir).resolve()
    platform = _docker.build_platform(platform)
    digest = image or _image_digest(_image(), platform=platform)
    clk = sys_clk_freq or DEFAULT_SYS_CLK_FREQ
    key = cache_key(build_inputs(
        design, bundle=bundle, slot_id=slot_id, sys_clk_freq=clk,
        timing_target_mhz=timing_target_mhz, top=top, image=digest,
        solve_cycle_counter=solve_cycle_counter, platform=platform,
    ))
    if reuse and (previous := _reusable(out_dir, key, platform)) is not None:
        return previous
    if build_timeout is not None and build_timeout < 0:
        raise ValueError(f"build_timeout must not be negative, got {build_timeout}")
    timeout = min(int(build_timeout or NO_BUILD_TIMEOUT), NO_BUILD_TIMEOUT)
    if max_memory_mb is not None and max_memory_mb <= 0:
        raise ValueError(f"max_memory_mb must be positive, got {max_memory_mb}")
    memory = max_memory_mb or local_max_memory_mb()
    if bundle is not None:
        source = f"{OUTPUT_DIR}/{BUNDLE_NAME}"
        inputs = {source: bundle}
        sources = bundle_sources(bundle)
    else:
        # Just the file: the rest of its folder stays out of the container.
        source = f"/design/{design.name}"
        data = design.read_bytes()
        inputs = {source: data}
        sources = [{"path": design.name, "sha256": _sha256(data)}]

    options = [
        "--platform", platform, "--network=none",
        "--entrypoint", "/bin/sh",
        "-e", f"BUILD_TIMEOUT_SECONDS={timeout}",
        "-e", f"BUILD_SYNTH_TIMEOUT_SECONDS={NO_BUILD_TIMEOUT}",
        "-e", f"BUILD_MAX_MEMORY_MB={memory}",
        *(["-e", "MRG_SOLVE_CYCLE_COUNTER=1"] if solve_cycle_counter else []),
    ]
    argv = [
        "-c", _LAUNCH, _BUILD_SCRIPT,
        source, "" if slot_id is None else str(slot_id),
        str(clk), str(timing_target_mhz or ""), top or "",
        *(["1"] if solve_cycle_counter else []),
    ]
    started_at = _utc_now()
    # Everything is made in this run's own staging folder and published into
    # out_dir at the end: out_dir changes only once, from one complete build
    # to the next, whatever other runs are doing (see the module docstring).
    # An interrupted build leaves out_dir as it was.
    with _staging(out_dir) as stage:
        if bundle is not None:
            (stage / BUNDLE_NAME).write_bytes(bundle)
        proc = _run_container(
            "build", options, digest, argv, inputs=inputs,
            outputs=_BUILD_OUTPUTS, out_dir=stage,
        )
        bit = stage / "design.bit"
        summary = build_summary(stage, platform)
        log = proc.stdout + proc.stderr
        if summary:
            log += ("\n" if log and not log.endswith("\n") else "") + summary + "\n"
        (stage / "build.log").write_text(log)
        if proc.returncode != 0 or not bit.exists():
            # The failed build's logs replace the previous build: out_dir
            # shows the last build's outcome, and offers nothing to reuse.
            bit.unlink(missing_ok=True)
            _publish(out_dir, stage)
            tail = (proc.stderr or proc.stdout).strip()[-2000:]
            hint = ""
            if "build_gateware timed out" in log:
                hint = (
                    f"\nThe gateware stage hit its {timeout}s limit. Allow more "
                    "time with App(..., build_timeout=SECONDS), "
                    "mrg run --local --build-timeout SECONDS, or $MRG_BUILD_TIMEOUT."
                )
            raise LocalBuildError(
                f"local build failed (rc={proc.returncode}); full log in "
                f"{out_dir / 'build.log'}\n{tail}{hint}"
            )

        bit_data = bit.read_bytes()
        manifest: dict = {"target": "ecp5"}
        if slot_id is not None:
            manifest["slot_id"] = slot_id
        manifest.update(
            bitstream_sha256=_sha256(bit_data),
            image_digest=digest,
            sys_clk_freq=clk,
            built_at=_utc_now(),
        )
        if (rev := _source_revision(design.parent)) is not None:
            manifest["source_revision"] = rev
        # Only with the counter asked for: a server from before these manifest
        # fields refuses unknown ones, and a plain build has no use for them.
        if solve_cycle_counter:
            reported = _pipeline_report(stage)
            hz = reported.get("design_clock_hz")
            if isinstance(hz, int | float) and not isinstance(hz, bool) and hz > 0:
                manifest["design_clock_hz"] = float(hz)
            manifest["solve_cycle_counter"] = (
                reported.get("solve_cycle_counter") is True
            )
        (stage / "manifest.json").write_text(_manifest_text(manifest, sources))
        record = _cache_record(
            key, manifest["bitstream_sha256"], started_at,
            len(log.encode()),
        )
        _publish(out_dir, stage, record=record)
    return LocalBitstream(
        path=out_dir / "design.bit", manifest=manifest, summary=summary,
        sources=sources, started_at=started_at, data=bit_data, log=log,
    )


# -- reusing a previous build ------------------------------------------------------

#: The record of a finished build's inputs, in ``out_dir``. Written last, only
#: after a successful build (``_publish``); ``clear_outputs`` deletes it first.
CACHE_NAME = "build-cache.json"
#: Part of every cache key. Bump it when a change to this SDK changes the
#: bitstream a build makes in a way the key's other inputs don't capture (the
#: in-container scripts, ``_BUILD_SCRIPT`` and ``_LAUNCH``, are hashed in
#: already), or changes what a reused build must provide.
CACHE_VERSION = 1


def _script_version() -> str:
    return _sha256((_LAUNCH + "\0" + _BUILD_SCRIPT).encode())


def bundle_members(bundle: bytes) -> list[dict]:
    """Every file in a source bundle with its sha256, ``mrg-project.json``
    (entrypoint, Verilog sources) included, sorted by path. Unlike the zip's
    own bytes, this doesn't change with file times."""
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        return sorted(
            (
                {"path": info.filename, "sha256": _sha256(archive.read(info))}
                for info in archive.infolist()
            ),
            key=lambda entry: entry["path"],
        )


def build_inputs(
    design: str | Path,
    *,
    bundle: bytes | None = None,
    slot_id: int | None = None,
    sys_clk_freq: int | None = None,
    timing_target_mhz: float | None = None,
    top: str | None = None,
    image: str,
    solve_cycle_counter: bool = False,
    platform: str,
) -> dict:
    """Everything that decides the bitstream ``build_bitstream`` makes.

    The sources (the single design file, or every file in the bundle,
    ``mrg-project.json`` included, by sha256), the image digest (its
    toolchain, pipeline and identity placeholder), the Docker platform, the
    build slot (None for a flash-time-identity build, which fits every board),
    the clock, timing target, top module and solve-cycle counter, the
    in-container build script and ``CACHE_VERSION``. Not the gateware time
    limit or memory ceiling, which decide only whether a build finishes, nor
    peripherals, which only pick the board.
    """
    if bundle is not None:
        sources = {"bundle": bundle_members(bundle)}
    else:
        path = Path(design)
        sources = {"file": {"path": path.name, "sha256": _sha256(path.read_bytes())}}
    return {
        "cache_version": CACHE_VERSION,
        "build_script": _script_version(),
        **sources,
        "image_digest": image,
        "platform": platform,
        "slot_id": slot_id,
        "sys_clk_freq": int(sys_clk_freq or DEFAULT_SYS_CLK_FREQ),
        "timing_target_mhz": float(timing_target_mhz) if timing_target_mhz else None,
        "top": top or None,
        "solve_cycle_counter": bool(solve_cycle_counter),
    }


def cache_key(inputs: dict) -> str:
    """sha256 of ``inputs`` (``build_inputs``) as canonical JSON."""
    text = json.dumps(inputs, sort_keys=True, separators=(",", ":"))
    return _sha256(text.encode())


def _cache_record(
    key: str, bitstream_sha256: str, started_at: str, build_log_bytes: int
) -> dict:
    """The cache record ``_publish`` writes last into ``out_dir``."""
    return {
        "cache_version": CACHE_VERSION,
        "key": key,
        "bitstream_sha256": bitstream_sha256,
        "started_at": started_at,
        # The build's own log; an older SDK's slot patch appended to it, and
        # a reuse leaves that part out.
        "build_log_bytes": build_log_bytes,
    }


def _read_json(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _reusable(out_dir: Path, key: str, platform: str) -> LocalBitstream | None:
    """The finished build in ``out_dir`` if its inputs had cache key ``key``
    and its files are intact (``design.bit``'s sha256 is the one both the
    record and ``manifest.json`` name); else None (then build as usual).

    Read under ``out_dir``'s lock, so never while a build is publishing
    there; the result carries the bitstream's bytes as checked."""
    if not (out_dir / CACHE_NAME).is_file():
        return None
    with _locked(out_dir / LOCK_NAME):
        record = _read_json(out_dir / CACHE_NAME)
        if (
            record is None
            or record.get("cache_version") != CACHE_VERSION
            or record.get("key") != key
        ):
            return None
        on_disk = _read_json(out_dir / "manifest.json")
        if on_disk is None:
            return None
        bit = out_dir / "design.bit"
        try:
            data = bit.read_bytes()
        except OSError:
            return None
        recorded = record.get("bitstream_sha256")
        if not _sha256(data) == recorded == on_disk.get("bitstream_sha256"):
            return None
        sources = on_disk.pop("sources", [])
        manifest = on_disk
        # What a slot patch of the last run left: the next one writes its own.
        for pattern in ("design.slot*.bit", "manifest.slot*.json", "identity_*.hex"):
            for path in out_dir.glob(pattern):
                if path.is_file():
                    path.unlink()
        try:
            log_bytes = (out_dir / "build.log").read_bytes()
        except OSError:
            log_bytes = b""
        size = record.get("build_log_bytes")
        if isinstance(size, int) and len(log_bytes) > size:
            # An older SDK's slot patch appended its output to build.log.
            log_bytes = log_bytes[:size]
            with open(out_dir / "build.log", "r+b") as f:
                f.truncate(size)
        summary = build_summary(out_dir, platform)
    return LocalBitstream(
        path=bit, manifest=manifest, summary=summary,
        sources=sources if isinstance(sources, list) else [],
        started_at=record.get("started_at"), reused=True,
        data=data, log=log_bytes.decode(errors="replace"),
    )


def find_reusable(
    design: str | Path,
    *,
    out_dir: str | Path,
    image: str,
    slot_id: int | None = None,
    sys_clk_freq: int | None = None,
    timing_target_mhz: float | None = None,
    top: str | None = None,
    solve_cycle_counter: bool = False,
    platform: str | None = None,
    bundle: bytes | None = None,
) -> LocalBitstream | None:
    """A finished build in ``out_dir`` that ``build_bitstream`` with these
    arguments would make again, or None.

    Its inputs (``build_inputs``) must match exactly, and ``design.bit``,
    ``manifest.json`` and the cache record must be intact, with the
    bitstream's sha256 the one recorded. The result carries the manifest,
    sources and start time of that build, as uploaded after a fresh build.
    It also removes a previous slot patch's files (``design.slot*.bit``, ...).
    """
    design = Path(design).resolve()
    platform = _docker.build_platform(platform)
    key = cache_key(build_inputs(
        design, bundle=bundle, slot_id=slot_id, sys_clk_freq=sys_clk_freq,
        timing_target_mhz=timing_target_mhz, top=top, image=image,
        solve_cycle_counter=solve_cycle_counter, platform=platform,
    ))
    return _reusable(Path(out_dir).resolve(), key, platform)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bundle_sources(bundle: bytes) -> list[dict]:
    """The files in a source bundle, in bundle order, with their sha256.

    Paths are as in the bundle (relative to its root); the bundle's own
    ``mrg-project.json`` is left out.
    """
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        return [
            {"path": info.filename, "sha256": _sha256(archive.read(info))}
            for info in archive.infolist()
            if info.filename != "mrg-project.json"
        ]


def _manifest_text(manifest: dict, sources: list) -> str:
    """``manifest.json``: the upload manifest plus the build's sources."""
    on_disk = {**manifest, **({"sources": sources} if sources else {})}
    return json.dumps(on_disk, indent=2) + "\n"



#: What a build (and a slot patch) writes into ``out_dir``. Cleared before
#: each build so a reused folder never mixes two builds' files.
_OUTPUT_GLOBS = (
    CACHE_NAME, CACHE_NAME + ".tmp",
    "design.bit", "design.slot*.bit", "manifest.json", "manifest.slot*.json",
    "build.log", "litex.log", "stage_timeline.jsonl", "result.json",
    "identity_placeholder.hex", "identity_*.hex", "project.zip",
)


def clear_outputs(out_dir: Path) -> None:
    """Delete a previous build's files from ``out_dir``; leaves anything else."""
    for pattern in _OUTPUT_GLOBS:
        for path in Path(out_dir).glob(pattern):
            if path.is_file():
                path.unlink()


def _pipeline_report(out_dir: Path) -> dict:
    """What the image's pipeline said about the build (``result.json``).

    Empty for an image from before these fields, or if the file is unreadable.
    """
    try:
        doc = json.loads((out_dir / "result.json").read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


# -- build summary -----------------------------------------------------------------

_UTIL_RE = re.compile(r"^Info:\s+(\w+):\s+(\d+)/\s*(\d+)\s+(\d+)%")
_FMAX_RE = re.compile(
    r"^Info: Max frequency for clock\s+'([^']+)':\s+([\d.]+) MHz "
    r"\((\w+) at ([\d.]+) MHz\)"
)


def _clock_name(raw: str) -> str:
    return raw.replace("$glbnet$", "").replace("$TRELLIS_IO_IN", "")


def _last_block(lines: list[str], pattern: re.Pattern) -> list[re.Match]:
    """Matches of ``pattern`` in the last run of consecutive matching lines."""
    block: list[re.Match] = []
    current: list[re.Match] = []
    for line in lines:
        m = pattern.match(line)
        if m:
            current.append(m)
        elif current:
            block, current = current, []
    return current or block


def _fmt_seconds(s: float) -> str:
    return f"{s:.0f}s" if s < 90 else f"{int(s // 60)}m{int(s % 60):02d}s"


def _stage_times(timeline: str) -> list[tuple[str, float]]:
    """(stage, seconds) for each finished stage in a stage_timeline.jsonl."""
    started: dict[str, float] = {}
    out: list[tuple[str, float]] = []
    for line in timeline.splitlines():
        try:
            ev = json.loads(line)
            stage, event, at = ev["stage"], ev["event"], float(ev["at"])
        except (ValueError, KeyError, TypeError):
            continue
        if event == "started":
            started[stage] = at
        elif event == "finished" and stage in started:
            out.append((stage, at - started.pop(stage)))
    return out


def summarize_build(
    litex_log: str, timeline: str = "", platform: str | None = None
) -> str:
    """Timing and utilisation summary from a build's nextpnr log and timeline.

    Uses the *last* utilisation and Fmax reports in the log -- nextpnr prints
    a pre-route estimate first and the post-route result last. Lists only the
    resources the design uses. Returns "" when the log has neither report.
    """
    lines = litex_log.splitlines()
    fmax = _last_block(lines, _FMAX_RE)
    util = [m for m in _last_block(lines, _UTIL_RE) if int(m[2]) > 0]
    if not (fmax or util):
        return ""
    parts = ["Build summary:", f"  target: {FPGA_PART_DESCRIPTION}"]
    if platform:
        parts.append(f"  platform: {_docker.platform_label(platform)}")
    # Pipeline stages are top-level names; the tool shims time the tools
    # inside a stage as "<stage>/<tool>".
    times = _stage_times(timeline)
    stages = [(name, t) for name, t in times if "/" not in name]
    # A tool can run more than once in a stage (some gateware builds run a
    # sub-second yosys before synthesis, which read as "yosys 0s, yosys 22s"):
    # one entry per tool, the runs' total, in order of first run.
    tools: dict[str, float] = {}
    for name, t in times:
        if "/" in name:
            tool = name.split("/", 1)[1]
            tools[tool] = tools.get(tool, 0.0) + t
    if stages:
        total = sum(t for _, t in stages)
        parts.append(
            "  stages: "
            + ", ".join(f"{name} {_fmt_seconds(t)}" for name, t in stages)
            + f" (total {_fmt_seconds(total)})"
        )
    if tools:
        parts.append(
            "  tools: "
            + ", ".join(f"{name} {_fmt_seconds(t)}" for name, t in tools.items())
        )
    if fmax:
        parts.append("  timing:")
        parts += [
            f"    {_clock_name(m[1])}: {m[2]} MHz ({m[3]} at {m[4]} MHz)"
            for m in fmax
        ]
    if util:
        parts.append("  utilisation:")
        parts += [f"    {m[1]}: {m[2]}/{m[3]} ({m[4]}%)" for m in util]
    return "\n".join(parts)


def build_summary(out_dir: Path, platform: str | None = None) -> str:
    """``summarize_build`` over the logs a build copied into ``out_dir``."""
    log = out_dir / "litex.log"
    if not log.exists():
        return ""
    timeline = out_dir / "stage_timeline.jsonl"
    return summarize_build(
        log.read_text(errors="replace"),
        timeline.read_text(errors="replace") if timeline.exists() else "",
        platform,
    )
