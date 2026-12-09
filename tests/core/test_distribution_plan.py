"""Distribution planner for a multipart project across printers (#2037, slice 1).

Unit level on purpose: the planner has no entry point yet, so these tests
pin the pure planning rules only. They are not evidence for an issue
acceptance criterion, which needs the intake and start path of later
slices. All offline; the fit verdicts are injected, never computed.
"""
import itertools
import random

import pytest

from print_handy.core import distribution_plan as dp

SPLIT = "full_size_split"


def printer(pid, *, model="snapmaker.u1", bed=(270, 270), loaded=(("PLA", "#FFFFFF"),), **flags):
    row = {"id": pid, "model": model, "profile": f"{model} 0.4", "bed_mm": list(bed),
           "ready": True, "problems": [], "busy": False, "can_receive": True, "split_capable": True,
           "loaded": [{"tool": n, "material": m, "color": c} for n, (m, c) in enumerate(loaded)]}
    row.update(flags)
    return row


def plate(n, *, parts=None, seconds=3600, need=(200, 200), material="PLA", color="#FFFFFF", scale=100.0):
    return {"id": f"plate{n}", "part_keys": list(parts or [f"part{n}a", f"part{n}b"]), "scale": scale,
            "material": material, "color": color, "estimated_seconds": seconds, "required_bed_mm": list(need)}


def plan(plates, printers, fit=dp.footprint_fit, kind=SPLIT):
    return dp.plan_distribution(plates, printers, fit=fit, source_kind=kind)


def where(result):
    return {a["plate_id"]: a["printer_id"] for a in result["assignments"]}


def test_one_plate_project_is_never_distributed():
    result = plan([plate(1)], [printer("a"), printer("b"), printer("c")])
    assert result["offered"] is False
    assert result["assignments"] == []
    assert "fits on one plate" in result["reason"]
    assert result["sequential"]["feasible"] is True


def test_two_compatible_printers_share_two_plates_and_record_the_match():
    plates = [plate(1), plate(2)]
    result = plan(plates, [printer("a"), printer("b")])
    assert result["offered"] is True and result["reason"] == ""
    assert sorted(where(result).values()) == ["a", "b"]
    for row in result["assignments"]:
        assert row["printer_model"] == "snapmaker.u1"
        assert row["profile"] == "snapmaker.u1 0.4"
        assert (row["material"], row["color"], row["tool"]) == ("PLA", "#FFFFFF", 0)
        assert row["approval"] == "pending"
    assert dp.validate_distribution_plan(result, plates, [printer("a"), printer("b")], dp.footprint_fit) == []


def test_three_compatible_printers_each_take_one_plate():
    result = plan([plate(1), plate(2), plate(3)], [printer("a"), printer("b"), printer("c")])
    assert result["offered"] is True
    assert sorted(where(result).values()) == ["a", "b", "c"]
    assert [p["plates"] for p in result["printers"]] == [["plate1"], ["plate2"], ["plate3"]]


def test_mixed_beds_send_a_large_plate_only_to_the_large_bed():
    plates = [plate(1, need=(260, 250), seconds=100), plate(2, seconds=5000), plate(3, seconds=4000)]
    printers = [printer("big", bed=(270, 270)), printer("small", bed=(220, 220))]
    result = plan(plates, printers)
    assert result["offered"] is True
    assert where(result)["plate1"] == "big"
    cell = next(c for c in result["compatibility"] if (c["plate_id"], c["printer_id"]) == ("plate1", "small"))
    assert cell["ok"] is False
    assert "plate1 needs a bed of at least 260 x 250 mm; small has 220 x 220 mm" == cell["reason"]
    assert result["plate_forming"] == {"rule": dp.PLATE_FORMING_RULE, "bed_mm": [220.0, 220.0]}


def test_mixed_beds_through_an_injected_fit_table():
    plates = [plate(1), plate(2)]
    table = {("plate1", "big"): True, ("plate1", "small"): "plate1 overhangs the 220 mm bed",
             ("plate2", "big"): True, ("plate2", "small"): True}
    result = plan(plates, [printer("big"), printer("small")], fit=table)
    assert where(result) == {"plate1": "big", "plate2": "small"}


def test_two_printers_of_the_same_model_stay_distinct_by_id():
    result = plan([plate(1), plate(2)], [printer("u1-left"), printer("u1-right")])
    assert where(result) == {"plate1": "u1-left", "plate2": "u1-right"}
    assert {a["printer_model"] for a in result["assignments"]} == {"snapmaker.u1"}


