"""Adversarial fixtures for the assembly checker (#2230 section 6, H3 to H5, H7, H8).

Every mesh is generated here from a few numbers. Each test pins the exact
verdict ``assembly_check.review`` gives: a failure, a warning, or an aspect
it says it did not check. Geometry cannot settle strength, airflow or a
purge tower, so for those the right answer is the ``not_checked`` finding,
and no finding that reads as a pass for them. The same review driven from
Slice it is in tests/test_design_assembly_adversarial_2230.py.
"""
import itertools
import math
import struct

import pytest

from print_handy.core import assembly_check as ac
from print_handy.core import projects
from print_handy.core.geometry_layout import write_binary_stl

BED = (220, 220, 220)


# ---------------------------------------------------------------- generated meshes

def cells(xs, ys, zs, filled=lambda i, j, k: True):
    """The closed surface of the filled cells of a grid with the given
    coordinates: L shapes, tubes, cavities and bridges without a CAD kernel."""
    size = (len(xs) - 1, len(ys) - 1, len(zs) - 1)

    def full(cell):
        return all(0 <= cell[a] < size[a] for a in range(3)) and filled(*cell)

    tris = []
    for cell in itertools.product(*(range(n) for n in size)):
        if not full(cell):
            continue
        for axis, step in itertools.product(range(3), (0, 1)):
            beside = list(cell)
            beside[axis] += 1 if step else -1
            if full(beside):
                continue
            u, v = (axis + 1) % 3, (axis + 2) % 3
            quad = []
            for du, dv in ((0, 0), (1, 0), (1, 1), (0, 1)):
                at = list(cell)
                at[axis] += step
                at[u] += du
                at[v] += dv
                quad.append((float(xs[at[0]]), float(ys[at[1]]), float(zs[at[2]])))
            if not step:
                quad.reverse()
            tris += [[quad[0], quad[1], quad[2]], [quad[0], quad[2], quad[3]]]
    return tris


def box(dx, dy, dz, at=(0, 0, 0)):
    return cells(*([at[i], at[i] + d] for i, d in enumerate((dx, dy, dz))))


def flipped(tris):
    return [tri[::-1] for tri in tris]


def mirrored(tris):
    return [[(-x, y, z) for x, y, z in tri][::-1] for tri in tris]


def handed_bracket(hole_at=1):
    """An L bracket with one through hole off to a side: it has a left and a right hand."""
    def filled(i, j, k):
        if k == 0:
            return not (i == 2 and j == hole_at)
        return j == 0 and i < 4
    return cells([0, 10, 20, 26, 40, 60], [0, 5, 15, 21, 40], [0, 5, 30], filled)


def sphere(radius, rings, sides):
    def at(i, j):
        if i in (0, rings):
            return (0.0, 0.0, radius if i == 0 else -radius)
        a, b = math.pi * i / rings, 2 * math.pi * (j % sides) / sides
        return (radius * math.sin(a) * math.cos(b), radius * math.sin(a) * math.sin(b),
                radius * math.cos(a))
    tris = []
    for i, j in itertools.product(range(rings), range(sides)):
        a, b, c, d = at(i, j), at(i + 1, j), at(i + 1, j + 1), at(i, j + 1)
        tris += ([[a, b, c]] if i < rings - 1 else []) + ([[a, c, d]] if i else [])
    return tris


def write(folder, **meshes):
    paths = []
    for name, tris in meshes.items():
        paths.append(folder / f"{name}.stl")
        write_binary_stl(tris, paths[-1])
    return paths


def placed(translate=(0, 0, 0), rotate=(0, 0, 0), role=None):
    declaration = {"assembly_transform": {"translate_mm": list(translate),
                                          "rotate_deg": list(rotate)}}
    return dict(declaration, role=role) if role else declaration


def verdicts(findings, *levels):
    """(level, code, part) of the findings that are not plain measurements."""
    return [(f.level, f.code, f.part) for f in findings if f.level in (levels or ("fail", "warn"))]


def only(findings, code):
    found = [f for f in findings if f.code == code]
    assert len(found) == 1, (code, verdicts(findings, "fail", "warn", "info"))
    return found[0]


def assert_not_checked(findings, *aspects):
    """The review says these aspects were not checked, in data and in words."""
    stated = {f.evidence["aspect"]: f for f in findings if f.code == "not_checked"}
    assert list(stated) == sorted(ac.NOT_CHECKED, key=list(ac.NOT_CHECKED).index)
    text = ac.summary_text(findings)
    assert "Also not checked, so still unproven: " in text
    for aspect in aspects:
        assert stated[aspect].level == "info"
        assert ac.NOT_CHECKED[aspect] in text


def test_the_generated_solids_are_sound(tmp_path):
    """A broken fixture would make the tests below pass for the wrong reason."""
    for path in write(tmp_path, bracket=handed_bracket(), box=box(1, 2, 3), ball=sphere(5, 6, 8),
                      other=mirrored(handed_bracket()), comb=comb()):
        info = ac.describe_part(path).info
        assert info["watertight"] and info["winding_consistent"] and not info["inside_out"]
        assert (info["non_manifold_edges"], info["shell_count"]) == (0, 1)


