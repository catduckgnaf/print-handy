"""Native support clearance kernel: differential and fallback tests (#2154).

support_clearance.leaves reads a 3MF's meshes through the kernel's model
reader (native/bounds/src/support.rs), else through mesh_fast's tables, and
its ray raster runs the kernel's loop; print_handy.core.support_native
dispatches. The ElementTree reader (_leaves_python) and the numpy raster
(_raster_python) are the permanent fallback and the oracle here: every leaf
(its fields and its triangles bit for bit), every report (whole, to the last
digit and key order) and every error (type and message) must be the
oracle's, on every 3MF and STL fixture under tests/, on the large painted
gate model (#2147) at test sizes, in rotated, scaled and mirrored poses, and
on generated documents built to sit on each edge of the reader's contract.
The kernel either serves a document exactly or declines it; the tests pin
which, so a contract that silently declines everything cannot pass.

In the native-bounds CI job the built extension is placed in
print_handy/core/ and PRINT_HANDY_SUPPORT_REQUIRE_NATIVE=1 turns a missing
kernel from a skip into a failure, so the differential always runs there.
"""
import contextlib
import json
import os
import sys
import types
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np
import pytest

from print_handy.core import support_clearance as sc
from print_handy.core import support_native as sn
from tests.corpus.large_painted import make_model

TESTS = Path(__file__).resolve().parents[1]
FIXTURES = sorted(p for p in TESTS.rglob('*') if p.suffix.lower() in ('.3mf', '.stl') and p.is_file())
CORE = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'


def _native_module():
    try:
        from print_handy.core import _bounds_native as module
    except Exception:
        return None
    return module if hasattr(module, 'support_read_model') else None


@pytest.fixture
def native():
    module = _native_module()
    if module is None:
        if os.environ.get('PRINT_HANDY_SUPPORT_REQUIRE_NATIVE'):
            pytest.fail('native support kernel required but the extension is not importable')
        pytest.skip('native bounds extension (with the support kernel) not built')
    return module


@pytest.fixture(autouse=True)
def _clean_cache():
    sn._reset_cache()
    yield
    sn._reset_cache()


@contextlib.contextmanager
def impl(value):
    old = os.environ.get('PRINT_HANDY_BOUNDS_IMPL')
    os.environ['PRINT_HANDY_BOUNDS_IMPL'] = value
    sn._reset_cache()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop('PRINT_HANDY_BOUNDS_IMPL', None)
        else:
            os.environ['PRINT_HANDY_BOUNDS_IMPL'] = old
        sn._reset_cache()


def _outcome(fn):
    """A comparable record of what ``fn()`` returned or raised."""
    try:
        value = fn()
    except Exception as exc:  # the oracle's own error is part of its answer
        return ('raised', type(exc).__name__, str(exc))
    return ('returned', _canon(value))


def _canon(value):
    """Leaves with their triangles as exact bytes; reports as exact JSON."""
    if isinstance(value, list) and value and isinstance(value[0], dict) and 'tris' in value[0]:
        return [({k: repr(v) for k, v in leaf.items() if k != 'tris'}, list(leaf),
                 leaf['tris'].dtype.str, leaf['tris'].shape, leaf['tris'].tobytes()) for leaf in value]
    if isinstance(value, np.ndarray):
        return (value.dtype.str, value.shape, value.tobytes())
    if isinstance(value, tuple):
        return tuple(_canon(v) for v in value)
    # json keeps key order and writes floats with repr (-0.0, nan and inf too).
    return json.dumps(value, default=repr)


def _both(fn):
    """``fn``'s outcome under the oracle (python) and under the fast paths (auto)."""
    with impl('python'):
        oracle = _outcome(fn)
    with impl('auto'):
        fast = _outcome(fn)
    return oracle, fast


def _served(path, reader):
    """'served' when ``reader`` answers the whole traversal, 'declined' on a Decline."""
    try:
        sc._collect_leaves(path, reader)
    except sn.Decline:
        return 'declined'
    except Exception as exc:  # the oracle raises the same; see _outcome
        return f'raised {type(exc).__name__}'
    return 'served'


