"""`mrg job`, `mrg jobs` and `mrg status` never show which board a session is on.

The server sends ``fpga_id`` to admins only. These commands print the same
thing for every caller, so an admin's output must not carry it either; board
ids belong to ``mrg admin`` and ``mrg status --board/--boards``.
"""

from __future__ import annotations

import argparse
import json

import pytest

from manhattan_reasoning_gym import _cli, _client

JOB = {
    "job_id": "11111111-2222-3333-4444-555555555555",
    "fpga_id": 3,  # what an admin is sent
    "session_id": "5f0c6f1e-2b7a-4c1e-9d8f-3a2b1c0d9e8f",
    "type": "build_and_program",
    "status": "complete",
    "created_at": "2026-11-29T09:15:47Z",
    "updated_at": "2026-11-29T09:19:30Z",
    "build_stage": None,
}
SESSION = {
    "session_id": "5f0c6f1e-2b7a-4c1e-9d8f-3a2b1c0d9e8f",
    "fpga_id": 3,
    "state": "reserved",
    "created_at": "2026-11-29T09:19:30Z",
    "expires_at": "2026-11-29T10:19:30Z",
    "current_job_id": None,
}


@pytest.fixture(autouse=True)
def creds(monkeypatch):
    monkeypatch.setattr(_cli, "_creds_optional", lambda args: ("key", "https://x"))
    monkeypatch.setattr(_cli, "_creds", lambda args: ("key", "https://x"))
    monkeypatch.setattr(_cli, "_print_server_version", lambda *a: None)
    monkeypatch.setattr(_client, "get_health", lambda *a, **k: {})


@pytest.mark.parametrize("as_json", [False, True])
def test_job_hides_the_board(monkeypatch, capsys, as_json):
    monkeypatch.setattr(_cli, "_job_id", lambda args, k, u: JOB["job_id"])
    monkeypatch.setattr(_client, "get_job", lambda *a: dict(JOB))
    _cli.cmd_job(argparse.Namespace(job_id=JOB["job_id"], json=as_json))
    out = capsys.readouterr().out
    assert "board" not in out
    assert "fpga_id" not in out
    if as_json:
        assert json.loads(out)["session_id"] == JOB["session_id"]


def test_jobs_json_hides_the_board(monkeypatch, capsys):
    monkeypatch.setattr(_client, "list_jobs", lambda *a, **k: [dict(JOB)])
    _cli.cmd_jobs(argparse.Namespace(json=True, status=None))
    assert "fpga_id" not in capsys.readouterr().out


@pytest.mark.parametrize("as_json", [False, True])
def test_status_hides_the_board(monkeypatch, capsys, as_json):
    monkeypatch.setattr(_client, "list_sessions", lambda *a: [dict(SESSION)])
    monkeypatch.setattr(_client, "list_jobs", lambda *a, **k: [])
    _cli.cmd_status(
        argparse.Namespace(session=None, json=as_json, board=None, boards=False)
    )
    out = capsys.readouterr().out
    assert "fpga_id" not in out
    assert "board:" not in out


def test_admin_board_view_keeps_the_id(monkeypatch, capsys):
    monkeypatch.setattr(
        _client, "get_fpga", lambda *a: {"fpga_id": 3, "state": "idle", "session": None}
    )
    _cli.cmd_status(argparse.Namespace(session=None, json=True, board=3, boards=False))
    assert json.loads(capsys.readouterr().out)["fpga_id"] == 3
