"""#2097: resolve repeated-component <part> metadata and explain genuine duplicate-key ambiguity."""
import json
import xml.etree.ElementTree as ET
import zipfile

import pytest

from print_handy.core import color_geometry, source_colors
from print_handy.jobs import audit as jobs_audit

CORE_NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
PROD_NS = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06'


def _closed_box_model(dx=10.0, dy=20.0, dz=5.0, object_id='1'):
    pts = [(x, y, z) for z in (0.0, float(dz)) for y in (0.0, float(dy)) for x in (0.0, float(dx))]
    faces = [(0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6),
             (0, 1, 5), (0, 5, 4), (2, 6, 7), (2, 7, 3),
             (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5)]
    verts = ''.join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in pts)
    tris = ''.join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{CORE_NS}" xmlns:p="{PROD_NS}">'
        f'<resources><object id="{object_id}" type="model"><mesh>'
        f'<vertices>{verts}</vertices><triangles>{tris}</triangles>'
        f'</mesh></object></resources></model>'
    )


def _row_major_matrix_from_3mf(t):
    return (
        f'{t[0]} {t[3]} {t[6]} {t[9]} '
        f'{t[1]} {t[4]} {t[7]} {t[10]} '
        f'{t[2]} {t[5]} {t[8]} {t[11]} '
        f'0 0 0 1'
    )


def _repeated_component_assembly_3mf(
    path,
    transforms,
    part_entries,
    *,
    build_items=1,
    plates=('1',),
    object_id='2',
    part_id='1',
    duplicate_object_block=False,
    single_mesh_object=False,
    filaments=('#FFFFFF', '#000000'),
):
    """Build a Bambu-style 3MF assembly with repeated component references."""
    if single_mesh_object:
        obj_xml = (
            f'<object id="{object_id}" name="Assembly" type="model"><mesh>'
            '<vertices><vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
            '<vertex x="0" y="20" z="0"/><vertex x="0" y="0" z="5"/></vertices>'
            '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/></triangles>'
            '</mesh></object>'
        )
    else:
        comp_xml = ''.join(
            f'<component p:path="/3D/Objects/object_1.model" objectid="{part_id}" '
            f'transform="{" ".join(str(v) for v in t)}"/>'
            for t in transforms
        )
        obj_xml = f'<object id="{object_id}" type="model"><components>{comp_xml}</components></object>'

    items_xml = ''.join(
        f'<item objectid="{object_id}" transform="1 0 0 0 1 0 0 0 1 {100 + i * 50} 100 0" printable="1"/>'
        for i in range(build_items)
    )
    model_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{CORE_NS}" xmlns:p="{PROD_NS}">'
        f'<resources>{obj_xml}</resources><build>{items_xml}</build></model>'
    )

    def _render_part(entry):
        pid = entry.get('part_id', part_id)
        subtype = entry.get('subtype', 'normal_part')
        metas = [f'<metadata key="name" value="{entry.get("name", "Unit")}"/>']
        if entry.get('matrix') is not None:
            metas.append(f'<metadata key="matrix" value="{entry["matrix"]}"/>')
        if entry.get('extruder') is not None:
            metas.append(f'<metadata key="extruder" value="{entry["extruder"]}"/>')
        for k, v in (entry.get('settings') or {}).items():
            metas.append(f'<metadata key="{k}" value="{v}"/>')
        return f'<part id="{pid}" subtype="{subtype}">{"".join(metas)}</part>'

    cfg_obj = (
        f'<object id="{object_id}">'
        '<metadata key="name" value="Assembly"/>'
        '<metadata key="extruder" value="1"/>'
        f'{"".join(_render_part(entry) for entry in part_entries)}'
        '</object>'
    )
    if duplicate_object_block:
        cfg_obj = cfg_obj + cfg_obj

    plates_xml = ''.join(
        f'<plate><metadata key="plater_id" value="{plater_id}"/>'
        f'<model_instance><metadata key="object_id" value="{object_id}"/>'
        f'<metadata key="instance_id" value="0"/></model_instance></plate>'
        for plater_id in plates
    )
    settings_xml = f'<?xml version="1.0" encoding="UTF-8"?><config>{cfg_obj}{plates_xml}</config>'
    project = json.dumps({
        'filament_colour': list(filaments),
        'filament_type': ['PLA'] * len(filaments),
    }, indent=2)

    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(
            '[Content_Types].xml',
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2015/06/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>',
        )
        archive.writestr(
            '_rels/.rels',
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2015/06/relationships">'
            '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>',
        )
        if not single_mesh_object:
            archive.writestr(
                '3D/_rels/3dmodel.model.rels',
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2015/06/relationships">'
                '<Relationship Target="/3D/Objects/object_1.model" Id="rel1" '
                'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>',
            )
            archive.writestr('3D/Objects/object_1.model', _closed_box_model(10.0, 20.0, 5.0, object_id=part_id))
        archive.writestr('3D/3dmodel.model', model_xml)
        archive.writestr('Metadata/model_settings.config', settings_xml)
        archive.writestr('Metadata/project_settings.config', project)
    return path


