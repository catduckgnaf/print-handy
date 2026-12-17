"""The native support coverage scan (#2171).

``support_clearance._GcodeScan`` is the contract: the kernel in the bounds
extension (``native/bounds/src/coverage.rs``), read through
``coverage_native``, must return the same model bounds, per-object bounds,
model height and support segments on every ASCII G-code, value for value
(compared by ``repr``, so a ``-0.0`` or a last-digit difference fails).
When PRINT_HANDY_COVERAGE_REQUIRE_NATIVE is set (the CI leg that builds the
extension), a missing extension fails instead of skipping. The dispatcher
tests need no extension: a stand-in module answers with the kernel's
recorded reply for the self-check text.

PRINT_HANDY_COVERAGE_BENCH=1 adds the issue's timing bar: on a generated
1.28 million line G-code the native scan takes at most a tenth of the
Python scan's time on the same machine.
"""

import os
import random
import struct
import sys
import time
import types
from pathlib import Path

import pytest

from print_handy.core import coverage_native as cn
from print_handy.core import support_clearance as sc
from .test_coverage_scan_parity import _gcode

ROOT = Path(__file__).resolve().parents[2]
FIELDS = ('model_bounds', 'object_bounds', 'model_height', 'segments')

EDGE_CASES = [
    "",
    "\n\n",
    "G1 X1 Y1 E1\n",
    "G1 X1 Y1\nG1 X2 Y2 E-1\nG1 X3 E0\nG1 X4 E.0\nG1 X5 E0.0001\n",
    # No markers: everything extruded is the model. Support lines are not.
    ";TYPE:Outer wall\nG1 X1 Y2 Z.2 E1\n;TYPE:Support\nG1 X50 Y60 E1\nG1 X51 Y61 Z.4 E1\n",
    # Both marker spellings of one instance, and a name that needs unquoting.
    "; printing object A id:0 copy 0\nG1 X0 Y0 E1\n; stop printing object A id:0 copy 0\n"
    "EXCLUDE_OBJECT_START NAME=A_id_0_copy_0\nG1 X-0 Y-0 E1\nG1 X0 Y0 E1\nEXCLUDE_OBJECT_END NAME=A_id_0_copy_0\n"
    "EXCLUDE_OBJECT_START NAME=a%20b\nG1 X5 Y5 E1\nEXCLUDE_OBJECT_END\n",
    # Equal bounds reached under two lines of one instance: the first move's value stays.
    "EXCLUDE_OBJECT_START NAME=A\nG1 X-0 Y0 E1\nEXCLUDE_OBJECT_END NAME=A\n"
    "exclude_object_start name=A\nG1 X0 Y-0 E1\nEXCLUDE_OBJECT_END NAME=A\n",
    # A move on a marker line, a start inside an object, an end with no start.
    "G1 X9 Y9 E1 ; printing object B\nG1 X1 Y1 E1\nG1 X2 Y2 E1 ; stop printing object B\nG1 X70 Y70 E1\n",
    "EXCLUDE_OBJECT_END NAME=x\nG1 X1 Y1 E1\nEXCLUDE_OBJECT_START NAME=x\nEXCLUDE_OBJECT_START NAME=y\nG1 X2 Y2 E1\n",
    # The start pattern's whitespace run can cross line breaks.
    "G1 X1 Y1 E1 ;\n\nprinting object C\nG1 X2 Y2 E1\n",
    "G1 X1 Y1 E1 ;\n \t\nprinting object C\nG1 X2 Y2 E1\n",
    ";TYPE:printing object\nG1 X1 Y1 E1\n",
    ";TYPE:EXCLUDE_OBJECT_START\nG1 X1 Y1 E1\n;TYPE:Support\nG1 X2 Y2 E1\n",
    # Type lines: case, padding, the two words read from them.
    ";TYPE: Support Interface \nG1 X1 Y1 E1\n;type:support\nG1 X2 Y2 E1\n;TYPE:SUPPORT\nG1 X3 Y3 E1\n",
    ";TYPE:Support\nG1 X1 Y1\nG1 X2 E1\nG1 Y3 E1\nG1 Z1 E1\nG1 E1\n;TYPE:Wall\nG1 X9 Y9 E1\n",
    # Every line break str.splitlines knows in ASCII, and the in-line blanks.
    "G1 X1 Y1 E1\rG1 X2 Y2 E1\x0bG1 X3 Y3 E1\x0cG1 X4 Y4 E1\x1cG1 X5 Y5 E1\x1dG1 X6 Y6 E1\x1eG1 X7 Y7 E1\r\n",
    "\x1fG1 X1 Y1 E1\n\tG1\x1fX2 Y2 E1\n G01 X3 Y3 E1\ng1 x4 y4 e1\nG001 X5 Y5 E1\nG10 X6 Y6 E1\nG1X7 Y7 E1\n",
    # Number shapes: no word boundary, a second word wins, comments end the read.
    "G1 X5.Y-5 E1\nG1 X .5 Y5. E1\nG1 X-.5 E1\nG1 X- 5 Y- E1\nG1 X1.5.5 Y2..3 E1\nG1 X1e5 E1\n",
    "G1 X1 X2 Y3 Y4 E1\nG1 EX5 E1\nG1 X6 ; X7 Y8 E9\nG1 X00012 Y-0 Z-0.0 E000.5\n",
    "G1 X123456789012345 Y1234567890123456 E1\nG1 X9007199254740993 Y0.1234567890123456789 E1\n"
    "G1 X0.000000000000001 Y0.0000000000000001 E1\nG1 X2.675 Y1.005 Z8.925 E.1\n"
    "G1 X179769313486231570000000000000000000000 Y12345678.12345678 E1\n",
    "G1 Z5 E1\nG1 X1 Y1 Z-3 E1\nG1 Z0 E1\nG1 X2 Y2 E1\n",
]


