"""Shared per-source mesh parse between inventory and volume-plate geometry (#1779)."""
import xml.etree.ElementTree as ET
import zipfile

import pytest

from print_handy.core import color_geometry, mesh_fast, mesh_sidecar, painted_geometry, source_colors

NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
PROD = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06'
BOX_V = [(0, 0, 0), (10, 0, 0), (10, 20, 0), (0, 20, 0), (0, 0, 30), (10, 0, 30), (10, 20, 30), (0, 20, 30)]
BOX_F = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
         (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]


def _write_3mf(path, *, crlf=False, last_indent='    ', item_tf=None, tri_extra='', component=False):
    nl = '\r\n' if crlf else '\n'
    vx = nl + ''.join(
        f'     <vertex x="{a / 3}" y="{b * 1.1}" z="{c}"/>{nl if i < len(BOX_V) - 1 else nl + last_indent}'
        for i, (a, b, c) in enumerate(BOX_V)
    )
    tx = nl + ''.join(
        f'     <triangle v1="{a}" v2="{b}" v3="{c}"{tri_extra}/>{nl if i < len(BOX_F) - 1 else nl + last_indent}'
        for i, (a, b, c) in enumerate(BOX_F)
    )
    tf = f' transform="{item_tf}"' if item_tf else ''
    with zipfile.ZipFile(path, 'w') as archive:
        if not component:
            xml = (
                f'<?xml version="1.0" encoding="UTF-8"?>{nl}'
                f'<model unit="millimeter" xmlns="{NS}">{nl}'
                f' <resources>{nl}'
                f'  <object id="1" type="model" name="box">{nl}'
                f'   <mesh>{nl}'
                f'    <vertices>{vx}</vertices>{nl}'
                f'    <triangles>{tx}</triangles>{nl}'
                f'   </mesh>{nl}'
                f'  </object>{nl}'
                f' </resources>{nl}'
                f' <build><item objectid="1"{tf}/></build>{nl}'
                f'</model>{nl}'
            )
            archive.writestr('3D/3dmodel.model', xml)
        else:
            obj_xml = (
                f'<?xml version="1.0" encoding="UTF-8"?>{nl}'
                f'<model unit="millimeter" xmlns="{NS}">{nl}'
                f' <resources>{nl}'
                f'  <object id="1" type="model" name="box">{nl}'
                f'   <mesh>{nl}'
                f'    <vertices>{vx}</vertices>{nl}'
                f'    <triangles>{tx}</triangles>{nl}'
                f'   </mesh>{nl}'
                f'  </object>{nl}'
                f' </resources>{nl}'
                f' <build/>{nl}'
                f'</model>{nl}'
            )
            root_xml = (
                f'<?xml version="1.0" encoding="UTF-8"?>{nl}'
                f'<model unit="millimeter" xmlns="{NS}" xmlns:p="{PROD}">{nl}'
                f' <resources>{nl}'
                f'  <object id="2" type="model" name="box">{nl}'
                f'   <components><component p:path="/3D/Objects/object_1.model" objectid="1"/></components>{nl}'
                f'  </object>{nl}'
                f' </resources>{nl}'
                f' <build><item objectid="2"{tf}/></build>{nl}'
                f'</model>{nl}'
            )
            settings_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<config>'
                '<object id="2"><metadata key="name" value="box"/><metadata key="extruder" value="1"/>'
                '<part id="1" subtype="normal_part"><metadata key="name" value="box"/>'
                '<metadata key="extruder" value="1"/></part></object>'
                '<plate><metadata key="plater_id" value="1"/>'
                '<model_instance><metadata key="object_id" value="2"/>'
                '<metadata key="instance_id" value="0"/></model_instance></plate>'
                '</config>'
            )
            archive.writestr('3D/3dmodel.model', root_xml)
            archive.writestr('3D/Objects/object_1.model', obj_xml)
            archive.writestr('Metadata/model_settings.config', settings_xml)
    mesh_fast._TABLE_CACHE.clear()
    return path


