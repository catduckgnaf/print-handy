"""A secondary printer of the default printer's model slices with its own geometry (#2098 follow-up).

slice_job hands slice_model an adapter only when the job's model differs from
the default printer's, so the export geometry of a same-model secondary
printer was resolved from the default printer: its roster bed_mm and
max_print_height_mm were ignored by the per-part, identity-single and pause
exports. The job's printer id now reaches the geometry resolution.
"""
import json
from pathlib import Path

import pytest

from print_handy import printers, settings
from print_handy.core import color_geometry, model_job, orca_adapter, printer_geometry, source_colors
from print_handy.gcode import verify as gcode_verify
from print_handy.jobs import slice as jobs_slice
from tests.bound_names import setattr_bound

from .test_layer_color_intake import _ad5m_slice_job, _ad5m_st, _pause_decisions, layered

SECONDARY = 'workshop-ad5m'

TWO_SAME_MODEL = """
discord:
  chat_id: "111"
printers:
  - id: garage-ad5m
    name: Garage AD5M
    model: flashforge.ad5m
    moonraker_url: http://192.0.2.10:7125
  - id: workshop-ad5m
    name: Workshop AD5M
    model: flashforge.ad5m
    moonraker_url: http://192.0.2.11:7125
    bed_mm: [200, 180]
    max_print_height_mm: 150
"""


OCTOPRINT_TWO_SAME_MODEL = """
printers:
  - id: default-octo
    name: Default OctoPrint
    model: octoprint.ender3
    octoprint_url: http://octo-default.invalid
  - id: workshop-octo
    name: Workshop OctoPrint
    model: octoprint.ender3
    octoprint_url: http://octo-workshop.invalid
    bed_mm: [200, 180]
    max_print_height_mm: 150
"""


class Exported(Exception):
    pass


@pytest.fixture
def two_printers(tmp_path, monkeypatch):
    local = tmp_path / 'local.yaml'
    local.write_text(TWO_SAME_MODEL)
    data = settings.load(home=settings.HOME, local=local, environ={})
    monkeypatch.setattr(settings, 'current', lambda: data)
    assert printers.current().key == 'flashforge.ad5m'
    return data


@pytest.fixture
def two_octoprint_printers(tmp_path, monkeypatch):
    local = tmp_path / "octoprint-roster.yaml"
    local.write_text(OCTOPRINT_TWO_SAME_MODEL)
    data = settings.load(home=settings.HOME, local=local, environ={})
    monkeypatch.setattr(settings, "current", lambda: data)
    assert printers.current().key == "octoprint.ender3"
    return data


def _stop_at_export(monkeypatch):
    seen = {}

    def export(*_args, **kwargs):
        seen['geometry'] = kwargs['printer_geometry']
        raise Exported
    monkeypatch.setattr(color_geometry, 'export_color_geometry', export)
    monkeypatch.setattr(orca_adapter, '_validate_slice_decisions', lambda manifest, dec, *a, **kw: dec)
    return seen


def test_slice_model_resolves_the_named_printers_geometry(two_printers, tmp_path, monkeypatch):
    own = printer_geometry.resolve_printer_geometry(SECONDARY)
    default = printer_geometry.resolve_printer_geometry()
    assert own['bed_mm'] == [200.0, 180.0, 150.0] and own['bed_mm'] != default['bed_mm']
    seen = _stop_at_export(monkeypatch)
    source = layered(tmp_path / 'chroma.3mf')
    decisions = _pause_decisions(source_colors.inventory(source))
    with pytest.raises(Exported):
        orca_adapter.slice_model(source, tmp_path / 'slice', _ad5m_st(), color_decisions=decisions,
                                 printer_id=SECONDARY)
    assert seen['geometry']['bed_mm'] == own['bed_mm']
    assert seen['geometry']['printer_id'] == SECONDARY


def test_slice_model_resolves_octoprint_same_model_secondary_geometry(
        two_octoprint_printers, tmp_path, monkeypatch):
    own = printer_geometry.resolve_printer_geometry("workshop-octo")
    default = printer_geometry.resolve_printer_geometry()
    assert own["bed_mm"] == [200.0, 180.0, 150.0]
    assert own["bed_mm"] != default["bed_mm"]
    seen = _stop_at_export(monkeypatch)
    source = layered(tmp_path / "octoprint-chroma.3mf")
    decisions = _pause_decisions(source_colors.inventory(source))
    with pytest.raises(Exported):
        orca_adapter.slice_model(source, tmp_path / "octoprint-slice", _ad5m_st(),
                                 color_decisions=decisions, printer_id="workshop-octo")
    assert seen["geometry"]["bed_mm"] == own["bed_mm"]
    assert seen["geometry"]["printer_id"] == "workshop-octo"


def test_slice_job_exports_a_same_model_secondary_job_on_its_own_bed(two_printers, tmp_path, monkeypatch):
    source = layered(tmp_path / 'chroma.3mf')
    jp = _ad5m_slice_job(tmp_path, source, _pause_decisions(source_colors.inventory(source)))
    job = json.loads(jp.read_text())
    job['printer_id'] = SECONDARY
    jp.write_text(json.dumps(job))
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: _ad5m_st())
    setattr_bound(monkeypatch, gcode_verify, '_verify_routed', lambda *a, **k: None)
    seen = _stop_at_export(monkeypatch)
    with pytest.raises(Exception):  # noqa: B017 - the export stub stops the slice wherever it is reported
        jobs_slice.slice_job(Path(jp))
    assert seen, 'the pause export was never reached'
    assert seen['geometry']['bed_mm'] == [200.0, 180.0, 150.0]