def test_busy_unready_undeliverable_and_mismatched_printers_get_nothing_and_say_why():
    printers = [printer("a"), printer("b"),
                printer("busy", busy=True, busy_reason="is printing plate 4 of another job"),
                printer("unready", ready=False, problems=["the bed is not homed"]),
                printer("offline", can_receive=False),
                printer("generic", split_capable=False),
                printer("petg", loaded=(("PETG", "#000000"),)),
                {"id": "blank", "model": "x", "profile": "y", "loaded": []}]
    result = plan([plate(1), plate(2)], printers)
    assert result["offered"] is True
    assert set(where(result).values()) == {"a", "b"}
    rows = {p["printer_id"]: p for p in result["printers"]}
    assert rows["busy"]["reasons"] == ["is printing plate 4 of another job"]
    assert rows["unready"]["reasons"] == ["is not ready: the bed is not homed"]
    assert rows["offline"]["reasons"] == ["cannot receive a print (offline, or delivery is not set up)"]
    assert rows["generic"]["reasons"] == ["cannot print full-size split plates"]
    assert rows["blank"]["available"] is False and len(rows["blank"]["reasons"]) == 4
    assert rows["petg"]["available"] is True and rows["petg"]["plates"] == []
    mismatch = next(c for c in result["compatibility"] if (c["plate_id"], c["printer_id"]) == ("plate1", "petg"))
    assert mismatch["reason"] == "has no PLA (#FFFFFF) loaded; it has PETG (#000000) on tool 0"


def test_material_matches_the_lowest_tool_holding_type_and_color():
    multi = printer("u1", loaded=(("PLA", "#000000"), ("pla", "ffffff"), ("PLA", "#FFFFFF")))
    result = plan([plate(1), plate(2)], [multi, printer("b")])
    assert {a["printer_id"]: a["tool"] for a in result["assignments"]}["u1"] == 1


def test_more_plates_than_printers_balances_by_estimated_time():
    plates = [plate(n, seconds=s) for n, s in enumerate([500, 400, 300, 200, 100], 1)]
    result = plan(plates, [printer("a"), printer("b")])
    assert result["offered"] is True
    assert where(result) == {"plate1": "a", "plate2": "b", "plate3": "b", "plate4": "a", "plate5": "a"}


def test_no_compatible_split_says_why_per_plate_and_printer_and_never_rescales():
    plates = [plate(1), plate(2, need=(400, 300))]
    result = plan(plates, [printer("a", name="Left U1"), printer("b", bed=(256, 256))])
    assert result["offered"] is False
    assert result["assignments"] == []
    assert result["reason"] == ("No compatible split across printers: "
                                "plate2 fits no available printer with the right material.")
    assert result["unassigned"] == [{"plate_id": "plate2", "reasons": [
        "Left U1: plate2 needs a bed of at least 400 x 300 mm; Left U1 has 270 x 270 mm",
        "b: plate2 needs a bed of at least 400 x 300 mm; b has 256 x 256 mm"]}]
    assert plates[1]["part_keys"] == ["part2a", "part2b"] and plates[1]["scale"] == 100.0
    assert result["sequential"] == {"feasible": False, "printer_ids": [],
                                    "reason": "No single available printer can take every plate."}


def test_fewer_than_two_available_printers_offers_only_the_sequential_option():
    result = plan([plate(1), plate(2)], [printer("a"), printer("b", busy=True)])
    assert result["offered"] is False and result["assignments"] == []
    assert result["reason"] == "Distribution needs at least two available printers; 1 is available."
    assert result["sequential"] == {"feasible": True, "printer_ids": ["a"], "reason": ""}


def test_plates_that_only_one_printer_can_take_stay_on_that_printer():
    plates = [plate(1, need=(260, 260)), plate(2, need=(260, 260))]
    result = plan(plates, [printer("big", name="Big"), printer("small", bed=(220, 220))])
    assert result["offered"] is False and result["assignments"] == []
    assert result["reason"] == "Only Big can take these plates, so they stay on one printer in sequence."
    assert result["sequential"]["printer_ids"] == ["big"]


def test_a_flexible_plate_moves_aside_for_a_plate_only_one_printer_can_take():
    # Longest first puts plate1 on a (ties go to the lower id); plate2 then fits only a.
    plates = [plate(1, seconds=5000), plate(2, seconds=100)]
    table = {("plate1", "a"): True, ("plate1", "b"): True,
             ("plate2", "a"): True, ("plate2", "b"): "plate2 overhangs b"}
    printers = [printer("a"), printer("b")]
    result = plan(plates, printers, fit=table)
    assert result["offered"] is True and result["reason"] == ""
    assert where(result) == {"plate1": "b", "plate2": "a"}
    assert dp.validate_distribution_plan(result, plates, printers, table) == []


