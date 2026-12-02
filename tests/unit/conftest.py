"""Shared unit-test fixtures."""

import pytest

from manhattan_reasoning_gym import _docker


@pytest.fixture(autouse=True)
def _no_docker_memory_query(monkeypatch):
    """Unit tests never ask the real Docker how much memory it has: a local
    build's memory ceiling then falls back to the cloud's value, and the
    tests' fake ``subprocess.run`` sees only the commands it expects. Tests
    of the ceiling patch ``_docker.memory_mb`` themselves."""
    monkeypatch.setattr(_docker, "memory_mb", lambda: None)


@pytest.fixture(autouse=True)
def _cloud_builds_by_default(monkeypatch):
    """``App()`` builds where auto mode decides, which asks the real Docker.
    Unit tests build in the cloud unless they choose (``local=True``) or
    test the choice itself (test_build_choice clears this)."""
    monkeypatch.setenv("MRG_BUILD", "cloud")
