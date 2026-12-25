"""Generic atomic 3MF package remapping (#1110 criterion 4, Phase C).

Production caller (#1279): slice_route.export_per_part, which orca_adapter
slice_model calls for every per-part color job, slices the source project
remapped by remap_package when the job keeps the project and only renumbers
its filaments (the "remap" route), and keeps export_color_geometry for every
other job (the "rebuild" route); slice_route names the route each job takes.
The exporters in color_geometry write through write_package_atomically.

The geometry exporters in color_geometry rebuild or collapse a package for a
specific job. This module is the mapping-driven package remapper the Phase C
audit called for: given an explicit filament mapping {source extruder:
destination filament} (1-based both sides, a bijection onto a contiguous
1..M destination numbering), it rewrites *every* filament reference in the
package and nothing else:

- the project palette and every per-filament array are permuted by the
  mapping, and the flush (purge) matrix is permuted on both axes;
- support designations are remapped, and a designation whose filament the
  mapping removes falls back to 0 (the object's own filament) with the
  fallback named in the report — never a value past the new palette;
- object and part extruders in model_settings.config (and in a PrusaSlicer
  Slic3r_PE_model.config, with its object and volume role extruders);
- a PrusaSlicer Slic3r_PE.config (#1155): the mapping must cover its whole
  palette or the remap refuses; then every per-filament list (palette,
  temperatures, cooling, filament gcode and every filament_* option) is
  permuted, the role extruders (perimeter, infill, solid infill, support,
  support interface, wipe tower) are remapped, and the wiping-volumes
  matrix is permuted on both axes. Per-extruder printer lists (nozzle,
  retraction, offsets) stay with their physical extruder; one that differs
  between extruders is named as kept. The PrusaSlicer height members
  (custom G-code per print height, layer config ranges) are remapped too;
- triangle paint: paint_color states are remapped and mmu_segmentation
  states are translated to paint_color (see painted_geometry);
- per-layer tool changes (an unmapped one refuses, as in
  layer_gcode.remap), height-range extruder options and — when the
  caller supplies an object map — the object ids those ranges key on, and
  sliced usage filament ids in slice_info.config.

Object-id policy: a package remap NEVER renumbers object ids on its own.
Ids change only through the caller's explicit object_map, and every
object-keyed reference the remapper knows (height ranges, model settings,
plate instances) is translated with the same map. The rebuilt geometry
export is the one path that renumbers; it therefore refuses height ranges
rather than carrying them (see color_geometry.export_color_geometry).

Fail closed, by name, rather than guess:

- flush_volumes_vector: its layout semantics are not established in this
  repository (only "two entries per filament" in one synthetic fixture), so
  any remap that would have to permute it refuses and names the key. The
  identity mapping needs no permutation and passes it through untouched, and
  so does a vector whose entries are all equal (the slicer default, a run of
  140s): every reordering of it is the same list, whatever its layout (#1155).
- Metadata/filament_sequence.json under a non-identity mapping: what real
  packages store there beyond the embedded preset record is not established,
  and the preset record is provenance evidence about the *source*, so the
  remapper refuses rather than rewrite or silently drop it.
- Embedded plate G-code (Metadata/plate_N.gcode): bare G-code is never
  rewritten in this converter, and its tool commands would contradict the
  new numbering, so its presence refuses the remap.
- Any member with no classification (member_handling) refuses by name.
  Classified opaque members (thumbnails, relationship parts, vendor
  records, Auxiliaries/) carry no filament reference the repository knows
  and are preserved byte-for-byte.
- The standard Bambu Studio / OrcaSlicer members are classified (#1155):
  the last slice's plate records (Metadata/plate_N.json, which names the
  filaments that slice used, and plate_N.gcode.md5) are kept under the
  identity mapping and dropped by name under any other, because they
  describe a slice of the old numbering and the slicer rewrites them on the
  next slice; the object-keyed records with no filament reference
  (cut_information.xml, layer_heights_profile.txt, brim_ear_points.txt) are
  preserved, and refuse by name when an object map would renumber the
  objects they key on.
- Implicit extruder 1 (#1155): a Bambu/Orca object with no extruder, or
  extruder 0, prints filament 1. Under a mapping that moves filament 1 the
  object's extruder is written explicitly before remapping, so its unpainted
  faces keep their filament; a build object with no settings entry to carry
  it refuses by name rather than print the wrong filament. A PrusaSlicer
  package is not given object extruders: there an object without one prints
  the print-wide role extruders of Slic3r_PE.config, which an object
  extruder would override.

Atomicity (the C1 shell, on the staged-write pattern): the whole
mapping is validated before any byte is written; the new package is written
to a staging file beside the target, validated (zip integrity plus a
cross-reference consistency re-read: every filament reference in the staged
package resolves under the new numbering), and only then replaces the
target. A failure at any point leaves the source bytes and any pre-existing
destination bytes identical, and preserves unrelated members byte-for-byte
on success.
"""
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

from . import layer_gcode, painted_geometry

PROJECT = 'Metadata/project_settings.config'
MODEL_SETTINGS = 'Metadata/model_settings.config'
PRUSA_CONFIG = 'Metadata/Slic3r_PE.config'
PRUSA_MODEL = 'Metadata/Slic3r_PE_model.config'
RANGES = 'Metadata/layer_config_ranges.xml'
SLICE_INFO = 'Metadata/slice_info.config'
FILAMENT_SEQUENCE = 'Metadata/filament_sequence.json'
MODEL = '3D/3dmodel.model'
PRUSA_LAYER_GCODE = 'Metadata/Prusa_Slicer_custom_gcode_per_print_z.xml'
PRUSA_RANGES = 'Metadata/Prusa_Slicer_layer_config_ranges.xml'

# Per-filament project keys live in color_geometry (its _PER_FILAMENT_KEYS is
# the established list); imported lazily to avoid a module cycle.
def _per_filament_key(key):
    from .color_geometry import _PER_FILAMENT_KEYS
    return _PER_FILAMENT_KEYS.fullmatch(key) is not None


