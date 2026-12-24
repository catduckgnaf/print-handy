"""Memory-bounded streaming 3MF mesh reader.

The Expat callbacks discard vertex/triangle XML elements as they arrive and
append coordinates and indices directly to compact typed buffers. Only the
small non-mesh model structure is retained for the existing 3MF resolver.
Unsupported XML is returned to ElementTree unchanged rather than partially
interpreted.
"""
from array import array
from dataclasses import dataclass, field
import io
import os
import re
import threading
import xml.etree.ElementTree as ET
from xml.parsers import expat

import numpy as np

_CORE_URI = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02'
_CORE = '{' + _CORE_URI + '}'
_MAX_VERTICES = 10_000_000
_MAX_TRIANGLES = 10_000_000
_MAX_ELEMENTS = 40_000_000
_MAX_SOURCE_BUFFER_BYTES = 1536 * 1024 * 1024


class _UnsupportedFastPath(Exception):
    """The XML is legal but outside the compact reader's exact grammar."""


@dataclass(frozen=True)
class MeshTable:
    """Array-backed mesh: float64 vertices and int32 triangle indices."""
    vertices: np.ndarray
    triangles: np.ndarray
    plain_xml: bool = field(default=False, compare=False, repr=False)
    xml_layout: tuple[str, ...] | None = field(default=None, compare=False, repr=False)

    def __eq__(self, other):
        if isinstance(other, MeshTable):
            return (np.array_equal(self.vertices, other.vertices, equal_nan=True)
                    and np.array_equal(self.triangles, other.triangles))
        if isinstance(other, tuple) and len(other) == 2:
            vertices, triangles = other
            return (list(map(tuple, self.vertices.tolist())) == vertices
                    and list(map(tuple, self.triangles.tolist())) == triangles)
        return NotImplemented

    def __len__(self):
        return len(self.triangles)

    def __bool__(self):
        return bool(len(self.triangles))

    def __iter__(self):
        # Preserve the historical unpacking shape: vertices, faces = table.
        yield _LegacyRows(self.vertices)
        yield _LegacyRows(self.triangles)

    def __getitem__(self, index):
        return _LegacyRows((self.vertices, self.triangles)[index])

    def iter_triangles(self):
        for face in self.triangles:
            yield (tuple(float(v) for v in self.vertices[int(face[0])]),
                   tuple(float(v) for v in self.vertices[int(face[1])]),
                   tuple(float(v) for v in self.vertices[int(face[2])]))

    def iter_used_vertices(self):
        """Yield referenced vertices once, in source index order."""
        if not len(self.triangles):
            return
        used = set()
        for face in self.triangles:
            used.update((int(face[0]), int(face[1]), int(face[2])))
        for index in sorted(used):
            yield tuple(float(v) for v in self.vertices[index])

    def to_legacy(self):
        """Compatibility conversion; avoid in intake and large-geometry paths."""
        return [[tuple(point) for point in tri] for tri in self.iter_triangles()]


class _LegacyRows:
    """Lazy tuple rows for indexed legacy callers, without copying the mesh."""
    def __init__(self, rows):
        self.rows = rows

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index):
        row = self.rows[index]
        return _LegacyRows(row) if isinstance(index, slice) else tuple(row.tolist())

    def __iter__(self):
        return (tuple(row.tolist()) for row in self.rows)


def validate_geometry_budget(vertices, faces, instances=1,
                             ceiling=_MAX_SOURCE_BUFFER_BYTES):
    """Conservative compact + topology estimate for all emitted instances."""
    estimate = (vertices * 24 + faces * 120) * max(1, instances)
    if estimate > ceiling:
        raise ValueError(f'estimated geometry allocation {estimate} exceeds {ceiling} byte ceiling')
    return estimate


def _et_name(name):
    if '}' in name:
        uri, local = name.rsplit('}', 1)
        return '{' + uri + '}' + local
    return name


_CANONICAL_BUFFER_MAX_BYTES = 4 * 1024 * 1024
_CANONICAL_CHUNK_BYTES = 256 * 1024
# One element or the whitespace between two elements. Longer than this, and
# the member is not the compact canonical grammar: decline to Expat.
_CANONICAL_CARRY_MAX = 1024 * 1024
# The member outside its mesh bodies, kept to rebuild the model structure.
# The whole-buffer parser never holds more than its own cap, so a member whose
# structure alone is larger is left to Expat rather than buffered here.
_CANONICAL_SKELETON_MAX = 4 * 1024 * 1024
_WS_ONLY_RE = re.compile(rb'[ \t\r\n]*')
_XMLNS_PREFIX_RE = re.compile(
    rb'xmlns:([A-Za-z_][\w.-]*)[ \t\r\n]*=[ \t\r\n]*(?:"([^"]*)"|\x27([^\x27]*)\x27)'
)
_NON_BARE_MESH_RE = re.compile(rb'<mesh(?=[ \t\r\n/])')
_MESH_OPEN_RE = re.compile(rb'[<:]mesh')
_CORE_URI_BYTES = _CORE_URI.encode('ascii')
_VERTEX_ALLOWED = bytes(range(256)).translate(None, b'0123456789.-+eE\n')
_TRIANGLE_ALLOWED = bytes(range(256)).translate(None, b'0123456789\n')
_PREFIX_MARKS = (b':mesh', b':vertex', b':triangle', b':vertices', b':triangles')
# Triangle paint (#2168). One ``paint_color`` after ``v3`` is the form Bambu
# and Orca write; with it removed the triangle is the plain grammar. Anchoring
# on ``v3`` and the element end keeps a repeated or misplaced attribute in the
# text, so such a member still declines to Expat.
_PAINT_MARK = b' paint_color="'
_PAINT_COLOR_RE = re.compile(rb'( v3="[0-9]{1,10}") paint_color="[0-9A-Fa-f]*"(?=[ \t\r\n]*/>)')
# A vertex or triangle element outside every mesh, in any namespace: the
# Expat reader has rules for it that the structure parse does not repeat.
_PRIMITIVE_TAG_RE = re.compile(rb'<(?:[^\s<>/:]+:)?(?:vertex|triangle)(?=[\s/>])')
_XML_ENCODING_RE = re.compile(rb'<\?xml[^>]*?encoding[ \t\r\n]*=[ \t\r\n]*["\x27]([^"\x27]*)["\x27]')
_BOM = (b'\xff\xfe', b'\xfe\xff', b'\xef\xbb\xbf')
_MESH_CLOSE = b'</mesh>'
_OVERLAP = 24


def _parse_block_gap(gap: bytes, open_tag: bytes) -> bytes | None:
    pre, sep, post = gap.partition(b'/>')
    if not sep or not _WS_ONLY_RE.fullmatch(pre) or not post.endswith(open_tag):
        return None
    mid = post[:-len(open_tag)]
    return mid if _WS_ONLY_RE.fullmatch(mid) else None


class _NewlineNorm:
    """XML 1.0 newline normalization for a mesh body split across chunks."""

    def __init__(self):
        self.pending_cr = False

    def feed(self, data: bytes) -> bytes:
        if self.pending_cr:
            data = b'\r' + data
            self.pending_cr = False
        if data.endswith(b'\r'):
            self.pending_cr = True
            data = data[:-1]
        if b'\r' in data:
            data = data.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        return data

    def finish(self) -> bytes:
        if self.pending_cr:
            self.pending_cr = False
            return b'\n'
        return b''


class _RewindReader:
    """Chunk source that can be read twice: an in-memory buffer, or a seekable stream."""

    def __init__(self, source):
        self.chunk_size = max(1, int(_CANONICAL_CHUNK_BYTES))
        self._pos = 0
        if isinstance(source, (bytes, bytearray, memoryview)):
            self._view = memoryview(source)
            self._stream = None
        else:
            self._view = None
            self._stream = source

    def read(self):
        n = self.chunk_size
        if self._view is not None:
            if self._pos >= len(self._view):
                return b''
            end = min(len(self._view), self._pos + n)
            chunk = self._view[self._pos:end].tobytes()
            self._pos = end
            return chunk
        return self._stream.read(n) or b''

    def rewind(self):
        self._pos = 0
        if self._view is not None:
            return True
        try:
            self._stream.seek(0)
        except (OSError, AttributeError, ValueError):
            return False
        return True


class _MeshParts:
    __slots__ = (
        'mesh_text', 'verts_text', 'v_mid', 'v_raw', 'v_have', 'v_uniform', 'v_tail', 'v_pending_pre',
        'verts_tail', 'tris_text', 't_mid', 't_raw', 't_have', 't_uniform', 't_tail', 't_pending_pre',
        'tris_tail', 'n_verts', 'n_tris', 'painted',
    )

    def __init__(self):
        self.mesh_text = b''
        self.verts_text = b''
        self.v_mid = b''
        self.v_raw = b''
        self.v_have = False
        self.v_uniform = True
        self.v_tail = b''
        self.v_pending_pre = b''
        self.verts_tail = b''
        self.tris_text = b''
        self.t_mid = b''
        self.t_raw = b''
        self.t_have = False
        self.t_uniform = True
        self.t_tail = b''
        self.t_pending_pre = b''
        self.tris_tail = b''
        self.n_verts = 0
        self.n_tris = 0
        self.painted = False


