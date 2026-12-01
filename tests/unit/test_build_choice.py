"""Where `mrg run` builds: App(local=...) / --local / --cloud, $MRG_BUILD, auto.

No Docker is run: the probe's subprocess and shutil.which are faked.
"""

from __future__ import annotations

import builtins
import subprocess

import pytest

from manhattan_reasoning_gym import (
    _app,
    _build_choice,
    _client,
    _docker,
    _local_bitstream,
)
from manhattan_reasoning_gym._local_build import SandboxUnavailableError

MB = 1024 * 1024
OK = _build_choice.DockerProbe(True, memory_mb=8 * 1024)


@pytest.fixture(autouse=True)
def _auto(monkeypatch):
    """Undo conftest's MRG_BUILD=cloud: these tests are about the default."""
    monkeypatch.delenv("MRG_BUILD", raising=False)


@pytest.fixture
def design(tmp_path):
    path = tmp_path / "design.py"
    path.write_text("# one-file design\n")
    return str(path)


def _choose(local=None, design="d.py", probe=lambda: OK, **kw):
    return _build_choice.choose(local, design=design, probe=probe, **kw)


# --- explicit choice and precedence -------------------------------------------


@pytest.mark.parametrize(
    ("arg", "env", "expect"),
    [
        (None, None, None), (None, "auto", None), (None, "", None),
        (None, "local", True), (None, "cloud", False), (None, " Cloud ", False),
        (True, "cloud", True), (False, "local", False),  # argument beats env
    ],
)
def test_requested_precedence(monkeypatch, arg, env, expect):
    if env is not None:
        monkeypatch.setenv("MRG_BUILD", env)
    assert _build_choice.requested(arg) is expect


def test_bad_mrg_build_is_an_error(monkeypatch):
    monkeypatch.setenv("MRG_BUILD", "both")
    with pytest.raises(ValueError, match="local, cloud or auto"):
        _build_choice.requested(None)


def test_explicit_cloud_never_asks_docker(design):
    def probe():
        raise AssertionError("probed")

    choice = _choose(False, design, probe=probe)
    assert (choice.local, choice.auto, choice.notes) == (False, False, ())


def test_explicit_local_never_falls_back(design):
    no_docker = _build_choice.DockerProbe(False, "Docker not found")
    choice = _choose(True, design, probe=lambda: no_docker)
    assert (choice.local, choice.auto) == (True, False)
    # Multi-file too: --local keeps today's behaviour (and error).
    assert _choose(True, design, sources=["a.v"]).local is True


def test_explicit_local_warns_about_low_memory(monkeypatch, design):
    monkeypatch.setattr(_docker, "memory_mb", lambda: 2048)
    choice = _choose(True, design)
    assert choice.local and "Docker has 2.0 GB" in choice.notes[0]


def test_env_local_and_cloud(monkeypatch, design):
    monkeypatch.setenv("MRG_BUILD", "cloud")
    assert _choose(None, design).local is False
    monkeypatch.setenv("MRG_BUILD", "local")
    no_docker = _build_choice.DockerProbe(False, "Docker not found")
    assert _choose(None, design, probe=lambda: no_docker).local is True


# --- auto -----------------------------------------------------------------------


def test_auto_builds_locally_when_docker_is_usable(design):
    choice = _choose(None, design)
    assert (choice.local, choice.auto, choice.notes) == (True, True, ())


@pytest.mark.parametrize(
    ("reason", "hint"),
    [
        ("Docker not found", "Install Docker to build locally"),
        ("Docker isn't running", "Start Docker to build locally"),
        ("no permission to use Docker", "Start Docker to build locally"),
    ],
)
def test_auto_without_docker_builds_in_the_cloud(design, reason, hint):
    probe = _build_choice.DockerProbe(False, reason)
    choice = _choose(None, design, probe=lambda: probe)
    assert (choice.local, choice.auto) == (False, True)
    (note,) = choice.notes
    assert note.startswith(f"{reason}: building in the cloud. {hint}")
    assert "MRG_BUILD=cloud" in note and "\n" not in note


