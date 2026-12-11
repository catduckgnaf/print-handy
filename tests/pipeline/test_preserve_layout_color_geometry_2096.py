"""#2096: preserve pre-placed layout across color_geometry, slice_route and slice_model."""
import json
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from types import SimpleNamespace as S

import pytest

import print_handy
from print_handy import printers, settings
from print_handy.core import (
    color_geometry,
    model_job,
    orca_adapter,
    printer_geometry,
    slice_guard,
    source_colors,
    split_fit,
    spoolman_client,
)
from print_handy.jobs import filament as jobs_filament
from print_handy.jobs import slice as jobs_slice
from tests.pipeline.test_generic_runtime import use_model
from tests.pipeline.test_plate_merge import STATE

CORE_NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'


def _placed_box_3mf(path, boxes, *, filaments=None, layer_changes=False):
    """Create a 3MF whose build items already sit at exact world bounds.

    boxes: [(object_id, (x0, y0, z0), (dx, dy, dz), extruder), ...]
    """
    resources, items, cfg_objs, plate_insts = [], [], [], []
    for oid, (x0, y0, z0), (dx, dy, dz), ext in boxes:
        pts = [(x, y, z) for z in (0.0, float(dz)) for y in (0.0, float(dy)) for x in (0.0, float(dx))]
        faces = [(0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6),
                 (0, 1, 5), (0, 5, 4), (2, 6, 7), (2, 7, 3),
                 (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5)]
        verts = ''.join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in pts)
        tris = ''.join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
        resources.append(
            f'<object id="{oid}" name="Part {oid}" type="model"><mesh>'
            f'<vertices>{verts}</vertices><triangles>{tris}</triangles></mesh></object>'
        )
        items.append(
            f'<item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 {x0} {y0} {z0}" printable="1"/>'
        )
        cfg_objs.append(
            f'<object id="{oid}"><metadata key="name" value="Part {oid}"/>'
            f'<metadata key="extruder" value="{ext}"/>'
            f'<part id="{oid}" subtype="normal_part"><metadata key="name" value="Part {oid}"/>'
            f'<metadata key="extruder" value="{ext}"/></part></object>'
        )
        plate_insts.append(
            f'<model_instance><metadata key="object_id" value="{oid}"/>'
            f'<metadata key="instance_id" value="0"/></model_instance>'
        )
    model_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{CORE_NS}">'
        f'<resources>{"".join(resources)}</resources>'
        f'<build>{"".join(items)}</build></model>'
    )
    settings_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><config>{"".join(cfg_objs)}'
        f'<plate><metadata key="plater_id" value="1"/>{"".join(plate_insts)}</plate></config>'
    )
    colors = filaments or ['#FFFFFF']
    project = json.dumps({
        'filament_colour': colors,
        'filament_type': ['PLA'] * len(colors),
    }, indent=2)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml',
                         '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2015/06/content-types"></Types>')
        archive.writestr('3D/3dmodel.model', model_xml)
        archive.writestr('Metadata/model_settings.config', settings_xml)
        archive.writestr('Metadata/project_settings.config', project)
        if layer_changes:
            archive.writestr(
                'Metadata/custom_gcode_per_layer.xml',
                '<?xml version="1.0" encoding="utf-8"?><custom_gcodes_per_layer>'
                '<plate><metadata key="plater_id" value="1"/>'
                '<layer top_z="2.0" type="2" extruder="2" color="#000000" extra="" gcode="M600"/>'
                '</plate></custom_gcodes_per_layer>',
            )
    return path


def _per_part_decisions(path, slot_by_extruder=None):
    manifest = source_colors.inventory(path)
    slot_by_extruder = slot_by_extruder or {1: 1}
    choices = {}
    for row in source_colors.canonical_prompts(manifest):
        ext = row.get('source_extruder') or 1
        choices[row['key']] = {'slot': slot_by_extruder.get(ext, 1)}
    return {
        'schema': 'part_slots_v1',
        'mode': 'per_part',
        'source_sha256': manifest['source_sha256'],
        'choices': choices,
    }