def _fuzz(count=4000, seed=2171):
    rng = random.Random(seed)
    tokens = ["G0", "G1", "g1", "G01", "g01", "G001", "G10", "G11", "G1", "G1 ", "M104", " ", "  ", "\t", "\x1f",
              "X", "x", "Y", "y", "Z", "z", "E", "e", "F", "-", ".", "0", "5", "12", "220", "1.5", "-3", "-.5", "00", "-0",
              ";", ";c", "_", "a", "\n", "\n", "\n", "\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e",
              ";TYPE:", ";TYPE:Support", ";TYPE: Support Interface ", ";type:support", ";TYPE:Outer wall",
              ";TYPE:SUPPORT\n", ";TYPE:Wall\n", "; printing object ", ";printing object",
              "; PRINTING OBJECT a id:1 copy 2", "; stop printing object", ";  stop printing object b",
              "EXCLUDE_OBJECT_START", "EXCLUDE_OBJECT_START NAME=a", "exclude_object_start name=b_id_3_copy_1",
              "EXCLUDE_OBJECT_START NAME=a%20b", "EXCLUDE_OBJECT_END", "exclude_object_end NAME=a",
              "printing object", "stop ", "NAME=", "id:", " copy ", "EXCLUDE_OBJECT_", "START", "END",
              "G1 X1 Y1 E1\n", "G1 X2 Y3 Z.4 E.1\n", "G1 E1\n", "G1 X-0 Y0 E1\n", "G1 X0 Y-0 E1\n",
              "123456789012345", "1234567890123456", "9007199254740993", "0.1234567890123456789",
              "0.000000000000001", "0.0000000000000001", "999999999999999", "9999999999999999",
              "0.3", "2.675", "1.005", "0.1", "123.456", "-0.0", "000000000000000001.5", "0000000000000000"]
    cases = ["".join(rng.choice(tokens) for _ in range(rng.randint(1, 70))) for _ in range(count)]

    def number():
        whole = "".join(rng.choice("0123456789") for _ in range(rng.randint(0, 20)))
        part = "".join(rng.choice("0123456789") for _ in range(rng.randint(0, 20)))
        return rng.choice(["", "-"]) + whole + rng.choice(["", ".", "."]) + part
    for _ in range(count // 2):
        lines = ["G1 " + " ".join(rng.choice("XYZExyze") + rng.choice(["", " "]) + number()
                                  for _ in range(rng.randint(1, 5))) for _ in range(rng.randint(1, 6))]
        if rng.random() < 0.5:
            lines.insert(rng.randint(0, len(lines)), ";TYPE:Support")
        cases.append("\n".join(lines))
    return cases


def _fixtures():
    return [p.read_text(errors="replace") for p in sorted((ROOT / "tests").rglob("*.gcode"))]


def orca_shaped(lines_target, seed=2171):
    """A sliced-G-code-shaped text: layers of three objects, both marker
    spellings, typed feature blocks (support and interface among them), 40
    extruding moves a block."""
    rng = random.Random(seed)
    out = ['; support_type = normal(auto)', 'G90', 'M83']
    types_ = ['Outer wall', 'Inner wall', 'Sparse infill', 'Support', 'Support interface', 'Internal solid infill']
    layer, count = 0, len(out)
    while count < lines_target:
        layer += 1
        out += [';LAYER_CHANGE', f';Z:{layer * 0.2:.3f}', f'G1 Z{layer * 0.2:.3f} F600']
        count += 3
        for inst in range(3):
            out += [f'; printing object Part{inst} id:{inst} copy 0',
                    f'EXCLUDE_OBJECT_START NAME=Part{inst}_id_{inst}_copy_0']
            for kind in types_:
                x, y = rng.uniform(10, 250), rng.uniform(10, 250)
                out += [f';TYPE:{kind}', f'G1 X{x:.3f} Y{y:.3f} F12000']
                for _ in range(40):
                    x += rng.uniform(-2, 2)
                    y += rng.uniform(-2, 2)
                    out.append(f'G1 X{x:.3f} Y{y:.3f} E{rng.uniform(0.01, 0.2):.5f}')
            out += [f'; stop printing object Part{inst} id:{inst} copy 0',
                    f'EXCLUDE_OBJECT_END NAME=Part{inst}_id_{inst}_copy_0']
            count += 4 + len(types_) * 42
    return '\n'.join(out) + '\n'


def _native():
    try:
        from print_handy.core import _bounds_native as module
    except ImportError:
        if os.environ.get("PRINT_HANDY_COVERAGE_REQUIRE_NATIVE"):
            raise
        pytest.skip("native bounds extension not built")
    return module


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.delenv("PRINT_HANDY_BOUNDS_IMPL", raising=False)
    monkeypatch.delenv("PRINT_HANDY_COVERAGE_SCAN", raising=False)
    cn._reset_cache()
    yield
    cn._reset_cache()


def _oracle(text):
    scan = sc._GcodeScan(text)
    return tuple(repr(getattr(scan, name)) for name in FIELDS)


def _same(text, label):
    got = cn.scan(text)
    assert got is not None, f"{label}: the kernel declined an ASCII text"
    assert tuple(repr(part) for part in got) == _oracle(text), f"{label}: {text[:200]!r}"


# --- with the extension ---

def test_the_native_scan_matches_the_python_scan_on_every_case():
    module = _native()
    assert module.COVERAGE_SCAN_VERSION == cn.COVERAGE_SCAN_VERSION
    assert cn.available()
    texts = [t for t in EDGE_CASES + _fuzz() + _fixtures() if t.isascii()]
    texts += [_gcode(seed, markers) for markers in ('none', 'orca', 'klipper', 'mixed') for seed in range(40)]
    assert len(texts) > 6000
    for index, text in enumerate(texts):
        _same(text, index)


def test_the_native_scan_matches_on_a_large_generated_gcode_with_supports():
    _native()
    text = orca_shaped(120_000)
    assert text.count('\n') >= 120_000
    want = sc._GcodeScan(text)
    assert len(want.segments) > 30_000 and any(seg[6] for seg in want.segments)
    assert len(want.object_bounds) == 3 and want.model_height
    _same(text, 'large generated G-code')


def test_coverage_scan_is_served_by_the_kernel_when_it_is_built(monkeypatch):
    _native()
    text = _gcode(7, 'orca')
    want = _oracle(text)

    def refuse(text):
        raise AssertionError("an ASCII G-code took the Python scan although the extension is built")
    monkeypatch.setattr(sc, '_GcodeScan', refuse)
    scan = sc.coverage_scan(text)
    assert isinstance(scan, sc._NativeScan)
    assert tuple(repr(getattr(scan, name)) for name in FIELDS) == want


def test_the_coverage_result_is_the_same_with_the_kernel_and_with_python(monkeypatch):
    _native()
    regions = [
        {'kind': 'supportable_overhang', 'part': 'Part0', 'bbox_mm': [[10, 10], [60, 60]],
         'z_mm': {'min': 0.4, 'max': 0.4}},
        {'kind': 'low_clearance', 'part': 'Part1', 'bbox_mm': [[20, 0], [120, 100]],
         'z_mm': {'min': 1.0, 'max': 1.0}, 'flagged': True},
    ]
    for markers in ('none', 'orca', 'klipper'):
        for seed in range(8):
            plates = [{'gcode': _gcode(seed, markers), 'source_bounds': (0.0, 0.0, 100.0, 100.0),
                       'source_height': 2.0}]
            monkeypatch.delenv("PRINT_HANDY_BOUNDS_IMPL", raising=False)
            native = sc.verify_coverage_by_plate(regions, [dict(p) for p in plates])
            monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "python")
            assert native == sc.verify_coverage_by_plate(regions, [dict(p) for p in plates])


