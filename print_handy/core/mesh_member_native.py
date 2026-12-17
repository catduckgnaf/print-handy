"""Dispatch 3MF mesh members to the native reader, built for painted ones (#2168).

A painted triangle carries ``paint_color``, which the plain byte-split reader
in ``mesh_fast`` does not take, so a painted member used to cost one Expat
callback into Python per vertex and triangle: about half of an audit on a
large painted model. The Rust reader (``native/bounds/src/mesh_member.rs`` in
the bounds extension, ``print_handy.core._bounds_native``) streams the member
once instead. ``mesh_fast._parse_member`` (Expat) stays forever as the oracle
and the fallback.

The reader answers one member with only a pass or a decline. A pass is the
member's bytes outside its meshes, per mesh in document order the vertex
coordinates and triangle indices the Expat handlers collect, and whether any
vertex or triangle carries an attribute beyond its three (the paint);
``mesh_fast`` parses the structure with the same XML parser as before and
applies the reader's structural rules. A decline is everything else: anything
outside the subset the reader reproduces exactly (see the crate's module
docs), and anything the Python readers would refuse. ``read`` then returns
None and the Python readers decide the member, so every refusal and error
still comes from the Python code.

The reader is used under the bounds extension's rules
(``print_handy.gcode.bounds``): only when the extension imports, reports the
expected ``MESH_MEMBER_VERSION`` and passes a golden self-check, and never
when ``PRINT_HANDY_BOUNDS_IMPL=python``. A decline is the contract and takes
the Python path under every setting, ``native`` included. A fault (any other
exception, or a result that is not a plausible pass) is logged and disables
the reader for the rest of the process; ``PRINT_HANDY_BOUNDS_IMPL=native``
turns a missing, mismatched or failing reader into an error instead. An error
reading the member itself (a damaged archive) also leaves the member to the
Python readers, which read it again and raise in their own order.
"""
import logging
import os

logger = logging.getLogger(__name__)

# The reader's semantics version; bump with any change to its contract.
MESH_MEMBER_VERSION = 1
# Bytes handed to the reader per call. Its answer does not depend on how the
# member is split.
READ_BYTES = 1024 * 1024
_NEVER_SWALLOW = (KeyboardInterrupt, SystemExit, GeneratorExit)

_module = None
_broken = False


def _setting():
    return os.environ.get("PRINT_HANDY_BOUNDS_IMPL", "auto").strip().lower()


# Golden self-check: a member with an XML declaration, CRLF and lone LF line
# ends, an entity outside the meshes, two meshes, single and double quotes,
# attributes in another order, a painted and a plain triangle. The expected
# structure and values are the Expat reader's, recorded once. The same member
# without its paint must pass with the same values and report no paint. Each
# decline case must decline.
_SELF_HEAD = (b'<?xml version="1.0" encoding="UTF-8"?>\r\n'
              b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" unit="millimeter">\r\n'
              b' <metadata name="Title">A &amp; B</metadata>\n <resources>\r\n  <object id="1" type="model">\r\n   ')
_SELF_MESH_1 = (b'<mesh>\r\n    <vertices>\r\n     <vertex x="0" y="0.5" z="-1.25e1"/>\n'
                b'     <vertex x="1" y="0" z="0"/>\r\n     <vertex z=\'3\' y="1"\tx="+.5" />\r\n    </vertices>\r\n'
                b'    <triangles>\r\n     <triangle v1="0" v2="1" v3="2" paint_color="0C"/>\n'
                b'     <triangle v1="2" v2="1" v3="0"/>\r\n    </triangles>\r\n   </mesh>')
_SELF_MIDDLE = b'\r\n  </object>\n  <object id="7">'
_SELF_MESH_2 = (b'<mesh><vertices><vertex x="1e-3" y="2" z="3"/></vertices><triangles>'
                b'<triangle paint_color="4" v3="0" v1="000" v2="0"/></triangles></mesh>')
_SELF_FOOT = b'</object>\r\n </resources>\r\n <build><item objectid="1"/></build>\r\n</model>\n'
_SELF_DOC = _SELF_HEAD + _SELF_MESH_1 + _SELF_MIDDLE + _SELF_MESH_2 + _SELF_FOOT
_SELF_STRUCTURE = _SELF_HEAD + b'<mesh/>' + _SELF_MIDDLE + b'<mesh/>' + _SELF_FOOT
_SELF_VALUES = (
    ((0.0, 0.5, -12.5, 1.0, 0.0, 0.0, 0.5, 1.0, 3.0), (0, 1, 2, 2, 1, 0)),
    ((0.001, 2.0, 3.0), (0, 0, 0)),
)
_SELF_LIMITS = (4, 3, 32 * 7)
_SELF_PLAIN = _SELF_DOC.replace(b' paint_color="0C"', b'').replace(b'paint_color="4" ', b'')
_SELF_DECLINES = (
    (_SELF_DOC.replace(b'x="1" y="0"', b'x="&#49;" y="0"'), _SELF_LIMITS),
    (_SELF_DOC.replace(b'<triangles>\r\n', b'<triangles><!-- note -->\r\n'), _SELF_LIMITS),
    (_SELF_DOC, (3, 3, 32 * 7)),  # the fourth vertex crosses a ceiling of three
)


def _values(arrays):
    """The reader's arrays as plain tuples (the self-check needs no numpy)."""
    out = []
    for vertices, triangles in arrays:
        out.append((tuple(memoryview(vertices).cast('d')), tuple(memoryview(triangles).cast('i'))))
    return tuple(out)


