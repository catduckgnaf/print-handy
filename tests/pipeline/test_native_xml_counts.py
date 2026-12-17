"""Native resource guard XML counts: differential and fallback tests (#2154).

The Rust counter in the bounds extension (native/bounds/src/xml_counts.rs)
serves intake_resources._stream_counts through
print_handy.core.xml_counts_native. The Expat path
(intake_resources._stream_counts_python) is the permanent fallback and the
oracle here. This is a safety guard, so the property held everywhere is:
_stream_counts with the counter gives exactly the oracle's outcome (the same
totals, or the same exception type and message), and the counter passes a
member only when the oracle passes it with the same totals. It runs over
every 3MF fixture under tests/, the large painted gate model at its small
size and a mid size, hand-written adversarial members (newlines, references,
namespaces, CDATA, every limit crossed by one, malformed XML, a doctype),
the Expat token check at the counter's token bound, and a seeded fuzz.

In the native-bounds CI job the built extension is placed in
print_handy/core/ and PRINT_HANDY_XML_COUNTS_REQUIRE_NATIVE=1 turns a missing
counter from a skip into a failure, so the differential always runs there.
"""
import contextlib
import io
import logging
import os
import random
import sys
import types
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from print_handy.core import intake_resources as limits
from print_handy.core import xml_counts_native
from tests.corpus.large_painted import make_model

TESTS = Path(__file__).resolve().parents[1]
CORE = b'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'


def _native_module():
    try:
        from print_handy.core import _bounds_native as module
    except Exception:
        return None
    return module if hasattr(module, 'XmlCounter') else None


@pytest.fixture
def native():
    module = _native_module()
    if module is None:
        if os.environ.get('PRINT_HANDY_XML_COUNTS_REQUIRE_NATIVE'):
            pytest.fail('native XML counter required but the extension is not importable')
        pytest.skip('native bounds extension (with the XML counter) not built')
    return module


@pytest.fixture(autouse=True)
def _clean_cache():
    xml_counts_native._reset_cache()
    yield
    xml_counts_native._reset_cache()


@contextlib.contextmanager
def impl(value):
    old = os.environ.get('PRINT_HANDY_BOUNDS_IMPL')
    os.environ['PRINT_HANDY_BOUNDS_IMPL'] = value
    xml_counts_native._reset_cache()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop('PRINT_HANDY_BOUNDS_IMPL', None)
        else:
            os.environ['PRINT_HANDY_BOUNDS_IMPL'] = old
        xml_counts_native._reset_cache()


def _zip(members, compression=zipfile.ZIP_STORED):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', compression) as archive:
        for name, body in members:
            archive.writestr(name, body)
    return data.getvalue()


def _models(archive):
    return [i for i in archive.infolist() if i.filename.lower().endswith('.model')]


def _outcome(func, data, path='case.3mf'):
    """('pass', totals) or (exception type name, message) for one run over a 3MF's bytes."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data) if isinstance(data, bytes) else data)
        with archive:
            return ('pass', func(archive, _models(archive), path=path))
    except Exception as exc:
        return (type(exc).__name__, str(exc))


class Spy:
    """Records each member_counts verdict: a dict (native pass) or None (Python decided)."""

    def __init__(self, monkeypatch):
        self.verdicts = []
        real = xml_counts_native.member_counts

        def spy(*args):
            verdict = real(*args)
            self.verdicts.append(verdict)
            return verdict
        monkeypatch.setattr(xml_counts_native, 'member_counts', spy)

    @property
    def passes(self):
        return sum(v is not None for v in self.verdicts)


def compare(data, monkeypatch=None, path='case.3mf'):
    """Run the oracle and the dispatcher over one 3MF; assert identical outcomes.

    Returns (outcome, native_passes): how many members the counter passed.
    """
    oracle = _outcome(limits._stream_counts_python, data, path)
    with impl('native'):
        if monkeypatch is None:
            got = _outcome(limits._stream_counts, data, path)
            passes = None
        else:
            with monkeypatch.context() as m:
                spy = Spy(m)
                got = _outcome(limits._stream_counts, data, path)
                passes = spy.passes
    assert got == oracle
    return oracle, passes


def model(body, members=None):
    """A 3MF whose one model member is ``body`` (bytes)."""
    return _zip(members or [('3D/3dmodel.model', body)])


def native_verdict(data, member_index=0, start=None):
    """The counter's own verdict on one member: totals dict or None."""
    archive = zipfile.ZipFile(io.BytesIO(data))
    member = _models(archive)[member_index]
    counts = dict(start or limits._new_counts())
    with impl('native'):
        return xml_counts_native.member_counts(archive, member, counts, limits._native_limits())


