"""make_model.py (#2147): the synthetic painted model keeps the structure that sends the real file down the slow path."""
import re
import zipfile

import pytest

from tests.corpus.large_painted import make_model

BAMBU_MEMBERS = {'[Content_Types].xml', '_rels/.rels', '3D/3dmodel.model', 'Metadata/model_settings.config',
                 'Metadata/project_settings.config', 'Metadata/slice_info.config',
                 'Metadata/filament_sequence.json', 'Metadata/plate_1.json'}


def _model(tmp_path, name='painted.3mf'):
    path = tmp_path / name
    stats = make_model.build(path, size='small')
    return path, stats, zipfile.ZipFile(path).read('3D/3dmodel.model')


def test_model_keeps_bambu_line_endings_and_double_escaped_description(tmp_path):
    _, _, data = _model(tmp_path)
    assert b'\r\n' in data
    assert b'<metadata name="Description">&amp;lt;p&amp;gt;' in data
    assert b'<metadata name="Application">BambuStudio-02.07.01.62</metadata>' in data
    assert b'xmlns:BambuStudio=' in data and b'printable="1"' in data


def test_the_entity_is_in_metadata_and_never_in_a_mesh(tmp_path):
    """The real file's '&' sat in the Description, outside every mesh: the shape the gate must time.

    Before #2150 that one '&' made every fast mesh reader decline the model; after it, the mesh
    readers keep their fast path. Either way the gate times whatever the current code does with it.
    """
    _, _, data = _model(tmp_path)
    assert b'&' in data
    meshes = re.findall(rb'<mesh>.*?</mesh>', data, re.S)
    assert meshes and not any(b'&' in mesh for mesh in meshes)


def test_most_triangles_are_painted_across_four_codes(tmp_path):
    _, stats, data = _model(tmp_path)
    codes = re.findall(rb'paint_color="([0-9A-F]+)"', data)
    triangles = data.count(b'<triangle ')
    assert set(codes) == {b'4', b'8', b'0C', b'1C'}
    assert len(codes) / triangles >= 0.5
    assert stats['painted'] == len(codes) and stats['triangles'] == triangles


def test_triangle_counts_and_size(tmp_path):
    _, stats, _ = _model(tmp_path)
    assert stats['triangles'] == make_model.triangle_count('small') == 5120
    assert 750_000 <= make_model.triangle_count('full') <= 850_000
    width, depth, height = stats['size_mm']
    assert 60 <= width <= 80 and 60 <= depth <= 80 and height < 200  # fits a 220 mm AD5X and a 270 mm U1 bed


def test_output_is_byte_identical_across_runs(tmp_path):
    first, _, _ = _model(tmp_path, 'a.3mf')
    second, _, _ = _model(tmp_path, 'b.3mf')
    assert first.read_bytes() == second.read_bytes()


def test_bambu_config_members_are_present(tmp_path):
    path, _, _ = _model(tmp_path)
    archive = zipfile.ZipFile(path)
    assert set(archive.namelist()) == BAMBU_MEMBERS
    assert all(info.compress_type == zipfile.ZIP_DEFLATED for info in archive.infolist())
    settings = archive.read('Metadata/model_settings.config')
    assert b'<part id="1" subtype="normal_part">' in settings and b'plater_id" value="1"' in settings
    assert b'X-BBL-Client-Type" value="slicer"' in archive.read('Metadata/slice_info.config')


def test_print_handy_reads_four_painted_states(tmp_path):
    from print_handy.core import painted_geometry
    path, stats, _ = _model(tmp_path)
    census = painted_geometry.paint_census(path)
    assert set(census) == {'2'}
    states = census['2']['states']
    assert set(states) == {1, 2, 3, 4}
    assert sum(states.values()) == stats['painted']
    assert census['2']['unpainted'] == stats['triangles'] - stats['painted']


def test_the_floating_bar_is_one_closed_unpainted_part_clear_of_the_tori(tmp_path):
    """#2230: the bar is what makes the gate's flagged job need supports, so it must float and touch nothing."""
    path = tmp_path / 'flagged.3mf'
    stats = make_model.build(path, 'small', floating_bar=True)
    data = zipfile.ZipFile(path).read('3D/3dmodel.model')
    vertices = [tuple(map(float, v)) for v in re.findall(rb'<vertex x="([^"]+)" y="([^"]+)" z="([^"]+)"', data)]
    triangles = [tuple(map(int, t)) for t in re.findall(rb'<triangle v1="(\d+)" v2="(\d+)" v3="(\d+)"', data)]
    assert stats['triangles'] == len(triangles) == 5120 + 12
    base = len(vertices) - 8
    bar = [t for t in triangles if min(t) >= base]
    assert len(bar) == 12 and all(max(t) < base for t in triangles if t not in bar)
    edges = [e for a, b, c in bar for e in ((a, b), (b, c), (c, a))]
    assert len(set(edges)) == 36 and all((b, a) in edges for a, b in edges)  # closed, consistently wound
    volume = sum(x1 * (y2 * z3 - y3 * z2) - y1 * (x2 * z3 - x3 * z2) + z1 * (x2 * y3 - x3 * y2)
                 for (x1, y1, z1), (x2, y2, z2), (x3, y3, z3) in ([vertices[n] for n in t] for t in bar)) / 6
    assert volume == pytest.approx(16 * 3 * 3)  # outward normals
    assert min(z for _, _, z in vertices[base:]) + make_model.TUBE_B == pytest.approx(10.0)
    outer = make_model.MAJOR_R + make_model.TUBE_A
    for x, y, _ in vertices[base:]:
        assert all(((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 > outer + 2 for cx, cy in make_model.CENTERS)


def test_each_authored_plate_holds_its_own_painted_object(tmp_path):
    from print_handy.core import source_colors
    path = tmp_path / 'plates.3mf'
    stats = make_model.build(path, 'small', plates=2)
    assert stats['plates'] == 2
    archive = zipfile.ZipFile(path)
    assert set(archive.namelist()) == BAMBU_MEMBERS | {'Metadata/plate_2.json'}
    assert archive.read('3D/3dmodel.model').count(b'<mesh>') == 2
    manifest = source_colors.inventory(path)
    assert manifest['painted'] and set(manifest['plate_usage']) == {'1', '2'}


@pytest.mark.parametrize('plates', [0, -1, True, 1.5, '2'])
def test_a_bad_plate_count_is_refused(tmp_path, plates):
    with pytest.raises(ValueError, match='plates must be an integer'):
        make_model.build(tmp_path / 'bad.3mf', 'small', plates=plates)
