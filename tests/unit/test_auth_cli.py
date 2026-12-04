import argparse

import pytest
import requests

from manhattan_reasoning_gym import _cli, _client, _credentials

URL = "https://api.test"
_REAL_START = _client.cli_login_start


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    from manhattan_reasoning_gym import _oauth

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MRG_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("MRG_GITHUB_CLIENT_ID", raising=False)
    # Neutralize the baked-in client id so tests pick the path explicitly and
    # never touch real GitHub; device-flow tests set client_id themselves.
    monkeypatch.setattr(_oauth, "DEFAULT_CLIENT_ID", "")
    # An older server (no link login) unless a test says otherwise, and no
    # real sleeping while polling.
    monkeypatch.setattr(_client, "cli_login_start", _unsupported)
    monkeypatch.setattr(_cli.time, "sleep", lambda _s: None)
    return tmp_path


def _unsupported(api_url):
    raise _client.LinkLoginUnsupported(api_url)


def _ns(**kw):
    kw.setdefault("api_url", URL)
    kw.setdefault("api_key", None)
    kw.setdefault("client_id", None)
    kw.setdefault("github_token", None)
    kw.setdefault("no_browser", True)
    kw.setdefault("wait", True)
    return argparse.Namespace(**kw)


# ── login ──────────────────────────────────────────────────────────────────

def test_login_with_flag_stores_key(monkeypatch, capsys):
    seen = {}

    def fake_exchange(token, url):
        seen["token"], seen["url"] = token, url
        return {"api_key": "mint-abc", "github_username": "octocat"}

    monkeypatch.setattr(_client, "exchange_github_token", fake_exchange)

    _cli.cmd_login(_ns(github_token="ghp_fake"))

    assert seen == {"token": "ghp_fake", "url": URL}
    assert _credentials.load(URL) == "mint-abc"
    assert "octocat" in capsys.readouterr().out


def test_login_reads_github_token_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_env")
    captured = {}
    monkeypatch.setattr(
        _client, "exchange_github_token",
        lambda token, url: captured.update(token=token)
        or {"api_key": "k", "github_username": "u"},
    )
    _cli.cmd_login(_ns(github_token=None))
    assert captured["token"] == "ghp_env"


def test_login_no_token_exits(monkeypatch):
    # No flag, no env, no client id, and an empty prompt.
    monkeypatch.setattr(_cli.getpass, "getpass", lambda *_: "")
    with pytest.raises(SystemExit):
        _cli.cmd_login(_ns(github_token=None))


def test_login_uses_device_flow_when_client_id_set(monkeypatch):
    from manhattan_reasoning_gym import _oauth

    seen = {}
    monkeypatch.setattr(_oauth, "device_flow_token", lambda cid, **k: "gho_oauth")

    def fake_exchange(token, url):
        seen["token"] = token
        return {"api_key": "mint", "github_username": "octocat"}

    monkeypatch.setattr(_client, "exchange_github_token", fake_exchange)

    _cli.cmd_login(_ns(client_id="cid123"))

    assert seen["token"] == "gho_oauth"           # OAuth token was exchanged
    assert _credentials.load(URL) == "mint"


def test_login_pat_flag_takes_precedence_over_device_flow(monkeypatch):
    from manhattan_reasoning_gym import _oauth

    def boom(*a, **k):
        raise AssertionError("device flow should not run when a PAT is given")

    monkeypatch.setattr(_oauth, "device_flow_token", boom)
    captured = {}
    monkeypatch.setattr(
        _client, "exchange_github_token",
        lambda t, u: captured.update(token=t)
        or {"api_key": "k", "github_username": "u"},
    )

    _cli.cmd_login(_ns(github_token="ghp_pat", client_id="cid123"))
    assert captured["token"] == "ghp_pat"


def test_login_exchange_failure_exits_and_stores_nothing(monkeypatch):
    resp = requests.Response()
    resp.status_code = 403

    def boom(token, url):
        raise requests.HTTPError(response=resp)

    monkeypatch.setattr(_client, "exchange_github_token", boom)

    with pytest.raises(SystemExit):
        _cli.cmd_login(_ns(github_token="ghp_fake"))
    assert _credentials.load(URL) is None


# ── link login ─────────────────────────────────────────────────────────────

_START = {
    "url": "https://app.test/#/cli-login?id=abc",
    "poll_token": "secret-poll",
    "interval": 2,
    "expires_in": 600,
}


def _link_server(monkeypatch, statuses):
    """Fake /auth/cli: start succeeds; each poll returns the next status."""
    polls = []
    monkeypatch.setattr(_client, "cli_login_start", lambda url: dict(_START))

    def poll(token, url):
        polls.append(token)
        status = statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        if status == "ok":
            return {
                "status": "ok",
                "api_key": "mint-link",
                "github_username": "octocat",
            }
        return {"status": status}

    monkeypatch.setattr(_client, "cli_login_poll", poll)
    return polls


