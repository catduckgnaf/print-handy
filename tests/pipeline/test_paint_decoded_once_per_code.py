"""The remap export decodes each distinct paint code once, not once per painted triangle.

``paint_states_in`` and ``rewrite_paint_bytes`` parsed the ``paint_color`` of every
triangle again, although a large painted model repeats a few codes hundreds of
thousands of times. The per-triangle code is kept here as the oracle: the census, the
rewritten bytes, the exported package and every refusal must stay the same.
"""
import collections
import json
import random
import re
import zipfile

import pytest

from print_handy.core import painted_geometry as pg
from print_handy.core import package_remap, slice_route
from tests.corpus.large_painted import make_model
from tests.corpus.make_models import box, write_3mf
from tests.pipeline.test_remap_package_prusa_1155 import PRUSA_CASE
from tests.pipeline.test_slice_route_1279 import PALETTE, decisions, two_part_source

MODEL = '3D/3dmodel.model'


# --- frozen copies of the per-triangle code ------------------------------------------------

def _old_states(data):
    counter = collections.Counter()
    for regex in (pg.PAINT_RE, pg.MMU_RE):
        for match in regex.finditer(data):
            counter.update(pg.decode_states(match.group(1).decode()))
    return dict(counter)


def _old_rewrite(data, table):
    def _code(match):
        return b'paint_color="' + pg.remap_code(match.group(1).decode(), table).encode() + b'"'

    def _triangle(match):
        tag = match.group(0)
        if pg.PAINT_RE.search(tag):
            tag = re.sub(rb'\s+(?:slic3rpe:)?mmu_segmentation="[0-9A-Fa-f]+"', b'', tag)
            return pg.PAINT_RE.sub(_code, tag)
        return pg.MMU_RE.sub(_code, tag)

    return pg._TRIANGLE_TAG_RE.sub(_triangle, data)


def _outcome(func, *args):
    """The result with its dict order, or the refusal's type and text."""
    try:
        out = func(*args)
    except Exception as exc:  # noqa: BLE001 - the exact refusal is compared
        return type(exc).__name__, str(exc)
    return list(out.items()) if isinstance(out, dict) else out


# --- inputs --------------------------------------------------------------------------------

def _random_code(rng, depth=0):
    if depth < 3 and rng.random() < 0.4:
        split = rng.randint(1, 3)
        return ('s', split | rng.randint(0, 3) << 2, [_random_code(rng, depth + 1) for _ in range(split + 1)])
    return ('l', rng.choice((0, 1, 2, 3, 4, 17, 18, 33)))


def _triangles(codes):
    """Triangle tags cycling through plain, painted, PrusaSlicer, doubly painted and prefixed spellings."""
    shapes = ('<triangle v1="0" v2="1" v3="2"/>',
              '<triangle v1="0" v2="1" v3="2" paint_color="{0}"/>\r\n',
              '<triangle v1="0" v2="1" v3="2" slic3rpe:mmu_segmentation="{0}" />',
              '<triangle v1="0" v2="1" v3="2" mmu_segmentation="{1}" paint_color="{0}" paint_seam="8"/>',
              '<m:triangle paint_color="{0}" v1="0" v2="1" v3="2"></m:triangle>')
    body = ''.join(shapes[n % len(shapes)].format(code, codes[-1 - n]) for n, code in enumerate(codes))
    return f'<model><triangles>{body}</triangles><build><item objectid="1"/></build></model>'.encode()


def _members():
    rng = random.Random(2230)
    codes = [pg._encode(_random_code(rng)) for _ in range(60)]
    codes += [code.lower() for code in codes[:20]]
    yield 'mixed', _triangles([rng.choice(codes) for _ in range(600)])
    yield 'unpainted', _triangles(['']).replace(b' paint_color=""', b'')
    yield 'gate', make_model.members('small')[0][MODEL]
    # The first bad code of the member is the one refused, before and after a good repeat.
    yield 'truncated', _triangles(['4', '4', '8', '1', '4', 'FC', '4'])
    yield 'trailing', _triangles(['8', '4', '8', '44', '8', '1', '8'])
    yield 'cut short', _triangles(['4', '8', '4', '8', '4'])[:-90]


