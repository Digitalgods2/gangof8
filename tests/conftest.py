"""Shared test fixtures.

The per-session sandbox now lives under a NEUTRAL location (config.SANDBOX_ROOT),
never under a data/project dir. Point it at a fresh temp dir per test so tests
stay isolated and never share scratch state.
"""

import atexit
import os
import shutil
import tempfile

import pytest

# Importing the app starts recovery and cleanup on its data folders. Set before
# the first import, so that never runs on the developer's own sessions.
_ROOT = tempfile.mkdtemp(prefix="gangof8-tests-")
atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
for _name in ("DATA", "SANDBOX", "GOAL_WORKSPACE_ROOT"):
    os.environ[f"GANGOF8_{_name}"] = os.path.join(_ROOT, _name.lower())

from gangof8 import config  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_sandbox(tmp_path_factory, monkeypatch):
    sandbox = tmp_path_factory.mktemp("sandbox")
    monkeypatch.setattr(config, "SANDBOX_ROOT", sandbox)
    # Default web access OFF in tests so the proactive web overview never makes a
    # real network call; tests that exercise web access re-enable it explicitly.
    monkeypatch.setattr(config, "WEB_ENABLED", False)
    return sandbox
