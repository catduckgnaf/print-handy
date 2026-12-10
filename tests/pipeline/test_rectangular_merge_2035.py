"""#2035: the job printer's X/Y/Z, clearance and exclusions reach the merge planner and every export.

The planner tests call the real ``plate_merge.plan`` and the exporter tests run the real
``export_single_color_plate`` through ``jobs.slice``; only Orca is replaced by the usual fake.
"""
import json

import pytest

from print_handy.core import color_geometry, plate_merge, source_colors
from print_handy.core.slice_refusal import SliceRefusal
from print_handy.jobs import slice as jobs_slice
from tests.pipeline import test_plate_merge as tpm
from tests.pipeline.test_plate_merge import _fake_slice, _job, _prism_source, _source

STATE = tpm.STATE


def _state(bed=None, height=250.0, **extra):
    state = json.loads(STATE.read_text())
    state.pop('bed_mm', None)
    state.pop('max_print_height_mm', None)
    if bed is not None:
        state['bed_mm'] = list(bed)
    if height is not None:
        state['max_print_height_mm'] = height
    state.update(extra)
    return state


def _plan_with(source, state=None, geometry=None, slots=None, job=None):
    state = state if state is not None else _state((220, 220))
    manifest = source_colors.inventory(source)
    plates = jobs_slice.plate_manifest(source)['plates']
    slots = slots or {p['key']: 1 for p in manifest['parts']}
    kwargs = {'geometry': geometry} if geometry is not None else {}
    return plate_merge.plan(source, manifest, plates, slots, state, job=job, **kwargs)


def _geometry(bed, exclusions=(), edge=1.0):
    return {'printer_id': 'rect', 'model': None, 'bed_mm': [float(v) for v in bed],
            'single_copy_edge_mm': edge, 'merge_edge_margin_mm': edge,
            'exclusions_mm': [list(map(float, rect)) for rect in exclusions]}


def _single(tmp_path, w, d, h=10, name='one.3mf'):
    source = tmp_path / name
    _source(source, {'1': (w, d, h)}, [['1']])
    return source


# --- planner: unequal X/Y ------------------------------------------------------

def test_planner_refuses_a_part_deeper_than_a_wide_bed(tmp_path):
    # 120 x 150 on a 180 x 100 bed: the old planner squared the bed to 180 and merged a part 50 mm past Y.
    source = _single(tmp_path, 120, 150)
    verdict = _plan_with(source, _state((180, 100)))
    assert verdict['mode'] == 'split'
    assert verdict['bed_mm'] == [180.0, 100.0]
    assert 'do not fit' in verdict['reason'] and '180x100' in verdict['reason']


def test_planner_turns_a_narrow_part_instead_of_overrunning_y(tmp_path):
    # 20 x 150 on 180 x 100 only fits turned. The old planner kept it as authored, 150 deep on a 100 deep bed.
    source = _single(tmp_path, 20, 150)
    verdict = _plan_with(source, _state((180, 100)))
    assert verdict['mode'] == 'merge', verdict['reason']
    assert verdict['yaw_by_object'].get('1')
    (box,) = verdict['placed_bounds_mm'].values()
    assert box[0][1] <= 180 - plate_merge.EDGE_MARGIN_MM + 2e-3 and box[1][1] <= 100 - plate_merge.EDGE_MARGIN_MM + 2e-3


def test_planner_accepts_what_a_true_rectangle_holds(tmp_path):
    # 60 x 150 fits a 100 x 180 bed as authored; the old planner squared that bed to 100 and could not place it.
    source = _single(tmp_path, 60, 150)
    verdict = _plan_with(source, _state((100, 180)))
    assert verdict['mode'] == 'merge', verdict['reason']
    assert 'yaw_by_object' not in verdict
    (box,) = verdict['placed_bounds_mm'].values()
    assert box[1][1] <= 180 - plate_merge.EDGE_MARGIN_MM + 1e-6 and box[0][1] <= 100 - plate_merge.EDGE_MARGIN_MM + 1e-6


