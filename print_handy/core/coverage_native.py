"""Dispatch to the native support coverage scan (#2171).

``support_clearance._GcodeScan`` walks a sliced G-code once for everything
the coverage check reads: model bounds, per-object bounds, model height and
the support toolpath segments. On a 1.28 million line G-code that walk is
about 3.6 s of Python. The kernel (``native/bounds/src/coverage.rs``) does
the same walk and returns the model bounds, the model height, the segments
and, for each distinct object start line, the bounds extruded under it.
Naming stays here: ``support_clearance._instance_key`` (URL unquoting, the
name normalization and the Orca id/copy suffix) maps each start line to its
instance exactly as the oracle's bookkeeping does, and the lines of one
instance are merged. The kernel reports which move set each bound, so the
merge keeps what the oracle keeps: among equal values the first one seen.

``_GcodeScan`` stays forever as the fallback and the test oracle, and the
kernel is used under the bounds extension's rules (``print_handy.gcode.bounds``):
only for pure-ASCII text, only when the extension imports, reports the
expected ``COVERAGE_SCAN_VERSION`` and passes a golden self-check, and never
when ``PRINT_HANDY_BOUNDS_IMPL=python``. A kernel fault is logged and
disables the kernel for the rest of the process;
``PRINT_HANDY_BOUNDS_IMPL=native`` turns a missing, mismatched or failing
kernel into an error (``NativeRequired``) instead. Non-ASCII text takes the
Python scan under every setting, ``native`` included: the kernel implements
the ASCII subset of the patterns, so this is how the two stay equal, not a
fallback from a fault.
"""
import logging
import os
import struct

logger = logging.getLogger(__name__)

# The coverage scan's semantics version; bump with any change to the contract.
COVERAGE_SCAN_VERSION = 1
_NEVER_SWALLOW = (KeyboardInterrupt, SystemExit, GeneratorExit)
# One support segment: (start x, start y, start z, x, y, z, is_interface).
_SEGMENT = struct.Struct('<6d?')

_module = None
_broken = False


class NativeRequired(RuntimeError):
    """``PRINT_HANDY_BOUNDS_IMPL=native`` and the kernel is missing or failed."""


def _setting():
    return os.environ.get("PRINT_HANDY_BOUNDS_IMPL", "auto").strip().lower()


# Golden self-check: the oracle's answers (``repr`` of each field), recorded
# once. The text has both marker spellings for one instance, a second
# instance, a support and an interface segment, a move on a marker line, a
# move outside any object, and numbers of every shape the pattern reads.
_SELF_TEXT = (
    "G1 X100 Y100 Z.2 E1\n"
    "; printing object Body id:0 copy 0\n"
    "EXCLUDE_OBJECT_START NAME=Body_id_0_copy_0\n"
    ";TYPE:Outer wall\n"
    "G1 X1 Y-0 E.5\n"
    "g01 x2.5Y3 e1\n"
    ";TYPE:Support\n"
    "G1 X4 Y4\n"
    "G1 X6 Y5 Z0.4 E1\n"
    ";TYPE:Support interface\n"
    "G1 X7 E1 ; stop printing object Body id:0 copy 0\n"
    "EXCLUDE_OBJECT_END NAME=Body_id_0_copy_0\n"
    ";TYPE:Inner wall\n"
    "G1 X50 Y50 E1\n"
    "EXCLUDE_OBJECT_START NAME=Lid\n"
    "G1 X-9 Y8.25 Z1.6 E1\n"
    "G1 X0 Y0 E-1\rG1 X-0 Y9\x1f\n"
    "EXCLUDE_OBJECT_END NAME=Lid\n"
)
_SELF_EXPECTED = (
    "(-9.0, -0.0, 2.5, 8.25)",
    "[{'name': 'Body', 'bounds': (1.0, -0.0, 2.5, 3.0)}, {'name': 'Lid', 'bounds': (-9.0, 0.0, 0.0, 8.25)}]",
    "1.6",
    "[(4.0, 4.0, 0.2, 6.0, 5.0, 0.4, False), (6.0, 5.0, 0.4, 7.0, 5.0, 0.4, True)]",
)


