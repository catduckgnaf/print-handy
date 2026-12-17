"""Native reader for 3MF mesh members: differential and fallback tests (#2168).

The Rust reader in the bounds extension (native/bounds/src/mesh_member.rs)
serves mesh_fast._parse_member through print_handy.core.mesh_member_native.
The Python readers (the plain byte reader and Expat) are the permanent
fallback and the oracle here. The property held everywhere: _parse_member
with the reader gives exactly the outcome it gives with
PRINT_HANDY_BOUNDS_IMPL=python, the same structure bytes and tables (values,
types, shapes, the plain-XML mark and the layout) or the same exception type
and message, for the member's bytes and for a stream of them. It runs over
every 3MF fixture under tests/, the large painted gate model at its small
size and a mid size, the hand-written painted cases and the seeded fuzz of
tests/core/test_mesh_fast_painted_2168.py, members over the buffered
reader's size bound, each ceiling, and every way of splitting a member.

In the native-bounds CI job the built extension is placed in
print_handy/core/ and PRINT_HANDY_MESH_MEMBER_REQUIRE_NATIVE=1 turns a
missing reader from a skip into a failure, so the differential always runs
there.
"""
import io
import logging
import os
import random
import sys
import time
import types
import zipfile
from pathlib import Path

import numpy as np
import pytest

from print_handy.core import mesh_fast, mesh_member_native
from tests.core import test_mesh_fast_painted_2168 as painted
from tests.core.test_mesh_fast_painted_2168 import impl, is_painted_result, model, outcome
from tests.corpus.large_painted import make_model

TESTS = Path(__file__).resolve().parents[1]
LIMITS = (mesh_fast._MAX_VERTICES, mesh_fast._MAX_TRIANGLES, mesh_fast._MAX_SOURCE_BUFFER_BYTES)


def _native_module():
    try:
        from print_handy.core import _bounds_native as module
    except Exception:
        return None
    return module if hasattr(module, 'MeshMemberReader') else None


@pytest.fixture
def native():
    module = _native_module()
    if module is None:
        if os.environ.get('PRINT_HANDY_MESH_MEMBER_REQUIRE_NATIVE'):
            pytest.fail('native mesh member reader required but the extension is not importable')
        pytest.skip('native bounds extension (with the mesh member reader) not built')
    return module


@pytest.fixture(autouse=True)
def _clean_cache():
    mesh_member_native._reset_cache()
    yield
    mesh_member_native._reset_cache()


class Spy:
    """Records each native read: 'painted', 'plain' or None (the Python readers decided)."""

    def __init__(self, monkeypatch):
        self.verdicts = []
        real = mesh_member_native.read

        def spy(*args):
            result = real(*args)
            self.verdicts.append(None if result is None else ('painted' if result[2] else 'plain'))
            return result
        monkeypatch.setattr(mesh_member_native, 'read', spy)


def compare(data, monkeypatch=None):
    """Read one member with the Python readers and with the native reader; assert identical outcomes.

    Returns (outcome, verdicts): what the native reader said for the bytes
    read and for the stream read.
    """
    verdicts = None
    with impl('python'):
        oracle = [outcome(data, stream) for stream in (False, True)]
    with impl('native'):
        if monkeypatch is None:
            got = [outcome(data, stream) for stream in (False, True)]
        else:
            with monkeypatch.context() as m:
                spy = Spy(m)
                got = [outcome(data, stream) for stream in (False, True)]
                verdicts = spy.verdicts
    assert got == oracle
    assert oracle[0] == oracle[1] or oracle[0][0] == oracle[1][0] == 'ok'
    return oracle[0], verdicts


def native_read(data, limits=LIMITS):
    with impl('native'):
        return mesh_member_native.read(data, limits)


# ------------------------------------------------------------ fixtures and the gate model

FIXTURES = sorted(p for p in TESTS.rglob('*.3mf') if '__pycache__' not in p.parts)


