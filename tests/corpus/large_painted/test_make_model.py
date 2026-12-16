"""make_model.py (#2147): the synthetic painted model keeps the structure that sends the real file down the slow path."""
import re
import zipfile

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
