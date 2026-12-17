"""Painted 3MF mesh members in the plain byte reader (#2168).

A painted triangle carries ``paint_color``, which the plain byte reader used
to decline, so a painted member went to the per-tag Expat reader. The plain
reader now takes one ``paint_color`` after ``v3``. The contract held here:
for a painted member the plain reader either declines (Expat decides, as
before) or returns exactly what Expat returns: the same structure bytes and
tables, with no plain-XML mark and no layout. A member without paint reads
exactly as before.

Everything here runs with ``PRINT_HANDY_BOUNDS_IMPL=python``, so it needs no
extension. The native reader is held to the same reference in
tests/pipeline/test_native_mesh_member.py, which reuses the cases and the fuzz
below.
"""
import contextlib
import io
import os
import random

import pytest

from print_handy.core import mesh_fast, mesh_member_native

NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
VERTS = ('<vertices><vertex x="0" y="0" z="0"/><vertex x="2" y="0" z="0"/>'
         '<vertex x="0" y="3" z="1"/></vertices>')
PAINTED_TRIS = ('<triangles><triangle v1="0" v2="1" v3="2" paint_color="4"/>'
                '<triangle v1="2" v2="1" v3="0"/><triangle v1="1" v2="2" v3="0" paint_color="0C"/></triangles>')
MESH = f'<mesh>{VERTS}{PAINTED_TRIS}</mesh>'


def model(mesh=MESH, resources=None, prolog='', root_attrs=''):
    resources = resources if resources is not None else f'<resources><object id="1">{mesh}</object></resources>'
    return (f'{prolog}<model xmlns="{NS}"{root_attrs}>{resources}'
            '<build><item objectid="1"/></build></model>').encode()


@contextlib.contextmanager
def impl(value):
    old = os.environ.get('PRINT_HANDY_BOUNDS_IMPL')
    os.environ['PRINT_HANDY_BOUNDS_IMPL'] = value
    mesh_member_native._reset_cache()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop('PRINT_HANDY_BOUNDS_IMPL', None)
        else:
            os.environ['PRINT_HANDY_BOUNDS_IMPL'] = old
        mesh_member_native._reset_cache()


def snapshot(parsed):
    """Everything a caller can see of one ``_parse_member`` result."""
    if parsed is None:
        return None
    tables, structure = parsed
    return structure, [
        (oid, table.vertices.dtype.str, table.vertices.shape, table.vertices.tobytes(),
         table.triangles.dtype.str, table.triangles.shape, table.triangles.tobytes(),
         table.plain_xml, table.xml_layout, table.vertices.flags.writeable, table.triangles.flags.writeable)
        for oid, table in tables.items()
    ]


def outcome(data, stream=False):
    """('ok', snapshot) or (exception type name, message) for one read of a member."""
    try:
        return 'ok', snapshot(mesh_fast._parse_member(io.BytesIO(data) if stream else data))
    except Exception as exc:  # noqa: BLE001 - the exception type and text are the behavior compared
        return type(exc).__name__, str(exc)


def expat_outcome(data, monkeypatch, stream=False):
    """The Expat reader's own outcome: the reference for a painted member."""
    with monkeypatch.context() as m:
        m.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **k: None)
        m.setattr(mesh_fast, '_parse_canonical_stream', lambda *a, **k: None)
        with impl('python'):
            return outcome(data, stream)


def plain_reader_took(data, stream=False):
    """True when the plain reader itself returned the member's tables."""
    with impl('python'):
        if stream:
            return mesh_fast._parse_canonical_stream(io.BytesIO(data)) is not None
        return mesh_fast._parse_canonical_member(data) is not None


def is_painted_result(result):
    return result[0] == 'ok' and result[1] is not None and not any(row[7] for row in result[1][1])


