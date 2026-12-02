"""Multi-file local builds (issue #49): same files, same limits, same errors
as a cloud build, through `mrg run --local`.

No Docker or network: the cloud submit's POST and the local build's Docker
steps are faked; the source selection (discover + source_bundle) is real.
"""

from __future__ import annotations

import io
import os
import sys
import zipfile
from pathlib import Path

import pytest

from manhattan_reasoning_gym import _app, _cli, _client, _docker, _local_bitstream

PLACEHOLDER = [7] * _local_bitstream.IDENTITY_WORDS


class _Stop(Exception):
    """Raised by the faked build once it has seen its inputs."""


def _entries(bundle: bytes | None) -> dict[str, bytes] | None:
    """A bundle's files; None for a single-file design (no bundle)."""
    if bundle is None:
        return None
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


# --- projects -------------------------------------------------------------------


def _amaranth_sibling(root: Path) -> Path:
    """design.py importing a sibling module and a package; plus an unrelated
    file that must not be selected."""
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "consts.py").write_text("WIDTH = 18\n")
    (root / "solver.py").write_text("from pkg.consts import WIDTH\n")
    (root / "notes.py").write_text("SECRET = 1\n")  # not imported
    design = root / "design.py"
    design.write_text(
        "from amaranth.hdl import Elaboratable\n"
        "import solver\n"
        "from pkg.consts import WIDTH\n"
    )
    return design


def _verilog_project(root: Path) -> Path:
    """proj/rtl/top.v using a module and a header that live outside its folder."""
    (root / "proj" / "rtl").mkdir(parents=True)
    (root / "proj" / "lib").mkdir()
    (root / "proj" / "include").mkdir()
    (root / "proj" / "lib" / "child.v").write_text(
        '`include "values.vh"\nmodule child(); endmodule\n'
    )
    (root / "proj" / "include" / "values.vh").write_text("`define V 1\n")
    top = root / "proj" / "rtl" / "top.v"
    top.write_text("module top(); child u(); endmodule\n")
    return top


# --- the two paths ----------------------------------------------------------------


def _cloud_bundle(monkeypatch, design, **kw) -> bytes | None:
    """What a cloud submit uploads for this project (None: the raw file)."""
    sent = {}

    def post(url, headers, files, data, timeout):
        upload = files["file"]
        sent["bundle"] = upload[1] if isinstance(upload, tuple) else None
        raise _Stop

    monkeypatch.setattr(_client.requests, "post", post)
    with pytest.raises(_Stop):
        _client.submit(str(design), "key", "https://api.example", **kw)
    return sent["bundle"]


def _fake_local_docker(monkeypatch, seen):
    monkeypatch.setattr(
        _docker, "resolve_build_platform", lambda image, o: ("linux/amd64", None)
    )
    monkeypatch.setattr(_local_bitstream, "resolve_image", lambda **k: "sha256:i")
    monkeypatch.setattr(_local_bitstream, "supports_bundles", lambda i, p: True)
    monkeypatch.setattr(
        _local_bitstream, "identity_placeholder", lambda i, p: PLACEHOLDER
    )

    def build(design, **kw):
        seen.update(design=design, **kw)
        raise _Stop

    monkeypatch.setattr(_local_bitstream, "build_bitstream", build)


def _local_bundle(monkeypatch, design, **kw) -> bytes:
    """What a local build hands the pipeline for this project."""
    seen = {}
    _fake_local_docker(monkeypatch, seen)
    app = _app.App("t", design=str(design), api_key="key", local=True, **kw)
    try:
        with pytest.raises(_Stop):
            app._program()
    finally:
        _app._registry.remove(app)
    return seen["bundle"]


# --- same files -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("make", "kw"),
    [
        (_amaranth_sibling, {}),
        (_verilog_project, {}),  # rtl/ alone: one file both ways
        (_verilog_project, {"include_dir": ".."}),
        (_verilog_project, {"include_dir": "..",
                            "sources": ["lib/child.v", "include/values.vh"]}),
    ],
)
def test_local_and_cloud_select_the_same_files(monkeypatch, tmp_path, make, kw):
    design = make(tmp_path)
    cloud = _cloud_bundle(monkeypatch, design, **kw)
    local = _local_bundle(monkeypatch, design, **kw)
    # Same entries, same bytes, same mrg-project.json (zip timestamps aside).
    assert _entries(local) == _entries(cloud)
    assert "notes.py" not in (_entries(local) or {})


