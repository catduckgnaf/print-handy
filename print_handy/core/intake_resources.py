"""Conservative offline intake budgets, checked before DOM/mesh allocation.

These are refusal limits, not a promise that every accepted mesh fits in a
particular RSS budget (component instancing and downstream slicers vary).
"""
from pathlib import Path
import functools
import hashlib
import hmac
import json
import logging
import os
import shutil
import struct
import tempfile
import contextlib
import xml.parsers.expat
import zipfile

logger = logging.getLogger(__name__)

MIB = 1024 * 1024
# The version of check_source's rules. Bump it with ANY change to what
# _check_source checks (a new check, a parser change, a refusal rule): a
# receipt written under another version is ignored, so every source is
# checked again under the new rules. The numeric limits below are recorded
# in each receipt as well, so changing a limit alone also rechecks.
CHECKER_VERSION = 1
# Signed results of a source's checks, per job folder, keyed by the source's
# SHA-256 (see check_source and source_colors.inventory).
RECEIPTS = '.source-checks'
_MAX_RECEIPT_BYTES = 16 * MIB
# No byte-size download or per-STL cap. Geometry budgets (triangles, vertices,
# estimated working storage) and zip-bomb / disk-space guards remain.
# MAX_DOWNLOAD_BYTES and MAX_STL_BYTES removed: a model the slicer can handle
# is never refused solely for its size in bytes. (#1824)
MAX_MEMBERS = 4096
# No fixed expanded, member or model-XML byte ceilings for a 3MF (#1846).
# Geometry is counted by streaming Expat; members that expand suspiciously
# far beyond their compressed sizes still fail the ZIP-bomb check.
MAX_ZIP_RATIO = 100
ZIP_RATIO_FLOOR_BYTES = MIB
# Dense float32/int32 tables plus downstream topology/instance working storage.
MAX_ESTIMATED_GEOMETRY_BYTES = 1536 * MIB
MAX_TRIANGLES = 10_000_000
MAX_VERTICES = 10_000_000
MAX_XML_ELEMENTS = 40_000_000
# Bound retained XML separately from the compact geometry arrays. Ordinary
# numeric mesh attributes have their own aggregate budget, so millions of
# valid indices do not consume the much smaller metadata allowance.
MAX_XML_ATTRIBUTE_BYTES = MIB
MAX_XML_PAYLOAD_BYTES = 64 * MIB
MAX_XML_GEOMETRY_ATTRIBUTE_BYTES = 512 * MIB
MAX_XML_TOKEN_BYTES = 4 * MIB
_GEOMETRY_FIELDS = {'vertex': frozenset(('x', 'y', 'z')),
                    'triangle': frozenset(('v1', 'v2', 'v3'))}
_CORE_NS = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02}'

CHUNK = 64 * 1024
# Not a model-size cap (#1824). A download of any size is kept when the
# volume still has this much free afterwards. Crossing it refuses the
# download and deletes the partial file, so one response cannot fill the disk.
MIN_FREE_BYTES = 512 * MIB


class IntakeLimitExceeded(ValueError):
    """Safe, user-facing refusal; no slicing or printer operation is permitted."""


def _refuse(detail, *, path=None):
    # Links and uploads use the same refusal: name the source and what was
    # measured; a linked model need not exist in the user's modeling app.
    label = f'{Path(path).name}: ' if path is not None else ''
    raise IntakeLimitExceeded(
        f'Model intake refused: {label}{detail}. Nothing was sliced or started.')


def _refuse_disk(detail):
    # The operator's volume is short of space; the model is not at fault, so the
    # mesh-editing advice in _refuse does not apply. (#1833)
    raise IntakeLimitExceeded(
        f'Model intake refused: the server is low on disk space ({detail}). '
        'Nothing was kept, sliced or started.')


_ASCII_FACET = b'endfacet'