# Painted members the plain reader must take itself. Each also pins the
# reference: the result is the Expat reader's.
TAKEN = {
    'baseline': model(),
    'every_triangle_painted': model(MESH.replace('v3="0"/>', 'v3="0" paint_color="8"/>')),
    'lowercase_and_long_codes': model(MESH.replace('"0C"', '"0c1C8f"')),
    'empty_code': model(MESH.replace('"4"', '""')),
    'space_before_close': model(MESH.replace('paint_color="4"/>', 'paint_color="4" />')),
    'newline_before_close': model(MESH.replace('paint_color="4"/>', 'paint_color="4"\n/>')),
    'crlf_between_elements': model(MESH.replace('/><', '/>\r\n<')),
    'mixed_newlines': model(MESH.replace('/><triangle', '/>\r\n    <triangle', 1).replace('/><vertex', '/>\n  <vertex')),
    'xml_declaration': model(prolog='<?xml version="1.0" encoding="UTF-8"?>\n'),
    'entity_outside_the_meshes': model(resources=(
        '<metadata name="Title">A &amp; B &lt;c&gt;</metadata>'
        f'<resources><object id="1">{MESH}</object></resources>')),
    'two_objects_one_painted': model(resources=(
        f'<resources><object id="1">{MESH}</object>'
        f'<object id="2"><mesh>{VERTS}<triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
        '</resources>')),
    'exponents_and_signs': model(MESH.replace('x="2"', 'x="-2.5e-3"').replace('y="3"', 'y="+3.0E2"')),
}

# Painted members the plain reader must leave to Expat: outside the one form
# it reads, or refused by Expat's rules about the structure.
LEFT_TO_EXPAT = {
    'paint_before_v3': model(MESH.replace('v3="2" paint_color="4"', 'paint_color="4" v3="2"')),
    'paint_twice': model(MESH.replace('paint_color="4"', 'paint_color="4" paint_color="8"')),
    'paint_single_quoted': model(MESH.replace('paint_color="4"', "paint_color='4'")),
    'paint_not_hex': model(MESH.replace('paint_color="4"', 'paint_color="4 "')),
    'paint_with_entity': model(MESH.replace('paint_color="4"', 'paint_color="&#52;"')),
    'paint_then_another_attribute': model(MESH.replace('paint_color="4"', 'paint_color="4" note="x"')),
    'paint_on_a_vertex': model(MESH.replace('z="1"/>', 'z="1" paint_color="4"/>')),
    'other_extra_attribute': model(MESH.replace('paint_color="4"', 'p1="4"')),
    'prefixed_paint': model(MESH.replace('paint_color="4"', 'slic3rpe:mmu_segmentation="4"'),
                            root_attrs=' xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06"'),
    'paint_text_in_a_comment': model(MESH.replace('<triangles>', '<triangles><!-- paint_color="4" -->')),
    'declared_latin1': model(prolog='<?xml version="1.0" encoding="ISO-8859-1"?>'),
    'vertex_outside_a_mesh': model(resources=(
        f'<resources><object id="1">{MESH}</object><vertex x="1" y="2" z="3"/></resources>')),
    'triangle_outside_a_mesh': model(resources=(
        f'<resources><object id="1">{MESH}</object></resources><triangle v1="0" v2="0" v3="0"/>')),
    'index_out_of_range': model(MESH.replace('v1="0" v2="1" v3="2" paint_color', 'v1="0" v2="1" v3="3" paint_color')),
    'missing_index': model(MESH.replace('v2="1" v3="2" paint_color', 'v3="2" paint_color')),
    'not_a_number': model(MESH.replace('x="2"', 'x="1e"')),
}

ALL = {**TAKEN, **LEFT_TO_EXPAT}


@pytest.mark.parametrize('name', sorted(TAKEN))
@pytest.mark.parametrize('stream', [False, True], ids=['bytes', 'stream'])
def test_the_plain_reader_takes_a_painted_member_and_returns_what_expat_returns(monkeypatch, name, stream):
    data = TAKEN[name]
    reference = expat_outcome(data, monkeypatch, stream)
    assert reference[0] == 'ok' and is_painted_result(reference)
    assert plain_reader_took(data, stream)
    with impl('python'):
        assert outcome(data, stream) == reference