# OrcaSlicer per-feature filament settings (#1155): each value is a 1-based
# filament number, 0 meaning no specific filament (the object's own, or for
# the tower the filaments in play). They are filament references, so every
# export that renumbers filaments remaps them with the parts' own mapping.
# OrcaSlicer 2.5 reads the *_filament_id spellings (one per wall and surface
# feature, same 0-or-filament values); the real slicer ignores the older
# wall/sparse/solid spellings, which a project may still carry (#1279).
ORCA_FEATURE_ID_KEYS = ('outer_wall_filament_id', 'inner_wall_filament_id', 'sparse_infill_filament_id',
                        'internal_solid_filament_id', 'top_surface_filament_id',
                        'bottom_surface_filament_id')
FEATURE_FILAMENT_KEYS = ('wall_filament', 'sparse_infill_filament', 'solid_infill_filament',
                         'wipe_tower_filament') + ORCA_FEATURE_ID_KEYS
# The same references as object or part metadata in model_settings.config,
# plus the per-object support designations.
OBJECT_FILAMENT_KEYS = ('wall_filament', 'sparse_infill_filament', 'solid_infill_filament',
                        'support_filament', 'support_interface_filament') + ORCA_FEATURE_ID_KEYS
# Plate filament maps (model_settings.config <plate> metadata): one entry per
# palette filament naming the nozzle that filament prints from, so the list is
# positional and follows the palette order like any per-filament array.
PLATE_FILAMENT_MAP_KEYS = ('filament_map', 'filament_maps')
# Project list keys whose entries are not per filament, so a palette-length
# one is a coincidence of length (a 4-point bed outline on a 4-filament
# project), never an unknown per-filament array.
_NOT_PER_FILAMENT_LISTS = frozenset({
    'printable_area', 'bed_exclude_area', 'head_wrap_detect_zone', 'thumbnails',
    'wipe_tower_x', 'wipe_tower_y', 'compatible_printers', 'compatible_prints',
    'upward_compatible_machine', 'different_settings_to_system', 'flush_volumes_matrix',
    'flush_volumes_vector', 'inherits_group', 'flush_multiplier'})


def _filament_number(raw):
    """int for a filament reference value ('2', 2, ['2']), or None when it is not one."""
    if isinstance(raw, list):
        if len(raw) != 1:
            return None
        raw = raw[0]
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def remap_feature_filaments(settings, value_map, count, *, where='project'):
    """Remap the per-feature filament keys of one settings dict; returns (settings, notes).

    value_map is {source filament: destination filament}. 0 stays 0. A value
    the map covers takes its destination. A value it does not cover, one past
    the count-filament palette, or one that is not a filament number is
    UNKNOWN usage (owner ruling, #1189/#1190): never a used filament and never
    a refusal. It is written as no specific filament (0) where 0 means that
    (the tower, object and part metadata), and removed where it does not (a
    print-wide wall or infill key, whose slicer default then applies). Each
    unknown is named in the notes; nothing is dropped silently.
    """
    settings = dict(settings)
    notes = []
    keys = FEATURE_FILAMENT_KEYS if where == 'project' else OBJECT_FILAMENT_KEYS
    for key in keys:
        if key not in settings:
            continue
        raw = settings[key]
        value = _filament_number(raw)
        if value == 0:
            continue
        if value is not None and value in value_map and (count is None or value <= count):
            new = str(value_map[value])
            settings[key] = [new] if isinstance(raw, list) else new
            continue
        reason = ('is not a filament number' if value is None else
                  f'names filament {value}, outside the {count}-filament palette'
                  if count is not None and value > count else
                  f'names filament {value}, which this export does not map')
        neutral = where != 'project' or key == 'wipe_tower_filament'
        if neutral:
            settings[key] = ['0'] if isinstance(raw, list) else '0'
        else:
            del settings[key]
        notes.append({'key': key, 'where': where, 'source_value': raw, 'status': 'unknown',
                      'reason': f'{key} {reason}; recorded as unknown usage',
                      'written': settings.get(key)})
    return settings, notes


def _positional(items, positions, count):
    """items re-ordered to `positions` (1-based source indexes, destination order), or None."""
    if count is None or len(items) != count:
        return None
    return [items[source - 1] for source in positions]


def remap_filament_metadata(data, value_map, positions, count, *, member):
    """Remap the feature, support and plate filament-map metadata of a settings member.

    data is model_settings.config bytes. Object and part metadata naming a
    filament (OBJECT_FILAMENT_KEYS) are remapped through value_map with the
    rules of remap_feature_filaments (an unmapped value becomes 0, named).
    A plate filament map is positional: it keeps the entries of `positions`
    (the source filaments in destination order) when it has one entry per
    palette filament; any other shape is kept as authored and named as an
    unknown passthrough. Returns (bytes, notes).
    """
    notes = []
    key_re = '|'.join(re.escape(k) for k in OBJECT_FILAMENT_KEYS + PLATE_FILAMENT_MAP_KEYS)
    pattern = re.compile(rb'(<metadata key="(' + key_re.encode() + rb')" value=")([^"]*)(")')

    def fix(match):
        key, raw = match.group(2).decode(), match.group(3).decode()
        if key in PLATE_FILAMENT_MAP_KEYS:
            sep = ',' if ',' in raw else ' '
            items = [item for item in re.split(r'[,\s]+', raw.strip()) if item]
            reordered = _positional(items, positions, count)
            if reordered is None:
                if items and len(items) != len(positions):
                    notes.append({'key': key, 'where': member, 'source_value': raw,
                                  'status': 'unknown_passthrough',
                                  'reason': f'plate {key} has {len(items)} entries for a '
                                            f'{count}-filament palette; kept as authored'})
                return match.group(0)
            return match.group(1) + sep.join(reordered).encode() + match.group(4)
        remapped, row_notes = remap_feature_filaments({key: raw}, value_map, count, where=member)
        notes.extend(row_notes)
        return match.group(1) + str(remapped[key]).encode() + match.group(4)

    return pattern.sub(fix, data), notes


def unknown_palette_arrays(settings, count):
    """Project list keys of palette length that no per-filament rule names (#1155).

    _PER_FILAMENT_KEYS is an allowlist, so an array it does not know is not
    permuted or cut. Permuting every palette-length list would corrupt the
    ones that only happen to have that length, so such an array is passed
    through as authored and named here as an unknown passthrough instead.
    """
    if not count or count < 2:
        return []
    return sorted(key for key, value in settings.items()
                  if isinstance(value, list) and len(value) == count
                  and key not in _NOT_PER_FILAMENT_LISTS and not _per_filament_key(key)
                  and key not in FEATURE_FILAMENT_KEYS)


