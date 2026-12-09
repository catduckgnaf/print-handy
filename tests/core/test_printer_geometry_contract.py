"""Contract tests for unified per-job printer geometry, rectangular packing, and split-plan binding."""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from print_handy.core import color_geometry, plate_merge, printer_geometry, source_colors, split_fit
from print_handy.core.slice_refusal import SliceRefusal
from tests.pipeline.test_plate_merge import _source


def _single_color_decisions(manifest, slot=4):
    choices = {
        f"part:{part['key']}": {'slot': slot, 'material': 'PLA', 'color': 'white'}
        for part in manifest['parts']
    }
    return {
        'schema': 'part_slots_v1',
        'mode': 'per_part',
        'source_sha256': manifest['source_sha256'],
        'choices': choices,
    }


def test_rectangular_bed_pack_and_split_plan_do_not_collapse_to_square(tmp_path):
    assert plate_merge.pack({'1': (250, 120)}, (300, 180)) is not None
    assert plate_merge.pack({'1': (250, 120)}, (180, 300)) is None

    hull = [(0.0, 0.0), (250.0, 0.0), (250.0, 120.0), (0.0, 120.0)]
    assert plate_merge.pack_polygon({'1': hull}, (300, 180)) is not None
    assert plate_merge.pack_polygon({'1': hull}, (180, 300)) is None

    source = tmp_path / 'rect-split.3mf'
    _source(source, {'1': (250, 120, 10), '2': (250, 120, 10)}, [['1', '2']])
    plan = split_fit.split_plan_100(source, bed=(300, 180), height=150)
    assert plan is not None
    assert [len(group) for group in plan['plates']] == [1, 1]

    # Exceeding the Y edge or Z height still refuses cleanly.
    tall = tmp_path / 'rect-tall.3mf'
    # Each dimension exceeds the height limit, so no supported face turn can
    # make this part short enough for the printer.
    _source(tall, {'1': (250, 151, 151), '2': (250, 120, 10)}, [['1', '2']])
    assert split_fit.split_plan_100(tall, bed=(300, 180), height=150) is None
    wide_y = tmp_path / 'rect-wide-y.3mf'
    _source(wide_y, {'1': (120, 179, 10), '2': (120, 120, 10)}, [['1', '2']])
    # This part does not fit at its authored Y extent, but the planner can
    # turn it. A returned offer must record that turn and pass validation.
    turned = split_fit.split_plan_100(wide_y, bed=(300, 180), height=150)
    assert turned is not None and '1' in turned.get('yaw_by_object', {})
    printer_geometry.validate_split_plan_placements(
        wide_y, turned, {'bed_mm': [300, 180, 150], 'single_copy_edge_mm': 1,
                         'exclusions_mm': []})


def test_validate_split_plan_placements_refuses_sub_micron_edge_overrun(tmp_path):
    source = tmp_path / 'edge-overrun.3mf'
    # _source places object 1 at (25, 30, 0) with width/depth 100x100 -> box [25..125] x [30..130].
    _source(source, {'1': (100, 100, 10), '2': (100, 100, 10)}, [['1', '2']])
    manifest = source_colors.inventory(source)
    geometry = {
        'printer_id': 'u1',
        'model': 'snapmaker.u1',
        'bed_mm': [270.0, 270.0, 270.0],
        'single_copy_edge_mm': 1.0,
        'merge_edge_margin_mm': 1.0,
        'exclusions_mm': [],
    }
    valid_plan = {
        'plates': [['1:1', '2:1']],
        'shifts_by_plate': [{'1': [0.0, 139.0, 0.0], '2': [120.0, 0.0, 0.0]}],
    }
    printer_geometry.validate_split_plan_placements(source, valid_plan, geometry, manifest=manifest)

    overrun_plan = copy.deepcopy(valid_plan)
    # Object 1 Y max = 130 + 139.00046 = 269.00046 > 269.0
    overrun_plan['shifts_by_plate'][0]['1'][1] = 139.00046
    with pytest.raises(RuntimeError, match='exceeds 270x270 mm bed'):
        printer_geometry.validate_split_plan_placements(source, overrun_plan, geometry, manifest=manifest)