def _run(module, data, limits, piece):
    reader = module.MeshMemberReader(limits)
    for offset in range(0, len(data), piece):
        reader.feed(data[offset:offset + piece])
    return reader.finish()


def _self_check(module):
    for piece in (len(_SELF_DOC), 7, 1):
        for data, expect_paint in ((_SELF_DOC, True), (_SELF_PLAIN, False)):
            structure, arrays, painted = _run(module, data, _SELF_LIMITS, piece)
            if structure != _SELF_STRUCTURE or _values(arrays) != _SELF_VALUES or painted is not expect_paint:
                raise ValueError(f"native mesh member self-check mismatch at piece size {piece}")
    for data, limits in _SELF_DECLINES:
        try:
            _run(module, data, limits, len(data))
        except module.MeshMemberDecline:
            continue
        raise ValueError("native mesh member self-check: a decline case passed")


def _load():
    """The verified native module, or None. Cached; a failure is not retried."""
    global _module, _broken
    if _module is not None or _broken:
        return _module
    try:
        from . import _bounds_native as module
        version = getattr(module, "MESH_MEMBER_VERSION", None)
        if version != MESH_MEMBER_VERSION:
            raise ValueError(f"native mesh member version {version!r} != expected {MESH_MEMBER_VERSION}")
        _self_check(module)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _broken = True
        if _setting() == "native":
            raise RuntimeError(f"native mesh member reader required but unavailable: {exc}") from exc
        logger.debug("native mesh member reader unavailable, using Python: %s", exc)
        return None
    _module = module
    return module


def _reset_cache():
    """Forget the cached module verdict (tests only)."""
    global _module, _broken
    _module = None
    _broken = False


def available():
    """True when the native reader will be tried on a member."""
    return _setting() != "python" and _load() is not None and not _broken


def _plausible(result, limits):
    """True when ``result`` has the shape of a pass within ``limits``."""
    if not isinstance(result, tuple) or len(result) != 3:
        return False
    structure, arrays, painted = result
    if type(structure) is not bytes or type(arrays) is not list or not arrays or type(painted) is not bool:
        return False
    vertex_total = face_total = 0
    for pair in arrays:
        if not isinstance(pair, tuple) or len(pair) != 2:
            return False
        vertices, triangles = pair
        if type(vertices) is not bytearray or type(triangles) is not bytearray:
            return False
        if not vertices or not triangles or len(vertices) % 24 or len(triangles) % 12:
            return False
        vertex_total += len(vertices) // 24
        face_total += len(triangles) // 12
    max_vertices, max_triangles, max_bytes = limits
    return (vertex_total <= max_vertices and face_total <= max_triangles
            and (vertex_total + face_total) * 32 <= max_bytes
            and structure.count(b'<mesh/>') >= len(arrays))


class _Declined(Exception):
    """The member is the Python readers' to decide."""


def _fault(exc_or_message, required):
    """Disable the reader after a fault; raise under ``native``."""
    global _broken
    _broken = True
    if required:
        raise RuntimeError(f"native mesh member reader required but failed: {exc_or_message!r}")
    logger.warning("native mesh member reader failed (%r); using the Python readers", exc_or_message)
    raise _Declined


def _native(module, required, call, *args):
    try:
        return call(*args)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        if isinstance(exc, module.MeshMemberDecline):
            logger.debug("native mesh member reader declined a member (%s); using the Python readers", exc)
            raise _Declined from None
        _fault(exc, required)


def _feed_all(module, required, data, reader):
    """Feed the whole member to ``reader``; _Declined when the Python readers must read it."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        view = memoryview(data)
        for offset in range(0, len(view), READ_BYTES):
            _native(module, required, reader.feed, bytes(view[offset:offset + READ_BYTES]))
        return
    while True:
        try:
            chunk = data.read(READ_BYTES)
        except BaseException as exc:
            if isinstance(exc, _NEVER_SWALLOW):
                raise
            raise _Declined from None
        if not chunk:
            return
        _native(module, required, reader.feed, chunk)


def read(data, limits):
    """``(structure, arrays, painted)`` for a member, or None: the Python readers decide it.

    ``data`` is the member's bytes or a readable stream at its start; a
    stream is left wherever the read stopped, so the caller rewinds it before
    reading the member again. ``limits`` is ``(max vertices, max triangles,
    max estimated source bytes)``. ``structure`` is the member with each mesh
    body cut to ``<mesh/>``; ``arrays`` holds, per mesh in document order, a
    bytearray of float64 coordinates and one of int32 indices in native byte
    order; ``painted`` says whether any vertex or triangle carries an
    attribute beyond its three. None when the reader is not used (setting, unavailable, disabled),
    declines the member, faults, or the member cannot be read.
    """
    setting = _setting()
    if setting == "python":
        return None
    required = setting == "native"
    if _broken:
        if required:
            raise RuntimeError("native mesh member reader required but unavailable: "
                               "disabled after an earlier failure in this process")
        return None
    module = _load()
    if module is None:
        return None
    limits = tuple(max(0, min(int(value), 2 ** 63 - 1)) for value in limits)
    try:
        reader = _native(module, required, module.MeshMemberReader, limits)
        _feed_all(module, required, data, reader)
        result = _native(module, required, reader.finish)
        if not _plausible(result, limits):
            _fault("implausible result", required)
    except _Declined:
        return None
    return result
