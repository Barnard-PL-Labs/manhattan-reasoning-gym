"""Local-build usability: pull progress, emulation note, output folder, part.

No Docker is run: subprocess is faked.
"""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys

import pytest

from manhattan_reasoning_gym import (
    _app,
    _cli,
    _docker,
    _local_bitstream,
    _local_build,
    _progress,
)
from manhattan_reasoning_gym._report import FPGA_PART, BuildReport

IMAGE = "ghcr.io/manhattanreasoning/mrg-sandbox:latest"

UP_TO_DATE = [
    "latest: Pulling from manhattanreasoning/mrg-sandbox\n",
    "Digest: sha256:6ecaf8ad1b02\n",
    f"Status: Image is up to date for {IMAGE}\n",
    f"{IMAGE}\n",
]
DOWNLOADING = [
    "latest: Pulling from manhattanreasoning/mrg-sandbox\n",
    "2f990bb0b794: Pulling fs layer\n",
    "0368e22f8728: Pulling fs layer\n",
    "2f990bb0b794: Download complete\n",
    "2f990bb0b794: Pull complete\n",
    "0368e22f8728: Pull complete\n",
    "Digest: sha256:6ecaf8ad1b02\n",
    f"Status: Downloaded newer image for {IMAGE}\n",
]


class _FakePopen:
    def __init__(self, lines, rc=0):
        self.stdout = iter(lines)
        self._rc = rc

    def wait(self):
        return self._rc

    def kill(self):
        pass


def _fake_popen(monkeypatch, lines, rc=0):
    seen = []

    def popen(cmd, **kw):
        seen.append(cmd)
        return _FakePopen(lines, rc)

    monkeypatch.setattr(_docker.subprocess, "Popen", popen)
    return seen


