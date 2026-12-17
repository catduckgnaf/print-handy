"""Shared per-source mesh parse between inventory and volume-plate geometry (#1779)."""
import itertools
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


def test_painted_triangles_read_as_expat_reads_them(tmp_path, monkeypatch):
    # Until #2168 the plain reader declined a painted member and Expat read it. It now takes one
    # paint_color itself; what a caller sees stays what Expat returns: tables not marked plain XML.
    src = _write_3mf(tmp_path / 'painted.3mf', tri_extra=' paint_color="4"')
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model')
    tables, struct = mesh_fast._parse_member(raw)
    assert '1' in tables
    assert not tables['1'].plain_xml
    assert tables['1'].xml_layout is None
    with monkeypatch.context() as expat_only:
        expat_only.setattr(mesh_fast, '_native_first', lambda data: (None, None))
        expat_only.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **k: None)
        expat_tables, expat_struct = mesh_fast._parse_member(raw)
    assert struct == expat_struct
    assert list(tables) == list(expat_tables)
    for oid, table in tables.items():
        assert table.vertices.tobytes() == expat_tables[oid].vertices.tobytes()
        assert table.triangles.tobytes() == expat_tables[oid].triangles.tobytes()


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


def test_members_above_the_buffer_cap_use_the_chunked_fast_path(tmp_path, monkeypatch):
    """Members too big for one ``bytes.split`` still take the canonical fast path (#2023).

    The whole-buffer split peaks near 12x the member, so anything larger is cut
    on ``/>`` into a bounded carry and filled into preallocated arrays.
    ``archive_tables`` keeps streaming those members (it does not slurp them).
    """
    src = _write_3mf(tmp_path / 'box.3mf')
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model')
    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', len(raw) - 1)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 8)  # cuts inside elements
    fast = mesh_fast._parse_canonical_member(raw)
    assert fast is not None and fast[0]['1'].plain_xml is True
    buffered = mesh_fast._parse_canonical_buffer(raw)
    assert fast[0]['1'].xml_layout == buffered[0]['1'].xml_layout
    monkeypatch.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **kw: None)
    monkeypatch.setattr(mesh_fast, '_parse_canonical_stream', lambda *a, **kw: None)
    expat_res = mesh_fast._parse_member(raw)
    assert fast[1] == expat_res[1]
    assert fast[0]['1'] == expat_res[0]['1']
    assert mesh_fast._ARCHIVE_READ_MAX_BYTES <= 4 * 1024 * 1024


def _elementtree_meshes(raw):
    root = ET.fromstring(raw)
    found = {}
    for obj in root.findall(f'{{{NS}}}resources/{{{NS}}}object'):
        verts = [
            (float(v.get('x')), float(v.get('y')), float(v.get('z')))
            for v in obj.findall(f'.//{{{NS}}}vertex')
        ]
        tris = [
            (int(t.get('v1')), int(t.get('v2')), int(t.get('v3')))
            for t in obj.findall(f'.//{{{NS}}}triangle')
        ]
        found[obj.get('id')] = (verts, tris)
    return found


def _multi_mesh_xml(*, crlf=False, spaced=False):
    nl = '\r\n' if crlf else '\n'
    slash = ' ' if spaced else ''
    bodies = []
    for oid, z in (('1', '0'), ('2', '1.5')):
        verts = ''.join(
            f'{nl}     <vertex x="{i}" y="{z}" z="0"{slash}/>'
            for i in range(3)
        )
        tris = f'{nl}     <triangle v1="0" v2="1" v3="2"{slash}/>'
        # Object 2's later triangles use a different raw gap (indent, and no
        # space before the slash), so uniformity has to survive a chunk cut
        # that splits ``/>`` from the whitespace on either side of it.
        if oid == '2':
            tris += f'{nl}<triangle v1="2" v2="1" v3="0"/>'
            if spaced:
                tris += f'{nl}  <triangle v1="0" v2="2" v3="1"/>'
        bodies.append(
            f'  <object id="{oid}" type="model">{nl}'
            f'   <mesh>{nl}'
            f'    <vertices>{verts}{nl}    </vertices>{nl}'
            f'    <triangles>{tris}{nl}    </triangles>{nl}'
            f'   </mesh>{nl}'
            f'  </object>'
        )
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{nl}'
        f'<model unit="millimeter" xmlns="{NS}">{nl}'
        f' <resources>{nl}{nl.join(bodies)}{nl} </resources>{nl}'
        f' <build><item objectid="1"/>{nl}<item objectid="2"/></build>{nl}'
        f'</model>{nl}'
    ).encode()


