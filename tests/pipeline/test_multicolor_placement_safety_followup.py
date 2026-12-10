"""Bound-printer placement checks apply even without a prime tower."""
import pytest

from print_handy.core import color_geometry, orca_adapter
from print_handy.jobs import slice as jobs_slice
from .test_multicolor_tower_geometry_followup import SOURCE, _decisions


@pytest.mark.parametrize('tower', [0, 35])
@pytest.mark.parametrize('write', [False, True])
@pytest.mark.parametrize('unsafe', ['bed', 'exclusion', 'height', 'shift'])
def test_actual_export_rejects_unsafe_placed_parts(tmp_path, tower, write, unsafe):
    geometry = {'bed_mm': [220, 300, 200], 'exclusions_mm': []}
    kwargs = {}
    if unsafe == 'bed':
        geometry['bed_mm'][0] = 50
    elif unsafe == 'exclusion':
        geometry['exclusions_mm'] = [[0, 0, 220, 300]]
    elif unsafe == 'height':
        geometry['bed_mm'][2] = 0.1
    else:
        from print_handy.core import source_colors
        manifest = source_colors.inventory(SOURCE)
        kwargs['item_shifts'] = {str(part['object_id']): [-1000, 0, 0] for part in manifest['parts']}
    target = tmp_path / 'existing.3mf' if write else None
    if target is not None:
        target.write_bytes(b'unchanged')
    with pytest.raises(RuntimeError, match='target printer|bed exclusion'):
        color_geometry.export_color_geometry(SOURCE, target, _decisions(), tower_mm=tower,
                                             printer_geometry=geometry, **kwargs)
    if target is not None:
        assert target.read_bytes() == b'unchanged'


def test_painted_slice_passes_bound_adapter(monkeypatch, tmp_path):
    from print_handy import printers, settings
    adapter = object()
    default_adapter = object()
    monkeypatch.setattr(settings, 'by_id', lambda pid: {'id': pid, 'model': 'bound-model'})
    monkeypatch.setattr(settings, 'view_for', lambda pid: {'selected': pid})
    monkeypatch.setattr(printers, 'get', lambda model, view: adapter if (model, view) ==
                        ('bound-model', {'selected': 'nondefault'}) else default_adapter)
    class Seen(Exception):
        pass
    def slice_model(*args, **kwargs):
        assert kwargs.get('adapter') is adapter
        raise Seen
    monkeypatch.setattr(jobs_slice, 'painted_fit', lambda *a, **kw: {'scale': 1, 'layouts': {}})
    monkeypatch.setattr(jobs_slice, '_painted_tower_mm', lambda st: None)
    monkeypatch.setattr(orca_adapter, 'slice_model', slice_model)
    src = tmp_path / 'source.3mf'
    src.write_bytes(b'fixture')
    job = {'printer_id': 'nondefault', 'color_decisions': {}}
    manifest = {'parts': [{'key': 'one', 'object_id': '1'}]}
    with pytest.raises(Seen):
        jobs_slice._slice_painted_plates(job, tmp_path / 'job.json', src, manifest, {}, {},
                                        [{'id': 1, 'object_ids': ['1']}], {}, None, tmp_path)
