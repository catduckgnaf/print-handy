"""Per-job tower geometry must survive actual multicolor export."""
from pathlib import Path

import pytest

from print_handy.core import color_geometry, source_colors, slice_route

SOURCE = Path(__file__).parents[1] / 'corpus/cases/assembly-3c-tight/model.3mf'


def _decisions():
    manifest = source_colors.inventory(SOURCE)
    return {'mode': 'per_part', 'source_sha256': manifest['source_sha256'],
            'choices': {p['key']: {'slot': p['source_extruder']}
                        for p in source_colors.prompts(manifest)}}


def _safe(report, geometry, width):
    margin = color_geometry.TOWER_MARGIN_MM
    assert report['prime_tower_candidates_mm']
    for x, y in report['prime_tower_candidates_mm']:
        assert x >= 0 and y >= 0
        assert x + width <= geometry['bed_mm'][0]
        assert y + width <= geometry['bed_mm'][1]
        for x0, y0, x1, y1 in geometry['exclusions_mm']:
            assert not (x < x1 + margin and x + width > x0 - margin
                        and y < y1 + margin and y + width > y0 - margin)


def test_export_measure_and_write_use_rectangular_bed_and_exclusions(tmp_path):
    geometry = {'bed_mm': [220, 300, 200], 'exclusions_mm': [[0, 0, 30, 30]]}
    decisions = _decisions()
    _, measured = color_geometry.export_color_geometry(SOURCE, None, decisions, tower_mm=35,
                                                        printer_geometry=geometry)
    _, written = color_geometry.export_color_geometry(SOURCE, tmp_path / 'out.3mf', decisions,
                                                       tower_mm=35, printer_geometry=geometry)
    assert measured['prime_tower_candidates_mm'] == written['prime_tower_candidates_mm']
    assert measured['build_bounds_mm'] == written['build_bounds_mm']
    _safe(written, geometry, 35)


def test_no_safe_tower_refuses_before_replacing_destination(tmp_path):
    geometry = {'bed_mm': [220, 220, 200], 'exclusions_mm': [
        [0, 0, 220, 20], [0, 200, 220, 220], [0, 20, 20, 200], [200, 20, 220, 200]]}
    dest = tmp_path / 'out.3mf'
    dest.write_bytes(b'previous output')
    for target in (None, dest):
        with pytest.raises(RuntimeError, match='no prime tower position'):
            color_geometry.export_color_geometry(SOURCE, target, _decisions(), tower_mm=35,
                                                 printer_geometry=geometry)
    assert dest.read_bytes() == b'previous output'


def test_towerless_export_stays_towerless(tmp_path):
    geometry = {'bed_mm': [220, 300, 200], 'exclusions_mm': [[0, 0, 30, 30]]}
    _, report = color_geometry.export_color_geometry(SOURCE, tmp_path / 'out.3mf', _decisions(),
                                                      tower_mm=0, printer_geometry=geometry)
    assert report['prime_tower_xy_mm'] is None
    assert report['prime_tower_candidates_mm'] == []


def test_route_threads_geometry_to_actual_export(tmp_path):
    geometry = {'bed_mm': [220, 300, 200], 'exclusions_mm': [[0, 0, 30, 30]]}
    _, report = slice_route.export_per_part(SOURCE, tmp_path / 'route.3mf', _decisions(),
                                           tower_mm=35, printer_geometry=geometry)
    _safe(report, geometry, 35)


def test_slice_uses_bound_geometry_in_emitted_process(tmp_path, monkeypatch):
    from print_handy.core import printer_geometry
    from .test_tower_conflicts import _slice_four_colors

    geometry = {'bed_mm': [220, 220, 220], 'exclusions_mm': [[0, 0, 65, 65]]}
    monkeypatch.setattr(printer_geometry, 'resolve_printer_geometry', lambda **kw: geometry)
    process = _slice_four_colors(tmp_path, monkeypatch, 0.4)
    x, y = float(process['wipe_tower_x']), float(process['wipe_tower_y'])
    width, margin = float(process['prime_tower_width']), color_geometry.TOWER_MARGIN_MM
    assert x + width <= 220 and y + width <= 220
    assert not (x < 65 + margin and x + width > -margin
                and y < 65 + margin and y + width > -margin)


def test_rebuild_route_with_shifts_uses_job_geometry(tmp_path):
    geometry = {'bed_mm': [220, 300, 200], 'exclusions_mm': [[0, 0, 30, 30]]}
    manifest = source_colors.inventory(SOURCE)
    shifts = {str(part['object_id']): [30, 30, 0] for part in manifest['parts']}
    _, report = slice_route.export_per_part(SOURCE, tmp_path / 'shifted.3mf', _decisions(),
                                           item_shifts=shifts, tower_mm=35, printer_geometry=geometry)
    assert report['slice_route']['route'] == slice_route.ROUTE_REBUILD
    _safe(report, geometry, 35)