def _fake_run(monkeypatch, answers):
    """subprocess.run answering by command prefix (tuple -> (rc, stdout))."""
    seen = []

    def run(cmd, capture_output=True, text=True, timeout=None):
        seen.append(cmd)
        for prefix, (rc, out) in answers.items():
            if tuple(cmd[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(cmd, rc, out, "")
        raise AssertionError(cmd)

    monkeypatch.setattr(_docker.subprocess, "run", run)
    return seen


# -- pull progress ---------------------------------------------------------------


def test_a_current_image_pulls_silently(monkeypatch):
    seen = _fake_popen(monkeypatch, UP_TO_DATE)
    monkeypatch.setattr(
        _docker, "download_size", lambda *a: pytest.fail("no size lookup")
    )
    out = io.StringIO()
    proc = _docker.pull_image(IMAGE, platform="linux/amd64", stream=out)
    assert proc.returncode == 0
    assert out.getvalue() == ""
    assert seen == [["docker", "pull", "--platform", "linux/amd64", IMAGE]]


def test_a_download_names_the_image_and_its_size(monkeypatch):
    _fake_popen(monkeypatch, DOWNLOADING)
    sizes = []
    monkeypatch.setattr(
        _docker, "download_size",
        lambda image, arch: sizes.append((image, arch)) or 1_655_770_062,
    )
    out = io.StringIO()
    proc = _docker.pull_image(IMAGE, platform="linux/amd64", stream=out)
    text = out.getvalue()
    assert proc.returncode == 0
    assert sizes == [(IMAGE, "amd64")]
    assert f"pulling the build image {IMAGE} (~1.7 GB compressed)" in text
    assert "pulled" in text.splitlines()[-1]
    assert "\r" not in text  # not a TTY: no live line


def test_a_failed_pull_returns_its_output(monkeypatch):
    _fake_popen(monkeypatch, ["Error response from daemon: denied\n"], rc=1)
    out = io.StringIO()
    proc = _docker.pull_image(IMAGE, stream=out)
    assert proc.returncode == 1 and "denied" in proc.stdout
    assert out.getvalue() == ""


def test_the_live_pull_line_counts_layers():
    out = io.StringIO()
    bar = _progress.PullProgress(IMAGE, None, stream=out)
    bar.color = True
    bar.update(3, 11)
    bar.finish()
    text = out.getvalue()
    assert "3/11 layers" in text and "\r" in text
    assert "compressed)" not in text  # size unknown: not guessed


def test_download_size_follows_the_index_to_the_platform_manifest(monkeypatch):
    index = {"manifests": [
        {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
        {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
    ]}
    amd = {"layers": [{"size": 1_000}, {"size": 2_000}]}
    seen = _fake_run(monkeypatch, {
        ("docker", "manifest", "inspect", "reg:5000/a/b:tag"): (0, json.dumps(index)),
        ("docker", "manifest", "inspect", "reg:5000/a/b@sha256:amd"): (
            0, json.dumps(amd),
        ),
    })
    assert _docker.download_size("reg:5000/a/b:tag", "amd64") == 3_000
    assert len(seen) == 2


def test_download_size_is_none_when_the_registry_says_nothing(monkeypatch):
    _fake_run(monkeypatch, {("docker", "manifest"): (1, "")})
    assert _docker.download_size(IMAGE, "amd64") is None


# -- emulation -------------------------------------------------------------------


@pytest.mark.parametrize("server_arch", ["arm64", "aarch64"])
def test_amd64_on_arm_is_emulated(monkeypatch, server_arch):
    _fake_run(monkeypatch, {("docker", "version"): (0, server_arch + "\n")})
    note = _docker.emulation_note("amd64")
    assert "emulation" in note and "slow" in note and "arm64" in note
    assert "\n" not in note


def test_native_or_unknown_is_not_emulated(monkeypatch):
    _fake_run(monkeypatch, {("docker", "version"): (0, "x86_64\n")})
    assert _docker.emulation_note("amd64") is None
    _fake_run(monkeypatch, {("docker", "version"): (1, "")})
    assert _docker.emulation_note("amd64") is None
    assert _docker.emulation_note(None) is None


def test_image_arch_from_the_classic_store(monkeypatch):
    _fake_run(monkeypatch, {("docker", "image", "inspect"): (0, "amd64\n")})
    assert _docker.image_arch(IMAGE) == "amd64"


def test_image_arch_from_the_containerd_store(monkeypatch):
    native = ("docker", "image", "inspect", "--format", "{{.Architecture}}",
              "--platform", "linux/arm64")
    _fake_run(monkeypatch, {
        native: (0, "arm64\n"),
        ("docker", "image", "inspect"): (0, "\n"),
        ("docker", "version"): (0, "arm64\n"),
    })
    assert _docker.image_arch(IMAGE) == "arm64"
    _fake_run(monkeypatch, {
        native: (0, "\n"),
        ("docker", "image", "inspect"): (0, "\n"),
        ("docker", "version"): (0, "arm64\n"),
    })
    assert _docker.image_arch(IMAGE) == "foreign"


def test_the_local_bitstream_note_is_about_amd64(monkeypatch):
    asked = []
    monkeypatch.setattr(
        _docker, "emulation_note", lambda arch: asked.append(arch) or "slow"
    )
    assert _local_bitstream.emulation_note() == "slow"
    assert asked == ["amd64"]


# -- mrg synth / pnr in Docker ---------------------------------------------------


@pytest.mark.parametrize("present", [True, False])
def test_synth_pulls_only_a_missing_image_and_notes_on_stderr(
    monkeypatch, capsys, present
):
    pulls = []
    monkeypatch.setattr(_docker, "image_present", lambda image: present)
    monkeypatch.setattr(
        _docker, "pull_image",
        lambda image, **kw: pulls.append((image, kw)),
    )
    monkeypatch.setattr(_docker, "image_arch", lambda image: "amd64")
    monkeypatch.setattr(_docker, "emulation_note", lambda arch: "it will be slow")
    monkeypatch.delenv("MRG_SANDBOX_IMAGE", raising=False)
    _local_build._prepare_image(IMAGE)
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout is the JSON report's
    assert "it will be slow" in captured.err
    if present:
        assert pulls == []
    else:
        assert pulls == [(IMAGE, {"stream": sys.stderr})]


# -- output folder ---------------------------------------------------------------


@pytest.fixture
def app(tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    a = _app.App("my design/v2", design=str(design), api_key="k", local=True)
    yield a
    _app._registry.remove(a)


def test_the_default_output_folder_is_build_slash_app_name(
    monkeypatch, tmp_path, app
):
    monkeypatch.delenv("MRG_BUILD_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert app.local_build_dir() == (tmp_path / "build" / "my_design_v2").resolve()


def test_the_output_folder_can_be_overridden(monkeypatch, tmp_path, app):
    monkeypatch.setenv("MRG_BUILD_DIR", str(tmp_path / "env"))
    assert app.local_build_dir() == (tmp_path / "env").resolve()
    app.build_dir = tmp_path / "arg"
    assert app.local_build_dir() == (tmp_path / "arg").resolve()


def test_a_local_build_writes_there_and_prints_the_paths(
    monkeypatch, tmp_path, app, capsys
):
    monkeypatch.delenv("MRG_BUILD_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    used = {}

    def build(design, *, out_dir, **kw):
        used["out_dir"] = out_dir
        out_dir.mkdir(parents=True)
        bit = out_dir / "design.bit"
        bit.write_bytes(b"bit")
        return _local_bitstream.LocalBitstream(bit, {}, "")

    monkeypatch.setattr(_local_bitstream, "resolve_image", lambda: "sha256:img")
    monkeypatch.setattr(_local_bitstream, "emulation_note", lambda: "EMULATED")
    monkeypatch.setattr(_local_bitstream, "identity_placeholder", lambda image: [0])
    monkeypatch.setattr(_local_bitstream, "build_bitstream", build)
    monkeypatch.setattr(
        _app._client, "reserve_local_build",
        lambda *a, **k: {"job_id": "job-1", "slot_id": None},
    )
    monkeypatch.setattr(_app._client, "upload_bitstream", lambda *a: None)
    monkeypatch.setattr(app, "_wait_for_board", lambda job_id: None)

    app._program()

    out_dir = tmp_path / "build" / "my_design_v2"
    assert used["out_dir"] == out_dir.resolve()
    text = capsys.readouterr().out
    assert "EMULATED" in text
    assert f"bitstream: {out_dir.resolve() / 'design.bit'}" in text
    assert f"build output (manifest, build.log, litex.log): {out_dir.resolve()}" in text


def test_a_rebuild_clears_the_previous_outputs_only(tmp_path):
    for name in ("design.bit", "design.slot3.bit", "manifest.slot3.json",
                 "result.json", "litex.log", "identity_3.hex", "notes.txt"):
        (tmp_path / name).write_text("old")
    _local_bitstream.clear_outputs(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notes.txt"]


def test_run_build_dir_flag(monkeypatch):
    monkeypatch.setattr(_cli, "cmd_run", lambda args: captured.update(a=args))
    captured = {}
    monkeypatch.setattr(sys, "argv", ["mrg", "run", "app.py", "--local",
                                      "--build-dir", "out/here"])
    _cli.main()
    assert captured["a"].build_dir == "out/here"


def test_cmd_run_applies_build_dir(monkeypatch):
    class _FakeApp:
        top = None
        local = False
        build_dir = None
        api_url = "https://api.example"
        api_key = "k"
        _entrypoint = staticmethod(lambda: None)

        def _program(self):
            pass

    fake = _FakeApp()
    monkeypatch.setattr(
        _cli, "_load_user_module", lambda path: _app._registry.append(fake)
    )
    args = argparse.Namespace(
        file="app.py", fpga_id=None, session=None, sys_clk_freq=None,
        timing_target_mhz=None, top=None, api_url=None, api_key=None,
        no_program=False, transport=None, local=True, build_dir="out/here",
    )
    try:
        _cli.cmd_run(args)
    finally:
        _app._registry.remove(fake)
    assert fake.build_dir == "out/here"


# -- FPGA part -------------------------------------------------------------------


def test_the_part_is_the_speed_grade_8_5g_device():
    assert FPGA_PART == "LFE5UM5G-85F-8BG381"
    from manhattan_reasoning_gym import build

    assert build.FPGA_SPEED_GRADE == 8
    assert "speed grade 8" in build.FPGA_PART_DESCRIPTION


def test_soc_reports_name_the_part_and_core_reports_do_not():
    soc = BuildReport.from_dict({"mode": "pnr", "ok": True, "scope": "soc"})
    assert soc.part == FPGA_PART and json.loads(soc.to_json())["part"] == FPGA_PART
    core = BuildReport.from_dict({"mode": "synth", "ok": True})
    assert core.part is None
    told = BuildReport.from_dict(
        {"mode": "pnr", "ok": True, "scope": "soc", "part": "OTHER"}
    )
    assert told.part == "OTHER"


def test_the_bitstream_summary_names_the_part():
    log = "Info: Max frequency for clock 'clk': 99.00 MHz (PASS at 50.00 MHz)\n"
    summary = _local_bitstream.summarize_build(log)
    assert "target: Lattice ECP5-5G LFE5UM5G-85F, speed grade 8" in summary
