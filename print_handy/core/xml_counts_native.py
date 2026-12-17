"""Dispatch the intake resource guard's XML counts to the native counter (#2154).

The Rust counter (``native/bounds/src/xml_counts.rs`` in the bounds extension,
``print_handy.core._bounds_native``) replaces the per-element Expat callbacks
into Python that made the guard most of an audit on a large painted model.
``intake_resources._stream_counts_python`` (Expat) stays forever as the oracle
and the fallback.

The counter answers one member at a time with only a pass (the exact totals
the Python handlers reach) or a decline. It declines whenever the Python path
would refuse or raise (any limit crossed, a document type declaration,
malformed XML) and for anything outside the subset it reproduces exactly
(see the crate's module docs): ``member_counts`` then returns None and the
caller reads that member with Expat, which gives its own refusal, ParseError
or pass. Refusal messages therefore always come from the Python code.

The counter is used under the bounds extension's rules
(``print_handy.gcode.bounds``): only when the extension imports, reports the
expected ``XML_COUNTS_VERSION`` and passes a golden self-check, and never when
``PRINT_HANDY_BOUNDS_IMPL=python``. A decline is the contract and takes the
Python path under every setting, ``native`` included. A fault (any other
exception, or a result that is not a plausible pass) is logged and disables
the counter for the rest of the process; ``PRINT_HANDY_BOUNDS_IMPL=native``
turns a missing, mismatched or failing counter into an error instead. An error
reading the member itself (a damaged archive) also leaves the member to the
Python path, which reads it again and raises in its own order.
"""
import logging
import os

logger = logging.getLogger(__name__)

# The XML counter's semantics version; bump with any change to its contract.
XML_COUNTS_VERSION = 1
# Bytes read from the member per call into the counter. The counter's answer
# does not depend on how the member is split.
READ_BYTES = 1024 * 1024
FIELDS = ('triangle', 'vertex', 'elements', 'estimated_bytes', 'payload_bytes',
          'geometry_attribute_bytes')
_NEVER_SWALLOW = (KeyboardInterrupt, SystemExit, GeneratorExit)
_BYTES_PER_PRIMITIVE = 160

_module = None
_broken = False


def _setting():
    return os.environ.get("PRINT_HANDY_BOUNDS_IMPL", "auto").strip().lower()


# Golden self-check: a member with a byte order mark, an XML declaration, CRLF
# and lone CR line ends, the core default namespace, a prefixed namespace and
# xml:lang, entities and character references in text and attributes, a
# multi-byte character, a comment, a processing instruction, a CDATA section
# and a vertex in another namespace, counted from non-zero totals. The
# expected totals are the Python oracle's (_stream_counts_python), recorded
# once. Each decline case must decline.
_SELF_DOC = (b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>\r\n'
             b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
             b'xmlns:p="http://schemas.bambulab.com/package/2021" xml:lang="en-US" unit="millimeter">\r\n'
             b' <metadata name="Title">A &amp;lt;b&amp;gt; t\xc3\xa9st&#10;\r</metadata>\r\n'
             b' <resources><object id="1" p:uuid="a&#9;b\r\nc"><mesh><vertices>'
             b'<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>'
             b'</vertices><triangles><triangle v1="0" v2="1" v3="2" paint_color="4"/></triangles>'
             b'</mesh></object></resources>\r\n<!-- note --><?pi x?><![CDATA[a\r\nb]]>'
             b'<q:vertex xmlns:q="urn:other" x="5"/></model>\n')
_SELF_START = (10, 20, 30, 4800, 100, 200)
_SELF_TOTALS = (11, 24, 42, 5600, 732, 229)
_SELF_LIMITS = (10 ** 9, 10 ** 9, 10 ** 9, 10 ** 12, 10 ** 6, 10 ** 9, 10 ** 9, 16 * 1024)
_SELF_DECLINES = (
    (b'<!DOCTYPE m><m/>', _SELF_LIMITS),
    (b'<m><a></m>', _SELF_LIMITS),
    (_SELF_DOC, (10 ** 9, 10 ** 9, 10, *_SELF_LIMITS[3:])),  # the 11th triangle crosses a limit of 10
)


def _count(module, data, start, limits, piece):
    counter = module.XmlCounter(start, limits)
    for offset in range(0, len(data), piece):
        counter.feed(data[offset:offset + piece])
    return tuple(counter.finish())