def _model_members(path):
    try:
        with zipfile.ZipFile(path) as archive:
            return [archive.read(i) for i in archive.infolist() if i.filename.lower().endswith('.model')]
    except Exception:  # noqa: BLE001 - a deliberately damaged fixture has no member to compare
        return []


def test_fixtures_exist():
    assert len(FIXTURES) > 50


@pytest.mark.parametrize('path', FIXTURES, ids=lambda p: str(p.relative_to(TESTS)))
def test_every_fixture_member_reads_identically(native, path):
    for data in _model_members(path):
        compare(data)


def test_the_fixtures_exercise_both_native_answers(native, monkeypatch):
    seen = set()
    for path in FIXTURES:
        for data in _model_members(path):
            with monkeypatch.context() as m:
                spy = Spy(m)
                with impl('native'):
                    outcome(data)
                seen.update(spy.verdicts)
    assert {'painted', 'plain'} <= seen


@pytest.mark.parametrize('size', ['small', '60'])
def test_large_painted_gate_model_reads_identically(native, monkeypatch, tmp_path, size):
    target = tmp_path / f'painted-{size}.3mf'
    make_model.build(target, size)
    with zipfile.ZipFile(target) as archive:
        data = archive.read('3D/3dmodel.model')
    result, verdicts = compare(data, monkeypatch)
    assert verdicts == ['painted', 'painted'] and is_painted_result(result)
    tables = result[1][1]
    assert sum(row[5][0] for row in tables) == make_model.triangle_count(size)


def test_archive_tables_serves_the_gate_model_from_the_native_reader(native, monkeypatch, tmp_path):
    target = tmp_path / 'painted.3mf'
    make_model.build(target, 'small')

    def tables(setting):
        mesh_fast._TABLE_CACHE.clear()
        with impl(setting), zipfile.ZipFile(target) as archive:
            structure, found = mesh_fast.archive_tables(archive, '3D/3dmodel.model')
        mesh_fast._TABLE_CACHE.clear()
        return painted.snapshot((found, structure))
    reference = tables('python')
    spy = Spy(monkeypatch)
    assert tables('native') == reference
    assert spy.verdicts == ['painted']


# ------------------------------------------------------------ hand-written members

@pytest.mark.parametrize('name', sorted(painted.TAKEN))
def test_painted_members_are_served_natively_and_identically(native, monkeypatch, name):
    result, verdicts = compare(painted.TAKEN[name], monkeypatch)
    assert verdicts == ['painted', 'painted'] and is_painted_result(result)
    assert result == painted.expat_outcome(painted.TAKEN[name], monkeypatch)


@pytest.mark.parametrize('name', sorted(painted.LEFT_TO_EXPAT))
def test_members_the_plain_reader_leaves_to_expat_end_identically(native, monkeypatch, name):
    data = painted.LEFT_TO_EXPAT[name]
    result, _verdicts = compare(data, monkeypatch)
    assert result == painted.expat_outcome(data, monkeypatch)


# Painted members inside the native reader's subset but outside the plain
# reader's one form: the native reader must serve them, as Expat reads them.
NATIVE_ONLY = {
    'paint_before_v3': painted.LEFT_TO_EXPAT['paint_before_v3'],
    'paint_single_quoted': painted.LEFT_TO_EXPAT['paint_single_quoted'],
    'paint_with_free_text': painted.LEFT_TO_EXPAT['paint_not_hex'],
    'paint_then_another_attribute': painted.LEFT_TO_EXPAT['paint_then_another_attribute'],
    'paint_on_a_vertex': painted.LEFT_TO_EXPAT['paint_on_a_vertex'],
    'other_extra_attribute': painted.LEFT_TO_EXPAT['other_extra_attribute'],
    'attributes_in_another_order': model(painted.MESH.replace('x="2" y="0" z="0"', 'z="0" x="2" y="0"')),
    'tabs_and_newlines_inside_a_tag': model(painted.MESH.replace('<vertex x="2" ', '<vertex\n\tx="2"\r\n')),
    'leading_zero_indices': model(painted.MESH.replace('v1="2"', 'v1="0000000000002"')),
}