_PRESERVED_EXACT = frozenset({'[Content_Types].xml', '_rels/.rels', '3D/_rels/3dmodel.model.rels'})
_GCODE_MEMBER = re.compile(r'Metadata/plate_\d+\.gcode$')
# Bambu Studio / OrcaSlicer records of the last slice (#1155): plate_N.json
# lists the filament ids and colors that slice used and the object bounding
# boxes; plate_N.gcode.md5 is the checksum of that slice's G-code. The slicer
# rewrites both on the next slice, and both are true only of the old
# numbering.
_SLICE_RECORD = re.compile(r'Metadata/plate_\d+\.(?:json|gcode\.md5)$')
# Records keyed by object with no filament reference (#1155): the cut-object
# links, variable layer heights and brim ear points. Kept byte-for-byte, as no
# filament number appears in them; they key on object ids, so an object map
# that renumbers objects refuses them by name (their key semantics, resource
# id or 1-based object index, are not established here).
_OBJECT_KEYED = frozenset({'Metadata/cut_information.xml', 'Metadata/layer_heights_profile.txt',
                           'Metadata/brim_ear_points.txt',
                           # The PrusaSlicer equivalents, and the SLA point files both write.
                           'Metadata/Prusa_Slicer_cut_information.xml',
                           'Metadata/Slic3r_PE_layer_heights_profile.txt',
                           'Metadata/Slic3r_PE_sla_support_points.txt',
                           'Metadata/Slic3r_PE_sla_drain_holes.txt'})


def _is_preserved(name):
    """A member with no filament reference the repository knows: kept byte-for-byte."""
    if name in _PRESERVED_EXACT or name.startswith('_rels/') or name.endswith('.rels'):
        return True
    if name.startswith('Auxiliaries/'):
        return True
    lowered = name.lower()
    return lowered.endswith(('.png', '.jpg', '.jpeg', '.bin')) or name.startswith('Preview/')


_HANDLED = frozenset({PROJECT, MODEL_SETTINGS, PRUSA_CONFIG, PRUSA_MODEL, RANGES,
                      SLICE_INFO, layer_gcode.MEMBER, PRUSA_LAYER_GCODE, PRUSA_RANGES})


def member_handling(name):
    """How remap_package treats a member, or None when it is unclassified.

    'remap', 'preserve', 'slice-record' (kept under the identity mapping,
    dropped by name otherwise), 'object-keyed' (preserved; refused by name
    under an object map), 'refuse-gcode' or 'refuse-sequence'.
    """
    if name in _HANDLED:
        return 'remap'
    if name == FILAMENT_SEQUENCE:
        return 'refuse-sequence'
    if _GCODE_MEMBER.search(name):
        return 'refuse-gcode'
    if _SLICE_RECORD.search(name):
        return 'slice-record'
    if name in _OBJECT_KEYED:
        return 'object-keyed'
    if name.lower().endswith('.model'):
        return 'remap'  # paint attributes only; geometry bytes otherwise untouched
    if _is_preserved(name):
        return 'preserve'
    return None


def validate_mapping(mapping):
    """Normalize {source: destination} or raise: a bijection onto 1..M.

    A collision (two sources onto one destination) would have to merge two
    filaments' palette entries, matrix rows and designations into one; a gap
    would leave a destination filament with no source. Both refuse: merging
    is a collapse decision for the collapse exporters, not a permutation.
    """
    out = {}
    for source, dest in dict(mapping).items():
        try:
            source, dest = int(source), int(dest)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f'filament mapping {mapping!r} is not a mapping of filament numbers') from exc
        if source < 1 or dest < 1:
            raise RuntimeError(f'filament mapping {mapping!r} names a filament below 1')
        out[source] = dest
    if sorted(out.values()) != list(range(1, len(out) + 1)):
        raise RuntimeError(f'filament mapping {mapping!r} is not a bijection onto a contiguous '
                           'destination numbering (a collision merges filaments; a gap strands one)')
    return out


def permute_project_settings(settings, mapping, *, source_count=None):
    """Permute one project_settings dict by `mapping`; returns (settings, notes).

    Every per-filament array is reordered so destination filament M carries
    source filament N's entries wherever mapping[N] == M. A source filament
    the mapping removes must not be referenced by any per-filament array
    entry that survives — arrays are cut to the mapped sources only, in
    destination order. The flush matrix is permuted on both axes. Scalars
    that are not designations are untouched.
    """
    settings = dict(settings)
    notes = []
    palette = settings.get('filament_colour')
    count = source_count or (len(palette) if isinstance(palette, list) else None)
    if count is None:
        raise RuntimeError('project settings carry no filament palette to remap')
    missing = [n for n in range(1, count + 1) if n not in mapping]
    if missing:
        raise RuntimeError(f'filament mapping does not cover source filament(s) {missing} '
                           'named by the project palette')
    beyond = sorted(n for n in mapping if n > count)
    if beyond:
        raise RuntimeError(f'filament mapping names source filament(s) {beyond}, past the '
                           f'{count}-filament project palette')
    order = [source for source, _dest in sorted(mapping.items(), key=lambda kv: kv[1])]
    for key, value in list(settings.items()):
        if not isinstance(value, list):
            continue
        if key == 'flush_volumes_matrix':
            continue  # permuted below, on both axes
        if key == 'flush_volumes_vector':
            if len(set(map(str, value))) <= 1:
                continue  # every reordering of a uniform vector is itself, whatever the layout
            if any(mapping[n] != n for n in range(1, count + 1)):
                raise RuntimeError('flush_volumes_vector cannot be remapped: its layout semantics '
                                   'are not established, so no permutation of it is honest; the '
                                   'remap refuses rather than guess a memory layout')
            continue
        if _per_filament_key(key):
            if len(value) != count:
                raise RuntimeError(f'per-filament project array {key} has {len(value)} entries for '
                                   f'a {count}-filament palette; its shape is not understood')
            settings[key] = [value[source - 1] for source in order]
    matrix = settings.get('flush_volumes_matrix')
    if isinstance(matrix, list) and matrix:
        if len(matrix) != count * count:
            raise RuntimeError(f'flush_volumes_matrix has {len(matrix)} entries, not the '
                               f'{count}x{count} the palette requires; refusing to permute it')
        settings['flush_volumes_matrix'] = [
            matrix[(a - 1) * count + (b - 1)] for a in order for b in order]
    for key in ('support_filament', 'support_interface_filament'):
        if key not in settings:
            continue
        raw = str(settings[key]).strip()
        try:
            designation = int(raw)
        except ValueError:
            raise RuntimeError(f'{key} value {raw!r} is not a filament number') from None
        if designation == 0:
            continue
        if designation in mapping:
            settings[key] = str(mapping[designation])
        elif 1 <= designation <= count:
            settings[key] = '0'
            notes.append(f'{key} named removed filament {designation}; supports fall back to '
                         "the object's own filament (0)")
        else:
            raise RuntimeError(f'{key} names filament {designation}, past the {count}-filament palette')
    settings, feature_notes = remap_feature_filaments(settings, mapping, count)
    notes += [row['reason'] for row in feature_notes]
    if any(mapping[n] != n for n in range(1, count + 1)):
        notes += [f'{key} has one entry per palette filament but is not a known per-filament '
                  'array; passed through unpermuted (unknown passthrough)'
                  for key in unknown_palette_arrays(settings, count)]
    return settings, notes