def test_sibling_import_selection(monkeypatch, tmp_path):
    files = _entries(_local_bundle(monkeypatch, _amaranth_sibling(tmp_path)))
    assert sorted(files) == [
        "design.py", "mrg-project.json", "pkg/__init__.py", "pkg/consts.py",
        "solver.py",
    ]


# --- same errors ------------------------------------------------------------------


def _both_errors(monkeypatch, design, **kw):
    """The exception a cloud submit raises and the one a local build raises."""
    monkeypatch.setattr(
        _client.requests, "post", lambda *a, **k: pytest.fail("uploaded")
    )
    with pytest.raises(Exception) as cloud:
        _client.submit(str(design), "key", "https://api.example", **kw)
    seen = {}
    _fake_local_docker(monkeypatch, seen)
    app = _app.App("t", design=str(design), api_key="key", local=True, **kw)
    try:
        with pytest.raises(Exception) as local:
            app._program()
    finally:
        _app._registry.remove(app)
    assert "design" not in seen  # refused before any build
    return cloud.value, local.value


def _missing_source(root):
    top = root / "top.v"
    top.write_text("module top(); endmodule\n")
    return top, {"sources": ["nope.v"]}, "Missing source file"


def _escaping(root):
    (root / "outside.v").write_text("module child(); endmodule\n")
    (root / "proj").mkdir()
    top = root / "proj" / "top.v"
    top.write_text("module top(); endmodule\n")
    return top, {"sources": ["../outside.v"]}, "relative paths inside the project"


def _over_upload_limit(root):
    # Incompressible data: the zip is over 8 MiB while the files stay under
    # the 16 MiB expanded limit.
    (root / "big.mem").write_bytes(os.urandom(9 * 1024 * 1024))
    top = root / "top.v"
    top.write_text("module top(); endmodule\n")
    return top, {"sources": ["big.mem"]}, "8 MiB upload limit"


def _over_scan_limit(root):
    (root / "huge.mem").write_bytes(b"0" * (17 * 1024 * 1024))
    top = root / "top.v"
    top.write_text("module top(); endmodule\n")
    return top, {"sources": ["huge.mem"]}, "16 MiB"


@pytest.mark.parametrize(
    "make", [_missing_source, _escaping, _over_upload_limit, _over_scan_limit]
)
def test_local_fails_with_the_cloud_error(monkeypatch, tmp_path, make):
    design, kw, text = make(tmp_path)
    cloud, local = _both_errors(monkeypatch, design, **kw)
    assert type(local) is type(cloud)
    assert str(local) == str(cloud)
    assert text in str(local)


# --- through `mrg run --local` ----------------------------------------------------


def _client_file(root: Path, design: Path) -> Path:
    client = root / "client.py"
    client.write_text(
        "import manhattan_reasoning_gym as mrg\n"
        f"app = mrg.App('cli', design={str(design)!r})\n"
        "@app.local_entrypoint()\n"
        "def main():\n"
        "    pass\n"
    )
    return client


def _mrg_run(monkeypatch, argv) -> dict:
    seen = {}
    _fake_local_docker(monkeypatch, seen)
    monkeypatch.setattr(sys, "argv", ["mrg", "run", *argv, "--api-key", "key"])
    before = list(_app._registry)
    try:
        with pytest.raises(_Stop):
            _cli.main()
    finally:
        _app._registry[:] = before
    return seen


def test_mrg_run_local_sibling_import_design(monkeypatch, tmp_path):
    design = _amaranth_sibling(tmp_path)
    seen = _mrg_run(monkeypatch, [str(_client_file(tmp_path, design)), "--local"])
    assert Path(seen["design"]) == design
    assert "solver.py" in _entries(seen["bundle"])


def test_mrg_run_local_source_and_include_dir(monkeypatch, tmp_path):
    top = _verilog_project(tmp_path)
    seen = _mrg_run(monkeypatch, [
        str(_client_file(tmp_path, top)), "--local", "--include-dir", "..",
        "--source", "lib/child.v", "--source", "include/values.vh",
        "--top", "top",
    ])
    files = _entries(seen["bundle"])
    assert sorted(files) == [
        "include/values.vh", "lib/child.v", "mrg-project.json", "rtl/top.v",
    ]
    assert seen["top"] == "top"
    cloud = _cloud_bundle(
        monkeypatch, top, include_dir="..",
        sources=["lib/child.v", "include/values.vh"],
    )
    assert files == _entries(cloud)
