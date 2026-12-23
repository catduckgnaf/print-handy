"""Canonical identity of everything that decides the G-code bytes for one slice.

The recipe is versioned. Its SHA256 keys background-slice reuse, binds the worker request,
is recorded with the artifact, and is checked again before launch. A stored artifact
without a recipe of this version is refused, never assumed to match.
"""
import dataclasses
import hashlib
import json
import os
import shutil
from pathlib import Path

RECIPE_VERSION = 3  # 2: layout spacing and prime-tower settings are inputs too
# 3: chat edit-plan settings (edit_settings) are inputs too (#903)
PROFILE_FILES = ('machine', 'process', 'filament')


def canonical(recipe):
    return json.dumps(recipe, sort_keys=True, separators=(',', ':'), allow_nan=False)


def binding_sha256(binding):
    """SHA256 of a canonical recipe string (what slice_binding returns)."""
    return hashlib.sha256(binding.encode()).hexdigest()


def recipe_sha256(recipe):
    return binding_sha256(canonical(recipe))


def _file_sha256(path):
    path = Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def _executable(command):
    """The command and the file it runs. A version that is only known after slicing is in provenance."""
    command = [str(part) for part in command or []]
    found = shutil.which(command[0]) if command else None
    if not found:
        return {'command': command, 'executable': None}
    real = os.path.realpath(found)
    stat = os.stat(real)
    return {'command': command, 'executable': {'path': real, 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}}


def source_is_stl(job):
    return str(job.get('downloaded_file') or '').lower().endswith('.stl')


