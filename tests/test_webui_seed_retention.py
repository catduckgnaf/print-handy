from unittest import mock

from print_handy.core import design
from tests.fixtures.webui_seeded import SeededWebUI


def test_seeded_designs_remain_visible_as_time_advances(tmp_path):
    seed = SeededWebUI.__new__(SeededWebUI)
    seed.cache = tmp_path
    future = 2_000_000_000.0
    with mock.patch("time.time", return_value=future):
        seed._seed_designs()
        sessions = design.list_sessions(design.sessions_root(seed.cache), now=future)
    assert len(sessions) == 3