def remap_ranges(data, mapping, object_map=None):
    """Remap layer_config_ranges.xml bytes: extruder options and object ids.

    Non-extruder options are settings, not filament references; they pass
    through untouched (the adoption pass restricts them separately). Extruder
    0 means the object's own filament (both slicers) and stays 0. A range
    naming an extruder the mapping does not cover, or — when an object map
    is supplied — an object it does not name, refuses.
    """
    object_map = {str(k): str(v) for k, v in dict(object_map or {}).items()}

    def fix_object(match):
        oid = match.group(2).decode()
        if object_map:
            if oid not in object_map:
                raise RuntimeError(f'layer_config_ranges.xml names object {oid}, which the '
                                   'object map does not translate')
            return match.group(1) + object_map[oid].encode() + match.group(3)
        return match.group(0)

    out = re.sub(rb'(<object[^>]*\bid=")(\d+)(")', fix_object, data)

    def fix_option(match):
        raw = match.group(2).strip()
        try:
            extruder = int(raw)
        except ValueError:
            raise RuntimeError(f'layer_config_ranges.xml names an invalid extruder {raw!r}') from None
        if extruder == 0:
            return match.group(0)
        if extruder not in mapping:
            raise RuntimeError(f'layer_config_ranges.xml names extruder {extruder}, which the '
                               'filament mapping does not cover')
        return match.group(1) + str(mapping[extruder]).encode() + match.group(3)

    return re.sub(rb'(<option opt_key="extruder">)([^<]*)(</option>)', fix_option, out)


def remap_slice_info(data, mapping):
    """Remap the filament ids of sliced usage records; an unmapped id refuses."""
    def fix(match):
        fid = int(match.group(2))
        if fid not in mapping:
            raise RuntimeError(f'slice_info.config names filament {fid}, which the filament '
                               'mapping does not cover')
        return match.group(1) + str(mapping[fid]).encode() + match.group(3)
    return re.sub(rb'(<filament[^>]*\bid=")(\d+)(")', fix, data)


def remap_extruder_metadata(data, mapping, *, member):
    """Remap every <metadata key="extruder" value="N"/> in a settings member.

    Value 0 on a part means "inherit the object's extruder" and is structural,
    not a filament reference; it passes through. Any other unmapped value
    refuses, naming the member.
    """
    def fix(match):
        value = int(match.group(2))
        if value == 0:
            return match.group(0)
        if value not in mapping:
            raise RuntimeError(f'{member} names extruder {value}, which the filament '
                               'mapping does not cover')
        return match.group(1) + str(mapping[value]).encode() + match.group(3)
    # Bambu/Orca writes <metadata key="extruder" value="N"/>; PrusaSlicer
    # writes <metadata type="object" key="extruder" value="N"/>. Both match.
    return re.sub(rb'(<metadata[^>]*key="extruder" value=")(\d+)(")', fix, data)


_OBJECT_BLOCK = re.compile(rb'(<object\b[^>]*\bid="(\d+)"[^>]*>)(.*?)(</object>)', re.S)
_OBJECT_EXTRUDER = re.compile(rb'(<metadata[^>]*key="extruder" value=")(\d+)(")')


def _object_level_extruder(body):
    """The extruder an object block names before its first part or volume, or None."""
    child = re.search(rb'<(?:part|volume)\b', body)
    found = _OBJECT_EXTRUDER.search(body[:child.start()] if child else body)
    return int(found.group(2)) if found else None


def build_object_ids(model):
    """Object ids the 3D/3dmodel.model build places (the objects that print)."""
    return [raw.decode() for raw in re.findall(rb'<item\b[^>]*\bobjectid="(\d+)"', model or b'')]


def explicit_object_extruders(data, mapping, object_ids, *, member):
    """Write each object's implicit filament 1 explicitly when the mapping moves filament 1.

    An object whose Bambu/Orca model_settings.config entry names no
    extruder, or extruder 0, prints filament 1. The extruder remap rewrites only values that are
    written, so under a mapping that moves filament 1 such an object, and
    every unpainted face and inheriting part of it, would print the filament
    that now sits in slot 1. This writes extruder 1 on it first, so the
    remap that follows takes it to mapping[1]. Part- and volume-level 0
    still means "inherit the object's", which is now explicit. A build
    object with no settings entry refuses by name. Returns (bytes, ids made
    explicit); unchanged bytes when the mapping keeps filament 1.
    """
    if mapping.get(1, 1) == 1:
        return data, []
    made, seen = [], set()

    def fix(match):
        head, oid, body, tail = match.group(1), match.group(2).decode(), match.group(3), match.group(4)
        seen.add(oid)
        child = re.search(rb'<(?:part|volume)\b', body)
        own, rest = (body[:child.start()], body[child.start():]) if child else (body, b'')
        found = _OBJECT_EXTRUDER.search(own)
        if found and int(found.group(2)) != 0:
            return match.group(0)
        made.append(oid)
        if found:
            own = own[:found.start()] + found.group(1) + b'1' + found.group(3) + own[found.end():]
        else:
            own = b'<metadata key="extruder" value="1"/>' + own
        return head + own + rest + tail

    out = _OBJECT_BLOCK.sub(fix, data)
    missing = [oid for oid in object_ids if oid not in seen]
    if missing:
        raise RuntimeError(f'{member} has no entry for build object(s) {missing}, so their implicit '
                           'filament 1 cannot be written explicitly; refusing a remap that moves '
                           'filament 1 rather than print them with the wrong filament')
    return out, made