# Members the native reader must decline, whatever the Python readers then say.
DECLINED = {
    'entity_in_a_mesh': painted.LEFT_TO_EXPAT['paint_with_entity'],
    'comment_in_a_mesh': painted.LEFT_TO_EXPAT['paint_text_in_a_comment'],
    'prefixed_attribute': painted.LEFT_TO_EXPAT['prefixed_paint'],
    'duplicate_attribute': painted.LEFT_TO_EXPAT['paint_twice'],
    'index_out_of_range': painted.LEFT_TO_EXPAT['index_out_of_range'],
    'missing_index': painted.LEFT_TO_EXPAT['missing_index'],
    'not_a_number': painted.LEFT_TO_EXPAT['not_a_number'],
    'number_with_a_space': model(painted.MESH.replace('x="2"', 'x=" 2"')),
    'number_with_an_underscore': model(painted.MESH.replace('x="2"', 'x="2_0"')),
    'nan': model(painted.MESH.replace('x="2"', 'x="nan"')),
    'infinity': model(painted.MESH.replace('x="2"', 'x="inf"')),
    'signed_index': model(painted.MESH.replace('v1="2"', 'v1="+2"')),
    'index_over_int32': model(painted.MESH.replace('v1="2"', 'v1="2147483648"')),
    # 2**64 and 2**64 + 2: an index that would wrap to 0 or 2 if 64 bits held its sum.
    'index_of_two_to_the_64': model(painted.MESH.replace('v1="2"', 'v1="18446744073709551616"')),
    'index_that_wraps_to_itself': model(painted.MESH.replace('v1="2"', 'v1="18446744073709551618"')),
    'index_of_forty_digits': model(painted.MESH.replace('v1="2"', 'v1="' + '1' + '0' * 39 + '"')),
    'open_and_close_tags': model(painted.MESH.replace('z="1"/>', 'z="1"></vertex>')),
    'mesh_with_an_attribute': model(painted.MESH.replace('<mesh>', '<mesh a="1">')),
    'text_in_a_mesh': model(painted.MESH.replace('<triangles>', 'x<triangles>')),
    'element_after_triangles': model(painted.MESH.replace('</mesh>', '<trianglesets/></mesh>')),
    'cdata_in_a_mesh': model(painted.MESH.replace('<triangles>', '<triangles><![CDATA[x]]>')),
    'doctype': model(prolog='<!DOCTYPE model>'),
    'comment_outside_the_meshes': model(prolog='<!-- c -->'),
    'byte_order_mark': b'\xef\xbb\xbf' + model(),
    'nul_byte': model().replace(b'<build>', b'\x00<build>'),
    'non_ascii_attribute_value': model(painted.MESH.replace('paint_color="4"', 'paint_color="é"')),
    'empty_vertices': model(painted.MESH.replace(painted.VERTS, '<vertices></vertices>')),
    'no_mesh': model(''),
    'unclosed_mesh': model()[:model().index(b'</mesh>')],
}


@pytest.mark.parametrize('name', sorted(NATIVE_ONLY))
def test_painted_members_only_the_native_reader_takes_match_expat(native, monkeypatch, name):
    data = NATIVE_ONLY[name]
    result, verdicts = compare(data, monkeypatch)
    assert verdicts == ['painted', 'painted'] and is_painted_result(result)
    assert result == painted.expat_outcome(data, monkeypatch)


@pytest.mark.parametrize('name', sorted(DECLINED))
def test_members_outside_the_subset_decline_and_end_identically(native, monkeypatch, name):
    data = DECLINED[name]
    _result, verdicts = compare(data, monkeypatch)
    assert verdicts == [None, None]


def test_inf_from_an_overflowing_coordinate_reads_like_the_reference(native, monkeypatch):
    data = model(painted.MESH.replace('x="2"', 'x="1e400"').replace('y="3"', 'y="-1e400"'))
    result, verdicts = compare(data, monkeypatch)
    assert verdicts == ['painted', 'painted']
    assert result == painted.expat_outcome(data, monkeypatch)
    vertices = np.frombuffer(result[1][1][0][3], dtype=np.float64)
    assert np.isposinf(vertices[3]) and np.isneginf(vertices[7])


