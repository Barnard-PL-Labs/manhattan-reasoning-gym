"""App.solve_cycles(), design_clock_hz and the solve_cycle_counter request."""

from __future__ import annotations

import pytest

from manhattan_reasoning_gym import _app, _client
from manhattan_reasoning_gym._app import App


@pytest.fixture
def app(monkeypatch):
    monkeypatch.delenv("MRG_SOLVE_CYCLE_COUNTER", raising=False)
    a = App("t", design="design.py", api_key="k", session="s-1")
    yield a
    _app._registry.remove(a)


def _reads(app, monkeypatch, values):
    seen = []
    it = iter(values)

    def fake_read(addr, count=1):
        seen.append(addr)
        return next(it)

    monkeypatch.setattr(app, "read", fake_read)
    return seen


def test_reads_hi_lo_hi(app, monkeypatch):
    seen = _reads(app, monkeypatch, [1, 5, 1])
    assert app.solve_cycles() == (1 << 32) | 5
    assert seen == [0x2C, 0x28, 0x2C]


def test_retries_when_the_high_half_moved(app, monkeypatch):
    seen = _reads(app, monkeypatch, [1, 0xFFFFFFFF, 2, 2, 3, 2])
    assert app.solve_cycles() == (2 << 32) | 3
    assert len(seen) == 6


def test_off_by_default_and_env_turns_it_on(app, monkeypatch):
    assert app.solve_cycle_counter is False
    monkeypatch.setenv("MRG_SOLVE_CYCLE_COUNTER", "1")
    b = App("t2", design="design.py", api_key="k")
    try:
        assert b.solve_cycle_counter is True
    finally:
        _app._registry.remove(b)


def test_program_sends_the_request(app, monkeypatch):
    sent = {}

    def fake_submit(design, api_key, api_url, **kw):
        sent.update(kw)
        return "job-1"

    monkeypatch.setattr(_client, "submit", fake_submit)
    monkeypatch.setattr(app, "_wait_for_board", lambda job_id: None)
    app._program()
    assert "solve_cycle_counter" not in sent
    app.solve_cycle_counter = True
    app._program()
    assert sent["solve_cycle_counter"] is True


def test_the_flashed_jobs_clock_is_kept(app, monkeypatch):
    monkeypatch.setattr(
        _client,
        "poll_job",
        lambda *a, **k: {
            "session_id": "s-2",
            "design_clock_hz": 49_846_153.8,
            "solve_cycle_counter": True,
        },
    )
    app.solve_cycle_counter = True
    app._wait_for_board("job-1")
    assert app.session_id == "s-2"
    assert app.design_clock_hz == 49_846_153.8
    assert app.has_solve_cycle_counter is True


def test_a_server_without_the_counter_is_warned_about(app, monkeypatch, capsys):
    monkeypatch.setattr(_client, "poll_job", lambda *a, **k: {"session_id": "s-2"})
    app.solve_cycle_counter = True
    app._wait_for_board("job-1")
    assert app.design_clock_hz is None
    assert app.has_solve_cycle_counter is False
    assert "did not report building it" in capsys.readouterr().out


def test_reclock_updates_the_design_clock(app, monkeypatch):
    app._programmed = True
    monkeypatch.setattr(
        _client,
        "reclock",
        lambda *a, **k: {"job_id": "j", "sys_clk_freq": 54_000_000},
    )
    monkeypatch.setattr(_client, "wait_job", lambda *a, **k: {"status": "complete"})
    assert app.reclock(54e6) == 54_000_000
    assert app.design_clock_hz == 54_000_000.0
