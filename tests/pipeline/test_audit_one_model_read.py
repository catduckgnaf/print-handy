"""One audit unpacks a large 3MF model member once for the color inventory, not three times.

The paint check, the part list and the mesh tables each opened and unpacked
3D/3dmodel.model again. They now use one read, held only inside the inventory's
decode scope. The audit's own text counts and check_source keep their own reads.
"""
import collections
import re
import xml.etree.ElementTree as ET
import zipfile

import pytest

from print_handy.core import mesh_fast, orca_adapter, painted_geometry, source_colors
from print_handy.jobs import audit as jobs_audit
from tests.corpus.large_painted import make_model

MODEL = '3D/3dmodel.model'


def _source(path, kind):
    make_model.build(path, size='small')
    if kind == 'painted':
        return path
    with zipfile.ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members[MODEL] = re.sub(rb' paint_color="[0-9A-F]+"', b'', members[MODEL])
    if kind == 'no_settings':  # also takes the face color check, one more pass over the model
        members = {name: data for name, data in members.items() if not name.startswith('Metadata/')}
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


@pytest.fixture
def opens(monkeypatch):
    """How often each archive member is opened, with every member streamed like a large one."""
    monkeypatch.setattr(mesh_fast, '_ARCHIVE_READ_MAX_BYTES', 0)
    mesh_fast._TABLE_CACHE.clear()
    orca_adapter._TRIANGLE_CACHE.clear()
    counts = collections.Counter()
    real = zipfile.ZipFile.open

    def counted(self, name, mode='r', *args, **kwargs):
        if mode == 'r':
            counts[getattr(name, 'filename', name)] += 1
        return real(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'open', counted)
    yield counts
    mesh_fast._TABLE_CACHE.clear()
    orca_adapter._TRIANGLE_CACHE.clear()


@pytest.mark.parametrize('kind', ['painted', 'unpainted', 'no_settings'])
def test_the_inventory_unpacks_the_model_once(tmp_path, opens, kind):
    path = _source(tmp_path / 'model.3mf', kind)
    opens.clear()
    sha = jobs_audit.file_sha256(path)
    report = jobs_audit.audit(path, checked_sha256=sha)
    # One read for the audit's text counts, one for the whole inventory.
    assert opens[MODEL] == 2
    assert report['color_manifest']['painted'] is (kind == 'painted')
    if kind != 'no_settings':  # part sizes need the mesh tables; without settings none are measured
        assert all(part.get('bounds_mm') for part in report['color_manifest']['parts'])
    assert report['mesh_audit']['triangles'] == make_model.triangle_count('small')


def test_a_damaged_later_member_keeps_its_place_in_the_error_order(tmp_path):
    """The paint check stops at the first paint, so damage after it is not the first error."""
    path = tmp_path / 'damaged.3mf'
    late = b'<model><triangle paint_color="4"/>' + b' ' * (3 << 20) + b'LAST'
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_STORED) as archive:
        archive.writestr(MODEL, b'<model><resources>')
        archive.writestr('3D/Objects/late.model', late)
    path.write_bytes(path.read_bytes().replace(b'LAST', b'lost'))
    with zipfile.ZipFile(path) as archive, pytest.raises(zipfile.BadZipFile):
        archive.read('3D/Objects/late.model')
    with pytest.raises(ET.ParseError):
        source_colors._inventory(path)


def test_held_bytes_are_not_used_for_a_rewritten_file(tmp_path, opens):
    path = _source(tmp_path / 'model.3mf', 'painted')
    with painted_geometry.decode_scope():
        with zipfile.ZipFile(path) as archive:
            painted_geometry.read_member(archive, MODEL)
        make_model.build(path, size=60)
        with zipfile.ZipFile(path) as archive:
            assert painted_geometry.held_member(archive, MODEL) is None
            _structure, tables = mesh_fast.archive_tables(archive, MODEL)
    assert sum(len(table) for table in tables.values()) == make_model.triangle_count(60)