# ------------------------------------------------------------ fixtures

@pytest.mark.parametrize('path', FIXTURES, ids=[str(p.relative_to(TESTS)) for p in FIXTURES])
def test_every_fixture_matches_the_oracle(native, path):
    oracle, fast = _both(lambda: sc.leaves(path))
    assert fast == oracle
    oracle, fast = _both(lambda: sc.analyze(path, first_layer_mm=0.2))
    assert fast == oracle
    if path.suffix.lower() == '.3mf':
        with impl('auto'):
            served = _served(path, sn.native_reader)
        # Every fixture the oracle reads is inside the reader's contract.
        assert served == 'served' or oracle[0] == 'raised', served


@pytest.mark.parametrize('path', [p for p in FIXTURES if p.suffix.lower() == '.3mf'],
                         ids=[str(p.relative_to(TESTS)) for p in FIXTURES if p.suffix.lower() == '.3mf'])
def test_the_mesh_fast_reader_matches_the_oracle(monkeypatch, path):
    # The no-wheel tier: mesh_fast tables and the numpy raster, never the kernel.
    monkeypatch.setattr(sn, '_load', lambda: None)
    with impl('python'):
        oracle = _outcome(lambda: sc.leaves(path))
    with impl('auto'):
        assert sn.leaf_readers() == [sn.tables_reader]
        assert _outcome(lambda: sc.leaves(path)) == oracle
        served = _served(path, sn.tables_reader)
    if served == 'served':
        with impl('python'):
            want = _outcome(lambda: sc._collect_leaves(path, None))
        with impl('auto'):
            assert _outcome(lambda: sc._collect_leaves(path, sn.tables_reader)) == want


POSES = {
    'quarter-turn-x': [1, 0, 0, 0, 0, -1, 0, 1, 0],
    'oblique': [0.36, 0.48, -0.8, -0.8, 0.6, 0.0, 0.48, 0.64, 0.6],
    'upside-down': [1, 0, 0, 0, -1, 0, 0, 0, -1],
}
POSED_FIXTURES = [TESTS / 'fixtures' / 'support_clearance' / name for name in (
    '06_part_gap_040_large.3mf', '10_build_transform_z040.3mf', '13_sloped_low_clearance.3mf',
    '14_support_interpenetrates_model.3mf', '15_below_plate_negative_z.3mf')] + [
    TESTS / 'fixtures' / 'modeled_supports_shelf.3mf',
    TESTS / 'corpus' / 'producer-fixtures' / 'prusa-genuine.3mf',
    TESTS / 'corpus' / 'cases' / 'parts-512-four-color' / 'model.3mf',
    TESTS / 'corpus' / 'cases' / 'stl-needs-supports' / 'model.stl']


@pytest.mark.parametrize('path', POSED_FIXTURES, ids=[p.parent.name + '/' + p.name for p in POSED_FIXTURES])
def test_posed_and_rotated_reports_match_the_oracle(native, path):
    for pose, scale in (('quarter-turn-x', None), ('oblique', 0.4), ('upside-down', 1.6), (None, 0.5)):
        matrix = POSES[pose] if pose else None
        oracle, fast = _both(lambda matrix=matrix, scale=scale: sc.posed_report(
            path, matrix=matrix, scale=scale, first_layer_mm=0.2))
        assert fast == oracle
    oracle, fast = _both(lambda: sc.rotated_report(path, POSES['upside-down'], first_layer_mm=0.24))
    assert fast == oracle


# ------------------------------------------------------- large painted model

@pytest.fixture(scope='module')
def painted(tmp_path_factory):
    base = tmp_path_factory.mktemp('painted')
    out = {}
    for size in ('small', '150'):
        path = base / f'painted-{size}.3mf'
        make_model.build(path, size=size if size == 'small' else int(size))
        out[size] = path
    return out


