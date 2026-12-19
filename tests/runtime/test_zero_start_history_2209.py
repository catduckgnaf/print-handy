"""A stopped startup can retain its diagnostic record without counting as a print."""
import json

import pytest

from print_handy.core import print_stats
from print_handy.runtime import print_records


@pytest.mark.parametrize(('state', 'duration', 'filament', 'total'), [
    ('cancelled', 0, 0, 0),
    ('error', 0, 0, 0),
    ('cancelled', 0, 0.1, 1),
    ('error', 0.1, 0, 1),
    ('cancelled', None, 0, 1),
    ('complete', 0, 0, 1),
])
def test_history_uses_measured_zeros_not_metadata(tmp_path, state, duration, filament, total):
    data = print_records.build_record_data(
        'part.gcode',
        stats={'state': state, 'print_duration': duration, 'filament_used': filament,
               'total_duration': 50},
        metadata={'filament_used': 500, 'print_duration': 700},
        context={'started_at': '2026-12-18T12:00:00Z'},
        completed_at='2026-12-18T12:01:00Z',
    )
    path = tmp_path / 'part.json'
    path.write_text(json.dumps(data), encoding='utf-8')
    rows, skipped = print_stats.load_records_from_dir(tmp_path)
    assert not skipped
    assert path.is_file()
    assert print_stats.aggregate(rows)['total_prints'] == total
