"""Offering to join parts allowed by '// May join:' (#2334).

Covers strict header parsing, never joining without '// May join:', real
OpenSCAD union of touching parts leaving Option 1 untouched, refusing gaps
(two solids), every step-3 refusal check, never choosing an auto-joined option
automatically, OpenSCAD failure and timeout handling, and leftover screw hole
wording.
"""
import hashlib
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from print_handy.core import assembly_check, design, design_options
from print_handy.core.geometry_layout import write_binary_stl

from tests.core.test_assembly_adversarial_2230 import box

needs_openscad = pytest.mark.skipif(not shutil.which("openscad"), reason="openscad not installed")

BED_CFG = {"printer": {"bed_mm": [220, 220], "max_print_height_mm": 220}}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _shifted_box(w, d, h, ox=0.0, oy=0.0, oz=0.0):
    return [[[x + ox, y + oy, z + oz] for x, y, z in tri] for tri in box(w, d, h)]


def _review(paths, record):
    bed = (220.0, 220.0, 220.0)
    project = {
        "schema": "project_v1",
        "project_id": "project-may-join",
        "title": "may join test",
        "source_kind": "ai_design",
        "components": [
            {
                "component_id": f"source{i}",
                "name": Path(p).name,
                "required": True,
                "quantity_required": 1,
                "source_file": str(p),
                **({k: row[k]} if (k := "role") in row else {}),
                **({"assembly_transform": row["assembly_transform"]}
                   if row.get("assembly_transform") else {}),
            }
            for i, (p, row) in enumerate(zip(paths, record["parts"], strict=True), 1)
        ],
    }
    findings = assembly_check.review(paths, bed_mm=bed, rack_units=record.get("rack_units"),
                                     project=project)
    failures = [(f"{f.part}: " if f.part else "") + f.message
                for f in findings if f.level == "fail"]
    return {"blocked": bool(failures), "failures": failures, "warnings": [], "lines": [],
            "paths": paths, "record": record}


