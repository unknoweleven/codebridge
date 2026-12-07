"""Hermetic defaults for the test suite.

Tests must not depend on the working copy's bundled/ contents: when a dev (or
a sandbox E2E run) has populated bundled/runtime + <tool>_pkg, generators
switch to the portable prefix and every 'falls back to uv' assertion breaks.
So the suite pretends bundled/ is empty unless a test explicitly builds it.
"""
import pytest

from app import paths


@pytest.fixture(autouse=True)
def empty_bundled(tmp_path, monkeypatch):
    def fake_bundled(name: str) -> str:
        return str(tmp_path / "bundled" / name)

    monkeypatch.setattr(paths, "bundled", fake_bundled)
    yield