@pytest.mark.parametrize(
    "kw", [{"sources": ["child.v"]}, {"include_dir": "support"}]
)
def test_auto_multi_file_builds_in_the_cloud(design, kw):
    def probe():
        raise AssertionError("no need to ask Docker")

    choice = _choose(None, design, probe=probe, **kw)
    assert choice.local is False
    assert "several files" in choice.notes[0]


def test_auto_discovered_dependencies_build_in_the_cloud(tmp_path):
    (tmp_path / "child.v").write_text("module child(); endmodule\n")
    top = tmp_path / "top.v"
    top.write_text("module top(); child u(); endmodule\n")
    choice = _choose(None, str(top))
    assert choice.local is False
    assert "uses 1 other file(s)" in choice.notes[0]


def test_auto_sources_empty_is_one_file(design):
    """sources=[] turns discovery off: a single file, so local is fine."""
    assert _choose(None, design, sources=[]).local is True


def test_auto_undiscoverable_design_is_left_to_the_cloud_path(tmp_path):
    """A design discovery rejects goes to the cloud, which reports it."""
    choice = _choose(None, str(tmp_path / "missing.py"))
    assert choice.local is True  # discovery error -> not multi-file


@pytest.mark.parametrize(("mb", "warns"), [(2048, True), (3500, True),
                                            (3840, False), (16384, False),
                                            (None, False)])
def test_auto_low_memory_still_builds_locally_with_a_warning(design, mb, warns):
    probe = _build_choice.DockerProbe(True, memory_mb=mb)
    choice = _choose(None, design, probe=lambda: probe)
    assert choice.local is True
    assert bool(choice.notes) is warns
    if warns:
        assert "Settings > Resources > Memory" in choice.notes[0]


# --- the probe ------------------------------------------------------------------


def test_probe_docker_missing(monkeypatch):
    monkeypatch.setattr(_build_choice.shutil, "which", lambda name: None)
    assert _build_choice.probe_docker() == _build_choice.DockerProbe(
        False, "Docker not found"
    )


def _fake_run(monkeypatch, *, rc=0, out="", err="", exc=None):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        if exc:
            raise exc
        return subprocess.CompletedProcess(cmd, rc, out, err)

    monkeypatch.setattr(_build_choice.shutil, "which", lambda n: "/usr/bin/docker")
    monkeypatch.setattr(_build_choice.subprocess, "run", run)
    return seen


def test_probe_ok_reads_memory_in_one_cheap_call(monkeypatch):
    seen = _fake_run(monkeypatch, out=f"{8 * 1024 * MB}\n")
    assert _build_choice.probe_docker() == _build_choice.DockerProbe(
        True, memory_mb=8192
    )
    # One `docker info`: no pull, never waits on stdin, bounded in time.
    assert seen["cmd"][:2] == ["docker", "info"]
    assert seen["timeout"] == _build_choice.PROBE_TIMEOUT_S
    assert seen["stdin"] is subprocess.DEVNULL


def test_probe_daemon_down(monkeypatch):
    _fake_run(monkeypatch, rc=1, err="Cannot connect to the Docker daemon at "
              "unix:///var/run/docker.sock. Is the docker daemon running?")
    assert _build_choice.probe_docker().reason == "Docker isn't running"


def test_probe_permission_denied(monkeypatch):
    _fake_run(monkeypatch, rc=1, err="permission denied while trying to connect")
    assert _build_choice.probe_docker().reason == "no permission to use Docker"


def test_probe_wedged_daemon_times_out(monkeypatch):
    _fake_run(monkeypatch, exc=subprocess.TimeoutExpired(["docker"], 10))
    probe = _build_choice.probe_docker()
    assert not probe.usable and "didn't answer" in probe.reason


# --- App._program ---------------------------------------------------------------


@pytest.fixture
def app(design):
    app = _app.App("t", design=design, api_key="key")
    yield app
    _app._registry.remove(app)


