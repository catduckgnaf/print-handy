"""Per-adapter calibration requirements, stated as facts with provenance (#2117, phase 1).

A requirement says what an adapter needs to be known about a printer's calibration, who enforces it,
and where that statement comes from. It never carries a calibration value: no Z offset, tool offset,
mesh or nozzle size lives here, so nothing can be copied from one printer or model to another.
Evidence comes only from the printer's own hardware record (or, for a printer-side gate, from the
printer at print start), and when nothing evidences a requirement its status is ``unknown``.

Calibration never blocks slicing. ``hardware_repair.readiness`` reports it beside the mandatory
slice facts, and ``slice_ready`` depends on those alone.

Declare a requirement on the adapter class::

    class MyAdapter(KlipperAdapter):
        calibration_requirements = (CalibrationRequirement(...),)

An adapter that declares nothing inherits :data:`UNDECLARED`, which reports ``unknown`` and says so.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# Who enforces the requirement.
RECORD = "record"            # Print Handy checks the printer's hardware record before it launches
PRINTER = "printer"          # the printer's own firmware gates the start; Print Handy reads that at start
NOT_TRACKED = "not_tracked"  # Print Handy neither runs, requires nor records it; the printer owns it
UNKNOWN = "unknown"          # no source in this repository says what this adapter requires
ENFORCEMENTS = (RECORD, PRINTER, NOT_TRACKED, UNKNOWN)

# How the statement is known.
BASIS_GATE = "print_handy_gate"   # a check in this repository enforces it
BASIS_PRINTER = "printer_gate"    # the printer's firmware enforces it and this repository reads the result
BASIS_POLICY = "policy"           # Print Handy chooses not to run or hold it
BASIS_NONE = "none"               # no source
BASES = (BASIS_GATE, BASIS_PRINTER, BASIS_POLICY, BASIS_NONE)

# Status of one requirement against a record.
OK = "ok"
UNKNOWN_STATUS = "unknown"
NOT_TRACKED_STATUS = "not_tracked"

ZMOD_Z_OFFSET = "zmod_z_offset_authority"


@dataclass(frozen=True)
class CalibrationRequirement:
    key: str
    label: str
    enforcement: str
    basis: str
    source: str            # file or document that establishes the statement; never a value
    recovery: str          # the one step that supplies the missing evidence
    verified: bool = False  # True only when observed on hardware, which these statements are not yet

    def __post_init__(self):
        if self.enforcement not in ENFORCEMENTS:
            raise ValueError(f"requirement {self.key}: enforcement must be one of {ENFORCEMENTS}")
        if self.basis not in BASES:
            raise ValueError(f"requirement {self.key}: basis must be one of {BASES}")
        if not self.source.strip():
            raise ValueError(f"requirement {self.key}: a requirement without a source is not a fact")
        if self.enforcement == RECORD and self.basis != BASIS_GATE:
            raise ValueError(f"requirement {self.key}: only a check in this repository can be "
                             "enforced against the record")


UNDECLARED = CalibrationRequirement(
    key="calibration",
    label="calibration",
    enforcement=UNKNOWN,
    basis=BASIS_NONE,
    source="none: this adapter declares no calibration requirement",
    recovery="calibrate at the printer; Print Handy holds no calibration value for this adapter "
             "and never borrows one from another printer or a model default")

ZMOD_Z_OFFSET_AUTHORITY = CalibrationRequirement(
    key=ZMOD_Z_OFFSET,
    label="verified Z offset (native screen authority)",
    enforcement=RECORD,
    basis=BASIS_GATE,
    source="print_handy/core/printer_state.py offset_authority_problems; docs/CALIBRATION.md",
    recovery="measure and record it with `printer_state set --z-offset <mm>` after calibrating; "
             "another printer's offset is never borrowed")


def _finite_number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # A record can hold an arbitrarily large JSON integer that no float can represent; it is
        # not a usable offset, so it is not evidence.
        return False


def _zmod_z_offset_evidence(record):
    """(status, observed) for the ZMod Z offset authority, read from this printer's own record only."""
    authority = record.get("calibration_authority")
    authority = authority if isinstance(authority, dict) else {}
    baseline = record.get("calibration_baseline")
    baseline = baseline if isinstance(baseline, dict) else {}
    mode = authority.get("mode")
    confirmed = authority.get("operator_confirmed") is True
    observed = {"mode": mode, "operator_confirmed": authority.get("operator_confirmed"),
                "z_offset_verified": record.get("z_offset_verified")}
    if confirmed and mode == "native" and _finite_number(baseline.get("native_zProbeOffset")):
        return OK, observed
    if (confirmed and mode == "screenless" and record.get("z_offset_verified") is True
            and _finite_number(record.get("z_offset_mm"))):
        return OK, observed
    return UNKNOWN_STATUS, observed


_EVIDENCE = {ZMOD_Z_OFFSET: _zmod_z_offset_evidence}


def declared(adapter):
    """The requirements ``adapter`` (an instance, a class or a duck object) declares, never empty.

    An adapter with a native screen that declares nothing is held to the ZMod Z offset authority,
    which is what the launch gate has always required of it.
    """
    found = getattr(adapter, "calibration_requirements", None)
    if found:
        return tuple(found)
    if getattr(adapter, "has_native_screen", False):
        return (ZMOD_Z_OFFSET_AUTHORITY,)
    return (UNDECLARED,)


def evaluate(requirement, record):
    """One requirement against one printer's hardware record: what is known, from where, what is missing.

    Reads only ``record``. A requirement the record cannot evidence is ``unknown``; one Print Handy
    does not track is ``not_tracked``. Neither is a refusal.
    """
    record = record if isinstance(record, dict) else {}
    check = _EVIDENCE.get(requirement.key)
    if requirement.enforcement == NOT_TRACKED:
        status, observed = NOT_TRACKED_STATUS, None
    elif check is not None:
        status, observed = check(record)
    else:
        status, observed = UNKNOWN_STATUS, None
    return {"key": requirement.key, "requirement": requirement.label,
            "enforcement": requirement.enforcement, "basis": requirement.basis,
            "source": requirement.source, "verified": requirement.verified, "status": status,
            "observed": observed,
            "recovery": None if status == OK else requirement.recovery}