def test_coordinates_round_exactly_like_float(native):
    rng = random.Random(7)
    texts = ['0.1', '0.30000000000000004', '4.9e-324', '2.2250738585072011e-308', '1.7976931348623157e308',
             '9007199254740993', '0.000001', '123456789012345678901234567890', '1e23', '8.41e21', '5e-324',
             '-0', '+.5', '5.', '1E+2']
    for _ in range(4000):
        mantissa = ''.join(rng.choice('0123456789') for _ in range(rng.randint(1, 25)))
        point = rng.randint(0, len(mantissa))
        texts.append(f'{rng.choice(["", "-", "+"])}{mantissa[:point]}.{mantissa[point:]}e{rng.randint(-330, 310)}')
    verts = ''.join(f'<vertex x="{text}" y="0" z="0"/>' for text in texts)
    data = model(f'<mesh><vertices>{verts}</vertices><triangles><triangle v1="0" v2="0" v3="0" paint_color="4"/>'
                 '</triangles></mesh>')
    _structure, arrays, was_painted = native_read(data)
    assert was_painted
    got = np.frombuffer(arrays[0][0], dtype=np.float64).reshape((-1, 3))[:, 0]
    assert got.tobytes() == np.array([float(text) for text in texts], dtype=np.float64).tobytes()


# ------------------------------------------------------------ members without paint

def test_a_small_member_without_paint_is_read_by_the_plain_reader_as_before(native, monkeypatch):
    data = model(painted.MESH.replace(' paint_color="4"', '').replace(' paint_color="0C"', ''))
    result, verdicts = compare(data, monkeypatch)
    assert verdicts == ['plain', 'plain']
    assert all(row[7] and row[8] is not None for row in result[1][1])


@pytest.mark.parametrize('stream', [False, True], ids=['bytes', 'stream'])
def test_a_large_member_without_paint_takes_the_native_values_and_keeps_its_layout(native, monkeypatch, stream):
    data = painted.big_member(painted=False)
    with impl('python'):
        oracle = outcome(data, stream)
    fills = []
    real = mesh_fast._store_values
    monkeypatch.setattr(mesh_fast, '_store_values', lambda *a: fills.append(1) or real(*a))
    with impl('native'):
        got = outcome(data, stream)
    assert got == oracle
    assert all(row[7] for row in got[1][1])
    # The native reader's values stood in for the plain reader's fill pass.
    assert not fills


def test_a_small_member_without_paint_takes_the_native_values_on_the_buffer_path(native, monkeypatch):
    data = model(painted.MESH.replace(' paint_color="4"', '').replace(' paint_color="0C"', ''))
    assert len(data) <= mesh_fast._CANONICAL_BUFFER_MAX_BYTES
    with impl('python'):
        oracle = outcome(data, False)
    parses = []
    real = mesh_fast._read_buffer_values
    monkeypatch.setattr(mesh_fast, '_read_buffer_values', lambda *a: parses.append(1) or real(*a))
    with impl('native'):
        got = outcome(data, False)
    assert got == oracle
    assert all(row[7] and row[8] is not None for row in got[1][1])
    # The native reader's values stood in for the buffer parser's value parse.
    assert not parses


@pytest.mark.parametrize('stream', [False, True], ids=['bytes', 'stream'])
def test_native_values_that_do_not_fit_the_layout_are_not_used(native, monkeypatch, stream):
    data = painted.big_member(painted=False, triangles=2000)
    if not stream:
        data = model(painted.MESH.replace(' paint_color="4"', '').replace(' paint_color="0C"', ''))
    with impl('python'):
        oracle = outcome(data, stream)
    real = mesh_fast._read_native

    def short(source):
        skeleton, meshes, was_painted = real(source)
        return skeleton, [(vertices[:-1], triangles) for vertices, triangles in meshes], was_painted
    monkeypatch.setattr(mesh_fast, '_read_native', short)
    with impl('native'):
        assert outcome(data, stream) == oracle