def slice_recipe(job, source_sha256, state=None, *, copies=None, scale=None, brim_override=None):
    """Recipe for slicing `job` from source bytes `source_sha256` with `state` (default: the hardware record).

    copies, scale and brim_override are the slice_job arguments that take precedence over the job.
    """
    from .. import printers, settings
    from . import hardware, orca_adapter, orca_motion, printer_state, purge
    from ..jobs import store as jobs_store
    from .nozzle import get_tuned_nozzle_profile
    if state is None:
        # Slicing passes the loaded hardware record. A binding compared before any record
        # exists (intake fit choices) falls back to the configured nozzle so the recipe
        # stays computable, and a missing file cannot make two different jobs look identical.
        # The job's own printer record, exactly as slice_job loads it (P1-78): an
        # intake binding computed from the default record never matches the recipe
        # slice_job recomputes for a secondary printer's job (2.2.5 review).
        try:
            state = (printer_state.load(job['printer_id']) if job.get('printer_id')
                     else printer_state.load())
        except FileNotFoundError:
            state = {'nozzle': {'diameter_mm': settings.current()['printer']['nozzle_diameter_mm']}}
    adapter = jobs_store._job_adapter(job)
    # Mirrors slice_job/slice_model: the configured model slices from [orca] templates.
    templates = (Path(orca_adapter.TEMPLATES) if adapter.key == printers.current().key
                 else Path(adapter.templates_dir()))
    orientation = dict(job.get('orientation') or {})
    supports, orientation_brim = orientation.pop('supports', None), orientation.pop('brim', None)
    decisions = job.get('color_decisions') or {}
    nozzle = state.get('nozzle') or {}
    tuned = get_tuned_nozzle_profile(nozzle['diameter_mm']) if nozzle.get('diameter_mm') else None
    tools = {}
    if adapter.tool_based:
        # Only a multi_tool printer's slice takes the job's color picks (slice_job drops them for a
        # shared-tool accessory), so every other job prints with the toolhead the record implies.
        if decisions and adapter.multi_tool:
            if source_is_stl(job) and decisions.get('mode') == 'single_color':
                # An STL is sliced on its picked toolhead since #2230; before, it was sliced on the
                # first one whatever was picked. A file made then must not launch as this recipe.
                tools['stl_tool'] = 'picked'
        else:
            # With no pick the slice was always made for the first toolhead before #2230. That recipe
            # stays as it was while the first one is still implied; another toolhead, or none that can
            # be named (null: the slice is refused), is another recipe.
            implied = orca_adapter.implied_toolhead(state, adapter)
            if implied != 1:
                tools['implied_slot'] = implied
        if not nozzle.get('diameter_mm'):
            # No recorded nozzle: the size each toolhead is configured with decides the profile.
            tools['nozzles_mm'] = hardware.toolhead_diameters(adapter.config, model=adapter.model)
    slots = state.get('filament_slots') or {}
    current = settings.current()
    # Another nozzle size takes its speeds from here (orca_motion); a printer without it keeps its hash.
    motion = templates / orca_motion.FILE
    return {
        'recipe_version': RECIPE_VERSION,
        'source_sha256': source_sha256,
        'printer_model': adapter.key,
        'transform': {'scale': job.get('scale'), 'orientation': orientation or None,
                      'unit_decision': job.get('unit_decision')},
        'copies': int(copies or job.get('copies') or 1),
        'supports_brim': {'supports': supports, 'orientation_brim': orientation_brim,
                          'fit_brim_policy': job.get('fit_brim_policy'),
                          # Only a "supports on" decision changes the slice; "off" is the sliced artifact
                          # as it stands, and absent keeps older recipes' hashes.
                          **({'support_decision': True}
                             if (job.get('support_decision') or {}).get('supports') is True else {})},
        # Chat edit plans (#903): the accumulated edit settings decide
        # support type, layer height and infill, so an edit must never
        # reuse a slice made without it. (The mirror rides in transform's
        # orientation, like the rotation.)
        'edits': job.get('edit_settings') or None,
        'layout': {'plate_mode': job.get('plate_mode'), 'full_size_split_plan': job.get('full_size_split_plan'),
                    'full_size_rearrange_plan': job.get('full_size_rearrange_plan'),
                    # Part gaps, edge margins and the prime tower decide where
                    # parts land, so a settings change must not reuse an old slice.
                    'spacing': settings.spacing_summary(current)['values'],
                    'prime_tower': dict(current.get('prime_tower') or {})},
        # Where a ZMod printer's color-change purge goes decides whether the slice has a prime
        # tower and its flush volumes (#832), so a change of plan must not reuse an old slice.
        'purge': purge.resolve(job.get('printer_id'), state=state, adapter=adapter).recipe(),
        'filament': {'decisions_sha256': jobs_store.decisions_digest(decisions) if decisions else None,
                     'selected_slot': (job.get('filament_selection') or {}).get('slot'),
                     'slots': {str(key): {field: (row or {}).get(field) for field in ('material', 'color', 'hex')}
                               for key, row in slots.items()},
                     'nozzle': {'diameter_mm': nozzle.get('diameter_mm'), 'type': nozzle.get('type')}},
        'profiles': {**{f'{name}.json': _file_sha256(templates / f'{name}.json') for name in PROFILE_FILES},
                     **({orca_motion.FILE: _file_sha256(motion)} if motion.is_file() else {}),
                     'nozzle_profile': dataclasses.asdict(tuned) if tuned is not None else None},
        'slicer': {'orca': _executable(orca_adapter.ORCA_COMMAND), 'bambu': _executable(orca_adapter.BAMBU_COMMAND)},
        'overrides': {'scale': scale, 'brim_override': brim_override},
        # A per-job bed target (#2130) changes the slice; absent keeps older recipes' hashes.
        **({'tools': tools} if tools else {}),
        **({'bed_override_c': job.get('bed_override_c')} if job.get('bed_override_c') is not None else {}),
    }


def record(recipe, *, printer_scope=None):
    """What JOB.json keeps next to the artifact: the version, the hash and the recipe itself.

    ``printer_scope`` is kept beside them when the slice read its settings inside a
    settings.printer_scope (the CLI's slice of a routed job does, a chat slice does not), so
    a later check recomputes the recipe from the same settings. It is not part of the hash.
    Left out, it is whether a scope is open now; a caller that rewrites a stored record
    passes that record's own value.
    """
    if printer_scope is None:
        from .. import settings
        printer_scope = settings.in_printer_scope()
    return {'version': RECIPE_VERSION, 'sha256': recipe_sha256(recipe), 'recipe': recipe,
            **({'printer_scope': True} if printer_scope else {})}


def require_recorded(job, binding):
    """Refuse an artifact whose recipe is missing, of another version, or does not hash to its record."""
    stored = job.get('slice_recipe')
    if (not isinstance(stored, dict) or stored.get('version') != RECIPE_VERSION
            or not isinstance(stored.get('recipe'), dict)
            or stored['recipe'].get('recipe_version') != RECIPE_VERSION
            or recipe_sha256(stored['recipe']) != stored.get('sha256')
            or binding.get('recipe_version') != RECIPE_VERSION
            or binding.get('recipe_sha256') != stored.get('sha256')):
        raise RuntimeError(f'stale color artifact: no matching slice recipe v{RECIPE_VERSION} for this G-code '
                           '(sliced before recipe identity, or the record changed); reslice before launch')
    return stored['sha256']