# ---------------------------------------------------------------- H3: infeasible cases

@pytest.mark.parametrize("side, expected", [
    (205, []),                                                      # 7.5 mm a side
    (212, [("warn", "bed_margin_unproven", "tray.stl")]),           # 4 mm: a brim may not fit
    (221, [("fail", "exceeds_bed", "tray.stl")]),
])
def test_a_brim_or_purge_tower_over_an_exclusion_is_never_called_clear(tmp_path, side, expected):
    paths = write(tmp_path, tray=box(side, side, 5), arm=box(50, 50, 5))
    findings = ac.review(paths, bed_mm=BED)
    assert verdicts(findings) == expected
    assert_not_checked(findings, "slicer_clearance")
    # With a declared exclusion zone that blocks the tray's brim, review fails and names both.
    if side == 205:
        blocked = ac.review(
            paths, bed_mm=BED, exclusions=[(0, 0, 12, 220)],
            declarations={"tray.stl": {"brim_mm": 5}})
        fail = only(blocked, "exclusion_zone_blocked")
        assert fail.level == "fail" and fail.part == "tray.stl"
        assert "[0, 0] to [12, 220] mm" in fail.message


def test_a_part_that_only_fits_turned_over_fails_as_exported(tmp_path):
    """230 mm tall and 40 mm wide: lying down is another print, with other
    supports and other holes, so neither the bed nor a declared placement
    that lays it down makes it fit."""
    paths = write(tmp_path, post=box(40, 40, 230), arm=box(50, 50, 5))
    findings = ac.review(paths, bed_mm=(250, 250, 220), declarations={
        "post.stl": placed(rotate=(90, 0, 0)), "arm.stl": placed((100, 0, 0))})
    assert verdicts(findings) == [("fail", "too_tall", "post.stl")]
    assert_not_checked(findings, "print_orientation")


def test_a_hole_that_prints_differently_lying_down_is_not_judged(tmp_path):
    """Undeclared parts stay unchecked; a declared print orientation warns on sideways holes."""
    def drilled(i, j, k):
        return not (i == j == 1)
    flat = cells([0, 20, 26, 46], [0, 20, 26, 46], [0, 5], drilled)
    upright = [[(x, z, y) for x, y, z in tri][::-1] for tri in flat]
    paths = write(tmp_path, flat=flat, upright=upright)
    findings = ac.review(paths, bed_mm=BED)
    assert verdicts(findings) == []
    assert_not_checked(findings, "print_orientation", "openings")
    oriented = ac.review(paths, bed_mm=BED, declarations={
        "flat.stl": {"print_orientation": [0, 0, 0]},
        "upright.stl": {"print_orientation": [0, 0, 0]},
    })
    assert ("warn", "orientation_side_hole", "upright.stl") in verdicts(oriented)
    assert ("warn", "orientation_support_needed", "upright.stl") in verdicts(oriented)
    assert [f for f in oriented if f.part == "flat.stl" and f.level == "warn"] == []


def test_parts_that_fit_one_at_a_time_are_not_said_to_share_a_plate(tmp_path):
    paths = write(tmp_path, a=box(200, 200, 5), b=box(200, 200, 5))
    findings = ac.review(paths, bed_mm=BED)
    assert verdicts(findings) == []
    assert [f.part for f in findings if f.code == "bed_fit"] == ["a.stl", "b.stl"]
    packing = only(findings, "plate_packing")
    assert packing.evidence["plates"] == 2
    assert "2 plates" in ac.summary_text(findings)
    assert_not_checked(findings, "plate_packing")
    together = ac.review(paths, bed_mm=BED, print_together=True)
    assert ("fail", "cannot_print_together", None) in verdicts(together)


@pytest.mark.parametrize("offset", [(20, 20, 0), (20, 20, 20)])
def test_placed_parts_that_meet_in_an_edge_or_a_point_are_not_said_to_be_joined(tmp_path, offset):
    paths = write(tmp_path, a=box(20, 20, 20), b=box(20, 20, 20))
    findings = ac.review(paths, bed_mm=BED,
                         declarations={"a.stl": placed(), "b.stl": placed(offset)})
    assert verdicts(findings) == []
    assert "cannot collide" in only(findings, "assembly_no_collision").message
    assert_not_checked(findings, "joints")


@pytest.mark.parametrize("offset, code", [
    ((20, 20, 0), "mesh_topology"),         # a shared edge: four faces on it
    ((20, 20, 20), "disconnected_bodies"),  # a shared corner
])
def test_one_file_joined_only_by_an_edge_or_a_point_fails(tmp_path, offset, code):
    paths = write(tmp_path, pair=box(20, 20, 20) + box(20, 20, 20, offset), arm=box(50, 50, 5))
    findings = ac.review(paths, bed_mm=BED)
    assert ("fail", code, "pair.stl") in verdicts(findings)