@pytest.mark.parametrize('stream', [False, True], ids=['bytes', 'stream'])
def test_a_large_painted_member_is_served_natively_and_identically(native, monkeypatch, stream):
    data = painted.big_member(painted=True)
    reference = painted.expat_outcome(data, monkeypatch, stream)
    with monkeypatch.context() as m:
        spy = Spy(m)
        with impl('native'):
            assert outcome(data, stream) == reference
        assert spy.verdicts == ['painted']


# ------------------------------------------------------------ ceilings

@pytest.mark.parametrize('ceiling', ['_MAX_VERTICES', '_MAX_TRIANGLES', '_MAX_ELEMENTS', '_MAX_SOURCE_BUFFER_BYTES'])
def test_a_ceiling_crossed_raises_exactly_as_from_python(native, monkeypatch, ceiling):
    data = painted.TAKEN['two_objects_one_painted']
    value = {'_MAX_VERTICES': 5, '_MAX_TRIANGLES': 3, '_MAX_ELEMENTS': 12, '_MAX_SOURCE_BUFFER_BYTES': 32 * 9}[ceiling]
    monkeypatch.setattr(mesh_fast, ceiling, value)
    result, _verdicts = compare(data, monkeypatch)
    assert result[0] == 'ValueError' and 'ceiling' in result[1]


def test_the_reader_declines_one_over_each_of_its_ceilings(native):
    data = painted.TAKEN['two_objects_one_painted']  # 6 vertices, 4 triangles
    assert native_read(data, (6, 4, 32 * 10)) is not None
    for limits in ((5, 4, 32 * 10), (6, 3, 32 * 10), (6, 4, 32 * 10 - 1)):
        assert native_read(data, limits) is None
    with impl('native'):
        assert mesh_member_native.available()


# ------------------------------------------------------------ splits

@pytest.mark.parametrize('name', sorted({**painted.TAKEN, **NATIVE_ONLY}))
def test_the_answer_does_not_depend_on_how_the_member_is_split(native, name):
    data = {**painted.TAKEN, **NATIVE_ONLY}[name]

    def run(piece):
        reader = native.MeshMemberReader(LIMITS)
        for offset in range(0, len(data), piece):
            reader.feed(data[offset:offset + piece])
        structure, arrays, was_painted = reader.finish()
        return structure, [(bytes(v), bytes(t)) for v, t in arrays], was_painted
    whole = run(len(data))
    for piece in (1, 2, 3, 7, 64, 4096):
        assert run(piece) == whole


@pytest.mark.parametrize('name', sorted(DECLINED))
def test_a_decline_does_not_depend_on_how_the_member_is_split(native, name):
    data = DECLINED[name]
    for piece in (len(data), 1, 5):
        reader = native.MeshMemberReader(LIMITS)
        with pytest.raises(native.MeshMemberDecline):
            for offset in range(0, len(data), piece):
                reader.feed(data[offset:offset + piece])
            reader.finish()


# ------------------------------------------------------------ fuzz

def test_seeded_fuzz_matches_the_python_readers(native, monkeypatch):
    rng = random.Random(painted.FUZZ_SEED + 1)
    served = {'painted': 0, 'plain': 0, None: 0}
    for index in range(painted.FUZZ_DOCS):
        data = painted.fuzz_doc(rng)
        try:
            result, verdicts = compare(data, monkeypatch)
        except AssertionError as exc:
            raise AssertionError(f'fuzz document {index}: {data!r}') from exc
        for verdict in verdicts:
            served[verdict] += 1
        if verdicts[0] == 'painted' and result[0] == 'ok' and result[1] is not None:
            # A painted member the native reader served is exactly Expat's.
            assert result == painted.expat_outcome(data, monkeypatch), f'fuzz document {index}: {data!r}'
    # The fuzz must reach all three answers in numbers, not only the declines.
    assert served['painted'] > 600 and served['plain'] > 300 and served[None] > 300


# ------------------------------------------------------------ the dispatcher contract

