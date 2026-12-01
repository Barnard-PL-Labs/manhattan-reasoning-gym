"""The server's ``poll_deadline_s``: used as the poll timeout unless the
caller set one. No network: requests is faked."""

from __future__ import annotations

import pytest

from manhattan_reasoning_gym import _client


class _Resp:
    def __init__(self, body):
        self._body = body
        self.ok = True
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


def _never_finishes(monkeypatch, job=None):
    """Poll a job that stays ``building``; the clock jumps 1 s per check.
    Returns the TimeoutError message, which names the deadline used."""
    body = {"status": "building", **(job or {})}
    monkeypatch.setattr(_client.requests, "get", lambda *a, **k: _Resp(body))
    monkeypatch.setattr(_client.time, "sleep", lambda *_: None)
    now = [0.0]

    def monotonic():
        now[0] += 1.0
        return now[0]

    monkeypatch.setattr(_client.time, "monotonic", monotonic)


def _deadline_used(monkeypatch, **kw):
    with pytest.raises(TimeoutError) as exc:
        _client.poll_job("j", "k", "u", **kw)
    return str(exc.value).split(" after ")[1].split("s,")[0]


def test_no_server_deadline_keeps_the_default(monkeypatch):
    monkeypatch.delenv("MRG_POLL_TIMEOUT", raising=False)
    monkeypatch.setattr(_client, "DEFAULT_POLL_TIMEOUT", 40.0)
    _never_finishes(monkeypatch)
    assert _deadline_used(monkeypatch) == "40.0"


def test_the_submit_responses_deadline_is_used(monkeypatch):
    monkeypatch.delenv("MRG_POLL_TIMEOUT", raising=False)
    monkeypatch.setattr(_client, "DEFAULT_POLL_TIMEOUT", 40.0)
    _never_finishes(monkeypatch)
    assert _deadline_used(monkeypatch, server_deadline_s=55) == "55.0"


def test_a_server_deadline_never_shortens_the_default(monkeypatch):
    """The client never polls less than it did before the field existed."""
    monkeypatch.delenv("MRG_POLL_TIMEOUT", raising=False)
    monkeypatch.setattr(_client, "DEFAULT_POLL_TIMEOUT", 40.0)
    _never_finishes(monkeypatch, {"poll_deadline_s": 25})
    assert _deadline_used(monkeypatch, server_deadline_s=25) == "40.0"


def test_time_spent_queued_does_not_count_against_the_server_deadline(
    monkeypatch,
):
    """poll_deadline_s excludes time queued for a build slot or a board: a
    job queued for longer than the whole budget is still waited for."""
    monkeypatch.delenv("MRG_POLL_TIMEOUT", raising=False)
    monkeypatch.setattr(_client, "DEFAULT_POLL_TIMEOUT", 10.0)
    monkeypatch.setattr(_client, "_BUILD_POLL_INTERVAL", 0.0)
    statuses = ["queued"] * 100 + ["building"] * 1000
    gets = []

    def get(*a, **k):
        gets.append(1)
        return _Resp({"status": statuses[len(gets) - 1], "poll_deadline_s": 20})

    monkeypatch.setattr(_client.requests, "get", get)
    monkeypatch.setattr(_client.time, "sleep", lambda *_: None)
    now = [0.0]

    def monotonic():
        now[0] += 1.0
        return now[0]

    monkeypatch.setattr(_client.time, "monotonic", monotonic)
    with pytest.raises(TimeoutError, match="'building'"):
        _client.poll_job("j", "k", "u")
    # Far more than the 20 s budget elapsed while queued, then ~20 s building.
    assert len(gets) > 100

    # A caller's own timeout is a hard wall clock, queued or not.
    gets.clear()
    with pytest.raises(TimeoutError, match="'queued'"):
        _client.poll_job("j", "k", "u", timeout=30.0)


def test_the_job_records_deadline_is_used(monkeypatch):
    monkeypatch.delenv("MRG_POLL_TIMEOUT", raising=False)
    monkeypatch.setattr(_client, "DEFAULT_POLL_TIMEOUT", 40.0)
    _never_finishes(monkeypatch, {"poll_deadline_s": 60})
    assert _deadline_used(monkeypatch, server_deadline_s=50) == "60.0"


def test_a_timeout_the_caller_set_wins(monkeypatch):
    monkeypatch.delenv("MRG_POLL_TIMEOUT", raising=False)
    _never_finishes(monkeypatch, {"poll_deadline_s": 60})
    assert _deadline_used(
        monkeypatch, timeout=30.0, server_deadline_s=25
    ) == "30.0"
    monkeypatch.setenv("MRG_POLL_TIMEOUT", "35")
    assert _deadline_used(monkeypatch, server_deadline_s=25) == "35.0"


@pytest.mark.parametrize("bad", [0, -5, True, "60", float("inf"), None])
def test_a_nonsense_server_deadline_is_ignored(monkeypatch, bad):
    monkeypatch.delenv("MRG_POLL_TIMEOUT", raising=False)
    monkeypatch.setattr(_client, "DEFAULT_POLL_TIMEOUT", 40.0)
    _never_finishes(monkeypatch, {"poll_deadline_s": bad})
    assert _deadline_used(monkeypatch, server_deadline_s=bad) == "40.0"


def test_submit_returns_the_id_with_the_servers_deadline(monkeypatch, tmp_path):
    design = tmp_path / "d.py"
    design.write_text("# design\n")
    for body, expected in (
        ({"job_id": "job-1", "poll_deadline_s": 21600}, 21600.0),
        ({"job_id": "job-1"}, None),
    ):
        monkeypatch.setattr(
            _client.requests, "post", lambda *a, _b=body, **k: _Resp(_b)
        )
        job_id = _client.submit(str(design), "k", "u")
        assert job_id == "job-1" and isinstance(job_id, str)
        assert job_id.poll_deadline_s == expected


def test_app_passes_the_servers_deadline_to_poll_job(monkeypatch):
    import manhattan_reasoning_gym as mrg

    seen = {}

    def fake_poll(job_id, api_key, api_url, timeout=None, on_poll=None, **kw):
        seen.update(timeout=timeout, **kw)
        return {"status": "complete", "session_id": "s"}

    monkeypatch.setattr(
        _client, "submit", lambda *a, **k: _client.SubmittedJob("job-1", 21600.0)
    )
    monkeypatch.setattr(_client, "poll_job", fake_poll)
    mrg.App("t", design="d.py", api_key="k")._program()
    assert seen == {"timeout": None, "server_deadline_s": 21600.0}
    # An explicit poll_timeout still goes through; poll_job lets it win.
    mrg.App("t", design="d.py", api_key="k", poll_timeout=7200.0)._program()
    assert seen["timeout"] == 7200.0