def test_planner_uses_the_resolved_geometry_over_state(tmp_path):
    source = _single(tmp_path, 60, 150)
    state = _state((220, 220))
    assert 'yaw_by_object' not in _plan_with(source, state)
    # On 100 x 180 it keeps its orientation; on 180 x 100 it only fits turned. State says 220 square both times.
    tall = _plan_with(source, state, geometry=_geometry((100, 180, 150)))
    assert tall['mode'] == 'merge' and tall['bed_mm'] == [100.0, 180.0] and 'yaw_by_object' not in tall
    wide = _plan_with(source, state, geometry=_geometry((180, 100, 150)))
    assert wide['mode'] == 'merge' and wide['bed_mm'] == [180.0, 100.0] and wide['yaw_by_object'].get('1')


def test_planner_uses_the_per_printer_edge_clearance(tmp_path):
    source = _single(tmp_path, 100, 100)
    assert _plan_with(source, geometry=_geometry((110, 110, 100), edge=2.0))['mode'] == 'merge'
    refused = _plan_with(source, geometry=_geometry((110, 110, 100), edge=6.0))
    assert refused['mode'] == 'split' and 'do not fit' in refused['reason']


def test_planner_height_comes_from_the_geometry_z(tmp_path):
    source = _single(tmp_path, 30, 30, h=60)
    state = _state((220, 220), height=250)
    assert _plan_with(source, state)['mode'] == 'merge'
    verdict = _plan_with(source, state, geometry=_geometry((220, 220, 50)))
    assert verdict['mode'] == 'split' and 'exceed the printer height' in verdict['reason']
    # Z is not X or Y: a tall bed height must not rescue a part wider than X.
    assert _plan_with(source, state, geometry=_geometry((220, 220, 70)))['mode'] == 'merge'


@pytest.mark.parametrize('bed', [(None, 250.0), ((180,), 250.0), ((180, 100), None)])
def test_planner_fails_closed_without_geometry(tmp_path, bed):
    source = _single(tmp_path, 20, 30)
    state = _state(bed[0], height=bed[1])
    with pytest.raises(RuntimeError, match='merge planning needs'):
        _plan_with(source, state)


def test_planner_geometry_without_z_fails_closed(tmp_path):
    source = _single(tmp_path, 20, 30)
    with pytest.raises(RuntimeError, match='independent X/Y/Z'):
        _plan_with(source, geometry={'bed_mm': [220.0, 220.0]})


# --- planner: exclusions ------------------------------------------------------

def test_planner_keeps_every_fallback_out_of_declared_exclusions(tmp_path):
    # Two 40 mm parts on separate plates, a 200 x 60 bed and a 60 mm strip excluded in the middle.
    source = tmp_path / 'two.3mf'
    _source(source, {'1': (40, 40, 10), '2': (40, 40, 10)}, [['1'], ['2']])
    geometry = _geometry((200, 60, 100), exclusions=[(70, 0, 130, 60)])
    verdict = _plan_with(source, _state((200, 60)), geometry=geometry)
    assert verdict['mode'] == 'merge', verdict['reason']
    for box in verdict['placed_bounds_mm'].values():
        assert box[0][1] <= 70 + 1e-6 or box[0][0] >= 130 - 1e-6
    # No room on either side of a wider strip: refuse instead of printing on the excluded zone.
    blocked = _geometry((200, 60, 100), exclusions=[(30, 0, 170, 60)])
    verdict = _plan_with(source, _state((200, 60)), geometry=blocked)
    assert verdict['mode'] == 'split' and 'do not fit' in verdict['reason']


def test_planner_single_part_authored_layout_avoids_exclusions(tmp_path):
    source = _single(tmp_path, 40, 40)
    geometry = _geometry((200, 60, 100), exclusions=[(70, 0, 130, 60)])
    verdict = _plan_with(source, _state((200, 60)), geometry=geometry)
    assert verdict['mode'] == 'merge', verdict['reason']
    (box,) = verdict['placed_bounds_mm'].values()
    assert box[0][1] <= 70 + 1e-6 or box[0][0] >= 130 - 1e-6