def test_version_handshake(native):
    assert native.MESH_MEMBER_VERSION == mesh_member_native.MESH_MEMBER_VERSION
    with impl('auto'):
        assert mesh_member_native.available()


def test_the_self_check_document_is_what_the_python_readers_read(monkeypatch):
    """The golden values in the dispatcher are the Expat reader's, not the kernel's own."""
    reference = painted.expat_outcome(mesh_member_native._SELF_DOC, monkeypatch)
    assert reference[0] == 'ok'
    rows = reference[1][1]
    assert [row[0] for row in rows] == ['1', '7']
    for row, (vertices, triangles) in zip(rows, mesh_member_native._SELF_VALUES, strict=True):
        assert row[3] == np.array(vertices, dtype=np.float64).tobytes()
        assert row[6] == np.array(triangles, dtype=np.int32).tobytes()
    for data, _limits in mesh_member_native._SELF_DECLINES[:2]:
        # Each decline case is a member the Python readers still decide.
        assert painted.expat_outcome(data, monkeypatch)[0] == 'ok'


def _fake(monkeypatch, **attrs):
    real = _native_module()
    module = types.SimpleNamespace(**{name: getattr(real, name) for name in (
        'MESH_MEMBER_VERSION', 'MeshMemberReader', 'MeshMemberDecline')} if real else {})
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, 'print_handy.core._bounds_native', module)
    import print_handy.core as core
    monkeypatch.setattr(core, '_bounds_native', module, raising=False)
    return module


class _Decline(ValueError):
    pass


GOOD = painted.TAKEN['baseline']


def _python(data=GOOD, stream=False):
    with impl('python'):
        return outcome(data, stream)


def test_wrong_version_falls_back_to_python(monkeypatch):
    _fake(monkeypatch, MESH_MEMBER_VERSION=999, MeshMemberDecline=_Decline)
    reference = _python()
    with impl('auto'):
        assert not mesh_member_native.available()
        assert outcome(GOOD) == reference and outcome(GOOD, stream=True) == reference
    with impl('native'):
        assert outcome(GOOD) == ('RuntimeError', 'native mesh member reader required but unavailable: '
                                 'native mesh member version 999 != expected 1')


def test_missing_extension_falls_back(monkeypatch):
    monkeypatch.setitem(sys.modules, 'print_handy.core._bounds_native', None)
    import print_handy.core as core
    monkeypatch.delattr(core, '_bounds_native', raising=False)
    reference = _python()
    with impl('auto'):
        assert not mesh_member_native.available()
        assert outcome(GOOD) == reference and outcome(GOOD, stream=True) == reference
    with impl('native'):
        assert outcome(GOOD)[0] == 'RuntimeError'


class _WrongReader:
    def __init__(self, limits):
        pass

    def feed(self, data):
        pass

    def finish(self):
        return (mesh_member_native._SELF_STRUCTURE, [(bytearray(24), bytearray(12))], True)


def test_self_check_mismatch_falls_back(monkeypatch):
    _fake(monkeypatch, MESH_MEMBER_VERSION=mesh_member_native.MESH_MEMBER_VERSION,
          MeshMemberDecline=_Decline, MeshMemberReader=_WrongReader)
    reference = _python()
    with impl('auto'):
        assert not mesh_member_native.available()
        assert outcome(GOOD) == reference
    with impl('native'):
        assert outcome(GOOD)[0] == 'RuntimeError'


def test_self_check_requires_declines(native, monkeypatch):
    real = native.MeshMemberReader

    class NeverDeclines:
        def __init__(self, limits):
            self.inner = real(mesh_member_native._SELF_LIMITS)
            self.fed = b''

        def feed(self, data):
            self.fed += data

        def finish(self):
            # Answers the golden member for anything: every decline case passes.
            good = mesh_member_native._SELF_PLAIN if b'paint_color' not in self.fed else mesh_member_native._SELF_DOC
            self.inner.feed(good)
            return self.inner.finish()
    _fake(monkeypatch, MeshMemberReader=NeverDeclines)
    with impl('auto'):
        assert not mesh_member_native.available()


