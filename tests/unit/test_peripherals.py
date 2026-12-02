"""Board peripherals: App(peripherals=...), mrg run --peripheral, and
mrg peripherals. No network: requests is faked."""

from __future__ import annotations

import sys

import pytest

from manhattan_reasoning_gym import _app, _cli, _client

IMU = {
    "name": "mpu6050",
    "kind": "imu",
    "bus": "i2c",
    "address": "0x68",
    "io_voltage": "2.5V",
    "pins": {
        "scl": {"site": "E13", "header_pin": "J39.17"},
        "sda": {"site": "D13", "header_pin": "J39.16"},
    },
    "notes": "GY-521 on J39",
    "available": True,
}


ETHERNET = {
    "name": "lan8720",
    "kind": "ethernet",
    "part": "LAN8720",
    "header": "J40",
    "notes": None,
}


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self.ok = status < 400
        self._body = body
        self.reason = "x"

    def json(self):
        return self._body

    def raise_for_status(self):
        if not self.ok:
            raise _client.requests.HTTPError(response=self)


@pytest.fixture
def server(monkeypatch):
    """A fake orchestrator: GET /peripherals lists the IMU; POSTs are recorded."""
    seen = {"posts": []}

    def fake_get(url, headers, timeout):
        seen["get"] = url
        if seen.get("old_server"):
            return _Resp(404, {"detail": "Not Found"})
        return _Resp(200, {"peripherals": [IMU], "standard": [ETHERNET]})

    def fake_post(url, headers, timeout, **kwargs):
        seen["posts"].append((url, kwargs))
        return _Resp(202, {"job_id": "job-1", "poll_deadline_s": 60})

    monkeypatch.setattr(_client.requests, "get", fake_get)
    monkeypatch.setattr(_client.requests, "post", fake_post)
    return seen


@pytest.fixture
def design(tmp_path):
    path = tmp_path / "design.v"
    path.write_text("module m; endmodule\n")
    return str(path)


def test_list_peripherals(server):
    assert _client.list_peripherals("key", "https://api.example") == [IMU]
    assert server["get"] == "https://api.example/peripherals"


def test_an_old_server_says_it_has_no_peripherals(server):
    server["old_server"] = True
    with pytest.raises(_client.PeripheralsUnsupported):
        _client.list_peripherals("key", "https://api.example")


def test_submit_sends_the_request(server, design):
    _client.submit(design, "key", "https://api.example", peripherals=["mpu6050"])
    (_, kwargs), = server["posts"]
    assert kwargs["data"] == {"peripherals": "mpu6050"}


def test_submit_without_peripherals_sends_none(server, design):
    _client.submit(design, "key", "https://api.example")
    (_, kwargs), = server["posts"]
    assert kwargs["data"] is None


def test_reserve_local_build_sends_the_request(server):
    _client.reserve_local_build(
        "key", "https://api.example", flash_identity=True, peripherals=["mpu6050"]
    )
    (url, kwargs), = server["posts"]
    assert url.endswith("/builds/local")
    assert kwargs["json"] == {"peripherals": ["mpu6050"]}


def test_reserve_local_build_without_peripherals_has_no_body(server):
    _client.reserve_local_build("key", "https://api.example")
    (_, kwargs), = server["posts"]
    assert "json" not in kwargs


def test_app_normalizes_names(design):
    app = _app.App("t", design=design, api_key="k", peripherals=[" MPU6050", "mpu6050"])
    assert app.peripherals == ["mpu6050"]
    assert _app.App("t", design=design, api_key="k").peripherals == []
    one = _app.App("t", design=design, api_key="k", peripherals="bme280")
    assert one.peripherals == ["bme280"]


def test_program_checks_then_submits_the_request(server, design, monkeypatch):
    app = _app.App("t", design=design, api_key="k", peripherals=["mpu6050"])
    monkeypatch.setattr(app, "_wait_for_board", lambda job_id, **kw: None)
    app._program()
    assert server["get"].endswith("/peripherals")
    (_, kwargs), = server["posts"]
    assert kwargs["data"]["peripherals"] == "mpu6050"


def test_program_refuses_an_unknown_peripheral_before_building(server, design):
    app = _app.App("t", design=design, api_key="k", peripherals=["bme280"])
    with pytest.raises(ValueError, match="no board has bme280.*mpu6050"):
        app._program()
    assert server["posts"] == []  # nothing submitted


