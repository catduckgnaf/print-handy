"""Entities outside the meshes keep the fast mesh paths (#2147).

Bambu Studio writes an HTML Description as escaped text (``&amp;lt;p&amp;gt;``).
Every fast path used to decline the whole member on any ``&``, so one metadata
line sent a 800k-triangle model through ElementTree. Entities outside a mesh
are now decoded into the structure exactly as ElementTree decodes them; an
``&`` inside a mesh, a decoded CR in text, and an entity in a prefixed
namespace declaration still decline.
"""
import io
import xml.etree.ElementTree as ET
import zipfile

from print_handy.core import mesh_fast, orca_adapter

NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
META = '<metadata name="Description">&amp;lt;p&amp;gt;ghost &lt;b&gt;bold&lt;/b&gt;&amp;lt;/p&amp;gt;</metadata>'
VERTS = ('<vertex x="0" y="0" z="0"/>\n     <vertex x="2.5" y="0" z="0"/>\n'
         '     <vertex x="0" y="3" z="1"/>\n     <vertex x="1" y="1" z="4"/>')
TRIS = ('<triangle v1="0" v2="1" v3="2"/>\n     <triangle v1="0" v2="1" v3="3"/>\n'
        '     <triangle v1="1" v2="2" v3="3"/>')


def _document(meta=META, verts=VERTS, root_attrs='', crlf=False, pad=''):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<model unit="millimeter" xmlns="{NS}"{root_attrs}>\n'
        f' {meta}\n'
        f' <metadata name="Pad">{pad}</metadata>\n'
        ' <resources>\n'
        '  <object id="1" type="model">\n'
        '   <mesh>\n'
        f'    <vertices>\n     {verts}\n    </vertices>\n'
        f'    <triangles>\n     {TRIS}\n    </triangles>\n'
        '   </mesh>\n'
        '  </object>\n'
        ' </resources>\n'
        ' <build><item objectid="1"/></build>\n'
        '</model>\n'
    )
    if crlf:
        xml = xml.replace('\n', '\r\n')
    return xml.encode()


def _elementtree_reference(raw):
    """Meshes and Description as ElementTree reads the member itself."""
    root = ET.fromstring(raw)
    found = {}
    for obj in root.findall(f'{{{NS}}}resources/{{{NS}}}object'):
        verts = [(float(v.get('x')), float(v.get('y')), float(v.get('z')))
                 for v in obj.findall(f'.//{{{NS}}}vertex')]
        tris = [(int(t.get('v1')), int(t.get('v2')), int(t.get('v3')))
                for t in obj.findall(f'.//{{{NS}}}triangle')]
        found[obj.get('id')] = (verts, tris)
    return found, _description(root)


def _description(root):
    for meta in root.findall(f'{{{NS}}}metadata'):
        if meta.get('name') == 'Description':
            return meta.text
    return None


def _expat_only(monkeypatch):
    monkeypatch.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **kw: None)
    monkeypatch.setattr(mesh_fast, '_parse_canonical_stream', lambda *a, **kw: None)


def _every_path(raw, monkeypatch):
    """``{path name: parse result}`` for every fast reader of one member."""
    results = {
        'canonical_buffer': mesh_fast._parse_canonical_buffer(raw),
        'canonical_member': mesh_fast._parse_canonical_member(raw),
    }
    with monkeypatch.context() as m:
        m.setattr(mesh_fast, '_CANONICAL_BUFFER_MAX_BYTES', 0)
        m.setattr(mesh_fast, '_CANONICAL_CHUNK_BYTES', 7)
        results['canonical_chunked'] = mesh_fast._parse_canonical_member(raw)
        results['canonical_stream'] = mesh_fast._parse_canonical_stream(io.BytesIO(raw))
    with monkeypatch.context() as m:
        _expat_only(m)
        results['expat_bytes'] = mesh_fast._parse_member(raw)
        results['expat_stream'] = mesh_fast._parse_member(io.BytesIO(raw))
    return results


def _assert_every_path_matches_elementtree(raw, monkeypatch):
    meshes, description = _elementtree_reference(raw)
    results = _every_path(raw, monkeypatch)
    declined = sorted(name for name, parsed in results.items() if parsed is None)
    assert declined == [], f'fast paths declined: {declined}'
    structures = {parsed[1] for parsed in results.values()}
    assert len(structures) == 1, 'fast paths disagree on the structure XML'
    for name, (tables, structure) in results.items():
        assert set(tables) == set(meshes), name
        for oid, table in tables.items():
            assert table == meshes[oid], (name, oid)
        assert _description(ET.fromstring(structure)) == description, name


def _assert_every_path_declines(raw, monkeypatch, paths=None):
    results = _every_path(raw, monkeypatch)
    taken = sorted(name for name, parsed in results.items()
                   if parsed is not None and (paths is None or name in paths))
    assert taken == [], f'fast paths accepted: {taken}'


