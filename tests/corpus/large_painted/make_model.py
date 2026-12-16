"""Generate a large, triangle-painted, 4-color Bambu Studio 3MF for the slice budget gate (#2147).

The file mirrors the *structure* of a real MakerWorld project that regressed slicing time (one
single-part object of about 800k triangles, written by BambuStudio 02.07.01.62); none of that
model's content is used. What it reproduces, because each one changes which code path runs:

- Members: [Content_Types].xml, _rels/.rels, 3D/3dmodel.model and the Bambu Metadata/ configs
  (model_settings, project_settings, slice_info, filament_sequence, plate_1.json).
- 3D/3dmodel.model: Bambu header metadata including a Description that carries the double
  escaped HTML Bambu writes (``&amp;lt;p&amp;gt;``). That ``&`` (outside every mesh) once made
  every fast mesh reader decline the whole member (#2147); the gate keeps it so a return of
  that decline shows up as a budget breach.
- Line endings: CRLF on most lines, with a deterministic bare LF on every seventh line, the
  way Bambu's writer mixes them.
- Object 1 holds the mesh, object 2 is a component wrapper, the build item places object 2 on
  the bed with ``printable="1"``.
- Paint: ``paint_color`` on 60% of the triangles across four states with the real
  TriangleSelector encoding (print_handy/core/painted_geometry.py): state 1..2 -> ``4``/``8``,
  state 3..4 -> ``0C``/``1C``. The real file carried no paint; painting makes the synthetic
  model the harder case (every painted triangle goes through the paint decode and remap).

The mesh is four disjoint closed tori with an elliptical tube (2 x 2 grid, 70 x 70 x 36 mm),
so it fits a 220 mm AD5X bed and a 270 mm U1 bed. ``--size full`` is 800,000 triangles;
``--size small`` (5,120) is for unit tests; an integer N uses N major segments.

Stdlib only and deterministic: fixed ZIP timestamps, sorted members, ZIP_DEFLATED. The file is
generated at test or CI time and never committed.

    python -m tests.corpus.large_painted.make_model OUT.3mf [--size full|small|N]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import zipfile
from pathlib import Path

TITLE = 'Synthetic painted torus set'
APPLICATION = 'BambuStudio-02.07.01.62'
STAMP = (2026, 1, 1, 0, 0, 0)
SIZES = {'small': (40, 16), 'full': (500, 200)}  # (major segments, minor segments) per torus
MAJOR_R, TUBE_A, TUBE_B = 12.0, 5.0, 18.0  # ring radius; tube half-width (XY) and half-height (Z)
CENTERS = ((-18.0, -18.0), (18.0, -18.0), (-18.0, 18.0), (18.0, 18.0))
PAINT_CODES = ('4', '8', '0C', '1C')  # states 1, 2, 3, 4 (one per height band, bottom up)
PAINTED_FRACTION = 0.6
PALETTE = ('#FFFFFF', '#000000', '#FF0000', '#0000FF')  # source filaments 1..4
BED_CENTER = 128.0  # the authored printer's (256 mm) bed center


def segments(size):
    """(major, minor) segment counts for 'small', 'full' or an integer major count."""
    if size in SIZES:
        return SIZES[size]
    major = int(size)
    if major < 3:
        raise ValueError(f'size must be small, full or an integer >= 3, got {size!r}')
    return major, max(3, major * 2 // 5)


def triangle_count(size):
    major, minor = segments(size)
    return len(CENTERS) * 2 * major * minor


def _newline(n):
    """Mostly CRLF, a bare LF on every seventh line: Bambu's writer mixes the two."""
    return '\n' if n % 7 == 6 else '\r\n'


def _join(lines):
    return ''.join(line + _newline(n) for n, line in enumerate(lines)).encode('utf-8')