# ------------------------------------------------------------ fixtures and the gate model

FIXTURES = sorted(p for p in TESTS.rglob('*.3mf') if '__pycache__' not in p.parts)


def test_fixtures_exist():
    assert len(FIXTURES) > 50


@pytest.mark.parametrize('path', FIXTURES, ids=lambda p: str(p.relative_to(TESTS)))
def test_every_fixture_counts_identically(native, monkeypatch, path):
    data = path.read_bytes()
    oracle, passes = compare(data, monkeypatch, path=path.name)
    if oracle[0] == 'pass':
        # Real slicer output is inside the counter's subset: it must not decline.
        assert passes == len(_models(zipfile.ZipFile(io.BytesIO(data))))


@pytest.mark.parametrize('size', ['small', '60'])
def test_large_painted_gate_model_counts_identically(native, monkeypatch, tmp_path, size):
    target = tmp_path / f'painted-{size}.3mf'
    make_model.build(target, size)
    oracle, passes = compare(target.read_bytes(), monkeypatch, path=target.name)
    assert oracle[0] == 'pass' and passes == 1
    assert oracle[1]['triangle'] == make_model.triangle_count(size)


def test_check_source_matches_on_the_gate_model(native, tmp_path):
    target = tmp_path / 'painted.3mf'
    make_model.build(target, 'small')
    with impl('python'):
        limits.check_source(target)
    with impl('native'):
        limits.check_source(target)
    with patch.object(limits, 'MAX_TRIANGLES', make_model.triangle_count('small') - 1):
        with impl('python'), pytest.raises(limits.IntakeLimitExceeded) as python_refusal:
            limits.check_source(target)
        with impl('native'), pytest.raises(limits.IntakeLimitExceeded) as native_refusal:
            limits.check_source(target)
    assert str(native_refusal.value) == str(python_refusal.value)


# ------------------------------------------------------------ adversarial members