# PrusaSlicer per-filament options in Slic3r_PE.config: one entry per
# extruder, following the filament loaded in it. The palette lists and every
# filament_* option, plus the filament-side temperature, cooling and gcode
# options and the cumulative preset records.
_PRUSA_FILAMENT_KEYS = re.compile(
    r'(?:extruder_colour|filament_.*|(?:first_layer_)?temperature|(?:first_layer_)?bed_temperature'
    r'|chamber_(?:minimal_)?temperature|idle_temperature|fan_always_on|cooling|(?:min|max|bridge)_fan_speed'
    r'|disable_fan_first_layers|full_fan_speed_layer|fan_below_layer_time|slowdown_below_layer_time'
    r'|min_print_speed|(?:start|end)_filament_gcode|overhang_fan_speed_\d|enable_dynamic_fan_speeds'
    r'|compatible_(?:printers|prints)_condition_cummulative|inherits_cummulative)')
# PrusaSlicer per-extruder printer options: properties of the physical
# extruder (nozzle, retraction, offset), which stays where it is when the
# filaments are renumbered, so these lists are never permuted.
_PRUSA_EXTRUDER_KEYS = re.compile(
    r'(?:extruder_offset|nozzle_diameter|retract_.*|deretract_speed|wipe|min_layer_height|max_layer_height'
    r'|travel_(?:ramping_lift|max_lift|slope|lift_before_obstacle)|extruder_.*)')
# Role extruders: 1-based extruder numbers, 0 meaning the object's own.
PRUSA_ROLE_KEYS = ('perimeter_extruder', 'infill_extruder', 'solid_infill_extruder',
                   'support_material_extruder', 'support_material_interface_extruder',
                   'wipe_tower_extruder')
# The role extruders whose PrusaSlicer default is extruder 1 (the wipe tower's
# is 0). An object with no extruder prints these, so an absent one is the
# package's implicit filament 1.
_PRUSA_ROLE_DEFAULT_1 = PRUSA_ROLE_KEYS[:5]
_PRUSA_LINE = re.compile(r'^(\s*;\s*)([A-Za-z0-9_]+)(\s*=\s?)(.*)$')


def _split_prusa_list(value):
    """(items, separator) of a PrusaSlicer list value; items keep their raw text.

    String lists are ';'-separated and may quote items (a quoted gcode item
    can hold ';' itself); number lists are ','-separated.
    """
    if '"' in value or ';' in value:
        items, current, quoted, escaped = [], [], False, False
        for char in value:
            if escaped:
                current.append(char)
                escaped = False
            elif char == '\\' and quoted:
                current.append(char)
                escaped = True
            elif char == '"':
                current.append(char)
                quoted = not quoted
            elif char == ';' and not quoted:
                items.append(''.join(current))
                current = []
            else:
                current.append(char)
        items.append(''.join(current))
        return items, ';'
    return value.split(','), ','


def prusa_palette_count(data):
    """Number of extruders a Slic3r_PE.config's palette names, or None."""
    lengths = []
    for line in data.decode('utf-8', 'replace').splitlines():
        match = _PRUSA_LINE.match(line)
        if match and match.group(2) in ('extruder_colour', 'filament_colour', 'filament_type'):
            value = match.group(4).strip()
            if value:
                lengths.append(len(_split_prusa_list(value)[0]))
    return max(lengths) if lengths else None


