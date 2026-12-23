"""#2230 (#2165): the merge plan reads a large model's structure and arrays, never an element per vertex."""
import json
import random
import xml.etree.ElementTree as ET
import zipfile

import pytest

from print_handy.core import color_geometry, mesh_fast, plate_merge, source_colors
from print_handy.jobs import slice as jobs_slice
from tests.corpus.large_painted import make_model

CORE = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'


@pytest.fixture(autouse=True)
def no_kept_models(monkeypatch):
    monkeypatch.setattr(color_geometry, '_MODEL_CACHE', {})


def _reference_bounds(path, oid, fit=None):
    """The per-vertex element walk the arrays replace, for one object placed through one component."""
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read('3D/3dmodel.model'))
    objects = {n.get('id'): n for n in root.iter() if n.tag.split('}')[-1] == 'object'}
    item = next(n for n in root.iter() if n.tag.split('}')[-1] == 'item' and n.get('objectid') == oid)
    world = color_geometry._matrix(item)
    world = color_geometry._compose(fit, world) if fit else world
    points = []
    for comp in (n for n in objects[oid].iter() if n.tag.split('}')[-1] == 'component'):
        matrix = color_geometry._compose(world, color_geometry._matrix(comp))
        points += [color_geometry._apply(matrix, tuple(float(v.get(a)) for a in 'xyz'))
                   for v in objects[comp.get('objectid')].iter() if v.tag.split('}')[-1] == 'vertex']
    return points, [(min(p[a] for p in points), max(p[a] for p in points)) for a in range(3)]


def _package(path, comment=''):
    """Two meshes under one wrapper object, awkward coordinates and transforms."""
    rng = random.Random(2230)
    row = lambda: ' '.join(repr(rng.uniform(-3, 3)) for _ in range(12))
    meshes = ''
    for oid in (1, 2):
        verts = ''.join(f'<vertex x="{rng.uniform(-90, 90)!r}" y="{rng.choice(["-0.0", "0", "1e-7", "33.3"])}" '
                        f'z="{rng.uniform(0, 1e5)!r}"/>' for _ in range(40))
        meshes += (f'<object id="{oid}" type="model"><mesh><vertices>{verts}</vertices><triangles>'
                   f'<triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>')
    model = (f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xmlns="{CORE}">'
             f'<metadata name="Description">Lids &amp;amp; bases: print each separately</metadata>'
             f'<resources>{comment}{meshes}<object id="3" type="model"><components>'
             f'<component objectid="1" transform="{row()}"/><component objectid="2" transform="{row()}"/>'
             f'</components></object></resources><build><item objectid="3" transform="{row()}"/></build></model>')
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('3D/3dmodel.model', model)
    return path


@pytest.mark.parametrize('comment', ['', '<!-- a comment sends the member to the element reader -->'])
def test_points_and_bounds_equal_the_element_walk_bit_for_bit(tmp_path, comment):
    source = _package(tmp_path / 'm.3mf', comment)
    with zipfile.ZipFile(source) as archive:
        assert (mesh_fast.archive_tables(archive, '3D/3dmodel.model')[1] is None) is bool(comment)
        for fit in (None, color_geometry.fit_transform({'scale': 0.7, 'rotation': [0, -1, 0, 1, 0, 0, 0, 0, 1]})):
            points, bounds = _reference_bounds(source, '3', fit)
            assert [list(map(repr, p)) for p in color_geometry._world_points(archive, {'3'}, fit)] \
                == [list(map(repr, p)) for p in points]
            assert repr(color_geometry._world_bounds(archive, {'3'}, fit)) == repr([bounds])
    assert plate_merge.author_text(source) == 'Lids &amp; bases: print each separately'
    assert plate_merge.separate_hint(source) == 'print each separately'


def test_the_merge_plan_never_builds_an_element_per_vertex(tmp_path, monkeypatch):
    source = tmp_path / 'painted.3mf'
    make_model.build(source, 'small')
    manifest = source_colors.inventory(source)
    plates = jobs_slice.plate_manifest(source)['plates']
    parsed = []
    real = ET.fromstring
    monkeypatch.setattr(ET, 'fromstring', lambda text, *a, **k: parsed.append(text) or real(text, *a, **k))
    state = {'filament_slots': {str(n): {'material': 'PLA'} for n in range(1, 5)}, 'nozzle': {'diameter_mm': 0.4},
             'printer': 'Snapmaker U1', 'bed_mm': [270, 270], 'max_print_height_mm': 270}
    geometry = {'bed_mm': [270, 270, 270], 'merge_edge_margin_mm': 5.0, 'exclusions_mm': []}
    plan = plate_merge.plan(source, manifest, plates, {part['key']: 1 for part in manifest['parts']}, state,
                            capacity=4, multi_tool=True, geometry=geometry)
    assert plan['mode'] == 'merge', plan
    box = [v for low_high in plan['placed_bounds_mm']['2'] for v in low_high]
    assert box == pytest.approx([100, 170, 100, 170, 0, 36], abs=1e-3), json.dumps(plan, default=str)
    assert parsed  # the structure is still read
    assert not [text for text in parsed if b'<vertex' in (text if isinstance(text, bytes) else text.encode())]