def test_a_mirrored_arm_that_is_the_same_hand_twice_fails(tmp_path):
    arm = handed_bracket()
    good = ac.review(write(tmp_path, left_arm=arm, right_arm=mirrored(arm)), bed_mm=BED)
    assert verdicts(good) == [] and only(good, "mirror_ok")
    bad = ac.review(write(tmp_path, left_arm=arm, right_arm=arm), bed_mm=BED)
    assert verdicts(bad) == [("fail", "mirror_same_hand", "left_arm.stl|right_arm.stl")]


def test_a_mirrored_pair_with_a_hole_moved_is_not_confirmed(tmp_path):
    """Equal extents and volume (both holes are 6 by 6 mm), different shape."""
    other = cells([0, 10, 20, 26, 40, 60], [0, 5, 15, 21, 40], [0, 5, 30],
                  lambda i, j, k: not (i == 2 and j == 2) if k == 0 else j == 0 and i < 4)
    moved = cells([0, 10, 30, 36, 40, 60], [0, 5, 15, 21, 40], [0, 5, 30],
                  lambda i, j, k: not (i == 2 and j == 2) if k == 0 else j == 0 and i < 4)
    findings = ac.review(write(tmp_path, left_arm=other, right_arm=mirrored(moved)), bed_mm=BED)
    assert verdicts(findings) == [("warn", "mirror_unconfirmed", "left_arm.stl|right_arm.stl")]


def test_mirrored_pairs_are_matched_by_side_and_number(tmp_path):
    arm = handed_bracket()
    two_pairs = write(tmp_path, left_arm_1=arm, right_arm_1=mirrored(arm),
                      left_arm_2=arm, right_arm_2=arm)
    assert verdicts(ac.review(two_pairs, bed_mm=BED)) == [
        ("fail", "mirror_same_hand", "left_arm_2.stl|right_arm_2.stl")]
    # Two left arms are no pair, and a third arm with no number has no clear partner.
    assert verdicts(ac.review([two_pairs[0], two_pairs[2]], bed_mm=BED)) == []
    unclear = ac.review(two_pairs[:2] + write(tmp_path, left_arm=arm), bed_mm=BED)
    assert verdicts(unclear) == [("warn", "mirror_unchecked", "left_arm.stl")]


@pytest.mark.parametrize("turned", [False, True])
def test_a_rack_flange_wider_than_the_printer_fails(tmp_path, turned):
    flange = box(3, 482.6, 40) if turned else box(482.6, 3, 40)
    findings = ac.review(write(tmp_path, flange=flange, tray=box(50, 50, 5)), bed_mm=BED,
                         rack_units=1, declarations={"flange.stl": {"role": "rack_ear"}})
    assert verdicts(findings) == [("fail", "exceeds_bed", "flange.stl")]


# ---------------------------------------------------------------- H4: tempting but wrong

SIDES = ([0, 20, 180, 200], [0, 20], [0, 10])


def test_side_members_joined_by_a_body_that_is_not_printed_fail(tmp_path):
    """The bridge between two side members is reference geometry. As one file
    without it the members are two loose bodies; as one member and the bridge
    there is one printed part."""
    members = cells(*SIDES, lambda i, j, k: i != 1)
    bridge = box(160, 20, 10, (20, 0, 0))
    fused = ac.review(write(tmp_path, sides=members, tray=box(50, 50, 5), bridge=bridge),
                      bed_mm=BED, declarations={"bridge.stl": {"role": "reference"}})
    assert verdicts(fused) == [("fail", "disconnected_bodies", "sides.stl"),
                               ("warn", "mesh_topology", "sides.stl")]
    assert only(fused, "disconnected_bodies").evidence == {"separate_bodies": 2}
    alone = ac.review(write(tmp_path, side=box(20, 20, 10), bridge=bridge), bed_mm=BED,
                      declarations={"bridge.stl": {"role": "reference"}})
    assert verdicts(alone) == [("fail", "too_few_parts", None)]


def test_a_bridge_with_no_thickness_fails_and_a_hair_thin_one_is_not_called_strong(tmp_path):
    members = cells(*SIDES, lambda i, j, k: i != 1)
    sheet = box(160, 20, 0, (20, 0, 10))
    findings = ac.review(write(tmp_path, sides=members + sheet, tray=box(50, 50, 5)), bed_mm=BED)
    assert ("fail", "mesh_topology", "sides.stl") in verdicts(findings)
    # 0.02 mm of plastic is one closed body. Nothing here measures walls.
    hair = cells([0, 20, 180, 200], [0, 20], [0, 0.02, 10], lambda i, j, k: i != 1 or k == 0)
    findings = ac.review(write(tmp_path, sides=hair, tray=box(50, 50, 5)), bed_mm=BED)
    assert verdicts(findings) == []
    assert_not_checked(findings, "strength")