class _DeclGate:
    """Allow one leading ``<?xml ...?>`` and no other processing instruction."""

    def __init__(self):
        self.buf = bytearray()
        self.done = False

    def feed(self, data: bytes) -> bool:
        if self.done:
            return True
        self.buf += data
        raw = bytes(self.buf)
        stripped = raw.lstrip()
        if not stripped:
            return len(self.buf) <= _CANONICAL_CARRY_MAX
        if b'<?xml'.startswith(stripped) and not stripped.startswith(b'<?xml'):
            return len(stripped) <= 8
        if stripped.startswith(b'<?') and not stripped.startswith(b'<?xml'):
            return False
        if not stripped.startswith(b'<?'):
            self.done = True
            self.buf.clear()
            return b'<?' not in stripped
        end = stripped.find(b'?>')
        if end == -1:
            return len(stripped) <= 65536
        if b'<?' in stripped[end + 2:]:
            return False
        self.done = True
        self.buf.clear()
        return True


def _window_forbidden(window: bytes) -> bool:
    # ``&`` is checked per mesh body in ``_pump``: entities outside the meshes
    # land in the skeleton, which ``ET.fromstring`` decodes like the reference.
    if b'\x00' in window or b'<!' in window:
        return True
    if any(mark in window for mark in _PREFIX_MARKS):
        return True
    return _NON_BARE_MESH_RE.search(window) is not None


def _feed_mesh_bytes(buf: bytearray, raw: bytes, normalizer: _NewlineNorm) -> bool:
    """Append ``raw``, normalizing newlines only before ``</mesh>``.

    Returns True while a later chunk can still be inside the mesh body.
    """
    if not raw:
        return True
    overlap = min(len(_MESH_CLOSE) - 1, len(buf))
    window = (bytes(buf[-overlap:]) if overlap else b'') + raw
    rel = window.find(_MESH_CLOSE)
    if rel == -1:
        buf += normalizer.feed(raw)
        return True
    # Body bytes are the part of ``raw`` before the close tag. When the tag
    # began in ``buf`` there are none here: every body byte, and any CR the
    # normalizer held, came in an earlier chunk that ended inside the tag.
    # One path for both cases: normalize the body with the pending state,
    # then append the close tag and what follows it unchanged.
    body_end = max(rel - overlap, 0)
    buf += normalizer.feed(raw[:body_end])
    buf += normalizer.finish()
    buf += raw[body_end:]
    return False


def _partial_tag_len(buf: bytearray, tag: bytes) -> int:
    limit = min(len(buf), len(tag) - 1)
    if not limit:
        return 0
    tail = bytes(buf[-limit:])
    for size in range(limit, 0, -1):
        piece = tail[-size:]
        if tag.startswith(piece):
            return size
    return 0


def _take_ws_tag(buf: bytearray, tag: bytes, eof: bool):
    idx = buf.find(tag)
    lt = buf.find(b'<')
    if idx != -1 and lt == idx:
        if idx > _CANONICAL_CARRY_MAX:
            return 'bad', b'', 0
        ws = bytes(buf[:idx])
        if not _WS_ONLY_RE.fullmatch(ws):
            return 'bad', b'', 0
        return 'ok', ws, idx + len(tag)
    if lt != -1:
        if lt > _CANONICAL_CARRY_MAX or not _WS_ONLY_RE.fullmatch(bytes(buf[:lt])):
            return 'bad', b'', 0
        tail = bytes(buf[lt:])
        if not eof and len(tail) < len(tag) and tag.startswith(tail) and len(buf) <= _CANONICAL_CARRY_MAX:
            return 'need', b'', 0
        return 'bad', b'', 0
    if not _WS_ONLY_RE.fullmatch(bytes(buf)):
        return 'bad', b'', 0
    if eof or len(buf) > _CANONICAL_CARRY_MAX:
        return 'bad', b'', 0
    return 'need', b'', 0


def _analyze_run(block: bytes, kind: str, extract_only: bool = False):
    """One ``/>``-terminated run of canonical vertex or triangle elements, or None.

    ``extract_only`` skips the grammar checks the counting pass already made.
    Uniform files validate each distinct inter-element gap once: the hot path
    is a single ``_parse_block_gap``, not one regex per triangle.
    """
    if kind == 'v':
        opener = b'<vertex x='
        sep_a, sep_b = b' y=', b' z='
        allowed = b'0123456789.-+eE'
        limit = None
    else:
        opener = b'<triangle v1='
        sep_a, sep_b = b' v2=', b' v3='
        allowed = b'0123456789'
        limit = 10
    painted = False
    if kind == 't' and _PAINT_MARK in block:
        # Painted triangles (#2168): read the indices as the plain grammar.
        # The member's tables then carry no layout, as from Expat.
        plain = _PAINT_COLOR_RE.sub(rb'\1', block)
        painted = len(plain) != len(block)
        block = plain
    if not block.endswith(b'/>') or (not extract_only and b"'" in block):
        return None
    parts = block.split(b'"')
    if len(parts) < 7 or (len(parts) - 1) % 6 != 0:
        return None
    count = (len(parts) - 1) // 6
    if extract_only:
        return {
            'n': count, 'vals': parts[1::2], 'leading': b'', 'opener': opener,
            'tail_pre': b'', 'raw_gap': None, 'force_nonuniform': False, 'painted': painted,
        }
    if not parts[0].endswith(opener):
        return None
    leading = parts[0][:-len(opener)]
    if not _WS_ONLY_RE.fullmatch(leading):
        return None
    pre, sep, post = parts[-1].partition(b'/>')
    if not sep or post or not _WS_ONLY_RE.fullmatch(pre):
        return None
    for index in range(count):
        base = index * 6
        if parts[base + 2] != sep_a or parts[base + 4] != sep_b:
            return None
    raw_gap = None
    force_nonuniform = False
    if count > 1:
        first_gap = None
        for index in range(count - 1):
            gap = parts[index * 6 + 6]
            if first_gap is None:
                first_gap = gap
                if _parse_block_gap(gap, opener) is None:
                    return None
            elif gap != first_gap:
                force_nonuniform = True
                if _parse_block_gap(gap, opener) is None:
                    return None
        if not force_nonuniform:
            raw_gap = first_gap
    vals = parts[1::2]
    if limit is not None:
        for value in vals:
            if len(value) > limit:
                return None
    joined = b'\n'.join(vals)
    if not joined or joined.startswith(b'\n') or joined.endswith(b'\n') or b'\n\n' in joined:
        return None
    if joined.translate(None, allowed + b'\n'):
        return None
    return {
        'n': count, 'leading': leading, 'vals': vals, 'opener': opener, 'tail_pre': pre,
        'raw_gap': raw_gap, 'force_nonuniform': force_nonuniform, 'painted': painted,
    }


def _note_raw_gap(acc: _MeshParts, kind: str, raw_gap: bytes, opener: bytes) -> bool:
    """Record one full inter-element gap. Raw bytes decide uniformity, like ``set(gaps)``."""
    mid = _parse_block_gap(raw_gap, opener)
    if mid is None:
        return False
    if kind == 'v':
        if not acc.v_have:
            acc.v_mid = mid
            acc.v_raw = raw_gap
            acc.v_have = True
        elif raw_gap != acc.v_raw:
            acc.v_uniform = False
    elif not acc.t_have:
        acc.t_mid = mid
        acc.t_raw = raw_gap
        acc.t_have = True
    elif raw_gap != acc.t_raw:
        acc.t_uniform = False
    return True


def _track_layout(acc: _MeshParts, info, kind: str) -> bool:
    """Stitch within-run gaps to the gap that crosses a chunk cut (the ``/>`` we split on)."""
    opener = info['opener']
    if kind == 'v':
        seen = acc.n_verts
        pending = acc.v_pending_pre
    else:
        seen = acc.n_tris
        pending = acc.t_pending_pre
    if seen:
        cross = pending + b'/>' + info['leading'] + opener
        if not _note_raw_gap(acc, kind, cross, opener):
            return False
    elif kind == 'v':
        acc.verts_text = info['leading']
    else:
        acc.tris_text = info['leading']
    if info['force_nonuniform']:
        if kind == 'v':
            acc.v_uniform = False
        else:
            acc.t_uniform = False
    elif info['raw_gap'] is not None and not _note_raw_gap(acc, kind, info['raw_gap'], opener):
        return False
    if kind == 'v':
        acc.v_pending_pre = info['tail_pre']
    else:
        acc.t_pending_pre = info['tail_pre']
    return True


