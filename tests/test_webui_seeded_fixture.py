"""Regression tests for tests/fixtures/webui_seeded.py retention invariants."""
from __future__ import annotations

import time

from print_handy.core import design
from tests.fixtures.webui_seeded import SeededWebUI


def test_seeded_designs_stay_inside_retention_window(monkeypatch):
    """Seeded design sessions stay visible to design.list_sessions regardless of calendar date."""
    with SeededWebUI() as seed:
        sessions = design.list_sessions(design.sessions_root(seed.cache))
        assert len(sessions) == 3
        assert sessions[0]["id"] == "seeded-design-000001"

    # Simulate running the fixture 365 days in the future: timestamps still follow time.time().
    future = time.time() + 365 * 86400
    monkeypatch.setattr("tests.fixtures.webui_seeded.time.time", lambda: future)
    with SeededWebUI() as seed:
        sessions = design.list_sessions(design.sessions_root(seed.cache), now=future)
        assert len(sessions) == 3
        assert sessions[0]["id"] == "seeded-design-000001"