def test_a_weak_snap_on_a_long_cantilever_is_not_judged(tmp_path):
    snap = cells([0, 1, 5, 80], [0, 5], [0, 1, 3, 20],
                 lambda i, j, k: i == 0 or k == 0 and i < 3 or i == 1 and k == 2)
    paths = write(tmp_path, snap=snap, base=box(50, 50, 5))
    # Undeclared snaps stay unchecked.
    findings = ac.review(paths, bed_mm=BED)
    assert verdicts(findings) == []
    assert_not_checked(findings, "strength", "joints")
    # Declared snap over the PLA strain limit (1.5 * 1 * 6 / 20^2 = 2.25% > 1.5%) warns.
    high = ac.review(paths, bed_mm=BED, declarations={
        "snap.stl": {"snaps": [{"length_mm": 20, "thickness_mm": 1,
                                "deflection_mm": 6, "material": "PLA"}]}})
    assert verdicts(high) == [("warn", "snap_strain_high", "snap.stl")]
    warn = only(high, "snap_strain_high")
    assert "2.25%" in warn.message and "1.5%" in warn.message
    assert "Covestro/BASF" in warn.message and "Layer direction" in warn.message
    # Under the limit (0.75% <= 1.5%) emits info only and never calls it strong enough.
    low = ac.review(paths, bed_mm=BED, declarations={
        "snap.stl": {"snaps": [{"length_mm": 20, "thickness_mm": 1,
                                "deflection_mm": 2, "material": "PLA"}]}})
    assert verdicts(low) == []
    info = only(low, "snap_strain_estimated")
    assert "strong enough" not in info.message.casefold()
    assert "does not prove" in info.message.casefold()


@pytest.mark.parametrize("opening", ["nut recess", "air intake"])
def test_an_opening_covered_by_a_neighbor_is_not_judged(tmp_path, opening):
    """A plate flush over a recess, or over a through hole, warns as possibly covered
    with the part, place, neighbor and suggested keep-clear line, never failing."""
    through = opening == "air intake"
    body = cells([0, 15, 25, 40], [0, 15, 25, 40], [0, 5, 10],
                 lambda i, j, k: not (i == j == 1 and (through or k == 1)))
    findings = ac.review(write(tmp_path, body=body, cover=box(40, 40, 3)), bed_mm=BED,
                         declarations={"body.stl": placed(), "cover.stl": placed((0, 0, 10))})
    assert verdicts(findings) == [("warn", "opening_possibly_covered", "body.stl")]
    warn = only(findings, "opening_possibly_covered")
    z0 = 0 if through else 5
    assert "possibly covered" in warn.message
    assert "cover.stl" in warn.message
    assert f"[15, 15, {z0}] to [25, 25, 10]" in warn.message
    assert "+Z" in warn.message
    assert "// Keep clear" in warn.message and "open=+z" in warn.message
    assert only(findings, "assembly_no_collision")
    assert_not_checked(findings, "openings")


def test_a_2u_ear_exported_lying_down_is_measured_as_installed(tmp_path):
    """88.5 mm is under the 2U pitch and over the 2U panel. Lying down for
    printing the ear is 5 mm high, which says nothing about the rack."""
    paths = write(tmp_path, ear=box(20, 88.5, 5), tray=box(50, 50, 5))
    upright = {"ear.stl": placed(rotate=(90, 0, 0), role="rack_ear"),
               "tray.stl": placed((100, 0, 0))}
    findings = ac.review(paths, bed_mm=BED, rack_units=2, declarations=upright)
    assert verdicts(findings) == [("fail", "rack_panel_clearance", "ear.stl")]
    assert only(findings, "rack_panel_clearance").evidence["measured"] == "as placed"
    # An undeclared role is still presumed an ear from its installed height.
    upright["ear.stl"].pop("role")
    assert verdicts(ac.review(paths, bed_mm=BED, rack_units=2, declarations=upright)) == [
        ("fail", "rack_panel_clearance", "ear.stl")]
    # With no placement the export is all there is, and the finding says so.
    loose = ac.review(paths, bed_mm=BED, rack_units=2,
                      declarations={"ear.stl": {"role": "rack_ear"}})
    assert "5 mm as exported" in only(loose, "rack_clearance_ok").message


def test_loose_bodies_fail_but_a_closed_cavity_is_only_a_warning(tmp_path):
    loose = box(20, 20, 20) + box(20, 20, 20, (20.5, 0, 0)) + box(5, 5, 5, (0, 60, 0))
    hollow = cells([0, 5, 25, 30], [0, 5, 25, 30], [0, 5, 25, 30],
                   lambda i, j, k: not (i == j == k == 1))
    findings = ac.review(write(tmp_path, hollow=hollow, loose=loose), bed_mm=BED)
    assert verdicts(findings) == [("fail", "disconnected_bodies", "loose.stl"),
                                  ("warn", "mesh_topology", "hollow.stl"),
                                  ("warn", "mesh_topology", "loose.stl")]
    assert only(findings, "disconnected_bodies").evidence == {"separate_bodies": 3}


# ---------------------------------------------------------------- H5: manifests

def manifest(paths, **extra):
    """A project_v1 manifest of the files; ``extra`` is {file stem: component keys}."""
    project = projects.from_files("intake-1", "ai_design", [{"name": p.name} for p in paths])
    for component in project["components"]:
        component.update(extra.get(component["name"].removesuffix(".stl"), {}))
    return project


