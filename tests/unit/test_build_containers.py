"""Local builds share no folder with the host: create, copy in, start, copy
out, remove (``_local_bitstream._run_container``)."""

import shutil
import subprocess

import pytest
from fake_containers import Containers

from manhattan_reasoning_gym import _local_bitstream

BIT = b"\x00bitstream\xff"
LITEX_LOG = "Info: Max frequency for clock 'sys_clk': 75.00 MHz (PASS at 50.00 MHz)\n"


def _docker(monkeypatch, on_start, *, fail_on=None):
    """Fake ``docker``/``git``; ``fail_on`` = (argv prefix, rc, stderr)."""
    containers = Containers(on_start)

    def run(cmd, capture_output=True, text=False, **kw):
        if cmd[:2] == ["git", "-C"]:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if fail_on and cmd[: len(fail_on[0])] == fail_on[0]:
            containers.calls.append(list(cmd))
            err = fail_on[2]
            out, err = ("", err) if text else (b"", err.encode())
            return subprocess.CompletedProcess(cmd, fail_on[1], out, err)
        answer = containers.handle(cmd, text=text, **kw)
        if answer is None:
            raise AssertionError(cmd)
        return answer

    monkeypatch.setattr(_local_bitstream.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(_local_bitstream.subprocess, "run", run)
    return containers


def _ok(c):
    (c.output / "litex.log").write_text(LITEX_LOG)
    (c.output / "stage_timeline.jsonl").write_text("")
    (c.output / "design.bit").write_bytes(BIT)
    (c.output / "result.json").write_text("{}")
    (c.output / "stray.tmp").write_text("not an output")
    return 0, "ok", ""


@pytest.fixture
def design(tmp_path):
    path = tmp_path / "design.py"
    path.write_text("# design\n")
    return path


def _build(design, out, **kw):
    return _local_bitstream.build_bitstream(
        design, out_dir=out, image="sha256:img", platform="linux/amd64", **kw
    )


def _steps(containers):
    return [cmd[1] for cmd in containers.calls]


def test_a_build_creates_copies_in_starts_copies_out_and_removes(
    monkeypatch, design, tmp_path
):
    containers = _docker(monkeypatch, _ok)
    out = tmp_path / "out"
    built = _build(design, out)

    (c,) = containers.created
    assert c.name.startswith("mrg-local-build-")
    assert containers.calls == [
        ["docker", "create", "--name", c.name, *c.create[4:]],
        ["docker", "cp", "-", f"{c.name}:/"],
        ["docker", "start", "-a", c.name],
        ["docker", "cp", f"{c.name}:/output", "-"],
        ["docker", "rm", "-f", c.name],
    ]
    create = c.create
    assert "-v" not in create and "--mount" not in create and "--rm" not in create
    assert c.option("--platform") == ["linux/amd64"]
    assert "--network=none" in create and "sha256:img" in create
    assert c.option("--entrypoint") == ["/bin/sh"]
    assert c.copied_in == {"/design/design.py": b"# design\n"}
    assert not containers.live
    assert built.path == (out / "design.bit").resolve()
    assert built.path.read_bytes() == BIT
    for name in ("litex.log", "stage_timeline.jsonl", "result.json", "manifest.json"):
        assert (out / name).exists()
    assert not (out / "stray.tmp").exists()  # only the build's outputs come back
    assert "75.00 MHz" in built.summary


def test_a_bundle_is_copied_into_output(monkeypatch, tmp_path):
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mrg-project.json", "{}")
        z.writestr("top.v", "module top; endmodule\n")
    bundle = buf.getvalue()
    top = tmp_path / "top.v"
    top.write_text("module top; endmodule\n")
    containers = _docker(monkeypatch, _ok)
    _build(top, tmp_path / "out", bundle=bundle)
    c = containers.last
    assert c.copied_in == {"/output/project.zip": bundle}
    assert c.argv[3] == "/output/project.zip"
    # The input stays in the container; the host copy is the SDK's own.
    assert (tmp_path / "out" / "project.zip").read_bytes() == bundle


def test_every_container_gets_its_own_name(monkeypatch, design, tmp_path):
    containers = _docker(monkeypatch, _ok)
    _build(design, tmp_path / "a")
    _build(design, tmp_path / "b")
    first, second = (c.name for c in containers.created)
    assert first != second


def test_a_failed_build_brings_back_its_logs_and_removes_the_container(
    monkeypatch, design, tmp_path
):
    def fail(c):
        (c.output / "litex.log").write_text("ERROR: nextpnr gave up\n")
        (c.output / "stage_timeline.jsonl").write_text("")
        return 1, "", "Build failed at build_gateware: nextpnr exited 1"

    containers = _docker(monkeypatch, fail)
    out = tmp_path / "out"
    with pytest.raises(_local_bitstream.LocalBuildError, match="nextpnr exited 1"):
        _build(design, out)
    assert _steps(containers) == ["create", "cp", "start", "cp", "rm"]
    assert not containers.live
    assert (out / "litex.log").read_text() == "ERROR: nextpnr gave up\n"
    assert (out / "stage_timeline.jsonl").exists()
    assert not (out / "design.bit").exists()
    assert "nextpnr exited 1" in (out / "build.log").read_text()


def test_an_interrupted_build_still_removes_the_container(
    monkeypatch, design, tmp_path
):
    def interrupted(c):
        raise KeyboardInterrupt

    containers = _docker(monkeypatch, interrupted)
    with pytest.raises(KeyboardInterrupt):
        _build(design, tmp_path / "out")
    assert _steps(containers) == ["create", "cp", "start", "rm"]
    assert containers.calls[-1] == ["docker", "rm", "-f", containers.last.name]
    assert not containers.live


def test_a_failed_create_is_a_build_error_and_still_cleans_up(
    monkeypatch, design, tmp_path
):
    containers = _docker(
        monkeypatch, _ok,
        fail_on=(["docker", "create"], 125, "Error: no space left on device"),
    )
    with pytest.raises(_local_bitstream.LocalBuildError, match="no space left"):
        _build(design, tmp_path / "out")
    # A create that failed half-way may have left a container of that name.
    assert _steps(containers) == ["create", "rm"]


def test_a_failed_copy_in_is_a_build_error(monkeypatch, design, tmp_path):
    containers = _docker(
        monkeypatch, _ok, fail_on=(["docker", "cp", "-"], 1, "daemon went away")
    )
    with pytest.raises(_local_bitstream.LocalBuildError, match="daemon went away"):
        _build(design, tmp_path / "out")
    assert _steps(containers) == ["create", "cp", "rm"]
    assert not containers.last.started and not containers.live


def test_a_failed_copy_out_says_so(monkeypatch, design, tmp_path):
    containers = Containers(_ok)

    def run(cmd, capture_output=True, text=False, **kw):
        if cmd[:2] == ["git", "-C"]:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if cmd[:2] == ["docker", "cp"] and cmd[-1] == "-":
            containers.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, b"", b"copy refused")
        return containers.handle(cmd, text=text, **kw)

    monkeypatch.setattr(_local_bitstream.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(_local_bitstream.subprocess, "run", run)
    with pytest.raises(_local_bitstream.LocalBuildError) as exc:
        _build(design, tmp_path / "out")
    assert "could not copy the results out of the container: copy refused" in str(
        exc.value
    )
    assert not containers.live


def test_the_build_folder_replaced_mid_build_gets_the_results(
    monkeypatch, design, tmp_path
):
    """What a bind mount got wrong: the container kept writing to the old
    folder and failed (``FileNotFoundError: /output/...``)."""
    out = tmp_path / "out"

    def replace_folder_then_build(c):
        shutil.rmtree(out)
        out.mkdir()
        return _ok(c)

    _docker(monkeypatch, replace_folder_then_build)
    built = _build(design, out)
    assert (out / "design.bit").read_bytes() == BIT
    assert (out / "manifest.json").exists() and (out / "build.log").exists()
    assert built.path.read_bytes() == BIT


def test_a_build_folder_removed_mid_build_is_made_again(
    monkeypatch, design, tmp_path
):
    out = tmp_path / "out"

    def remove_folder_then_build(c):
        shutil.rmtree(out)
        return _ok(c)

    _docker(monkeypatch, remove_folder_then_build)
    _build(design, out)
    assert (out / "design.bit").read_bytes() == BIT


def test_reuse_runs_no_container(monkeypatch, design, tmp_path):
    containers = _docker(monkeypatch, _ok)
    out = tmp_path / "out"
    _build(design, out, reuse=True)
    before = len(containers.calls)
    again = _build(design, out, reuse=True)
    assert again.reused and len(containers.calls) == before


def test_the_input_tar_makes_output_writable_for_any_user():
    import io
    import tarfile

    data = _local_bitstream._input_tar({"/design/d.py": b"x"})
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert members["output"].isdir() and members["output"].mode == 0o777
    assert members["design"].isdir()
    assert tar and members["design/d.py"].size == 1