PASSING = {
    'plain': b'<model><triangle v1="0" v2="1" v3="2"/></model>',
    'crlf-and-cr-text': b'<m>a\r\nb\rc\r\n\r\r\n</m>',
    'crlf-in-cdata': b'<m><![CDATA[a\r\nb\rc]]>\r<![CDATA[\n]]></m>',
    'entities': b'<m>&amp;&lt;&gt;&apos;&quot;&#10;&#13;&#x2028;&#233;&#x1F600;&#x10FFFF;&#65;</m>',
    'attribute-references': b'<m a="&amp;&lt;&#10;&#13;&#9;&#x2028;" b=\'"\' c="\'"/>',
    'attribute-whitespace': b'<m a="x\ty\r\nz\rw\nq" b="\r\n\r\n" c="   "/>',
    'core-default-ns': b'<model xmlns="' + CORE + b'"><vertex x="1" y="2" z="3"/><triangle v1="0" v2="1" v3="2"/></model>',
    'core-prefixed-ns': b'<c:model xmlns:c="' + CORE + b'"><c:vertex x="1" y="2" z="3"/><c:triangle v1="0" v2="1" v3="2" c:x="9"/></c:model>',
    'other-ns-geometry': b'<m xmlns:o="urn:o"><o:vertex x="1" y="2" z="3"/><o:triangle v1="0" v2="1" v3="2"/></m>',
    'bambu-and-slic3r': (b'<model xmlns="' + CORE + b'" xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"'
                         b' xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06"'
                         b' xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'
                         b' requiredextensions="p"><metadata name="BambuStudio:3mfVersion">1</metadata>'
                         b'<resources><object id="1" p:UUID="u" type="model"><mesh><vertices>'
                         b'<vertex x="0" y="0" z="0"/></vertices><triangles>'
                         b'<triangle v1="0" v2="0" v3="0" slic3rpe:mmu_segmentation="8" paint_color="4"/>'
                         b'</triangles></mesh></object></resources></model>'),
    'xml-lang': b'<m xml:lang="en-US" xml:space="preserve"><v xml:lang="fr"/></m>',
    'ns-redefined': (b'<a xmlns="urn:a" xmlns:p="urn:p"><b xmlns="urn:b" p:x="1"><p:c xmlns:p="urn:q" p:y="2"/>'
                     b'<d xmlns=""/></b><e/></a>'),
    'ns-same-element-use': b'<p:a xmlns:p="urn:p" p:b="1"><p:c/></p:a>',
    'comments-and-pis': (b'<?xml version="1.0"?><!-- head --><?pi data?>\n<m><!----><!-- a - b -->'
                         b'<?pi?><?xml-stylesheet href="x"?></m><!-- tail -->\n<?pi?>\n'),
    'cdata': b'<m><![CDATA[<not>&markup;]]]]><![CDATA[]]></m>',
    'empty-elements': b'<m><a/><b></b><c   /><d\n/></m>',
    'xml-declarations': b'<?xml version = "1.0"  encoding = \'utf-8\'  standalone = "no" ?>\r\n<m/>',
    'bom': b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?><m/>',
    'bom-no-declaration': b'\xef\xbb\xbf<m/>',
    'non-ascii-values': ('<m a="caf\u00e9 \u4e2d\u6587 \U0001F600 \u2028 \u0085 \ufeff \ufdd0 \U0001FFFE">'
                         '\u00e9\u4e2d\U0001F600\u0085\u2028</m>').encode(),
    'non-ascii-comment-pi': '<m><!-- \u00e9 --><?pi \u4e2d?></m>'.encode(),
    'long-text': b'<m>' + b'abc\r\n' * 50_000 + b'</m>',
    'gt-in-text-and-attr': b'<m a=">">a > b ]> ]</m>',
    'brackets-before-markup': b'<m>a]]<b/>]]&amp;]</m>',
    'names': b'<_a.b-c d.e="1" f-g="2" h_9="3"><x1:y2 xmlns:x1="urn:x"/></_a.b-c>',
    'xmlnsish-attribute': b'<m xmlnsfoo="1" xmlns_bar="2"/>',
    'deep': b'<a>' * 200 + b'</a>' * 200,
    'trailing-whitespace': b'<m/>\r\n \t\n',
    'del-free-controls': b'<m a="\t">\t\n</m>',
}

DECLINED_BUT_VALID = {
    # Valid XML that Expat passes and the counter leaves to Python.
    'non-ascii-name': '<m\u00e9 a="1"/>'.encode(),
    'non-ascii-attribute-name': '<m \u00e9="1"/>'.encode(),
    'xmlns-element': b'<xmlns/>',
    'xml-1.1': b'<?xml version="1.1"?><m/>',
    'latin1': b'<?xml version="1.0" encoding="ISO-8859-1"?><m a="\xe9">\xe9</m>',
    'long-decimal-reference': b'<m>&#0000000000065;</m>',
    'del': b'<m>\x7f</m>',
    'xmlns-xml-declared': b'<m xmlns:xml="http://www.w3.org/XML/1998/namespace"/>',
    'uri-with-reference': b'<m xmlns:p="urn:&#x41;" p:a="1"/>',
    'uri-with-newline': b'<m xmlns:p="urn:a\nb" p:a="1"/>',
    'too-deep': b'<a>' * 1100 + b'</a>' * 1100,
    'long-attribute': b'<m a="' + b'x' * (20 * 1024) + b'"/>',
    'long-comment': b'<m><!--' + b'x' * (20 * 1024) + b'--></m>',
    'long-cdata': b'<m><![CDATA[' + b'x' * (20 * 1024) + b']]></m>',
    'utf16-bom': b'\xff\xfe<\x00m\x00/\x00>\x00',
}