def test_the_recorded_kernel_reply_is_the_kernels_reply():
    """The dispatcher tests below feed this reply to a stand-in module."""
    module = _native()
    model_bounds, model_height, markers, packed = module.coverage_scan(cn._SELF_TEXT)
    got = (tuple(model_bounds), model_height,
           [(line, None if marked is None else (tuple(marked[0]), tuple(marked[1]))) for line, marked in markers],
           bytes(packed))
    assert repr(got) == repr(_RECORDED)


def test_non_ascii_text_is_refused_by_the_kernel_itself():
    module = _native()
    with pytest.raises(ValueError, match="ASCII"):
        module.coverage_scan("G1 X1 Y1 E1 ; café\n")


@pytest.mark.skipif(not os.environ.get("PRINT_HANDY_COVERAGE_BENCH"),
                    reason="timing bar; set PRINT_HANDY_COVERAGE_BENCH=1 to run it")
def test_the_native_scan_takes_at_most_a_tenth_of_the_python_time():
    _native()
    text = orca_shaped(1_280_000)
    assert text.count('\n') >= 1_280_000

    def best(func, runs):
        spans = []
        for _ in range(runs):
            started = time.perf_counter()
            func(text)
            spans.append(time.perf_counter() - started)
        return min(spans)
    native, python = best(cn.scan, 5), best(sc._GcodeScan, 2)
    print(f"coverage scan, {text.count(chr(10))} lines, {len(text) / 1e6:.1f} MB: "
          f"python {python:.3f} s, native {native:.3f} s, ratio {native / python:.3f}")
    assert native <= python / 10


