"""A fake of the ``docker`` CLI's container lifecycle, for local build tests.

``_local_bitstream._run_container`` runs ``docker create``, ``docker cp -
NAME:/`` (a tar of the inputs), ``docker start -a``, ``docker cp
NAME:/output -`` and ``docker rm -f``. ``Containers.handle`` answers those,
keeping each container's filesystem in a temporary folder; ``on_start(c)``
plays the container's run: it reads its inputs from ``c.root`` and writes its
results into ``c.output`` (the container's ``/output``), and returns
``(returncode, stdout, stderr)``.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Container:
    name: str
    #: The ``docker create`` command.
    create: list[str]
    root: Path
    started: bool = False
    #: Files the inputs tar put in the container (container paths).
    copied_in: dict[str, bytes] = field(default_factory=dict)

    @property
    def output(self) -> Path:
        return self.root / "output"

    def option(self, flag: str) -> list[str]:
        """Values of ``flag`` (``-e``, ``--platform``, ...) in ``docker create``."""
        cmd = self.create
        return [cmd[i + 1] for i, part in enumerate(cmd) if part == flag]

    @property
    def argv(self) -> list[str]:
        """What follows the image in ``docker create``: ``-c SCRIPT args...``."""
        return self.create[self.create.index("-c"):]


class Containers:
    def __init__(self, on_start=None):
        self.on_start = on_start or (lambda c: (0, "", ""))
        #: Every container command, in order.
        self.calls: list[list[str]] = []
        self.created: list[Container] = []
        self.live: dict[str, Container] = {}

    @property
    def last(self) -> Container:
        return self.created[-1]

    def handle(self, cmd, input=None, text=False, **_kw):
        """The answer to a container command, or None for any other command."""
        if cmd[:2] not in (
            ["docker", "create"], ["docker", "cp"], ["docker", "start"],
            ["docker", "rm"],
        ):
            return None
        self.calls.append(list(cmd))
        rc, out, err = getattr(self, "_" + cmd[1])(cmd, input)
        if text:
            out = out.decode() if isinstance(out, bytes) else out
            err = err.decode() if isinstance(err, bytes) else err
        else:
            out = out.encode() if isinstance(out, str) else out
            err = err.encode() if isinstance(err, str) else err
        return subprocess.CompletedProcess(cmd, rc, out, err)

    def _create(self, cmd, _input):
        name = cmd[cmd.index("--name") + 1]
        c = Container(name, list(cmd), Path(tempfile.mkdtemp(prefix="fakectr-")))
        self.created.append(c)
        self.live[name] = c
        return 0, name + "\n", ""

    def _cp(self, cmd, data):
        if cmd[2] == "-":
            c = self.live[cmd[3].split(":", 1)[0]]
            with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                for m in tar.getmembers():
                    if m.isfile():
                        c.copied_in["/" + m.name] = tar.extractfile(m).read()
                tar.extractall(c.root, filter="data")
            return 0, b"", b""
        name, path = cmd[2].split(":", 1)
        c = self.live[name]
        src = c.root / path.strip("/")
        if not src.exists():
            return 1, b"", f"Could not find the file {path} in container {name}"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            tar.add(src, arcname=src.name)
        return 0, buf.getvalue(), b""

    def _start(self, cmd, _input):
        c = self.live[cmd[-1]]
        c.started = True
        return self.on_start(c)

    def _rm(self, cmd, _input):
        c = self.live.pop(cmd[-1], None)
        if c is not None:
            shutil.rmtree(c.root, ignore_errors=True)
        return 0, "", ""