def _store_values(target, kind: str, vals) -> bool:
    count = len(vals) // 3
    joined = b'\n'.join(vals)
    try:
        text = joined.decode('ascii')
    except UnicodeDecodeError:
        return False
    if kind == 'v':
        try:
            parsed = np.fromstring(text + '\n0', dtype=np.float64, sep='\n')
        except ValueError:
            return False
        if len(parsed) != len(vals) + 1:
            return False
        off = target[2]
        target[0][off:off + count] = parsed[:-1].reshape((count, 3))
        target[2] = off + count
        return True
    try:
        parsed = np.fromstring(text + '\n0', dtype=np.int64, sep='\n')
    except ValueError:
        return False
    if len(parsed) != len(vals) + 1:
        return False
    body = parsed[:-1]
    if body.size and (int(body.min()) < 0 or int(body.max()) > 2_147_483_647):
        return False
    off = target[3]
    target[1][off:off + count] = body.reshape((count, 3))
    target[3] = off + count
    return True


def _accept_run(acc: _MeshParts, info, kind: str, target, filling: bool = False) -> bool:
    if not filling and not _track_layout(acc, info, kind):
        return False
    if target is not None and not _store_values(target, kind, info['vals']):
        return False
    if info['painted']:
        acc.painted = True
    if kind == 'v':
        acc.n_verts += info['n']
    else:
        acc.n_tris += info['n']
    return True


def _element_cut(buf: bytearray, end_tag: bytes):
    """``(end tag offset, last ``/>`` of the next run)``; the cut is None to decline.

    The first element, with the whitespace before it, must fit in
    ``_CANONICAL_CARRY_MAX``. A longer one, or a longer run of whitespace
    before the end tag, is not the compact grammar and goes to Expat.
    """
    end_at = buf.find(end_tag)
    search_end = end_at if end_at != -1 else len(buf)
    first = buf.find(b'/>', 0, search_end)
    if first == -1:
        if end_at > _CANONICAL_CARRY_MAX:
            return end_at, None
        return end_at, -1
    if first + 2 > _CANONICAL_CARRY_MAX:
        return end_at, None
    cap = search_end
    bound = max(first + 2, max(1, int(_CANONICAL_CHUNK_BYTES)))
    if bound < cap:
        cap = bound
    return end_at, buf.rfind(b'/>', 0, cap)


def _canonical_mesh_order(root):
    """``(object ids in mesh order, skeleton element count)`` or None.

    The same walk ``_parse_canonical_buffer`` uses: one mesh per direct
    object child of ``resources``, core tags only.
    """
    if root.tag != _CORE + 'model':
        return None
    object_ids = set()
    obj_mesh_counts = {}
    mesh_order = []
    element_total = 0

    def walk(elem, parent_tag, current_oid):
        nonlocal element_total
        element_total += 1
        local = elem.tag.rsplit('}', 1)[-1]
        if local == 'object' and elem.tag != _CORE + 'object':
            return False
        next_oid = current_oid
        if elem.tag == _CORE + 'object':
            if parent_tag != _CORE + 'resources':
                return False
            oid = elem.get('id')
            if not oid or oid in object_ids:
                return False
            object_ids.add(oid)
            obj_mesh_counts[oid] = 0
            next_oid = oid
        elif elem.tag == _CORE + 'mesh':
            if parent_tag != _CORE + 'object' or current_oid is None:
                return False
            obj_mesh_counts[current_oid] += 1
            if obj_mesh_counts[current_oid] != 1:
                return False
            mesh_order.append(current_oid)
        for child in elem:
            if not walk(child, elem.tag, next_oid):
                return False
        return True

    if not walk(root, None, None):
        return None
    return mesh_order, element_total


def _xmlns_refused(skeleton: bytes) -> bool:
    """True for a prefixed core namespace declaration, or one the bytes cannot show.

    Prefixed core tags keep the strict-reader fallback. A URI written with an
    entity (``&#104;ttp://...``) is only core after decoding, so any ``&`` in
    a prefixed declaration declines rather than being compared byte-wise.
    """
    if b'xmlns:' in skeleton:
        for _pfx, quoted_a, quoted_b in _XMLNS_PREFIX_RE.findall(skeleton):
            value = quoted_a or quoted_b
            if value == _CORE_URI_BYTES or b'&' in value:
                return True
    return False


def _decoded_text_has_cr(skeleton: bytes, root) -> bool:
    """True when a character reference left a CR in element text outside the meshes.

    ``ET.tostring`` writes that CR raw, so a consumer re-parsing the structure
    reads LF where ElementTree on the member itself keeps CR. A literal CR is
    already LF after parsing; only ``&#13;`` or ``&#xD;`` can leave one, so a
    skeleton without ``&#`` skips the walk.
    """
    if b'&#' not in skeleton:
        return False
    return any('\r' in (elem.text or '') or '\r' in (elem.tail or '') for elem in root.iter())


def _painted_structure_refused(skeleton: bytes) -> bool:
    """True when Expat would decline a painted member for something outside its meshes.

    A painted member's reference is the Expat reader (#2168). These are its
    rules about the structure that the plain reader's own checks do not
    repeat: ``skeleton`` is the member with each mesh body cut to ``<mesh/>``.
    """
    declared = _XML_ENCODING_RE.match(skeleton)
    if declared is not None and declared.group(1).lower() != b'utf-8':
        return True
    if _PRIMITIVE_TAG_RE.search(skeleton):
        return True
    # The mesh bodies hold no ``&``; an empty body keeps each mesh region's
    # start and end where the scan over the whole member finds them.
    return b'&' in skeleton and _MeshEntityScan().feed(skeleton.replace(b'<mesh/>', b'<mesh></mesh>'))


