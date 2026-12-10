"""Single-colour geometry exports use the job's bound printer geometry."""
import zipfile

import pytest

from print_handy import printers, settings
from print_handy.core import color_geometry, orca_adapter, printer_geometry, source_colors
from .test_layer_color_intake import layered, _single_state, _pause_decisions


ROUTES = [('prusa.xl', False), ('prusa.xl', True), ('flashforge.ad5m', True)]


def _setup(tmp_path, monkeypatch, model, pause, geometry):
    source = layered(tmp_path / 'source.3mf')
    decisions = _pause_decisions(source_colors.inventory(source))
    if not pause:
        decisions.pop('height_colors')
    cfg = settings.load(local=False, environ={'PRINT_HANDY__PRINTER__MODEL': model})
    adapter = printers.get(model, cfg)
    # XL's vendor profile is optional on test hosts; only export is exercised.
    if model == 'prusa.xl':
        monkeypatch.setattr(type(adapter), 'templates_dir', lambda self: orca_adapter.TEMPLATES)
    seen = []
    def resolve(**kwargs):
        seen.append(kwargs['adapter'])
        return geometry
    monkeypatch.setattr(printer_geometry, 'resolve_printer_geometry', resolve)
    monkeypatch.setattr(orca_adapter, '_validate_slice_decisions', lambda manifest, decisions, *a, **kw: decisions)
    return source, decisions, adapter, seen


@pytest.mark.parametrize('model,pause', ROUTES)
@pytest.mark.parametrize('hazard', ['height', 'exclusion'])
def test_single_color_export_rejects_bound_geometry_hazards(tmp_path, monkeypatch, model, pause, hazard):
    geometry = {'bed_mm': [220, 220, 0.1 if hazard == 'height' else 220],
                'exclusions_mm': [[0, 0, 220, 220]] if hazard == 'exclusion' else []}
    source, decisions, adapter, seen = _setup(tmp_path, monkeypatch, model, pause, geometry)
    real_export = color_geometry.export_color_geometry
    def export_then_stop(*args, **kwargs):
        real_export(*args, **kwargs)
        pytest.fail('unsafe geometry was exported without bound-printer validation')
    monkeypatch.setattr(color_geometry, 'export_color_geometry', export_then_stop)
    with pytest.raises(RuntimeError, match='target printer|bed exclusion'):
        orca_adapter.slice_model(source, tmp_path / 'slice', _single_state(),
                                 adapter=adapter, color_decisions=decisions, towerless=True)
    assert seen == [adapter]
    assert not (tmp_path / 'slice' / 'geometry.3mf').exists()


@pytest.mark.parametrize('model,pause', ROUTES)
def test_safe_single_color_export_uses_rectangular_bed_and_keeps_pauses(tmp_path, monkeypatch, model, pause):
    geometry = {'bed_mm': [220, 300, 220], 'exclusions_mm': []}
    source, decisions, adapter, seen = _setup(tmp_path, monkeypatch, model, pause, geometry)
    real_export = color_geometry.export_color_geometry
    class Exported(Exception):
        pass
    def export_then_stop(*args, **kwargs):
        mapping, report = real_export(*args, **kwargs)
        bounds, delta = report['build_bounds_mm'], report['translation_mm']
        assert (bounds[0][0] + bounds[0][1]) / 2 + delta[0] == pytest.approx(110)
        assert (bounds[1][0] + bounds[1][1]) / 2 + delta[1] == pytest.approx(150)
        assert set(mapping.values()) == {1}
        if pause:
            with zipfile.ZipFile(args[1]) as archive:
                xml = archive.read('Metadata/custom_gcode_per_layer.xml').decode()
                assert 'type="1"' in xml
        raise Exported
    monkeypatch.setattr(color_geometry, 'export_color_geometry', export_then_stop)
    with pytest.raises(Exported):
        orca_adapter.slice_model(source, tmp_path / 'slice', _single_state(),
                                 adapter=adapter, color_decisions=decisions, towerless=True)
    assert seen == [adapter]