# --- the dispatcher, with a stand-in module (no extension needed) ---

_SEGMENT = struct.Struct('<6d?')
# What the kernel answers for coverage_native._SELF_TEXT: model bounds, model
# height, each distinct start line with the bounds extruded under it and the
# move that set each bound, and the packed support segments.
_RECORDED = (
    (-9.0, -0.0, 2.5, 8.25),
    1.6,
    [('; printing object Body id:0 copy 0', None),
     ('EXCLUDE_OBJECT_START NAME=Body_id_0_copy_0', ((1.0, -0.0, 2.5, 3.0), (2, 2, 3, 3))),
     ('EXCLUDE_OBJECT_START NAME=Lid', ((-9.0, 0.0, 0.0, 8.25), (8, 9, 9, 8)))],
    _SEGMENT.pack(4.0, 4.0, 0.2, 6.0, 5.0, 0.4, False) + _SEGMENT.pack(6.0, 5.0, 0.4, 7.0, 5.0, 0.4, True),
)


def _fake(monkeypatch, **attrs):
    module = types.ModuleType("print_handy.core._bounds_native")
    module.COVERAGE_SCAN_VERSION = cn.COVERAGE_SCAN_VERSION
    module.calls = []

    def coverage_scan(text):
        module.calls.append(text)
        if text != cn._SELF_TEXT:
            raise AssertionError("the stand-in only knows the self-check text")
        return _RECORDED
    module.coverage_scan = coverage_scan
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setitem(sys.modules, "print_handy.core._bounds_native", module)
    import print_handy.core as core
    monkeypatch.setattr(core, "_bounds_native", module, raising=False)
    return module