def _run(module, text):
    """One native scan: ``(model_bounds, object_bounds, model_height, segments)``."""
    from .support_clearance import _instance_key
    model_bounds, model_height, markers, packed = module.coverage_scan(text)
    # The oracle's instance bookkeeping, once per distinct start line: the
    # first line of a key creates the instance, and a later line names it
    # only while it has no name.
    by_key, order = {}, []
    for line, marked in markers:
        name, key = _instance_key(line)
        entry = by_key.get(key)
        if entry is None:
            entry = by_key[key] = [name, None, None]
            order.append(entry)
        elif entry[0] is None:
            entry[0] = name
        if marked is None:
            continue
        box, set_at = marked
        box, set_at = [float(v) for v in box], [int(n) for n in set_at]
        if len(box) != 4 or len(set_at) != 4:
            raise ValueError("native coverage scan returned malformed object bounds")
        if entry[1] is None:
            entry[1], entry[2] = box, set_at
            continue
        # Low bounds fall and high bounds rise by strict comparison in the
        # oracle, so an equal value from an earlier move is the one it holds.
        for k in range(4):
            held = entry[1][k]
            if (box[k] < held if k < 2 else box[k] > held) or (box[k] == held and set_at[k] < entry[2][k]):
                entry[1][k], entry[2][k] = box[k], set_at[k]
    if model_bounds is not None:
        model_bounds = tuple(float(v) for v in model_bounds)
        if len(model_bounds) != 4:
            raise ValueError("native coverage scan returned malformed model bounds")
    object_bounds = [{'name': name, 'bounds': tuple(box)} for name, box, _ in order if box is not None]
    if model_height is not None:
        model_height = float(model_height)
    return model_bounds, object_bounds, model_height, list(_SEGMENT.iter_unpack(packed))


def _self_check(module):
    got = tuple(repr(part) for part in _run(module, _SELF_TEXT))
    if got != _SELF_EXPECTED:
        raise ValueError(f"native coverage scan self-check mismatch: {got!r}")


def _load():
    """The verified native module, or None. Cached; a failure is not retried."""
    global _module, _broken
    if _module is not None or _broken:
        return _module
    try:
        from . import _bounds_native as module
        version = getattr(module, "COVERAGE_SCAN_VERSION", None)
        if version != COVERAGE_SCAN_VERSION:
            raise ValueError(f"native coverage scan version {version!r} != expected {COVERAGE_SCAN_VERSION}")
        _self_check(module)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _broken = True
        if _setting() == "native":
            raise NativeRequired(f"native coverage scan required but unavailable: {exc}") from exc
        logger.debug("native coverage scan unavailable, using Python: %s", exc)
        return None
    _module = module
    return module


def _reset_cache():
    """Forget the cached module verdict (tests only)."""
    global _module, _broken
    _module = None
    _broken = False


def available():
    """True when the native scan will be used for ASCII text."""
    if _setting() == "python":
        return False
    return _load() is not None and not _broken


def scan(text):
    """``_GcodeScan``'s four fields from the kernel, or None for "use Python".

    None under the ``python`` setting, for non-ASCII text (every setting),
    when the kernel is unavailable (``auto``) and after a kernel fault
    (``auto``), which disables it for the rest of the process. Under
    ``native`` an unavailable, disabled or faulting kernel raises
    NativeRequired instead.
    """
    global _broken
    setting = _setting()
    if setting == "python" or not isinstance(text, str) or not text.isascii():
        return None
    required = setting == "native"
    if _broken:
        if required:
            raise NativeRequired("native coverage scan required but unavailable: "
                                 "disabled after an earlier failure in this process")
        return None
    module = _load()
    if module is None:
        return None
    try:
        return _run(module, text)
    except BaseException as exc:
        if isinstance(exc, _NEVER_SWALLOW):
            raise
        _broken = True
        if required:
            raise NativeRequired(f"native coverage scan required but failed: {exc!r}") from exc
        logger.warning("native coverage scan failed (%r); using Python", exc)
        return None