def test_the_wider_search_does_not_depend_on_input_order():
    # Greedy puts plate1 on a and every other plate fits only a; b and c
    # balance the same for plate1, so the lower id wins whatever the order.
    plates = [plate(1, seconds=9000), plate(2, seconds=100), plate(3, seconds=50)]
    printers = [printer("a"), printer("c"), printer("b")]
    table = {(p["id"], q["id"]): p["id"] == "plate1" or q["id"] == "a" or "too large"
             for p in plates for q in printers}
    expected = plan(plates, printers, fit=table)
    assert where(expected) == {"plate1": "b", "plate2": "a", "plate3": "a"}
    rng = random.Random(7)
    for _ in range(10):
        shuffled_plates, shuffled_printers = plates[:], printers[:]
        rng.shuffle(shuffled_plates)
        rng.shuffle(shuffled_printers)
        assert plan(shuffled_plates, shuffled_printers, fit=table) == expected


@pytest.mark.parametrize("limit", [dp.SPREAD_SEARCH_LIMIT, 0])
def test_offered_exactly_when_some_complete_assignment_uses_two_printers(monkeypatch, limit):
    # A limit of 0 forces the one-move fallback the bound falls back to.
    monkeypatch.setattr(dp, "SPREAD_SEARCH_LIMIT", limit)
    rng = random.Random(2065)
    for _ in range(600):
        plates = [plate(n, seconds=rng.choice([0, 60, 600, 3600])) for n in range(1, rng.randint(1, 5) + 1)]
        printers = [printer(f"pr{n}", busy=rng.random() < 0.15) for n in rng.sample(range(6), rng.randint(0, 4))]
        weight = rng.choice([0.2, 0.5, 0.8])
        table = {(p["id"], q["id"]): rng.random() < weight or "too large" for p in plates for q in printers}
        result = plan(plates, printers, fit=table)
        options = [[q["id"] for q in printers if not q["busy"] and table[p["id"], q["id"]] is True]
                   for p in plates]
        possible = any(len(set(choice)) >= 2 for choice in itertools.product(*options))
        assert result["offered"] is possible, (table, [q["id"] for q in printers if q["busy"]])
        assert dp.validate_distribution_plan(result, plates, printers, table) == []
        if possible:
            assert sorted(where(result)) == sorted(p["id"] for p in plates)
            assert len(set(where(result).values())) >= 2


def test_missing_fit_proof_fails_closed():
    result = plan([plate(1), plate(2)], [printer("a"), printer("b")], fit={("plate1", "a"): True})
    assert result["offered"] is False
    cell = next(c for c in result["compatibility"] if (c["plate_id"], c["printer_id"]) == ("plate2", "b"))
    assert cell["reason"] == "no fit proof for plate2 on b"


def test_footprint_fit_fails_closed_without_sizes():
    assert dp.footprint_fit({"id": "plate1"}, printer("a")) == (
        "plate1 has no recorded footprint, so its fit cannot be checked")
    assert dp.footprint_fit(plate(1), {"id": "a", "name": "Left"}) == "Left reports no bed size"


@pytest.mark.parametrize("bed", [None, [], [220], [0, 220], ["wide", 220], [float("inf"), 220],
                                 [220, float("nan")], [-220, -220]])
def test_forming_bed_is_unknown_when_an_available_printer_has_no_usable_bed(bed):
    known, unknown = printer("a", bed=(220, 220)), printer("b")
    unknown["bed_mm"] = bed
    assert dp.plate_forming_bed([known, unknown]) is None
    assert plan([plate(1), plate(2)], [known, unknown])["plate_forming"]["bed_mm"] is None
    # A printer that cannot take a plate does not hide the others' common bed.
    unknown["busy"] = True
    assert dp.plate_forming_bed([known, unknown]) == [220.0, 220.0]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, "wide", None])
def test_footprint_fit_fails_closed_on_sizes_that_are_not_finite_positive_numbers(bad):
    assert dp.footprint_fit(plate(1, need=(bad, 200)), printer("a")) == (
        "plate1 has no recorded footprint, so its fit cannot be checked")
    assert dp.footprint_fit(plate(1), printer("a", name="Left", bed=(bad, 270))) == "Left reports no bed size"


def test_plates_without_a_usable_scale_are_not_distributed():
    nan = float("nan")
    for scale in (nan, float("inf"), 10**1000, None, 0, 0.0, -100.0, "100", True):
        result = plan([plate(1, scale=scale), plate(2, scale=scale)], [printer("a"), printer("b")])
        assert result["offered"] is False and result["assignments"] == []
        assert result["reason"] == "The plates do not record a usable scale, so they are not one full-size split."