def test_colors_materials_and_purge_are_checked_only_when_declared(tmp_path):
    paths = write(tmp_path, a=box(50, 50, 5), b=box(50, 50, 5))
    plain = ac.review(paths, bed_mm=BED, project=manifest(paths))
    assert_not_checked(plain, "materials", "slicer_clearance")
    assert only(
        [f for f in plain if f.code == "not_checked" and f.evidence["aspect"] == "materials"],
        "not_checked").message == "colors, materials and purge"
    # With no hardware record, declared materials are explicitly not checked (never a pass),
    # purge amount stays unknown until slicing, and slicer_clearance stays unchecked.
    mixed = ac.review(paths, bed_mm=BED, project=manifest(
        paths, a={"material": "PLA", "color": "#FF0000"},
        b={"material": "PETG", "color": "#0000FF", "purge_mm3": 9000}))
    assert verdicts(mixed) == []
    # The materials line now says what was and was not checked, so it is read below
    # instead of being held to the fixed wording.
    assert_not_checked(mixed, "slicer_clearance")
    note = next(f.message for f in mixed
                if f.code == "not_checked" and f.evidence["aspect"] == "materials")
    assert "not checked: hardware record missing or unreadable" in note
    assert "purge amount (not known until slicing)" in note
    # With a hardware record holding only PLA, the undeclared PETG spool warns.
    loaded = ac.review(paths, bed_mm=BED, project=manifest(
        paths, a={"material": "PLA", "color": "#FF0000"},
        b={"material": "PETG", "color": "#0000FF", "purge_mm3": 9000}),
        hardware_state={"filament_slots": {"1": {"material": "PLA"}}, "spool": {}})
    assert verdicts(loaded) == [("warn", "material_not_loaded", "b.stl")]
    assert "PETG" in only(loaded, "material_not_loaded").message


def test_reference_coupon_and_optional_parts_do_not_count_but_printed_ones_must_fit(tmp_path):
    paths = write(tmp_path, base=box(50, 50, 5), body=box(300, 300, 40), coupon=box(230, 20, 5),
                  lid=box(230, 50, 5))
    project = manifest(paths, body={"role": "reference"}, coupon={"role": "coupon"},
                       lid={"required": False})
    findings = ac.review(paths, bed_mm=BED, project=project)
    assert verdicts(findings) == [("fail", "too_few_parts", None),
                                  ("fail", "exceeds_bed", "coupon.stl"),
                                  ("fail", "exceeds_bed", "lid.stl")]
    shape = only(findings, "too_few_parts").evidence
    assert (shape["structural"], shape["coupons"], shape["reference"], shape["optional"]) == (
        ["base.stl"], ["coupon.stl"], ["body.stl"], ["lid.stl"])


def test_one_file_listed_twice_is_one_part_and_keeps_both_placements(tmp_path):
    leg, = write(tmp_path, leg=box(10, 10, 50))
    project = projects.from_files("intake-1", "ai_design", [
        dict(placed(), name="leg.stl"), dict(placed((60, 0, 0)), name="leg.stl")])
    findings = ac.review([leg, leg], bed_mm=BED, project=project)
    assert verdicts(findings) == [("fail", "too_few_parts", None)]
    assert only(findings, "assembly_no_collision").evidence["b_bounds_mm"][0][0] == 60
    # Two files with the same shape are two printed parts.
    twins = write(tmp_path, leg_1=box(10, 10, 50), leg_2=box(10, 10, 50))
    assert verdicts(ac.review(twins, bed_mm=BED)) == []


def test_a_manifest_that_cannot_be_trusted_is_refused(tmp_path):
    paths = write(tmp_path, a=box(50, 50, 5), b=box(50, 50, 5))
    repeated = manifest(paths, b={"component_id": "source1"})
    with pytest.raises(ValueError, match="component id twice: source1"):
        ac.review(paths, bed_mm=BED, project=repeated)
    for schema in ("project_v2", None):
        with pytest.raises(ValueError, match="must be a project_v1"):
            ac.review(paths, bed_mm=BED, project=dict(manifest(paths), schema=schema))
    with pytest.raises(ValueError, match="names c.stl, which is not one of the reviewed files"):
        ac.review(paths, bed_mm=BED, declarations={"c.stl": {"role": "coupon"}})
    with pytest.raises(ValueError, match="required must be true or false for b.stl; got 'no'"):
        ac.review(paths, bed_mm=BED, project=manifest(paths, b={"required": "no"}))
    (tmp_path / "other").mkdir()
    twin, = write(tmp_path / "other", a=box(50, 50, 5))
    with pytest.raises(ValueError, match="names a.stl, which is the name of several files"):
        ac.review([*paths, twin], bed_mm=BED, declarations={"a.stl": placed()})
    by_path = ac.review([*paths, twin], bed_mm=BED, declarations={str(twin): placed()})
    assert verdicts(by_path) == [("warn", "assembly_placement_partial", None)]


