"""What `mrg run` and friends print: one-line user errors, the job and
session ids, the session list when one must be picked, `mrg --version`.
No network: the client is faked."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from importlib.metadata import version

import pytest

import manhattan_reasoning_gym as mrg
from manhattan_reasoning_gym import _app, _cli, _client

SESSION = "5f0c6f1e-2b7a-4c1e-9d8f-3a2b1c0d9e8f"
OTHER = "a1b2c3d4-0000-4000-8000-000000000000"


def _main(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["mrg", *argv])
    _cli.main()


def _load_app(monkeypatch, tmp_path, **kw):
    design = tmp_path / "design.py"
    design.write_text("# design\n")

    def load(path):
        app = _app.App("t", design=str(design), api_key="k", **kw)
        app.local_entrypoint()(lambda: None)

    monkeypatch.setattr(_cli, "_load_user_module", load)
    monkeypatch.setattr(
        _client, "submit", lambda *a, **k: pytest.fail("submitted")
    )


# --- user errors are one line, not a traceback ---------------------------------


def test_bad_mrg_build_is_one_line(monkeypatch, tmp_path):
    _load_app(monkeypatch, tmp_path)
    monkeypatch.setenv("MRG_BUILD", "both")
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch, ["run", "app.py"])
    assert info.value.code == (
        "error: $MRG_BUILD must be local, cloud or auto, got 'both'"
    )


def test_unknown_peripheral_is_one_line(monkeypatch, tmp_path):
    _load_app(monkeypatch, tmp_path)
    monkeypatch.setattr(
        _client, "peripheral_catalog",
        lambda key, url: {"standard": [], "peripherals": [{"name": "mpu6050"}]},
    )
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch, ["run", "app.py", "--peripheral", "nosuchthing"])
    msg = str(info.value.code)
    assert msg.startswith("error: no board has nosuchthing.")
    assert "mpu6050" in msg and "\n" not in msg


def test_other_value_errors_still_raise(monkeypatch, tmp_path):
    """Only the user-error types become one line; a bug keeps its traceback."""
    _load_app(monkeypatch, tmp_path)

    def boom(self):
        raise ValueError("a bug")

    monkeypatch.setattr(_app.App, "_program", boom)
    with pytest.raises(ValueError, match="a bug"):
        _main(monkeypatch, ["run", "app.py"])


def test_no_docker_in_the_cli_leads_with_the_cloud_flag(monkeypatch, tmp_path):
    from manhattan_reasoning_gym import _build_choice

    _load_app(monkeypatch, tmp_path)
    monkeypatch.delenv("MRG_BUILD", raising=False)
    monkeypatch.setattr(_build_choice.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch, ["run", "app.py"])
    msg = str(info.value.code)
    assert msg.startswith("error: Docker not found.")
    assert msg.index("--cloud") < msg.index("local=False")


# --- job and session ids -----------------------------------------------------------


@pytest.fixture
def app(tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    app = _app.App("t", design=str(design), api_key="k")
    yield app
    _app._registry.remove(app)


def test_the_wait_prints_the_job_id_and_the_ready_line_the_session(
    app, monkeypatch, capsys
):
    monkeypatch.setattr(_client, "poll_job", lambda *a, **k: {"session_id": SESSION})
    app._wait_for_board("9f8e7d6c-1111-4222-8333-444455556666")
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "[t] job 9f8e7d6c"
    assert "ready" in out[-1] and out[-1].endswith(f"session {SESSION[:8]}")


# --- mrg reset with several sessions ------------------------------------------------


def test_reset_with_several_sessions_lists_them(monkeypatch):
    now = datetime.now(UTC)
    sessions = [
        {"session_id": SESSION, "state": "reserved",
         "created_at": (now - timedelta(minutes=5)).isoformat(),
         "peripherals": ["mpu6050"]},
        {"session_id": OTHER, "state": "reserved",
         "created_at": (now - timedelta(hours=2)).isoformat()},
    ]
    monkeypatch.setattr(_cli._client, "list_sessions", lambda key, url: sessions)
    monkeypatch.setattr(
        _cli._client, "reset_session", lambda *a: pytest.fail("reset")
    )
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch, ["reset", "--api-key", "k"])
    lines = str(info.value.code).splitlines()
    assert lines[0] == "error: you hold several sessions; pick one with --session:"
    assert lines[1].startswith(f"  {SESSION[:8]}  held for 00:0")
    assert lines[1].endswith("board has: mpu6050")
    assert lines[2].startswith(f"  {OTHER[:8]}  held for 0")
    assert "board has" not in lines[2]


# --- mrg status --session ---------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [["status", SESSION[:8]], ["status", "--session", SESSION[:8]],
     ["status", SESSION[:8], "--session", SESSION[:8]]],
)
def test_status_takes_the_session_either_way(monkeypatch, capsys, argv):
    monkeypatch.setattr(
        _cli._client, "list_sessions",
        lambda key, url: [{"session_id": SESSION}, {"session_id": OTHER}],
    )
    asked = []
    monkeypatch.setattr(
        _cli._client, "get_session",
        lambda sid, key, url: asked.append(sid) or {"session_id": sid},
    )
    _main(monkeypatch, [*argv, "--api-key", "k", "--json"])
    assert asked == [SESSION]


def test_status_with_two_different_sessions_is_an_error(monkeypatch):
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch, ["status", SESSION[:8], "--session", OTHER[:8],
                            "--api-key", "k"])
    assert "give the session once" in str(info.value.code)


# --- versions ------------------------------------------------------------------------


def test_package_version():
    assert mrg.__version__ == version("manhattan-reasoning-gym")


def test_mrg_version(monkeypatch, capsys):
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch, ["--version"])
    assert info.value.code == 0
    assert capsys.readouterr().out.strip() == f"mrg {mrg.__version__}"