REFUSED_OR_MALFORMED = {
    'doctype': b'<!DOCTYPE m><m/>',
    'doctype-entity': b'<!DOCTYPE m [<!ENTITY a "x">]><m>&a;</m>',
    'undefined-entity': b'<m>&nbsp;</m>',
    'unbound-prefix': b'<p:m/>',
    'unbound-attribute-prefix': b'<m p:a="1"/>',
    'cdata-end-in-text': b'<m>]]></m>',
    'mismatched': b'<m><a></b></m>',
    'unclosed': b'<m><a></m>',
    'truncated': b'<m><a',
    'empty': b'',
    'whitespace-only': b' \n',
    'two-roots': b'<a/><b/>',
    'text-before-root': b'x<m/>',
    'text-after-root': b'<m/>x',
    'duplicate-attribute': b'<m a="1" a="2"/>',
    'duplicate-expanded': b'<m xmlns:p="urn:u" xmlns:q="urn:u" p:a="1" q:a="2"/>',
    'control-character': b'<m>\x01</m>',
    'nul': b'<m>\x00</m>',
    'invalid-utf8': b'<m>\xff</m>',
    'surrogate-utf8': b'<m>\xed\xa0\x80</m>',
    'overlong-utf8': b'<m>\xc0\xaf</m>',
    'fffe': b'<m>\xef\xbf\xbe</m>',
    'fffe-reference': b'<m>&#xFFFE;</m>',
    'nul-reference': b'<m>&#0;</m>',
    'surrogate-reference': b'<m>&#xD800;</m>',
    'big-reference': b'<m>&#x110000;</m>',
    'uppercase-x-reference': b'<m>&#X41;</m>',
    'lt-in-attribute': b'<m a="<"/>',
    'unquoted-attribute': b'<m a=1/>',
    'no-space-between-attributes': b'<m a="1"b="2"/>',
    'double-dash-comment': b'<m><!-- a -- b --></m>',
    'comment-ending-dash': b'<m><!-- a ---></m>',
    'declaration-not-at-start': b' <?xml version="1.0"?><m/>',
    'xml-pi-target': b'<m><?xml version="1.0"?></m>',
    'xml-pi-uppercase': b'<m><?XML x?></m>',
    'empty-prefix-undeclared': b'<m xmlns:p=""/>',
    'separator-in-uri': b'<m xmlns:p="u}v" p:a="1"/>',
    'reserved-uri': b'<m xmlns="http://www.w3.org/XML/1998/namespace"/>',
    'two-colons': b'<a:b:c/>',
    'colon-start': b'<:a/>',
    'bad-empty-tag': b'<m/ >',
    'cdata-in-prolog': b'<![CDATA[x]]><m/>',
    'end-tag-only': b'</m>',
}


@pytest.mark.parametrize('name', sorted(PASSING))
def test_passing_members_count_natively_and_identically(native, monkeypatch, name):
    oracle, passes = compare(model(PASSING[name]), monkeypatch)
    assert oracle[0] == 'pass'
    assert passes == 1, 'the counter must take this member, not decline it'


@pytest.mark.parametrize('name', sorted(DECLINED_BUT_VALID))
def test_valid_members_outside_the_subset_take_python(native, monkeypatch, name):
    oracle, passes = compare(model(DECLINED_BUT_VALID[name]), monkeypatch)
    assert oracle[0] == 'pass'
    assert passes == 0


@pytest.mark.parametrize('name', sorted(REFUSED_OR_MALFORMED))
def test_refused_and_malformed_members_end_identically(native, monkeypatch, name):
    oracle, passes = compare(model(REFUSED_OR_MALFORMED[name]), monkeypatch)
    assert oracle[0] in ('IntakeLimitExceeded', 'ParseError')
    assert passes == 0


@pytest.mark.parametrize('name', sorted(PASSING))
def test_passing_members_give_the_same_answer_in_any_split(native, name):
    body = PASSING[name]
    whole = native_verdict(model(body))
    assert whole is not None
    for piece in (1, 2, 3, 5, 64):
        counter = native.XmlCounter(tuple(limits._new_counts().values()), limits._native_limits())
        for offset in range(0, len(body), piece):
            counter.feed(body[offset:offset + piece])
        assert dict(zip(xml_counts_native.FIELDS, counter.finish(), strict=True)) == whole


# ------------------------------------------------------------ every limit crossed by one

LIMIT_DOC = (b'<?xml version="1.0"?>\r\n<model xmlns="' + CORE + b'" xmlns:q="urn:q">\r\n'
             b'<metadata name="T">caf\xc3\xa9 &amp; tea\r\n</metadata><resources><object id="1" q:n="a&#10;b">'
             b'<mesh><vertices><vertex x="1.5" y="2" z="3"/><vertex x="4" y="5" z="6" q:w="7"/></vertices>'
             b'<triangles><triangle v1="0" v2="1" v3="0" paint_color="4C"/>'
             b'<triangle v1="1" v2="0" v3="1"/></triangles></mesh></object></resources></model>')