@pytest.mark.parametrize('name', sorted(LEFT_TO_EXPAT))
@pytest.mark.parametrize('stream', [False, True], ids=['bytes', 'stream'])
def test_a_painted_member_outside_the_plain_form_is_left_to_expat(monkeypatch, name, stream):
    data = LEFT_TO_EXPAT[name]
    assert not plain_reader_took(data, stream)
    with impl('python'):
        assert outcome(data, stream) == expat_outcome(data, monkeypatch, stream)


def test_a_painted_table_carries_no_plain_mark_and_no_layout():
    with impl('python'):
        tables, _structure = mesh_fast._parse_member(TAKEN['two_objects_one_painted'])
    # One painted mesh makes the whole member Expat-shaped, as before.
    assert [(t.plain_xml, t.xml_layout) for t in tables.values()] == [(False, None), (False, None)]
    assert tables['1'].triangles.tolist() == [[0, 1, 2], [2, 1, 0], [1, 2, 0]]
    assert tables['1'].vertices.tolist() == [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [0.0, 3.0, 1.0]]


def test_a_member_without_paint_still_reads_as_plain_xml():
    plain = model(MESH.replace(' paint_color="4"', '').replace(' paint_color="0C"', ''))
    with impl('python'):
        for data in (plain, io.BytesIO(plain)):
            tables, _structure = mesh_fast._parse_member(data)
            assert tables['1'].plain_xml and tables['1'].xml_layout is not None


@pytest.mark.parametrize('ceiling', ['_MAX_VERTICES', '_MAX_TRIANGLES', '_MAX_ELEMENTS', '_MAX_SOURCE_BUFFER_BYTES'])
@pytest.mark.parametrize('stream', [False, True], ids=['bytes', 'stream'])
def test_a_ceiling_crossed_by_a_painted_member_raises_as_from_expat(monkeypatch, ceiling, stream):
    data = TAKEN['two_objects_one_painted']
    value = {'_MAX_VERTICES': 5, '_MAX_TRIANGLES': 3, '_MAX_ELEMENTS': 12, '_MAX_SOURCE_BUFFER_BYTES': 32 * 9}[ceiling]
    monkeypatch.setattr(mesh_fast, ceiling, value)
    reference = expat_outcome(data, monkeypatch, stream)
    assert reference[0] == 'ValueError' and 'ceiling' in reference[1]
    with impl('python'):
        assert outcome(data, stream) == reference


def big_member(painted, triangles=60_000):
    """A member over the buffered reader's size bound, with mixed line ends."""
    side = 200
    verts = ''.join(f'<vertex x="{i % side}" y="{i // side}.5" z="{(i * 7) % 13 - 6}e-1"/>' + ('\r\n' if i % 7 else '\n')
                    for i in range(side * side))
    codes = ('4', '8', '0C', '1C')
    tris = []
    for i in range(triangles):
        a, b, c = (i * 31) % (side * side), (i * 17 + 5) % (side * side), (i * 13 + 9) % (side * side)
        paint = f' paint_color="{codes[i % 4]}"' if painted and i % 5 < 3 else ''
        tris.append(f'<triangle v1="{a}" v2="{b}" v3="{c}"{paint}/>' + ('\r\n' if i % 7 else '\n'))
    return model(f'<mesh>\r\n<vertices>\r\n{verts}</vertices>\r\n<triangles>\r\n{"".join(tris)}</triangles>\r\n</mesh>')


@pytest.mark.parametrize('stream', [False, True], ids=['bytes', 'stream'])
def test_a_large_painted_member_matches_expat_through_the_chunked_reader(monkeypatch, stream):
    data = big_member(painted=True)
    assert len(data) > mesh_fast._CANONICAL_BUFFER_MAX_BYTES
    reference = expat_outcome(data, monkeypatch, stream)
    assert is_painted_result(reference)
    assert plain_reader_took(data, stream)
    with impl('python'):
        assert outcome(data, stream) == reference