def test_planner_polygon_fallback_honors_exclusions(tmp_path):
    # Two triangles pack as a rectangle only by interlocking; with the notch excluded the polygon fallback must not use it.
    source = tmp_path / 'tri.3mf'
    _prism_source(source, {'1': (tpm.TRI_A, 10, (0, 0)), '2': (tpm.TRI_B, 10, (300, 300))}, [['1'], ['2']])
    free = _plan_with(source, _state((190, 120)), geometry=_geometry((190, 120, 100)))
    assert free['mode'] == 'merge'
    blocked = _plan_with(source, _state((190, 120)),
                         geometry=_geometry((190, 120, 100), exclusions=[(0, 0, 190, 120)]))
    assert blocked['mode'] == 'split'


def test_planner_rotated_part_fits_a_rectangle_only_turned(tmp_path):
    # A 215 x 35 bar is too long for a 210 mm wide bed as authored; a 300 mm deep bed holds it turned.
    source = tmp_path / 'bar.3mf'
    _prism_source(source, {'1': (tpm.YAW_BAR, 10, (0, 0)), '2': (tpm.YAW_SQ, 10, (300, 300))}, [['1'], ['2']])
    verdict = _plan_with(source, _state((210, 300)), geometry=_geometry((210, 300, 100)))
    assert verdict['mode'] == 'merge', verdict['reason']
    assert verdict['yaw_by_object'].get('1')
    for box in verdict['placed_bounds_mm'].values():
        assert box[0][1] <= 210 - 1.0 + 2e-3
        assert box[1][1] <= 300 - 1.0 + 2e-3
    # On a 210 x 100 bed no checked turn clears the 98 mm usable depth either.
    assert _plan_with(source, _state((210, 100)), geometry=_geometry((210, 100, 100)))['mode'] == 'split'


# --- exporter: the real export_single_color_plate -------------------------------

def _decisions(manifest, slot=1):
    return {'schema': 'part_slots_v1', 'mode': 'per_part', 'source_sha256': manifest['source_sha256'],
            'choices': {f"part:{p['key']}": {'slot': slot, 'material': 'PLA', 'color': 'white'}
                        for p in manifest['parts']}}


SLOT_COLORS = {'1': {'material': 'PLA', 'hex': '#FFFFFF', 'physical_color_verified': True}}


def test_exporter_checks_y_against_the_rectangle_not_x(tmp_path):
    source = _single(tmp_path, 20, 90)
    manifest = source_colors.inventory(source)
    keys = [p['key'] for p in manifest['parts']]
    geometry = _geometry((180, 100, 150))
    # Object 1 is authored at y=30; shifted +20 it ends at y=140, past a 100 mm bed but inside the old square 180.
    with pytest.raises(RuntimeError, match='does not fit the target printer bed'):
        color_geometry.export_single_color_plate(source, tmp_path / 'out.3mf', _decisions(manifest), keys,
                                                 slot_colors=SLOT_COLORS, item_shifts={'1': [0, 20, 0]},
                                                 geometry=geometry)
    # Inside the 100 mm Y edge it exports.
    color_geometry.export_single_color_plate(source, tmp_path / 'ok.3mf', _decisions(manifest), keys,
                                             slot_colors=SLOT_COLORS, item_shifts={'1': [0, -29, 0]},
                                             geometry=geometry)


def test_exporter_rotated_near_edge_part_is_refused_at_the_limit(tmp_path):
    # The saved-placement failure of #2035: a rotated bound 0.00046 mm past the usable edge.
    source = _single(tmp_path, 100, 100)
    manifest = source_colors.inventory(source)
    keys = [p['key'] for p in manifest['parts']]
    geometry = _geometry((270, 270, 270))
    # Authored box is x 25..125, y 30..130. Move its high Y edge to exactly 269 (the limit) and to 269.00046.
    ok = color_geometry.export_single_color_plate(
        source, tmp_path / 'edge.3mf', _decisions(manifest), keys, slot_colors=SLOT_COLORS,
        item_shifts={'1': [0, 139.0, 0]}, geometry=geometry)
    assert ok
    with pytest.raises(RuntimeError, match='does not fit the target printer bed'):
        color_geometry.export_single_color_plate(
            source, tmp_path / 'over.3mf', _decisions(manifest), keys, slot_colors=SLOT_COLORS,
            item_shifts={'1': [0, 139.00046, 0]}, geometry=geometry)


