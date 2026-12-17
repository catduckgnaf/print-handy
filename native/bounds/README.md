# Native G-code bounds parser (Rust / PyO3)

An optional accelerator for `print_handy.core.model_job.gcode_motion_bounds`
(issue #952, decision D1). It parses the same fail-closed motion-bounds
semantics as the Python implementation, roughly an order of magnitude
faster on plate-scale files.

The Python implementation is **not** replaced: it stays in
`print_handy/core/model_job.py` forever as the fallback and the test
oracle. The dispatcher uses this extension only when it imports, its
`API_VERSION` matches the Python side's expectation, and a golden
self-check passes — and only for pure-ASCII input (the Python patterns
are Unicode-aware; non-ASCII input always takes the Python path, so
equivalence at the public API is exact by construction). Any unexpected
native error falls back to the Python parser for that input and is
logged; legitimate refusals propagate through the dedicated
`BoundsRefusal` exception with the Python parser's exact message.

## Layout

- `src/lib.rs` — the parser core (pure Rust) plus the PyO3 wrapper.
  Exposes `parse_bounds(text)` and `API_VERSION` as the importable
  module `print_handy.core._bounds_native`.
- `Cargo.toml` / `Cargo.lock` — the crate; dependencies are locked.
- `pyproject.toml` — the maturin build backend for the wheel.
- `rust-toolchain.toml` — the pinned Rust toolchain.

## Pins

- rustup-init: 1.28.2, SHA256-pinned per architecture in the Dockerfile.
- Rust toolchain: see `rust-toolchain.toml` (channel is the exact
  compiler version).
- PyO3: see `Cargo.lock` (abi3-py312: one wheel per CPU architecture
  serves CPython 3.12, 3.13 and 3.14).
- maturin: `>=1.16,<2` in `pyproject.toml`.

## Building

The Docker image builds the wheel in its `bounds-build` stage; nothing
else needs to. For local development:

```sh
pip install "maturin>=1.16,<2"
cd native/bounds
maturin develop --release   # installs into the current environment
```

The crate also carries the post-slice bed check (`src/bed_scan.rs`,
`first_off_bed` and `BED_SCAN_VERSION`, #1392). Its contract is the Python
loop in `print_handy/gcode/bed_scan.py`, dispatched under the same rules
(ASCII only, version handshake, golden self-check, Python fallback, the same
`PRINT_HANDY_BOUNDS_IMPL` setting; under `=native`, as for the bounds
parser, non-ASCII text still takes Python by design); `tests/pipeline/test_native_bed_scan.py`
holds the two to the same answers.

The crate also carries the painted color census (`src/paint.rs`,
`paint_census(model_bytes)` and `PAINT_CENSUS_VERSION`, #1715): one pass
over a .model member returning, per mesh object, the paint leaf-state
counts and unpainted count that `painted_geometry.leaf_states` decodes
per part in Python — or the Python decoder's exact error message for
that mesh only. Its contract is the Python decode in
`print_handy/core/painted_geometry.py`, dispatched under the same rules
(version handshake, golden self-check, Python fallback, the same
`PRINT_HANDY_BOUNDS_IMPL` setting), with one permanent exception: parts
with `triangle_ranges` always take the Python counting, because a
whole-mesh census cannot answer for a subset of triangles. Trees deeper
than the safe recursion budget are also delegated to Python per mesh, so
its context-dependent `RecursionError` remains authoritative rather than
being replaced by the iterative native decoder's broader acceptance.
`tests/pipeline/test_native_paint_census.py` holds the two to the same
answers, manifests included; the CI job sets
`PRINT_HANDY_PAINT_REQUIRE_NATIVE=1` for it too.

The crate also carries the mesh kernel for large mesh intake (`src/mesh.rs`,
`MESH_KERNEL_VERSION`, #1790): mesh topology (`mesh_topology`, the counts of
`compact_topology.mesh_topology_compact`), bounds with area and signed volume
of a mesh or a transformed copy (`mesh_measure`, the scalar loops' order),
transforms (`mesh_transform`), welding to an indexed mesh (`mesh_weld`), the
geometry-only 3MF `<vertex>`/`<triangle>` text (`threemf_mesh_text`, the
`round(v, 6)` welding of `write_geometry_only_3mf`) and STL parsing
(`stl_parse`; its ASCII number parser accepts only the plain decimal
subset of Python's `float()` and declines any other token, so Python reads
that file). Python `round(x, 6)` is reproduced exactly (ties to even on
the binary value, checked against the general formatter in the crate's
tests). The dispatcher is `print_handy/core/mesh_native.py`, under the same
rules (version handshake, golden self-check, Python fallback, the same
`PRINT_HANDY_BOUNDS_IMPL` setting). Input outside the kernel's exact contract
(a non-finite coordinate, ASCII STL numbers outside the plain decimal
grammar, storage that is not typed float64) raises `MeshDecline` and takes
the Python code under every setting, `native` included; only a fault
disables the kernel. `tests/pipeline/test_native_mesh.py` holds the two to
the same answers bit for bit, and the CI job sets
`PRINT_HANDY_MESH_REQUIRE_NATIVE=1` for it. The large-mesh corpus tier
(`tests/corpus/large_mesh/`) times both paths on real multi-MB sources.

The crate also carries the intake resource guard's XML counts
(`src/xml_counts.rs`, the `XmlCounter` class and `XML_COUNTS_VERSION`,
#2154): a streaming counter over one `.model` member that returns the same
totals as `intake_resources._stream_counts` (elements, vertices, triangles,
estimated geometry bytes, non-geometry payload bytes, geometry attribute
bytes), continuing from the totals the earlier members left. It never
refuses: whenever the Python guard would refuse (any limit crossed, a
document type declaration) or the member is outside its exact subset of
Expat's behavior (a non-ASCII name, an encoding other than UTF-8, malformed
XML, a markup construct longer than the token bound the Python side derives
from `MAX_XML_TOKEN_BYTES` and its read chunk, and the other cases listed in
the module docs), it declines and the Python Expat path reads that member,
so every refusal and parse error is the Python one. The dispatcher is
`print_handy/core/xml_counts_native.py`, under the same rules (version
handshake, golden self-check, Python fallback, the same
`PRINT_HANDY_BOUNDS_IMPL` setting); a decline takes Python under every
setting, `native` included, and only a fault disables the counter.
`tests/pipeline/test_native_xml_counts.py` holds the two to the same
outcomes on every 3MF fixture, the large painted gate model, adversarial
members and a seeded fuzz, and the CI job sets
`PRINT_HANDY_XML_COUNTS_REQUIRE_NATIVE=1` for it.

The crate also carries the U1 native G-code reader (`src/u1_gcode.rs`,
`u1_commands(text, check_view)`, `u1_guard_scan` and `U1_GCODE_VERSION`,
#2154). `u1_commands` reads every command of a U1 file the way
`_parse_commands_python` and `_spaced` in
`print_handy/printers/snapmaker/startup.py` do (Python `splitlines()`
lines, the comment and config-block cut-off, Klipper's reading of each
line), or only the check view the startup checks read: the same commands
without the G0-G3 moves between `PRINT_START` and `PRINT_END` that cannot
change any check's answer (all but the first extruding move after another
command). `u1_guard_scan` answers the line-start searches of
`print_handy/printers/snapmaker/guard.py` (foreign start markers and every
heater target) in one pass. The dispatcher is in `startup.py`, under the same
rules (ASCII only, version handshake, golden self-check, Python fallback, the
same `PRINT_HANDY_BOUNDS_IMPL` setting; under `=native`, non-ASCII text
still takes Python by design). `tests/pipeline/test_native_u1_gcode.py`
holds the reading to the Python one and every startup and guard check to
the same answers on both paths, and the CI job sets
`PRINT_HANDY_U1_GCODE_REQUIRE_NATIVE=1` for it.

The crate also carries the support coverage scan (`src/coverage.rs`,
`coverage_scan(text)` and `COVERAGE_SCAN_VERSION`, #2171): the one walk of
a sliced G-code that `support_clearance._GcodeScan` makes for the post-slice
coverage check. It returns the model bounds, the model height, the support
toolpath segments (packed, seven fields a segment) and, for every distinct
object start line, the bounds extruded under that line with the move that
set each bound. Naming stays in Python: the dispatcher,
`print_handy/core/coverage_native.py`, maps each start line to its instance
with `support_clearance._instance_key` and merges the lines of one instance,
keeping the first-seen value among equal ones as the Python scan does. It
runs under the same rules (ASCII only, version handshake, golden self-check,
Python fallback, the same `PRINT_HANDY_BOUNDS_IMPL` setting; under
`=native`, non-ASCII text still takes Python by design).
`tests/pipeline/test_native_coverage_scan.py` holds the two scans to the
same four fields, value for value, on edge cases, a seeded fuzz, every
G-code fixture and a large generated G-code with support segments, and the
CI job sets `PRINT_HANDY_COVERAGE_REQUIRE_NATIVE=1` for it. Setting
`PRINT_HANDY_COVERAGE_BENCH=1` as well runs the timing bar: on a generated
1.28 million line G-code the native scan takes at most a tenth of the
Python scan's time.

The crate also carries the 3MF mesh member reader (`src/mesh_member.rs`,
the `MeshMemberReader` class and `MESH_MEMBER_VERSION`, #2168). A painted
triangle carries `paint_color`, which the plain byte reader in
`print_handy/core/mesh_fast.py` did not take, so every vertex and triangle
of a painted model cost one Expat callback into Python. The reader streams
a `.model` member once and returns its bytes outside the meshes (each mesh
body cut to `<mesh/>`), each mesh's coordinates and indices, and whether any
vertex or triangle carries an attribute beyond its three. It reads one exact
subset (bare `<mesh>`, self-closing `vertex` and `triangle` elements,
unprefixed attributes with plain values, no entity, comment or other markup
inside a mesh) and declines everything else; it never refuses a member by
itself. The dispatcher is `print_handy/core/mesh_member_native.py`, under
the same rules (version handshake, golden self-check, Python fallback, the
same `PRINT_HANDY_BOUNDS_IMPL` setting; a decline takes the Python readers
under every setting). `mesh_fast._parse_member` asks it first: a painted
member is bound to its objects with the same structure rules as the Expat
reader and returned as Expat returns it; for a member without paint the
plain reader still makes its counting pass (it decides the member and
records its layout) and takes the values in place of its fill pass. A
stream is read by the reader only when it can rewind and the reader is
available, so a host without the extension reads a member exactly as often
as before. Without the extension the plain reader now also takes one
`paint_color` after `v3` and returns what Expat returns for the member.
`tests/pipeline/test_native_mesh_member.py` holds `_parse_member` with the
reader to `_parse_member` under `PRINT_HANDY_BOUNDS_IMPL=python` (the same
structure bytes and tables, or the same exception) on every 3MF fixture,
the large painted gate model, hand-written members, each ceiling, every
split and a seeded fuzz, and `tests/core/test_mesh_fast_painted_2168.py`
holds the plain reader's painted form to Expat; the CI job sets
`PRINT_HANDY_MESH_MEMBER_REQUIRE_NATIVE=1` for it. Setting
`PRINT_HANDY_MESH_MEMBER_BENCH=1` as well runs the timing bar: the gate
model's mesh member reads in at most a quarter of the Expat reader's time.

Without the extension, `print_handy/core/mesh_numpy.py` does the same mesh
work (topology, measures, welding, 3MF text) in whole-array numpy steps under
the same exact contract, for meshes of `MIN_TRIANGLES` (2048) and up;
`PRINT_HANDY_BOUNDS_IMPL=python` still runs the original Python loops, the
oracle. `tests/pipeline/test_numpy_mesh.py` holds numpy to the Python results
bit for bit, and to the kernel's where the wheel is built.

The crate also carries the support clearance kernel (`src/support.rs`,
`SUPPORT_KERNEL_VERSION`, #2154) behind
`print_handy/core/support_clearance.py`. `support_read_model` reads one 3MF
model part: it cuts the bytes between each `<mesh>` and `</mesh>` out of the
document (ElementTree in Python then parses the small remainder for the
object tree, components and transforms) and returns each mesh's vertices as
little-endian float64 triples and its triangles as int64 triples, numbers
parsed like Python's `float()` and `int()`. Anything outside a strict subset
of XML (a DTD, an entity or character reference, an encoding other than
UTF-8, an attribute on `<mesh>`, a namespace redeclared below the root, a
number outside the plain decimal grammar, ...) returns `None`, and the
`mesh_fast` reader or the ElementTree reader takes that part instead.
`support_raster` is the ray raster of `support_clearance._raster`: the
dispatcher `print_handy/core/support_native.py` keeps the numpy steps that
pick and order the triangles' cells, and the kernel walks them with the
same float64 operations in the same order, so the hit cells, heights and
triangle ids match the numpy oracle bit for bit. The dispatcher follows the
same rules (version handshake, golden self-check, Python fallback, the
`PRINT_HANDY_BOUNDS_IMPL` setting); a decline keeps the kernel, a fault
disables it. `tests/pipeline/test_native_support_clearance.py` holds the
reports, leaves and rasters to the ElementTree and numpy answers over the
test fixtures, a painted large model and generated documents at the edge of
the contract, and the CI job sets `PRINT_HANDY_SUPPORT_REQUIRE_NATIVE=1` for
it.

Without the built extension everything still works — the Python parser
handles every input. Set `PRINT_HANDY_BOUNDS_IMPL=python` to force the
fallback, or `=native` to make a missing/broken extension an error.
The native-bounds CI job sets `PRINT_HANDY_BOUNDS_REQUIRE_NATIVE=1`
so its strict dispatcher test can never pass by silently skipping.