def test_metadata_entities_keep_every_fast_path_and_match_elementtree(monkeypatch):
    raw = _document()
    assert b'&amp;lt;p&amp;gt;' in raw and b'&lt;b&gt;' in raw
    _assert_every_path_matches_elementtree(raw, monkeypatch)
    meshes, description = _elementtree_reference(raw)
    assert description == '&lt;p&gt;ghost <b>bold</b>&lt;/p&gt;'
    assert mesh_fast.mesh_tables(raw)['1'] == meshes['1']


def test_metadata_entities_crlf_keep_every_fast_path_and_match_elementtree(monkeypatch):
    raw = _document(crlf=True)
    assert raw.count(b'\r\n') > 10
    _assert_every_path_matches_elementtree(raw, monkeypatch)


def test_metadata_entities_archive_triangles_match_the_elementtree_reader(tmp_path, monkeypatch):
    path = tmp_path / 'described.3mf'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('3D/3dmodel.model', _document(crlf=True))
    mesh_fast._TABLE_CACHE.clear()
    with zipfile.ZipFile(path) as archive:
        _structure, tables = mesh_fast.archive_tables(archive, '3D/3dmodel.model')
    assert tables is not None and tables['1'].plain_xml
    fast = orca_adapter._parse_3mf_triangles(path)
    with monkeypatch.context() as m:
        m.setattr(mesh_fast, 'archive_tables', lambda z, n: (z.read(n), None))
        reference = orca_adapter._parse_3mf_triangles(path)
    mesh_fast._TABLE_CACHE.clear()
    assert fast == reference and len(fast[0]) == 3


def test_entity_inside_a_mesh_still_declines_every_path(monkeypatch):
    in_attribute = _document(verts=VERTS.replace('x="2.5"', 'x="&#50;.5"'))
    between_vertices = _document(verts=VERTS.replace('/>\n     <vertex x="2.5"', '/>&#32;<vertex x="2.5"'))
    for raw in (in_attribute, between_vertices, _document(verts=VERTS.replace('x="2.5"', 'x="&#50;.5"'), crlf=True)):
        _assert_every_path_declines(raw, monkeypatch)


def test_character_reference_cr_in_metadata_declines_every_path(monkeypatch):
    # ET.tostring writes a decoded CR raw, so a re-parse of the structure
    # would read LF where ElementTree on the member keeps CR.
    raw = _document(meta='<metadata name="Description">line&#13;two</metadata>')
    assert _elementtree_reference(raw)[1] == 'line\rtwo'
    _assert_every_path_declines(raw, monkeypatch)


def test_entity_in_prefixed_namespace_value_declines_byte_level_paths(monkeypatch):
    # The core URI spelled with a character reference is only core once decoded.
    core = _document(root_attrs=f' xmlns:c="&#104;{NS[1:]}"')
    _assert_every_path_declines(core, monkeypatch)
    # Any other entity in a prefixed URI: the byte-level readers cannot compare
    # it and decline; Expat decodes it and still matches ElementTree.
    other = _document(root_attrs=' xmlns:q="urn:a&amp;b"')
    _assert_every_path_declines(
        other, monkeypatch,
        paths={'canonical_buffer', 'canonical_member', 'canonical_chunked', 'canonical_stream'})
    with monkeypatch.context() as m:
        _expat_only(m)
        tables, _structure = mesh_fast._parse_member(other)
    assert tables['1'] == _elementtree_reference(other)[0]['1']


def _mesh_tag_split_at_chunk(verts):
    """Member whose ``<mesh>`` is cut ``<mes|h>`` by the 64 KiB Expat stream chunk."""
    chunk = 64 * 1024
    probe = _document(verts=verts)
    pad = chunk - 4 - probe.index(b'<mesh>')
    raw = _document(verts=verts, pad='a' * pad)
    assert raw[chunk - 4:chunk + 2] == b'<mesh>'
    return raw


def test_entity_in_mesh_after_a_stream_chunk_cut_still_declines(monkeypatch):
    clean = _mesh_tag_split_at_chunk(VERTS)
    hostile = _mesh_tag_split_at_chunk(VERTS.replace('x="2.5"', 'x="&#50;.5"'))
    assert hostile.index(b'&#50;') > 64 * 1024
    with monkeypatch.context() as m:
        _expat_only(m)
        accepted = mesh_fast._parse_member(io.BytesIO(clean))
        refused = mesh_fast._parse_member(io.BytesIO(hostile))
    assert accepted is not None and accepted[0]['1'] == _elementtree_reference(clean)[0]['1']
    assert refused is None
    _assert_every_path_declines(hostile, monkeypatch)