def test_a_manifest_from_before_declarations_is_reviewed_as_undeclared(tmp_path):
    paths = write(tmp_path, a=box(50, 50, 5), test_coupon=box(20, 20, 5), b=box(50, 50, 5))
    project = manifest(paths)
    assert not any({"role", "assembly_transform"} & set(c) for c in project["components"])
    findings = ac.review(paths, bed_mm=BED, project=project)
    assert verdicts(findings) == []
    assert set(only(findings, "parts").evidence["role_source"].values()) == {"inferred"}
    assert "Not checked: assembly transforms and collisions" in ac.summary_text(findings)


@pytest.mark.parametrize("places, unplaced", [
    ({"a": (0, 0, 0), "b": (100, 0, 0)}, ["c.stl"]), ({"a": (0, 0, 0)}, ["b.stl", "c.stl"]), ({}, None)])
def test_a_manifest_with_missing_transforms_never_calls_the_rest_clear(tmp_path, places, unplaced):
    """Three equal boxes that would all overlap at their exported origins."""
    paths = write(tmp_path, a=box(50, 50, 5), b=box(50, 50, 5), c=box(50, 50, 5))
    findings = ac.review(paths, bed_mm=BED, project=manifest(
        paths, **{name: placed(at) for name, at in places.items()}))
    assert [f.part for f in findings if f.code == "assembly_placement"] == [
        f"{name}.stl" for name in places]
    pairs = [f.part for f in findings if f.code.startswith("assembly_") and "|" in (f.part or "")]
    assert pairs == (["a.stl|b.stl"] if len(places) == 2 else [])
    if unplaced is None:
        assert verdicts(findings) == []
        assert "no part declares an assembly placement" in ac.summary_text(findings)
    else:
        assert verdicts(findings) == [("warn", "assembly_placement_partial", None)]
        assert only(findings, "assembly_placement_partial").evidence["unplaced"] == unplaced


def test_a_listed_part_with_no_exported_file_is_named(tmp_path):
    paths = write(tmp_path, a=box(50, 50, 5), b=box(50, 50, 5), c=box(50, 50, 5))
    findings = ac.review(paths[:2], bed_mm=BED, project=manifest(paths))
    assert verdicts(findings) == [("warn", "component_not_reviewed", "c.stl")]


def test_the_review_does_not_depend_on_the_order_of_the_files(tmp_path):
    arm = handed_bracket()
    paths = write(tmp_path, left_arm=arm, right_arm=arm, tray=box(214, 214, 5),
                  loose=box(5, 5, 5) + box(5, 5, 5, (9, 0, 0)))
    declarations = {"left_arm.stl": placed(), "right_arm.stl": placed((30, 0, 0)),
                    "tray.stl": placed((0, 0, -4))}
    results = [[f.as_dict() for f in ac.review(order, bed_mm=BED, declarations=declarations)]
               for order in itertools.permutations(paths)]
    assert {"assembly_collision", "mirror_same_hand"} <= {f["code"] for f in results[0]}
    assert all(result == results[0] for result in results)


# ---------------------------------------------------------------- H7: adversarial meshes

def test_reversed_normals_are_a_warning(tmp_path):
    one_face = box(50, 50, 5)
    one_face[0] = one_face[0][::-1]
    findings = ac.review(write(tmp_path, a=flipped(box(50, 50, 5)), b=one_face), bed_mm=BED)
    assert verdicts(findings) == [("warn", "mesh_inside_out", "a.stl"),
                                  ("warn", "mesh_topology", "b.stl")]
    assert "inconsistent winding" in only(findings, "mesh_topology").message


def test_bodies_sharing_a_whole_face_or_a_sheet_of_no_thickness_fail(tmp_path):
    shared = box(20, 20, 20) + box(20, 20, 20, (20, 0, 0))
    triangle = [(0.0, 0.0, 0.0), (20.0, 0.0, 0.0), (0.0, 20.0, 0.0)]
    findings = ac.review(write(tmp_path, shared=shared, sheet=[triangle, triangle[::-1]]),
                         bed_mm=BED)
    assert ("fail", "mesh_topology", "shared.stl") in verdicts(findings)
    assert "non-manifold edges" in only(findings, "mesh_topology").message
    assert ("fail", "no_volume", "sheet.stl") in verdicts(findings)


def pair_verdict(tmp_path, a, b, **place):
    findings = ac.review(write(tmp_path, a=a, b=b), bed_mm=BED,
                         declarations={"a.stl": placed(), "b.stl": placed(**place)})
    return next((f.level, f.code) for f in findings if f.code.startswith("assembly_")
                and f.code != "assembly_placement")


CLEAR = ("info", "assembly_no_collision")
COLLIDES = ("fail", "assembly_collision")
UNCHECKED = ("warn", "assembly_collision_unchecked")


@pytest.mark.parametrize("thickness, expected", [(1.0, COLLIDES), (0.04, COLLIDES),
                                                 (0.015, UNCHECKED)])
def test_a_post_through_a_thin_sheet_is_never_clear(tmp_path, thickness, expected):
    """The sheet is thinner than the distance the checker used to step in
    from where an edge pierces it. The post misses the sheet's own edges."""
    sheet, post = box(100, 100, thickness), box(10, 10, 40)
    assert pair_verdict(tmp_path, sheet, post, translate=(60, 20, -20)) == expected