def test_program_refuses_a_server_that_would_ignore_the_request(server, design):
    server["old_server"] = True
    app = _app.App("t", design=design, api_key="k", peripherals=["mpu6050"])
    with pytest.raises(RuntimeError, match="does not support board peripherals"):
        app._program()
    assert server["posts"] == []


def test_program_without_peripherals_skips_the_check(server, design, monkeypatch):
    app = _app.App("t", design=design, api_key="k")
    monkeypatch.setattr(app, "_wait_for_board", lambda job_id, **kw: None)
    app._program()
    assert "get" not in server


def test_run_flag_is_repeatable(monkeypatch):
    captured = {}
    monkeypatch.setattr(_cli, "cmd_run", lambda args: captured.update(args=args))
    monkeypatch.setattr(
        sys,
        "argv",
        ["mrg", "run", "x.py", "--peripheral", "mpu6050", "--peripheral", "bme280"],
    )
    _cli.main()
    assert captured["args"].peripherals == ["mpu6050", "bme280"]


def test_mrg_peripherals_lists_names_and_pins(server, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["mrg", "peripherals", "--api-key", "k"])
    _cli.main()
    out = capsys.readouterr().out
    assert "mpu6050" in out and "imu" in out
    assert "E13" in out and "J39.17" in out
    assert "peripherals=[" in out
    assert "Standard on every board" in out and "ethernet (LAN8720, J40)" in out


def test_mrg_peripherals_json(server, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["mrg", "peripherals", "--api-key", "k", "--json"])
    _cli.main()
    out = capsys.readouterr().out
    assert '"name": "mpu6050"' in out and '"standard"' in out


def test_mrg_peripherals_on_an_old_server(server, monkeypatch):
    server["old_server"] = True
    monkeypatch.setattr(sys, "argv", ["mrg", "peripherals", "--api-key", "k"])
    with pytest.raises(SystemExit, match="does not support"):
        _cli.main()


def test_a_local_build_sends_the_request(monkeypatch, design):
    seen = {}

    def reserve(api_key, api_url, **kwargs):
        seen.update(kwargs)
        return {"job_id": "j1"}

    monkeypatch.setattr(_app._client, "reserve_local_build", reserve)
    _app._reserve_after_build("t", "k", "https://api.example", peripherals=["mpu6050"])
    assert seen == {"flash_identity": True, "peripherals": ["mpu6050"]}


def test_asking_for_standard_equipment_asks_for_nothing(server, design, monkeypatch):
    """Every board has the Ethernet module: it isn't refused, and isn't sent."""
    app = _app.App("t", design=design, api_key="k", peripherals=["lan8720", "mpu6050"])
    monkeypatch.setattr(app, "_wait_for_board", lambda job_id, **kw: None)
    app._program()
    (_, kwargs), = server["posts"]
    assert kwargs["data"]["peripherals"] == "mpu6050"


def test_mrg_status_shows_a_sessions_peripherals(monkeypatch, capsys):
    sessions = [
        {
            "session_id": "abcdef12-0000-0000-0000-000000000000",
            "state": "reserved",
            "created_at": None,
            "expires_at": "2026-12-01T12:00:00Z",
            "peripherals": ["mpu6050"],
        }
    ]
    monkeypatch.setattr(_cli._client, "list_sessions", lambda key, url: sessions)
    monkeypatch.setattr(_cli, "_print_server_version", lambda url: None)
    monkeypatch.setattr(_cli, "_print_active_builds", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["mrg", "status", "--api-key", "k"])
    _cli.main()
    assert "board has: mpu6050" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("entry", "now"),
    [
        ({"available": True}, True),
        ({"available": False}, False),
        ({"boards": 2, "free": 1}, True),  # a server from before `available`
        ({"boards": 1, "free": 0}, False),
        ({}, False),
    ],
)
def test_peripheral_available(entry, now):
    assert _client.peripheral_available(entry) is now


def test_mrg_peripherals_shows_availability_not_counts(server, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["mrg", "peripherals", "--api-key", "k"])
    _cli.main()
    out = capsys.readouterr().out
    assert "AVAILABLE NOW" in out and "yes" in out
    assert "BOARDS" not in out and "FREE" not in out
