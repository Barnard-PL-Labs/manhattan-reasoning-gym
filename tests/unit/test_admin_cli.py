"""`mrg admin`: the physical-stack view and board online/offline toggles."""

import argparse
from unittest.mock import Mock

import pytest
import requests

from manhattan_reasoning_gym import _cli, _client

STACK = [
    {"fpga_id": 4, "state": "error", "online": False, "jtag_present": True,
     "network_up": False, "owner": None,
     "errors_last_3_days": 14},
    {"fpga_id": 2, "state": "idle", "online": True, "jtag_present": True,
     "network_up": None, "owner": None,
     "errors_last_3_days": 0},
    {"fpga_id": 0, "state": "reserved", "online": True, "jtag_present": None,
     "network_up": True, "owner": "alice"},
]


def _args(action=None, fpga_ids=(), json=False, reason=None):
    return argparse.Namespace(
        action=action, fpga_ids=list(fpga_ids), json=json, reason=reason
    )


@pytest.fixture(autouse=True)
def creds(monkeypatch):
    monkeypatch.setattr(_cli, "_creds", lambda args: ("key", "https://example"))


def _http_error(status: int, body=None) -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code = status
    resp._content = b"{}" if body is None else body
    return requests.HTTPError(response=resp)


def test_stack_prints_boards_top_first_with_offline_marked(monkeypatch, capsys):
    monkeypatch.setattr(_client, "admin_list_fpgas", lambda *a: STACK)
    _cli.cmd_admin(_args())  # not a tty under pytest: prints and exits
    out = capsys.readouterr().out
    assert out.index("FPGA 4") < out.index("FPGA 2") < out.index("FPGA 0")
    assert "OFFLINE" in out
    assert "offline (no new builds): 4" in out
    # every row of the box is the same width
    widths = {len(line) for line in out.splitlines() if line.startswith("  │")}
    assert len(widths) == 1


def test_stack_shows_each_boards_recent_errors(monkeypatch, capsys):
    monkeypatch.setattr(_client, "admin_list_fpgas", lambda *a: STACK)
    _cli.cmd_admin(_args())
    rows = {
        line.split()[2]: line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("  │")
    }
    assert "errors 3d 14 " in rows["4"]
    assert "errors 3d 0 " in rows["2"]
    assert "errors 3d - " in rows["0"]  # a server that doesn't send a count


@pytest.mark.parametrize("action,online", [("offline", False), ("online", True)])
def test_online_offline_toggle_each_board(monkeypatch, capsys, action, online):
    calls = Mock(side_effect=lambda i, o, *a, **k: {"fpga_id": i, "state": "idle"})
    monkeypatch.setattr(_client, "set_fpga_online", calls)
    _cli.cmd_admin(_args(action, [4, 2]))
    assert [c.args[:2] for c in calls.call_args_list] == [(4, online), (2, online)]
    assert capsys.readouterr().out.count(action) == 2


def test_offline_of_a_busy_board_says_the_session_finishes(monkeypatch, capsys):
    monkeypatch.setattr(
        _client, "set_fpga_online", lambda *a, **k: {"fpga_id": 0, "state": "reserved"}
    )
    _cli.cmd_admin(_args("offline", [0]))
    assert "current session finishes first" in capsys.readouterr().out


def test_action_needs_ids():
    with pytest.raises(SystemExit, match="needs at least one FPGA id"):
        _cli.cmd_admin(_args("offline"))


def test_non_admin_gets_a_clean_refusal(monkeypatch):
    def refuse(*a):
        raise _http_error(403)

    monkeypatch.setattr(_client, "admin_list_fpgas", refuse)
    with pytest.raises(SystemExit, match="admins only"):
        _cli.cmd_admin(_args())


def test_unknown_board_reports_the_servers_message(monkeypatch):
    def missing(*a, **k):
        raise _http_error(
            404, b'{"detail": {"message": "FPGA 9 is not a live board."}}'
        )

    monkeypatch.setattr(_client, "set_fpga_online", missing)
    with pytest.raises(SystemExit, match="FPGA 9 is not a live board"):
        _cli.cmd_admin(_args("offline", [9]))


def test_interactive_toggle_confirms_then_flips(monkeypatch, capsys):
    monkeypatch.setattr(_client, "admin_list_fpgas", lambda *a: STACK)
    calls = Mock(return_value={"fpga_id": 4, "state": "error"})
    monkeypatch.setattr(_client, "set_fpga_online", calls)
    answers = iter(["4", "y", "checked: 5/5 flashes", "q"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    _cli._admin_interactive("key", "https://example")
    calls.assert_called_once_with(  # 4 was offline
        4, True, "key", "https://example", reason="checked: 5/5 flashes"
    )


def test_interactive_declined_confirmation_changes_nothing(monkeypatch):
    monkeypatch.setattr(_client, "admin_list_fpgas", lambda *a: STACK)
    calls = Mock()
    monkeypatch.setattr(_client, "set_fpga_online", calls)
    answers = iter(["2", "n", "q"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    _cli._admin_interactive("key", "https://example")
    calls.assert_not_called()


def test_reason_goes_with_each_change(monkeypatch):
    calls = Mock(return_value={"fpga_id": 6, "state": "idle"})
    monkeypatch.setattr(_client, "set_fpga_online", calls)
    _cli.cmd_admin(_args("online", [6], reason="  5/5 flashes OK  "))
    calls.assert_called_once_with(
        6, True, "key", "https://example", reason="5/5 flashes OK"
    )


def test_reason_without_an_action_is_an_error():
    with pytest.raises(SystemExit, match="--reason goes with"):
        _cli.cmd_admin(_args(reason="x"))


def test_client_sends_the_reason_as_json(monkeypatch):
    sent = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"fpga_id": 6}

    def post(url, **kw):
        sent.update(url=url, **kw)
        return Resp()

    monkeypatch.setattr(_client.requests, "post", post)
    _client.set_fpga_online(6, False, "k", "https://x", reason="flaky")
    assert sent["url"] == "https://x/fpga/6/offline"
    assert sent["json"] == {"reason": "flaky"}
    _client.set_fpga_online(6, True, "k", "https://x")
    assert sent["json"] is None