@pytest.mark.parametrize("thickness, expected", [(0.04, COLLIDES), (0.015, UNCHECKED)])
def test_two_thin_sheets_in_one_plane_are_never_clear(tmp_path, thickness, expected):
    sheet = box(100, 100, thickness)
    assert pair_verdict(tmp_path, sheet, sheet, translate=(30, 20, 0)) == expected


@pytest.mark.parametrize("gap, expected", [
    (0.02, CLEAR), (0.0, UNCHECKED), (-0.005, UNCHECKED), (-0.05, COLLIDES)])
@pytest.mark.parametrize("angle", [0, 90])
def test_a_narrow_gap_contact_and_overlap_in_a_slot(tmp_path, gap, expected, angle):
    """A tongue in a slot: the bounds always overlap, so the gap is judged on
    the solids. An exact fit cannot be told from a slight overlap. Turning the
    tongue a quarter turn changes nothing."""
    slot = cells([0, 10, 20, 30], [0, 40], [0, 5, 20], lambda i, j, k: k == 0 or i != 1)
    wide = 10 - 2 * gap
    if angle:
        tongue, place = box(30, wide, 20), (20 - gap, 5, 6)
    else:
        tongue, place = box(wide, 30, 20), (10 + gap, 5, 6)
    assert pair_verdict(tmp_path, slot, tongue, translate=place,
                        rotate=(0, 0, angle)) == expected


def comb():
    """A plate with a low ridge and a taller block behind it, along Y."""
    outline = [(0, 0), (40, 0), (40, 10), (30, 10), (30, 2), (25, 2), (20, 5), (15, 2), (0, 2)]
    caps = [(0, 1, 4), (1, 2, 4), (2, 3, 4), (0, 4, 5), (0, 5, 7), (0, 7, 8), (5, 6, 7)]

    def at(n, y):
        return (float(outline[n][0]), y, float(outline[n][1]))
    tris = [[at(n, 0.0) for n in cap] for cap in caps]
    tris += [[at(n, 20.0) for n in cap[::-1]] for cap in caps]
    for p in range(len(outline)):
        q = (p + 1) % len(outline)
        tris += [[at(p, 0.0), at(q, 20.0), at(q, 0.0)], [at(p, 0.0), at(p, 20.0), at(q, 20.0)]]
    return tris


def test_a_point_level_with_the_tip_of_a_ridge_is_not_taken_for_inside(tmp_path):
    """The small block floats 3 mm over the plate, level with the ridge's tip.
    A ray along X touches the tip once, which used to read as a collision."""
    assert pair_verdict(tmp_path, comb(), box(5, 5, 2), translate=(3, 5, 5)) == CLEAR
    assert pair_verdict(tmp_path, comb(), box(5, 5, 4), translate=(3, 5, 1)) == COLLIDES


def test_a_mesh_with_no_inside_is_not_judged_for_collisions(tmp_path):
    assert pair_verdict(tmp_path, box(20, 20, 20)[:-1], box(20, 20, 20),
                        translate=(5, 5, 5)) == UNCHECKED


@pytest.mark.parametrize("far", [2e5, 1e9, 1e30])
def test_coordinates_too_large_to_resolve_fail(tmp_path, far):
    findings = ac.review(write(tmp_path, far=box(far / 2, far / 2, far / 2, (far, 0, 0)),
                               arm=box(50, 50, 5)), bed_mm=(math.inf,) * 3)
    assert verdicts(findings) == [("fail", "coordinates_too_large", "far.stl")]


def test_a_placement_too_far_out_to_resolve_is_unchecked(tmp_path):
    paths = write(tmp_path, a=box(50, 50, 5), b=box(50, 50, 5))
    findings = ac.review(paths, bed_mm=BED, declarations={
        "a.stl": placed((1e15, 0, 0)), "b.stl": placed((1e15, 0, 0))})
    assert verdicts(findings) == [("warn", "assembly_collision_unchecked", "a.stl|b.stl")]


def binary_stl(count, *corners):
    return bytes(80) + struct.pack("<I", count) + b"".join(
        struct.pack("<12fH", 0, 0, 0, *corner, 0) for corner in corners)


@pytest.mark.parametrize("content, code", [
    (b"", "unreadable_stl"),
    (b"solid part\nendsolid part\n", "unreadable_stl"),
    (b"solid x\nfacet\nouter loop\nvertex 0 0 0\nvertex 1 0 0\n", "unreadable_stl"),
    (b"\x00\xff" * 500, "unreadable_stl"),
    (binary_stl(1000, [0] * 9), "unreadable_stl"),                   # says 1000, holds 1
    (binary_stl(1, [math.nan] + [0] * 8), "unreadable_stl"),
    (binary_stl(1, [math.inf] + [0] * 8), "unreadable_stl"),
    (binary_stl(1, [0, 0, 0, 9, 0, 0, 0, 9, 0]), "mesh_topology"),   # one lone face
])
def test_a_corrupt_file_fails_and_the_rest_is_measured(tmp_path, content, code):
    bad = tmp_path / "bad.stl"
    bad.write_bytes(content)
    findings = ac.review([bad, *write(tmp_path, a=box(50, 50, 5), b=box(50, 50, 5))], bed_mm=BED)
    assert ("fail", code, "bad.stl") in verdicts(findings)
    assert {f.part for f in findings if f.code == "bed_fit"} >= {"a.stl", "b.stl"}