MEMBERS = dict(_members())


@pytest.mark.parametrize('name', MEMBERS)
@pytest.mark.parametrize('table', [{}, {0: 0, 1: 2, 2: 1, 3: 4, 4: 3}, {0: 0, 1: 18, 18: 1, 4: 33}])
def test_the_rewrite_and_census_equal_the_per_triangle_code(name, table):
    data = MEMBERS[name]
    assert _outcome(pg.paint_states_in, data) == _outcome(_old_states, data)
    assert _outcome(pg.rewrite_paint_bytes, data, table) == _outcome(_old_rewrite, data, table)


def test_the_malformed_members_are_refused():
    """The comparison above is of refusals, not of two results that let a bad code through."""
    assert _outcome(pg.paint_states_in, MEMBERS['truncated']) == ('ValueError', 'truncated paint_color')
    assert _outcome(pg.paint_states_in, MEMBERS['trailing']) == ('ValueError', 'trailing paint_color data')


# --- the exported package ------------------------------------------------------------------

def _moved(path):
    """The two part source with a turned, off-center build item."""
    two_part_source(path)
    with zipfile.ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    turned = b'transform="0 1 0 -1 0 0 0 0 1 '
    model, count = re.subn(rb'transform="1 0 0 0 1 0 0 0 1 ', turned, entries[MODEL], count=1)
    assert count == 1
    entries[MODEL] = model
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


def _source(kind, path):
    if kind == 'painted':
        make_model.build(path, 'small')
    elif kind == 'prusa painted':
        path.write_bytes(PRUSA_CASE.read_bytes())
    elif kind == 'unpainted':
        two_part_source(path)
    elif kind == 'transformed':
        _moved(path)
    elif kind == 'multi-plate':
        write_3mf(path, [('Base', 1, box(30, 30, 10), (60, 60)), ('Cap', 2, box(20, 20, 8), (130, 130))],
                  [('Plate 1', [0]), ('Plate 2', [1])], PALETTE)
    return path


def _export(source, target, picks):
    mapping, report = slice_route.export_per_part(source, target, decisions(source, picks))
    with zipfile.ZipFile(target) as archive:
        members = [(info.filename, info.compress_type, archive.read(info)) for info in archive.infolist()]
    report.pop('converted_sha256')  # the zip stamps each member with the time it was written
    return mapping, json.dumps(report, sort_keys=True, default=str), members


@pytest.mark.parametrize('kind, picks, route', [
    ('painted', {1: 1, 2: 2, 3: 3, 4: 4}, 'remap'),
    ('prusa painted', {1: 2, 2: 1}, 'remap'),
    ('unpainted', {1: 3, 2: 1}, 'remap'),
    ('transformed', {1: 3, 2: 1}, 'remap'),
    ('multi-plate', {1: 3, 2: 1}, 'rebuild'),
])
def test_the_exported_package_equals_the_per_triangle_export(tmp_path, monkeypatch, kind, picks, route):
    source = _source(kind, tmp_path / 's.3mf')
    new = _export(source, tmp_path / 'new.3mf', picks)
    assert json.loads(new[1])['slice_route']['route'] == route
    monkeypatch.setattr(pg, 'paint_states_in', _old_states)
    monkeypatch.setattr(pg, 'rewrite_paint_bytes', _old_rewrite)
    assert _export(source, tmp_path / 'old.3mf', picks) == new


def test_the_remap_parses_each_distinct_code_not_each_triangle(tmp_path, monkeypatch):
    source = _source('painted', tmp_path / 's.3mf')
    parsed = collections.Counter()
    real = pg._parse
    monkeypatch.setattr(pg, '_parse', lambda code: parsed.update([code]) or real(code))
    package_remap.remap_package(source, tmp_path / 'out.3mf', {1: 1, 2: 2, 3: 3, 4: 4})
    # 3,072 triangles are painted. A code is read by the source census, the rewrite and the two
    # censuses of the rewritten member (before the write and re-read from the staged package).
    assert parsed == {code: 4 for code in make_model.PAINT_CODES}