LIMITS = {
    'MAX_XML_ELEMENTS': 'elements',
    'MAX_VERTICES': 'vertex',
    'MAX_TRIANGLES': 'triangle',
    'MAX_ESTIMATED_GEOMETRY_BYTES': 'estimated_bytes',
    'MAX_XML_PAYLOAD_BYTES': 'payload_bytes',
    'MAX_XML_GEOMETRY_ATTRIBUTE_BYTES': 'geometry_attribute_bytes',
}


@pytest.mark.parametrize('setting', sorted(LIMITS))
def test_each_limit_at_and_over_by_one(native, monkeypatch, setting):
    data = model(LIMIT_DOC)
    totals = _outcome(limits._stream_counts_python, data)[1]
    at = totals[LIMITS[setting]]
    with patch.object(limits, setting, at):
        oracle, passes = compare(data, monkeypatch)
        assert oracle[0] == 'pass' and passes == 1
    with patch.object(limits, setting, at - 1):
        oracle, passes = compare(data, monkeypatch)
        assert oracle[0] == 'IntakeLimitExceeded' and passes == 0


def test_attribute_value_limit_at_and_over_by_one(native, monkeypatch):
    data = model(b'<m a="caf\xc3\xa9&#10;\r\n" b="x"/>')  # 7 bytes after decoding
    with patch.object(limits, 'MAX_XML_ATTRIBUTE_BYTES', 7):
        oracle, passes = compare(data, monkeypatch)
        assert oracle[0] == 'pass' and passes == 1
    with patch.object(limits, 'MAX_XML_ATTRIBUTE_BYTES', 6):
        oracle, passes = compare(data, monkeypatch)
        assert oracle[0] == 'IntakeLimitExceeded' and 'attribute value' in oracle[1] and passes == 0