def remap_prusa_member(data, mapping):
    """Remap a PrusaSlicer Slic3r_PE.config by `mapping`; returns (bytes, notes).

    The mapping must cover the whole palette (every extruder the palette
    names, and nothing past it), or the remap refuses: a partial permutation
    would leave some filaments' settings in source order and print the
    wrong colors. Then every per-filament list is permuted into destination
    order, the role extruders are remapped (0 stays 0), the wiping-volumes
    matrix is permuted on both axes and the load/unload vector by extruder
    pair (one with all entries equal is the same under any order). A list
    whose shape is not one entry per extruder refuses by name. Per-extruder
    printer lists stay with their physical extruder; one that differs
    between extruders, and any other unknown palette-length list, is kept
    as authored and named in the notes.
    """
    count = prusa_palette_count(data)
    identity = all(source == dest for source, dest in mapping.items())
    if count is None:
        if identity:
            return data, []
        raise RuntimeError(f'{PRUSA_CONFIG} names no extruder palette, so a non-identity '
                           'filament mapping cannot be applied to it')
    if sorted(mapping) != list(range(1, count + 1)):
        raise RuntimeError(f'filament mapping covers source filament(s) {sorted(mapping)}, but the '
                           f'{PRUSA_CONFIG} palette has {count} extruder(s); refusing a partial '
                           'remap that would leave filaments in source order')
    order = [source for source, _dest in sorted(mapping.items(), key=lambda kv: kv[1])]
    notes = []
    text = data.decode('utf-8', 'replace')
    lines = text.splitlines()
    out, seen = [], set()
    for line in lines:
        match = _PRUSA_LINE.match(line)
        if not match:
            out.append(line)
            continue
        prefix, key, equals, value = match.groups()
        seen.add(key)
        raw = value.strip()
        new = None
        if key in PRUSA_ROLE_KEYS:
            try:
                designation = int(raw)
            except ValueError:
                raise RuntimeError(f'{PRUSA_CONFIG} {key} value {raw!r} is not an extruder number') from None
            if designation:
                if designation not in mapping:
                    raise RuntimeError(f'{PRUSA_CONFIG} {key} names extruder {designation}, past the '
                                       f'{count}-extruder palette')
                new = str(mapping[designation])
        elif key == 'wiping_volumes_matrix':
            items, sep = _split_prusa_list(raw)
            if len(items) != count * count:
                raise RuntimeError(f'{PRUSA_CONFIG} wiping_volumes_matrix has {len(items)} entries, '
                                   f'not the {count}x{count} the palette requires; refusing to permute it')
            new = sep.join(items[(a - 1) * count + (b - 1)] for a in order for b in order)
        elif key == 'wiping_volumes_extruders':
            items, sep = _split_prusa_list(raw)
            if not raw.strip():
                pass
            elif len(items) != 2 * count:
                # The size is checked before the uniform shortcut: a uniform
                # vector of the wrong length is as malformed as any other.
                raise RuntimeError(f'{PRUSA_CONFIG} wiping_volumes_extruders has {len(items)} entries, '
                                   f'not the two per extruder a {count}-extruder palette requires')
            elif len(set(item.strip() for item in items)) > 1:
                new = sep.join(item for source in order for item in items[2 * source - 2:2 * source])
        elif raw and count >= 2:
            items, sep = _split_prusa_list(raw)
            if _PRUSA_FILAMENT_KEYS.fullmatch(key):
                if len(items) == count:
                    new = sep.join(items[source - 1] for source in order)
                elif len(items) != 1:
                    raise RuntimeError(f'{PRUSA_CONFIG} per-filament list {key} has {len(items)} '
                                       f'entries for a {count}-extruder palette; its shape is not '
                                       'understood')
            elif (len(items) == count and not identity
                  and len(set(item.strip() for item in items)) > 1):
                kind = ('per-extruder printer setting, kept with its physical extruder'
                        if _PRUSA_EXTRUDER_KEYS.fullmatch(key)
                        else 'not a known per-filament list; kept as authored (unknown passthrough)')
                notes.append(f'{PRUSA_CONFIG} {key} has one entry per extruder: {kind}')
        if new is not None and new != raw:
            line = f'{prefix}{key}{equals}{new}'
        out.append(line)
    if mapping[1] != 1:
        # An object with no extruder prints the role extruders, and an absent
        # one defaults to extruder 1: write it, so those objects keep the
        # filament the mapping moves (implicit extruder 1, #1155).
        implicit = [key for key in _PRUSA_ROLE_DEFAULT_1 if key not in seen]
        out += [f'; {key} = {mapping[1]}' for key in implicit]
        if implicit:
            notes.append(f'{PRUSA_CONFIG} set no {", ".join(implicit)} (default extruder 1); '
                         f'written as {mapping[1]}, where filament 1 now sits')
    trailing = '\n' if text.endswith('\n') else ''
    return ('\n'.join(out) + trailing).encode(), notes


def remap_prusa_model_roles(data, mapping):
    """Remap object and volume role extruders in a Slic3r_PE_model.config; 0 stays 0."""
    keys = '|'.join(PRUSA_ROLE_KEYS).encode()

    def fix(match):
        key, raw = match.group(2).decode(), match.group(3).decode()
        try:
            value = int(raw)
        except ValueError:
            raise RuntimeError(f'{PRUSA_MODEL} {key} value {raw!r} is not an extruder number') from None
        if value == 0:
            return match.group(0)
        if value not in mapping:
            raise RuntimeError(f'{PRUSA_MODEL} names {key} {value}, which the filament mapping '
                               'does not cover')
        return match.group(1) + str(mapping[value]).encode() + match.group(4)
    return re.sub(rb'(<metadata[^>]*key="(' + keys + rb')" value=")([^"]*)(")', fix, data)


def remap_prusa_layer_gcode(data, mapping):
    """Remap the extruder of each PrusaSlicer per-height entry; 0 stays 0, unmapped refuses."""
    def fix_code(match):
        def fix(attr):
            value = int(attr.group(2))
            if value == 0:
                return attr.group(0)
            if value not in mapping:
                raise RuntimeError(f'{PRUSA_LAYER_GCODE} names extruder {value}, which the '
                                   'filament mapping does not cover')
            return attr.group(1) + str(mapping[value]).encode() + attr.group(3)
        return re.sub(rb'(\bextruder=")(\d+)(")', fix, match.group(0))
    return re.sub(rb'<code\b[^>]*>', fix_code, data)


def _remap_model_member(data, mapping):
    """Paint-only rewrite of a .model member; geometry bytes otherwise untouched."""
    states = painted_geometry.paint_states_in(data)
    base = set()
    for state in states:
        if state and state not in mapping:
            raise RuntimeError(f'paint state {state} has no filament mapping')
    table = {state: mapping.get(state, state) for state in states}
    # State 0 is the part's own extruder, resolved by the settings remap, not
    # by the paint table.
    table[0] = 0
    return painted_geometry.rewrite_paint_bytes(data, table)