@pytest.mark.parametrize('chunk', [1, 7, 64])
@pytest.mark.parametrize('crlf', [False, True])
def test_chunked_parse_matches_expat_and_elementtree_across_cuts(tmp_path, monkeypatch, chunk, crlf):
    """Chunk cuts that land inside elements, plus CRLF, stay identical to Expat and ElementTree."""
    src = _write_3mf(tmp_path / 'box.3mf', crlf=crlf)
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model')
    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', chunk)
    fast = mesh_fast._parse_member(raw)
    assert fast is not None and fast[0]['1'].plain_xml is True
    monkeypatch.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **kw: None)
    monkeypatch.setattr(mesh_fast, '_parse_canonical_stream', lambda *a, **kw: None)
    expat_res = mesh_fast._parse_member(raw)
    assert fast[1] == expat_res[1]
    assert fast[0]['1'] == expat_res[0]['1']
    et = _elementtree_meshes(raw)['1']
    assert [tuple(point) for point in fast[0]['1'].vertices.tolist()] == et[0]
    assert [tuple(map(int, face)) for face in fast[0]['1'].triangles.tolist()] == et[1]


def test_chunked_multi_mesh_crlf_and_uneven_gaps_match_expat_and_elementtree(monkeypatch):
    raw = _multi_mesh_xml(crlf=True, spaced=True)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 3)
    fast = mesh_fast._parse_member(raw)
    assert fast is not None and set(fast[0]) == {'1', '2'}
    buffered = mesh_fast._parse_canonical_buffer(raw)
    assert fast[1] == buffered[1]
    for oid in ('1', '2'):
        assert fast[0][oid] == buffered[0][oid]
        assert fast[0][oid].xml_layout == buffered[0][oid].xml_layout
    assert fast[0]['1'].xml_layout is not None
    assert fast[0]['2'].xml_layout is None
    monkeypatch.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **kw: None)
    monkeypatch.setattr(mesh_fast, '_parse_canonical_stream', lambda *a, **kw: None)
    expat_res = mesh_fast._parse_member(raw)
    assert fast[1] == expat_res[1]
    assert fast[0]['1'] == expat_res[0]['1'] and fast[0]['2'] == expat_res[0]['2']
    et = _elementtree_meshes(raw)
    for oid in ('1', '2'):
        assert [tuple(point) for point in fast[0][oid].vertices.tolist()] == et[oid][0]
        assert [tuple(map(int, face)) for face in fast[0][oid].triangles.tolist()] == et[oid][1]


class _CutStream:
    """Seekable member stream that returns ``payload`` split at exact offsets."""

    def __init__(self, payload, cuts):
        self._payload = payload
        self._cuts = cuts
        self.seek(0)

    def seekable(self):
        return True

    def seek(self, _pos, _whence=0):
        bounds = [0, *self._cuts, len(self._payload)]
        self._pieces = [self._payload[a:b] for a, b in itertools.pairwise(bounds)]
        return 0

    def read(self, _n=-1):
        return self._pieces.pop(0) if self._pieces else b''


def _mesh_close_variants():
    crlf = _multi_mesh_xml(crlf=True, spaced=True)
    return {
        'crlf': crlf,
        'cr': crlf.replace(b'\r\n', b'\r'),
        # CRs right against both sides of ``</mesh>``, plus a CR CR LF run.
        'mixed': crlf.replace(b'\r\n   </mesh>\r\n', b'\r\r\n\r</mesh>\r'),
    }