@pytest.mark.parametrize('setting', sorted(LIMITS))
def test_limits_crossed_only_by_the_members_together(native, monkeypatch, setting):
    members = [('3D/Objects/a.model', LIMIT_DOC), ('3D/Objects/b.model', LIMIT_DOC),
               ('3D/3dmodel.model', LIMIT_DOC)]
    data = _zip(members, zipfile.ZIP_DEFLATED)
    single = _outcome(limits._stream_counts_python, model(LIMIT_DOC))[1][LIMITS[setting]]
    # Each member alone is within the limit; the third crosses it.
    with patch.object(limits, setting, 2 * single + single // 2):
        oracle, passes = compare(data, monkeypatch)
    assert oracle[0] == 'IntakeLimitExceeded'
    assert passes == 2  # the first two members passed natively, the third went to Python
    with patch.object(limits, setting, 3 * single):
        oracle, passes = compare(data, monkeypatch)
    assert oracle[0] == 'pass' and passes == 3


def test_native_totals_continue_across_members(native):
    data = _zip([('a.model', LIMIT_DOC), ('b.model', b'<m><vertex/></m>')])
    start = _outcome(limits._stream_counts_python, model(LIMIT_DOC))[1]
    got = native_verdict(data, 1, start)
    assert got == _outcome(limits._stream_counts_python, data)[1]


# ------------------------------------------------------------ the Expat token check

def _tag_doc(lengths, text=b'\n'):
    """A member whose start tags have exactly the given byte lengths."""
    parts = [b'<m>']
    for length in lengths:
        head = b'<t a="'
        tail = b'"/>'
        parts.append(head + b'x' * (length - len(head) - len(tail)) + tail + text)
    parts.append(b'</m>')
    return b''.join(parts)


@pytest.mark.parametrize('seed', range(6))
def test_constructs_at_the_token_bound_never_trip_the_expat_check(native, monkeypatch, seed):
    """With MAX_XML_TOKEN_BYTES at the counter's bound, tags up to the bound pass both paths.

    Tags straddle every CHUNK boundary at varied offsets, and the member's
    last chunk is short, the case where Expat 2.6+ could defer a reparse.
    """
    bound = limits._NATIVE_TOKEN_BOUND
    rng = random.Random(seed)
    lengths = [rng.choice((bound, bound - 1, bound // 2, rng.randint(16, bound))) for _ in range(48)]
    body = _tag_doc(lengths, text=b'\n' * rng.randint(0, 40))
    with patch.object(limits, 'MAX_XML_TOKEN_BYTES', bound):
        assert limits._native_limits()[-1] == bound
        oracle, passes = compare(model(body), monkeypatch)
    assert oracle[0] == 'pass' and passes == 1


def test_a_tag_over_the_bound_is_left_to_the_expat_check(native, monkeypatch):
    bound = limits._NATIVE_TOKEN_BOUND
    body = _tag_doc([bound + 1] * 3)
    oracle, passes = compare(model(body), monkeypatch)
    assert oracle[0] == 'pass' and passes == 0
    with patch.object(limits, 'MAX_XML_TOKEN_BYTES', bound // 4):
        oracle, passes = compare(model(_tag_doc([bound // 2] * 200)), monkeypatch)
    assert oracle[0] == 'IntakeLimitExceeded' and 'XML token' in oracle[1] and passes == 0


def test_the_token_bound_follows_the_limits(native):
    with patch.object(limits, 'MAX_XML_TOKEN_BYTES', 100):
        assert limits._native_limits()[-1] == 100
    with patch.object(limits, 'CHUNK', 4096):
        assert limits._native_limits()[-1] == 1024
    with patch.object(limits, 'MAX_TRIANGLES', -1):
        assert limits._native_limits() is None
    with patch.object(limits, 'MAX_TRIANGLES', 1.5):
        assert limits._native_limits() is None


# ------------------------------------------------------------ seeded fuzz

TEXTS = [b'text', b' ', b'\r\n', b'\r', b'\n', b'\t', b'&amp;', b'&lt;', b'&#10;', b'&#13;', b'&#x2028;',
         b'&#233;', b'\xc3\xa9', b'\xe4\xb8\xad', b'\xf0\x9f\x98\x80', b']', b']]', b'>', b'<!-- c -->',
         b'<?pi x?>', b'<![CDATA[x\r\ny]]>', b'<![CDATA[]]>']
VALUES = [b'1', b'', b'a b', b'\r\n\t', b'&amp;&#10;', b'\xc3\xa9', b"'", b'&quot;', b'x' * 40]
NAMES = [b'a', b'vertex', b'triangle', b'metadata', b'p:a', b'p:vertex', b'c:triangle', b'_x.y-z']
ATTRS = [b'x', b'y', b'z', b'v1', b'v2', b'v3', b'name', b'p:x', b'xml:lang', b'paint_color', b'c:v1']
CORRUPTIONS = [b'&bogus;', b'&', b']]>', b'<!DOCTYPE a>', b'<', b'\xff', b'\x00', b'\x7f', b'<?xml?>',
               b'&#xFFFE;', b'<q:z/>', b'</nope>', b'<i a="1" a="2"/>', b'<j\xc3\xa9/>', b'<!-- - -- -->',
               b'"', b'=', b'/>', b'<a b="<"/>', b'\xef\xbb\xbf', b'<?xml version="1.0"?>']


def _fuzz_element(rng, depth):
    name = rng.choice(NAMES)
    out = [b'<', name]
    if rng.random() < 0.2:
        out.append(b' xmlns="' + rng.choice([CORE, b'urn:d', b'']) + b'"')
    if rng.random() < 0.2:
        out.append(b' xmlns:p="' + rng.choice([CORE, b'urn:p', b'urn:q']) + b'"')
    for attr in rng.sample(ATTRS, rng.randint(0, 4)):
        quote = rng.choice([b'"', b"'"])
        value = rng.choice(VALUES).replace(quote, b'')
        out.append(b' ' * rng.randint(1, 2) + attr + b'=' + quote + value + quote)
    if depth > 4 or rng.random() < 0.4:
        out.append(rng.choice([b'/>', b' />', b'\n/>']))
        return b''.join(out)
    out.append(b'>')
    for _ in range(rng.randint(0, 5)):
        out.append(_fuzz_element(rng, depth + 1) if rng.random() < 0.5 else rng.choice(TEXTS))
    out.append(b'</' + name + rng.choice([b'>', b' >']))
    return b''.join(out)


def _fuzz_doc(rng):
    head = rng.choice([b'', b'<?xml version="1.0"?>', b'<?xml version="1.0" encoding="UTF-8"?>\r\n',
                       b'\xef\xbb\xbf', b'<?xml version="1.0" encoding="utf-16"?>', b'<!-- c -->\n'])
    root = (b'<model xmlns="' + CORE + b'" xmlns:p="urn:p" xmlns:c="' + CORE + b'">'
            + b''.join(_fuzz_element(rng, 1) for _ in range(rng.randint(0, 6))) + b'</model>')
    doc = head + root + rng.choice([b'', b'\n', b'<!-- t -->', b'<?pi?>'])
    if rng.random() < 0.3:
        at = rng.randrange(len(doc) + 1)
        doc = doc[:at] + rng.choice(CORRUPTIONS) + doc[at:]
    if rng.random() < 0.1:
        at = rng.randrange(len(doc))
        doc = doc[:at] + bytes([rng.randrange(256)]) + doc[at + 1:]
    if rng.random() < 0.05:
        doc = doc[:rng.randrange(len(doc))]
    return doc


def test_seeded_fuzz_matches_the_oracle(native, monkeypatch):
    rng = random.Random(2154)
    oracle_passes = native_passes = 0
    for _ in range(2000):
        doc = _fuzz_doc(rng)
        settings = {}
        if rng.random() < 0.3:
            settings[rng.choice(sorted(LIMITS) + ['MAX_XML_ATTRIBUTE_BYTES'])] = rng.randint(0, 200)
        with contextlib.ExitStack() as stack:
            for name, value in settings.items():
                stack.enter_context(patch.object(limits, name, value))
            try:
                oracle, passes = compare(model(doc), monkeypatch)
            except AssertionError:
                pytest.fail(f'native and Python differ on {doc!r} with {settings}')
        oracle_passes += oracle[0] == 'pass'
        native_passes += passes
    # The fuzz reaches the counting, not just the declines, and the counter
    # takes nearly every member the oracle passes (the rest is UTF-16).
    assert oracle_passes > 800
    assert native_passes > 0.9 * oracle_passes


# ------------------------------------------------------------ dispatcher

def test_version_handshake(native):
    assert native.XML_COUNTS_VERSION == xml_counts_native.XML_COUNTS_VERSION
    with impl('auto'):
        assert xml_counts_native.available()


def _fake(monkeypatch, **attrs):
    real = _native_module()
    module = types.SimpleNamespace(**{name: getattr(real, name) for name in (
        'XML_COUNTS_VERSION', 'XmlCounter', 'XmlCountsDecline')} if real else {})
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, 'print_handy.core._bounds_native', module)
    import print_handy.core as core
    monkeypatch.setattr(core, '_bounds_native', module, raising=False)
    return module


class _Decline(ValueError):
    pass


def _dispatch(data):
    return _outcome(limits._stream_counts, data)


GOOD = model(LIMIT_DOC)


def test_wrong_version_falls_back_to_python(monkeypatch):
    _fake(monkeypatch, XML_COUNTS_VERSION=999, XmlCountsDecline=_Decline)
    with impl('auto'):
        assert not xml_counts_native.available()
        assert _dispatch(GOOD) == _outcome(limits._stream_counts_python, GOOD)
    with impl('native'), pytest.raises(RuntimeError, match='required but unavailable'):
        limits._stream_counts(zipfile.ZipFile(io.BytesIO(GOOD)), _models(zipfile.ZipFile(io.BytesIO(GOOD))))


def test_missing_extension_falls_back(monkeypatch):
    monkeypatch.setitem(sys.modules, 'print_handy.core._bounds_native', None)
    import print_handy.core as core
    monkeypatch.delattr(core, '_bounds_native', raising=False)
    with impl('auto'):
        assert not xml_counts_native.available()
        assert _dispatch(GOOD)[0] == 'pass'
    with impl('native'):
        assert _dispatch(GOOD)[0] == 'RuntimeError'


class _WrongCounter:
    def __init__(self, start, limits_):
        self.start = start

    def feed(self, data):
        pass

    def finish(self):
        return tuple(v + 1 for v in self.start)


def test_self_check_mismatch_falls_back(monkeypatch):
    _fake(monkeypatch, XML_COUNTS_VERSION=xml_counts_native.XML_COUNTS_VERSION,
          XmlCountsDecline=_Decline, XmlCounter=_WrongCounter)
    with impl('auto'):
        assert not xml_counts_native.available()
        assert _dispatch(GOOD) == _outcome(limits._stream_counts_python, GOOD)


def test_self_check_requires_declines(native, monkeypatch):
    class NeverDeclines:
        def __init__(self, start, limits_):
            pass

        def feed(self, data):
            pass

        def finish(self):
            return xml_counts_native._SELF_TOTALS
    _fake(monkeypatch, XmlCounter=NeverDeclines)
    with impl('auto'):
        assert not xml_counts_native.available()


def test_decline_uses_python_without_disabling(native, monkeypatch):
    with impl('native'):
        assert native_verdict(model(b'<!DOCTYPE m><m/>')) is None
        assert xml_counts_native.available()
        assert native_verdict(GOOD) is not None


def test_fault_after_verification_is_logged_and_disables(native, monkeypatch, caplog):
    real = native.XmlCounter
    state = {'fail': False}

    class Flaky:
        def __init__(self, start, limits_):
            self.inner = real(start, limits_)

        def feed(self, data):
            if state['fail']:
                raise RuntimeError('native XML counter panicked')
            self.inner.feed(data)

        def finish(self):
            return self.inner.finish()
    _fake(monkeypatch, XmlCounter=Flaky)
    with impl('auto'):
        assert xml_counts_native.available()
        state['fail'] = True
        with caplog.at_level(logging.WARNING):
            assert _dispatch(GOOD) == _outcome(limits._stream_counts_python, GOOD)
        assert 'native XML counts failed' in caplog.text
        assert not xml_counts_native.available()
    with impl('native'):
        state['fail'] = False
        assert xml_counts_native.available()
        state['fail'] = True
        archive = zipfile.ZipFile(io.BytesIO(GOOD))
        with pytest.raises(RuntimeError, match='required but failed'):
            limits._stream_counts(archive, _models(archive))


def test_implausible_result_is_a_fault(native, monkeypatch):
    real = native.XmlCounter
    state = {'lie': False}

    class Liar:
        def __init__(self, start, limits_):
            self.inner = real(start, limits_)
            self.limits = limits_

        def feed(self, data):
            self.inner.feed(data)

        def finish(self):
            totals = self.inner.finish()
            if state['lie']:
                return (totals[0], totals[1], self.limits[0] + 1, *totals[3:])
            return totals
    _fake(monkeypatch, XmlCounter=Liar)
    with impl('auto'):
        assert xml_counts_native.available()
        state['lie'] = True
        assert _dispatch(GOOD) == _outcome(limits._stream_counts_python, GOOD)
        assert not xml_counts_native.available()


def test_python_setting_never_imports(monkeypatch):
    _fake(monkeypatch, XML_COUNTS_VERSION=None)
    with impl('python'):
        assert not xml_counts_native.available()
        assert _dispatch(GOOD)[0] == 'pass'


def test_damaged_member_is_left_to_the_python_read(native):
    """A read error inside the native loop gives the Python path's own outcome, not the read's.

    The member is stored, so a changed byte fails only its CRC, at the end of
    the read. The Python path refuses in its first 64 KiB chunk and never
    reaches the end; the counter's first read takes the whole member and
    meets the CRC error, which must hand the member to the Python path.
    """
    body = b'<m>' + b'<a>text</a>\n' * 20_000 + b'</m>'
    good = _zip([('3D/3dmodel.model', body)])
    damaged = bytearray(good)
    at = good.index(body) + len(body) - 100
    damaged[at:at + 4] = b'TEXT'
    damaged = bytes(damaged)
    with impl('python'):
        assert _dispatch(damaged)[0] == 'BadZipFile'
    with patch.object(limits, 'MAX_XML_PAYLOAD_BYTES', 1000):
        oracle = _outcome(limits._stream_counts_python, damaged)
        assert oracle[0] == 'IntakeLimitExceeded'
        with impl('native'):
            assert _dispatch(damaged) == oracle
            assert xml_counts_native.available()
