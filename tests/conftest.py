import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _not_ended_by_the_test_runner(monkeypatch):
    """The tests themselves may run in a tool that ends what it started. That is no reason to refuse a made-up module."""
    from scantool_public import launch_guard

    monkeypatch.setattr(launch_guard, "_job_limits", lambda: 0)
