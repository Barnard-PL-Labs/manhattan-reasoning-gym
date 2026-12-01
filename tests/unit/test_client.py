"""Unit tests for _client.submit()'s multipart form construction.

No network is used -- requests.post is faked to capture what would be sent.
"""

from __future__ import annotations

import pytest

from manhattan_reasoning_gym import _client


class _FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"job_id": "job-123"}


def test_submit_omits_top_when_not_given(monkeypatch, tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    seen = {}

    def fake_post(url, headers, files, data, timeout):
        seen["data"] = data
        return _FakeResponse()

    monkeypatch.setattr(_client.requests, "post", fake_post)
    _client.submit(str(design), "key", "https://api.example")
    assert seen["data"] is None


def test_submit_includes_top_when_given(monkeypatch, tmp_path):
    design = tmp_path / "design.v"
    design.write_text("module m; endmodule\n")
    seen = {}

    def fake_post(url, headers, files, data, timeout):
        seen["data"] = data
        return _FakeResponse()

    monkeypatch.setattr(_client.requests, "post", fake_post)
    _client.submit(str(design), "key", "https://api.example", top="echo_slave")
    assert seen["data"] == {"top": "echo_slave"}


def test_submit_combines_top_with_other_fields(monkeypatch, tmp_path):
    design = tmp_path / "design.v"
    design.write_text("module m; endmodule\n")
    seen = {}

    def fake_post(url, headers, files, data, timeout):
        seen["data"] = data
        return _FakeResponse()

    monkeypatch.setattr(_client.requests, "post", fake_post)
    _client.submit(
        str(design), "key", "https://api.example",
        top="echo_slave", sys_clk_freq=90_000_000,
    )
    assert seen["data"] == {"top": "echo_slave", "sys_clk_freq": "90000000"}


def test_submit_sends_command_and_project(monkeypatch, tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    seen = {}

    def fake_post(url, headers, files, data, timeout):
        seen["data"] = data
        return _FakeResponse()

    monkeypatch.setattr(_client.requests, "post", fake_post)
    _client.submit(str(design), "key", "https://api.example",
                   command="mrg run design.py", project="sat")
    assert seen["data"] == {"command": "mrg run design.py", "project": "sat"}


def test_submit_caps_command_and_project(monkeypatch, tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    seen = {}

    def fake_post(url, headers, files, data, timeout):
        seen["data"] = data
        return _FakeResponse()

    monkeypatch.setattr(_client.requests, "post", fake_post)
    _client.submit(str(design), "key", "https://api.example",
                   command="c" * 5000, project="p" * 500)
    assert len(seen["data"]["command"]) == 1000
    assert len(seen["data"]["project"]) == 100


class _Resp:
    def __init__(self, status_code=202, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _client.requests.HTTPError(str(self.status_code))

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def test_reclock_posts_the_rate_and_returns_the_snapped_variant(monkeypatch):
    seen = {}

    def fake_post(url, headers, json, timeout):
        seen.update(url=url, json=json)
        return _Resp(202, {"job_id": "j1", "fpga_id": 3, "sys_clk_freq": 85_714_286})

    monkeypatch.setattr(_client.requests, "post", fake_post)
    out = _client.reclock(3, "key", 86e6, "https://api.example")
    assert seen == {
        "url": "https://api.example/fpga/3/reclock",
        "json": {"sys_clk_freq": 86_000_000},
    }
    assert out["sys_clk_freq"] == 85_714_286


def test_reclock_surfaces_the_servers_reason(monkeypatch):
    detail = {"detail": {"error": "clock_not_available", "message": "Available: 100"}}
    monkeypatch.setattr(
        _client.requests, "post", lambda url, headers, json, timeout: _Resp(422, detail)
    )
    try:
        _client.reclock(3, "key", 110_000_000, "https://api.example")
    except _client.ReclockError as exc:
        assert str(exc) == "Available: 100"
    else:
        raise AssertionError("expected ReclockError")


def test_wait_job_returns_once_the_job_is_terminal(monkeypatch):
    statuses = iter(["queued", "running", "complete"])
    monkeypatch.setattr(
        _client, "get_job", lambda job_id, key, url: {"status": next(statuses)}
    )
    monkeypatch.setattr(_client.time, "sleep", lambda _s: None)
    assert _client.wait_job("j1", "key", "https://api.example")["status"] == "complete"


def test_submit_sends_the_solve_cycle_counter_only_when_asked(monkeypatch, tmp_path):
    design = tmp_path / "design.py"
    design.write_text("# design\n")
    seen = []

    def fake_post(url, headers, files, data, timeout):
        seen.append(data)
        return _FakeResponse()

    monkeypatch.setattr(_client.requests, "post", fake_post)
    _client.submit(str(design), "key", "https://api.example")
    _client.submit(str(design), "key", "https://api.example", solve_cycle_counter=True)
    assert seen[0] is None
    assert seen[1] == {"solve_cycle_counter": "true"}


_HTTP_METHODS = {"get", "post", "put", "delete", "patch", "head", "request"}


def test_every_request_has_a_timeout():
    """`requests` waits forever by default, so a silently dropped connection would hang
    the caller (a competition run froze on a board read this way). Every requests call
    in the SDK must pass timeout=."""
    import ast
    from pathlib import Path

    pkg = Path(_client.__file__).parent
    missing = []
    for path in sorted(pkg.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "requests"
                and node.func.attr in _HTTP_METHODS
                and not any(k.arg == "timeout" for k in node.keywords)
            ):
                missing.append(f"{path.name}:{node.lineno}")
    assert missing == []


def test_board_read_times_out_instead_of_hanging(monkeypatch):
    seen = {}

    def fake_post(url, headers, json, timeout):
        seen["timeout"] = timeout
        raise _client.requests.exceptions.ReadTimeout("no answer")

    monkeypatch.setattr(_client.requests, "post", fake_post)
    try:
        _client.read(1, "key", 0, 1, "https://api.example")
    except _client.requests.exceptions.Timeout:
        pass
    else:
        raise AssertionError("expected a timeout")
    assert seen["timeout"] == _client._REQUEST_TIMEOUT


@pytest.mark.parametrize("given", [None, 3])
def test_list_jobs_sends_one_timeout(monkeypatch, given):
    """`mrg status` passes its own timeout; the default must not be sent beside it."""
    sent = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return []

    def get(url, **kwargs):
        sent.append(kwargs["timeout"])
        return Response()

    monkeypatch.setattr(_client.requests, "get", get)
    kw = {} if given is None else {"timeout": given}
    assert _client.list_jobs("k", "https://example.invalid", **kw) == []
    assert sent == [_client._REQUEST_TIMEOUT if given is None else given]
