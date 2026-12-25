"""A model part's mesh bodies as source bytes, for the rebuilt color export (#2230).

``color_geometry.export_color_geometry`` keeps every triangle as the author
wrote it and changes three things: the vertex coordinates, the paint codes and
the material attributes it drops. Building an element per vertex and triangle
to do that cost most of the export of a large painted model. This module reads
a mesh body that is already in the plain form every slicer writes and rewrites
its bytes to exactly what ElementTree serializes for the same edits.

The accepted form is narrow on purpose: ``<mesh>`` holding only ``<vertices>``
and ``<triangles>``, bare ``x y z`` vertices with one repeated separator,
triangles that start with ``v1 v2 v3``, one space between attributes, printable
ASCII values. ``mesh_bodies`` answers None for anything else and the caller
parses the part with ElementTree as before, so no input is refused here.
"""
import functools
import re

import numpy as np

_WS = rb'[ \t\n]*+'
# Printable ASCII that ElementTree writes as is; '=' is left out so that an
# attribute name can never be read inside a value. '>' is not in it either, so
# '/>' in an accepted triangle is always the end of the element.
_VALUE = rb"[ !#-%'-;?-~]*+"
_NUMBER = rb'[0-9.eE+-]++'
_VERTEX = rb'<vertex x="' + _NUMBER + rb'" y="' + _NUMBER + rb'" z="' + _NUMBER + rb'" ?+/>'
_TRIANGLE = (rb'<triangle v1="[0-9]++" v2="[0-9]++" v3="[0-9]++"'
             rb'(?: [A-Za-z_][A-Za-z0-9_.-]*+="' + _VALUE + rb'")*+ ?+/>')
_HEAD = re.compile(rb'(' + _WS + rb')<vertices>(' + _WS + rb')' + _VERTEX + rb'(' + _WS + rb')')
_TRIANGLES = re.compile(rb'(?:' + _TRIANGLE + _WS + rb')++')
_MIDDLE = re.compile(rb'</vertices>' + _WS + rb'<triangles>' + _WS)
_END = re.compile(rb'</triangles>' + _WS)
_TAIL = re.compile(_WS)
_PAINT = re.compile(rb' paint_color="([^"]*)"')
# Attributes the export drops or translates by rules of its own: ElementTree's path keeps those.
_OTHER_RULES = (b' pid="', b' p1="', b' p2="', b' p3="', b'mmu_segmentation')


class MeshBody:
    """One ``<mesh>`` in the plain form: its float64 vertices and its text around them.

    ``element()`` parses the same mesh with ElementTree, for a caller that needs its nodes.
    """

    __slots__ = ('vertices', 'triangle_count', 'tail', 'element', '_before', '_separator', '_last', '_middle',
                 '_triangles', '_after')

    def paint_codes(self):
        """Each distinct nonempty ``paint_color`` code, in the order it first appears."""
        return [code.decode() for code in dict.fromkeys(_PAINT.findall(self._triangles)) if code]

    def rewritten(self, placed, remap=None):
        """The bytes ElementTree writes between ``<mesh>`` and ``</mesh>`` with the vertices at ``placed``.

        ``remap`` gives each ``paint_color`` code its new code (an empty one stays); None drops the paint.
        """
        if len(placed) != len(self.vertices):
            raise ValueError('a rewritten mesh keeps its vertex count')
        vertices = self._separator.join([f'<vertex x="{x!r}" y="{y!r}" z="{z!r}" />' for x, y, z in placed.tolist()])
        if remap is None:
            triangles = _PAINT.sub(b'', self._triangles)
        else:
            written = {code: b' paint_color="' + remap(code.decode()).encode() + b'"' if code else b' paint_color=""'
                       for code in dict.fromkeys(_PAINT.findall(self._triangles))}
            triangles = _PAINT.sub(lambda match: written[match.group(1)], self._triangles)
        # ElementTree closes an empty element with ' />'.
        if b' />' in triangles:
            triangles = triangles.replace(b' />', b'/>')
        triangles = triangles.replace(b'/>', b' />')
        return b''.join((self._before, vertices.encode('ascii'), self._last, self._middle, triangles, self._after))


def _body(data, start, end, table, element):
    head = _HEAD.match(data, start, end)
    if head is None:
        return None
    separator = head.group(3)
    first = head.start() + len(head.group(1)) + len(b'<vertices>') + len(head.group(2))
    stop = data.find(b'</vertices>', first, end)
    if stop < 0:
        return None
    # Every vertex but the last is followed by the same separator.
    run = re.compile(rb'(?:' + _VERTEX + re.escape(separator) + rb'(?=<vertex ))*+' + _VERTEX + rb'(' + _WS + rb')')
    vertices = run.fullmatch(data, first, stop)
    middle = _MIDDLE.match(data, stop, end)
    if vertices is None or middle is None:
        return None
    triangles = _TRIANGLES.match(data, middle.end(), end)
    if triangles is None or _END.fullmatch(data, triangles.end(), end) is None:
        return None
    text = triangles.group(0)
    if any(name in text for name in _OTHER_RULES):
        return None
    if data.count(b'<vertex ', first, stop) != len(table.vertices) or text.count(b'<triangle ') != len(table.triangles):
        return None
    body = MeshBody()
    body.vertices = np.asarray(table.vertices, dtype=np.float64).reshape((-1, 3))
    body.triangle_count = len(table.triangles)
    body.element = element
    body._before = data[start:first]
    body._separator = separator.decode('ascii')
    body._last = vertices.group(1)
    body._middle = middle.group(0)
    body._triangles = text
    body._after = data[triangles.end():end]
    return body


def mesh_bodies(data, tables, order, element):
    """``{object id: MeshBody}`` of one ``.model`` member, or None when any mesh is outside the plain form.

    ``data`` is the member, ``tables`` the meshes ``mesh_fast.archive_tables`` read from it by object id,
    ``order`` the ids of the objects that hold a mesh, in document order, and ``element(object id)``
    parses one mesh with ElementTree.
    """
    if not tables or len(order) != len(tables) or set(order) != set(tables):
        return None
    if any(mark in data for mark in (b'<!--', b'<!DOCTYPE', b'<![CDATA[')):  # could hide a mesh tag
        return None
    if b'\r' in data:  # XML reads every line ending as \n
        data = data.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    if data.count(b'<mesh>') != len(tables) or data.count(b'</mesh>') != len(tables):
        return None
    bodies, at = {}, 0
    for oid in order:
        start = data.find(b'<mesh>', at) + len(b'<mesh>')
        end = data.find(b'</mesh>', start)
        body = _body(data, start, end, tables[oid], functools.partial(element, oid)) if end >= 0 else None
        if body is None:
            return None
        at = end + len(b'</mesh>')
        tail = _TAIL.match(data, at)
        if data[tail.end():tail.end() + 1] != b'<':
            return None
        body.tail = tail.group(0).decode('ascii')
        bodies[oid] = body
    return bodies