def _counting_python(monkeypatch):
    calls = []
    real = sc._GcodeScan

    def counted(text):
        calls.append(text)
        return real(text)
    monkeypatch.setattr(sc, '_GcodeScan', counted)
    return calls


def _fields(scan):
    return tuple(repr(getattr(scan, name)) for name in FIELDS)


def test_a_verified_stand_in_is_used(monkeypatch):
    module = _fake(monkeypatch)
    want = _oracle(cn._SELF_TEXT)
    calls = _counting_python(monkeypatch)
    scan = sc.coverage_scan(cn._SELF_TEXT)
    assert isinstance(scan, sc._NativeScan) and _fields(scan) == want
    assert calls == [] and len(module.calls) == 2  # the self-check, then the scan


def test_without_the_extension_the_python_scan_serves_as_before(monkeypatch):
    monkeypatch.setitem(sys.modules, "print_handy.core._bounds_native", None)  # the import fails
    import print_handy.core as core
    monkeypatch.delattr(core, "_bounds_native", raising=False)
    calls = _counting_python(monkeypatch)
    text = _gcode(3, 'klipper')
    scan = sc.coverage_scan(text)
    assert not cn.available()
    assert calls == [text] and _fields(scan) == _oracle(text)
    assert sc.coverage_scan(text) is not None and len(calls) == 3  # the oracle call above, then this one


def test_a_version_mismatch_falls_back(monkeypatch):
    module = _fake(monkeypatch, COVERAGE_SCAN_VERSION=cn.COVERAGE_SCAN_VERSION + 1)
    calls = _counting_python(monkeypatch)
    assert _fields(sc.coverage_scan(cn._SELF_TEXT)) == _oracle(cn._SELF_TEXT)
    assert calls and module.calls == []


@pytest.mark.parametrize('reply', [
    ((-9.0, 0.0, 2.5, 8.25),) + _RECORDED[1:],              # a lost minus zero
    _RECORDED[:1] + (1.4,) + _RECORDED[2:],                 # another height
    _RECORDED[:2] + (_RECORDED[2][:2],) + _RECORDED[3:],    # a lost object
    _RECORDED[:3] + (_RECORDED[3][:49],),                   # a lost segment
])
def test_a_self_check_mismatch_falls_back(monkeypatch, reply):
    _fake(monkeypatch, coverage_scan=lambda text: reply)
    calls = _counting_python(monkeypatch)
    assert _fields(sc.coverage_scan(cn._SELF_TEXT)) == _oracle(cn._SELF_TEXT)
    assert calls


def test_a_kernel_fault_falls_back_and_sticks(monkeypatch):
    module = _fake(monkeypatch)
    calls = _counting_python(monkeypatch)
    assert isinstance(sc.coverage_scan(cn._SELF_TEXT), sc._NativeScan)

    def boom(text):
        raise ValueError("native defect")
    module.coverage_scan = boom
    text = "G1 X1 Y1 E1\n"
    assert _fields(sc.coverage_scan(text)) == _oracle(text)
    module.coverage_scan = lambda text: _RECORDED
    assert _fields(sc.coverage_scan(text)) == _oracle(text), "the native path stays off"
    assert calls.count(text) == 4  # two scans and the two oracle calls above