def test_exporter_height_uses_geometry_z(tmp_path):
    source = _single(tmp_path, 30, 30, h=60)
    manifest = source_colors.inventory(source)
    keys = [p['key'] for p in manifest['parts']]
    with pytest.raises(RuntimeError, match='target printer height'):
        color_geometry.export_single_color_plate(source, tmp_path / 'tall.3mf', _decisions(manifest), keys,
                                                 slot_colors=SLOT_COLORS, item_shifts={'1': [0, 0, 0]},
                                                 geometry=_geometry((220, 220, 50)))


# --- production entry points: slice_job through merge and per-plate exports ---------

@pytest.fixture
def offline(monkeypatch):
    from print_handy.core import model_job
    monkeypatch.setattr(model_job.printer_state, 'check',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('slice contacted the printer')))


def _bind(monkeypatch, bed, exclusions=(), edge=1.0):
    geometry = _geometry(bed, exclusions, edge)
    monkeypatch.setattr(jobs_slice, '_resolved_printer_geometry', lambda adapter, printer_id: geometry)
    return geometry


def test_merged_export_receives_the_resolved_geometry(tmp_path, monkeypatch, offline):
    source = tmp_path / 's.3mf'
    _source(source, {'1': (60, 40, 10), '2': (50, 50, 8)}, [['1'], ['2']])
    geometry = _bind(monkeypatch, (260, 120, 150), exclusions=[(200, 0, 260, 20)], edge=2.0)
    fake = _fake_slice()
    monkeypatch.setattr('print_handy.core.orca_adapter.slice_model', fake)
    seen = []
    real = color_geometry.export_single_color_plate

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return real(*args, **kwargs)
    monkeypatch.setattr(color_geometry, 'export_single_color_plate', spy)
    job_path = _job(tmp_path, source)
    jobs_slice.slice_job(job_path)
    saved = json.loads(job_path.read_text())
    assert saved['plate_merge']['mode'] == 'merge'
    assert saved['plate_merge']['bed_mm'] == [260.0, 120.0]
    assert seen and all(kw.get('geometry') == geometry for kw in seen)
    assert all('bed' not in kw for kw in seen)
    for box in saved['plate_merge']['placed_bounds_mm'].values():
        assert box[1][1] <= 120 - 2.0 + 1e-6 and box[0][1] <= 260 - 2.0 + 1e-6
        assert not (box[0][1] > 200 and box[1][0] < 20)


def test_per_plate_export_refuses_a_part_the_rectangle_cannot_hold(tmp_path, monkeypatch, offline):
    # The part is 150 deep (120 wide) on a 100 deep bed and fits turned neither: split per plate, and the per-plate export must refuse it
    # (it previously exported against a square 180 bed and sliced a part 50 mm past Y).
    source = tmp_path / 's.3mf'
    _source(source, {'1': (120, 150, 10), '2': (20, 20, 10)}, [['1'], ['2']])
    _bind(monkeypatch, (180, 100, 150))
    fake = _fake_slice()
    monkeypatch.setattr('print_handy.core.orca_adapter.slice_model', fake)
    job_path = _job(tmp_path, source)
    with pytest.raises(Exception) as caught:
        jobs_slice.slice_job(job_path)
    assert 'fit' in str(caught.value).lower() or 'refus' in str(caught.value).lower()
    assert not [c for c in fake.calls if '1' in c['printable']]
    saved = json.loads(job_path.read_text())
    assert not saved.get('gcode') and not saved.get('derived_plates')


def test_per_plate_export_receives_the_resolved_geometry(tmp_path, monkeypatch, offline):
    source = tmp_path / 's.3mf'
    _source(source, {'1': (150, 20, 10), '2': (150, 20, 10), '3': (150, 20, 10)}, [['1'], ['2'], ['3']])
    geometry = _bind(monkeypatch, (170, 60, 150))
    fake = _fake_slice()
    monkeypatch.setattr('print_handy.core.orca_adapter.slice_model', fake)
    seen = []
    real = color_geometry.export_single_color_plate

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return real(*args, **kwargs)
    monkeypatch.setattr(color_geometry, 'export_single_color_plate', spy)
    job_path = _job(tmp_path, source)
    jobs_slice.slice_job(job_path)
    saved = json.loads(job_path.read_text())
    assert saved['plate_merge']['mode'] == 'split' and saved['derived_plates']
    assert seen and all(kw.get('geometry') == geometry for kw in seen)