def test_link_login_is_the_default(monkeypatch, capsys):
    polls = _link_server(monkeypatch, ["pending", "pending", "ok"])
    _cli.cmd_login(_ns())
    out = capsys.readouterr().out
    assert _START["url"] in out
    assert "secret-poll" not in out
    assert polls == ["secret-poll"] * 3
    assert _credentials.load(URL) == "mint-link"
    assert "octocat" in out


def test_link_login_rides_out_a_network_blip(monkeypatch):
    _link_server(monkeypatch, [requests.ConnectionError("blip"), "ok"])
    _cli.cmd_login(_ns())
    assert _credentials.load(URL) == "mint-link"


@pytest.mark.parametrize(
    ("status", "message"),
    [("denied", "cancelled"), ("expired", "expired")],
)
def test_link_login_denied_or_expired_exits(monkeypatch, status, message):
    _link_server(monkeypatch, ["pending", status])
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_login(_ns())
    assert message in str(exc.value.code)
    assert _credentials.load(URL) is None


def test_link_login_gives_up_at_the_deadline(monkeypatch):
    _link_server(monkeypatch, ["pending"] * 10)
    ticks = iter(range(0, 10_000, 400))
    monkeypatch.setattr(_cli.time, "monotonic", lambda: next(ticks))
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_login(_ns())
    assert "expired" in str(exc.value.code)


def test_link_login_start_failure_exits(monkeypatch):
    def down(url):
        raise requests.ConnectionError("no route")

    monkeypatch.setattr(_client, "cli_login_start", down)
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_login(_ns())
    assert "could not start login" in str(exc.value.code)


def test_refused_github_token_env_falls_through_to_link(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "proxy-placeholder")
    resp = requests.Response()
    resp.status_code = 403

    def refuse(token, url):
        raise requests.HTTPError(response=resp)

    monkeypatch.setattr(_client, "exchange_github_token", refuse)
    _link_server(monkeypatch, ["ok"])
    _cli.cmd_login(_ns())
    assert "refused $GITHUB_TOKEN" in capsys.readouterr().err
    assert _credentials.load(URL) == "mint-link"