def _single_color_decisions(path, slot=4, *, pause=False):
    manifest = source_colors.inventory(path)
    state = json.loads(STATE.read_text())
    selection = jobs_filament.resolve_filament_selection(
        state, dict(state['filament_slots'][str(slot)], slot=slot),
    )
    decisions = {
        'schema': 'part_slots_v1',
        'mode': 'single_color',
        'source_sha256': manifest['source_sha256'],
        'selection': selection,
    }
    if pause:
        decisions['height_colors'] = 'pause'
    return decisions


def _bounds_of_3mf(path):
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read('3D/3dmodel.model'))
        printable_ids = {
            item.get('objectid') for item in root.iter()
            if item.tag.split('}')[-1] == 'item' and item.get('printable', '1') != '0'
        }
        return color_geometry._world_bounds(archive, printable_ids)


def test_export_color_geometry_preserve_layout_keeps_off_center_exclusion_avoiding_placement(tmp_path):
    # Centered on 270x270 would land at [95, 175] x [95, 175] and overlap [0, 0, 120, 120].
    source = _placed_box_3mf(tmp_path / 'source.3mf', [('1', (130.0, 130.0, 0.0), (80.0, 80.0, 10.0), 1)])
    geometry = {'bed_mm': [270.0, 270.0, 270.0], 'exclusions_mm': [[0.0, 0.0, 120.0, 120.0]]}
    target = tmp_path / 'exported.3mf'
    _mapping, report = color_geometry.export_color_geometry(
        source, target, _per_part_decisions(source),
        tower_mm=0, printer_geometry=geometry, preserve_layout=True,
    )
    assert report['translation_mm'] == [0.0, 0.0, 0.0]
    assert report['parts'][0]['bounds_mm'] == [(130.0, 210.0), (130.0, 210.0), (0.0, 10.0)]
    assert _bounds_of_3mf(target) == [[(130.0, 210.0), (130.0, 210.0), (0.0, 10.0)]]


@pytest.mark.parametrize('hazard', ['out_of_bed', 'over_z', 'in_exclusion'])
def test_export_color_geometry_preserve_layout_still_rejects_out_of_bed_and_exclusion(tmp_path, hazard):
    origin = (195.0, 130.0, 0.0) if hazard == 'out_of_bed' else (20.0, 20.0, 0.0) if hazard == 'in_exclusion' else (130.0, 130.0, 0.0)
    height = 250.0 if hazard == 'over_z' else 10.0
    source = _placed_box_3mf(tmp_path / f'{hazard}.3mf', [('1', origin, (80.0, 80.0, height), 1)])
    geometry = {'bed_mm': [270.0, 270.0, 200.0], 'exclusions_mm': [[0.0, 0.0, 120.0, 120.0]]}
    target = tmp_path / 'existing.3mf'
    target.write_bytes(b'unchanged')
    with pytest.raises(RuntimeError, match='target printer|bed exclusion'):
        color_geometry.export_color_geometry(
            source, target, _per_part_decisions(source),
            tower_mm=0, printer_geometry=geometry, preserve_layout=True,
        )
    assert target.read_bytes() == b'unchanged'


@pytest.mark.parametrize('conflict', ['item_shifts', 'scale'])
def test_export_color_geometry_preserve_layout_refuses_incompatible_placement_args(tmp_path, conflict):
    source = _placed_box_3mf(tmp_path / 'source.3mf', [('1', (130.0, 130.0, 0.0), (40.0, 40.0, 10.0), 1)])
    kwargs = {'item_shifts': {'1': [0.0, 0.0, 0.0]}} if conflict == 'item_shifts' else {'scale': 0.8}
    with pytest.raises(RuntimeError, match='preserve_layout'):
        color_geometry.export_color_geometry(
            source, None, _per_part_decisions(source), tower_mm=0, preserve_layout=True, **kwargs,
        )