def test_a_file_with_no_triangles_fails(tmp_path):
    empty = tmp_path / "empty.stl"
    empty.write_bytes(binary_stl(0))
    findings = ac.review([empty, *write(tmp_path, a=box(5, 5, 5), b=box(5, 5, 5))], bed_mm=BED)
    assert {f.code for f in findings if f.part == "empty.stl" and f.level == "fail"} \
        & {"empty_mesh", "unreadable_stl"}


def test_pairwise_work_is_limited_and_past_the_limit_nothing_is_clear(tmp_path, monkeypatch):
    """The limit counts triangles looked at, so it is the same on every
    machine, and it covers the whole review, not one pair."""
    ball = sphere(20, 12, 24)
    paths = write(tmp_path, a=ball, b=ball, c=ball)
    apart = {"a.stl": placed(), "b.stl": placed((30, 30, 0)), "c.stl": placed((-30, 30, 0))}
    assert verdicts(ac.review(paths, bed_mm=BED, declarations=apart)) == []
    spent = []
    real = ac._Work.spend
    monkeypatch.setattr(ac._Work, "spend",
                        lambda self, amount: (spent.append(amount), real(self, amount))[1])
    monkeypatch.setattr(ac, "MAX_PAIR_WORK", 20_000)
    findings = ac.review(paths, bed_mm=BED, declarations=apart)
    assert verdicts(findings) == [("warn", "assembly_collision_unchecked", "a.stl|b.stl"),
                                  ("warn", "assembly_collision_unchecked", "a.stl|c.stl")]
    assert "passed the limit" in only(
        [f for f in findings if f.part == "a.stl|b.stl"], "assembly_collision_unchecked").message
    assert sum(spent[:-1]) < 20_000 + max(spent)


def test_dense_and_sprawling_triangles_stop_at_the_limit(tmp_path):
    """Every triangle spans the whole part, the worst case for the grid: the
    shipped limit ends it instead of filling memory."""
    slivers = []
    for n in range(4000):
        a, b = 2 * math.pi * n / 4000, 2 * math.pi * (n + 1) / 4000
        rim = [(50 * math.cos(t), 50 * math.sin(t), 0.0) for t in (a, b)]
        slivers += [[(0.0, 0.0, 100.0), rim[0], rim[1]], [(0.0, 0.0, 0.0), rim[1], rim[0]]]
    work = ac._Work(ac.MAX_PAIR_WORK)
    cone, = write(tmp_path, cone=slivers)
    parts = [ac.describe_part(cone, declaration=placed((x, 0, 0))) for x in (0, 60)]
    finding, = ac.check_assembly_collision(*parts, work)
    assert (finding.level, finding.code) == UNCHECKED and "passed the limit" in finding.message
    # The work done is the limit plus at most one last step.
    assert -ac.MAX_PAIR_WORK // 10 < work.left < 0


def test_a_part_too_large_to_compare_or_read_is_not_passed(tmp_path, monkeypatch):
    arm = handed_bracket()
    paths = write(tmp_path, left_arm=arm, right_arm=mirrored(arm))
    monkeypatch.setattr(ac, "MAX_PAIR_TRIANGLES", len(arm) - 1)
    findings = ac.review(paths, bed_mm=BED, declarations={
        "left_arm.stl": placed(), "right_arm.stl": placed((60, 0, 0))})
    assert verdicts(findings) == [
        ("warn", "assembly_collision_unchecked", "left_arm.stl|right_arm.stl"),
        ("warn", "mirror_unchecked", "left_arm.stl|right_arm.stl")]
    monkeypatch.setattr(ac, "MAX_PART_BYTES", paths[0].stat().st_size - 1)
    with monkeypatch.context() as patch:
        patch.setattr(ac, "describe_part", lambda *a, **k: pytest.fail("the file was read"))
        findings = ac.review(paths, bed_mm=BED)
    assert verdicts(findings) == [("fail", "part_too_large", "left_arm.stl"),
                                  ("fail", "part_too_large", "right_arm.stl")]


# ---------------------------------------------------------------- H8: what stays unproven

def test_strength_heat_and_slicer_clearance_stay_unproven_whatever_a_manifest_claims(tmp_path):
    paths = write(tmp_path, a=box(50, 50, 5), b=box(50, 50, 5))
    claims = {"strength": "tested to 20 kg", "heat_creep": "ok", "slicer_clearance": True}
    findings = ac.review(paths, bed_mm=BED, project=manifest(paths, a=claims, b=claims))
    assert verdicts(findings) == []
    assert_not_checked(findings, *ac.NOT_CHECKED)
    # No finding of any level mentions them except to say they were not checked.
    for finding in findings:
        if finding.code != "not_checked":
            assert not any(word in finding.message.casefold()
                           for word in ("strong", "strength", "creep", "heat", "purge"))