def _strip_fixture(tmp_path, *, outer_x=80.0, base_size=(60, 40, 10),
                   inner_size=(20, 40, 10), outer_size=(20, 40, 10),
                   extra_options=None, use=None, print_map=None, keep_clear=None,
                   may_join=None, hardware=None, rack_units=None,
                   inner_role="structural", outer_role="structural",
                   inner_placed=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    p1 = write_binary_stl(box(*base_size), tmp_path / "base-plate.stl")
    p2 = write_binary_stl(box(*inner_size), tmp_path / "inner-block.stl")
    p3 = write_binary_stl(box(*outer_size), tmp_path / "outer-block.stl")
    rows = [
        {"index": 1, "part": "base plate", "file": p1.name, "role": "structural",
         "assembly_transform": {"translate_mm": [0.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]}},
        {"index": 2, "part": "inner block", "file": p2.name, "role": inner_role,
         **({"assembly_transform": {"translate_mm": [60.0, 0.0, 0.0],
                                    "rotate_deg": [0.0, 0.0, 0.0]}} if inner_placed else {})},
        {"index": 3, "part": "outer block", "file": p3.name, "role": outer_role,
         "assembly_transform": {"translate_mm": [outer_x, 0.0, 0.0],
                                "rotate_deg": [0.0, 0.0, 0.0]}},
    ]
    declared = {
        "options": extra_options or [
            {"number": 1, "parts": [1, 2, 3], "joints": 2, "hardware": hardware},
        ],
        "use": use,
        "print": print_map or {},
        "keep_clear": keep_clear or [],
        "requires": [],
        "may_join": [[2, 3]] if may_join is None else may_join,
    }
    record = {"session_id": "s-2334", "turn": 1, "title": "strip", "parts": rows,
              "design_options": declared}
    if rack_units:
        record["rack_units"] = rack_units
    return [p1, p2, p3], record


def _fake_union_runner(tris):
    """Return a subprocess runner writing ``tris`` as the joined binary STL."""
    def run(cmd, **_kwargs):
        out = Path(cmd[cmd.index("-o") + 1])
        write_binary_stl(tris, out)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return run


@pytest.mark.parametrize("line,needle", [
    ("// May join 2, 3", "is not readable"),
    ("// May join: []", "needs part numbers"),
    ("// May join: [2]", "at least two parts"),
    ("// May join: [2, 9]", "declares parts 1 to 3"),
    ("// May join: [2, 2]", "names a part twice"),
    ("// May join: [2, 3]\n// May join: [3, 2]", "name the same parts"),
    ("// Option 1: parts=[1, 2, 3]\n// Option 2: parts=[1, 2]\n"
     "// Option 3: parts=[1, 3]\n// Option 4: parts=[2, 3]\n// May join: [2, 3]",
     "at most 4 options"),
])
def test_may_join_parsing_is_strict_and_rejects_bad_lines(line, needle):
    names = ["base plate", "inner block", "outer block"]
    with pytest.raises(ValueError, match=needle):
        design_options.read_options(line + "\n", names)


def test_may_join_allows_use_option_2():
    names = ["base plate", "inner block", "outer block"]
    source = "// Parts: base plate, inner block, outer block\n// May join: [2, 3]\npart = 0;\n"
    declared = design_options.read_options(source, names)
    assert declared["may_join"] == [[2, 3]]
    updated, changes = design_options.choose_option(source, names, "use option 2")
    assert changes == [("option", None, 2)]
    assert "// Use option: 2" in updated


def test_without_may_join_no_joined_part_is_ever_made(tmp_path):
    paths, record = _strip_fixture(tmp_path, may_join=[])
    with mock.patch.object(design, "render_scad",
                           side_effect=AssertionError("must not call OpenSCAD")):
        out = design_options.minimize(paths, record, cfg=BED_CFG, review=_review)
    assert len(out["plan"]["options"]) == 1
    assert out["plan"]["chosen"] == 1
    assert out["plan"]["may_join"] == []


@needs_openscad
def test_touching_parts_union_with_real_openscad_and_leave_option_1_unchanged(tmp_path):
    paths, record = _strip_fixture(tmp_path)
    before = [_sha(p) for p in paths]
    out = design_options.minimize(paths, record, cfg=BED_CFG, review=_review)
    after = [_sha(p) for p in paths]
    assert after == before
    assert out["plan"]["chosen"] == 1
    opt2 = out["plan"]["options"][1]
    assert opt2["auto_joined"] is True
    assert opt2["rejected"] == []
    assert opt2["printed_parts"] == 2
    assert len(opt2["plates"]) == 1
    text = "\n".join(out["lines"])
    assert "Option 2 joins inner block and outer block: 2 printed parts on 1 plate" in text
    assert "Not checked: strength, heat, airflow, fastener fit, snaps." in text
    assert 'Say "use option 2" to choose it.' in text

    # Selecting Option 2 hands over the joined STL and leaves Option 1 untouched.
    record_chosen = dict(record, design_options=dict(record["design_options"], use=2))
    chosen = design_options.minimize(paths, record_chosen, cfg=BED_CFG, review=_review)
    assert chosen["blocked"] is False
    assert chosen["plan"]["chosen"] == 2
    assert len(chosen["paths"]) == 2
    assert [_sha(p) for p in paths] == before


@needs_openscad
def test_parts_with_a_gap_are_refused_as_two_solids(tmp_path):
    paths, record = _strip_fixture(tmp_path, outer_x=80.5)
    out = design_options.minimize(paths, record, cfg=BED_CFG, review=_review)
    assert out["plan"]["chosen"] == 1
    opt2 = out["plan"]["options"][1]
    assert any("gap" in r and "2 separate solids" in r for r in opt2["rejected"])


def test_each_step_3_check_refuses_a_broken_joined_part(tmp_path):
    # 1. Two solids (gap) via fake runner.
    p, r = _strip_fixture(tmp_path / "gap")
    two = box(20, 40, 10) + _shifted_box(20, 40, 10, ox=20.5)
    out = design_options.minimize(p, r, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(two))
    assert any("gap" in msg for msg in out["plan"]["options"][1]["rejected"])

    # 2. Does not fit bed with margins.
    p, r = _strip_fixture(tmp_path / "big", outer_size=(200, 40, 10), outer_x=80.0)
    out = design_options.minimize(p, r, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(box(220, 40, 10)))
    assert any("fits the bed only without" in msg or "does not fit" in msg
               for msg in out["plan"]["options"][1]["rejected"])

    # 3. Outline differs > 1 mm from Option 1.
    p, r = _strip_fixture(tmp_path / "outline")
    out = design_options.minimize(p, r, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(box(35, 40, 10)))
    assert any("assembled outline differs from Option 1" in msg
               for msg in out["plan"]["options"][1]["rejected"])

    # 4. Blocks a keep-clear zone.
    p, r = _strip_fixture(tmp_path / "zone",
                          keep_clear=[{"name": "port", "lo": [70, 42, 0], "hi": [90, 50, 10],
                                       "open": None}])
    out = design_options.minimize(p, r, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(box(40, 52, 10)))
    assert any("blocks the keep-clear zone 'port'" in msg
               for msg in out["plan"]["options"][1]["rejected"])

    # 5. Less than 90% of Option 1's material is refused (rejected, not merely needs_decision).
    p, r = _strip_fixture(tmp_path / "vol")
    out = design_options.minimize(p, r, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(_shifted_box(40, 20, 10)))
    assert any("clearly less material" in msg for msg in out["plan"]["options"][1]["rejected"])

    # 6. Different colors or materials refused without even calling OpenSCAD.
    p, r = _strip_fixture(tmp_path / "color",
                          print_map={2: {"colors": ["red"]}, 3: {"colors": ["blue"]}})
    with mock.patch.object(design, "render_scad", side_effect=AssertionError("no join")):
        out = design_options.minimize(p, r, cfg=BED_CFG, review=_review)
    assert any("different declared color or material" in msg
               for msg in out["plan"]["options"][1]["rejected"])

    # 7. Declared print order refused.
    p, r = _strip_fixture(tmp_path / "order", print_map={3: {"after": [2]}})
    out = design_options.minimize(p, r, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(box(40, 40, 10)))
    assert any("declared print order" in msg for msg in out["plan"]["options"][1]["rejected"])

    # 8. Fails assembly review (interpenetrates base plate).
    p, r = _strip_fixture(tmp_path / "review", base_size=(60, 40, 10))
    # Joined box wider than 40 mm shifted back so it collides? Place base overlapping joined box.
    r["parts"][0]["assembly_transform"]["translate_mm"] = [10.0, 0.0, 0.0]
    out = design_options.minimize(p, r, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(box(40, 40, 10)))
    assert any("interpenetrate" in msg for msg in out["plan"]["options"][1]["rejected"])


def test_auto_joined_option_is_never_chosen_automatically(tmp_path):
    # Make Option 1 take 2 plates (base 180x180 + two touching blocks 40x40 each)?
    # Even simpler: fewer printed parts (2 vs 3) with identical outline and volume
    # and no requires/rack_units. Option 1 must still be kept automatically.
    paths, record = _strip_fixture(tmp_path)
    out = design_options.minimize(paths, record, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(box(40, 40, 10)))
    opt2 = out["plan"]["options"][1]
    assert opt2["rejected"] == []
    assert opt2["printed_parts"] < out["plan"]["options"][0]["printed_parts"]
    assert out["plan"]["chosen"] == 1
    assert 'Say "use option 2" to choose it.' in "\n".join(out["lines"])


def test_openscad_failure_and_timeout_leave_option_1_unchanged_and_say_so(tmp_path):
    paths, record = _strip_fixture(tmp_path / "fail")

    def fail_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "ERROR: union failed")

    out_fail = design_options.minimize(paths, record, cfg=BED_CFG, review=_review,
                                       join_runner=fail_run)
    assert out_fail["plan"]["chosen"] == 1
    assert any("OpenSCAD could not join" in r
               for r in out_fail["plan"]["options"][1]["rejected"])

    def timeout_run(cmd, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, 15)

    out_to = design_options.minimize(paths, record, cfg=BED_CFG, review=_review,
                                     join_runner=timeout_run)
    assert out_to["plan"]["chosen"] == 1
    assert out_to["plan"]["time_limit_reached"] is True
    assert any("timeout" in r.casefold() for r in out_to["plan"]["options"][1]["rejected"])