def test_decline_uses_python_without_disabling(native, monkeypatch):
    with impl('native'):
        assert mesh_member_native.read(DECLINED['entity_in_a_mesh'], LIMITS) is None
        assert mesh_member_native.available()
        assert mesh_member_native.read(GOOD, LIMITS) is not None


def test_fault_after_verification_is_logged_and_disables(native, monkeypatch, caplog):
    real = native.MeshMemberReader
    state = {'fail': False}

    class Flaky:
        def __init__(self, limits):
            self.inner = real(limits)

        def feed(self, data):
            if state['fail']:
                raise RuntimeError('native mesh member reader panicked')
            self.inner.feed(data)

        def finish(self):
            return self.inner.finish()
    _fake(monkeypatch, MeshMemberReader=Flaky)
    reference = _python()
    with impl('auto'):
        assert mesh_member_native.available()
        state['fail'] = True
        with caplog.at_level(logging.WARNING):
            assert outcome(GOOD) == reference
        assert 'native mesh member reader failed' in caplog.text
        assert not mesh_member_native.available()
        # Disabled for the process: a stream is no longer read twice.
        assert outcome(GOOD, stream=True) == reference
    with impl('native'):
        state['fail'] = False
        assert mesh_member_native.available()
        state['fail'] = True
        assert outcome(GOOD) == ('RuntimeError', "native mesh member reader required but failed: "
                                 "RuntimeError('native mesh member reader panicked')")
        assert outcome(GOOD)[0] == 'RuntimeError'


@pytest.mark.parametrize('lie', ['shape', 'ragged', 'over_ceiling', 'type', 'no_mesh', 'flag'])
def test_implausible_result_is_a_fault(native, monkeypatch, lie):
    real = native.MeshMemberReader
    state = {'lie': False}

    class Liar:
        def __init__(self, limits):
            self.inner = real(limits)

        def feed(self, data):
            self.inner.feed(data)

        def finish(self):
            structure, arrays, was_painted = self.inner.finish()
            if not state['lie']:
                return structure, arrays, was_painted
            return {
                'shape': (structure, arrays),
                'ragged': (structure, [(arrays[0][0][:-8], arrays[0][1])], was_painted),
                'over_ceiling': (structure, [(bytearray(24 * (LIMITS[0] + 1)), arrays[0][1])], was_painted),
                'type': (structure, [(bytes(arrays[0][0]), arrays[0][1])], was_painted),
                'no_mesh': (structure.replace(b'<mesh/>', b''), arrays, was_painted),
                'flag': (structure, arrays, 1),
            }[lie]
    monkeypatch.setattr(mesh_fast, '_MAX_VERTICES', 1000)
    monkeypatch.setattr(sys.modules[__name__], 'LIMITS', (1000, LIMITS[1], LIMITS[2]))
    _fake(monkeypatch, MeshMemberReader=Liar)
    reference = _python()
    with impl('auto'):
        assert mesh_member_native.available()
        state['lie'] = True
        assert outcome(GOOD) == reference
        assert not mesh_member_native.available()


def test_python_setting_never_imports(monkeypatch):
    _fake(monkeypatch, MESH_MEMBER_VERSION=None)
    with impl('python'):
        assert not mesh_member_native.available()
        assert mesh_member_native.read(GOOD, LIMITS) is None
        assert outcome(GOOD)[0] == 'ok'


def test_keyboard_interrupt_is_never_swallowed(native, monkeypatch):
    real = native.MeshMemberReader
    state = {'interrupt': True}

    class Interrupted:
        def __init__(self, limits):
            self.inner = real(limits)

        def feed(self, data):
            if state['interrupt']:
                raise KeyboardInterrupt
            self.inner.feed(data)

        def finish(self):
            return self.inner.finish()
    _fake(monkeypatch, MeshMemberReader=Interrupted)
    with impl('auto'):
        # In the self-check, then in a read after the reader was verified.
        with pytest.raises(KeyboardInterrupt):
            mesh_member_native.read(GOOD, LIMITS)
        state['interrupt'] = False
        mesh_member_native._reset_cache()
        assert mesh_member_native.available()
        state['interrupt'] = True
        with pytest.raises(KeyboardInterrupt):
            mesh_fast._parse_member(GOOD)
        assert mesh_member_native.available()


