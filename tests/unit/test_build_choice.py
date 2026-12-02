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


def _choose(local=None, design=None, probe=lambda: OK):
    return _build_choice.choose(local, probe=probe)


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
    with pytest.raises(_build_choice.BuildModeError, match="local, cloud or auto"):
        _build_choice.requested(None)
    assert issubclass(_build_choice.BuildModeError, ValueError)


def test_explicit_cloud_never_asks_docker(design):
    def probe():
        raise AssertionError("probed")

    choice = _choose(False, design, probe=probe)
    assert (choice.local, choice.auto, choice.notes) == (False, False, ())


def test_explicit_local_never_falls_back(design):
    no_docker = _build_choice.DockerProbe(False, "Docker not found")
    choice = _choose(True, design, probe=lambda: no_docker)
    assert (choice.local, choice.auto) == (True, False)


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
        ("Docker not found", "install Docker (https://docs.docker.com/get-docker/)"),
        ("Docker isn't running", "start Docker (macOS: open -a Docker) and run "
                                 "this again"),
        ("no permission to use Docker", "start Docker and run this again"),
    ],
)
def test_auto_without_docker_fails_and_says_how_to_fix(
    monkeypatch, design, reason, hint
):
    """No silent cloud build: the cloud builds only when asked for."""
    monkeypatch.setattr(_build_choice.sys, "platform", "darwin")
    probe = _build_choice.DockerProbe(False, reason)
    with pytest.raises(_build_choice.LocalBuildUnavailable) as err:
        _choose(None, design, probe=lambda: probe)
    msg = str(err.value)
    head = f"{reason}. mrg run builds on this machine by default: {hint}"
    assert msg.startswith(head)
    assert "--cloud" in msg and "MRG_BUILD=cloud" in msg and "local=False" in msg
    assert "ask" not in msg


@pytest.mark.parametrize(
    ("platform", "how"),
    [("darwin", "(macOS: open -a Docker)"),
     ("linux", "(Linux: sudo systemctl start docker)"),
     ("win32", "start Docker and run")],
)
def test_not_running_says_how_to_start_docker(monkeypatch, platform, how):
    monkeypatch.setattr(_build_choice.sys, "platform", platform)
    probe = _build_choice.DockerProbe(False, "Docker isn't running")
    with pytest.raises(_build_choice.LocalBuildUnavailable, match=r"start Docker"
                       ) as err:
        _choose(None, probe=lambda: probe)
    assert how in str(err.value)


def test_python_error_leads_with_local_false_cli_with_cloud_flag():
    exc = _build_choice.unavailable("Docker not found.")
    python, cli = str(exc), exc.cli_message()
    assert python.startswith("Docker not found. Please fix this")
    assert cli.startswith("Docker not found. Please fix this")
    assert python.index("local=False") < python.index("--cloud")
    assert cli.index("--cloud") < cli.index("local=False")
    assert "MRG_BUILD=cloud" in python and "MRG_BUILD=cloud" in cli
    for msg in (python, cli):
        assert "Please fix this rather than switching to the cloud" in msg
        assert "Only if Docker can't be used on this machine" in msg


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
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    _fake_run(monkeypatch, rc=1, err="Cannot connect to the Docker daemon at "
              "unix:///var/run/docker.sock. Is the docker daemon running?")
    probe = _build_choice.probe_docker()
    assert probe.reason == "Docker isn't running" and probe.hint is None


def test_probe_daemon_at_docker_host_unreachable(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.9:2375")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    _fake_run(monkeypatch, rc=1, err="Cannot connect to the Docker daemon at "
              "tcp://10.0.0.9:2375. Is the docker daemon running?")
    probe = _build_choice.probe_docker()
    assert probe.reason == (
        "can't reach the Docker daemon at tcp://10.0.0.9:2375 (from $DOCKER_HOST)"
    )
    with pytest.raises(_build_choice.LocalBuildUnavailable) as err:
        _choose(None, probe=lambda: probe)
    assert "correct $DOCKER_HOST" in str(err.value)
    assert "open -a Docker" not in str(err.value)


def test_probe_daemon_of_docker_context_unreachable(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    _fake_run(monkeypatch, rc=1, err="Cannot connect to the Docker daemon at "
              "ssh://box. Is the docker daemon running?")
    probe = _build_choice.probe_docker()
    assert probe.reason == (
        "can't reach the Docker daemon at ssh://box (Docker context 'remote', "
        "from $DOCKER_CONTEXT)"
    )
    assert "$DOCKER_CONTEXT" in probe.hint


def test_probe_missing_docker_context(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("DOCKER_CONTEXT", "gone")
    _fake_run(monkeypatch, rc=1, err='context "gone": context not found: open '
              "/home/u/.docker/contexts/meta/x/meta.json: no such file")
    probe = _build_choice.probe_docker()
    assert probe.reason == "the Docker context 'gone' doesn't exist"
    assert "docker context ls" in probe.hint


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


def test_no_docker_fails_without_building_anywhere(
    monkeypatch, capsys, app, no_prompts
):
    """Without Docker, auto mode fails; nothing is submitted to the cloud."""
    monkeypatch.setattr(_build_choice.shutil, "which", lambda name: None)
    events = []
    _cloud(monkeypatch, events)
    with pytest.raises(_build_choice.LocalBuildUnavailable, match="--cloud"):
        app._program()
    assert events == []
    assert capsys.readouterr().out == ""


def test_no_docker_with_local_false_builds_in_the_cloud(monkeypatch, app):
    monkeypatch.setattr(_build_choice.shutil, "which", lambda name: None)
    events = []
    _cloud(monkeypatch, events)
    app.local = False
    app._program()
    assert events == ["submit", ("wait", "job-1")]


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


def test_auto_unavailable_image_is_an_error(monkeypatch, app):
    events = []
    _cloud(monkeypatch, events)
    _local(monkeypatch, events, image_exc=SandboxUnavailableError(
        "local build image 'x' is not available (docker pull: offline)."
    ))
    with pytest.raises(_build_choice.LocalBuildUnavailable) as err:
        app._program()
    assert events == ["resolve_image"]
    assert "not available" in str(err.value) and "--cloud" in str(err.value)


def test_explicit_local_unavailable_image_is_an_error(monkeypatch, app):
    events = []
    _cloud(monkeypatch, events)
    _local(monkeypatch, events, image_exc=SandboxUnavailableError("no image"))
    app.local = True
    with pytest.raises(SandboxUnavailableError):
        app._program()
    assert "submit" not in events


def test_auto_multi_file_app_builds_locally(monkeypatch, capsys, tmp_path):
    """Multi-file designs build locally too, from the cloud's source bundle."""
    (tmp_path / "child.v").write_text("module child(); endmodule\n")
    top = tmp_path / "top.v"
    top.write_text("module top(); child u(); endmodule\n")
    app = _app.App("t", design=str(top), api_key="key")
    events = []
    try:
        _cloud(monkeypatch, events)
        _local(monkeypatch, events)
        monkeypatch.setattr(_local_bitstream, "supports_bundles", lambda i, p: True)
        app._program()
    finally:
        _app._registry.remove(app)
    assert events == ["resolve_image", ("built", "sha256:img")]
    assert app._bundle[:2] == b"PK"
    assert capsys.readouterr().out == ""