@pytest.mark.parametrize('variant', ['crlf', 'cr', 'mixed'])
def test_mesh_close_cut_keeps_buffer_layout(variant):
    """A cut anywhere in or around ``</mesh>`` keeps the buffer parser's newline layout.

    Review of #2024 asked whether a ``</mesh>`` that starts in one chunk and
    ends in the next skips newline normalization of the mesh body. Every single
    cut, and every pair of cuts within a few bytes of each ``</mesh>``, must
    give the same layout, structure and geometry as the whole-buffer parser.
    Driven through ``_parse_member`` with a seekable stream, the ZIP-member entry.
    """
    raw = _mesh_close_variants()[variant]
    assert raw.count(b'</mesh>') == 2 and b'\r' in raw

    def snapshot(parsed):
        tables, structure = parsed
        return structure, {oid: (t.xml_layout, t.vertices.tolist(), t.triangles.tolist())
                           for oid, t in tables.items()}

    buffered = mesh_fast._parse_canonical_buffer(raw)
    assert buffered is not None
    want = snapshot(buffered)
    closes = [i for i in range(len(raw)) if raw.startswith(b'</mesh>', i)]
    near = sorted({p for c in closes for p in range(c - 3, c + 10)})
    cut_sets = [[i] for i in range(1, len(raw))]
    cut_sets += [[a, b] for i, a in enumerate(near) for b in near[i + 1:]]
    for cuts in cut_sets:
        parsed = mesh_fast._parse_member(_CutStream(raw, cuts))
        assert parsed is not None, cuts
        assert all(t.plain_xml for t in parsed[0].values()), cuts
        assert snapshot(parsed) == want, cuts


def test_chunked_export_matches_elementtree_bytes(tmp_path, monkeypatch):
    src = _write_3mf(tmp_path / 'src.3mf', crlf=True)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 5)
    out_fast = tmp_path / 'fast.3mf'
    out_slow = tmp_path / 'slow.3mf'
    color_geometry.export_volume_plate(src, out_fast)
    monkeypatch.setattr(mesh_fast, 'archive_tables', lambda z, n: (z.read(n), None))
    color_geometry.export_volume_plate(src, out_slow)
    with zipfile.ZipFile(out_fast) as fast, zipfile.ZipFile(out_slow) as slow:
        assert fast.read('3D/3dmodel.model') == slow.read('3D/3dmodel.model')


def test_painted_stream_declines_chunked_path_for_expat(tmp_path, monkeypatch):
    src = _write_3mf(tmp_path / 'painted.3mf', tri_extra=' paint_color="4"')
    monkeypatch.setattr(mesh_fast, '_ARCHIVE_READ_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 6)
    with zipfile.ZipFile(src) as archive:
        _structure, tables = mesh_fast.archive_tables(archive, '3D/3dmodel.model')
    assert tables['1'].plain_xml is False
    assert len(tables['1'].triangles) == len(BOX_F)


def test_chunked_parser_raises_the_geometry_ceiling(tmp_path, monkeypatch):
    src = _write_3mf(tmp_path / 'box.3mf')
    with zipfile.ZipFile(src) as archive:
        raw = archive.read('3D/3dmodel.model')
    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 9)
    monkeypatch.setattr(mesh_fast, '_MAX_TRIANGLES', 3)
    with pytest.raises(ValueError, match='safety ceiling'):
        mesh_fast._parse_canonical_member(raw)


@pytest.mark.parametrize('ceiling', ['_MAX_TRIANGLES', '_MAX_VERTICES'])
def test_chunked_multi_mesh_ceiling_refuses_before_allocating(monkeypatch, ceiling):
    """A later mesh that pushes the member total over a ceiling is refused before any array exists.

    Object 1 alone fits; object 2 takes the cumulative count past the patched
    ceiling. The chunked parser must raise the buffer parser's ``ValueError``
    without allocating object 1's vertex or triangle arrays first.
    """
    raw = _multi_mesh_xml()  # object 1: 3 vertices, 1 triangle; object 2: 3 vertices, 2 triangles
    monkeypatch.setattr(mesh_fast, ceiling, 4 if ceiling == '_MAX_VERTICES' else 2)
    with pytest.raises(ValueError) as buffered:
        mesh_fast._parse_canonical_buffer(raw)

    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 11)
    allocated = []
    real_empty = mesh_fast.np.empty

    def spy_empty(shape, *args, **kwargs):
        allocated.append(shape)
        return real_empty(shape, *args, **kwargs)

    monkeypatch.setattr(mesh_fast.np, 'empty', spy_empty)
    with pytest.raises(ValueError) as chunked:
        mesh_fast._parse_member(raw)
    assert str(chunked.value) == str(buffered.value)
    assert allocated == []