def test_leftover_screw_holes_are_named_not_filled(tmp_path):
    paths, record = _strip_fixture(tmp_path, hardware="4 M4 screws")
    out = design_options.minimize(paths, record, cfg=BED_CFG, review=_review,
                                  join_runner=_fake_union_runner(box(40, 40, 10)))
    text = "\n".join(out["lines"])
    assert "leftover screw holes (4 M4 screws) are kept as drawn, not filled" in text


@pytest.mark.parametrize(("hardware", "names", "note"), [
    (None, ["cable duct", "base"], "through holes are kept as drawn, not filled"),
    (None, ["vent hole cover", "base"], "leftover holes are kept as drawn, not filled"),
    (None, ["screw boss", "base"], "leftover screw holes are kept as drawn, not filled"),
    ("2 M3 bolts", ["lid", "base"], "leftover screw holes (2 M3 bolts) are kept as drawn, not filled"),
])
def test_a_hole_is_called_a_screw_hole_only_when_the_design_names_a_fastener(monkeypatch, hardware, names, note):
    """The mesh shows that a hole goes through, not what it is for: a cable or air passage is not a screw hole."""
    monkeypatch.setattr(design_options, "_mesh_has_through_hole", lambda path: True)
    parts = [{"name": name} for name in names]
    assert design_options._leftover_holes_note({"path": "joined.stl"}, {"hardware": hardware}, parts, []) == note