# ------------------------------------------------------------ seeded fuzz

_NUMBERS = ['0', '1', '-1', '2.5', '-0', '0.1', '1e3', '-2.5E-2', '+3', '.5', '5.', '1e+2', '123456789.123456789',
            '0.30000000000000004', '1e-320', '1e400', '4.9e-324', '00012.50']
_ODD_NUMBERS = ['', '1e', ' 1', '1 ', '1_0', 'nan', 'inf', '-inf', '0x10', '1,5', '1e5e', '--1', '+', '.', '１']
_SEPARATORS = ['', '', '\n', '\r\n', ' ', '\n  ', '\r\n\t', '\r']
_CODES = ['4', '8', '0C', '1C', '', 'ff', '0123456789ABCDEF']


def _fuzz_vertex(rng):
    values = [rng.choice(_NUMBERS) for _ in range(3)]
    if rng.random() < 0.03:
        values[rng.randrange(3)] = rng.choice(_ODD_NUMBERS)
    quote = "'" if rng.random() < 0.03 else '"'
    attrs = [f'{name}={quote}{value}{quote}' for name, value in zip('xyz', values, strict=True)]
    if rng.random() < 0.03:
        rng.shuffle(attrs)
    if rng.random() < 0.02:
        attrs.append(rng.choice(['note="a"', 'x="1"', 'p:x="1"', 'paint_color="4"']))
    if rng.random() < 0.02:
        attrs.pop(rng.randrange(len(attrs)))
    close = rng.choice(['/>', '/>', '/>', ' />', '></vertex>'] if rng.random() < 0.05 else ['/>'])
    return '<vertex ' + ' '.join(attrs) + close


def _fuzz_triangle(rng, vertex_count, painted):
    values = [str(rng.randrange(vertex_count)) for _ in range(3)]
    if rng.random() < 0.03:
        values[rng.randrange(3)] = rng.choice(
            [str(vertex_count), '-1', '+1', ' 0', '0 ', '', '2147483648', '00000000000', '000', '1.0', '1e0', '４'])
    quote = "'" if rng.random() < 0.02 else '"'
    attrs = [f'{name}={quote}{value}{quote}' for name, value in zip(('v1', 'v2', 'v3'), values, strict=True)]
    if rng.random() < 0.02:
        rng.shuffle(attrs)
    if painted and rng.random() < 0.6:
        paint = f'paint_color="{rng.choice(_CODES)}"'
        if rng.random() < 0.04:
            paint = rng.choice([
                "paint_color='4'", 'paint_color="4" paint_color="8"', 'paint_color="g"', 'paint_color="&#52;"',
                'paint_color ="4"', 'paint_color="4" pid="1"', 'pid="1" p1="0"', 'p:paint_color="4"',
                'paint_color="4', 'paint_color="<"', 'paint_color="é"'])
        if rng.random() < 0.03:
            attrs.insert(rng.randrange(len(attrs)), paint)
        else:
            attrs.append(paint)
    if rng.random() < 0.02:
        attrs.pop(rng.randrange(len(attrs)))
    close = rng.choice(['/>', ' />', '\n/>', '></triangle>'] if rng.random() < 0.05 else ['/>'])
    return '<triangle ' + ' '.join(attrs) + close


