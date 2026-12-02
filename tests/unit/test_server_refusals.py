"""Server refusals (e.g. 429 board_quota_exceeded): `mrg run` reports them
as one `error: ...` line, not a traceback.

No network: requests are faked.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
import requests

from manhattan_reasoning_gym import _app, _cli, _client

API = "https://api.example"
QUOTA_MESSAGE = (
    "Board quota exceeded. You hold 0 board(s) and have 3 build(s) waiting "
    "for one; 3 allowed. Release a board or cancel a build before requesting "
    "another."
)


class _Resp:
    def __init__(self, status, body=None, reason=""):
        self.status_code = status
        self._body = body
        self.reason = reason
        self.ok = status < 400

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"{self.status_code}", response=self)


def test_a_refusal_after_the_build_says_where_the_bitstream_is(
    monkeypatch, tmp_path
):
    bit = tmp_path / "design.bit"

    def reserve(*_a, **_k):
        raise _client.LocalBuildAPIError(429, "board_quota_exceeded", QUOTA_MESSAGE)

    monkeypatch.setattr(_client, "reserve_local_build", reserve)
    with pytest.raises(_client.LocalBuildAPIError) as info:
        _app._reserve_after_build("t", "key", API, bit)
    exc = info.value
    assert exc.message == QUOTA_MESSAGE
    assert exc.bitstream == bit
    assert str(exc) == (
        f"{QUOTA_MESSAGE[:-1]}. The bitstream was built and kept at {bit} "
        "(429 board_quota_exceeded)"
    )


# -- mrg run: one error line --------------------------------------------------


def _cmd_run(monkeypatch, exc):
    class _FakeApp:
        top = None
        local = None
        api_url = API
        api_key = "k"
        ran = False

        def _program(self):
            raise exc

        def _entrypoint(self):
            self.ran = True

    fake = _FakeApp()
    monkeypatch.setattr(
        _cli, "_load_user_module", lambda path: _app._registry.append(fake)
    )
    args = argparse.Namespace(
        file="app.py", fpga_id=None, session=None, sys_clk_freq=None,
        timing_target_mhz=None, top=None, api_url=None, api_key=None,
        no_program=False, transport=None, local=None,
    )
    try:
        _cli.cmd_run(args)
    finally:
        _app._registry.clear()
    return fake


def test_mrg_run_reports_a_quota_refusal_after_a_build(monkeypatch):
    bit = Path("/work/build/t/design.bit")
    exc = _client.LocalBuildAPIError(
        429, "board_quota_exceeded", QUOTA_MESSAGE, bitstream=bit
    )
    with pytest.raises(SystemExit) as info:
        _cmd_run(monkeypatch, exc)
    assert info.value.code == (
        f"error: {QUOTA_MESSAGE} (429 board_quota_exceeded)\n"
        "  see 'mrg status'; 'mrg reset --session ID' releases a board, "
        "'mrg cancel JOB' cancels a build\n"
        f"  the bitstream was built and is kept at {bit}; run the same "
        "command again to flash it (an unchanged design isn't rebuilt)"
    )


def test_mrg_run_reports_a_quota_refusal_before_a_build(monkeypatch):
    exc = _client.LocalBuildAPIError(402, "quota_exhausted", "Build minutes spent.")
    with pytest.raises(SystemExit) as info:
        _cmd_run(monkeypatch, exc)
    assert info.value.code == "error: Build minutes spent. (402 quota_exhausted)"


def _http_error(status, body):
    return requests.HTTPError(str(status), response=_Resp(status, body))


def test_mrg_run_reports_a_cloud_submit_refusal(monkeypatch):
    # POST /submit raises requests.HTTPError (raise_for_status), not
    # LocalBuildAPIError; the same refusal reads the same way.
    exc = _http_error(429, {"detail": {
        "error": "board_quota_exceeded", "message": QUOTA_MESSAGE,
    }})
    with pytest.raises(SystemExit) as info:
        _cmd_run(monkeypatch, exc)
    assert info.value.code.startswith(
        f"error: {QUOTA_MESSAGE} (429 board_quota_exceeded)\n  see 'mrg status'"
    )


@pytest.mark.parametrize("exc", [
    _client.LocalBuildAPIError(401, "http_error", "Unauthorized"),
    _http_error(401, {"detail": "Invalid API key"}),
])
def test_mrg_run_says_to_sign_in(monkeypatch, exc):
    with pytest.raises(SystemExit) as info:
        _cmd_run(monkeypatch, exc)
    assert "run 'mrg login'" in info.value.code


@pytest.mark.parametrize("exc", [
    # A server crash, and an error without the server's code: still bugs.
    _http_error(500, {"detail": {"error": "internal", "message": "boom"}}),
    _http_error(502, None),
    _http_error(422, {"detail": [{"loc": ["body", "file"], "msg": "required"}]}),
    _client.LocalBuildAPIError(500, "http_error", "Internal Server Error"),
    _client.LocalBuildAPIError(400, "http_error", "Bad Request"),
])
def test_mrg_run_keeps_the_traceback_for_unexpected_errors(monkeypatch, exc):
    with pytest.raises(type(exc)):
        _cmd_run(monkeypatch, exc)


def test_mrg_run_does_not_catch_other_exceptions(monkeypatch):
    class _Other(Exception):
        pass

    with pytest.raises(_Other):
        _cmd_run(monkeypatch, _Other())