@pytest.mark.parametrize('model,mode,pause,filaments,slots', [
    ('snapmaker.u1', 'single_color', False, ['#FFFFFF'], {1: 4}),
    ('flashforge.ad5m', 'single_color', True, ['#FFFFFF', '#000000'], {1: 1}),
    ('flashforge.ad5x', 'per_part', False, ['#FFFFFF'], {1: 1}),
    ('flashforge.ad5x', 'per_part', False, ['#FFFFFF', '#000000'], {1: 1, 2: 1}),
    ('snapmaker.u1', 'per_part', False, ['#FFFFFF'], {1: 4}),
])
def test_slice_model_forwards_preserve_layout_on_multitool_pause_and_per_part(
    tmp_path, monkeypatch, model, mode, pause, filaments, slots
):
    boxes = [('1', (130.0, 130.0, 0.0), (70.0, 70.0, 10.0), 1)]
    if len(filaments) > 1 and mode == 'per_part':
        boxes = [
            ('1', (130.0, 130.0, 0.0), (30.0, 70.0, 10.0), 1),
            ('2', (170.0, 130.0, 0.0), (30.0, 70.0, 10.0), 2),
        ]
    source = _placed_box_3mf(
        tmp_path / 'source.3mf', boxes, filaments=filaments, layer_changes=pause,
    )
    bed_xy = [270.0, 270.0] if model == 'snapmaker.u1' else [220.0, 220.0]
    geometry = {
        'printer_id': model,
        'model': model,
        'bed_mm': [*bed_xy, 220.0],
        'single_copy_edge_mm': 1.0,
        'merge_edge_margin_mm': 1.0,
        'exclusions_mm': [[0.0, 0.0, 120.0, 120.0]],
    }
    cfg = settings.load(local=False, environ={'PRINT_HANDY__PRINTER__MODEL': model})
    adapter = printers.get(model, cfg)
    monkeypatch.setattr(printer_geometry, 'resolve_printer_geometry', lambda **kw: geometry)
    monkeypatch.setattr(orca_adapter, '_validate_slice_decisions', lambda manifest, dec, *a, **kw: dec)
    monkeypatch.setattr(orca_adapter, 'pre_slice', lambda **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter, 'post_slice', lambda *a, **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter.sg, 'enforce_approved_baseline', lambda out, **k: slice_guard.Result())
    monkeypatch.setattr(spoolman_client, 'get_spool', lambda *a, **k: None)

    seen_bounds = []

    def fake_run(command, **_kwargs):
        seen_bounds.append(_bounds_of_3mf(Path(command[-1])))
        out = Path(command[command.index('--outputdir') + 1]) / 'plate_1.gcode'
        tool_line = 'T3\n' if model == 'snapmaker.u1' else 'T0\n'
        out.write_text(
            '; generated by OrcaSlicer 2.4.2\n'
            '; nozzle_diameter = 0.4\n'
            '; filament_type = PLA\n'
            'M190 S60\n'
            'M104 S210 T0\n'
            f'{tool_line}G1 X10 Y10 Z0.2\nEND_PRINT\n'
        )
        return S(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(orca_adapter.subprocess, 'run', fake_run)

    state = json.loads(STATE.read_text())
    state['bed_mm'] = list(bed_xy)
    state['max_print_height_mm'] = 220.0
    if model == 'flashforge.ad5m':
        decisions = _single_color_decisions(source, slot=1, pause=True)
    elif mode == 'single_color':
        decisions = _single_color_decisions(source, slot=4, pause=False)
    else:
        decisions = _per_part_decisions(source, slots)

    _out, provenance, _cfg = orca_adapter.slice_model(
        source, tmp_path / 'slice', state,
        adapter=adapter, color_decisions=decisions, preserve_layout=True, towerless=True,
    )
    assert len(seen_bounds) == 1
    expected = [[(x0, x0 + dx), (y0, y0 + dy), (z0, z0 + dz)] for _oid, (x0, y0, z0), (dx, dy, dz), _ext in boxes]
    for got_box, want_box in zip(seen_bounds[0], expected, strict=True):
        for axis in range(3):
            assert got_box[axis][0] == pytest.approx(want_box[axis][0], abs=1e-4)
            assert got_box[axis][1] == pytest.approx(want_box[axis][1], abs=1e-4)
    assert provenance['geometry']['translation_mm'] == [0.0, 0.0, 0.0]


@pytest.mark.parametrize('model,bed_xyz', [
    ('snapmaker.u1', [270.0, 270.0, 270.0]),
    ('flashforge.ad5x', [220.0, 220.0, 220.0]),
])
def test_full_size_split_multitool_and_single_tool_preserve_verified_plate_placement(
    tmp_path, monkeypatch, model, bed_xyz
):
    source = _placed_box_3mf(
        tmp_path / 'split-source.3mf',
        [
            ('1', (10.0, 10.0, 0.0), (40.0, 40.0, 10.0), 1),
            ('2', (60.0, 10.0, 0.0), (40.0, 40.0, 10.0), 1),
        ],
    )
    manifest = source_colors.inventory(source)
    adapter = use_model(monkeypatch, model)
    slot = 4
    decisions = _single_color_decisions(source, slot=slot)
    geometry = {
        'printer_id': jobs_slice._job_printer_id({}),
        'model': model,
        'bed_mm': list(bed_xyz),
        'single_copy_edge_mm': 1.0,
        'merge_edge_margin_mm': 1.0,
        'exclusions_mm': [[0.0, 0.0, 125.0, 125.0]],
    }
    part_keys = [p['key'] for p in manifest['parts']]
    plan = {
        'plates': [[part_keys[0]], [part_keys[1]]],
        'scale': 1.0,
        'placement_by_object': {'1': [135.0, 135.0], '2': [145.0, 145.0]},
    }
    plan['binding'] = printer_geometry.build_split_plan_binding(
        plan, geometry, manifest['source_sha256'], part_keys, decisions,
    )
    job_path = tmp_path / 'JOB.json'
    job_path.write_text(json.dumps({
        'source_url': 'https://www.printables.com/model/1-synthetic',
        'title': 'Synthetic Split',
        'downloaded_file': str(source),
        'printer_model': adapter.key,
        'audit': {'plates': 1},
        'color_decisions': decisions,
        'full_size_split_plan': plan,
        'slice_approval': {'approved': True, 'scale': 1.0, 'plates': plan['plates']},
    }))

    state = json.loads(STATE.read_text())
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    monkeypatch.setattr(printer_geometry, 'resolve_printer_geometry', lambda **kw: geometry)
    monkeypatch.setattr(jobs_slice, '_recipe_changed', lambda *a, **k: False)
    monkeypatch.setattr(jobs_slice, 'finalize_multicolor', lambda *a, **k: None)
    monkeypatch.setattr(jobs_slice, 'verify_gcode_offline', lambda *a, **k: {'ok': True})
    monkeypatch.setattr(orca_adapter, 'pre_slice', lambda **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter, 'post_slice', lambda *a, **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter.sg, 'enforce_approved_baseline', lambda out, **k: slice_guard.Result())
    monkeypatch.setattr(spoolman_client, 'get_spool', lambda *a, **k: None)

    seen_by_call = []

    def fake_run(command, **_kwargs):
        seen_by_call.append(_bounds_of_3mf(Path(command[-1])))
        out = Path(command[command.index('--outputdir') + 1]) / 'plate_1.gcode'
        tool_line = f'T{slot - 1}\n' if model == 'snapmaker.u1' else 'T0\n'
        out.write_text(
            '; generated by OrcaSlicer 2.4.2\n'
            '; nozzle_diameter = 0.4\n'
            '; filament_type = PLA\n'
            'M190 S60\n'
            'M104 S210 T0\n'
            f'{tool_line}G1 X10 Y10 Z0.2\nEND_PRINT\n'
        )
        return S(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(orca_adapter.subprocess, 'run', fake_run)

    outputs = jobs_slice.slice_job(job_path)
    assert len(outputs) == 2
    assert len(seen_by_call) == 2
    expected_plates = [
        [(135.0, 175.0), (135.0, 175.0), (0.0, 10.0)],
        [(145.0, 185.0), (145.0, 185.0), (0.0, 10.0)],
    ]
    for plate_boxes, expected in zip(seen_by_call, expected_plates, strict=True):
        assert len(plate_boxes) == 1
        for axis in range(3):
            assert plate_boxes[0][axis][0] == pytest.approx(expected[axis][0], abs=1e-3)
            assert plate_boxes[0][axis][1] == pytest.approx(expected[axis][1], abs=1e-3)


def test_all_shipped_process_templates_disable_skirt_loops():
    templates_root = Path(print_handy.__file__).parent / 'templates' / 'orca'
    found = sorted(templates_root.glob('*/process.json'))
    assert len(found) > 10
    not_disabled = [
        f'{p.parent.name}/process.json={json.loads(p.read_text()).get("skirt_loops")!r}'
        for p in found
        if json.loads(p.read_text()).get('skirt_loops') != '0'
    ]
    assert not_disabled == []


def test_split_plan_records_shifts_for_rect_packed_wide_authored_plate(tmp_path, monkeypatch):
    source = _placed_box_3mf(
        tmp_path / 'wide-spread.3mf',
        [
            ('1', (0.0, 0.0, 0.0), (80.0, 80.0, 20.0), 1),
            ('2', (150.0, 0.0, 0.0), (170.0, 186.0, 10.0), 1),
            ('3', (750.0, 0.0, 0.0), (110.0, 110.0, 10.0), 1),
        ],
    )
    bed_xyz = (220.0, 220.0, 220.0)
    plan = split_fit.split_plan_100(source, bed=bed_xyz)
    assert plan is not None
    assert len(plan['plates']) == 2
    manifest = source_colors.inventory(source)
    key_to_oid = {p['key']: str(p['object_id']) for p in manifest['parts']}
    shared_index = next(
        idx for idx, plate_keys in enumerate(plan['plates'])
        if {key_to_oid[k] for k in plate_keys} == {'1', '3'}
    )
    shifts_by_plate = plan.get('shifts_by_plate') or []
    assert len(shifts_by_plate) == 2
    assert isinstance(shifts_by_plate[shared_index], dict)
    assert set(shifts_by_plate[shared_index]) == {'1', '3'}

    geometry = {
        'printer_id': jobs_slice._job_printer_id({}),
        'model': 'flashforge.ad5x',
        'bed_mm': list(bed_xyz),
        'single_copy_edge_mm': 1.0,
        'merge_edge_margin_mm': 1.0,
        'exclusions_mm': [],
    }
    printer_geometry.validate_split_plan_placements(source, plan, geometry, manifest=manifest)

    adapter = use_model(monkeypatch, 'flashforge.ad5x')
    slot = 2
    decisions = _single_color_decisions(source, slot=slot)
    part_keys = [p['key'] for p in manifest['parts']]
    plan['binding'] = printer_geometry.build_split_plan_binding(
        plan, geometry, manifest['source_sha256'], part_keys, decisions,
    )
    job_path = tmp_path / 'JOB.json'
    job_path.write_text(json.dumps({
        'source_url': 'https://www.printables.com/model/1-synthetic',
        'title': 'Synthetic Wide Rect Split',
        'downloaded_file': str(source),
        'printer_model': adapter.key,
        'audit': {'plates': 1},
        'color_decisions': decisions,
        'full_size_split_plan': plan,
        'slice_approval': {'approved': True, 'scale': 1.0, 'plates': plan['plates']},
    }))

    state = json.loads(STATE.read_text())
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **k: state)
    monkeypatch.setattr(printer_geometry, 'resolve_printer_geometry', lambda **kw: geometry)
    monkeypatch.setattr(jobs_slice, '_recipe_changed', lambda *a, **k: False)
    monkeypatch.setattr(jobs_slice, 'finalize_multicolor', lambda *a, **k: None)
    monkeypatch.setattr(jobs_slice, 'verify_gcode_offline', lambda *a, **k: {'ok': True})
    monkeypatch.setattr(orca_adapter, 'pre_slice', lambda **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter, 'post_slice', lambda *a, **k: slice_guard.Result())
    monkeypatch.setattr(orca_adapter.sg, 'enforce_approved_baseline', lambda out, **k: slice_guard.Result())
    monkeypatch.setattr(spoolman_client, 'get_spool', lambda *a, **k: None)

    seen_calls = []

    def spy_slice_model(source_arg, folder, state_arg, **kwargs):
        seen_calls.append({
            'preserve_layout': kwargs.get('preserve_layout'),
            'bounds': _bounds_of_3mf(Path(source_arg)),
        })
        out = Path(folder) / 'plate_1.gcode'
        Path(folder).mkdir(parents=True, exist_ok=True)
        out.write_text(
            '; generated by OrcaSlicer 2.4.2\n'
            '; nozzle_diameter = 0.4\n'
            '; filament_type = PLA\n'
            'M190 S60\n'
            'M104 S210 T0\n'
            'T0\nG1 X10 Y10 Z0.2\nEND_PRINT\n'
        )
        return out, {'tool_mapping': {'0': slot}, 'temperatures': {'nozzle': 210, 'bed': 60}}, []

    monkeypatch.setattr(orca_adapter, 'slice_model', spy_slice_model)

    outputs = jobs_slice.slice_job(job_path)
    assert len(outputs) == 2
    assert len(seen_calls) == 2
    assert all(call['preserve_layout'] is True for call in seen_calls)
    shared_bounds = seen_calls[shared_index]['bounds']
    assert len(shared_bounds) == 2
    for box in shared_bounds:
        assert 0.0 <= box[0][0] and box[0][1] <= 219.0 + 1e-4
        assert 0.0 <= box[1][0] and box[1][1] <= 219.0 + 1e-4


def test_split_plan_keeps_none_for_small_authored_plate_that_already_fits(tmp_path):
    source = _placed_box_3mf(
        tmp_path / 'small-fit.3mf',
        [
            ('1', (10.0, 10.0, 0.0), (50.0, 50.0, 10.0), 1),
            ('2', (80.0, 10.0, 0.0), (50.0, 50.0, 10.0), 1),
        ],
    )
    assert split_fit.split_plan_100(source, bed=(220.0, 220.0, 220.0)) is None


def test_split_plan_records_shifts_for_small_span_rect_bin_authored_off_bed(tmp_path):
    authored = {
        '1': ((10.0, 10.0, 0.0), (170.0, 186.0, 10.0)),
        '2': ((750.0, 10.0, 0.0), (50.0, 50.0, 10.0)),
        '3': ((850.0, 10.0, 0.0), (50.0, 50.0, 10.0)),
    }
    source = _placed_box_3mf(
        tmp_path / 'small-span-off-bed.3mf',
        [(oid, origin, size, 1) for oid, (origin, size) in authored.items()],
    )
    bed_xyz = (220.0, 220.0, 220.0)
    plan = split_fit.split_plan_100(source, bed=bed_xyz)
    assert plan is not None
    assert len(plan['plates']) == 2
    manifest = source_colors.inventory(source)
    key_to_oid = {p['key']: str(p['object_id']) for p in manifest['parts']}
    shared_index = next(
        idx for idx, plate_keys in enumerate(plan['plates'])
        if {key_to_oid[k] for k in plate_keys} == {'2', '3'}
    )
    shifts_by_plate = plan.get('shifts_by_plate') or []
    assert len(shifts_by_plate) == 2
    shared_shifts = shifts_by_plate[shared_index]
    assert isinstance(shared_shifts, dict)
    assert set(shared_shifts) == {'2', '3'}

    geometry = {
        'printer_id': jobs_slice._job_printer_id({}),
        'model': 'flashforge.ad5x',
        'bed_mm': list(bed_xyz),
        'single_copy_edge_mm': 1.0,
        'merge_edge_margin_mm': 1.0,
        'exclusions_mm': [],
    }
    printer_geometry.validate_split_plan_placements(source, plan, geometry, manifest=manifest)
    for oid in ('2', '3'):
        (x0, y0, _z0), (dx, dy, _dz) = authored[oid]
        sx, sy, _sz = shared_shifts[oid]
        assert 1.0 - 1e-6 <= x0 + sx and x0 + dx + sx <= 219.0 + 1e-6
        assert 1.0 - 1e-6 <= y0 + sy and y0 + dy + sy <= 219.0 + 1e-6

    off_bed_only = _placed_box_3mf(
        tmp_path / 'small-span-off-bed-only.3mf',
        [
            ('1', (750.0, 10.0, 0.0), (50.0, 50.0, 10.0), 1),
            ('2', (850.0, 10.0, 0.0), (50.0, 50.0, 10.0), 1),
        ],
    )
    one_plate = split_fit.split_plan_100(off_bed_only, bed=bed_xyz)
    assert one_plate is not None
    assert len(one_plate['plates']) == 1
    assert isinstance(one_plate.get('shifts_by_plate'), list)
    assert set(one_plate['shifts_by_plate'][0]) == {'1', '2'}
    printer_geometry.validate_split_plan_placements(
        off_bed_only, one_plate, geometry, manifest=source_colors.inventory(off_bed_only),
    )