def test_an_estimate_that_is_not_a_finite_number_counts_as_no_estimate():
    printers = [printer("a"), printer("b")]
    for bad in (float("nan"), float("inf"), 10**1000):
        plates = [plate(1, seconds=bad), plate(2, seconds=600), plate(3, seconds=500)]
        unknown = [plate(1, seconds=None), plate(2, seconds=600), plate(3, seconds=500)]
        assert where(plan(plates, printers)) == where(plan(unknown, printers))


def test_a_bed_too_large_for_a_float_is_not_usable():
    # DuckCat on #2084: 10**1000 must be refused, not raise OverflowError.
    assert dp._usable_bed([10**1000, 200]) is False
    assert dp._usable_bed([200, 200]) is True


def test_plates_at_different_scales_are_not_distributed():
    result = plan([plate(1), plate(2, scale=90.0)], [printer("a"), printer("b")])
    assert result["offered"] is False and result["assignments"] == []
    assert result["reason"] == "The plates are at different scales, so they are not one full-size split."


def test_sources_outside_the_v1_scope_are_not_offered():
    result = plan([plate(1), plate(2)], [printer("a"), printer("b")], kind="multi_plate_3mf")
    assert result["offered"] is False and result["assignments"] == []
    assert result["reason"] == ("Distribution is only offered for full-size splits for now; "
                                "this project is a multi_plate_3mf.")


def test_malformed_input_is_refused():
    with pytest.raises(ValueError):
        plan([plate(1), plate(1)], [printer("a"), printer("b")])
    with pytest.raises(ValueError):
        plan([plate(1, parts=["x"]), plate(2, parts=["x"])], [printer("a"), printer("b")])
    with pytest.raises(ValueError):
        plan([plate(1), plate(2)], [printer("a"), printer("a")])


def test_plan_is_the_same_for_shuffled_input_order():
    plates = [plate(n, seconds=s) for n, s in enumerate([300, 300, 100, 700, 300, 50], 1)]
    printers = [printer("a"), printer("b", bed=(220, 220)), printer("c"), printer("d", busy=True)]
    plates[3]["required_bed_mm"] = [250, 250]
    table = {(p["id"], q["id"]): dp.footprint_fit(p, q) for p in plates for q in printers}
    expected = plan(plates, printers, fit=table)
    rng = random.Random(2037)
    for _ in range(20):
        shuffled_plates, shuffled_printers = plates[:], printers[:]
        rng.shuffle(shuffled_plates)
        rng.shuffle(shuffled_printers)
        items = list(table.items())
        rng.shuffle(items)
        assert plan(shuffled_plates, shuffled_printers, fit=dict(items)) == expected


def test_reassign_after_a_printer_drops_out_moves_only_that_plate():
    plates = [plate(1), plate(2), plate(3)]
    first = plan(plates, [printer("a"), printer("b"), printer("c")])
    assert where(first) == {"plate1": "a", "plate2": "b", "plate3": "c"}
    first["assignments"][0]["approval"] = "approved"
    second = dp.reassign_plate(first, "plate2", plates=plates, printers=[printer("a"), printer("c")],
                               fit=dp.footprint_fit)
    assert second["offered"] is True and second["revision"] == 2
    assert second["replaces_digest"] == first["assignment_digest"]
    assert second["assignment_digest"] != first["assignment_digest"]
    before = {a["plate_id"]: a for a in first["assignments"]}
    after = {a["plate_id"]: a for a in second["assignments"]}
    assert after["plate1"] == before["plate1"] and after["plate3"] == before["plate3"]
    assert after["plate2"]["printer_id"] in {"a", "c"}
    assert after["plate2"]["approval"] == "fresh_required"
    assert after["plate2"]["reassigned_from"] == "b"
    assert after["plate2"]["part_keys"] == before["plate2"]["part_keys"]


def test_reassign_never_sends_the_plate_back_and_keeps_the_rest_when_it_cannot_move():
    plates = [plate(1), plate(2)]
    first = plan(plates, [printer("a"), printer("b")])
    second = dp.reassign_plate(first, "plate2", plates=plates,
                               printers=[printer("a", busy=True), printer("b")], fit=dp.footprint_fit)
    assert second["offered"] is False
    assert second["reason"] == ("plate2 cannot move: no other available printer can take it. "
                                "The rest of the plan is unchanged.")
    assert second["assignments"] == [first["assignments"][0]]
    assert second["unassigned"][0]["reasons"] == ["a: is busy", "b: it is the printer this plate is leaving"]
    assert second["needs_attention"] == [{"plate_id": "plate1", "printer_id": "a", "reason": "is busy"}]