def _stl_triangle_count(source, size, header):
    """Triangle count used by the STL geometry guard, read in bounded memory.

    A binary STL whose length matches its header count is trusted. Otherwise an
    ASCII STL is counted by its ``endfacet`` tokens, stopping as soon as the
    count passes MAX_TRIANGLES. A file with neither is sized as a binary STL
    would be, so a large malformed file cannot bypass the guard. (#1833)
    """
    if len(header) == 84:
        declared = struct.unpack('<I', header[80:84])[0]
        if 84 + 50 * declared == size:
            return declared
    count = header.count(_ASCII_FACET)
    tail = header[-(len(_ASCII_FACET) - 1):]
    while count <= MAX_TRIANGLES and (chunk := source.read(CHUNK * 16)):
        window = tail + chunk
        count += window.count(_ASCII_FACET)
        tail = window[-(len(_ASCII_FACET) - 1):]
    if count:
        return count
    return max(0, size - 84) // 50


def save_download(response, target):
    """Stream the response to disk with no byte-size cap; remove partial downloads.

    Geometry and archive-expansion guards are applied later by check_source.
    A model the slicer can handle is never refused solely for its size in bytes. (#1824)
    The stream still stops when the volume would drop below MIN_FREE_BYTES.
    """
    target = Path(target)
    parent = target.parent if str(target.parent) else Path(".")
    try:
        with target.open('wb') as output:
            while chunk := response.read(CHUNK):
                free = shutil.disk_usage(parent).free
                if free < len(chunk) + MIN_FREE_BYTES:
                    _refuse_disk(
                        f'{MIN_FREE_BYTES // MIB} MiB of free disk space must remain and '
                        'this download would use it')
                output.write(chunk)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _parse_chunk(parser, data, final):
    try:
        parser.Parse(data, final)
    except xml.parsers.expat.ExpatError as exc:
        # Preserve the existing inventory API's malformed-XML exception contract.
        from xml.etree.ElementTree import ParseError
        raise ParseError(str(exc)) from exc


def _archive_root():
    from .. import settings
    return Path(settings.current()['paths']['archive'])


def job_folder(path):
    """The job folder (``<archive>/<job>``) that holds ``path``, or None.

    Job sources live under their job folder (``source/<name>``,
    ``source/parts/<n>/<name>``, ``source/original/<name>``), and every
    process of a job (intake, audit, the slice worker) is handed a path in
    it. A path outside the archive (a test fixture, an inbox file, a fix
    workspace) has no job folder, so nothing is persisted or read for it.
    """
    try:
        root = _archive_root().resolve()
        relative = Path(path).resolve().relative_to(root)
    except Exception:  # no settings, or not under the archive: never an error here
        logger.debug('no job folder for %s', path, exc_info=True)
        return None
    if len(relative.parts) < 2:
        return None
    return root / relative.parts[0]