def test_split_plan_binding_fails_closed_on_mismatch():
    geometry = {
        'printer_id': 'snapmaker-u1',
        'model': 'snapmaker.u1',
        'bed_mm': [270.0, 270.0, 270.0],
        'single_copy_edge_mm': 1.0,
        'merge_edge_margin_mm': 1.0,
        'exclusions_mm': [],
    }
    plan = {
        'plates': [['1:1'], ['2:1']],
        'yaw_by_object': {'1': 45.0},
    }
    decisions = {
        'mode': 'single_color',
        'source_sha256': 'src-sha',
        'selection': {'slot': 4, 'material': 'PLA', 'color': 'coffee'},
    }
    binding = printer_geometry.build_split_plan_binding(
        plan, geometry, 'src-sha', ['1:1', '2:1'], decisions=decisions,
    )
    bound_plan = {**plan, 'binding': binding}
    adapter = SimpleNamespace(key='snapmaker.u1')

    printer_geometry.verify_split_plan_binding(
        bound_plan,
        printer_id='snapmaker-u1',
        adapter=adapter,
        geometry=geometry,
        source_sha256='src-sha',
        expected_parts={'1:1', '2:1'},
        slot=4,
        decision_sha=binding['color_decisions_sha256'],
    )

    mutations = [
        {'printer_id': 'other-u1'},
        {'adapter': SimpleNamespace(key='flashforge.ad5x')},
        {'geometry': {**geometry, 'bed_mm': [260.0, 270.0, 270.0]}},
        {'geometry': {**geometry, 'single_copy_edge_mm': 2.0}},
        {'geometry': {**geometry, 'exclusions_mm': [[0.0, 0.0, 10.0, 10.0]]}},
        {'source_sha256': 'other-sha'},
        {'expected_parts': {'1:1'}},
        {'slot': 2},
        {'decision_sha': 'other-decision'},
    ]
    for override in mutations:
        kwargs = {
            'printer_id': 'snapmaker-u1',
            'adapter': adapter,
            'geometry': geometry,
            'source_sha256': 'src-sha',
            'expected_parts': {'1:1', '2:1'},
            'slot': 4,
            'decision_sha': binding['color_decisions_sha256'],
            **override,
        }
        with pytest.raises(SliceRefusal):
            printer_geometry.verify_split_plan_binding(bound_plan, **kwargs)

    tampered = copy.deepcopy(bound_plan)
    tampered['yaw_by_object']['1'] = 44.0
    with pytest.raises(SliceRefusal, match='digest mismatch'):
        printer_geometry.verify_split_plan_binding(
            tampered,
            printer_id='snapmaker-u1',
            adapter=adapter,
            geometry=geometry,
            source_sha256='src-sha',
            expected_parts={'1:1', '2:1'},
            slot=4,
            decision_sha=binding['color_decisions_sha256'],
        )

    unbound = copy.deepcopy(bound_plan)
    unbound.pop('binding')
    with pytest.raises(SliceRefusal, match='binding'):
        printer_geometry.verify_split_plan_binding(
            unbound, printer_id='snapmaker-u1', adapter=adapter, geometry=geometry,
            source_sha256='src-sha', expected_parts={'1:1', '2:1'}, slot=4,
            decision_sha=binding['color_decisions_sha256'])

    malformed = {**plan, 'binding': {'schema': 'unknown'}}
    with pytest.raises(SliceRefusal, match='unknown schema'):
        printer_geometry.verify_split_plan_binding(
            malformed,
            printer_id='snapmaker-u1',
            adapter=adapter,
            geometry=geometry,
            source_sha256='src-sha',
            expected_parts={'1:1', '2:1'},
            slot=4,
            decision_sha=binding['color_decisions_sha256'],
        )


def test_export_single_color_plate_refuses_exclusion_overlap(tmp_path):
    source = tmp_path / 'excl-export.3mf'
    _source(source, {'1': (40, 40, 10), '2': (40, 40, 10)}, [['1', '2']])
    manifest = source_colors.inventory(source)
    decisions = _single_color_decisions(manifest, slot=1)
    slot_colors = {'1': {'material': 'PLA', 'hex': '#FFFFFF', 'physical_color_verified': True}}
    geometry = {
        'printer_id': 'excl-printer',
        'model': 'snapmaker.u1',
        'bed_mm': [220.0, 220.0, 220.0],
        'single_copy_edge_mm': 1.0,
        'exclusions_mm': [[0.0, 0.0, 50.0, 50.0]],
    }
    target = tmp_path / 'out.3mf'
    # Object 1 authored at (25..65, 30..70) overlaps exclusion (0..50, 0..50).
    with pytest.raises(RuntimeError, match='declared bed exclusion'):
        color_geometry.export_single_color_plate(
            source, target, decisions, ['1:1'],
            slot_colors=slot_colors, geometry=geometry,
        )
    # Shifting clear of the exclusion succeeds.
    report = color_geometry.export_single_color_plate(
        source, target, decisions, ['1:1'],
        slot_colors=slot_colors, geometry=geometry,
        fit={'scale': 1.0, 'placement_mm': [60.0, 60.0]},
    )
    assert report['placed_bounds_mm'] == [(60.0, 100.0), (60.0, 100.0)]