def _fuzz_mesh(rng, painted):
    separator = rng.choice(_SEPARATORS)
    vertex_count = rng.randint(1, 6)
    parts = ['<mesh>' if rng.random() > 0.02 else rng.choice(['<mesh >', '<mesh a="1">', '<mesh\n>'])]
    parts.append('<vertices>')
    for _ in range(vertex_count):
        parts.append(_fuzz_vertex(rng))
        if rng.random() < 0.05:
            parts.append(rng.choice(_SEPARATORS))
    parts.append('</vertices>')
    if rng.random() < 0.02:
        parts.append(rng.choice(['<!-- c -->', 'text', '&amp;', '<?pi x?>', '<![CDATA[x]]>', '<vertices/>']))
    parts.append('<triangles>')
    for _ in range(rng.randint(1, 8) if rng.random() > 0.02 else 0):
        parts.append(_fuzz_triangle(rng, vertex_count, painted))
        if rng.random() < 0.05:
            parts.append(rng.choice(_SEPARATORS))
    if rng.random() < 0.02:
        parts.append(rng.choice(['<!-- c -->', 'text', '&#10;', '<triangle v1="0" v2="0" v3="0"><x/></triangle>']))
    parts.append('</triangles>')
    if rng.random() < 0.03:
        parts.append(rng.choice(['<trianglesets/>', '<mesh/>', 'x', '<vertices/>']))
    parts.append('</mesh>')
    return separator.join(parts)


def fuzz_doc(rng):
    """One member: usually well formed, often painted, sometimes subtly or grossly wrong."""
    painted = rng.random() < 0.7
    objects = []
    next_id = 1
    for _ in range(rng.choice([1, 1, 1, 2, 3])):
        oid = str(next_id)
        next_id += rng.choice([1, 1, 3])
        if rng.random() < 0.03:
            oid = rng.choice(['1', '', ' 2', '&#49;'])
        attr = f' id="{oid}"' if rng.random() > 0.02 else ''
        body = _fuzz_mesh(rng, painted) if rng.random() > 0.05 else rng.choice([
            '<components><component objectid="1"/></components>', '<mesh/>', '<mesh></mesh>', ''])
        if rng.random() < 0.02:
            body += _fuzz_mesh(rng, painted)
        objects.append(f'<object{attr} type="model">{body}</object>')
    gap = rng.choice(_SEPARATORS)
    resources = '<resources>' + gap + gap.join(objects) + gap + '</resources>'
    if rng.random() < 0.1:
        resources = rng.choice([
            '<metadata name="Title">A &amp; B</metadata>', '<metadata name="n">&#13;</metadata>',
            '<metadata name="n">&#xD;&#10;</metadata>', '<!-- before -->', '<m:x xmlns:m="urn:x"><m:vertex/></m:x>',
            f'<p:object xmlns:p="{NS}" id="9"/>', '<vertex x="0" y="0" z="0"/>', '<meshes>&amp;</meshes>',
        ]) + resources
    prolog = rng.choice(['', '', '', '<?xml version="1.0" encoding="UTF-8"?>\n', '<?xml version="1.0"?>\r\n',
                         "<?xml version='1.0' encoding='utf-8'?>", '<?xml version="1.0" encoding="ISO-8859-1"?>',
                         '\ufeff', '<!DOCTYPE model>', ' '])
    root_attrs = rng.choice(['', '', ' unit="millimeter"', ' xmlns:p="urn:p"', f' xmlns:c="{NS}"'])
    data = bytearray(model(resources=resources, prolog=prolog, root_attrs=root_attrs))
    if rng.random() < 0.04 and data:
        at = rng.randrange(len(data))
        if rng.random() < 0.5:
            del data[at]
        else:
            data[at] = rng.choice(b'<>&"\'/= \x00\xff0')
    return bytes(data)


FUZZ_SEED = 2168
FUZZ_DOCS = 2500


def test_seeded_fuzz_painted_members_match_expat(monkeypatch):
    rng = random.Random(FUZZ_SEED)
    taken = 0
    for index in range(FUZZ_DOCS):
        data = fuzz_doc(rng)
        if b'paint_color' not in data:
            continue
        for stream in (False, True):
            reference = expat_outcome(data, monkeypatch, stream)
            with impl('python'):
                got = outcome(data, stream)
            if is_painted_result(got) or got[0] != 'ok':
                # A painted result, and every refusal, is exactly Expat's.
                assert got == reference, f'fuzz document {index} (stream={stream}): {data!r}'
            if is_painted_result(got) and plain_reader_took(data, stream):
                taken += 1
    # The fuzz must exercise the painted plain path, not only its declines.
    assert taken > 200