def _self_check(module):
    for piece in (len(_SELF_DOC), 7, 1):
        got = _count(module, _SELF_DOC, _SELF_START, _SELF_LIMITS, piece)
        if got != _SELF_TOTALS:
            raise ValueError(f"native XML counts self-check mismatch: {got!r}")
    for data, limits in _SELF_DECLINES:
        try:
            _count(module, data, _SELF_START, limits, len(data))
        except module.XmlCountsDecline:
            continue
        raise ValueError("native XML counts self-check: a refusal case was not declined")


def _load():
    """The verified native module, or None. Cached; a failure is not retried."""
    global _module, _broken
    if _module is not None or _broken:
        return _module
    try:
        from . import _bounds_native as module
        version = getattr(module, "XML_COUNTS_VERSION", None)
        if version != XML_COUNTS_VERSION:
            raise ValueError(f"native XML counts version {version!r} != expected {XML_COUNTS_VERSION}")
        _self_check(module)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _broken = True
        if _setting() == "native":
            raise RuntimeError(f"native XML counts required but unavailable: {exc}") from exc
        logger.debug("native XML counts unavailable, using Python: %s", exc)
        return None
    _module = module
    return module


def _reset_cache():
    """Forget the cached module verdict (tests only)."""
    global _module, _broken
    _module = None
    _broken = False


def available():
    """True when the native counter will be used for eligible members."""
    return _setting() != "python" and _load() is not None and not _broken


def _plausible(start, result, limits):
    """True when ``result`` has the shape of a pass from ``start`` within ``limits``."""
    if not isinstance(result, tuple) or len(result) != len(FIELDS):
        return False
    if any(type(value) is not int or value < before for value, before in zip(result, start, strict=True)):
        return False
    triangle, vertex, elements, estimated, payload, geometry = result
    primitives = (triangle - start[0]) + (vertex - start[1])
    if estimated - start[3] != _BYTES_PER_PRIMITIVE * primitives:
        return False
    max_elements, max_vertices, max_triangles, max_estimated, _, max_payload, max_geometry, _ = limits
    return (elements <= max_elements and vertex <= max_vertices and triangle <= max_triangles
            and estimated <= max_estimated and payload <= max_payload and geometry <= max_geometry)


class _Declined(Exception):
    """The member is the Python path's to decide."""


def _fault(exc_or_message, required):
    """Disable the counter after a fault; raise under ``native``."""
    global _broken
    _broken = True
    if required:
        raise RuntimeError(f"native XML counts required but failed: {exc_or_message!r}")
    logger.warning("native XML counts failed (%r); using the Python guard", exc_or_message)
    raise _Declined


def _native(module, required, call, *args):
    try:
        return call(*args)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        if isinstance(exc, module.XmlCountsDecline):
            logger.debug("native XML counts declined a member (%s); using the Python guard", exc)
            raise _Declined from None
        _fault(exc, required)


def _read_all(module, required, archive, member, counter):
    """Feed the whole member to ``counter``; _Declined when the Python path must read it."""
    try:
        source = archive.open(member)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        raise _Declined from None
    with source:
        while True:
            try:
                chunk = source.read(READ_BYTES)
            except BaseException as exc:
                if isinstance(exc, _NEVER_SWALLOW):
                    raise
                raise _Declined from None
            if not chunk:
                return
            _native(module, required, counter.feed, chunk)


def member_counts(archive, member, counts, limits):
    """The totals after ``member`` (a dict like ``counts``), or None: the Python guard decides it.

    ``counts`` holds the totals the earlier members left and is not changed.
    ``limits`` is intake_resources._native_limits(). A dict is returned only
    for a pass whose every total is exactly the Python handlers'; None when
    the counter is not used (setting, unavailable, disabled), declines the
    member, faults, or the member cannot be read.
    """
    setting = _setting()
    if setting == "python":
        return None
    required = setting == "native"
    if _broken:
        if required:
            raise RuntimeError("native XML counts required but unavailable: "
                               "disabled after an earlier failure in this process")
        return None
    module = _load()
    if module is None:
        return None
    start = tuple(counts[field] for field in FIELDS)
    try:
        counter = _native(module, required, module.XmlCounter, start, limits)
        _read_all(module, required, archive, member, counter)
        result = _native(module, required, counter.finish)
        if not _plausible(start, result, limits):
            _fault(f"implausible result {result!r}", required)
    except _Declined:
        return None
    return dict(zip(FIELDS, result, strict=True))