@pytest.mark.parametrize('reply', [
    _RECORDED[:3] + (_RECORDED[3][:-1],),                                             # not whole segments
    _RECORDED[:2] + ([('EXCLUDE_OBJECT_START NAME=a', ((1.0, 2.0, 3.0), (1, 1, 1)))], _RECORDED[3]),
    ((1.0, 2.0, 3.0),) + _RECORDED[1:],
])
def test_a_malformed_reply_is_a_fault_not_a_result(monkeypatch, reply):
    module = _fake(monkeypatch)
    assert cn.available()
    module.coverage_scan = lambda text: reply
    assert cn.scan("G1 X1 Y1 E1\n") is None
    assert not cn.available()


def test_non_ascii_text_never_reaches_the_kernel(monkeypatch):
    module = _fake(monkeypatch)
    assert cn.available()
    before = len(module.calls)
    for text in ("G1 X1 Y1 E1 ; café\n", "G1 X١ Y1 E1\n", "G1 X1 Y1 E1\x85G1 X5 Y5 E1\n"):
        assert _fields(sc.coverage_scan(text)) == _oracle(text)
    assert len(module.calls) == before


def test_the_python_setting_never_touches_the_kernel(monkeypatch):
    def refuse(text):
        raise AssertionError("native used")
    _fake(monkeypatch, coverage_scan=refuse)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "python")
    assert not cn.available()
    assert _fields(sc.coverage_scan(cn._SELF_TEXT)) == _oracle(cn._SELF_TEXT)


def test_the_native_setting_raises_instead_of_falling_back(monkeypatch):
    _fake(monkeypatch, COVERAGE_SCAN_VERSION=0)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "native")
    for _ in range(2):  # the verdict is cached; the second call still refuses
        with pytest.raises(cn.NativeRequired, match="native coverage scan required"):
            sc.coverage_scan("G1 X1 Y1 E1\n")


def test_the_native_setting_raises_on_a_fault(monkeypatch):
    module = _fake(monkeypatch)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "native")
    assert isinstance(sc.coverage_scan(cn._SELF_TEXT), sc._NativeScan)

    def boom(text):
        raise ValueError("native defect")
    module.coverage_scan = boom
    with pytest.raises(cn.NativeRequired, match="required but failed"):
        sc.coverage_scan(cn._SELF_TEXT)


def test_the_native_setting_still_reads_non_ascii_text_in_python(monkeypatch):
    """By design, as for the other kernels: the port covers ASCII only, so a G-code
    with an accented object name is read by the Python scan, never refused."""
    module = _fake(monkeypatch)
    monkeypatch.setenv("PRINT_HANDY_BOUNDS_IMPL", "native")
    assert isinstance(sc.coverage_scan(cn._SELF_TEXT), sc._NativeScan)
    before = len(module.calls)
    text = "EXCLUDE_OBJECT_START NAME=café\nG1 X1 Y1 E1\n"
    assert _fields(sc.coverage_scan(text)) == _oracle(text)
    assert len(module.calls) == before


def test_keyboard_interrupt_is_never_swallowed(monkeypatch):
    module = _fake(monkeypatch)
    assert cn.available()

    def interrupt(text):
        raise KeyboardInterrupt
    module.coverage_scan = interrupt
    with pytest.raises(KeyboardInterrupt):
        sc.coverage_scan("G1 X1 Y1 E1\n")
    assert cn.available(), "an interrupt is not a kernel fault"


def test_the_legacy_switch_still_wins(monkeypatch):
    module = _fake(monkeypatch)
    monkeypatch.setenv('PRINT_HANDY_COVERAGE_SCAN', 'legacy')
    assert sc.coverage_scan(cn._SELF_TEXT) is None
    assert module.calls == []