class _OneWay(io.RawIOBase):
    """A readable stream that cannot rewind, counting its reads."""

    def __init__(self, data):
        self.inner = io.BytesIO(data)
        self.reads = 0

    def readable(self):
        return True

    def seekable(self):
        return False

    def read(self, size=-1):
        self.reads += 1
        return self.inner.read(size)


def test_a_stream_that_cannot_rewind_is_never_read_by_the_native_reader(native, monkeypatch):
    spy = Spy(monkeypatch)
    with impl('python'):
        reference = snapshot_of(_OneWay(GOOD))
    with impl('native'):
        assert snapshot_of(_OneWay(GOOD)) == reference
    assert spy.verdicts == []


def snapshot_of(stream):
    return painted.snapshot(mesh_fast._parse_member(stream))


def test_a_stream_read_error_leaves_the_member_to_the_python_readers(native):
    class Breaks(io.BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise zipfile.BadZipFile('Bad CRC-32')
            return super().read(64)
    with impl('native'):
        assert mesh_member_native.read(Breaks(GOOD), LIMITS) is None
        assert mesh_member_native.available()
    with impl('python'):
        reference = outcome_of_stream(Breaks(GOOD))
    with impl('native'):
        assert outcome_of_stream(Breaks(GOOD)) == reference
    assert reference[0] == 'BadZipFile'


def outcome_of_stream(stream):
    try:
        return 'ok', snapshot_of(stream)
    except Exception as exc:  # noqa: BLE001 - the exception type and text are the behavior compared
        return type(exc).__name__, str(exc)


def test_without_the_extension_a_stream_is_read_exactly_as_often_as_before(monkeypatch):
    monkeypatch.setitem(sys.modules, 'print_handy.core._bounds_native', None)
    import print_handy.core as core
    monkeypatch.delattr(core, '_bounds_native', raising=False)

    class Counting(io.BytesIO):
        reads = 0

        def read(self, size=-1):
            Counting.reads += 1
            return super().read(size)
    counts = []
    for setting in ('python', 'auto'):
        Counting.reads = 0
        with impl(setting):
            assert mesh_fast._parse_member(Counting(GOOD)) is not None
        counts.append(Counting.reads)
    assert counts[0] == counts[1] > 0


# ------------------------------------------------------------ the timing bar (opt-in)

@pytest.mark.skipif(not os.environ.get('PRINT_HANDY_MESH_MEMBER_BENCH'),
                    reason='timing bar is opt-in: set PRINT_HANDY_MESH_MEMBER_BENCH=1')
def test_the_gate_model_reads_in_at_most_a_quarter_of_the_expat_time(native, monkeypatch, tmp_path):
    """#2168: the painted gate model's mesh member reads in at most a quarter of the Expat time."""
    target = tmp_path / 'painted-full.3mf'
    make_model.build(target, 'full')

    def read(setting):
        best = None
        for _ in range(2):
            mesh_fast._TABLE_CACHE.clear()
            with impl(setting), zipfile.ZipFile(target) as archive:
                start = time.perf_counter()
                structure, tables = mesh_fast.archive_tables(archive, '3D/3dmodel.model')
                elapsed = time.perf_counter() - start
            best = elapsed if best is None else min(best, elapsed)
        mesh_fast._TABLE_CACHE.clear()
        return best, painted.snapshot((tables, structure))
    with monkeypatch.context() as m:
        m.setattr(mesh_fast, '_parse_canonical_stream', lambda *a, **k: None)
        m.setattr(mesh_fast, '_parse_canonical_member', lambda *a, **k: None)
        expat_time, expat = read('python')
    native_time, got = read('native')
    assert got == expat
    print(f'expat {expat_time:.3f}s native {native_time:.3f}s ratio {native_time / expat_time:.3f}')
    assert native_time <= 0.25 * expat_time
