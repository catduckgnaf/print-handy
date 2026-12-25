"""A declared working temperature against the filament's softening point (#2335, the heat item).

Driven through the production entry point like tests/test_design_screw_holes_2335.py.
No OpenSCAD, slicer, chat platform or printer is used.
"""
import asyncio
import re

import pytest

from print_handy.core import design, design_options, filament_families

from tests import test_design_assembly_review_2230 as review_tests
from tests.test_design_assembly_review_2230 import handed_names, runner, slice_it
from tests.test_design_may_join_2334 import BED_CFG, _review, _strip_fixture
from tests.test_design_options_2230 import JOINED, TWO_WAYS, declare, plan_post, saved_plan

design_env = review_tests.design_env

HEAT = "// Working temperature: 60 C"


def printed_in(material, line=HEAT):
    return declare(TWO_WAYS, line, *(f"// Print {n}: material={material}" for n in (1, 2, 3, 4)))


# ------------------------------------------------ the declaration

@pytest.mark.parametrize("line, needle", [
    ("// Working temperature: 60", "is not readable"),
    ("// Working temperature: 140 F", "is not readable"),
    ("// Working temperature: warm", "is not readable"),
    ("// Working temperature 60 C", "is not readable"),
    ("// Working temperature: 900 C", "needs 0 to 300 C"),
    ("// Working temperature: -5 C", "needs 0 to 300 C"),
    (HEAT + "\n" + HEAT, "must appear only once"),
])
def test_a_malformed_temperature_line_is_refused_with_the_reason(line, needle):
    source = declare(TWO_WAYS, line)
    assert needle in design._parts_problem(source, design.design_parts(source))


@pytest.mark.parametrize("line, value", [
    (HEAT, 60.0), ("// working temperature: 42.5 \u00b0C", 42.5),
    ("// Working temperature is not known", None),
])
def test_what_is_read_as_a_working_temperature(line, value):
    source = declare(TWO_WAYS, line)
    names = design.design_parts(source)
    assert design._parts_problem(source, names) == ""
    assert design_options.read_options(source, names)["working_temperature_c"] == value


def test_a_malformed_temperature_line_goes_back_to_the_design_model(tmp_path):
    calls, good = [], declare(TWO_WAYS, HEAT)

    def complete(messages):
        calls.append(messages)
        return good.replace("60 C", "140 F") if len(calls) == 1 else good

    engine = design.DesignEngine(tmp_path / "cache", complete, runner=runner,
                                 preview=lambda stl: None,
                                 cfg={"printer": {"bed_mm": [220, 220]},
                                      "design": {"repair_attempts": 1}})
    result = asyncio.run(engine.run_turn(engine.start_session("o", "c", "a strip"), "a strip"))
    assert len(calls) == 2
    assert "write it as '// Working temperature: 60 C'" in str(calls[1])
    assert HEAT in result["scad"]


# ------------------------------------------------ both sides of the limit

@pytest.mark.parametrize("material, softens, celsius, warned", [
    ("PLA", 45, 34.9, False), ("PLA", 45, 35, True), ("PLA", 45, 60, True),
    ("PETG", 70, 59.9, False), ("PETG", 70, 60, True), ("ABS", 110, 60, False),
])
def test_the_warning_names_its_source_on_each_side_of_the_limit(design_env, material, softens,
                                                                 celsius, warned):
    run = slice_it(printed_in(material, f"// Working temperature: {celsius} C"))
    post = plan_post(run)
    source = f"about {softens} C (OrcaSlicer's Generic {material} profile)"
    assert source in post
    assert (f"Warning: base plate in {material} softens near the working temperature: {source}, "
            f"declared {celsius:g} C." in post) == warned
    assert ("That does not show that a part keeps its shape under load." in post) == (not warned)
    assert not re.search(r"\b(strong|safe|heat.?proof|will hold)\b", post, re.I)
    # Both options print in the same filament, so the choice is made as before.
    assert handed_names(run) == JOINED
    assert "heat or creep" in post.split("Not measured for any option: ")[1]


def test_a_reinforced_filament_without_its_own_row_names_the_row_used():
    assert filament_families.softening("ABS-CF") == (110.0, "OrcaSlicer's Generic ABS profile")
    assert filament_families.softening("PETG-CF") == (70.0, "OrcaSlicer's Generic PETG-CF profile")
    assert filament_families.softening("PCTG") is None


# ------------------------------------------------ which filament

def plan_with(tmp_path, state=None, print_map=None):
    paths, record = _strip_fixture(tmp_path, may_join=[], print_map=print_map)
    record["design_options"]["working_temperature_c"] = 60.0
    return design_options.minimize(paths, record, cfg=BED_CFG, review=_review, state=state)


def test_an_undeclared_filament_is_the_one_kind_loaded(tmp_path):
    state = {"filament_slots": {"1": {"material": "PLA"}, "2": {"material": "PLA+"}}}
    text = "\n".join(plan_with(tmp_path, state)["lines"])
    assert "Warning: base plate in PLA softens near the working temperature" in text


@pytest.mark.parametrize("state", [
    None, {"filament_slots": {"1": {"material": "PLA"}, "2": {"material": "PETG"}}},
])
def test_an_unknown_filament_is_said_to_be_unchecked(tmp_path, state):
    out = plan_with(tmp_path, state)
    text = "\n".join(out["lines"])
    assert "Note: base plate was not checked against 60 C: its filament is not declared" in text
    assert "Warning:" not in text
    assert {row["state"] for row in out["plan"]["options"][0]["heat"]} == {"not_checked"}


def test_a_filament_with_no_known_softening_point_is_said_to_be_unchecked(tmp_path):
    prints = {n: {"material": "PCTG", "materials": ["PCTG"]} for n in (1, 2, 3)}
    text = "\n".join(plan_with(tmp_path, print_map=prints)["lines"])
    assert "no softening temperature is known for PCTG" in text


def test_each_filament_of_a_part_is_checked(tmp_path):
    prints = {1: {"material": "ABS, PLA", "materials": ["ABS", "PLA"]}}
    rows = plan_with(tmp_path, print_map=prints)["plan"]["options"][0]["heat"]
    assert [(r["material"], r["state"]) for r in rows if r["part"] == "base plate"] == [
        ("ABS", "above"), ("PLA", "near")]


def test_only_a_new_heat_warning_leaves_the_choice_to_the_person():
    pla = {"part": "a", "material": "PLA", "state": "near", "softens_c": 45.0, "source": "S", "why": ""}
    asa = dict(pla, material="ASA", state="above", softens_c=110.0)
    assert design_options._heat_losses([pla], [pla], 60.0) == []
    assert design_options._heat_losses([asa], [pla], 60.0) == []
    assert "a in PLA softens near" in design_options._heat_losses([pla], [asa], 60.0)[0]
    other_part = dict(pla, part="b")
    assert "b in PLA softens near" in design_options._heat_losses([other_part], [pla], 60.0)[0]


def test_without_a_temperature_line_the_reply_still_says_heat_is_not_checked(design_env):
    run = slice_it(TWO_WAYS)
    post = plan_post(run)
    assert "heat or creep" in post.split("Not measured for any option: ")[1]
    assert "working temperature" not in post
    assert saved_plan(run)["working_temperature_c"] is None
