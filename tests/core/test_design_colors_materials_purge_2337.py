"""Design review checks for declared colors, materials and prime towers (#2337)."""
from unittest import mock

import pytest

from print_handy.core import assembly_check as ac
from print_handy.core import design_options, printer_state, projects

from tests.core.test_assembly_adversarial_2230 import box, only, verdicts, write
from tests.test_design_assembly_review_2230 import (
    design_env,  # noqa: F401
    slice_it,
)

AD5X_BED = (220, 220, 220)
U1_BED = (270, 270, 270)


def _manifest(paths, **overrides):
    rows = [dict(overrides.get(p.stem, {}), name=p.name) for p in paths]
    return projects.from_files("intake-2337", "ai_design", rows)


def _hw(*materials):
    return {
        "filament_slots": {str(i): {"material": m} for i, m in enumerate(materials, 1)},
        "spool": {},
    }


def _single_hw(material):
    return {"filament_slots": {}, "spool": {"material": material}}


def _materials_note(findings):
    return next(f.message for f in findings
                if f.code == "not_checked" and f.evidence["aspect"] == "materials")


# ------------------------------------------------------- 1. Too many filaments

@pytest.mark.parametrize("model,bed,limit,unit", [
    ("flashforge.ad5m", AD5X_BED, 1, "filament"),
    ("flashforge.ad5x", AD5X_BED, 4, "slots"),
    ("snapmaker.u1", U1_BED, 4, "heads"),
])
def test_too_many_filaments_fails_with_both_numbers(tmp_path, model, bed, limit, unit):
    paths = write(tmp_path, body=box(40, 40, 10), lid=box(40, 40, 5))
    too_many = [f"c{i}" for i in range(1, limit + 2)]
    at_limit = [f"c{i}" for i in range(1, limit + 1)]
    cfg = {"printer": {"model": model}}

    fail_findings = ac.review(paths, bed_mm=bed, cfg=cfg,
                              project=_manifest(paths, body={"colors": too_many}))
    found = only(fail_findings, "too_many_filaments")
    assert found.level == "fail"
    assert found.part == "body.stl"
    assert str(limit + 1) in found.message
    assert str(limit) in found.message
    assert unit in found.message

    ok_findings = ac.review(paths, bed_mm=bed, cfg=cfg,
                            project=_manifest(paths, body={"colors": at_limit}))
    assert [f for f in ok_findings if f.code == "too_many_filaments"] == []


def test_design_handoff_blocks_when_declared_colors_exceed_printer_capacity(design_env):  # noqa: F811
    design_env["printer"]["model"] = "flashforge.ad5x"
    source = "\n".join([
        "// Part: Five-color sign",
        "// Size: 80 x 40 x 10 mm",
        "// Parts: plate, frame",
        "// Print 1: color=red, green, blue, yellow, white; material=PLA",
        "part = 0;",
        "if (part == 0 || part == 1) cube([40, 40, 5]);",
        "if (part == 0 || part == 2) cube([40, 40, 5]);",
    ]) + "\n"
    with mock.patch.object(printer_state, "load", return_value=_hw("PLA")):
        run = slice_it(source)
    assert run.handed is None
    assert "FAIL [plate.stl]: needs 5 filaments at once, but this printer has 4 slots" in run.text


# ------------------------------------------------------- 2. Material not loaded

def test_declared_material_not_loaded_warns_without_failing(tmp_path):
    paths = write(tmp_path, body=box(50, 50, 10), lid=box(50, 50, 5))
    project = _manifest(paths, body={"material": "PETG"}, lid={"material": "PLA"})

    warn_findings = ac.review(paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5x"}},
                              project=project, hardware_state=_hw("PLA"))
    assert verdicts(warn_findings) == [("warn", "material_not_loaded", "body.stl")]
    assert "PETG" in only(warn_findings, "material_not_loaded").message

    # Loaded on both slots -> no warning.
    ok_findings = ac.review(paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5x"}},
                            project=project, hardware_state=_hw("PLA", "PETG"))
    assert verdicts(ok_findings) == []

    # Single-spool printer reads state["spool"].
    single_findings = ac.review(paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5m"}},
                                project=project, hardware_state=_single_hw("PLA"))
    assert verdicts(single_findings) == [("warn", "material_not_loaded", "body.stl")]


# -------------------------------------------- 3. Missing / unreadable hardware record

@pytest.mark.parametrize("state,error", [
    (None, None),
    ({}, None),
    (_hw("PLA"), "invalid JSON"),
])
def test_missing_or_unreadable_hardware_record_is_not_checked(tmp_path, state, error):
    paths = write(tmp_path, body=box(50, 50, 10), lid=box(50, 50, 5))
    project = _manifest(paths, body={"material": "PETG"})
    findings = ac.review(paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5x"}},
                         project=project, hardware_state=state, hardware_state_error=error)
    assert [f for f in findings if f.code == "material_not_loaded"] == []
    note = _materials_note(findings)
    assert "not checked: hardware record missing or unreadable" in note
    assert "not checked: hardware record missing or unreadable" in ac.summary_text(findings)