@pytest.mark.parametrize('kwargs', [
    {},
    {'crlf': True},
    {'item_tf': '-1 0 0 0 1 0 0 0 1 50 0 0'},
    {'item_tf': '0 1 0 -1 0 0 0 0 1 12.5 -3.25 4'},
    {'component': True},
])
def test_canonical_parser_matches_expat_and_export_matches_elementtree_bytes(tmp_path, monkeypatch, kwargs):
    src = _write_3mf(tmp_path / 'src.3mf', **kwargs)
    member = '3D/Objects/object_1.model' if kwargs.get('component') else '3D/3dmodel.model'
    with zipfile.ZipFile(src) as archive:
        raw = archive.read(member)
    fast = mesh_fast._parse_canonical_member(raw)
    assert fast is not None
    monkeypatch.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **kw: None)
    expat_res = mesh_fast._parse_member(raw)
    assert expat_res is not None
    assert fast[1] == expat_res[1]
    assert list(fast[0]) == list(expat_res[0])
    assert fast[0]['1'] == expat_res[0]['1']
    monkeypatch.undo()

    out_fast = tmp_path / 'fast.3mf'
    out_slow = tmp_path / 'slow.3mf'
    color_geometry.export_volume_plate(src, out_fast, scale=1.5, bed=(256, 256))
    monkeypatch.setattr(mesh_fast, 'archive_tables', lambda z, n: (z.read(n), None))
    color_geometry.export_volume_plate(src, out_slow, scale=1.5, bed=(256, 256))
    with zipfile.ZipFile(out_fast) as a, zipfile.ZipFile(out_slow) as b:
        assert a.read('3D/3dmodel.model') == b.read('3D/3dmodel.model')
        assert a.read('Metadata/model_settings.config') == b.read('Metadata/model_settings.config')
    with zipfile.ZipFile(out_fast) as a:
        info = a.getinfo('3D/3dmodel.model')
        assert mesh_sidecar.tables(out_fast, info) is not None


def test_painted_triangles_decline_canonical_fast_path_for_expat(tmp_path):
    src = _write_3mf(tmp_path / 'painted.3mf', tri_extra=' paint_color="4"')
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model')
    assert mesh_fast._parse_canonical_member(raw) is None
    tables, _struct = mesh_fast._parse_member(raw)
    assert '1' in tables


def test_inventory_and_geometry_share_one_parse_without_full_et(tmp_path, monkeypatch):
    src = _write_3mf(tmp_path / 'shared.3mf', component=True)
    parse_calls = []
    real_parse = mesh_fast._parse_member

    def spy_parse(data, want_triangles=True):
        raw = data if isinstance(data, (bytes, bytearray)) else b''
        if raw.count(b'<vertex') == 8:
            parse_calls.append(len(raw))
        return real_parse(data, want_triangles)

    monkeypatch.setattr(mesh_fast, '_parse_member', spy_parse)
    full_xml_parses = []
    real_fromstring = ET.fromstring

    def spy_fromstring(payload, *args, **kwargs):
        if isinstance(payload, (bytes, str)) and (b'<vertex' in payload if isinstance(payload, bytes) else '<vertex' in payload):
            full_xml_parses.append(len(payload))
        return real_fromstring(payload, *args, **kwargs)

    monkeypatch.setattr(ET, 'fromstring', spy_fromstring)

    out = tmp_path / 'out.3mf'
    with painted_geometry.decode_scope(), source_colors.inventory_scope():
        manifest = source_colors.inventory(src)
        assert manifest['parts'][0]['bounds_mm'] == [3.3, 22.0, 30.0]
        color_geometry.export_volume_plate(src, out, bed=(220, 220))

    assert len(parse_calls) == 1
    assert full_xml_parses == []


def test_shared_per_source_result_is_observed_by_both_inventory_and_geometry(tmp_path, monkeypatch):
    """If either inventory or geometry stops reading the shared per-source table, this fails (#1779)."""
    src = _write_3mf(tmp_path / 'shared-data.3mf', component=True)
    real_archive_tables = mesh_fast.archive_tables
    calls = []
    scaled_ids = set()

    def scaled_shared_tables(archive, name):
        struct, tables = real_archive_tables(archive, name)
        calls.append(name)
        if tables and '1' in tables and id(tables['1']) not in scaled_ids:
            # Scale the shared MeshTable once at the source parse boundary; both
            # inventory and geometry must consume this same object.
            orig = tables['1']
            mutated = mesh_fast.MeshTable(
                orig.vertices * 2.0, orig.triangles,
                plain_xml=orig.plain_xml, xml_layout=orig.xml_layout,
            )
            tables['1'] = mutated
            scaled_ids.add(id(mutated))
        return struct, tables

    monkeypatch.setattr(mesh_fast, 'archive_tables', scaled_shared_tables)
    monkeypatch.setattr(source_colors, 'archive_tables', scaled_shared_tables)
    out = tmp_path / 'out.3mf'
    with painted_geometry.decode_scope(), source_colors.inventory_scope():
        manifest = source_colors.inventory(src)
        geom = color_geometry.export_volume_plate(src, out, bed=(220, 220))

    assert manifest['parts'][0]['bounds_mm'] == [6.7, 44.0, 60.0]
    extents = [round(hi - lo, 1) for lo, hi in geom['build_bounds_mm']]
    assert extents == [6.7, 44.0, 60.0]
    assert calls.count('3D/Objects/object_1.model') >= 2