def model_xml(size):
    """3D/3dmodel.model bytes and stats for one size."""
    major, minor = segments(size)
    tau = 2 * math.pi
    cos_v = [math.cos(tau * j / minor) for j in range(minor)]
    sin_v = [math.sin(tau * j / minor) for j in range(minor)]
    cut = math.ceil(minor * PAINTED_FRACTION)
    # Paint the lowest `cut` tube rows (by height) in len(PAINT_CODES) horizontal bands, the same on every
    # torus, so a layer carries one or two filaments. One color per torus put four on every layer; with the
    # AD5X prime-tower purge (Nopoop, ~424 mm3 per change) Orca grew the tower far past the 220 mm bed and
    # refused the slice as a WipeTower conflict on every tower position.
    by_height = sorted(range(minor), key=lambda j: (sin_v[j], j))
    band = {j: PAINT_CODES[rank * len(PAINT_CODES) // cut] for rank, j in enumerate(by_height[:cut])}
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
        ' xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">',
        f' <metadata name="Application">{APPLICATION}</metadata>',
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>',
        ' <metadata name="CreationDate">2026-01-01</metadata>',
        f' <metadata name="Description">&amp;lt;p&amp;gt;{TITLE}&amp;lt;/p&amp;gt;</metadata>',
        ' <metadata name="Designer">Print Handy test corpus</metadata>',
        ' <metadata name="License">CC0</metadata>',
        ' <metadata name="ModificationDate">2026-01-01</metadata>',
        f' <metadata name="Title">{TITLE}</metadata>',
        ' <resources>',
        '  <object id="1" type="model">',
        '   <mesh>',
        '    <vertices>',
    ]
    for cx, cy in CENTERS:
        for i in range(major):
            u = tau * i / major
            cu, su = math.cos(u), math.sin(u)
            for j in range(minor):
                r = MAJOR_R + TUBE_A * cos_v[j]
                lines.append(f'     <vertex x="{cx + r * cu:.9g}" y="{cy + r * su:.9g}" z="{TUBE_B * sin_v[j]:.9g}" />')
    lines += ['    </vertices>', '    <triangles>']
    painted = 0
    for k in range(len(CENTERS)):
        base = k * major * minor
        for i in range(major):
            row, nxt = base + i * minor, base + ((i + 1) % major) * minor
            for j in range(minor):
                j1 = (j + 1) % minor
                a, b, c, d = row + j, nxt + j, nxt + j1, row + j1
                attr = f' paint_color="{band[j]}"' if j in band else ''
                lines.append(f'     <triangle v1="{a}" v2="{b}" v3="{c}"{attr} />')
                lines.append(f'     <triangle v1="{a}" v2="{c}" v3="{d}"{attr} />')
                if attr:
                    painted += 2
    lines += ['    </triangles>', '   </mesh>', '  </object>',
              '  <object id="2" type="model">', '   <components>',
              '    <component objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0" />',
              '   </components>', '  </object>', ' </resources>', ' <build>',
              f'  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 {BED_CENTER:g} {BED_CENTER:g} {TUBE_B:g}"'
              ' printable="1" />',
              ' </build>', '</model>']
    total = triangle_count(size)
    extent = 2 * (abs(CENTERS[0][0]) + MAJOR_R + TUBE_A)
    stats = {'triangles': total, 'painted': painted, 'painted_share': round(painted / total, 4),
             'codes': list(PAINT_CODES), 'size_mm': [extent, extent, 2 * TUBE_B]}
    return _join(lines), stats


def _model_settings(faces):
    name = TITLE
    return '\n'.join([
        '<?xml version="1.0" encoding="UTF-8"?>', '<config>', '  <object id="2">',
        f'    <metadata key="name" value="{name}"/>', '    <metadata key="extruder" value="1"/>',
        f'    <metadata face_count="{faces}"/>', '    <part id="1" subtype="normal_part">',
        f'      <metadata key="name" value="{name}"/>',
        '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>',
        '      <metadata key="source_file" value="painted_torus_set.3mf"/>',
        '      <metadata key="source_object_id" value="0"/>', '      <metadata key="source_volume_id" value="0"/>',
        '      <metadata key="source_offset_x" value="0"/>', '      <metadata key="source_offset_y" value="0"/>',
        f'      <metadata key="source_offset_z" value="{TUBE_B:g}"/>',
        f'      <mesh_stat face_count="{faces}" edges_fixed="0" degenerate_facets="0" facets_removed="0"'
        ' facets_reversed="0" backwards_edges="0"/>',
        '    </part>', '  </object>', '  <plate>', '    <metadata key="plater_id" value="1"/>',
        '    <metadata key="plater_name" value=""/>', '    <metadata key="locked" value="false"/>',
        '    <metadata key="filament_map_mode" value="Auto For Flush"/>',
        '    <metadata key="filament_maps" value="1 1 1 1"/>', '    <model_instance>',
        '      <metadata key="object_id" value="2"/>', '      <metadata key="instance_id" value="0"/>',
        '      <metadata key="identify_id" value="100"/>', '    </model_instance>', '  </plate>',
        '  <assemble>',
        f'   <assemble_item object_id="2" instance_id="0" transform="1 0 0 0 1 0 0 0 1 0 0 {TUBE_B:g}"'
        ' offset="0 0 0" />',
        '  </assemble>', '</config>', ''])


def _project_settings():
    """Minimal, plausible Bambu project settings: four PLA filaments, supports off."""
    return json.dumps({
        'name': 'project_settings', 'from': 'project', 'version': '02.07.01.62',
        'printer_model': 'Bambu Lab X1 Carbon', 'printer_settings_id': 'Bambu Lab X1 Carbon 0.4 nozzle',
        'print_settings_id': '0.20mm Standard @BBL X1C', 'nozzle_diameter': ['0.4'],
        'printable_area': ['0x0', '256x0', '256x256', '0x256'], 'printable_height': '250',
        'curr_bed_type': 'Textured PEI Plate', 'layer_height': '0.2', 'initial_layer_print_height': '0.2',
        'wall_loops': '2', 'sparse_infill_density': '15%', 'enable_support': '0', 'enable_prime_tower': '1',
        'filament_colour': list(PALETTE), 'filament_type': ['PLA'] * 4,
        'filament_settings_id': ['Bambu PLA Basic @BBL X1C'] * 4,
    }, indent=4)


def members(size):
    """{member name: bytes} of the package, and the stats."""
    model, stats = model_xml(size)
    half = stats['size_mm'][0] / 2
    bbox = [BED_CENTER - half, BED_CENTER - half, BED_CENTER + half, BED_CENTER + half]
    plate = {'bbox_all': bbox, 'bbox_objects': [{'area': round((2 * half) ** 2, 1), 'bbox': bbox, 'id': 100,
                                                 'layer_height': 0.2, 'name': TITLE}],
             'bed_type': 'textured_plate', 'filament_colors': list(PALETTE), 'filament_ids': [],
             'first_extruder': 1, 'is_seq_print': False, 'nozzle_diameter': 0.4, 'version': 2}
    out = {
        '[Content_Types].xml': '\n'.join([
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
            ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
            ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>',
            ' <Default Extension="png" ContentType="image/png"/>',
            ' <Default Extension="gcode" ContentType="text/x.gcode"/>', '</Types>', '']).encode(),
        '_rels/.rels': '\n'.join([
            "<?xml version='1.0' encoding='UTF-8'?>",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
            ' <Relationship Target="/3D/3dmodel.model" Id="rel-1"'
            ' Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" />',
            '</Relationships>', '']).encode(),
        '3D/3dmodel.model': model,
        'Metadata/model_settings.config': _model_settings(stats['triangles']).encode(),
        'Metadata/project_settings.config': _project_settings().encode(),
        'Metadata/slice_info.config': '\n'.join([
            '<?xml version="1.0" encoding="UTF-8"?>', '<config>', '  <header>',
            '    <header_item key="X-BBL-Client-Type" value="slicer"/>',
            '    <header_item key="X-BBL-Client-Version" value="02.07.01.62"/>', '  </header>', '</config>',
            '']).encode(),
        'Metadata/filament_sequence.json': b'{"plate_1":{"nozzle_sequence":[],"optimal_assignment":[],"sequence":[]}}',
        'Metadata/plate_1.json': json.dumps(plate, separators=(',', ':')).encode(),
    }
    return out, stats


def build(path, size='full'):
    """Write the 3MF to path; return its stats (triangles, painted share, codes, size_mm, bytes, seconds)."""
    started = time.monotonic()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data, stats = members(size)
    with zipfile.ZipFile(target, 'w') as archive:
        for name in sorted(data):
            info = zipfile.ZipInfo(name, STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            archive.writestr(info, data[name], compresslevel=6)
    stats['bytes'] = target.stat().st_size
    stats['seconds'] = round(time.monotonic() - started, 2)
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('out', help='3MF to write')
    ap.add_argument('--size', default='full', help='full (800k triangles), small (5,120) or an integer major count')
    args = ap.parse_args(argv)
    stats = build(args.out, args.size)
    print(json.dumps(stats))
    return 0


if __name__ == '__main__':
    sys.exit(main())
