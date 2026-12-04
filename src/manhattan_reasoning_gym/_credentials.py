"""On-disk storage for Manhattan Reasoning Gym API keys.

Keys minted by ``mrg login`` are persisted to a small JSON file so the
user doesn't have to keep an API key in an environment variable. The file is
keyed by orchestrator URL, so a single machine can hold credentials for more
than one deployment.

Resolution order used elsewhere (``_cli._creds``): an explicit ``--api-key`` or
``$MRG_API_KEY`` always wins; this file is the fallback.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(Path.home(), ".config")
    return Path(base) / "mrg"


def _path() -> Path:
    return _config_dir() / "credentials.json"


def _pending_path() -> Path:
    return _config_dir() / "pending-login.json"


def _read(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create with 0600 so there is never a readable window.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def _load_all() -> dict[str, dict[str, str]]:
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load(api_url: str) -> str | None:
    """Return the stored API key for ``api_url``, or None if not logged in."""
    entry = _load_all().get(api_url)
    if not entry:
        return None
    return entry.get("api_key")


def save(api_url: str, api_key: str, github_username: str) -> Path:
    """Persist an API key for ``api_url`` with owner-only permissions."""
    data = _load_all()
    data[api_url] = {"api_key": api_key, "github_username": github_username}

    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write then tighten perms; create with 0600 to avoid a readable window.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    return path


def clear(api_url: str) -> bool:
    """Remove the stored API key for ``api_url``. Returns True if one existed."""
    data = _load_all()
    if api_url not in data:
        return False
    del data[api_url]

    path = _path()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    return True


# ── a link login waiting for approval ──────────────────────────────────────
#
# Without a terminal (an agent, CI), ``mrg login`` prints the link and exits
# instead of blocking: tools that run commands show output only once the
# command ends. The poll token is kept here (0600, like the key) so the next
# ``mrg login`` -- or any command that needs a key -- can collect the key once
# the link is approved.


def save_pending(api_url: str, poll_token: str, url: str, expires_in: int) -> None:
    data = _read(_pending_path())
    data[api_url] = {
        "poll_token": poll_token,
        "url": url,
        "expires_at": time.time() + expires_in,
    }
    _write(_pending_path(), data)


def load_pending(api_url: str) -> dict | None:
    """The unexpired pending login for ``api_url``: ``{poll_token, url,
    expires_at}``, or None."""
    entry = _read(_pending_path()).get(api_url)
    if not isinstance(entry, dict) or not entry.get("poll_token"):
        return None
    try:
        if float(entry.get("expires_at", 0)) <= time.time():
            clear_pending(api_url)
            return None
    except (TypeError, ValueError):
        return None
    return entry


def clear_pending(api_url: str) -> None:
    data = _read(_pending_path())
    if data.pop(api_url, None) is not None:
        _write(_pending_path(), data)


def collect_pending(api_url: str) -> str | None:
    """If a pending link login was approved, collect, store and return its
    key. One quick request; None if there's nothing (yet) to collect."""
    pending = load_pending(api_url)
    if pending is None:
        return None
    import requests

    from . import _client

    try:
        result = _client.cli_login_poll(pending["poll_token"], api_url)
    except requests.RequestException:
        return None
    status = result.get("status")
    if status == "ok":
        save(api_url, result["api_key"], result["github_username"])
        clear_pending(api_url)
        print(f"logged in as {result['github_username']}", file=sys.stderr)
        return result["api_key"]
    if status in ("denied", "expired"):
        clear_pending(api_url)
    return None


def load_or_collect(api_url: str) -> str | None:
    """The stored key for ``api_url``, or one collected from an approved
    pending login."""
    return load(api_url) or collect_pending(api_url)