def _expat_only(monkeypatch, raw):
    with monkeypatch.context() as patch:
        patch.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **kw: None)
        patch.setattr(mesh_fast, '_parse_canonical_stream', lambda *a, **kw: None)
        return mesh_fast._parse_member(raw)


_CARRY_LIMIT = 256


def _oversized_member(case):
    raw = _multi_mesh_xml()
    if case == 'element':
        # One vertex whose x attribute alone is longer than the carry limit.
        old = b'<vertex x="1" y="0"'
        new = b'<vertex x="' + b'0' * (2 * _CARRY_LIMIT) + b'1" y="0"'
    else:
        # A whitespace gap between two vertices longer than the carry limit.
        old = b'/>\n     <vertex x="1" y="0"'
        new = b'/>' + b' ' * (2 * _CARRY_LIMIT) + b'<vertex x="1" y="0"'
    assert raw.count(old) == 1
    return raw.replace(old, new)


@pytest.mark.parametrize('source', ['one_read', 'chunked_bytes'])
@pytest.mark.parametrize('case', ['element', 'gap'])
def test_chunked_path_declines_an_element_or_gap_over_the_carry_limit(monkeypatch, case, source):
    """One element, or the whitespace between two, longer than the carry limit goes to Expat.

    The chunked parser must not hand a run longer than ``_CANONICAL_CARRY_MAX``
    to ``_analyze_run``, even when the stream returns it in one read. The
    result must match Expat. Driven through ``_parse_member``.
    """
    raw = _oversized_member(case)
    expat_res = _expat_only(monkeypatch, raw)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CARRY_MAX', _CARRY_LIMIT)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 16)
    runs = []
    real_analyze = mesh_fast._analyze_run

    def spy_analyze(block, *args, **kwargs):
        runs.append(len(block))
        return real_analyze(block, *args, **kwargs)

    monkeypatch.setattr(mesh_fast, '_analyze_run', spy_analyze)
    data = _CutStream(raw, []) if source == 'one_read' else raw
    parsed = mesh_fast._parse_member(data)
    assert parsed is not None
    assert parsed[0]['1'].plain_xml is False
    assert max(runs, default=0) <= _CARRY_LIMIT
    assert parsed[1] == expat_res[1]
    for oid in ('1', '2'):
        assert parsed[0][oid] == expat_res[0][oid]


@pytest.mark.parametrize('source', ['one_read', 'chunked_bytes'])
def test_chunked_path_declines_structure_over_the_skeleton_limit(monkeypatch, source):
    """Bytes outside the mesh bodies are capped too: a larger structure goes to Expat unbuilt."""
    raw = _multi_mesh_xml()
    expat_res = _expat_only(monkeypatch, raw)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
    monkeypatch.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 16)
    bound = []
    real_bind = mesh_fast._bind_chunked_meshes

    def spy_bind(skeleton, meshes):
        bound.append(len(skeleton))
        return real_bind(skeleton, meshes)

    monkeypatch.setattr(mesh_fast, '_bind_chunked_meshes', spy_bind)
    fits = mesh_fast._parse_member(_CutStream(raw, []) if source == 'one_read' else raw)
    assert fits[0]['1'].plain_xml is True and len(bound) == 1
    bound.clear()
    monkeypatch.setattr(mesh_fast, '_CANONICAL_SKELETON_MAX', 64, raising=False)
    parsed = mesh_fast._parse_member(_CutStream(raw, []) if source == 'one_read' else raw)
    assert parsed[0]['1'].plain_xml is False
    assert bound == []
    assert parsed[1] == expat_res[1]
    for oid in ('1', '2'):
        assert parsed[0][oid] == expat_res[0][oid]


def test_nonseekable_stream_stays_on_expat():
    class _Once:
        def __init__(self, payload):
            self._payload = payload
            self._pos = 0

        def read(self, n=-1):
            if self._pos >= len(self._payload):
                return b''
            if n is None or n < 0:
                n = len(self._payload) - self._pos
            chunk = self._payload[self._pos:self._pos + n]
            self._pos += len(chunk)
            return chunk

    raw = _multi_mesh_xml()
    parsed = mesh_fast._parse_member(_Once(raw))
    assert parsed is not None and parsed[0]['1'].plain_xml is False
    assert len(parsed[0]['2'].triangles) == 2