def test_github_token_env_server_error_still_exits(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_env")
    resp = requests.Response()
    resp.status_code = 500

    def broken(token, url):
        raise requests.HTTPError(response=resp)

    monkeypatch.setattr(_client, "exchange_github_token", broken)
    _link_server(monkeypatch, ["ok"])
    with pytest.raises(SystemExit):
        _cli.cmd_login(_ns())
    assert _credentials.load(URL) is None


def test_client_id_skips_the_link(monkeypatch):
    from manhattan_reasoning_gym import _oauth

    def no_link(url):
        raise AssertionError("--client-id asks for the device flow")

    monkeypatch.setattr(_client, "cli_login_start", no_link)
    monkeypatch.setattr(_oauth, "device_flow_token", lambda cid, **k: "gho")
    monkeypatch.setattr(
        _client, "exchange_github_token",
        lambda t, u: {"api_key": "dev", "github_username": "u"},
    )
    _cli.cmd_login(_ns(client_id="cid123"))
    assert _credentials.load(URL) == "dev"


def test_older_server_falls_back_to_device_flow(monkeypatch):
    from manhattan_reasoning_gym import _oauth

    monkeypatch.setattr(_oauth, "DEFAULT_CLIENT_ID", "builtin")
    monkeypatch.setattr(_oauth, "device_flow_token", lambda cid, **k: "gho")
    monkeypatch.setattr(
        _client, "exchange_github_token",
        lambda t, u: {"api_key": "dev", "github_username": "u"},
    )
    _cli.cmd_login(_ns())
    assert _credentials.load(URL) == "dev"


@pytest.mark.parametrize("code", [404, 405])
def test_start_404_means_unsupported(monkeypatch, code):
    class Resp:
        status_code = code

    monkeypatch.setattr(_client.requests, "post", lambda *a, **k: Resp())
    with pytest.raises(_client.LinkLoginUnsupported):
        _REAL_START(URL)


# ── link login without a terminal: print, exit, collect later ────────────


def test_no_terminal_prints_the_link_and_exits(monkeypatch, capsys):
    polls = _link_server(monkeypatch, [])
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_login(_ns(wait=False))
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert _START["url"] in out
    assert "run 'mrg login --wait'" in out
    assert "secret-poll" not in out
    assert polls == []
    assert _credentials.load_pending(URL)["poll_token"] == "secret-poll"
    assert _credentials.load(URL) is None


def test_second_login_before_approval_says_not_yet(monkeypatch, capsys):
    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    _link_server(monkeypatch, ["pending"])
    monkeypatch.setattr(
        _client, "cli_login_start",
        lambda url: pytest.fail("must reuse the pending login"),
    )
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_login(_ns(wait=False))
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "Not approved yet" in out and _START["url"] in out
    assert _credentials.load_pending(URL) is not None


def test_second_login_after_approval_finishes(monkeypatch, capsys):
    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    _link_server(monkeypatch, ["ok"])
    _cli.cmd_login(_ns(wait=False))
    assert _credentials.load(URL) == "mint-link"
    assert _credentials.load_pending(URL) is None
    assert "octocat" in capsys.readouterr().out


def test_second_login_after_cancel_exits_and_forgets(monkeypatch):
    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    _link_server(monkeypatch, ["denied"])
    with pytest.raises(SystemExit) as exc:
        _cli.cmd_login(_ns(wait=False))
    assert "cancelled" in str(exc.value.code)
    assert _credentials.load_pending(URL) is None


def test_an_expired_pending_login_starts_a_new_link(monkeypatch, capsys):
    old_url = "https://app.test/#/cli-login?id=old"
    _credentials.save_pending(URL, "old-poll", old_url, 600)
    _link_server(monkeypatch, ["expired"])
    with pytest.raises(SystemExit):
        _cli.cmd_login(_ns(wait=False))
    assert _START["url"] in capsys.readouterr().out
    assert _credentials.load_pending(URL)["poll_token"] == "secret-poll"


def test_github_token_env_is_not_retried_while_a_link_is_pending(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "proxy-placeholder")
    monkeypatch.setattr(
        _client, "exchange_github_token",
        lambda t, u: pytest.fail("refused last time; don't ask again"),
    )
    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    _link_server(monkeypatch, ["ok"])
    _cli.cmd_login(_ns(wait=False))
    assert _credentials.load(URL) == "mint-link"
    assert "GITHUB_TOKEN" not in capsys.readouterr().err


def test_a_pending_login_past_its_time_is_ignored():
    _credentials.save_pending(URL, "secret-poll", _START["url"], -1)
    assert _credentials.load_pending(URL) is None


def test_waiting_resumes_a_pending_login(monkeypatch):
    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    polls = _link_server(monkeypatch, ["pending", "pending", "ok"])
    _cli.cmd_login(_ns(wait=True))
    assert polls == ["secret-poll"] * 3
    assert _credentials.load(URL) == "mint-link"


def test_any_command_collects_an_approved_login(monkeypatch, capsys):
    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    _link_server(monkeypatch, ["ok"])
    assert _cli._creds(_ns()) == ("mint-link", URL)
    assert _credentials.load(URL) == "mint-link"
    assert _credentials.load_pending(URL) is None
    assert "logged in as octocat" in capsys.readouterr().err


def test_a_command_before_approval_points_at_the_link(monkeypatch):
    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    _link_server(monkeypatch, ["pending"])
    with pytest.raises(SystemExit) as exc:
        _cli._creds(_ns())
    message = str(exc.value.code)
    assert "hasn't been approved" in message and _START["url"] in message


def test_the_pending_file_is_private():
    import stat

    _credentials.save_pending(URL, "secret-poll", _START["url"], 600)
    mode = stat.S_IMODE(_credentials._pending_path().stat().st_mode)
    assert mode == 0o600


# ── logout ─────────────────────────────────────────────────────────────────

def test_logout_revokes_and_clears(monkeypatch):
    _credentials.save(URL, "mint-abc", "octocat")
    revoked = {}
    monkeypatch.setattr(
        _client, "revoke_key",
        lambda key, url: revoked.update(key=key, url=url),
    )

    _cli.cmd_logout(_ns())

    assert revoked == {"key": "mint-abc", "url": URL}
    assert _credentials.load(URL) is None


def test_logout_when_not_logged_in_is_noop(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(
        _client, "revoke_key",
        lambda key, url: called.__setitem__("n", called["n"] + 1),
    )
    _cli.cmd_logout(_ns())
    assert called["n"] == 0


def test_logout_clears_even_if_revoke_fails(monkeypatch, capsys):
    _credentials.save(URL, "mint-abc", "octocat")

    def boom(key, url):
        raise requests.ConnectionError("network down")

    monkeypatch.setattr(_client, "revoke_key", boom)

    _cli.cmd_logout(_ns())

    assert _credentials.load(URL) is None
    assert "warning" in capsys.readouterr().out.lower()


# ── credential resolution ────────────────────────────────────────────────────

def test_creds_prefers_flag_over_env_and_store(monkeypatch):
    monkeypatch.setenv("MRG_API_KEY", "from-env")
    _credentials.save(URL, "from-store", "octocat")
    key, url = _cli._creds(_ns(api_key="from-flag"))
    assert key == "from-flag"
    assert url == URL


def test_creds_prefers_env_over_store(monkeypatch):
    monkeypatch.setenv("MRG_API_KEY", "from-env")
    _credentials.save(URL, "from-store", "octocat")
    key, _ = _cli._creds(_ns(api_key=None))
    assert key == "from-env"


def test_creds_falls_back_to_store():
    _credentials.save(URL, "from-store", "octocat")
    key, _ = _cli._creds(_ns(api_key=None))
    assert key == "from-store"


def test_creds_exits_when_no_key():
    with pytest.raises(SystemExit):
        _cli._creds(_ns(api_key=None))
