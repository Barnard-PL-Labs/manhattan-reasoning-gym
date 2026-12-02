"""Two runs of the same app at once, Ctrl-C, and jobs past cancelling.

- Each local build is made in its own staging folder and published into
  ``build/<name>/`` as a whole; each run uploads its own bitstream bytes.
- ``mrg cancel`` on a job the server won't cancel is one ``error:`` line.
- Ctrl-C once a job is past cancelling releases the board it lands on, or
  says exactly how to.
- Ctrl-C in ``mrg`` is one line and exit code 130, never a traceback.

No Docker, no network: both are faked.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
import requests
from test_build_cache import FakeDocker, _wire_server

from manhattan_reasoning_gym import _app, _cli, _client, _local_bitstream


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def design(tmp_path):
    path = tmp_path / "design.py"
    path.write_text("# design v1\n")
    return path


class VaryingDocker(FakeDocker):
    """Every build makes a different bitstream (builds aren't reproducible);
    ``gate`` (a Barrier) holds builds inside their container until all of
    them are running."""

    def __init__(self, monkeypatch, gate=None):
        super().__init__(monkeypatch)
        self.gate = gate
        self.interrupt = False

    def start(self, container):
        if self.gate is not None:
            self.gate.wait(timeout=10)
        if self.interrupt:
            raise KeyboardInterrupt
        rc, out, err = super().start(container)
        if rc == 0:
            bit = f"bitstream from {container.name}".encode()
            (container.output / "design.bit").write_bytes(bit)
        return rc, out, err


def _build(design, out, **kw):
    return _local_bitstream.build_bitstream(
        design, out_dir=out, platform="linux/amd64", **kw
    )


def _consistent(out: Path) -> bool:
    record = json.loads((out / _local_bitstream.CACHE_NAME).read_text())
    manifest = json.loads((out / "manifest.json").read_text())
    actual = _sha((out / "design.bit").read_bytes())
    return actual == record["bitstream_sha256"] == manifest["bitstream_sha256"]


# --- builds: staging and publishing ----------------------------------------------


def test_a_build_runs_in_its_own_staging_folder_and_leaves_none(
    monkeypatch, design, tmp_path
):
    out = tmp_path / "out"
    seen = {}
    docker = VaryingDocker(monkeypatch)
    inner = docker.start

    def start(container):
        # Nothing reaches out_dir while the build runs.
        seen["during"] = sorted(p.name for p in out.iterdir())
        return inner(container)

    docker.containers.on_start = start
    built = _build(design, out)
    assert all(
        name.startswith((_local_bitstream.STAGING_PREFIX, ".lock"))
        for name in seen["during"]
    )
    assert not list(out.glob(_local_bitstream.STAGING_PREFIX + "*"))
    assert built.path == out / "design.bit"
    assert built.data == (out / "design.bit").read_bytes()
    assert built.manifest["bitstream_sha256"] == _sha(built.data)
    assert built.log == (out / "build.log").read_text()
    assert _consistent(out)


def test_two_builds_at_once_each_keep_their_own_bitstream(
    monkeypatch, design, tmp_path
):
    """The bug: both wrote build/<name>/ directly; one crashed renaming the
    shared build-cache.json.tmp, and either could upload a design.bit the
    other had overwritten."""
    out = tmp_path / "out"
    VaryingDocker(monkeypatch, gate=threading.Barrier(2))
    results, errors = [], []

    def run():
        try:
            results.append(_build(design, out))
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert len(results) == 2
    a, b = results
    assert a.data != b.data  # two different builds...
    for built in results:  # ...each describing its own bytes
        assert built.manifest["bitstream_sha256"] == _sha(built.data)
    # The folder holds exactly one of them, complete, and it is reused.
    assert _consistent(out)
    assert (out / "design.bit").read_bytes() in (a.data, b.data)
    assert not list(out.glob(_local_bitstream.STAGING_PREFIX + "*"))
    again = _build(design, out, reuse=True)
    assert again.reused and again.data == (out / "design.bit").read_bytes()


def test_an_interrupted_build_leaves_the_previous_build_reusable(
    monkeypatch, design, tmp_path
):
    out = tmp_path / "out"
    docker = VaryingDocker(monkeypatch)
    first = _build(design, out)
    docker.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        _build(design, out)
    assert not docker.containers.live  # the container was removed
    assert not list(out.glob(_local_bitstream.STAGING_PREFIX + "*"))
    docker.interrupt = False
    again = _build(design, out, reuse=True)
    assert again.reused and again.data == first.data


def test_a_failed_build_publishes_its_logs_and_nothing_to_reuse(
    monkeypatch, design, tmp_path
):
    out = tmp_path / "out"
    docker = VaryingDocker(monkeypatch)
    _build(design, out)
    docker.fail = True
    with pytest.raises(_local_bitstream.LocalBuildError, match="full log in"):
        _build(design, out)
    assert "Build failed" in (out / "build.log").read_text()
    assert not (out / "design.bit").exists()
    assert not (out / _local_bitstream.CACHE_NAME).exists()


def test_reuse_reads_bytes_that_match_record_and_manifest(
    monkeypatch, design, tmp_path
):
    out = tmp_path / "out"
    VaryingDocker(monkeypatch)
    _build(design, out)
    # Another run's design.bit without its record and manifest: a miss.
    (out / "design.bit").write_bytes(b"someone else's build")
    assert _local_bitstream.find_reusable(
        design, out_dir=out, image="sha256:img", platform="linux/amd64"
    ) is None


def test_stale_staging_folders_are_removed_live_ones_kept(
    monkeypatch, design, tmp_path
):
    out = tmp_path / "out"
    out.mkdir()
    old = time.time() - _local_bitstream.STALE_STAGING_SECONDS - 60
    stale = out / (_local_bitstream.STAGING_PREFIX + "crashed")
    stale.mkdir()
    (stale / "design.bit").write_bytes(b"x")
    os.utime(stale, (old, old))
    recent = out / (_local_bitstream.STAGING_PREFIX + "recent")
    recent.mkdir()
    VaryingDocker(monkeypatch)
    with _local_bitstream._staging(out) as live:
        # A long build: its folder is old, but its run still holds it.
        os.utime(live, (old, old))
        _build(design, out)
        assert live.exists()
    assert not stale.exists()
    assert recent.exists()


# --- App: uploads its own bytes; refusal wording ------------------------------


@pytest.fixture
def app(design, tmp_path):
    app = _app.App(
        "t", design=str(design), api_key="key", local=True,
        build_dir=tmp_path / "build",
    )
    yield app
    if app in _app._registry:
        _app._registry.remove(app)


def test_the_upload_is_this_runs_bytes_even_if_the_folder_changed(
    monkeypatch, app
):
    VaryingDocker(monkeypatch)
    _wire_server(monkeypatch, [])
    sent = {}

    def upload(job_id, path, manifest, api_key, api_url, **kw):
        sent.update(kw, manifest=manifest)

    monkeypatch.setattr(_client, "upload_bitstream", upload)
    real_reserve = _app._reserve_after_build

    def reserve(name, *a, **kw):
        # Another run publishes its build while this one waits for a job.
        (app.local_build_dir() / "design.bit").write_bytes(b"other run's")
        return real_reserve(name, *a, **kw)

    monkeypatch.setattr(_app, "_reserve_after_build", reserve)
    app._program()
    assert sent["bitstream"].startswith(b"bitstream from mrg-local-build-")
    assert sent["manifest"]["bitstream_sha256"] == _sha(sent["bitstream"])
    assert b"Build summary" in sent["build_log"]


def test_upload_bitstream_sends_the_given_bytes(monkeypatch, tmp_path):
    seen = {}

    class Ok:
        ok = True

        def json(self):
            return {}

    def put(url, files=None, **kw):
        seen["file"] = files["file"]
        seen["log"] = files["build_log"][1]
        return Ok()

    monkeypatch.setattr(_client.requests, "put", put)
    _client.upload_bitstream(
        "j1", tmp_path / "design.bit", {}, "key", "https://api.example",
        bitstream=b"mine", build_log=b"the log",
    )
    assert seen["file"] == ("design.bit", b"mine")
    assert seen["log"] == b"the log"


@pytest.mark.parametrize("reuse_first", [False, True])
def test_a_quota_refusal_says_built_or_reused(
    monkeypatch, app, reuse_first
):
    VaryingDocker(monkeypatch)
    if reuse_first:
        _wire_server(monkeypatch, [])
        app._program()
    refusal = _client.LocalBuildAPIError(
        429, "board_quota_exceeded", "Board quota exceeded."
    )
    _wire_server(monkeypatch, [], reserve_exc=refusal)
    with pytest.raises(_client.LocalBuildAPIError) as info:
        app._program()
    exc = info.value
    assert exc.reused is reuse_first
    message = _cli._refusal_message(exc)
    bit = app.local_build_dir() / "design.bit"
    if reuse_first:
        assert "was built" not in str(exc) and "was built" not in message
        assert (
            "The saved build was reused (nothing was rebuilt) and is still "
            f"at {bit}"
        ) in str(exc)
        assert f"nothing was rebuilt: the saved build at {bit} was reused" in message
    else:
        assert f"The bitstream was built and kept at {bit}" in str(exc)
        assert f"the bitstream was built and is kept at {bit}" in message


# --- mrg cancel on a job past cancelling ----------------------------------------


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.ok = status < 400
        self.reason = ""

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


def _refused(status=409, message="Job abc is complete and cannot be cancelled."):
    return requests.HTTPError(str(status), response=_Resp(status, {"detail": {
        "error": "job_not_cancellable", "message": message,
    }}))


def _cancel_cli(monkeypatch, *, job, session_live=True, exc=None):
    monkeypatch.setattr(_cli, "_creds", lambda args: ("k", "https://api"))
    monkeypatch.setattr(_cli, "_job_id", lambda args, k, u: "job-full-id")

    def cancel(*a):
        raise exc or _refused()

    def get_session(*a):
        if not session_live:
            raise requests.HTTPError("404", response=_Resp(404))
        return {}

    monkeypatch.setattr(_client, "cancel_job", cancel)
    monkeypatch.setattr(_client, "get_job", lambda *a: job)
    monkeypatch.setattr(_client, "get_session", get_session)
    import argparse

    with pytest.raises(SystemExit) as info:
        _cli.cmd_cancel(argparse.Namespace(job_id="job-full"))
    return info.value.code


def test_cancel_of_a_finished_job_names_the_reset_for_its_board(monkeypatch):
    code = _cancel_cli(
        monkeypatch, job={"status": "complete", "session_id": "sess-1234"}
    )
    assert code == (
        "error: Job abc is complete and cannot be cancelled. "
        "(409 job_not_cancellable)\n"
        "  its board is still yours; release it with: "
        "mrg reset --session sess-1234"
    )


def test_cancel_of_a_finished_job_whose_session_ended_is_one_line(monkeypatch):
    code = _cancel_cli(
        monkeypatch, job={"status": "complete", "session_id": "sess-1234"},
        session_live=False,
    )
    assert code == (
        "error: Job abc is complete and cannot be cancelled. "
        "(409 job_not_cancellable)"
    )


def test_cancel_of_a_flashing_job_points_at_status(monkeypatch):
    code = _cancel_cli(monkeypatch, job={"status": "running"})
    assert code.startswith("error: Job abc is complete")
    assert "'mrg reset --session ID' (see 'mrg status')" in code


def test_cancel_keeps_the_traceback_for_a_server_crash(monkeypatch):
    crash = requests.HTTPError("500", response=_Resp(500, None))
    with pytest.raises(requests.HTTPError):
        _cancel_cli(monkeypatch, job={}, exc=crash)


# --- Ctrl-C once the job is past cancelling ------------------------------------


@pytest.fixture
def fast_wait(monkeypatch):
    monkeypatch.setattr(_app, "_ABANDON_WAIT", 0.3)
    monkeypatch.setattr(_app, "_ABANDON_POLL", 0.01)


def _past_cancelling(monkeypatch, jobs, release=None):
    calls = {"release": []}

    def cancel(*a):
        raise _refused(message="Job x is about to be flashed and cannot be cancelled.")

    states = iter(jobs)
    last = {}

    def get_job(*a):
        last["job"] = next(states, last.get("job", {}))
        return last["job"]

    def release_session(session_id, *a):
        calls["release"].append(session_id)
        if release is not None:
            raise release

    monkeypatch.setattr(_client, "cancel_job", cancel)
    monkeypatch.setattr(_client, "get_job", get_job)
    monkeypatch.setattr(_client, "release_session", release_session)
    return calls


def test_ctrl_c_while_flashing_releases_the_board_it_lands_on(
    monkeypatch, fast_wait, capsys
):
    calls = _past_cancelling(monkeypatch, [
        {"status": "running"},
        {"status": "complete", "session_id": "sess-9"},
    ])
    _app._cancel_abandoned_job("t", "job-12345678", "k", "u")
    err = capsys.readouterr().err
    assert calls["release"] == ["sess-9"]
    assert "can't be cancelled; waiting up to" in err
    assert "released the board job job-1234 was flashed onto" in err
    assert "mrg cancel" not in err


def test_if_the_board_cant_be_released_the_exact_command_is_given(
    monkeypatch, fast_wait, capsys
):
    _past_cancelling(
        monkeypatch, [{"status": "complete", "session_id": "sess-9"}],
        release=requests.ConnectionError("down"),
    )
    _app._cancel_abandoned_job("t", "job-12345678", "k", "u")
    assert "release it with: mrg reset --session sess-9" in capsys.readouterr().err


def test_no_session_in_time_points_at_status(monkeypatch, fast_wait, capsys):
    calls = _past_cancelling(monkeypatch, [{"status": "running"}])
    _app._cancel_abandoned_job("t", "job-12345678", "k", "u")
    err = capsys.readouterr().err
    assert calls["release"] == []
    assert "run 'mrg status' and release it with: mrg reset --session ID" in err


def test_a_flash_that_fails_holds_nothing(monkeypatch, fast_wait, capsys):
    calls = _past_cancelling(monkeypatch, [{"status": "failed"}])
    _app._cancel_abandoned_job("t", "job-12345678", "k", "u")
    assert calls["release"] == []
    assert "ended (failed); no board is held" in capsys.readouterr().err


def test_a_second_ctrl_c_stops_waiting_and_says_what_to_run(
    monkeypatch, capsys
):
    monkeypatch.setattr(_app, "_ABANDON_WAIT", 30.0)
    _past_cancelling(monkeypatch, [{"status": "running"}])

    def sleep(_s):
        raise KeyboardInterrupt

    monkeypatch.setattr(_app.time, "sleep", sleep)
    started = time.monotonic()
    _app._cancel_abandoned_job("t", "job-12345678", "k", "u")
    assert time.monotonic() - started < 5
    assert "mrg reset --session ID" in capsys.readouterr().err


def test_ctrl_c_during_the_upload_uses_the_same_cleanup(
    monkeypatch, app, fast_wait, capsys
):
    VaryingDocker(monkeypatch)
    _wire_server(monkeypatch, [])
    seen = []

    def upload(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(_client, "upload_bitstream", upload)
    monkeypatch.setattr(
        _app, "_cancel_abandoned_job", lambda name, job_id, *a: seen.append(job_id)
    )
    with pytest.raises(KeyboardInterrupt):
        app._program()
    assert seen == ["job-1"]


def test_ctrl_c_during_a_local_build_says_nothing_is_held(
    monkeypatch, app, capsys
):
    docker = VaryingDocker(monkeypatch)
    docker.interrupt = True
    _wire_server(monkeypatch, [])
    with pytest.raises(KeyboardInterrupt):  # App code still raises it
        app._program()
    assert "build stopped; nothing was reserved" in capsys.readouterr().err


# --- mrg: Ctrl-C is one line, exit 130 ----------------------------------------


def test_mrg_turns_ctrl_c_into_one_line_and_exit_130(monkeypatch, capsys):
    def interrupted(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(_cli, "cmd_jobs", interrupted)
    monkeypatch.setattr(sys, "argv", ["mrg", "jobs"])
    with pytest.raises(SystemExit) as info:
        _cli.main()
    assert info.value.code == 130
    err = capsys.readouterr().err
    assert err == "mrg: interrupted\n"