def test_design_handoff_reports_unreadable_hardware_record_as_not_checked(design_env):  # noqa: F811
    design_env["printer"]["model"] = "flashforge.ad5x"
    source = "\n".join([
        "// Part: Two-part clip",
        "// Size: 80 x 40 x 10 mm",
        "// Parts: base, cap",
        "// Print 1: material=PETG",
        "part = 0;",
        "if (part == 0 || part == 1) cube([40, 40, 5]);",
        "if (part == 0 || part == 2) cube([40, 40, 5]);",
    ]) + "\n"
    with mock.patch.object(printer_state, "load", side_effect=FileNotFoundError("missing")):
        run = slice_it(source)
    assert "not checked: hardware record missing or unreadable" in run.text
    assert "is not loaded on the printer" not in run.text


# ----------------------------------------------- 4. Incompatible mixed materials

def test_incompatible_mixed_materials_warn_with_temperatures(tmp_path):
    paths = write(tmp_path, body=box(50, 50, 10), lid=box(50, 50, 5))
    project = _manifest(paths, body={"materials": ["PLA", "ABS"]})
    findings = ac.review(paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5x"}},
                         project=project, hardware_state=_hw("PLA", "ABS"))
    warn = only(findings, "incompatible_materials")
    assert warn.level == "warn"
    assert warn.part == "body.stl"
    for needle in ("PLA", "ABS", "210", "60", "245", "100"):
        assert needle in warn.message

    # Same family within the 10 C tolerance does not warn.
    parsed = design_options.read_options("// Print 1: material=PLA, Silk PLA\n", ["body", "lid"])
    compat_project = _manifest(paths, body={"print": parsed["print"][1]})
    compat = ac.review(paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5x"}},
                       project=compat_project, hardware_state=_hw("PLA", "Silk PLA"))
    assert [f for f in compat if f.code == "incompatible_materials"] == []


# ------------------------------------------------- 5. Prime tower fit and purge

def test_prime_tower_fit_and_purge_wording(tmp_path):
    small = write(tmp_path, small_part=box(80, 80, 10), lid=box(40, 40, 5))
    small_findings = ac.review(
        small, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5x"}},
        project=_manifest(small, small_part={"colors": ["red", "blue"]}))
    tower_ok = only(small_findings, "prime_tower_needed")
    assert tower_ok.level == "info"
    assert tower_ok.part == "small_part.stl"
    assert "fits next to the part" in tower_ok.message
    assert "not known until slicing" in tower_ok.message
    text = ac.summary_text(small_findings)
    assert "NOTE [small_part.stl]:" in text
    assert "prime tower" in text and "not known until slicing" in text

    big = write(tmp_path, big_part=box(205, 205, 10), lid=box(40, 40, 5))
    big_findings = ac.review(
        big, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5x"}},
        project=_manifest(big, big_part={"colors": ["red", "blue"]}))
    tower_no = only(big_findings, "prime_tower_no_room")
    assert tower_no.level == "warn"
    assert tower_no.part == "big_part.stl"
    assert "does not fit next to the part" in tower_no.message
    assert "not known until slicing" in tower_no.message


# --------------------------------------------- 6. Nothing declared & reference

def test_nothing_declared_matches_baseline_and_reference_is_ignored(tmp_path):
    paths = write(tmp_path, a=box(50, 50, 10), b=box(50, 50, 5), ref=box(30, 30, 5))
    plain_default = ac.review(paths, bed_mm=AD5X_BED,
                              project=_manifest(paths, ref={"role": "reference"}))
    plain_with_printer = ac.review(
        paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5m"}},
        project=_manifest(paths, ref={"role": "reference"}),
        hardware_state=_single_hw("PLA"))
    assert [f.as_dict() for f in plain_default] == [f.as_dict() for f in plain_with_printer]
    assert _materials_note(plain_with_printer) == "colors, materials and purge"

    # A reference part is never printed, so declaring 6 colors / exotic material changes nothing.
    ref_declared = ac.review(
        paths, bed_mm=AD5X_BED, cfg={"printer": {"model": "flashforge.ad5m"}},
        project=_manifest(paths, ref={
            "role": "reference",
            "colors": ["c1", "c2", "c3", "c4", "c5", "c6"],
            "material": "PEEK",
        }),
        hardware_state=_single_hw("PLA"))
    assert verdicts(ref_declared) == []
    assert _materials_note(ref_declared) == "colors, materials and purge"