def test_validator_rejects_missing_duplicated_and_rescaled_parts():
    plates = [plate(1), plate(2), plate(3)]
    printers = [printer("a"), printer("b"), printer("c")]
    good = plan(plates, printers)
    assert dp.validate_distribution_plan(good, plates, printers) == []

    def broken(change):
        bad = {**good, "assignments": [dict(a) for a in good["assignments"]]}
        change(bad["assignments"])
        bad["assignment_digest"] = dp.assignment_digest(bad["assignments"])
        return dp.validate_distribution_plan(bad, plates, printers)

    assert broken(lambda rows: rows.pop()) == ["offered plan leaves plates unassigned: plate3"]
    assert "plate1 is assigned more than once" in broken(lambda rows: rows.append(dict(rows[0])))
    assert broken(lambda rows: rows[0].update(scale=90.0))[:2] == [
        "plate1 scale changed from 100.0 to 90.0", "plates are at different scales: 100.0, 90.0"]
    assert broken(lambda rows: rows[1].update(part_keys=["part2a"])) == [
        "plate2 parts changed from ['part2a', 'part2b'] to ['part2a']"]
    assert "plate1 does not record its tool" in broken(lambda rows: rows[0].update(tool=None))
    assert broken(lambda rows: rows[2].update(printer_id="b", printer_model="snapmaker.u1")) == []
    tampered = {**good, "assignments": [dict(a, printer_id="zz") if a["plate_id"] == "plate1" else a
                                        for a in good["assignments"]]}
    assert "assignment digest does not match the assignments" in dp.validate_distribution_plan(tampered, plates)
    assert dp.validate_distribution_plan(good, plates, [printer("a", busy=True), printer("b"), printer("c")]) == [
        "plate1 is assigned to a, which is not available"]


def test_generated_cases_keep_every_invariant():
    rng = random.Random(1)
    materials = [("PLA", "#FFFFFF"), ("PLA", "#000000"), ("PETG", "#FFFFFF")]
    for _ in range(300):
        plates = [plate(n, parts=[f"p{n}-{k}" for k in range(rng.randint(1, 3))],
                        seconds=rng.choice([0, 60, 600, 3600]), material="PLA",
                        color=rng.choice(["#FFFFFF", None])) for n in range(1, rng.randint(1, 6) + 1)]
        printers = [printer(f"pr{n}", busy=rng.random() < 0.1, ready=rng.random() > 0.1,
                            can_receive=rng.random() > 0.05, split_capable=rng.random() > 0.05,
                            loaded=rng.choices(materials, weights=[4, 1, 1], k=rng.randint(0, 2)))
                    for n in rng.sample(range(9), rng.randint(0, 5))]
        table = {(p["id"], q["id"]): rng.choice([True] * 6 + ["too large for this bed", None])
                 for p in plates for q in printers}
        snapshot = [dict(p, part_keys=list(p["part_keys"])) for p in plates]
        result = plan(plates, printers, fit=table)
        assert plates == snapshot
        assert dp.validate_distribution_plan(result, plates, printers, table) == []
        ids = [a["plate_id"] for a in result["assignments"]]
        assert len(ids) == len(set(ids))
        by_plate = {p["id"]: p for p in plates}
        by_printer = {p["id"]: p for p in printers}
        for row in result["assignments"]:
            target = by_printer[row["printer_id"]]
            assert dp.availability_reasons(target) == []
            assert table[row["plate_id"], row["printer_id"]] is True
            assert row["part_keys"] == by_plate[row["plate_id"]]["part_keys"]
            assert row["scale"] == by_plate[row["plate_id"]]["scale"]
        if len(plates) < 2:
            assert result["offered"] is False and result["assignments"] == []
        if result["offered"]:
            assert sorted(ids) == sorted(by_plate)
            moving = rng.choice(result["assignments"])
            left = moving["printer_id"]
            remaining = [p for p in printers if p["id"] != left]
            again = dp.reassign_plate(result, moving["plate_id"], plates=plates, printers=remaining, fit=table)
            assert dp.validate_distribution_plan(again, plates, remaining, table) == []
            kept = {a["plate_id"]: a for a in result["assignments"] if a["plate_id"] != moving["plate_id"]}
            assert {a["plate_id"]: a for a in again["assignments"] if a["plate_id"] in kept} == kept
            for row in again["assignments"]:
                if row["plate_id"] == moving["plate_id"]:
                    assert row["printer_id"] != left and row["approval"] == "fresh_required"
