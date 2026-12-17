"""Synthetic resource regressions: never redistribute private model fixtures."""
import io
import zipfile
from unittest.mock import patch

import pytest

from print_handy.core import intake_resources as limits


def test_large_mesh_streams_successfully(tmp_path):
    from print_handy.core import mesh_fast
    import tracemalloc

    source = tmp_path / 'large.3mf'
    # catduck's still-print contract replaces the obsolete 32 MiB refusal:
    # ordinary large geometry must succeed, not merely fail cheaply.
    count = 900_000
    with zipfile.ZipFile(source, 'w', zipfile.ZIP_DEFLATED) as archive:
        with archive.open('3D/Objects/object_1.model', 'w') as member:
            member.write(b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources><object id="1"><mesh><vertices>')
            vertex_count = 4096
            for index in range(vertex_count):
                member.write(f'<vertex x="{index}" y="0" z="0"/>'.encode())
            member.write(b'</vertices><triangles>')
            # Different vertex indices make this a realistic mesh rather than
            # an artificial >100:1 repetitive ZIP-bomb fixture.
            for start in range(0, count, 1000):
                batch = ''.join(
                    f'<triangle v1="{index % vertex_count}" '
                    f'v2="{(index + 1) % vertex_count}" '
                    f'v3="{(index + 2) % vertex_count}"/>'
                    for index in range(start, start + 1000))
                member.write(batch.encode())
            member.write(b'</triangles></mesh></object></resources></model>')
    limits.check_source(source)
    mesh_fast._TABLE_CACHE.clear()
    tracemalloc.start()
    try:
        with zipfile.ZipFile(source) as archive:
            structure, tables = mesh_fast.archive_tables(archive, '3D/Objects/object_1.model')
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(tables['1'].triangles) == count
    assert tables['1'].plain_xml is True
    assert tables['1'].triangles.nbytes == count * 12
    assert len(structure) < 1024
    assert peak < 64 * limits.MIB


def test_geometry_memory_ceiling(tmp_path):
    source = tmp_path / 'ceiling.3mf'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('a.model', '<model><triangle/><triangle/></model>')
    with patch.object(limits, 'MAX_ESTIMATED_GEOMETRY_BYTES', 160):
        with pytest.raises(limits.IntakeLimitExceeded, match='geometry allocation'):
            limits.check_source(source)


def test_large_download_accepted(tmp_path):
    """A download over the former 200 MiB cap is streamed successfully. (#1824)"""
    target = tmp_path / 'large.stl'
    # 201 MiB of data; no byte cap applies.
    data = b'x' * (201 * limits.MIB)
    limits.save_download(io.BytesIO(data), target)
    assert target.stat().st_size == len(data)
    # Partial file is still removed on error (existing contract).
    target.unlink()
    class Boom(Exception):
        pass
    def boom_read(n):
        raise Boom()
    with pytest.raises(Boom):
        limits.save_download(type('R', (), {'read': staticmethod(boom_read)})(), target)
    assert not target.exists()


def test_triangle_budget_before_dom_parse(tmp_path):
    source = tmp_path / 'mesh.3mf'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('3D/3dmodel.model', '<model><triangle/><triangle/></model>')
    with patch.object(limits, 'MAX_TRIANGLES', 1):
        with pytest.raises(limits.IntakeLimitExceeded, match='triangle'):
            limits.check_source(source)


def test_small_model_allowed(tmp_path):
    source = tmp_path / 'small.3mf'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('3D/3dmodel.model', '<model><triangle/></model>')
    limits.check_source(source)


@pytest.mark.parametrize(('setting', 'value', 'members', 'message'), [
    ('MAX_MEMBERS', 1, [('a', b''), ('b', b'')], 'members'),
    ('MAX_VERTICES', 1, [('a.model', b'<m><vertex/><vertex/></m>')], 'vertex'),
    ('MAX_XML_ELEMENTS', 1, [('a.model', b'<m><x/></m>')], 'element'),
])
def test_archive_budgets(tmp_path, setting, value, members, message):
    source = tmp_path / 'budget.3mf'
    with zipfile.ZipFile(source, 'w') as archive:
        for name, data in members:
            archive.writestr(name, data)
    with patch.object(limits, setting, value):
        with pytest.raises(limits.IntakeLimitExceeded, match=message):
            limits.check_source(source)


def test_3mf_zip_bomb_ratio_guard(tmp_path):
    source = tmp_path / 'bomb.3mf'
    with zipfile.ZipFile(source, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('payload.bin', b'\x00' * (2 * limits.MIB))
    with pytest.raises(limits.IntakeLimitExceeded, match='100:1 compression ratio') as caught:
        limits.check_source(source)
    assert 'bomb.3mf' in str(caught.value)


def test_3mf_zip_bomb_split_across_small_members(tmp_path):
    """Aggregate ratio must catch many sub-1 MiB compressed members (#1852)."""
    source = tmp_path / 'split-bomb.3mf'
    with zipfile.ZipFile(source, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('3D/3dmodel.model', '<model/>')
        for index in range(32):
            archive.writestr(f'payload/{index:02}.bin', b'\x00' * (64 * 1024))
    with zipfile.ZipFile(source) as archive:
        members = archive.infolist()
        assert all(info.file_size <= limits.ZIP_RATIO_FLOOR_BYTES for info in members)
        assert sum(info.file_size for info in members) > limits.ZIP_RATIO_FLOOR_BYTES
        assert sum(info.file_size for info in members) > (
            limits.MAX_ZIP_RATIO * sum(info.compress_size for info in members))
    with pytest.raises(limits.IntakeLimitExceeded, match='aggregate 100:1 compression ratio') as caught:
        limits.check_source(source)
    assert 'split-bomb.3mf' in str(caught.value)


@pytest.mark.slow
def test_five_million_triangles_exceeding_old_expanded_and_xml_caps(tmp_path):
    """A real 3MF >512 MiB expanded and >400 MiB XML passes geometry intake (#1846).

    Generate directly into the compressed member: no 500+ MiB Python buffer
    or checked-in fixture. The values cycle through valid vertex indices, so
    this is not an artificially high-ratio ZIP-bomb payload. Padding is inside
    the start tag, not DOM-retained character data.
    """
    source = tmp_path / 'five-million.3mf'
    triangles, vertices = 5_000_000, 100_000
    with zipfile.ZipFile(source, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        with archive.open('3D/3dmodel.model', 'w', force_zip64=True) as member:
            member.write(b'<model><resources><object id="1"><mesh><vertices>')
            for i in range(vertices):
                member.write(f'<vertex x="{i}" y="0" z="0"/>'.encode())
            member.write(b'</vertices><triangles>')
            for start in range(0, triangles, 1000):
                batch = ''.join(
                    f'<triangle v1="{i % vertices}" '
                    f'v2="{(i + 1) % vertices}" v3="{(i + 2) % vertices}"'
                    + ' ' * 70 + '/>\n'
                    for i in range(start, start + 1000))
                member.write(batch.encode())
            member.write(b'</triangles></mesh></object></resources></model>')
    with zipfile.ZipFile(source) as archive:
        info = archive.getinfo('3D/3dmodel.model')
        assert info.file_size > 512 * limits.MIB
        assert info.file_size <= limits.MAX_ESTIMATED_GEOMETRY_BYTES
        assert info.file_size <= limits.MAX_ZIP_RATIO * info.compress_size
    limits.check_source(source)


def _model_3mf(tmp_path, name, body, *, compression=zipfile.ZIP_DEFLATED):
    source = tmp_path / name
    with zipfile.ZipFile(source, 'w', compression) as archive:
        archive.writestr('3D/3dmodel.model', b'<model><resources>' + body + b'</resources></model>')
    return source


def test_whitespace_only_text_refused_for_fallback_bound(tmp_path):
    """Whitespace is retained by the DOM fallback and must share its payload cap."""
    source = _model_3mf(tmp_path, 'whitespace.3mf', b'<note>' + b' ' * 8192 + b'</note>')
    with patch.object(limits, 'MAX_XML_PAYLOAD_BYTES', 4096):
        with pytest.raises(limits.IntakeLimitExceeded, match=r'whitespace\.3mf: .*non-geometry'):
            limits.check_source(source)


def test_large_text_payload_refused_for_fallback_bound(tmp_path):
    """Non-geometry text is bounded because the DOM fallback would hold it (#1846)."""
    source = _model_3mf(tmp_path, 'text.3mf', b'<note>' + b'abcdefgh' * 2048 + b'</note>')
    with patch.object(limits, 'MAX_XML_PAYLOAD_BYTES', 4096):
        with pytest.raises(limits.IntakeLimitExceeded, match=r'text\.3mf: .*non-geometry'):
            limits.check_source(source)


def test_large_attribute_refused_for_fallback_bound(tmp_path):
    body = b'<object id="1" name="' + b'abcdefgh' * 512 + b'"/>'
    with patch.object(limits, 'MAX_XML_ATTRIBUTE_BYTES', 1024):
        with pytest.raises(limits.IntakeLimitExceeded, match='attribute value'):
            limits.check_source(_model_3mf(tmp_path, 'attr.3mf', body))


def test_geometry_attributes_count_toward_fallback_payload_bound(tmp_path):
    body = (b'<object id="1"><mesh><vertices>'
            + b'<vertex x="0" y="0" z="0"/>' * 30
            + b'</vertices><triangles/></mesh></object>')
    with patch.object(limits, 'MAX_XML_GEOMETRY_ATTRIBUTE_BYTES', 100):
        with pytest.raises(limits.IntakeLimitExceeded, match=r'geometry attribute limit'):
            limits.check_source(_model_3mf(tmp_path, 'geometry-attrs.3mf', body))


def test_geometry_attributes_have_separate_aggregate_budget(tmp_path):
    body = b'<vertex x="1234567890" y="0" z="0"/>' * 30
    source = _model_3mf(tmp_path, 'coordinates.3mf', body)
    with patch.object(limits, 'MAX_XML_PAYLOAD_BYTES', 100):
        limits.check_source(source)
    with patch.object(limits, 'MAX_XML_GEOMETRY_ATTRIBUTE_BYTES', 100):
        with pytest.raises(limits.IntakeLimitExceeded, match='geometry attribute limit'):
            limits.check_source(source)


def test_element_names_count_toward_payload(tmp_path):
    source = _model_3mf(tmp_path, 'name.3mf', b'<' + b'a' * 200 + b'/>')
    with patch.object(limits, 'MAX_XML_PAYLOAD_BYTES', 100):
        with pytest.raises(limits.IntakeLimitExceeded, match='non-geometry limit'):
            limits.check_source(source)


def test_unfinished_xml_token_bounded_before_callback(tmp_path):
    source = _model_3mf(tmp_path, 'token.3mf', b'<' + b'a' * (limits.CHUNK * 4) + b'/>')
    with patch.object(limits, 'MAX_XML_TOKEN_BYTES', limits.CHUNK):
        with pytest.raises(limits.IntakeLimitExceeded, match='XML token exceeds'):
            limits.check_source(source)


def test_long_tag_deep_in_the_member_is_not_a_token_overflow(tmp_path, monkeypatch):
    """A >=64 KiB tag after ~5 MiB of XML must not trip the 4 MiB token limit under Expat 2.6+ (#2162)."""
    import xml.parsers.expat
    if not hasattr(xml.parsers.expat.ParserCreate(), 'SetReparseDeferralEnabled'):
        pytest.skip('Expat build lacks SetReparseDeferralEnabled')
    unit = b'<metadata name="k">v</metadata>'
    prefix = unit * ((5 * limits.MIB) // len(unit))
    long_tag = b'<metadata name="' + b'n' * (70 * 1024) + b'">x</metadata>'
    suffix = unit * ((6 * limits.MIB) // len(unit))
    source = _model_3mf(tmp_path, 'deep-tag.3mf', prefix + long_tag + suffix, compression=zipfile.ZIP_STORED)

    monkeypatch.setenv('PRINT_HANDY_BOUNDS_IMPL', 'python')
    limits.check_source(source)

    monkeypatch.delenv('PRINT_HANDY_BOUNDS_IMPL', raising=False)
    limits.check_source(source)


def test_token_over_the_limit_after_much_xml_is_still_refused(tmp_path, monkeypatch):
    unit = b'<metadata name="k">v</metadata>'
    prefix = unit * ((5 * limits.MIB) // len(unit))
    over = b'<' + b'a' * (limits.MAX_XML_TOKEN_BYTES + limits.CHUNK * 2) + b'/>'
    source = _model_3mf(tmp_path, 'deep-over-token.3mf', prefix + over, compression=zipfile.ZIP_STORED)

    monkeypatch.setenv('PRINT_HANDY_BOUNDS_IMPL', 'python')
    with pytest.raises(limits.IntakeLimitExceeded, match='XML token exceeds'):
        limits.check_source(source)


def test_normal_metadata_and_indentation_allowed(tmp_path):
    body = (b'<metadata name="Title">Benchy</metadata>\n    <object id="1"><mesh><vertices>'
            b'<vertex x="0" y="0" z="0"/></vertices><triangles/></mesh></object>')
    limits.check_source(_model_3mf(tmp_path, 'ok.3mf', body))


def test_dtd_refused(tmp_path):
    source = tmp_path / 'dtd.3mf'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('a.model', '<!DOCTYPE m [<!ENTITY a "x">]><m>&a;</m>')
    with pytest.raises(limits.IntakeLimitExceeded, match='document type'):
        limits.check_source(source)


def test_download_streams_exact_bytes(tmp_path):
    target = tmp_path / 'exact.stl'
    limits.save_download(io.BytesIO(b'12345678'), target)
    assert target.read_bytes() == b'12345678'


def test_stl_triangle_budget(tmp_path):
    import struct
    source = tmp_path / 'binary.stl'
    source.write_bytes(b' ' * 80 + struct.pack('<I', 2) + b' ' * 100)
    with patch.object(limits, 'MAX_TRIANGLES', 1):
        with pytest.raises(limits.IntakeLimitExceeded, match='triangle'):
            limits.check_source(source)


def test_large_stl_accepted(tmp_path):
    """An STL larger than the former 32 MiB per-file cap is accepted when
    its triangle count is under the geometry budget. (#1824)
    """
    import struct
    # ~40 MiB binary STL: 84 + 50 * triangles
    triangles = 800_000
    size = 84 + 50 * triangles
    assert size > 32 * limits.MIB
    source = tmp_path / 'large.stl'
    # Header + triangle count; the rest can be zeros (valid enough for the size match).
    source.write_bytes(b' ' * 80 + struct.pack('<I', triangles) + b'\0' * (size - 84))
    # Should not refuse on byte size; triangle check passes.
    limits.check_source(source)


def _ascii_stl(facets):
    facet = (b'facet normal 0 0 1\n outer loop\n  vertex 0 0 0\n  vertex 1 0 0\n'
             b'  vertex 0 1 0\n endloop\nendfacet\n')
    return b'solid part\n' + facet * facets + b'endsolid part\n'


def test_ascii_stl_triangle_budget(tmp_path):
    """ASCII STL has no header count; its facets are counted instead (#1833)."""
    from print_handy.core import geometry_layout
    source = tmp_path / 'ascii.stl'
    source.write_bytes(_ascii_stl(3))
    with patch.object(limits, 'MAX_TRIANGLES', 2):
        with pytest.raises(limits.IntakeLimitExceeded, match='triangle'):
            limits.check_source(source)
        # The production loader runs the same guard before reading the mesh.
        with pytest.raises(limits.IntakeLimitExceeded, match='triangle'):
            geometry_layout.load_parts(source)
    with patch.object(limits, 'MAX_TRIANGLES', 3):
        limits.check_source(source)


def test_ascii_stl_facets_counted_across_read_chunks(tmp_path):
    source = tmp_path / 'ascii-large.stl'
    data = _ascii_stl(limits.CHUNK)  # several read chunks, tokens straddle boundaries
    source.write_bytes(data)
    with patch.object(limits, 'MAX_TRIANGLES', limits.CHUNK - 1):
        with pytest.raises(limits.IntakeLimitExceeded, match='triangle'):
            limits.check_source(source)
    with patch.object(limits, 'MAX_TRIANGLES', limits.CHUNK):
        limits.check_source(source)


def test_malformed_stl_is_sized_as_binary(tmp_path):
    """A file that is neither a size-matched binary STL nor ASCII cannot skip the guard."""
    source = tmp_path / 'garbage.stl'
    source.write_bytes(b'\0' * 80 + b'\x01\0\0\0' + b'\x07' * (50 * 5 + 3))
    with patch.object(limits, 'MAX_TRIANGLES', 4):
        with pytest.raises(limits.IntakeLimitExceeded, match='triangle'):
            limits.check_source(source)
    with patch.object(limits, 'MAX_TRIANGLES', 5):
        limits.check_source(source)


def test_download_stops_before_filling_the_disk(tmp_path):
    """A download that would leave the volume under MIN_FREE_BYTES is refused."""
    target = tmp_path / 'full.stl'
    usage = type('U', (), {'free': limits.MIN_FREE_BYTES})()
    with patch('print_handy.core.intake_resources.shutil.disk_usage', return_value=usage):
        with pytest.raises(limits.IntakeLimitExceeded, match='free disk') as refused:
            limits.save_download(io.BytesIO(b'x' * 4096), target)
    assert not target.exists()
    # The operator's disk is short, not the model: no mesh-editing advice. (#1833)
    assert 'Simplify' not in str(refused.value)
    assert 'low on disk space' in str(refused.value)


def test_non_archive_3mf_fails_cleanly(tmp_path):
    """A .3mf that is not a zip is rejected by the zip parser, not by a byte-size cap. (#1824)"""
    from print_handy.core import source_colors, geometry_layout
    from print_handy.jobs import audit as jobs_audit
    source = tmp_path / 'notazip.3mf'
    source.write_bytes(b'not even a zip')
    for entry in (jobs_audit.audit, source_colors.inventory, geometry_layout.load_parts):
        with pytest.raises(zipfile.BadZipFile):
            entry(source)