def test_mixed_crlf_lf_normalizes_to_uniform_layout_and_matches_et_bytes(tmp_path, monkeypatch):
    src = _write_3mf(tmp_path / 'mixed.3mf', crlf=True)
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model').replace(b'\r\n     <vertex', b'\n     <vertex', 1)
    with zipfile.ZipFile(src, 'w') as archive:
        archive.writestr('3D/3dmodel.model', raw)
    mesh_fast._TABLE_CACHE.clear()
    fast = mesh_fast._parse_canonical_member(raw)
    assert fast is not None and fast[0]['1'].xml_layout is not None

    out_fast = tmp_path / 'fast.3mf'
    out_slow = tmp_path / 'slow.3mf'
    color_geometry.export_volume_plate(src, out_fast)
    monkeypatch.setattr(mesh_fast, 'archive_tables', lambda z, n: (z.read(n), None))
    color_geometry.export_volume_plate(src, out_slow)
    with zipfile.ZipFile(out_fast) as a, zipfile.ZipFile(out_slow) as b:
        assert a.read('3D/3dmodel.model') == b.read('3D/3dmodel.model')


def test_trailing_junk_coordinate_declines_canonical_parser(tmp_path):
    src = _write_3mf(tmp_path / 'bad.3mf')
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model').replace(b'z="30"/>', b'z="30-4"/>', 1)
    assert mesh_fast._parse_canonical_member(raw) is None
    assert mesh_fast.mesh_tables(raw) is None


def test_nested_inventory_scope_reuses_check_source_and_parse_across_slice(tmp_path, monkeypatch):
    from print_handy.core import intake_resources
    src = _write_3mf(tmp_path / 'nested.3mf', component=True)
    checks = []
    parses = []
    real_check = intake_resources.check_source
    real_parse = mesh_fast._parse_member

    def spy_check(path):
        checks.append(path)
        return real_check(path)

    def spy_parse(data, want_triangles=True):
        raw = data if isinstance(data, (bytes, bytearray)) else b''
        if raw.count(b'<vertex') == 8:
            parses.append(len(raw))
        return real_parse(data, want_triangles)

    monkeypatch.setattr(intake_resources, 'check_source', spy_check)
    monkeypatch.setattr(mesh_fast, '_parse_member', spy_parse)

    with painted_geometry.decode_scope(), source_colors.inventory_scope():
        source_colors.inventory(src)
        with painted_geometry.decode_scope(), source_colors.inventory_scope():
            source_colors.inventory(src)
            color_geometry.export_volume_plate(src, tmp_path / 'out.3mf', bed=(220, 220))

    assert len(checks) == 1
    assert len(parses) == 1


def test_members_above_the_canonical_cap_stream_through_expat(tmp_path, monkeypatch):
    # The whole-buffer fast parse peaks near 12x the member size, so members
    # above the cap keep the streaming Expat path and its memory contract
    # (tests/test_intake_resources.py::test_large_mesh_streams_successfully).
    src = _write_3mf(tmp_path / 'box.3mf')
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model')
    assert mesh_fast._parse_canonical_member(raw) is not None
    monkeypatch.setattr(mesh_fast, '_CANONICAL_MAX_BYTES', len(raw) - 1)
    assert mesh_fast._parse_canonical_member(raw) is None
    tables, _struct = mesh_fast._parse_member(raw)  # Expat still parses it
    assert len(tables['1'].triangles) == len(BOX_F)
    assert mesh_fast._ARCHIVE_READ_MAX_BYTES <= 4 * 1024 * 1024