def _validate_consistency(payload, mapping, object_map=None):
    """Re-read the staged package: every filament reference resolves under the mapping."""
    dest_count = len(mapping)
    for name, data in payload.items():
        if name == MODEL_SETTINGS or name == PRUSA_MODEL:
            for raw in re.findall(rb'<metadata[^>]*key="extruder" value="(\d+)"', data):
                if int(raw) != 0 and not 1 <= int(raw) <= dest_count:
                    raise RuntimeError(f'remapped {name} still names extruder {raw.decode()}, '
                                       'outside the destination numbering')
            keys = '|'.join(OBJECT_FILAMENT_KEYS).encode()
            for key, raw in re.findall(rb'<metadata key="(' + keys + rb')" value="(\d+)"', data):
                if int(raw) > dest_count:
                    raise RuntimeError(f'remapped {name} still names {key.decode()} '
                                       f'{raw.decode()}, outside the destination numbering')
        elif name in (RANGES, PRUSA_RANGES):
            for raw in re.findall(rb'<option opt_key="extruder">(\d+)</option>', data):
                if not 0 <= int(raw) <= dest_count:
                    raise RuntimeError('remapped layer_config_ranges.xml still names an '
                                       'extruder outside the destination numbering')
        elif name == PRUSA_CONFIG:
            count = prusa_palette_count(data)
            if count is not None and count != dest_count:
                raise RuntimeError(f'remapped {PRUSA_CONFIG} palette does not match the destination '
                                   'numbering')
            for key, raw in re.findall(r'^\s*;\s*(' + '|'.join(PRUSA_ROLE_KEYS) + r')\s*=\s*(\d+)\s*$',
                                       data.decode('utf-8', 'replace'), re.M):
                if int(raw) > dest_count:
                    raise RuntimeError(f'remapped {PRUSA_CONFIG} still names {key} {raw}, outside the '
                                       'destination numbering')
        elif name == PRUSA_LAYER_GCODE:
            for raw in re.findall(rb'<code\b[^>]*\bextruder="(\d+)"', data):
                if int(raw) > dest_count:
                    raise RuntimeError(f'remapped {PRUSA_LAYER_GCODE} still names extruder '
                                       f'{raw.decode()}, outside the destination numbering')
        elif name == SLICE_INFO:
            for raw in re.findall(rb'<filament[^>]*\bid="(\d+)"', data):
                if not 1 <= int(raw) <= dest_count:
                    raise RuntimeError('remapped slice_info.config still names a filament '
                                       'outside the destination numbering')
        elif name.lower().endswith('.model'):
            if b'mmu_segmentation' in data:
                raise RuntimeError(f'remapped {name} still carries mmu_segmentation paint')
            for state in painted_geometry.paint_states_in(data):
                if state > dest_count:
                    raise RuntimeError(f'remapped {name} still carries paint state {state}, '
                                       'outside the destination numbering')
        elif name == PROJECT:
            project = json.loads(data)
            if len(project.get('filament_colour') or []) != dest_count:
                raise RuntimeError('remapped project palette does not match the destination numbering')
            for key in FEATURE_FILAMENT_KEYS:
                value = _filament_number(project.get(key, 0))
                if value is None or value > dest_count:
                    raise RuntimeError(f'remapped project {key} still names a filament outside '
                                       'the destination numbering')
    if mapping.get(1, 1) != 1 and MODEL_SETTINGS in payload:
        settings_member = MODEL_SETTINGS
        explicit = {match.group(2).decode() for match in _OBJECT_BLOCK.finditer(payload[settings_member])
                    if _object_level_extruder(match.group(3)) not in (None, 0)}
        object_map = object_map or {}
        implicit = [object_map.get(oid, oid) for oid in build_object_ids(payload.get(MODEL))
                    if object_map.get(oid, oid) not in explicit]
        if implicit:
            raise RuntimeError(f'remapped {settings_member} leaves build object(s) {implicit} on '
                               'implicit filament 1, which the mapping moves')
    if layer_gcode.MEMBER in payload:
        for row in layer_gcode.parse(payload[layer_gcode.MEMBER]):
            if row['kind'] == 'tool_change' and row['source_extruder'] not in set(mapping.values()):
                raise RuntimeError('remapped per-layer member still names a tool outside '
                                   'the destination numbering')


