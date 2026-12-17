"""Fast and ElementTree readers write bit-identical volume plates (#2161)."""
import math
import random
import zipfile

import pytest

from print_handy.core import color_geometry, mesh_fast

NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
PROD = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06'


def _random_matrix(rng):
    # Non-round invertible 3MF transform (positive determinant).
    return (
        1.0 + rng.uniform(-0.25, 0.25), rng.uniform(-0.25, 0.25), rng.uniform(-0.25, 0.25),
        rng.uniform(-0.25, 0.25), 1.0 + rng.uniform(-0.25, 0.25), rng.uniform(-0.25, 0.25),
        rng.uniform(-0.25, 0.25), rng.uniform(-0.25, 0.25), 1.0 + rng.uniform(-0.25, 0.25),
        rng.uniform(-50.0, 50.0), rng.uniform(-50.0, 50.0), rng.uniform(-50.0, 50.0),
    )


def _fmt_matrix(values):
    return ' '.join(repr(v) for v in values)


def _write_random_3mf(path, *, component=False, seed=2161):
    rng = random.Random(seed)
    verts = [(rng.uniform(-50.0, 50.0), rng.uniform(-50.0, 50.0), rng.uniform(-50.0, 50.0)) for _ in range(300)]
    tris = [(0, i, i + 1) for i in range(1, len(verts) - 1)]
    vx = '\n'.join(f'     <vertex x="{x!r}" y="{y!r}" z="{z!r}"/>' for x, y, z in verts)
    tx = '\n'.join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    item_tf = _fmt_matrix(_random_matrix(rng))
    with zipfile.ZipFile(path, 'w') as archive:
        if not component:
            xml = (
                f'<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<model unit="millimeter" xmlns="{NS}">\n'
                f' <resources>\n'
                f'  <object id="1" type="model" name="mesh">\n'
                f'   <mesh>\n'
                f'    <vertices>\n{vx}\n    </vertices>\n'
                f'    <triangles>\n{tx}\n    </triangles>\n'
                f'   </mesh>\n'
                f'  </object>\n'
                f' </resources>\n'
                f' <build><item objectid="1" transform="{item_tf}"/></build>\n'
                f'</model>\n'
            )
            archive.writestr('3D/3dmodel.model', xml)
        else:
            comp_tf = _fmt_matrix(_random_matrix(rng))
            obj_xml = (
                f'<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<model unit="millimeter" xmlns="{NS}">\n'
                f' <resources>\n'
                f'  <object id="1" type="model" name="mesh">\n'
                f'   <mesh>\n'
                f'    <vertices>\n{vx}\n    </vertices>\n'
                f'    <triangles>\n{tx}\n    </triangles>\n'
                f'   </mesh>\n'
                f'  </object>\n'
                f' </resources>\n'
                f' <build/>\n'
                f'</model>\n'
            )
            root_xml = (
                f'<?xml version="1.0" encoding="UTF-8"?>\n'
                f'<model unit="millimeter" xmlns="{NS}" xmlns:p="{PROD}">\n'
                f' <resources>\n'
                f'  <object id="2" type="model" name="mesh">\n'
                f'   <components><component p:path="/3D/Objects/object_1.model" objectid="1" '
                f'transform="{comp_tf}"/></components>\n'
                f'  </object>\n'
                f' </resources>\n'
                f' <build><item objectid="2" transform="{item_tf}"/></build>\n'
                f'</model>\n'
            )
            settings_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<config>'
                '<object id="2"><metadata key="name" value="mesh"/><metadata key="extruder" value="1"/>'
                '<part id="1" subtype="normal_part"><metadata key="name" value="mesh"/>'
                '<metadata key="extruder" value="1"/></part></object>'
                '<plate><metadata key="plater_id" value="1"/>'
                '<model_instance><metadata key="object_id" value="2"/>'
                '<metadata key="instance_id" value="0"/></model_instance></plate>'
                '</config>'
            )
            archive.writestr('3D/3dmodel.model', root_xml)
            archive.writestr('3D/Objects/object_1.model', obj_xml)
            archive.writestr('Metadata/model_settings.config', settings_xml)
    mesh_fast._TABLE_CACHE.clear()
    return path


@pytest.mark.parametrize('component', [False, True])
def test_export_volume_plate_fast_and_et_readers_write_identical_bytes(tmp_path, monkeypatch, component):
    src = _write_random_3mf(tmp_path / 'src.3mf', component=component)
    c, s = math.cos(0.7), math.sin(0.7)
    rotation = [c, -s, 0.0, s, c, 0.0, 0.0, 0.0, 1.0]

    seen_tables = []
    real_archive_tables = mesh_fast.archive_tables

    def spy_archive_tables(archive, name):
        struct_bytes, tables = real_archive_tables(archive, name)
        if tables is not None:
            seen_tables.append((name, list(tables)))
        return struct_bytes, tables

    monkeypatch.setattr(mesh_fast, 'archive_tables', spy_archive_tables)
    out_fast = tmp_path / 'fast.3mf'
    color_geometry.export_volume_plate(src, out_fast, rotation=rotation, scale=1.5, bed=(256, 256))
    assert seen_tables, 'fast reader path was not taken'

    monkeypatch.setattr(mesh_fast, 'archive_tables', lambda z, n: (z.read(n), None))
    out_slow = tmp_path / 'slow.3mf'
    color_geometry.export_volume_plate(src, out_slow, rotation=rotation, scale=1.5, bed=(256, 256))

    with zipfile.ZipFile(out_fast) as a, zipfile.ZipFile(out_slow) as b:
        assert a.read('3D/3dmodel.model') == b.read('3D/3dmodel.model')
