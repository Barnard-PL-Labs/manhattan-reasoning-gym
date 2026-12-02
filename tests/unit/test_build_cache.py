"""Reusing a previous local build when nothing that decides the bitstream changed."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fake_containers import Containers

from manhattan_reasoning_gym import _app, _cli, _client, _local_bitstream, _project

BIT = b"\x00bitstream\xff"
LITEX_LOG = (
    "Info: Max frequency for clock 'sys_clk': 75.00 MHz (PASS at 50.00 MHz)\n"
)


class FakeDocker:
    """Stands in for ``docker``/``git``: each container started is one build."""

    def __init__(self, monkeypatch, digest="sha256:img"):
        self.digest = digest
        self.builds = 0
        self.fail = False
        self.bit = BIT
        self.containers = Containers(self.start)
        monkeypatch.setattr(
            _local_bitstream.shutil, "which", lambda _: "/usr/bin/docker"
        )
        monkeypatch.setattr(_local_bitstream.subprocess, "run", self.run)
        monkeypatch.setattr(
            _local_bitstream._docker, "pull_image",
            lambda image, **kw: subprocess.CompletedProcess([], 0, "", ""),
        )

    def run(self, cmd, capture_output=True, text=False, **kw):
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, self.digest, "")
        if cmd[:2] == ["git", "-C"]:
            return subprocess.CompletedProcess(cmd, 0, "a1b2c3d\n", "")
        if (answer := self.containers.handle(cmd, text=text, **kw)) is not None:
            return answer
        raise AssertionError(cmd)

    def start(self, container):
        self.builds += 1
        out = container.output
        (out / "litex.log").write_text(LITEX_LOG)
        if self.fail:
            return 1, "", "Build failed"
        (out / "design.bit").write_bytes(self.bit)
        return 0, "ok", ""


@pytest.fixture
def docker(monkeypatch):
    return FakeDocker(monkeypatch)


@pytest.fixture
def design(tmp_path):
    path = tmp_path / "design.py"
    path.write_text("# design v1\n")
    return path


def _build(design, out, **kw):
    kw.setdefault("platform", "linux/amd64")
    return _local_bitstream.build_bitstream(design, out_dir=out, reuse=True, **kw)


# --- build_bitstream -------------------------------------------------------------


def test_an_unchanged_build_is_reused_without_docker(docker, design, tmp_path):
    out = tmp_path / "out"
    first = _build(design, out)
    second = _build(design, out)
    assert docker.builds == 1
    assert not first.reused and second.reused
    assert second.path == first.path and second.path.read_bytes() == BIT
    # The same upload as after the build: manifest, sources, start time.
    assert second.manifest == first.manifest
    assert second.sources == first.sources
    assert second.started_at == first.started_at
    assert "75.00 MHz" in second.summary


def test_without_reuse_it_always_builds(docker, design, tmp_path):
    out = tmp_path / "out"
    _build(design, out)
    again = _local_bitstream.build_bitstream(
        design, out_dir=out, platform="linux/amd64"
    )
    assert docker.builds == 2 and not again.reused


@pytest.mark.parametrize(
    "change",
    [
        {"sys_clk_freq": 60_000_000},
        {"timing_target_mhz": 70.0},
        {"top": "other"},
        {"solve_cycle_counter": True},
        {"platform": "linux/arm64"},
        {"slot_id": 3},
        {"image": "sha256:other"},
    ],
)
def test_any_changed_setting_builds_again(docker, design, tmp_path, change):
    out = tmp_path / "out"
    _build(design, out)
    rebuilt = _build(design, out, **change)
    assert docker.builds == 2 and not rebuilt.reused


def test_the_same_settings_spelled_differently_still_match(docker, design, tmp_path):
    out = tmp_path / "out"
    _build(design, out)
    # 50 MHz is the default clock; an empty top is no top.
    assert _build(design, out, sys_clk_freq=50_000_000, top="").reused


def test_a_new_image_digest_builds_again(monkeypatch, design, tmp_path):
    docker = FakeDocker(monkeypatch)
    out = tmp_path / "out"
    _build(design, out)
    docker.digest = "sha256:newer"  # e.g. $MRG_LOCAL_BUILD_IMAGE=...:latest moved
    assert not _build(design, out).reused
    assert docker.builds == 2


def test_an_edited_source_builds_again(docker, design, tmp_path):
    out = tmp_path / "out"
    _build(design, out)
    design.write_text("# design v2\n")
    assert not _build(design, out).reused
    # ...and the new build is the one reused next.
    assert _build(design, out).reused
    assert docker.builds == 2


def test_a_new_cache_version_or_build_script_builds_again(
    monkeypatch, docker, design, tmp_path
):
    out = tmp_path / "out"
    _build(design, out)
    monkeypatch.setattr(_local_bitstream, "CACHE_VERSION", 999)
    assert not _build(design, out).reused
    monkeypatch.setattr(
        _local_bitstream, "_BUILD_SCRIPT", _local_bitstream._BUILD_SCRIPT + "#\n"
    )
    assert not _build(design, out).reused
    assert docker.builds == 3


def _bundle(folder: Path) -> bytes:
    return _project.source_bundle(
        folder / "top.py", None, None, single_file_raw=True
    )


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "proj"
    folder.mkdir()
    (folder / "top.py").write_text("from helper import X\n")
    (folder / "helper.py").write_text("X = 1\n")
    return folder


def test_a_bundle_is_matched_by_content_not_zip_bytes(
    monkeypatch, docker, project, tmp_path
):
    out = tmp_path / "out"
    bundle = _bundle(project)
    assert bundle is not None
    _build(project / "top.py", out, bundle=bundle)
    # The same files zipped again (another time stamp): still a match.
    import time as _time
    monkeypatch.setattr(_time, "localtime", lambda *a: _time.struct_time(
        (2030, 1, 1, 0, 0, 0, 0, 1, 0)))
    again = _bundle(project)
    assert again != bundle
    assert _build(project / "top.py", out, bundle=again).reused
    assert docker.builds == 1


@pytest.mark.parametrize("edit", ["change", "add"])
def test_a_changed_or_added_bundle_file_builds_again(
    docker, project, tmp_path, edit
):
    out = tmp_path / "out"
    _build(project / "top.py", out, bundle=_bundle(project))
    if edit == "change":
        (project / "helper.py").write_text("X = 2\n")
    else:
        (project / "top.py").write_text("from helper import X\nfrom extra import Y\n")
        (project / "extra.py").write_text("Y = 3\n")
    assert not _build(project / "top.py", out, bundle=_bundle(project)).reused
    assert docker.builds == 2


@pytest.mark.parametrize(
    "damage",
    ["no_bit", "bit_edited", "no_manifest", "bad_manifest", "no_record",
     "bad_record", "manifest_sha"],
)
def test_a_damaged_previous_build_is_built_again(docker, design, tmp_path, damage):
    out = tmp_path / "out"
    _build(design, out)
    if damage == "no_bit":
        (out / "design.bit").unlink()
    elif damage == "bit_edited":
        (out / "design.bit").write_bytes(BIT + b"x")
    elif damage == "no_manifest":
        (out / "manifest.json").unlink()
    elif damage == "bad_manifest":
        (out / "manifest.json").write_text("{not json")
    elif damage == "no_record":
        (out / _local_bitstream.CACHE_NAME).unlink()
    elif damage == "bad_record":
        (out / _local_bitstream.CACHE_NAME).write_text("[]")
    elif damage == "manifest_sha":
        doc = json.loads((out / "manifest.json").read_text())
        doc["bitstream_sha256"] = "0" * 64
        (out / "manifest.json").write_text(json.dumps(doc))
    rebuilt = _build(design, out)
    assert docker.builds == 2 and not rebuilt.reused
    assert rebuilt.manifest["bitstream_sha256"] == hashlib.sha256(BIT).hexdigest()


def test_a_failed_build_is_never_reused(docker, design, tmp_path):
    out = tmp_path / "out"
    _build(design, out)  # a good build first: the failure must replace it
    design.write_text("# broken\n")
    docker.fail = True
    with pytest.raises(_local_bitstream.LocalBuildError):
        _build(design, out)
    assert not (out / _local_bitstream.CACHE_NAME).exists()
    # Back to the first design: its build was cleared, so it builds again.
    design.write_text("# design v1\n")
    docker.fail = False
    assert not _build(design, out).reused
    assert docker.builds == 3


def test_a_build_that_left_no_bitstream_is_not_recorded(docker, design, tmp_path):
    out = tmp_path / "out"
    docker.fail = True
    with pytest.raises(_local_bitstream.LocalBuildError):
        _build(design, out)
    assert not (out / _local_bitstream.CACHE_NAME).exists()


def test_reuse_clears_a_previous_slot_patch_and_its_log_lines(
    docker, design, tmp_path
):
    out = tmp_path / "out"
    first = _build(design, out)
    log = (out / "build.log").read_text()
    # What patch_identity leaves behind.
    (out / "design.slot3.bit").write_bytes(b"patched")
    (out / "manifest.slot3.json").write_text("{}")
    (out / "identity_placeholder.hex").write_text("0\n")
    (out / "identity_3.hex").write_text("0\n")
    with open(out / "build.log", "a") as f:
        f.write("identity patched: 12 config lines; verified\n")
    again = _build(design, out)
    assert again.reused and again.path == first.path
    assert sorted(p.name for p in out.glob("design*.bit")) == ["design.bit"]
    assert not list(out.glob("identity_*.hex"))
    assert not list(out.glob("manifest.slot*.json"))
    assert (out / "build.log").read_text() == log


def test_cache_key_covers_every_input(design):
    inputs = _local_bitstream.build_inputs(
        design, image="sha256:img", platform="linux/amd64"
    )
    assert set(inputs) == {
        "cache_version", "build_script", "file", "image_digest", "platform",
        "slot_id", "sys_clk_freq", "timing_target_mhz", "top",
        "solve_cycle_counter",
    }
    assert inputs["file"] == {
        "path": "design.py",
        "sha256": hashlib.sha256(b"# design v1\n").hexdigest(),
    }
    key = _local_bitstream.cache_key(inputs)
    assert key == _local_bitstream.cache_key(dict(reversed(list(inputs.items()))))
    assert len(key) == 64


# --- App -------------------------------------------------------------------------


@pytest.fixture
def app(design, tmp_path):
    app = _app.App(
        "t", design=str(design), api_key="key", local=True,
        build_dir=tmp_path / "build",
    )
    yield app
    if app in _app._registry:
        _app._registry.remove(app)


def _wire_server(monkeypatch, events, reservation=None, reserve_exc=None):
    reservation = reservation or {"job_id": "job-1", "slot_id": None}
    monkeypatch.setattr(_local_bitstream, "resolve_image", lambda **kw: "sha256:img")
    monkeypatch.setattr(
        _local_bitstream._docker, "resolve_build_platform",
        lambda image, override=None: ("linux/amd64", None),
    )
    monkeypatch.setattr(
        _local_bitstream, "identity_placeholder",
        lambda image, platform=None: [0] * 512,
    )

    def reserve(api_key, api_url, flash_identity=False, **kw):
        events.append(("reserve", flash_identity))
        if reserve_exc is not None:
            raise reserve_exc
        return reservation

    def upload(job_id, path, manifest, api_key, api_url, **dashboard):
        events.append(("upload", Path(path).name, dict(manifest), dashboard))

    monkeypatch.setattr(_client, "reserve_local_build", reserve)
    monkeypatch.setattr(_client, "upload_bitstream", upload)
    monkeypatch.setattr(
        _client, "poll_job", lambda *a, **k: {"session_id": "sess-1"}
    )
    monkeypatch.setattr(_client, "cancel_job", lambda *a: None)


def test_app_reuses_the_last_build_and_uploads_the_same(
    monkeypatch, docker, app, capsys
):
    events = []
    _wire_server(monkeypatch, events)
    app._program()
    first = capsys.readouterr().out
    assert "building locally" in first and "reusing" not in first
    app._program()
    out = capsys.readouterr().out
    assert docker.builds == 1
    assert (
        "[t] design unchanged since the last build; reusing "
        f"{app.local_build_dir() / 'design.bit'} (use --rebuild to build again)"
    ) in out
    assert "building locally" not in out
    uploads = [e for e in events if e[0] == "upload"]
    assert len(uploads) == 2 and uploads[0] == uploads[1]


def test_the_reuse_line_shows_a_path_under_the_current_directory(
    monkeypatch, docker, design, tmp_path, capsys
):
    monkeypatch.chdir(tmp_path)
    app = _app.App("t", design=str(design), api_key="key", local=True)
    try:
        _wire_server(monkeypatch, [])
        app._program()
        app._program()
    finally:
        _app._registry.remove(app)
    assert "reusing build/t/design.bit (use --rebuild" in capsys.readouterr().out


def test_app_rebuild_true_always_builds(monkeypatch, docker, app):
    _wire_server(monkeypatch, [])
    app._program()
    app.rebuild = True
    app._program()
    assert docker.builds == 2


def test_rebuild_defaults_to_mrg_rebuild(monkeypatch, design):
    monkeypatch.setenv("MRG_REBUILD", "1")
    app = _app.App("t", design=str(design), api_key="key")
    _app._registry.remove(app)
    assert app.rebuild is True
    monkeypatch.delenv("MRG_REBUILD")
    app = _app.App("t", design=str(design), api_key="key")
    _app._registry.remove(app)
    assert app.rebuild is False


def test_a_build_refused_at_reservation_is_flashed_on_the_next_run(
    monkeypatch, docker, app, capsys
):
    refusal = _client.LocalBuildAPIError(
        429, "board_quota_exceeded", "Board limit reached."
    )
    _wire_server(monkeypatch, [], reserve_exc=refusal)
    with pytest.raises(_client.LocalBuildAPIError) as info:
        app._program()
    assert info.value.bitstream == app.local_build_dir() / "design.bit"
    events = []
    _wire_server(monkeypatch, events)
    app._program()
    assert docker.builds == 1
    assert [e[1] for e in events if e[0] == "upload"] == ["design.bit"]
    assert "reusing" in capsys.readouterr().out


def test_a_server_slot_is_patched_into_a_reused_build(monkeypatch, docker, app):
    events = []
    reservation = {
        "job_id": "job-1", "slot_id": 3, "ip": "192.168.1.104",
        "mac": "02:00:00:00:00:04",
    }
    _wire_server(monkeypatch, events, reservation=reservation)
    patched = []

    def patch(built, *, slot_id, **kw):
        patched.append((built.reused, slot_id))
        return _local_bitstream.LocalBitstream(
            built.path.parent / f"design.slot{slot_id}.bit",
            {**built.manifest, "slot_id": slot_id},
        )

    monkeypatch.setattr(_local_bitstream, "patch_identity", patch)
    app._program()
    app._program()
    assert docker.builds == 1
    assert patched == [(False, 3), (True, 3)]


def test_slot_first_reuses_only_a_build_for_the_same_slot(monkeypatch, docker, app):
    def run_with_slot(slot):
        events = []
        _wire_server(monkeypatch, events, reservation={
            "job_id": "job-1", "slot_id": slot, "ip": "192.168.1.104",
            "expires_at": "2026-12-02T15:00:00Z",
        })
        monkeypatch.setattr(
            _local_bitstream, "identity_placeholder",
            lambda image, platform=None: None,
        )
        app._program()
        return next(e[2] for e in events if e[0] == "upload")

    assert run_with_slot(3)["slot_id"] == 3
    assert docker.builds == 1
    assert run_with_slot(3)["slot_id"] == 3
    assert docker.builds == 1  # same slot: reused
    assert run_with_slot(5)["slot_id"] == 5
    assert docker.builds == 2  # another slot is baked in: built again


# --- CLI -------------------------------------------------------------------------


def test_mrg_run_rebuild_sets_app_rebuild(monkeypatch, tmp_path):
    script = tmp_path / "app.py"
    script.write_text(
        "import manhattan_reasoning_gym as mrg\n"
        "app = mrg.cloud.App('t', design='d.py', api_key='k')\n"
        "@app.local_entrypoint()\n"
        "def main():\n"
        "    pass\n"
    )
    seen = []
    monkeypatch.setattr(
        _app.App, "_program", lambda self: seen.append(self.rebuild)
    )
    real_run = _cli.cmd_run
    monkeypatch.setattr(_cli, "cmd_run", real_run)
    try:
        for argv in (["run", str(script), "--rebuild"], ["run", str(script)]):
            monkeypatch.setattr(sys, "argv", ["mrg", *argv])
            _cli.main()
    finally:
        _app._registry.clear()
    assert seen == [True, False]