@pytest.mark.parametrize('size', ['small', '150'])
def test_large_painted_model_matches_the_oracle(native, painted, size):
    path = painted[size]
    with impl('auto'):
        assert _served(path, sn.native_reader) == 'served'
    for fn in (lambda: sc.leaves(path),
               lambda: sc.analyze(path, first_layer_mm=0.2),
               lambda: sc.safe_analyze(path, first_layer_mm=0.24),
               lambda: sc.posed_report(path, matrix=POSES['oblique'], scale=0.8, first_layer_mm=0.2),
               lambda: sc.rotated_report(path, POSES['quarter-turn-x'], first_layer_mm=0.2),
               lambda: sc._volume_below(path, 3.0),
               lambda: sc._mesh_volume(path),
               lambda: sc.source_extent(path)):
        oracle, fast = _both(fn)
        assert oracle[0] == 'returned'
        assert fast == oracle


# ------------------------------------------------------ generated documents

def _box(x0, y0, z0, x1, y1, z1):
    """Vertex and triangle attribute tuples for an outward-wound box."""
    verts = [(x, y, z) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)]
    tris = [(0, 1, 2), (1, 3, 2), (4, 6, 5), (5, 6, 7), (0, 4, 1), (1, 4, 5),
            (2, 3, 6), (3, 7, 6), (0, 2, 4), (2, 6, 4), (1, 5, 3), (3, 5, 7)]
    return verts, tris


