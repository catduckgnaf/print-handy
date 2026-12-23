"""#2230 section 3: the causes the U1 journeys must name, each at the function that words or decides it.

The journeys themselves are tests/corpus/test_u1_entry_journeys_2230.py. Offline.
"""
import copy

import pytest

from print_handy import diagnostics, printers, settings
from print_handy.core import prepared_intake, printer_state, slice_failure, slice_recipe
from print_handy.jobs import store as jobs_store
from print_handy.launch import print_now

AD5X, U1 = "flashforge-ad5x", "snapmaker-u1"
HARDWARE = {"nozzle": {"diameter_mm": 0.4, "type": "brass"}, "filament_slots": {}}


@pytest.fixture
def roster(tmp_path, monkeypatch):
    """An AD5X (default) and a U1, with one operator-wide [layout] value and one [prime_tower] value."""
    config = tmp_path / "roster.yaml"
    config.write_text("layout:\n  merge_edge_margin_mm: 6\nprime_tower:\n  size_mm: 35\nprinters:\n"
                      f"  - id: {AD5X}\n    model: flashforge.ad5x\n    moonraker_url: http://ad5x.test:7125\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: http://u1.test:7125\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))
    monkeypatch.setattr(printer_state, "load", lambda *a, **k: copy.deepcopy(HARDWARE))
    source = tmp_path / "part.stl"
    source.write_text("solid part\nendsolid part\n")
    return {"printer_id": U1, "printer_model": "snapmaker.u1", "downloaded_file": str(source)}


def _sliced(job):
    recipe = slice_recipe.slice_recipe(job, "a" * 64, copy.deepcopy(HARDWARE))
    return {**job, "slice_recipe": slice_recipe.record(recipe)}


def test_a_chat_slice_for_a_routed_printer_is_still_current_when_print_now_checks_it(roster):
    """print-now checks inside the U1's settings scope; the chat sliced with the operator's settings."""
    job = _sliced(roster)
    assert "printer_scope" not in job["slice_recipe"]
    with settings.printer_scope(U1):
        assert jobs_store._recipe_changed(job, job, U1) is False
        assert printers.current().key == "snapmaker.u1", "the launch's own scope is still open after the check"


def test_an_operator_layout_change_after_a_chat_slice_is_still_caught_at_the_launch(roster, monkeypatch):
    job = _sliced(roster)
    changed = copy.deepcopy(settings.current())
    changed["layout"]["merge_edge_margin_mm"] = 9.0
    monkeypatch.setattr(settings, "_override", changed)
    with settings.printer_scope(U1):
        assert jobs_store._recipe_changed(job, job, U1) is True


def test_a_slice_made_inside_the_printers_scope_is_checked_inside_it(roster):
    """The command line slices a routed job in its printer's scope."""
    with settings.printer_scope(U1):
        job = _sliced(roster)
    assert job["slice_recipe"]["printer_scope"] is True
    assert jobs_store._recipe_changed(job, job, U1) is False
    with settings.printer_scope(U1):
        assert jobs_store._recipe_changed(job, job, U1) is False


def test_a_slot_remap_inside_the_launch_scope_keeps_how_the_recipe_was_recorded(roster):
    job = _sliced({**roster, "filament_selection": {"slot": 1}})
    with settings.printer_scope(U1):
        job["filament_selection"]["slot"] = 2
        print_now._rerecord_selected_slot(job, {"slot": 2})
        assert "printer_scope" not in job["slice_recipe"]
        assert jobs_store._recipe_changed(job, job, U1) is False


# ----------------------------------------------------------------------------- start refusals

def test_a_routed_printer_that_does_not_answer_is_called_unreachable():
    text = prepared_intake._refusal_text(
        f"REFUSED: fresh printer check failed: {printer_state.UNREACHABLE_PROBLEM}. Nothing uploaded or started.")
    assert text == ("Didn't start: the printer is unreachable. Nothing was uploaded or started. "
                    "Check that the printer is on and connected, then press Retry.")


def test_an_out_of_date_slice_asks_for_a_new_slice_and_never_a_printer_restart():
    tail = ("REFUSED: stale color artifact: the nozzle, profiles or job inputs changed after slicing; "
            "reslice before launch. Nothing started.")
    text = prepared_intake._refusal_text(tail)
    assert "no longer matches" in text and "Send the model link or file again" in text
    assert prepared_intake._restart_helps(tail) is False


def test_a_stale_heater_target_still_offers_the_restart():
    assert prepared_intake._restart_helps("REFUSED: stale heater targets from the last job. Nothing started.") is True


# ----------------------------------------------------------------------------- filament facts

def test_a_slot_with_no_material_is_named():
    known = diagnostics.known_cause(ValueError("filament material is required for slot 3"))
    assert known.category == diagnostics.Category.CONFIGURATION
    assert "position 3" in known.cause and "`/spool change 3 <spool#>`" in known.remedy


@pytest.mark.parametrize("text", [
    "Unsupported filament material 'PEEK'; configure a recognized material profile, no PLA fallback is allowed",
    "Unsupported filament material 'PEEK'; no PLA fallback is allowed"])
def test_a_material_with_no_temperatures_is_named_and_not_retried(text):
    info = slice_failure.explain(RuntimeError(text))
    assert "no temperatures for PEEK filament" in info.plain and "another material" in info.next_step
    assert info.retryable is False


@pytest.mark.parametrize("label", ["/srv/models/x: token=abc", "/PLA", "PLA/", "a/b/c", "PLA//PHA", "x=1"])
def test_only_a_plain_material_name_is_read_out_of_the_error(label):
    odd = RuntimeError(f"Unsupported filament material '{label}'; no PLA fallback is allowed")
    assert diagnostics.known_cause(odd) is None


@pytest.mark.parametrize("label", ["PLA/PHA", "PA6-CF", "PLA+", "PC/ABS FR"])
def test_a_blend_material_name_is_still_named(label):
    known = diagnostics.known_cause(
        RuntimeError(f"Unsupported filament material '{label}'; no PLA fallback is allowed"))
    assert f"no temperatures for {label} filament" in known.cause


@pytest.mark.parametrize("reason", [
    "M140 target 110 C exceeds the Snapmaker U1 limit of 100 C",
    "M190 S120 exceeds the Prusa MK4 limit of 115 C"])
def test_a_filament_too_hot_for_the_printer_asks_for_another_material(reason):
    error = slice_failure.SliceFailure(slice_failure.GUARD_PREFIX + reason, kind="guard")
    info = slice_failure.explain(error)
    assert reason in info.plain
    assert info.next_step == "Send the model again and choose a spool of another material."


def test_other_guard_failures_keep_their_advice():
    error = slice_failure.SliceFailure(slice_failure.GUARD_PREFIX + "no layer data", kind="guard")
    assert "do not bypass it" in slice_failure.explain(error).next_step


def test_a_nozzle_recorded_without_a_type_can_be_summarized(roster):
    """The one-tap nozzle repair records what the printer reports: a size, never a type."""
    state = {"nozzle": {"diameter_mm": 0.4}, "spool": {}, "temps_c": {}}
    with settings.printer_scope(U1):
        assert printer_state.summary(state).startswith("0.4 mm nozzle, ")
        assert printer_state.summary({**state, "nozzle": {"diameter_mm": 0.4, "type": "brass"}}).startswith(
            "0.4 mm brass nozzle, ")


# ----------------------------------------------------------------------------- which spool a U1 print needs

def _slots(*numbers):
    return {"filament_slots": {str(n): {"material": "PLA"} for n in numbers}}


def test_a_u1_print_is_weighed_against_the_toolheads_it_uses(roster):
    u1 = printers.get("snapmaker.u1", settings.view_for(U1))
    assert print_now._toolhead_positions(u1, _slots(1, 2, 3, 4), "T1\nG1 X1\nT3\n") == {1: 2, 3: 4}
    # A used toolhead with no spool record: the check stays as it was.
    assert print_now._toolhead_positions(u1, _slots(1), "T1\n") is None


@pytest.mark.parametrize("model", ["flashforge.ad5x", "klipper.generic"])
def test_other_printers_keep_their_own_spool_choice(roster, model):
    adapter = printers.get(model)
    assert print_now._toolhead_positions(adapter, _slots(1, 2), "T1\n") is None
