"""Exact artifact and coverage-input identities for preview coverage reuse."""
import asyncio
import copy
import hashlib
import json


def coverage_identity(gcodes, regions, inputs, plates):
    """Return an identity only for readable, byte-hashed G-code and explicit inputs."""
    try:
        hashes = []
        for path in gcodes:
            digest = hashlib.sha256()
            with open(path, 'rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            hashes.append(digest.hexdigest())
        mappings = [{k: v for k, v in plate.items() if k != 'gcode'} for plate in plates]
        if not hashes or len(hashes) != len(mappings) or any(
                not plate.get('source_bounds') or plate.get('unverified_reason') for plate in mappings):
            return None
        payload = {'gcode_sha256': hashes, 'regions': regions, 'inputs': inputs, 'plates': mappings}
        encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        return hashlib.sha256(encoded).hexdigest()
    except (OSError, TypeError, ValueError):
        return None


def coverage_plates(gcodes, job, extent=None, bounds_note=None):
    """Build the same per-plate mapping records used by the start-time coverage check."""
    fit = job.get('fit') or {}
    recorded = job.get('scale') or fit.get('scale')
    placement = fit.get('placement_mm')
    bounds = extent.get('bounds') if isinstance(extent, dict) else None
    height = extent.get('height') if isinstance(extent, dict) else None
    part_count = extent.get('part_count') if isinstance(extent, dict) else None
    plates = []
    for gcode in gcodes:
        plate = {'gcode': str(gcode), 'source_bounds': tuple(bounds) if bounds else None,
                 'source_height': height}
        if part_count:
            plate['source_part_count'] = part_count
        if recorded:
            plate['recorded_scale'] = float(recorded)
        if placement:
            plate['placement_mm'] = tuple(float(v) for v in placement)
        if bounds_note:
            plate['unverified_reason'] = bounds_note
        plates.append(plate)
    return plates


def reusable(result):
    return (isinstance(result, dict) and result.get('checked') is True
            and isinstance(result.get('ok'), bool) and not result.get('unverified'))


def check_for_preview(gcodes, regions, inputs, plates):
    from .support_clearance import verify_coverage_by_plate

    identity = coverage_identity(gcodes, regions, inputs, plates)
    result = verify_coverage_by_plate(regions, plates)
    if (not reusable(result) or not identity
            or coverage_identity(gcodes, regions, inputs, plates) != identity):
        identity = None
    return result, identity


def coverage_inputs(job):
    """The shared coverage inputs; geometry mapping, placement and printer identity matter."""
    fit = job.get('fit') or {}
    return {
        'printer_id': str(job.get('printer_id') or ''),
        'printer': job.get('printer'),
        'plate_mode': job.get('plate_mode'),
        'selected_plates': job.get('selected_plates'),
        'derived_plates': job.get('derived_plates'),
        'tool_mapping': job.get('tool_mapping'),
        'fit': fit,
        'placement_mm': fit.get('placement_mm'),
        'scale': job.get('scale') or fit.get('scale'),
    }


def held_extent(held, source_sha256):
    """The source extent kept for exactly these source bytes, or None (#2171)."""
    if (isinstance(held, tuple) and len(held) == 2 and source_sha256
            and held[0] == source_sha256 and isinstance(held[1], dict)):
        return copy.deepcopy(held[1])
    return None


async def source_extent_for(holder, source, heavy):
    """``(support_clearance.source_extent(source), reused)``, read once per source content (#2171).

    The preview coverage ("With supports") and the coverage step after the
    press both need the source's extent, and reading it walks every mesh of
    the model. ``holder`` (the intake's background slice runner) keeps the
    extent with the SHA-256 of the bytes it was read from, and a later call
    for a source with the same bytes takes it from there. An extent is kept
    only when the source hashed the same before and after it was read; a
    source that cannot be hashed is read as before, so a missing or
    unreadable source raises what ``source_extent`` raises.
    """
    from . import support_clearance
    from ..gcode import artifact as gcode_artifact

    async def digest():
        try:
            return await asyncio.to_thread(gcode_artifact.file_sha256, source)
        except (OSError, TypeError, ValueError):
            return None

    sha = await digest()
    extent = held_extent(getattr(holder, 'source_extent_held', None), sha)
    if extent is not None:
        return extent, True
    extent = await heavy(support_clearance.source_extent, source)
    if sha and holder is not None and isinstance(extent, dict) and await digest() == sha:
        holder.source_extent_held = (sha, copy.deepcopy(extent))
    return extent, False