def test_repeated_component_assembly_produces_unique_keys_and_passes_audit(tmp_path):
    transforms = [
        [0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, float(i * 30), 0.0, 0.0]
        for i in range(5)
    ]
    part_entries = [
        {'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t), 'extruder': '1'}
        for t in transforms
    ]
    source = _repeated_component_assembly_3mf(tmp_path / 'five-parts.3mf', transforms, part_entries)

    audit_result = jobs_audit.audit(source)
    manifest = audit_result['color_manifest']
    parts = manifest['parts']
    assert [part['key'] for part in parts] == [f'2:1@build:0/{i}' for i in range(5)]
    assert len({part['key'] for part in parts}) == 5
    for part in parts:
        # 10x20x5 box rotated 90 deg around Z measures 20x10x5 individually, never 140x10x5 combined.
        assert part['bounds_mm'] == [20.0, 10.0, 5.0]
        assert not any(k.startswith('_') for k in part)
    assert manifest['plate_usage']['1']['part_keys'] == [part['key'] for part in parts]


def test_repeated_component_assembly_assigns_distinct_extruders_and_settings_by_matrix(tmp_path):
    t0 = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    t1 = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 40.0, 0.0, 0.0]
    # Reverse the metadata order relative to component order in 3D/3dmodel.model.
    part_entries = [
        {'name': 'Second', 'matrix': _row_major_matrix_from_3mf(t1), 'extruder': '2', 'settings': {'wall_loops': '5'}},
        {'name': 'First', 'matrix': _row_major_matrix_from_3mf(t0), 'extruder': '1', 'settings': {'wall_loops': '3'}},
    ]
    source = _repeated_component_assembly_3mf(tmp_path / 'two-color.3mf', [t0, t1], part_entries)

    manifest = source_colors.inventory(source)
    by_key = {part['key']: part for part in manifest['parts']}
    assert set(by_key) == {'2:1@build:0/0', '2:1@build:0/1'}
    assert by_key['2:1@build:0/0']['source_extruder'] == 1
    assert by_key['2:1@build:0/0']['settings'] == {'wall_loops': '3'}
    assert by_key['2:1@build:0/1']['source_extruder'] == 2
    assert by_key['2:1@build:0/1']['settings'] == {'wall_loops': '5'}

    decisions = {
        'schema': 'part_slots_v1',
        'mode': 'per_part',
        'source_sha256': manifest['source_sha256'],
        'choices': {
            'part:2:1@build:0/0': {'slot': 1},
            'part:2:1@build:0/1': {'slot': 2},
        },
    }
    exported = tmp_path / 'exported.3mf'
    mapping, report = color_geometry.export_color_geometry(source, exported, decisions)
    assert mapping == {'0': 1, '1': 2}
    assert {r['part_key']: r['tool'] for r in report['parts']} == {'2:1@build:0/0': 0, '2:1@build:0/1': 1}
    with zipfile.ZipFile(exported) as archive:
        cfg = ET.fromstring(archive.read('Metadata/model_settings.config'))
        part_loops = {
            next(m.get('value') for m in p.findall('metadata') if m.get('key') == 'name'):
            next(m.get('value') for m in p.findall('metadata') if m.get('key') == 'wall_loops')
            for p in cfg.findall('.//part')
        }
        assert part_loops == {'First': '3', 'Second': '5'}


def test_repeated_build_items_of_repeated_component_assembly_stay_unique(tmp_path):
    t0 = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    t1 = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 25.0, 0.0, 0.0]
    part_entries = [
        {'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t0), 'extruder': '1'},
        {'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t1), 'extruder': '1'},
    ]
    source = _repeated_component_assembly_3mf(tmp_path / 'two-items.3mf', [t0, t1], part_entries, build_items=2)
    manifest = source_colors.inventory(source)
    assert [part['key'] for part in manifest['parts']] == [
        '2:1@build:0/0', '2:1@build:0/1', '2:1@build:1/0', '2:1@build:1/1',
    ]


@pytest.mark.parametrize('case', [
    'count_mismatch_single_mesh',
    'duplicate_object_block',
    'colliding_matrices',
    'conflicting_without_matrices',
    'unassigned_plate',
])
def test_ambiguous_duplicate_part_key_refuses_with_object_part_and_plate(tmp_path, case):
    t0 = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
    t1 = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 30.0, 0.0, 0.0]
    kwargs = {'transforms': [t0, t1], 'plates': ('1',)}
    if case == 'count_mismatch_single_mesh':
        kwargs.update({
            'single_mesh_object': True,
            'plates': ('2',),
            'part_entries': [
                {'name': 'Unit', 'extruder': '1'},
                {'name': 'Unit', 'extruder': '1'},
            ],
        })
        expected_plate = 'plate 2'
    elif case == 'duplicate_object_block':
        kwargs.update({
            'transforms': [t0],
            'duplicate_object_block': True,
            'plates': ('3',),
            'part_entries': [{'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t0), 'extruder': '1'}],
        })
        expected_plate = 'plate 3'
    elif case == 'colliding_matrices':
        kwargs.update({
            'part_entries': [
                {'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t0), 'extruder': '1'},
                {'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t0), 'extruder': '2'},
            ],
        })
        expected_plate = 'plate 1'
    elif case == 'conflicting_without_matrices':
        kwargs.update({
            'part_entries': [
                {'name': 'Unit', 'extruder': '1'},
                {'name': 'Unit', 'extruder': '2'},
            ],
        })
        expected_plate = 'plate 1'
    else:
        kwargs.update({
            'plates': (),
            'part_entries': [
                {'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t0), 'extruder': '1'},
                {'name': 'Unit', 'matrix': _row_major_matrix_from_3mf(t0), 'extruder': '1'},
            ],
        })
        expected_plate = 'unassigned'

    source = _repeated_component_assembly_3mf(tmp_path / f'{case}.3mf', **kwargs)
    for entry in (source_colors.inventory, jobs_audit.audit):
        with pytest.raises(RuntimeError, match='duplicate 3MF metadata part selection key') as caught:
            entry(source)
        msg = str(caught.value)
        assert 'object 2' in msg, msg
        assert 'part 1' in msg, msg
        assert expected_plate in msg, msg