def test_exports_refuse_without_a_resolved_geometry_record():
    with pytest.raises(SliceRefusal, match='geometry'):
        jobs_slice._export_geometry({'bed_mm': [220, 220]})
    with pytest.raises(SliceRefusal, match='geometry'):
        jobs_slice._export_geometry({'printer_geometry': {'bed_mm': [220, 220]}})
    geometry = _geometry((220, 180, 200))
    assert jobs_slice._export_geometry({'printer_geometry': geometry}) is geometry


def test_full_size_rearrangement_plans_with_the_bound_printer_clearance(tmp_path, monkeypatch):
    """The 100% one-plate fit check must use the printer's clearance and geometry, as export does."""
    from tests.pipeline.test_fit_auto_rearrange import _turn_needed_source
    from tests.pipeline.test_plate_merge import _two_slot_decisions
    source = tmp_path / 'turns.3mf'
    _turn_needed_source(source)
    decisions = _two_slot_decisions(source_colors.inventory(source))
    geometry = _geometry((220, 220, 250), edge=7.0)
    st = _state((220, 220), printer_geometry=geometry)
    seen = {}
    real_plan = plate_merge.plan

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(plate_merge, 'plan', spy)
    jobs_slice.full_size_one_plate(source, st, decisions)
    assert seen['geometry'] is geometry
    assert seen['edge'] == 7.0


def test_full_size_fallback_geometry_reaches_real_single_color_export(tmp_path, monkeypatch, offline):
    """Fit-check fallback and slicing independently resolve the job printer geometry."""
    source = tmp_path / 'parts.3mf'
    _source(source, {'1': (60, 40, 10), '2': (50, 40, 10)}, [['1'], ['2']])
    geometry = _bind(monkeypatch, (180, 100, 150), exclusions=[(150, 0, 180, 100)], edge=2.0)
    job_path = _job(tmp_path, source)
    job = json.loads(job_path.read_text())
    state = _state((220, 220))
    manifest = source_colors.inventory(source)
    decisions = source_colors.validate_decisions(
        manifest, _decisions(manifest), state, tpm.jobs_filament.resolve_filament_selection)
    job['color_decisions'] = decisions
    plan = jobs_slice.full_size_one_plate(source, state, decisions, job=job)
    assert plan and plan['rearrange_plate']
    assert 'printer_geometry' not in state
    job['full_size_rearrange_plan'] = plan
    job_path.write_text(json.dumps(job))
    seen = []
    real = color_geometry.export_single_color_plate

    def spy(*args, **kwargs):
        seen.append(kwargs.get('geometry'))
        return real(*args, **kwargs)

    monkeypatch.setattr(color_geometry, 'export_single_color_plate', spy)
    monkeypatch.setattr('print_handy.core.orca_adapter.slice_model', _fake_slice())
    jobs_slice.slice_job(job_path)
    saved = json.loads(job_path.read_text())
    assert saved['plate_merge']['mode'] == 'merge'
    assert seen == [geometry]
    assert saved['gcode_verified'] is True


def test_shelf_packer_checks_exclusions_against_the_placed_footprint_in_the_turned_row_pass():
    """Only the column-wise (swap) pass fits this set on a 36 x 38 bed. Orientation is kept, so an
    exclusion inside a placed part's real footprint must be refused and nothing may overlap."""
    extents = {"a": (10, 28), "b": (12, 20), "c": (8, 26), "d": (10, 10)}
    bed = (36, 38, 200)
    free = plate_merge.pack(extents, bed, spacing=2, edge=0)
    assert free is not None and free["c"] == (26.0, 12.0)
    for exclusion in ((30, 30, 34, 37), (27, 13, 29, 14), (14, 25, 20, 27)):
        placed = plate_merge.pack(extents, bed, spacing=2, edge=0, exclusions=[exclusion])
        if placed is None:
            continue
        for key, (px, py) in placed.items():
            w, d = extents[key]
            assert not (px < exclusion[2] and px + w > exclusion[0]
                        and py < exclusion[3] and py + d > exclusion[1])
    assert plate_merge.pack(extents, bed, spacing=2, edge=0, exclusions=[(30, 30, 34, 37)]) is None