def _bind_painted(skeleton: bytes, meshes: list):
    """``(tables, structure)`` as Expat returns them for a painted member, or None.

    ``meshes`` holds ``(vertices, triangles)`` arrays in document order, read
    by the native reader. A ceiling that would be crossed is a decline too:
    Expat then raises its own error.
    """
    if _painted_structure_refused(skeleton) or _xmlns_refused(skeleton):
        return None
    try:
        root = ET.fromstring(skeleton)
    except ET.ParseError:
        return None
    if _decoded_text_has_cr(skeleton, root):
        return None
    ordered = _canonical_mesh_order(root)
    if ordered is None or len(ordered[0]) != len(meshes):
        return None
    mesh_order, element_total = ordered
    vertex_total = face_total = 0
    tables = {}
    for oid, (vertices, triangles) in zip(mesh_order, meshes, strict=True):
        if not len(vertices) or not len(triangles):
            return None
        element_total += 2 + len(vertices) + len(triangles)
        vertex_total += len(vertices)
        face_total += len(triangles)
        if (element_total > _MAX_ELEMENTS or vertex_total > _MAX_VERTICES or face_total > _MAX_TRIANGLES
                or (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES):
            return None
        tables[oid] = MeshTable(vertices, triangles)
    return tables, ET.tostring(root, encoding='utf-8', xml_declaration=True)


def _read_native(data):
    """``(skeleton, meshes, painted)`` from the native reader (#2168), or None for the Python readers.

    ``meshes`` holds ``(vertices, triangles)`` arrays in document order.
    """
    from . import mesh_member_native
    read = mesh_member_native.read(data, (_MAX_VERTICES, _MAX_TRIANGLES, _MAX_SOURCE_BUFFER_BYTES))
    if read is None:
        return None
    skeleton, arrays, painted = read
    meshes = [
        (np.frombuffer(vertices, dtype=np.float64).reshape((-1, 3)),
         np.frombuffer(triangles, dtype=np.int32).reshape((-1, 3)))
        for vertices, triangles in arrays
    ]
    return skeleton, meshes, painted


def _native_first(data):
    """``(result, values)`` from the native reader's one pass over ``data`` (#2168).

    ``result`` is the finished ``(tables, structure)`` of a painted member, or
    None. ``values`` is the meshes of a member without paint, for the plain
    reader to take in place of its fill pass (it still decides the member and
    records its layout), or None.
    """
    native = _read_native(data)
    if native is None:
        return None, None
    skeleton, meshes, painted = native
    if painted:
        return _bind_painted(skeleton, meshes), None
    return None, meshes


def _values_fit(specs, values) -> bool:
    """True when the native reader's meshes are the ones the counting pass laid out."""
    return len(values) == len(specs) and all(
        vertices.shape == spec[1].shape and triangles.shape == spec[2].shape
        for spec, (vertices, triangles) in zip(specs, values, strict=True)
    )


def _layout_of(acc: _MeshParts):
    if not (acc.v_uniform and acc.t_uniform):
        return None
    try:
        return (
            acc.mesh_text.decode('ascii'), acc.verts_text.decode('ascii'), acc.verts_tail.decode('ascii'),
            (acc.v_mid if acc.v_have else b'').decode('ascii'), acc.v_tail.decode('ascii'),
            acc.tris_text.decode('ascii'), acc.tris_tail.decode('ascii'),
            (acc.t_mid if acc.t_have else b'').decode('ascii'), acc.t_tail.decode('ascii'),
        )
    except UnicodeDecodeError:
        return None


def _bind_chunked_meshes(skeleton: bytes, meshes: list):
    if _xmlns_refused(skeleton):
        return None
    try:
        root = ET.fromstring(skeleton)
    except ET.ParseError:
        return None
    if _decoded_text_has_cr(skeleton, root):
        return None
    ordered = _canonical_mesh_order(root)
    if ordered is None or len(ordered[0]) != len(meshes):
        return None
    mesh_order, element_total = ordered
    # Validate every mesh and the member-wide ceilings before allocating any
    # array, so an oversized later mesh is refused with nothing allocated.
    vertex_total = face_total = 0
    checked = []
    for oid, acc in zip(mesh_order, meshes, strict=True):
        if acc.n_verts < 1 or acc.n_tris < 1:
            return None
        element_total += 2 + acc.n_verts + acc.n_tris
        if element_total > _MAX_ELEMENTS:
            raise ValueError('3MF XML element count exceeds hard safety ceiling')
        vertex_total += acc.n_verts
        if vertex_total > _MAX_VERTICES or (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES:
            raise ValueError('3MF source geometry exceeds hard safety ceiling')
        face_total += acc.n_tris
        if face_total > _MAX_TRIANGLES or (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES:
            raise ValueError('3MF source geometry exceeds hard safety ceiling')
        layout = _layout_of(acc)
        if acc.v_uniform and acc.t_uniform and layout is None:
            return None
        checked.append((oid, acc.n_verts, acc.n_tris, layout))
    specs = [
        (oid, np.empty((n_verts, 3), dtype=np.float64), np.empty((n_tris, 3), dtype=np.int32), layout)
        for oid, n_verts, n_tris, layout in checked
    ]
    structure = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    return structure, specs


def _close_filled_mesh(target) -> bool:
    if target[2] != len(target[0]) or target[3] != len(target[1]):
        return False
    tris = target[1]
    if not len(tris):
        return False
    lo = int(tris.min())
    hi = int(tris.max())
    return lo >= 0 and hi < len(target[0]) and hi <= 2_147_483_647


class _Scan:
    __slots__ = (
        'skeleton', 'meshes', 'state', 'acc', 'target', 'targets', 'mesh_i', 'normalizing', 'filling',
    )

    def __init__(self, targets):
        self.skeleton = bytearray()
        self.meshes = []
        self.state = 'seek'
        self.acc = None
        self.target = None
        self.targets = targets
        self.mesh_i = 0
        self.normalizing = False
        self.filling = targets is not None


def _add_skeleton(ctx: _Scan, data) -> bool:
    """Keep non-mesh bytes for the structure; False (decline) past ``_CANONICAL_SKELETON_MAX``."""
    if len(ctx.skeleton) + len(data) > _CANONICAL_SKELETON_MAX:
        return False
    ctx.skeleton += data
    return True


def _pump(ctx: _Scan, buf: bytearray, eof: bool, normalizer: _NewlineNorm):
    while True:
        if ctx.state != 'seek':
            close = buf.find(_MESH_CLOSE)
            region = buf if close == -1 else buf[:close]
            # Every mesh body byte passes here before it is consumed; an
            # entity in a body is not the canonical grammar.
            if b'<mesh' in region or b'&' in region:
                return None
        if ctx.state == 'seek':
            idx = buf.find(b'<mesh>')
            if idx != -1:
                if not _add_skeleton(ctx, buf[:idx]):
                    return None
                rest = bytes(buf[idx + 6:])
                del buf[:]
                ctx.acc = _MeshParts()
                ctx.meshes.append(ctx.acc)
                if ctx.targets is None:
                    ctx.target = None
                else:
                    if ctx.mesh_i >= len(ctx.targets):
                        return None
                    ctx.target = ctx.targets[ctx.mesh_i]
                ctx.normalizing = _feed_mesh_bytes(buf, rest, normalizer)
                ctx.state = 'head'
                continue
            hold = 0 if eof else _partial_tag_len(buf, b'<mesh>')
            if hold and len(buf) > hold:
                if not _add_skeleton(ctx, buf[:-hold]):
                    return None
                del buf[:-hold]
            if not hold:
                if not _add_skeleton(ctx, buf):
                    return None
                del buf[:]
            if eof:
                if buf:
                    if not _add_skeleton(ctx, buf):
                        return None
                    del buf[:]
                ctx.state = 'done'
                return 'done'
            return 'need'
        if ctx.state == 'head':
            status, ws, end = _take_ws_tag(buf, b'<vertices>', eof)
            if status == 'need':
                return 'need'
            if status != 'ok':
                return None
            ctx.acc.mesh_text = ws
            del buf[:end]
            ctx.state = 'verts'
            continue
        if ctx.state in ('verts', 'tris'):
            kind = 'v' if ctx.state == 'verts' else 't'
            end_tag = b'</vertices>' if kind == 'v' else b'</triangles>'
            end_at, cut = _element_cut(buf, end_tag)
            if cut is None:
                return None
            if cut != -1:
                info = _analyze_run(bytes(buf[:cut + 2]), kind, extract_only=ctx.filling)
                if info is None or not _accept_run(ctx.acc, info, kind, ctx.target, ctx.filling):
                    return None
                del buf[:cut + 2]
                continue
            if end_at != -1:
                if not _WS_ONLY_RE.fullmatch(bytes(buf[:end_at])):
                    return None
                if kind == 'v':
                    ctx.acc.v_tail = bytes(buf[:end_at])
                    ctx.state = 'between'
                else:
                    ctx.acc.t_tail = bytes(buf[:end_at])
                    ctx.state = 'after'
                del buf[:end_at + len(end_tag)]
                continue
            if eof or len(buf) > _CANONICAL_CARRY_MAX:
                return None
            return 'need'
        if ctx.state == 'between':
            status, ws, end = _take_ws_tag(buf, b'<triangles>', eof)
            if status == 'need':
                return 'need'
            if status != 'ok':
                return None
            ctx.acc.verts_tail = ws
            del buf[:end]
            ctx.state = 'tris'
            continue
        status, ws, end = _take_ws_tag(buf, _MESH_CLOSE, eof)
        if status == 'need':
            return 'need'
        if status != 'ok':
            return None
        ctx.acc.tris_tail = ws
        del buf[:end]
        if ctx.target is not None and not _close_filled_mesh(ctx.target):
            return None
        if not _add_skeleton(ctx, b'<mesh/>'):
            return None
        ctx.mesh_i += 1
        ctx.acc = None
        ctx.target = None
        ctx.normalizing = False
        ctx.state = 'seek'
        continue


def _drive(reader: _RewindReader, targets):
    normalizer = _NewlineNorm()
    decl = _DeclGate()
    ctx = _Scan(targets)
    buf = bytearray()
    overlap = b''
    raw = reader.read()
    if not raw:
        return None
    if len(raw) < 3 and raw[:1] in (b'\xef', b'\xfe', b'\xff'):
        extra = bytearray(raw)
        while len(extra) < 3:
            more = reader.read()
            if not more:
                break
            extra += more
        raw = bytes(extra)
    if raw.startswith(_BOM):
        return None
    while True:
        eof = not raw
        if not eof:
            window = overlap + raw
            if _window_forbidden(window):
                return None
            if decl.done and (b'<?' in raw or (overlap.endswith(b'<') and raw.startswith(b'?'))):
                return None
            if not decl.feed(raw):
                return None
            overlap = raw[-_OVERLAP:]
            if ctx.normalizing:
                ctx.normalizing = _feed_mesh_bytes(buf, raw, normalizer)
            else:
                buf += raw
        elif ctx.normalizing:
            buf += normalizer.finish()
            ctx.normalizing = False
        status = _pump(ctx, buf, eof, normalizer)
        if status is None:
            return None
        if status == 'done':
            if not ctx.meshes:
                return None
            return bytes(ctx.skeleton), ctx.meshes
        if eof:
            return None
        raw = reader.read()


def _parse_canonical_chunked(reader: _RewindReader, values=None):
    """Two streaming passes: count and lay out, then fill preallocated arrays.

    Each pass cuts the mesh body on ``/>`` so a chunk boundary inside an
    element stays in a bounded carry buffer instead of the whole member.

    ``values`` is the member's meshes as the native reader already read them
    (#2168), or None. They stand in for the fill pass when they are the meshes
    the counting pass laid out: the native reader passes a member only when
    every value parses and every index is in range, which is all the fill
    pass adds to the counting pass.
    """
    scanned = _drive(reader, None)
    if scanned is None:
        return None
    skeleton, meshes = scanned
    # One painted mesh makes the whole member Expat's to match (#2168): its
    # structure rules apply, its ceilings raise from Expat, and no table
    # carries a layout.
    painted = any(acc.painted for acc in meshes)
    if painted and _painted_structure_refused(skeleton):
        return None
    try:
        bound = _bind_chunked_meshes(skeleton, meshes)
    except ValueError:
        if painted:
            return None
        raise
    if bound is None:
        return None
    structure, specs = bound
    if values is not None and not painted and _values_fit(specs, values):
        return {
            oid: MeshTable(vertices, triangles, plain_xml=True, xml_layout=layout)
            for (oid, _v, _t, layout), (vertices, triangles) in zip(specs, values, strict=True)
        }, structure
    if not reader.rewind():
        return None
    targets = [[vertices, triangles, 0, 0] for _oid, vertices, triangles, _layout in specs]
    if _drive(reader, targets) is None:
        return None
    tables = {}
    for (oid, vertices, triangles, layout), target in zip(specs, targets, strict=True):
        if not _close_filled_mesh(target):
            return None
        if painted:
            tables[oid] = MeshTable(vertices, triangles)
        else:
            tables[oid] = MeshTable(vertices, triangles, plain_xml=True, xml_layout=layout)
    return tables, structure


def _parse_canonical_stream(data, values=None):
    return _parse_canonical_chunked(_RewindReader(data), values)


def _stream_is_rewindable(data) -> bool:
    seekable = getattr(data, 'seekable', None)
    if not callable(seekable):
        return False
    try:
        return bool(seekable())
    except (OSError, ValueError):
        return False


def _parse_canonical_member(data, want_triangles=True, values=None):
    """Parse canonical ASCII 3MF mesh payloads without per-tag Expat callbacks (#1779).

    Members up to ``_CANONICAL_BUFFER_MAX_BYTES`` use one split of the buffer.
    Larger members are parsed in ``/>``-aligned chunks into preallocated
    vertex and triangle arrays (#2023), which keeps the large-mesh memory
    contract instead of peaking near 12x the member size. Streamed ZIP
    members take the chunked path directly.

    Returns ``(tables, structure_bytes)`` identical to Expat ``_parse_member``
    for plain double-quoted ``<vertex x= y= z=/><triangle v1= v2= v3=/>`` bodies,
    or ``None`` when any non-canonical construct appears (entities inside a mesh, comments,
    non-ASCII, single quotes, extra attributes, unexpected elements) so
    the Expat path decides identically. Safety ceilings still raise ``ValueError``.

    A triangle may carry one ``paint_color`` after ``v3`` (#2168). Such a member
    returns what Expat returns for it: tables without the plain layout. Anything
    Expat would decline or raise for a painted member is a decline here.
    """
    if not want_triangles:
        return None
    if isinstance(data, (bytes, bytearray, memoryview)):
        if len(data) <= _CANONICAL_BUFFER_MAX_BYTES:
            raw = data if isinstance(data, bytes) else bytes(data)
            return _parse_canonical_buffer(raw, values)
        return _parse_canonical_chunked(_RewindReader(data), values)
    return None


def _read_buffer_values(v_joined: bytes, t_joined: bytes, n_verts: int, n_tris: int):
    """``(vertices, triangles)`` parsed from one mesh's joined values, or None."""
    try:
        v_arr = np.fromstring(v_joined.decode('ascii') + '\n0', dtype=np.float64, sep='\n')
        if len(v_arr) != 3 * n_verts + 1:
            return None
        vertices = v_arr[:-1].reshape((n_verts, 3))

        tris64 = np.fromstring(t_joined.decode('ascii') + '\n0', dtype=np.int64, sep='\n')
        if len(tris64) != 3 * n_tris + 1:
            return None
    except ValueError:
        return None
    tris64 = tris64[:-1].reshape((n_tris, 3))
    if int(tris64.min()) < 0 or int(tris64.max()) >= n_verts or int(tris64.max()) > 2_147_483_647:
        return None
    return vertices, tris64.astype(np.int32)


def _parse_canonical_buffer(raw, values=None):
    """One split of the buffer; see ``_parse_canonical_member``.

    ``values`` is the member's meshes as the native reader already read them
    (#2168), or None. A mesh whose native arrays have the shape this parse
    counted takes them in place of its own value parse: the native reader
    passes a member only when every value parses and every index is in range,
    which is all that parse adds to the checks above it.
    """
    # Entities are refused per mesh body below. Outside the meshes they stay
    # in the skeleton, which ``ET.fromstring`` decodes like the reference.
    if b'\x00' in raw or b'<!' in raw:
        return None
    if raw.startswith(_BOM):
        return None
    if b'<?' in raw:
        stripped = raw.lstrip()
        if not stripped.startswith(b'<?xml'):
            return None
        pi_end = stripped.find(b'?>')
        if pi_end == -1 or b'<?' in stripped[pi_end + 2:]:
            return None
    if any(tok in raw for tok in _PREFIX_MARKS):
        return None
    if _NON_BARE_MESH_RE.search(raw):
        return None

    skeleton_parts = []
    bodies = []
    pos = 0
    while True:
        start = raw.find(b'<mesh>', pos)
        if start == -1:
            break
        end = raw.find(b'</mesh>', start + 6)
        if end == -1:
            return None
        body = raw[start + 6:end]
        if b'<mesh' in body or b'&' in body:
            return None
        skeleton_parts.append(raw[pos:start])
        skeleton_parts.append(b'<mesh/>')
        bodies.append(body)
        pos = end + 7
    if not bodies:
        return None
    skeleton_parts.append(raw[pos:])
    skeleton = b''.join(skeleton_parts)
    # A body the plain grammar accepts holds this mark only as the paint
    # attribute the triangle read removes.
    painted = any(_PAINT_MARK in body for body in bodies)
    if painted and _painted_structure_refused(skeleton):
        return None

    if _xmlns_refused(skeleton):
        return None

    try:
        root = ET.fromstring(skeleton)
    except ET.ParseError:
        return None
    if _decoded_text_has_cr(skeleton, root):
        return None
    ordered = _canonical_mesh_order(root)
    if ordered is None or len(ordered[0]) != len(bodies):
        return None
    mesh_order, element_total = ordered

    tables = {}
    vertex_total = face_total = 0
    if values is not None and (painted or len(values) != len(bodies)):
        values = None
    for index, (oid, raw_body) in enumerate(zip(mesh_order, bodies, strict=True)):
        # Match Expat XML 1.0 newline normalization so mixed CRLF/LF sources
        # keep uniform separator layout without changing coordinates.
        body = raw_body.replace(b'\r\n', b'\n').replace(b'\r', b'\n') if b'\r' in raw_body else raw_body
        v_open = body.find(b'<vertices>')
        v_close = body.find(b'</vertices>', v_open + 10) if v_open != -1 else -1
        t_open = body.find(b'<triangles>', v_close + 11) if v_close != -1 else -1
        t_close = body.find(b'</triangles>', t_open + 11) if t_open != -1 else -1
        if v_open == -1 or v_close == -1 or t_open == -1 or t_close == -1:
            return None
        mesh_text = body[:v_open]
        verts_tail = body[v_close + 11:t_open]
        tris_tail = body[t_close + 12:]
        if not (_WS_ONLY_RE.fullmatch(mesh_text)
                and _WS_ONLY_RE.fullmatch(verts_tail)
                and _WS_ONLY_RE.fullmatch(tris_tail)):
            return None
        v_block = body[v_open + 10:v_close]
        t_block = body[t_open + 11:t_close]
        if _PAINT_MARK in t_block:
            t_block = _PAINT_COLOR_RE.sub(rb'\1', t_block)
        if b"\x27" in v_block or b"\x27" in t_block:
            return None

        vp = v_block.split(b'"')
        if len(vp) < 7 or (len(vp) - 1) % 6 != 0:
            return None
        n_verts = (len(vp) - 1) // 6
        if not vp[0].endswith(b'<vertex x='):
            return None
        verts_text = vp[0][:-10]
        if not _WS_ONLY_RE.fullmatch(verts_text):
            return None
        v_pre, v_sep, v_tail_last = vp[-1].partition(b'/>')
        if not v_sep or not _WS_ONLY_RE.fullmatch(v_pre) or not _WS_ONLY_RE.fullmatch(v_tail_last):
            return None
        if set(vp[2::6]) != {b' y='} or set(vp[4::6]) != {b' z='}:
            return None
        v_tail_mid = b''
        v_uniform = True
        if n_verts > 1:
            v_gaps = set(vp[6:-1:6])
            for gap in v_gaps:
                parsed_mid = _parse_block_gap(gap, b'<vertex x=')
                if parsed_mid is None:
                    return None
                v_tail_mid = parsed_mid
            v_uniform = len(v_gaps) == 1

        tp = t_block.split(b'"')
        if len(tp) < 7 or (len(tp) - 1) % 6 != 0:
            return None
        n_tris = (len(tp) - 1) // 6
        if not tp[0].endswith(b'<triangle v1='):
            return None
        tris_text = tp[0][:-13]
        if not _WS_ONLY_RE.fullmatch(tris_text):
            return None
        t_pre, t_sep, t_tail_last = tp[-1].partition(b'/>')
        if not t_sep or not _WS_ONLY_RE.fullmatch(t_pre) or not _WS_ONLY_RE.fullmatch(t_tail_last):
            return None
        if set(tp[2::6]) != {b' v2='} or set(tp[4::6]) != {b' v3='}:
            return None
        t_tail_mid = b''
        t_uniform = True
        if n_tris > 1:
            t_gaps = set(tp[6:-1:6])
            for gap in t_gaps:
                parsed_mid = _parse_block_gap(gap, b'<triangle v1=')
                if parsed_mid is None:
                    return None
                t_tail_mid = parsed_mid
            t_uniform = len(t_gaps) == 1

        v_vals = vp[1::2]
        v_joined = b'\n'.join(v_vals)
        if not v_joined or v_joined.startswith(b'\n') or v_joined.endswith(b'\n') or b'\n\n' in v_joined:
            return None
        if v_joined.translate(None, b'0123456789.-+eE\n'):
            return None
        t_vals = tp[1::2]
        t_joined = b'\n'.join(t_vals)
        if not t_joined or t_joined.startswith(b'\n') or t_joined.endswith(b'\n') or b'\n\n' in t_joined:
            return None
        if t_joined.translate(None, b'0123456789\n'):
            return None
        if max(map(len, t_vals)) > 10:
            return None

        element_total += 2 + n_verts + n_tris
        vertex_total += n_verts
        over_vertices = vertex_total > _MAX_VERTICES or (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES
        face_total += n_tris
        over_faces = face_total > _MAX_TRIANGLES or (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES
        if painted and (element_total > _MAX_ELEMENTS or over_vertices or over_faces):
            return None
        if element_total > _MAX_ELEMENTS:
            raise ValueError('3MF XML element count exceeds hard safety ceiling')
        if over_vertices or over_faces:
            raise ValueError('3MF source geometry exceeds hard safety ceiling')

        native = values[index] if values is not None else None
        if (native is not None and native[0].shape == (n_verts, 3)
                and native[1].shape == (n_tris, 3)):
            vertices, triangles = native
        else:
            parsed = _read_buffer_values(v_joined, t_joined, n_verts, n_tris)
            if parsed is None:
                return None
            vertices, triangles = parsed

        layout = (
            (mesh_text.decode('ascii'), verts_text.decode('ascii'), verts_tail.decode('ascii'),
             v_tail_mid.decode('ascii'), v_tail_last.decode('ascii'),
             tris_text.decode('ascii'), tris_tail.decode('ascii'),
             t_tail_mid.decode('ascii'), t_tail_last.decode('ascii'))
            if (v_uniform and t_uniform) else None
        )
        if painted:
            tables[oid] = MeshTable(vertices, triangles)
        else:
            tables[oid] = MeshTable(vertices, triangles, plain_xml=True, xml_layout=layout)

    return tables, ET.tostring(root, encoding='utf-8', xml_declaration=True)



class _MeshEntityScan:
    """Byte-level test for an ``&`` inside a mesh, fed the member in order.

    A region runs from ``<mesh`` or ``:mesh`` to the next ``</mesh``, so a
    prefixed or look-alike tag (``<meshes>``, ``</p:mesh>``) only widens it:
    every byte of a core mesh is in a region, and a wider region only
    declines more. ``carry`` holds the tail a tag split across chunks needs;
    its bytes were already checked under the same state.
    """

    def __init__(self):
        self.in_mesh = False
        self.carry = b''

    def feed(self, data) -> bool:
        window = self.carry + data if self.carry else data
        checked = len(self.carry)
        pos = 0
        while True:
            if not self.in_mesh:
                found = _MESH_OPEN_RE.search(window, pos)
                if found is None:
                    break
                self.in_mesh = True
                pos = found.end()
                continue
            end = window.find(b'</mesh', pos)
            stop = len(window) if end == -1 else end
            if window.find(b'&', max(pos, checked), stop) != -1:
                return True
            if end == -1:
                break
            self.in_mesh = False
            pos = end + 6
        self.carry = bytes(window[max(pos, len(window) - 5):])
        return False


def _parse_member(data, want_triangles=True):
    """Parse a byte string or readable stream; never retain mesh XML nodes."""
    if want_triangles and isinstance(data, (bytes, bytearray, memoryview)):
        painted, values = _native_first(data)
        if painted is not None:
            return painted
        canonical = _parse_canonical_member(data, want_triangles=want_triangles, values=values)
        if canonical is not None:
            return canonical
    elif want_triangles and hasattr(data, 'read') and _stream_is_rewindable(data):
        # Chunked fast path for a seekable ZIP member. A decline rewinds so
        # Expat still sees the member; a non-seekable stream never enters here.
        from . import mesh_member_native
        values = None
        if mesh_member_native.available():
            # Only an available reader reads the stream, so a host without
            # the extension reads the member exactly as often as before.
            painted, values = _native_first(data)
            if painted is not None:
                return painted
            try:
                data.seek(0)
            except (OSError, AttributeError, ValueError):
                return None
        canonical = _parse_canonical_stream(data, values)
        if canonical is not None:
            return canonical
        try:
            data.seek(0)
        except (OSError, AttributeError, ValueError):
            return None
    tables = {}
    root = None
    # (Clark tag, Element-or-None). Mesh descendants deliberately have no ET node.
    stack = []
    object_id = None
    object_mesh_count = 0
    mesh_active = False
    vertex_buf = face_buf = None
    vertex_total = face_total = element_total = 0
    saw_mesh = False
    unsupported_prefix = False
    namespace_pending = []
    object_ids = set()
    parser = expat.ParserCreate(namespace_separator='}')
    parser.ordered_attributes = False
    vertex_tag = _CORE_URI + '}vertex'
    triangle_tag = _CORE_URI + '}triangle'

    def namespace_decl(prefix, uri):
        if prefix and uri == _CORE_URI:
            # Preserve the strict-reader fallback for prefixed core tags.
            raise _UnsupportedFastPath
        namespace_pending.append((prefix, uri))

    def start(raw_name, raw_attrs):
        nonlocal root, object_id, object_mesh_count, mesh_active
        nonlocal vertex_buf, face_buf, vertex_total, face_total, element_total, saw_mesh
        element_total += 1
        if element_total > _MAX_ELEMENTS:
            raise ValueError('3MF XML element count exceeds hard safety ceiling')
        # Primitive callbacks dominate large meshes. Avoid namespace/attribute
        # dictionaries and structural Element work for the canonical hot path.
        if mesh_active and not namespace_pending:
            parent = stack[-1][0]
            if raw_name == vertex_tag and parent == _CORE + 'vertices':
                x, y, z = raw_attrs['x'], raw_attrs['y'], raw_attrs['z']
                if not (x.isascii() and y.isascii() and z.isascii()):
                    raise _UnsupportedFastPath
                try:
                    vertex_buf.extend((float(x), float(y), float(z)))
                except ValueError:
                    # A coordinate outside the float grammar: decline the fast
                    # path — the fallback reader converts only referenced meshes,
                    # so an unused resource cannot block printable geometry.
                    raise _UnsupportedFastPath from None
                vertex_total += 1
                if vertex_total > _MAX_VERTICES or (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES:
                    raise ValueError('3MF source geometry exceeds hard safety ceiling')
                stack.append((_CORE + 'vertex', None))
                return
            if want_triangles and raw_name == triangle_tag and parent == _CORE + 'triangles':
                a, b, c = raw_attrs['v1'], raw_attrs['v2'], raw_attrs['v3']
                if not (a.isascii() and b.isascii() and c.isascii()
                        and a.isdigit() and b.isdigit() and c.isdigit()):
                    raise _UnsupportedFastPath
                a, b, c = int(a), int(b), int(c)
                if max(a, b, c) > 2_147_483_647:
                    raise _UnsupportedFastPath
                face_buf.extend((a, b, c))
                face_total += 1
                if face_total > _MAX_TRIANGLES or (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES:
                    raise ValueError('3MF source geometry exceeds hard safety ceiling')
                stack.append((_CORE + 'triangle', None))
                return
        full_name = _et_name(raw_name)
        attrs = {_et_name(key): value for key, value in raw_attrs.items()}
        parent = stack[-1][0] if stack else None
        if full_name.rsplit('}', 1)[-1] == 'object' and full_name != _CORE + 'object':
            raise _UnsupportedFastPath
        in_mesh = mesh_active

        if namespace_pending:
            # Namespace declaration attributes on primitive tags make their
            # identity ambiguous to the old strict reader; use the XML fallback.
            local = full_name.rsplit('}', 1)[-1]
            if local in ('vertex', 'triangle'):
                raise _UnsupportedFastPath
            namespace_pending.clear()
        if not stack and full_name != _CORE + 'model':
            raise _UnsupportedFastPath

        if in_mesh:
            if full_name == _CORE + 'object':
                raise _UnsupportedFastPath
            if full_name == _CORE + 'vertex' and parent == _CORE + 'vertices':
                if any(key not in raw_attrs for key in ('x', 'y', 'z')):
                    raise KeyError('mesh vertex has missing coordinate')
                # The legacy optimized grammar did not expand XML entities in
                # coordinate attributes. Let ElementTree retain that contract.
                values = (raw_attrs['x'], raw_attrs['y'], raw_attrs['z'])
                if any('&' in value for value in values):
                    raise _UnsupportedFastPath
                if not all(value.isascii() for value in values):
                    raise _UnsupportedFastPath
                try:
                    vertex_buf.extend(float(value) for value in values)
                except ValueError:
                    raise _UnsupportedFastPath from None
                vertex_total += 1
                if vertex_total > _MAX_VERTICES:
                    raise ValueError('3MF vertex count exceeds hard safety ceiling')
                if (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES:
                    raise ValueError('estimated source geometry allocation exceeds safety ceiling')
                elem = None
            elif full_name == _CORE + 'triangle' and parent == _CORE + 'triangles':
                if want_triangles:
                    values = tuple(raw_attrs.get(f'v{i}') for i in (1, 2, 3))
                    if any(value is None for value in values):
                        raise KeyError('mesh triangle has missing vertex index')
                    # Only canonical ASCII unsigned indices can enter int32.
                    if any(not value.isascii() or not value.isdigit() for value in values):
                        raise _UnsupportedFastPath
                    indices = tuple(int(value) for value in values)
                    if any(index > 2_147_483_647 for index in indices):
                        raise _UnsupportedFastPath
                    face_buf.extend(indices)
                    face_total += 1
                    if face_total > _MAX_TRIANGLES:
                        raise ValueError('3MF triangle count exceeds hard safety ceiling')
                    if (vertex_total + face_total) * 32 > _MAX_SOURCE_BUFFER_BYTES:
                        raise ValueError('estimated source geometry allocation exceeds safety ceiling')
                    elem = None
            elif full_name in (_CORE + 'vertices', _CORE + 'triangles') and parent == _CORE + 'mesh':
                elem = None
            else:
                raise _UnsupportedFastPath
        else:
            elem = ET.Element(full_name, attrs)
            if stack:
                parent_elem = stack[-1][1]
                if parent_elem is not None:
                    parent_elem.append(elem)
            else:
                root = elem

            if full_name == _CORE + 'object':
                if parent != _CORE + 'resources' or not raw_attrs.get('id'):
                    raise _UnsupportedFastPath
                object_id = raw_attrs['id']
                if object_id in object_ids:
                    raise _UnsupportedFastPath
                object_ids.add(object_id)
                object_mesh_count = 0
            elif full_name == _CORE + 'mesh':
                if parent != _CORE + 'object' or object_id is None:
                    raise _UnsupportedFastPath
                object_mesh_count += 1
                if object_mesh_count != 1:
                    raise _UnsupportedFastPath
                saw_mesh = True
                mesh_active = True
                # Vertices stay float64 until after component/build transforms:
                # float32 collapses large-offset coordinates (100000000 vs
                # 100000001) that a compensating translation must separate.
                vertex_buf, face_buf = array('d'), array('i')
        stack.append((full_name, elem))

    def end(raw_name):
        nonlocal object_id, mesh_active, vertex_buf, face_buf
        # Primitive closing tags need no namespace conversion or mesh finalization.
        # Expat already guarantees matching start/end names, including nesting.
        if raw_name == vertex_tag or raw_name == triangle_tag:
            stack.pop()
            return
        full_name = _et_name(raw_name)
        if full_name == _CORE + 'mesh' and mesh_active:
            if object_id is None:
                raise _UnsupportedFastPath
            if not len(vertex_buf) or (want_triangles and not len(face_buf)):
                raise _UnsupportedFastPath
            vertices = np.frombuffer(vertex_buf, dtype=np.float64).reshape((-1, 3))
            triangles = np.frombuffer(face_buf, dtype=np.int32).reshape((-1, 3))
            if len(triangles) and (int(triangles.min()) < 0 or int(triangles.max()) >= len(vertices)):
                raise _UnsupportedFastPath
            tables[object_id] = MeshTable(vertices, triangles)
            mesh_active = False
            vertex_buf = face_buf = None
        if full_name == _CORE + 'object':
            object_id = None
        if stack:
            stack.pop()

    def characters(text):
        if not stack:
            return
        if mesh_active:
            if text.strip():
                raise _UnsupportedFastPath
            return
        elem = stack[-1][1]
        if elem is None:
            return
        if '\r' in text:
            # Only a character reference leaves a CR here; ``ET.tostring``
            # writes it raw and a re-parse of the structure would read LF.
            raise _UnsupportedFastPath
        if len(elem):
            child = elem[-1]
            child.tail = (child.tail or '') + text
        else:
            elem.text = (elem.text or '') + text

    def reject_markup(*args):
        raise _UnsupportedFastPath

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = characters
    parser.StartNamespaceDeclHandler = namespace_decl
    parser.StartDoctypeDeclHandler = reject_markup
    parser.CommentHandler = reject_markup
    parser.ProcessingInstructionHandler = reject_markup
    parser.StartCdataSectionHandler = reject_markup
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    # An entity inside a mesh still declines before Expat sees that chunk, as
    # the old whole-member ``&`` refusal did; one outside the meshes is decoded
    # by Expat into the structure exactly as ElementTree decodes it.
    entities = _MeshEntityScan()
    try:
        if hasattr(data, 'read'):
            while chunk := data.read(64 * 1024):
                if entities.feed(chunk) or b'\x00' in chunk or chunk.startswith((b'\xff\xfe', b'\xfe\xff')):
                    return None
                parser.Parse(chunk, False)
            parser.Parse(b'', True)
        else:
            if (b'&' in data and entities.feed(data)) or b'\x00' in data \
                    or data.startswith((b'\xff\xfe', b'\xfe\xff')):
                return None
            view = memoryview(data)
            for offset in range(0, len(view), 64 * 1024):
                parser.Parse(view[offset:offset + 64 * 1024], False)
            parser.Parse(b'', True)
    except _UnsupportedFastPath:
        return None
    except expat.ExpatError:
        return None
    if not saw_mesh or root is None:
        return None
    return tables, ET.tostring(root, encoding='utf-8', xml_declaration=True)


def mesh_tables(data, want_triangles=True):
    """Return ``{object_id: MeshTable}``, or ``None`` for ElementTree fallback."""
    parsed = _parse_member(data, want_triangles)
    return None if parsed is None else parsed[0]


def strip_mesh_bodies(data):
    """Return structure-only XML for supported meshes; otherwise preserve input."""
    parsed = _parse_member(data)
    return data if parsed is None else parsed[1]


def _bounds_and_volume_arrays(vertices, faces):
    """Vectorized bounds/volume over indexed storage, gathered in bounded chunks.

    Per-face terms use the same left-to-right operation order as the scalar
    loop; chunk sums are accumulated in face order. Bounds are exact (pure
    selection). Used only for large indexed meshes, where the scalar loop's
    per-triangle Python tuples are the memory/time problem; small meshes keep
    the bit-identical scalar path below.
    """
    import math
    lo = [math.inf, math.inf, math.inf]
    hi = [-math.inf, -math.inf, -math.inf]
    volume = 0.0
    for start in range(0, len(faces), 8192):
        pts = np.asarray(vertices[faces[start:start + 8192].ravel()],
                         dtype=np.float64).reshape((-1, 3, 3))
        chunk_lo = pts.min(axis=(0, 1))
        chunk_hi = pts.max(axis=(0, 1))
        for axis in range(3):
            lo[axis] = min(lo[axis], float(chunk_lo[axis]))
            hi[axis] = max(hi[axis], float(chunk_hi[axis]))
        a, b, c = pts[:, 0], pts[:, 1], pts[:, 2]
        ax, ay, az = a[:, 0], a[:, 1], a[:, 2]
        bx, by, bz = b[:, 0], b[:, 1], b[:, 2]
        cx, cy, cz = c[:, 0], c[:, 1], c[:, 2]
        terms = (ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx)
                 + az * (bx * cy - by * cx)) / 6.0
        volume += float(np.sum(terms))
    return lo, hi, volume


COMPACT_FAST_MIN = 32768


def compact_points(triangles):
    """A zero-copy (M, 3, 3) float64 view of a large, all-finite CompactTriangles, else None (#1790).

    STL sources load as CompactTriangles (one flat ``array('d')``), which the
    indexed fast paths did not recognize, so bounds and volume fell back to a
    per-triangle Python loop: about 4 s per pass on a 600k-face STL, run
    eight times while combining two parts. Small meshes (under
    COMPACT_FAST_MIN faces) and any non-finite coordinate keep the scalar
    path, so its exact historical results, NaN handling included, are
    unchanged.
    """
    from .compact_geometry import CompactTriangles
    if not isinstance(triangles, CompactTriangles) or len(triangles) < COMPACT_FAST_MIN:
        return None
    points = np.frombuffer(triangles.coordinates, dtype=np.float64).reshape((-1, 3, 3))
    if not np.isfinite(points).all():
        return None
    return points


def _bounds_and_volume_points(points):
    """Bounds (exact selection) and signed volume of an (M, 3, 3) array, summed in face-order chunks."""
    lo = [float(v) for v in points.min(axis=(0, 1))]
    hi = [float(v) for v in points.max(axis=(0, 1))]
    volume = 0.0
    for start in range(0, len(points), 8192):
        pts = points[start:start + 8192]
        a, b, c = pts[:, 0], pts[:, 1], pts[:, 2]
        ax, ay, az = a[:, 0], a[:, 1], a[:, 2]
        bx, by, bz = b[:, 0], b[:, 1], b[:, 2]
        cx, cy, cz = c[:, 0], c[:, 1], c[:, 2]
        terms = (ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx)
                 + az * (bx * cy - by * cx)) / 6.0
        volume += float(np.sum(terms))
    return lo, hi, volume


def _measured(triangles):
    """``(lo, hi, area, signed_volume)`` from the native kernel, else its numpy twin, else None (#1790)."""
    from .mesh_native import measure
    native = measure(triangles)
    if native is None:
        from .mesh_numpy import measure as numpy_measure
        native = numpy_measure(triangles)
    return native


def _scalar_bounds(triangles):
    """Match the historical Python min/max behavior, including NaNs."""
    source = triangles.iter_triangles() if isinstance(triangles, MeshTable) else iter(triangles)
    lo = hi = None
    found = False
    for triangle in source:
        for point in triangle:
            if lo is None:
                lo, hi = list(point), list(point)
            else:
                for axis in range(3):
                    if point[axis] < lo[axis]:
                        lo[axis] = point[axis]
                    if point[axis] > hi[axis]:
                        hi[axis] = point[axis]
            found = True
    if not found:
        raise ValueError('empty triangle table')
    return lo, hi


def bounds(triangles):
    """Return exact (lo, hi) bounds without doing signed-volume arithmetic."""
    from .compact_geometry import IndexedTriangles
    points = compact_points(triangles)
    if points is not None:
        return ([float(v) for v in points.min(axis=(0, 1))],
                [float(v) for v in points.max(axis=(0, 1))])
    if isinstance(triangles, IndexedTriangles) and len(triangles) >= 32768:
        # Float conversion can collapse distinct int64 coordinates above 2**53.
        # Preserve the scalar path's exact comparisons for integer-backed data.
        if (triangles.vertices.dtype.kind != "f" or triangles.vertices.dtype.itemsize > 8):
            return _scalar_bounds(triangles)
        if not len(triangles):
            raise ValueError('empty triangle table')
        lo = [float('inf')] * 3
        hi = [float('-inf')] * 3
        for start in range(0, len(triangles), 8192):
            pts = np.asarray(triangles.vertices[triangles.faces[start:start + 8192].ravel()],
                             dtype=np.float64).reshape((-1, 3, 3))
            if not np.isfinite(pts).all():
                return _scalar_bounds(triangles)
            chunk_lo = pts.min(axis=(0, 1))
            chunk_hi = pts.max(axis=(0, 1))
            for axis in range(3):
                lo[axis] = min(lo[axis], float(chunk_lo[axis]))
                hi[axis] = max(hi[axis], float(chunk_hi[axis]))
        return lo, hi
    if isinstance(triangles, MeshTable) and len(triangles) >= 32768:
        # Integer coordinates above 2**53 can collapse after float64 conversion.
        # Keep exact scalar comparisons, matching the indexed-mesh guard above.
        if (triangles.vertices.dtype.kind != "f" or triangles.vertices.dtype.itemsize > 8):
            return _scalar_bounds(triangles)
        lo = [float('inf')] * 3
        hi = [float('-inf')] * 3
        for start in range(0, len(triangles), 8192):
            pts = np.asarray(triangles.vertices[triangles.triangles[start:start + 8192].ravel()],
                             dtype=np.float64).reshape((-1, 3, 3))
            if not np.isfinite(pts).all():
                return _scalar_bounds(triangles)
            chunk_lo = pts.min(axis=(0, 1))
            chunk_hi = pts.max(axis=(0, 1))
            for axis in range(3):
                lo[axis] = min(lo[axis], float(chunk_lo[axis]))
                hi[axis] = max(hi[axis], float(chunk_hi[axis]))
        return lo, hi
    native = _measured(triangles)
    if native is not None:
        return native[0], native[1]
    source = triangles.iter_triangles() if isinstance(triangles, MeshTable) else iter(triangles)
    lo = hi = None
    found = False
    for triangle in source:
        for point in triangle:
            if lo is None:
                lo, hi = list(point), list(point)
            else:
                for axis in range(3):
                    if point[axis] < lo[axis]:
                        lo[axis] = point[axis]
                    if point[axis] > hi[axis]:
                        hi[axis] = point[axis]
            found = True
    if not found:
        raise ValueError('empty triangle table')
    return lo, hi


def bounds_and_volume(triangles):
    """(lo, hi, signed volume), without materializing a per-triangle point list."""
    from .compact_geometry import IndexedTriangles
    points = compact_points(triangles)
    if points is not None:
        return _bounds_and_volume_points(points)
    if isinstance(triangles, IndexedTriangles) and len(triangles) >= 32768:
        return _bounds_and_volume_arrays(triangles.vertices, triangles.faces)
    if isinstance(triangles, MeshTable) and len(triangles) >= 32768:
        return _bounds_and_volume_arrays(triangles.vertices, triangles.triangles)
    # The scalar loop below, natively or in numpy (#1790): same bounds rule (first of
    # equal values wins) and the same triangle-by-triangle volume sum.
    native = _measured(triangles)
    if native is not None:
        return native[0], native[1], native[3]
    source = triangles.iter_triangles() if isinstance(triangles, MeshTable) else iter(triangles)
    lo = hi = None
    volume = 0.0
    xs, ys, zs = [], [], []

    def flush():
        nonlocal lo, hi
        low = [min(xs), min(ys), min(zs)]
        high = [max(xs), max(ys), max(zs)]
        if lo is None:
            lo, hi = low, high
        else:
            for axis in range(3):
                if low[axis] < lo[axis]:
                    lo[axis] = low[axis]
                if high[axis] > hi[axis]:
                    hi[axis] = high[axis]
        xs.clear()
        ys.clear()
        zs.clear()

    for (ax, ay, az), (bx, by, bz), (cx, cy, cz) in source:
        xs += (ax, bx, cx)
        ys += (ay, by, cy)
        zs += (az, bz, cz)
        volume += (ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx) + az * (bx * cy - by * cx)) / 6.0
        if len(xs) >= 24576:
            flush()
    if xs:
        flush()
    if lo is None:
        raise ValueError('empty triangle table')
    return lo, hi, volume


_TABLE_CACHE = {}
_TABLE_CACHE_LOCK = threading.Lock()
# Do not slurp a large member into the decode cache. archive_tables streams
# it through the chunked canonical parser (or Expat, if that declines).
_ARCHIVE_READ_MAX_BYTES = _CANONICAL_BUFFER_MAX_BYTES


def archive_tables(archive, name):
    """Return structure XML and compact tables, cached for one archive version."""
    info = archive.getinfo(name)
    filename = getattr(archive, 'filename', None)
    source = str(filename or id(archive))
    mtime_ns = None
    if filename:
        try:
            mtime_ns = os.stat(filename).st_mtime_ns
        except OSError:
            mtime_ns = None
    source_tag = (source, mtime_ns)
    key = (name, info.CRC, info.file_size)
    with _TABLE_CACHE_LOCK:
        if _TABLE_CACHE.get('source') != source_tag:
            _TABLE_CACHE.clear()
            _TABLE_CACHE['source'] = source_tag
        hit = _TABLE_CACHE.get(key)
        if hit is not None:
            return hit
    # The combine step's own tables for this exact file, when it recorded
    # them (#1790): the same structure and tables this parse would return.
    from .mesh_sidecar import tables as recorded_tables
    parsed = recorded_tables(filename, info) if filename else None
    if parsed is not None:
        structure, tables = parsed
        result = (structure, tables)
    elif info.file_size <= _ARCHIVE_READ_MAX_BYTES:
        from . import painted_geometry
        raw = painted_geometry.read_member(archive, name)
        parsed = _parse_member(raw)
        if parsed is None:
            result = (raw, None)
        else:
            tables, structure = parsed
            result = (structure, tables)
    else:
        from . import painted_geometry
        # Bytes the decode scope already holds are streamed from memory rather than unpacked again.
        raw = painted_geometry.held_member(archive, name)
        if raw is not None and len(raw) != info.file_size:
            raw = None
        with archive.open(info) if raw is None else io.BytesIO(raw) as member:
            parsed = _parse_member(member)
        if parsed is None:
            result = (archive.read(info) if raw is None else raw, None)
        else:
            tables, structure = parsed
            result = (structure, tables)
    with _TABLE_CACHE_LOCK:
        if _TABLE_CACHE.get('source') != source_tag:
            _TABLE_CACHE.clear()
            _TABLE_CACHE['source'] = source_tag
        _TABLE_CACHE[key] = result
    return result