def write_package_atomically(target, payload, validate=None, *, source=None, compresslevel=None):
    """The C1 staged-write shell: stage, validate, fsync, replace; never partial.

    payload is {member name: bytes} in the order they should be written.
    validate, when given, is called with the payload dict before replacing
    and again on the staged file's re-read payload. The package is staged in
    a uniquely named temporary file in the target's directory (so concurrent
    writers never share a staging name and the final replace stays on one
    filesystem), flushed and fsynced, then os.replace()d onto the target.
    Any failure removes the staging file and leaves a pre-existing target
    byte-identical. When source is given and resolves to the same path as
    target, the write is refused before anything is staged: the original must
    stay immutable. compresslevel is zlib's, None its default.
    """
    target = Path(target)
    if source is not None and Path(source).resolve() == target.resolve():
        raise RuntimeError(f'refusing to write the package over its own source {target}; '
                           'the original must stay immutable')
    target.parent.mkdir(parents=True, exist_ok=True)
    if validate is not None:
        validate(payload)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + '.', suffix='.tmp', dir=target.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            with zipfile.ZipFile(handle, 'w', zipfile.ZIP_DEFLATED, compresslevel=compresslevel) as out:
                for name, data in payload.items():
                    out.writestr(name, data)
            handle.flush()
            os.fsync(handle.fileno())
        with zipfile.ZipFile(tmp) as check:
            if check.testzip() is not None:
                raise RuntimeError('staged 3MF package failed its integrity check')
            if validate is not None:
                validate({name: check.read(name) for name in check.namelist()})
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def remap_package(source, target, mapping, object_map=None):
    """Atomically remap every filament reference of a 3MF package by `mapping`.

    Production path (#1279): slice_route.export_per_part calls this for a
    per-part color job that keeps the source project and only renumbers its
    filaments, and slices the result (see slice_route for which job takes
    which route, and docs/history/3MF-CONVERSION-EVIDENCE.md for the tests).
    A RuntimeError raised here names the reason; the slice route falls back
    to the rebuilt export only when that carries every filament reference,
    and otherwise refuses the slice with the reason.

    mapping is {source extruder: destination filament}; object_map, when
    given, is {source object id: destination object id} applied to every
    object-keyed reference (height ranges, model settings objects and plate
    instances). Without it, object ids are preserved exactly. Returns a
    report naming the mapping, the members rewritten, the members preserved
    byte-for-byte, and any designation fallback taken.

    target None writes nothing: the report then carries the remapped members,
    checked in memory, as ``payload`` ({member name: bytes}), and no
    ``converted_sha256``. slice_route.export_per_part moves the build items of
    those members and writes the package once, with
    write_package_atomically's own checks on the file.
    """
    mapping = validate_mapping(mapping)
    object_map = {str(k): str(v) for k, v in dict(object_map or {}).items()}
    source = Path(source)
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        # Served from the slice's decode scope when one is active (#1279):
        # the slice path has already read the .model members once.
        payload = {name: painted_geometry.read_member(archive, name) for name in names}
    identity = all(mapping[n] == n for n in mapping)
    notes, rewritten, dropped = [], [], []
    object_ids = build_object_ids(payload.get(MODEL))
    renumbers = any(k != v for k, v in object_map.items())  # an identity object map renumbers nothing
    # A PrusaSlicer package is excluded: an object with no extruder there
    # prints the print-wide role extruders of Slic3r_PE.config, and writing
    # an object extruder would override those roles (remap_prusa_member).
    settings_member = MODEL_SETTINGS if MODEL_SETTINGS in payload else None
    prusa_package = PRUSA_CONFIG in payload or PRUSA_MODEL in payload
    if settings_member is None and not prusa_package and mapping.get(1, 1) != 1 and object_ids:
        raise RuntimeError(f'the package has no object settings member for build object(s) '
                           f'{object_ids}, so their implicit filament 1 cannot be written '
                           'explicitly; refusing a remap that moves filament 1 rather than '
                           'print them with the wrong filament')
    order = [s for s, _d in sorted(mapping.items(), key=lambda kv: kv[1])]
    palette_count = len(mapping)
    if PROJECT in payload:
        try:
            palette = json.loads(payload[PROJECT]).get('filament_colour')
        except (ValueError, AttributeError):
            palette = None
        if isinstance(palette, list) and palette:
            palette_count = len(palette)
    for name in names:
        handling = member_handling(name)
        if handling is None:
            raise RuntimeError(f'3MF member {name} has no classified remap handling; refusing '
                               'rather than carry or drop it silently')
        if handling == 'refuse-gcode':
            raise RuntimeError(f'3MF member {name} embeds sliced G-code, whose tool commands '
                               'cannot be remapped; refusing rather than ship a package that '
                               'contradicts its own numbering')
        if handling == 'refuse-sequence' and not identity:
            raise RuntimeError('Metadata/filament_sequence.json cannot be remapped: its sequence '
                               'semantics are not established, and its embedded preset record is '
                               'provenance evidence about the source; refusing a non-identity remap')
        if handling == 'object-keyed' and renumbers:
            raise RuntimeError(f'3MF member {name} keys on object ids whose numbering is not '
                               'established here; refusing to renumber objects under it')
        if handling == 'slice-record' and not identity:
            # The last slice's record, true only of the old numbering; the
            # slicer writes a new one on the next slice.
            del payload[name]
            dropped.append({'member': name, 'reason': 'record of the previous slice under the '
                                                      'old filament numbering; the next slice '
                                                      'writes a new one'})
            continue
        if handling in ('preserve', 'object-keyed', 'slice-record'):
            continue
        data = payload[name]
        if name == PROJECT:
            project, project_notes = permute_project_settings(json.loads(data), mapping)
            notes += project_notes
            payload[name] = json.dumps(project, indent=4).encode()
        elif name in (MODEL_SETTINGS, PRUSA_MODEL):
            out = data
            if name == settings_member:
                out, made = explicit_object_extruders(out, mapping, object_ids, member=name)
                if made:
                    notes.append(f'object(s) {made} printed implicit filament 1; written explicitly '
                                 f'before the remap so they keep it (now filament {mapping[1]})')
            out = remap_extruder_metadata(out, mapping, member=name)
            if name == PRUSA_MODEL:
                out = remap_prusa_model_roles(out, mapping)
            if name == MODEL_SETTINGS:
                out, metadata_notes = remap_filament_metadata(out, mapping, order, palette_count,
                                                              member=name)
                notes += [row['reason'] for row in metadata_notes]
            if object_map:
                def fix_id(match):
                    oid = match.group(2).decode()
                    if oid not in object_map:
                        raise RuntimeError(f'{name} names object {oid}, which the object map '
                                           'does not translate')
                    return match.group(1) + object_map[oid].encode() + match.group(3)
                out = re.sub(rb'(<object[^>]*\bid=")(\d+)(")', fix_id, out)
                out = re.sub(rb'(<metadata key="object_id" value=")(\d+)(")', fix_id, out)
            payload[name] = out
        elif name == PRUSA_CONFIG:
            payload[name], prusa_notes = remap_prusa_member(data, mapping)
            notes += prusa_notes
        elif name in (RANGES, PRUSA_RANGES):
            payload[name] = remap_ranges(data, mapping, object_map or None)
        elif name == PRUSA_LAYER_GCODE:
            payload[name] = remap_prusa_layer_gcode(data, mapping)
        elif name == SLICE_INFO:
            payload[name] = remap_slice_info(data, mapping)
        elif name == layer_gcode.MEMBER:
            entries = layer_gcode.parse(data)
            unresolved = sorted({row['source_extruder'] for row in entries
                                 if row['kind'] == 'tool_change'
                                 and row['source_extruder'] not in mapping})
            if unresolved:
                raise RuntimeError(f'unmapped source layer tool(s): {unresolved}')
            if not identity:
                # The project is sliced as saved (#1525): its pauses stay, and
                # custom per-layer G-code, which this converter never
                # rewrites, refuses by name like embedded G-code rather than
                # drop silently or keep tool commands of the old numbering.
                custom = [row['top_z'] for row in entries if row['kind'] == 'custom']
                if custom:
                    raise RuntimeError(f'{name} carries custom G-code at height(s) {custom}, which '
                                       'cannot be renumbered; refusing rather than drop it or keep '
                                       'commands of the old numbering')
                converted, _layer_report = layer_gcode.remap(data, mapping, keep_pauses=True)
                payload[name] = converted
        elif name.lower().endswith('.model'):
            payload[name] = _remap_model_member(data, mapping)
        if payload[name] != data:
            rewritten.append(name)
    from .orca_adapter import digest
    if target is None:
        _validate_consistency(payload, mapping, object_map)
        written = {'payload': payload}
    else:
        write_package_atomically(target, payload, validate=lambda p: _validate_consistency(p, mapping, object_map),
                                 source=source)
        written = {'converted_sha256': digest(target)}
    return {'source_sha256': digest(source), **written,
            'mapping': {str(k): v for k, v in sorted(mapping.items())},
            'object_map': object_map, 'rewritten_entries': sorted(rewritten),
            'preserved_entries': sorted(n for n in names if n not in rewritten
                                        and n in payload),
            'dropped_entries': dropped,
            'notes': notes,
            'governing_rules': ['per-filament-array-permutation', 'flush-matrix-permutation',
                                'flush-vector-unestablished-refusal', 'support-designation-remap',
                                'height-range-extruder-remap', 'mmu-segmentation-paint-translation',
                                'remap-member-classification'],
            'policy': 'generic package remap; every classified filament reference rewritten by '
                      'the mapping, unrelated members byte-for-byte, staged write with a '
                      'consistency re-read; object ids preserved unless an object map is given'}