def file_sha256(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


@contextlib.contextmanager
def source_snapshot(path):
    """Copy one opened source file to a private path for stable processing.

    Yields None when no snapshot can be made (temporary storage full or not
    writable): the caller then does its work on the source itself, as before
    #2147, and records nothing. A snapshot problem never blocks intake.
    """
    path = Path(path)
    try:
        directory = tempfile.TemporaryDirectory(prefix='source-snapshot-')
    except OSError:
        logger.warning('no snapshot of %s: temporary storage unavailable; checking the source itself', path.name,
                       exc_info=True)
        yield None
        return
    with directory as folder:
        snapshot = Path(folder) / path.name
        try:
            with path.open('rb') as source, snapshot.open('wb') as target:
                shutil.copyfileobj(source, target, CHUNK)
        except OSError as exc:
            # The source itself unreadable is the caller's error to report, from its own read.
            if not path.is_file():
                raise
            logger.warning('no snapshot of %s (%s); checking the source itself', path.name, exc)
            snapshot = None
        yield snapshot


def read_receipt(path, name, sha256):
    """The record ``name`` this install signed in ``path``'s job folder for ``sha256``, or None.

    Signed like the mesh sidecar (mesh_sidecar.KEY_NAME): a file that merely
    sits in the folder (an extracted upload, a copied job) is not trusted.
    Missing, unreadable, unsigned, corrupt or mismatched records are None and
    the caller does the work again; this never raises.
    """
    folder = job_folder(path)
    if folder is None:
        return None
    try:
        from . import mesh_sidecar
        target = folder / RECEIPTS / name
        if target.stat().st_size > _MAX_RECEIPT_BYTES:
            return None
        envelope = json.loads(target.read_text(encoding='utf-8'))
        body, signature = envelope['body'], envelope['signature']
        key = mesh_sidecar._key(create=False)
        if (key is None or not isinstance(body, str) or not isinstance(signature, str)
                or not hmac.compare_digest(signature, mesh_sidecar._signature(key, body.encode('utf-8')))):
            return None
        record = json.loads(body)
        if not isinstance(record, dict) or record.get('sha256') != sha256:
            return None
        return record
    except Exception:
        logger.debug('source check record %s not used', name, exc_info=True)
        return None


def write_receipt(path, name, record):
    """Sign and store ``record`` as ``name`` in ``path``'s job folder; any failure is ignored.

    A read-only or full folder only means the next process does the work again.
    """
    folder = job_folder(path)
    if folder is None or code_fingerprint() is None:
        return
    try:
        from . import mesh_sidecar
        key = mesh_sidecar._key(create=True)
        if key is None:
            return
        # Key order kept: a stored manifest reads back in the order _inventory built it.
        body = json.dumps(record, separators=(',', ':'), ensure_ascii=False)
        data = json.dumps({'body': body, 'signature': mesh_sidecar._signature(key, body.encode('utf-8'))})
        target = folder / RECEIPTS / name
        target.parent.mkdir(exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix='.receipt-', suffix='.partial', dir=target.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(data)
            os.replace(temp, target)
        finally:
            Path(temp).unlink(missing_ok=True)
    except Exception:
        logger.debug('could not store source check record %s', name, exc_info=True)


def _fingerprint_sources(source_root):
    digest = hashlib.sha256()
    try:
        for item in sorted(source_root.rglob('*')):
            if item.is_file() and item.suffix in ('.py', '.json'):
                digest.update(item.relative_to(source_root).as_posix().encode('utf-8') + b'\x00')
                digest.update(item.read_bytes())
                digest.update(b'\x00')
    except OSError:
        return None
    return digest.hexdigest()


@functools.cache
def _installed_code_fingerprint():
    """Hash this install once per process; files do not change while it runs."""
    return _fingerprint_sources(Path(__file__).resolve().parent)


def code_fingerprint(root=None):
    """SHA-256 over this install's ``print_handy/core`` sources and data files.

    Receipts outlive the process and the container: a job folder written by
    one release is read by the next. CHECKER_VERSION and INVENTORY_VERSION
    are the explicit rule versions; this fingerprint is the backstop, so any
    code change in the checking and inventory modules (and everything they
    import from core) invalidates every stored record even when a version
    bump was forgotten. About 3.5 MB of source, hashed once per process.

    An explicit root is an uncached probe, useful for verifying arbitrary
    source trees. The installed tree is immutable for this process and is
    cached to avoid rehashing it for every receipt lookup.
    """
    if root is not None:
        return _fingerprint_sources(Path(root))
    return _installed_code_fingerprint()


def _rules():
    """The checker version, code fingerprint and every limit in force, read now (a change rechecks)."""
    return {'checker_version': CHECKER_VERSION, 'code': code_fingerprint(),
            **{name: globals()[name] for name in (
                'MAX_MEMBERS', 'MAX_ZIP_RATIO', 'ZIP_RATIO_FLOOR_BYTES', 'MAX_ESTIMATED_GEOMETRY_BYTES',
                'MAX_TRIANGLES', 'MAX_VERTICES', 'MAX_XML_ELEMENTS', 'MAX_XML_ATTRIBUTE_BYTES',
                'MAX_XML_PAYLOAD_BYTES', 'MAX_XML_GEOMETRY_ATTRIBUTE_BYTES', 'MAX_XML_TOKEN_BYTES')}}


def check_source(path):
    """Guard ZIP ratios, then stream geometry counts without building an XML DOM.

    A 3MF in a job folder is checked once per content (#2147): intake, the
    audit, the color inventory and the slice worker (another process) each
    asked again, about 14 s apiece on an 800k triangle model. A pass is
    recorded as a signed receipt keyed by the file's SHA-256, size and the
    rules in force (CHECKER_VERSION and the limits); a later call with the
    same bytes and rules returns at once. A refusal is never recorded, and a
    changed file hashes differently and is checked again. STL (a cheap,
    bounded guard) and sources outside a job folder are checked every time.
    """
    path = Path(path)
    if path.suffix.lower() != '.3mf' or job_folder(path) is None:
        return _check_source(path)
    with source_snapshot(path) as snapshot:
        if snapshot is None:
            return _check_source(path)
        digest = file_sha256(snapshot)
        size = snapshot.stat().st_size
        name = f'{digest}.json'
        rules = _rules()
        record = read_receipt(path, name, digest)
        if (record is not None and record.get('ok') is True and record.get('size') == size
                and record.get('checker_version') == CHECKER_VERSION and record.get('rules') == rules):
            return
        _check_source(snapshot)
        write_receipt(path, name, {'sha256': digest, 'size': size, 'checker_version': CHECKER_VERSION,
                                  'rules': rules, 'ok': True})


def _check_source(path):
    """The resource checks themselves; raises IntakeLimitExceeded on a refusal."""
    path = Path(path)
    size = path.stat().st_size
    # No overall file-size refusal. Geometry budgets and zip-bomb guards apply below.
    if path.suffix.lower() == '.stl':
        # Triangle count is the geometry guard for binary and ASCII STL alike.
        # Byte size alone never refuses. (#1824, #1833)
        with path.open('rb') as source:
            header = source.read(84)
            triangles = _stl_triangle_count(source, size, header)
            if triangles > MAX_TRIANGLES:
                _refuse(f'triangle count at least {triangles:,} exceeds {MAX_TRIANGLES:,} limit',
                        path=path)
        return
    if path.suffix.lower() != '.3mf':
        return
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > MAX_MEMBERS:
            _refuse(f'archive exceeds {MAX_MEMBERS:,} members (zip-bomb / resource guard)',
                    path=path)
        for member in members:
            # No inflated-size ceiling: geometry has its own count and
            # allocation budgets. Check every member's ratio, including
            # non-model payloads, before trusting a signed mesh sidecar.
            if member.file_size > ZIP_RATIO_FLOOR_BYTES and (
                    member.compress_size <= 0
                    or member.file_size > MAX_ZIP_RATIO * member.compress_size):
                _refuse(f'archive member {member.filename} exceeds {MAX_ZIP_RATIO}:1 '
                        'compression ratio (zip-bomb guard)', path=path)
        # Members at or below the 1 MiB per-member floor are exempt from the
        # individual ratio check. Their *combined* expansion must still be
        # backed by compressed bytes, otherwise thousands of small members
        # could declare gigabytes of decompressed data. This ratio budget
        # does not reintroduce a fixed expanded-byte limit for large meshes.
        expanded = sum(member.file_size for member in members)
        compressed = sum(member.compress_size for member in members)
        if expanded > ZIP_RATIO_FLOOR_BYTES and (
                compressed <= 0 or expanded > MAX_ZIP_RATIO * compressed):
            _refuse(f'archive exceeds aggregate {MAX_ZIP_RATIO}:1 '
                    'compression ratio (zip-bomb guard)', path=path)
        models = [i for i in members if i.filename.lower().endswith('.model')]
        recorded = _recorded_counts(path, [i.filename for i in models])
        if recorded is not None:
            return
        _stream_counts(archive, models, path=path)


def _within_limits(counts):
    primitives = counts['vertex'] + counts['triangle']
    return (counts['elements'] <= MAX_XML_ELEMENTS and counts['vertex'] <= MAX_VERTICES
            and counts['triangle'] <= MAX_TRIANGLES
            and 160 * primitives <= MAX_ESTIMATED_GEOMETRY_BYTES)


def _recorded_counts(path, model_members):
    """The combine step's recorded XML counts for this exact file, when all within limits (#1790).

    Only a pass is taken from the record: anything over a limit, or no
    usable record, streams the XML so the refusal is the one it gives.
    """
    from .mesh_sidecar import xml_counts
    counts = xml_counts(path, model_members)
    if counts is None or not _within_limits(counts):
        return None
    return counts


def _new_counts():
    return {'triangle': 0, 'vertex': 0, 'elements': 0, 'estimated_bytes': 0,
            'payload_bytes': 0, 'geometry_attribute_bytes': 0}


# The native counter (#2154) declines any markup construct (a tag, comment,
# processing instruction, CDATA section, reference or XML declaration) longer
# than this bound, and the Python path then reads the member. The Python
# token check below turns off Expat reparse deferral (#2162) and compares the
# bytes fed with CurrentByteIndex, which tracks the start of the one
# unfinished construct (text is reported as it arrives): with every construct
# shorter than a quarter of CHUNK, each CHUNK fed completes the construct it
# continues and the unfinished token stays shorter than the bound. A bound no
# larger than MAX_XML_TOKEN_BYTES therefore means the native pass can never
# skip a refusal of this check.
_NATIVE_TOKEN_BOUND = 16 * 1024
_U64_MAX = 2 ** 64 - 1


def _native_limits():
    """The limits in force as the native counter takes them, or None (Python decides)."""
    limits = (MAX_XML_ELEMENTS, MAX_VERTICES, MAX_TRIANGLES, MAX_ESTIMATED_GEOMETRY_BYTES,
              MAX_XML_ATTRIBUTE_BYTES, MAX_XML_PAYLOAD_BYTES, MAX_XML_GEOMETRY_ATTRIBUTE_BYTES,
              min(_NATIVE_TOKEN_BOUND, MAX_XML_TOKEN_BYTES, CHUNK // 4))
    if any(type(value) is not int or not 0 <= value <= _U64_MAX for value in limits):
        return None
    return limits


def _stream_counts(archive, models, *, path=None):
    """Stream every model member's XML, refusing at the first limit crossed; returns the totals.

    Each member is counted by the native counter when it is available and
    takes the member (#2154): it passes only with the exact totals the
    Python handlers reach, and declines everything else (a refusal, a parse
    error, input outside its exact subset). A declined member is read by
    the Python Expat path from the totals the earlier members left, so the
    refusal or ParseError is the one _stream_counts_python gives.
    """
    from . import xml_counts_native
    counts = _new_counts()
    for member in models:
        limits = _native_limits()
        native = None if limits is None else xml_counts_native.member_counts(archive, member, counts, limits)
        if native is not None:
            counts.update(native)
        else:
            _stream_member_python(archive, member, counts, path)
    return counts


def _stream_counts_python(archive, models, *, path=None):
    """_stream_counts with the Python Expat path for every member: the oracle and fallback."""
    counts = _new_counts()
    for member in models:
        _stream_member_python(archive, member, counts, path)
    return counts


def _stream_member_python(archive, member, counts, path):
    """Stream one model member's XML with Expat, adding to ``counts``; refuses at the first limit crossed."""
    def add_payload(size):
        counts['payload_bytes'] += size
        if counts['payload_bytes'] > MAX_XML_PAYLOAD_BYTES:
            _refuse(f'XML text and attribute content at least {counts["payload_bytes"]:,} '
                    f'bytes exceeds {MAX_XML_PAYLOAD_BYTES // MIB} MiB non-geometry limit',
                    path=path)

    def byte_length(value):
        return len(value) if value.isascii() else len(value.encode('utf-8'))

    def text(data):
        # Count whitespace too: ElementTree retains it in the DOM fallback.
        add_payload(byte_length(data))

    def start(name, attrs):
        local = name.rsplit('}', 1)[-1]
        counts['elements'] += 1
        geometry_fields = _GEOMETRY_FIELDS.get(local, ())
        # Only the fixed core geometry names are covered by the primitive
        # budget. Arbitrary names (including namespace URIs) are retained XML.
        payload = 0 if geometry_fields and name in (local, _CORE_NS + local) else byte_length(name)
        geometry_payload = 0
        for key, value in attrs.items():
            value_bytes = byte_length(value)
            if value_bytes > MAX_XML_ATTRIBUTE_BYTES:
                _refuse(f'an XML attribute value exceeds {MAX_XML_ATTRIBUTE_BYTES // MIB} MiB '
                        'limit', path=path)
            size = byte_length(key) + value_bytes
            if key in geometry_fields:
                geometry_payload += size
            else:
                payload += size
        if payload:
            add_payload(payload)
        counts['geometry_attribute_bytes'] += geometry_payload
        if counts['geometry_attribute_bytes'] > MAX_XML_GEOMETRY_ATTRIBUTE_BYTES:
            _refuse(f'XML geometry attributes at least {counts["geometry_attribute_bytes"]:,} '
                    f'bytes exceeds {MAX_XML_GEOMETRY_ATTRIBUTE_BYTES // MIB} MiB geometry attribute limit',
                    path=path)
        if counts['elements'] > MAX_XML_ELEMENTS:
            _refuse(f'XML element count at least {counts["elements"]:,} exceeds '
                    f'{MAX_XML_ELEMENTS:,} limit', path=path)
        if local in ('triangle', 'vertex'):
            counts[local] += 1
            maximum = MAX_TRIANGLES if local == 'triangle' else MAX_VERTICES
            if counts[local] > maximum:
                _refuse(f'{local} count at least {counts[local]:,} exceeds {maximum:,} limit',
                        path=path)
            # Vertex/triangle arrays, streaming parser's temporary tuple lists,
            # and one transformed copy per active instance are conservatively
            # budgeted at 160 bytes per primitive. This intentionally errs high.
            counts['estimated_bytes'] += 160
            if counts['estimated_bytes'] > MAX_ESTIMATED_GEOMETRY_BYTES:
                _refuse(f'estimated geometry allocation exceeds '
                        f'{MAX_ESTIMATED_GEOMETRY_BYTES // MIB} MiB safety ceiling '
                        f'after {counts["triangle"]:,} triangles and '
                        f'{counts["vertex"]:,} vertices', path=path)

    def doctype(*args):
        _refuse('XML document type declarations are not supported', path=path)

    parser = xml.parsers.expat.ParserCreate(namespace_separator='}')
    # Expat 2.6+ defers reparsing a long token, leaving CurrentByteIndex at the last event while `fed` grows,
    # so the token check below refused valid files with a >=64 KiB tag deep in the member (#2162). With deferral
    # off the index tracks the unfinished token. The quadratic rescan deferral guards against is bounded here:
    # this check refuses any token over MAX_XML_TOKEN_BYTES, so one token costs at most ~(4 MiB)^2 / (2*CHUNK).
    if hasattr(parser, 'SetReparseDeferralEnabled'):
        parser.SetReparseDeferralEnabled(False)
    parser.StartElementHandler = start
    parser.CharacterDataHandler = text
    parser.StartDoctypeDeclHandler = doctype
    with archive.open(member) as source:
        fed = 0
        while chunk := source.read(CHUNK):
            fed += len(chunk)
            _parse_chunk(parser, chunk, False)
            # Expat reports the byte offset of an unfinished token. Stop
            # feeding before a long name/attribute can grow without bound.
            if fed - parser.CurrentByteIndex > MAX_XML_TOKEN_BYTES:
                _refuse(f'XML token exceeds {MAX_XML_TOKEN_BYTES // MIB} MiB limit',
                        path=path)
        _parse_chunk(parser, b'', True)