def _mesh(verts, tris, extra=''):
    v = ''.join(f'\n     <vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t = ''.join(f'\n     <triangle v1="{a}" v2="{b}" v3="{c}"{extra}/>' for a, b, c in tris)
    return f'<mesh>\n    <vertices>{v}\n    </vertices>\n    <triangles>{t}\n    </triangles>\n   </mesh>'


def _document():
    """A slab on the plate, a plate 0.5 mm over it (a low-clearance finding),
    a named support, and a component assembly placed by a mirroring item."""
    slab = _mesh(*_box(0, 0, 0, 60, 40, 2))
    lid = _mesh(*_box(10, 5, 2.5, 50, 35, 4.5), extra=' paint_color="4C" slic3rpe:mmu_segmentation="8"')
    support = _mesh(*_box(30, 18, 0, 34, 22, 2.2))
    arm = _mesh(*_box(0, 0, 0.6, 30, 6, 2.6))
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US" xmlns="{CORE}" xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">
 <metadata name="Title">Edge &amp; cases</metadata>
 <resources>
  <object id="1" type="model" name="Slab">
   {slab}
  </object>
  <object id="2" type="model" name="Lid" pid="1" pindex="0">
   {lid}
  </object>
  <object id="3" type="model" name="support block">
   {support}
  </object>
  <object id="4" type="model" name="Arm">
   {arm}
  </object>
  <object id="5" type="model" name="Assembly">
   <components>
    <component objectid="4" transform="0 1 0 -1 0 0 0 0 1 10 0 0"/>
    <component objectid="4" transform="1 0 0 0 -1 0 0 0 1 0 50 0"/>
   </components>
  </object>
 </resources>
 <build>
  <item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 0"/>
  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 100 100 0"/>
  <item objectid="3" transform="1 0 0 0 1 0 0 0 1 100 100 0"/>
  <item objectid="5" transform="-1 0 0 0 1 0 0 0 1 60 20 0"/>
 </build>
</model>
'''


def _write(path, model, members=None):
    if isinstance(model, str):
        model = model.encode('utf-8')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', '<?xml version="1.0" encoding="UTF-8"?>\n<Types xmlns='
                    '"http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension='
                    '"model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
        zf.writestr('3D/3dmodel.model', model)
        for name, data in (members or {}).items():
            zf.writestr(name, data)
    return path


def _sub(old, new, count=1):
    def edit(doc):
        assert old in doc, old
        return doc.replace(old, new, count)
    return edit


def _prefix_core(doc):
    """Every core tag written with an ns0: prefix, as ElementTree writes it."""
    import re
    doc = doc.replace(f'xmlns="{CORE}"', f'xmlns:ns0="{CORE}"')
    return re.sub(r'<(/?)(model|metadata|resources|object|mesh|vertices|vertex|triangles|triangle|'
                  r'components|component|build|item)\b', r'<\1ns0:\2', doc)


FIRST_VERTEX = '<vertex x="0" y="0" z="0"/>'
FIRST_TRIANGLE = '<triangle v1="0" v2="1" v3="2"/>'
# (edit of the document, what the native reader must do with it)
VARIANTS = {
    'plain': (lambda d: d, 'served'),
    'crlf': (lambda d: d.replace('\n', '\r\n'), 'served'),
    'lone-cr': (lambda d: d.replace('\n', '\r'), 'served'),
    'utf8-bom': (lambda d: '\ufeff' + d, 'served'),
    'no-declaration': (lambda d: d.split('\n', 1)[1], 'served'),
    'declaration-single-quotes': (_sub('<?xml version="1.0" encoding="UTF-8"?>',
                                       "<?xml version='1.0' encoding='utf-8' standalone='yes'?>"), 'served'),
    'declaration-latin-1': (_sub('encoding="UTF-8"', 'encoding="ISO-8859-1"'), 'declined'),
    'comment-outside': (_sub(' <resources>', ' <!-- a comment --><resources>'), 'declined'),
    'comment-in-mesh': (_sub('<vertices>', '<vertices><!-- c -->'), 'declined'),
    'cdata': (_sub('Edge &amp; cases', '<![CDATA[Edge & cases]]>'), 'declined'),
    'processing-instruction': (_sub(' <resources>', ' <?pi data?><resources>'), 'declined'),
    'doctype': (_sub('<model ', '<!DOCTYPE model>\n<model '), 'declined'),
    'char-reference-in-vertex': (_sub(FIRST_VERTEX, '<vertex x="&#48;" y="0" z="0"/>'), 'declined'),
    'entity-in-triangle-paint': (_sub(' paint_color="4C"', ' paint_color="4&amp;C"'), 'declined'),
    'gt-and-quote-in-attribute': (_sub(' paint_color="4C"', ' paint_color=\'4>"C\''), 'served'),
    'xml-lang-attribute': (_sub(FIRST_VERTEX, '<vertex xml:lang="en" x="0" y="0" z="0"/>'), 'served'),
    'undeclared-attribute-prefix': (_sub(' paint_color="4C"', ' q:k="1"'), 'declined'),
    'duplicate-attribute': (_sub(FIRST_VERTEX, '<vertex x="0" y="0" z="0" x="1"/>'), 'declined'),
    'duplicate-expanded-attribute': (lambda d: d.replace(
        'xmlns:slic3rpe=', 'xmlns:other="http://schemas.slic3r.org/3mf/2017/06" xmlns:slic3rpe=').replace(
        ' slic3rpe:mmu_segmentation="8"', ' slic3rpe:k="1" other:k="2"', 1), 'declined'),
    'inner-xmlns-redeclaration': (_sub('<object id="2"', '<object xmlns:slic3rpe="urn:other" id="2"'),
                                  'declined'),
    'prefixed-core-tags': (_prefix_core, 'served'),
    'prefixed-core-inner-xmlns': (lambda d: _prefix_core(d).replace(
        '<ns0:build>', '<ns0:build xmlns:x="urn:x">'), 'declined'),
    'mismatched-prefixed-end-tag': (lambda d: _prefix_core(d).replace('</ns0:vertices>', '</vertices>', 1),
                                    'declined'),
    'number-forms': (lambda d: d.replace('x="60"', 'x="6E1"').replace('y="40"', 'y="40."')
                     .replace('z="2.5"', 'z="+2.500000000000000000000001"').replace('z="0"', 'z="-0"')
                     .replace('x="10"', 'x="1.e1"').replace('y="5"', 'y=".5e1"'), 'served'),
    'number-overflow': (_sub(FIRST_VERTEX, '<vertex x="0" y="0" z="-1e400"/>'), 'served'),
    'number-underscore': (_sub(FIRST_VERTEX, '<vertex x="0_0" y="0" z="0"/>'), 'declined'),
    'number-whitespace': (_sub(FIRST_VERTEX, '<vertex x=" 0" y="0\t" z="0"/>'), 'declined'),
    'number-unicode-digit': (_sub(FIRST_VERTEX, '<vertex x="\u0661" y="0" z="0"/>'), 'declined'),
    'number-nan': (_sub(FIRST_VERTEX, '<vertex x="nan" y="0" z="0"/>'), 'declined'),
    'number-not-a-number': (_sub(FIRST_VERTEX, '<vertex x="zero" y="0" z="0"/>'), 'declined'),
    'index-leading-zeros': (_sub(FIRST_TRIANGLE, '<triangle v1="000" v2="01" v3="2"/>'), 'served'),
    'index-plus-sign': (_sub(FIRST_TRIANGLE, '<triangle v1="+0" v2="1" v3="2"/>'), 'declined'),
    'index-negative': (_sub(FIRST_TRIANGLE, '<triangle v1="-8" v2="1" v3="2"/>'), 'declined'),
    'index-out-of-range': (_sub(FIRST_TRIANGLE, '<triangle v1="8" v2="1" v3="2"/>'), 'served'),
    'index-huge': (_sub(FIRST_TRIANGLE, '<triangle v1="99999999999999999999999" v2="1" v3="2"/>'),
                   'declined'),
    'missing-coordinate': (_sub(FIRST_VERTEX, '<vertex x="0" y="0"/>'), 'declined'),
    'missing-index': (_sub(FIRST_TRIANGLE, '<triangle v1="0" v2="1"/>'), 'declined'),
    'empty-mesh-tag': (_sub('<object id="4" type="model" name="Arm">',
                            '<object id="6" type="model"><mesh/></object><object id="4" type="model" name="Arm">'),
                       'declined'),
    'mesh-attribute': (_sub('<mesh>', '<mesh a="1">'), 'declined'),
    'extra-mesh-child': (_sub('</triangles>', '</triangles><beamlattice/>'), 'declined'),
    'text-in-mesh': (_sub('<vertices>', 'text<vertices>'), 'declined'),
    'vertex-with-end-tag': (_sub(FIRST_VERTEX, '<vertex x="0" y="0" z="0"></vertex>'), 'declined'),
    'empty-vertices-tag': (_sub('<object id="4" type="model" name="Arm">',
                                '<object id="6" type="model"><mesh><vertices/></mesh></object>'
                                '<object id="4" type="model" name="Arm">'), 'declined'),
    'two-vertex-blocks': (_sub('\n     <vertex x="0" y="40" z="0"/>',
                               '\n    </vertices><vertices><vertex x="0" y="40" z="0"/>'), 'served'),
    'no-triangles': (_sub('<object id="4" type="model" name="Arm">',
                          '<object id="6" type="model" name="Bare"><mesh><vertices><vertex x="1" y="2" z="3"/>'
                          '</vertices><triangles></triangles></mesh></object><object id="4" type="model" '
                          'name="Arm">'), 'served'),
    'non-ascii-paint-value': (_sub(' paint_color="4C"', ' paint_color="\u00e9"'), 'declined'),
    'non-ascii-object-name': (_sub('name="Lid"', 'name="Couvercle \u00e9t\u00e9"'), 'served'),
    'unit-inch': (_sub('unit="millimeter"', 'unit="inch"'), 'served'),
    'unresolved-component': (_sub('<component objectid="4" transform="1 0 0',
                                  '<component objectid="44" transform="1 0 0'), 'served'),
    'malformed-outside-mesh': (_sub('<build>', '<build><item objectid="1">'), 'served'),
    'malformed-inside-mesh': (_sub(FIRST_VERTEX, '<vertex x="0" y="0" z="0">'), 'declined'),
    'bad-transform': (_sub('transform="-1 0 0 0 1 0 0 0 1 60 20 0"', 'transform="-1 0 0"'), 'served'),
    'non-printable-item': (_sub('<item objectid="3" transform', '<item objectid="3" printable="0" transform'),
                           'served'),
}


@pytest.mark.filterwarnings('ignore:invalid value encountered:RuntimeWarning')
@pytest.mark.parametrize('variant', sorted(VARIANTS))
def test_generated_documents_match_the_oracle(native, tmp_path, variant):
    edit, expected = VARIANTS[variant]
    path = _write(tmp_path / f'{variant}.3mf', edit(_document()))
    oracle, fast = _both(lambda: sc.leaves(path))
    assert fast == oracle
    for first_layer in (None, 0.2):
        oracle, fast = _both(lambda first_layer=first_layer: sc.analyze(path, first_layer_mm=first_layer))
        assert fast == oracle
    with impl('auto'):
        served = _served(path, sn.native_reader)
    if expected == 'served':
        # Served, or the oracle's own error from the shared traversal.
        assert served == 'served' or served.startswith('raised'), served
    else:
        assert served == 'declined'


def test_the_plain_document_has_every_finding_the_variants_rely_on(tmp_path):
    with impl('python'):
        report = sc.analyze(_write(tmp_path / 'plain.3mf', _document()), first_layer_mm=0.2)
    assert {'INSUFFICIENT_SUPPORT_CLEARANCE', 'INEFFECTIVE_MODELED_SUPPORT'} <= set(sc.codes(report))
    names = [o['name'] for o in report['objects']]
    assert names.count('Arm') == 2 and 'support block' in names


def test_utf16_and_external_members_match_the_oracle(native, tmp_path):
    # A UTF-16 member always declines; an external model member (production
    # extension p:path) is served on its own.
    utf16 = _write(tmp_path / 'utf16.3mf', _document().replace('UTF-8', 'UTF-16').encode('utf-16'))
    external = _document().replace(
        f'xmlns="{CORE}"', f'xmlns="{CORE}" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'
    ).replace('<component objectid="4" transform="0 1 0', '<component p:path="/3D/Objects/arm.model" objectid="1" '
              'transform="0 1 0')
    arm = _mesh(*_box(0, 0, 0.6, 30, 6, 2.6))
    part = (f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="{CORE}"><resources>'
            f'<object id="1" type="model" name="Remote arm">{arm}</object></resources><build/></model>')
    ext = _write(tmp_path / 'external.3mf', external, {'3D/Objects/arm.model': part})
    for path, expected in ((utf16, 'declined'), (ext, 'served')):
        oracle, fast = _both(lambda path=path: sc.leaves(path))
        assert oracle[0] == 'returned' and fast == oracle
        oracle, fast = _both(lambda path=path: sc.analyze(path, first_layer_mm=0.2))
        assert fast == oracle
        with impl('auto'):
            assert _served(path, sn.native_reader) == expected
    with impl('python'):
        assert 'Remote arm' in {p['name'] for p in sc.leaves(ext)}


def test_mirrored_leaves_keep_outward_normals(native, tmp_path):
    path = _write(tmp_path / 'plain.3mf', _document())
    with impl('auto'):
        arms = [p for p in sc.leaves(path) if p['name'] == 'Arm']
    for arm in arms:
        t = arm['tris']
        volume = np.einsum('ij,ij->i', t[:, 0], np.cross(t[:, 1], t[:, 2])).sum() / 6.0
        assert volume == pytest.approx(30 * 6 * 2)


# ------------------------------------------------------------------ raster

def _random_tris(rng, n, spread, size):
    base = rng.uniform(-spread, spread, (n, 1, 3))
    tris = base + rng.uniform(-size, size, (n, 3, 3))
    tris[: n // 10, 2] = tris[: n // 10, 0]               # degenerate: a repeated corner
    tris[n // 10: n // 5, :, 0] = tris[n // 10: n // 5, :1, 0]  # vertical: one x for all corners
    return np.ascontiguousarray(tris)


@pytest.mark.parametrize('seed', range(6))
def test_raster_matches_the_numpy_oracle(native, seed):
    rng = np.random.default_rng(seed)
    tris = np.concatenate([_random_tris(rng, 400, 40.0, 0.4), _random_tris(rng, 200, 40.0, 6.0),
                           _random_tris(rng, 20, 30.0, 45.0)])
    rng.shuffle(tris)
    lo = np.array([-38.0, -41.5])
    for cell, w, h in ((0.5, 160, 150), (0.73, 110, 120), (1.0, 40, 90)):
        want = sc._raster_python(tris, lo, cell, w, h)
        with impl('auto'):
            got = sn.raster(tris, lo, cell, w, h)
            assert got is not None
            assert _canon(got) == _canon(want)
            assert _canon(sc._raster(tris, lo, cell, w, h)) == _canon(want)


@pytest.mark.filterwarnings('ignore:invalid value encountered:RuntimeWarning')
def test_raster_takes_the_oracle_outside_its_contract(native):
    tris = np.asarray(sn._SELF_TRIS, dtype=np.float64)
    lo, cell, w, h = np.asarray(sn._SELF_GRID[0]), *sn._SELF_GRID[1:]
    with impl('native'):
        assert sn.raster(tris, lo, cell, w, h) is not None
        for bad in (tris.astype(np.float32), np.where(tris == 2.5, np.nan, tris),
                    np.where(tris == 2.5, np.inf, tris), tris.reshape(-1, 9)):
            assert sn.raster(bad, lo, cell, w, h) is None
            if bad.ndim == 3:
                assert _canon(sc._raster(bad, lo, cell, w, h)) == _canon(sc._raster_python(bad, lo, cell, w, h))
        assert sn.raster(tris, lo, 1, w, h) is None
        assert sn.raster(tris, np.array([np.nan, 0.0]), cell, w, h) is None
        assert sn.raster(tris * 1e300, lo, cell, w, h) is None  # beyond exact cell indexing
        empty = np.zeros((0, 3, 3))
        assert _canon(sn.raster(empty, lo, cell, w, h)) == _canon(sc._raster_python(empty, lo, cell, w, h))
    assert sn.available()


# ------------------------------------------------------------- dispatcher

def test_recorded_goldens_are_the_oracles_answers():
    # The self-check's expected values must stay what the Python code computes.
    root = ET.fromstring(sn._SELF_MODEL)
    tables = []
    for mesh in (e for e in root.iter() if e.tag == f'{{{CORE}}}mesh'):
        verts = [float(v.get(k)) for v in mesh.iter(f'{{{CORE}}}vertex') for k in 'xyz']
        faces = [int(t.get(k)) for t in mesh.iter(f'{{{CORE}}}triangle') for k in ('v1', 'v2', 'v3')]
        tables.append((verts, faces))
    assert [(list(map(repr, v)), f) for v, f in tables] == [(list(map(repr, v)), f) for v, f in sn._SELF_TABLES]
    stripped = ET.fromstring(sn._SELF_STRUCTURE)
    for mesh in root.iter(f'{{{CORE}}}mesh'):
        mesh[:] = []
        mesh.text = None
    assert ET.tostring(stripped) == ET.tostring(root)
    tris = np.asarray(sn._SELF_TRIS, dtype=np.float64)
    lo, cell, w, h = np.asarray(sn._SELF_GRID[0]), *sn._SELF_GRID[1:]
    hits = sc._raster_python(tris, lo, cell, w, h)
    assert tuple(tuple(a.tolist()) for a in hits) == sn._SELF_RASTER
    assert len(set(sn._SELF_RASTER[2])) == 3 and sn._SELF_RASTER[2][0] != 0  # the bucket order is exercised


def test_kernel_version_handshake(native):
    assert native.SUPPORT_KERNEL_VERSION == sn.SUPPORT_KERNEL_VERSION
    with impl('auto'):
        assert sn.available()
        assert sn.leaf_readers() == [sn.native_reader, sn.tables_reader]


def _fake(monkeypatch, **attrs):
    real = _native_module()
    module = types.SimpleNamespace(**{name: getattr(real, name) for name in (
        'SUPPORT_KERNEL_VERSION', 'support_read_model', 'support_raster')} if real else {})
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, 'print_handy.core._bounds_native', module)
    import print_handy.core as core
    monkeypatch.setattr(core, '_bounds_native', module, raising=False)
    return module



@pytest.fixture
def plain(tmp_path):
    return _write(tmp_path / 'plain.3mf', _document())


def _oracle_report(path):
    with impl('python'):
        return _outcome(lambda: sc.analyze(path, first_layer_mm=0.2))


def test_wrong_version_falls_back_to_python(monkeypatch, plain):
    _fake(monkeypatch, SUPPORT_KERNEL_VERSION=999)
    want = _oracle_report(plain)
    with impl('auto'):
        assert not sn.available()
        assert sn.leaf_readers() == [sn.tables_reader]
        assert _outcome(lambda: sc.analyze(plain, first_layer_mm=0.2)) == want
    with impl('native'):
        with pytest.raises(sn.NativeRequired, match='required but unavailable'):
            sc.leaves(plain)
        with pytest.raises(sn.NativeRequired, match='required but unavailable'):
            sc.analyze(plain)


def test_missing_extension_is_an_error_only_under_native(monkeypatch, plain):
    _fake(monkeypatch, SUPPORT_KERNEL_VERSION=None)
    want = _oracle_report(plain)
    with impl('auto'):
        assert _outcome(lambda: sc.analyze(plain, first_layer_mm=0.2)) == want
    with impl('native'), pytest.raises(sn.NativeRequired):
        sc._raster(np.asarray(sn._SELF_TRIS, dtype=np.float64), np.zeros(2), 1.0, 6, 5)


def test_self_check_mismatch_falls_back(native, monkeypatch, plain):
    _fake(monkeypatch, support_raster=lambda *a: (b'', b'', b''))
    want = _oracle_report(plain)
    with impl('auto'):
        assert not sn.available()
        assert _outcome(lambda: sc.analyze(plain, first_layer_mm=0.2)) == want


def test_python_setting_never_imports(monkeypatch, plain):
    def boom(*args):
        raise AssertionError('the kernel must not run under python')
    _fake(monkeypatch, SUPPORT_KERNEL_VERSION=None, support_read_model=boom, support_raster=boom)
    with impl('python'):
        assert sn.leaf_readers() == []
        assert sn.raster(np.asarray(sn._SELF_TRIS, dtype=np.float64), np.zeros(2), 1.0, 6, 5) is None
        assert not sn.available()
        sc.analyze(plain, first_layer_mm=0.2)
    assert sn._module is None


def test_a_decline_keeps_the_kernel(native, tmp_path):
    declined = _write(tmp_path / 'comment.3mf', VARIANTS['comment-outside'][0](_document()))
    with impl('native'):
        assert _served(declined, sn.native_reader) == 'declined'
        sc.leaves(declined)  # a decline is the contract, never an error
        assert sn.available()


def test_reader_fault_falls_back_and_disables(native, monkeypatch, plain, caplog):
    calls = []
    real = native.support_read_model

    def flaky(model):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError('native support model reader panicked')
        return real(model)
    _fake(monkeypatch, support_read_model=flaky)
    want = _oracle_report(plain)
    with impl('auto'):
        assert sn.available()  # the self-check is the first call
        assert _outcome(lambda: sc.analyze(plain, first_layer_mm=0.2)) == want
        assert not sn.available()
    assert 'native support kernel failed' in caplog.text
    calls.clear()
    with impl('native'):
        assert sn.available()
        with pytest.raises(sn.NativeRequired, match='required but failed'):
            sc.leaves(plain)


def test_raster_fault_falls_back_and_disables(native, monkeypatch, plain, caplog):
    calls = []
    real = native.support_raster

    def flaky(*args):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError('native support raster panicked')
        return real(*args)
    _fake(monkeypatch, support_raster=flaky)
    want = _oracle_report(plain)
    with impl('auto'):
        assert _outcome(lambda: sc.analyze(plain, first_layer_mm=0.2)) == want
        assert not sn.available()
    assert 'native support raster failed' in caplog.text
    calls.clear()
    with impl('native'), pytest.raises(sn.NativeRequired, match='required but failed'):
        sc.analyze(plain, first_layer_mm=0.2)


def test_a_wrong_mesh_count_declines(native, monkeypatch, plain):
    # A reader answer that does not line up with the structure is never used.
    real = native.support_read_model

    def short(model):
        result = real(model)
        if result is None or model == sn._SELF_MODEL:
            return result
        return result[0], result[1][:-1]
    _fake(monkeypatch, support_read_model=short)
    want = _oracle_report(plain)
    with impl('auto'):
        assert _served(plain, sn.native_reader) == 'declined'
        assert _outcome(lambda: sc.analyze(plain, first_layer_mm=0.2)) == want
        assert sn.available()