@pytest.fixture
def no_prompts(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("prompted")

    monkeypatch.setattr(builtins, "input", refuse)


def _cloud(monkeypatch, events):
    monkeypatch.setattr(
        _client, "submit", lambda *a, **k: events.append("submit") or "job-1"
    )
    monkeypatch.setattr(
        _app.App, "_wait_for_board", lambda self, job: events.append(("wait", job))
    )


def test_app_defaults_to_auto(app):
    assert app.local is None


def test_no_docker_falls_back_to_cloud_with_one_line(
    monkeypatch, capsys, app, no_prompts
):
    """A hosted caller without Docker: cloud build, one line, no prompt."""
    monkeypatch.setattr(_build_choice.shutil, "which", lambda name: None)
    events = []
    _cloud(monkeypatch, events)
    app._program()
    assert events == ["submit", ("wait", "job-1")]
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "[t] Docker not found: building in the cloud. Install Docker to build "
        "locally (--cloud or MRG_BUILD=cloud skips this check)."
    ]


def test_mrg_build_cloud_is_silent(monkeypatch, capsys, app):
    monkeypatch.setenv("MRG_BUILD", "cloud")
    monkeypatch.setattr(
        _build_choice, "probe_docker", lambda: pytest.fail("probed")
    )
    events = []
    _cloud(monkeypatch, events)
    app._program()
    assert events[0] == "submit"
    assert capsys.readouterr().out == ""


def _local(monkeypatch, events, *, present=True, image_exc=None):
    monkeypatch.setattr(_build_choice, "probe_docker", lambda: OK)
    monkeypatch.setattr(
        _docker, "resolve_build_platform", lambda image, override: ("linux/amd64", None)
    )
    monkeypatch.setattr(_docker, "image_present", lambda image, platform: present)

    def resolve(**kw):
        events.append("resolve_image")  # what pulls, with progress
        if image_exc:
            raise image_exc
        return "sha256:img"

    monkeypatch.setattr(_local_bitstream, "resolve_image", resolve)
    monkeypatch.setattr(
        _local_bitstream, "identity_placeholder", lambda image, platform: [1]
    )
    monkeypatch.setattr(
        _app.App, "_program_local_build_first",
        lambda self, image, ph: events.append(("built", image)),
    )


def test_docker_ok_builds_locally(monkeypatch, capsys, app):
    events = []
    _cloud(monkeypatch, events)
    _local(monkeypatch, events)
    app._program()
    assert events == ["resolve_image", ("built", "sha256:img")]
    assert capsys.readouterr().out == ""


def test_first_auto_build_says_it_downloads_the_image(monkeypatch, capsys, app):
    events = []
    _cloud(monkeypatch, events)
    _local(monkeypatch, events, present=False)
    app._program()
    assert events == ["resolve_image", ("built", "sha256:img")]
    out = capsys.readouterr().out
    assert "first local build: downloading the build image once" in out


def test_explicit_local_has_no_download_heads_up(monkeypatch, capsys, app):
    events = []
    _local(monkeypatch, events, present=False)
    app.local = True
    app._program()
    assert "first local build" not in capsys.readouterr().out


def test_auto_unavailable_image_falls_back_to_cloud(monkeypatch, capsys, app):
    events = []
    _cloud(monkeypatch, events)
    _local(monkeypatch, events, image_exc=SandboxUnavailableError(
        "local build image 'x' is not available (docker pull: offline)."
    ))
    app._program()
    assert events == ["resolve_image", "submit", ("wait", "job-1")]
    assert "Building in the cloud instead." in capsys.readouterr().out


def test_explicit_local_unavailable_image_is_an_error(monkeypatch, app):
    events = []
    _cloud(monkeypatch, events)
    _local(monkeypatch, events, image_exc=SandboxUnavailableError("no image"))
    app.local = True
    with pytest.raises(SandboxUnavailableError):
        app._program()
    assert "submit" not in events


def test_auto_multi_file_app_submits_to_the_cloud(monkeypatch, capsys, app):
    app.sources = ["child.v"]
    events = []
    _cloud(monkeypatch, events)
    monkeypatch.setattr(
        _build_choice, "probe_docker", lambda: pytest.fail("probed")
    )
    app._program()
    assert events[0] == "submit"
    assert "several files" in capsys.readouterr().out
