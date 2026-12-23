#!/usr/bin/env python3
"""Write docs/CAPABILITY-MATRIX.md: what is shown to work, by roster, architecture and backend (#2230).

Every cell is one of CI-verified, physically verified or untested, and carries its evidence:

- CI-verified names a test, which tests/test_capability_matrix_2230.py checks exists.
- physically verified quotes the page that records the observation, which must still hold that text.
- untested is everything else. Nothing is promoted because an adapter imports.

Whether a backend refuses an operation is read from the code (webui.controls.unsupported_reason), not
written here. After changing anything this page depends on, run ``python scripts/capability_matrix.py``.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from print_handy import printers, settings  # noqa: E402
from print_handy.printers.base import COLOR_SYSTEMS  # noqa: E402
from print_handy.webui import controls  # noqa: E402

PAGE = ROOT / "docs" / "CAPABILITY-MATRIX.md"
CI, PHYSICAL, UNTESTED, REFUSED = "CI-verified", "physically verified", "untested", "refused, CI-verified"

BACKENDS = "tests/printers/test_backends_2230.py"
MATRIX = "tests/test_roster_matrix_2230.py"
CHANGES = "tests/test_roster_changes_2230.py"

# The model each vendor package is driven as. Its siblings share the adapter and are not run one by one.
MODELS = {
    "anycubic": "anycubic.kobra2", "bambulab": "bambulab.a1", "creality": "creality.k1",
    "elegoo": "elegoo.neptune4", "elegoo_sdcp": "elegoo_sdcp.centauricarbon", "flashforge": "flashforge.ad5x",
    "flashforge_forgex": "flashforge_forgex.ad5m", "flashforge_opencreator": "flashforge_opencreator.creator5",
    "flashforge_reforge": "flashforge_reforge.creator5", "flashforge_stock": "flashforge_stock.ad5x",
    "klipper": "klipper.generic", "octoprint": "octoprint.marlin", "prusa": "prusa.mk4s", "qidi": "qidi.q1pro",
    "snapmaker": "snapmaker.u1", "sovol": "sovol.sv08", "sovol_marlin": "sovol_marlin.sv06"}

# (heading, the command shape that decides support, tests). A None shape is an operation every backend has.
OPERATIONS = (
    ("Read status", None, (f"{BACKENDS}::test_status_pause_resume_and_cancel_through_the_real_adapter",)),
    ("Upload and start", None, (f"{BACKENDS}::test_upload_then_start_through_the_real_client",
                                f"{BACKENDS}::test_print_now_starts_each_moonraker_vendor_on_its_own_address")),
    ("Pause, resume, cancel", ("control", "pause"),
     (f"{BACKENDS}::test_status_pause_resume_and_cancel_through_the_real_adapter",)),
    ("Set temperature", ("temperature", "bed", 40.0),
     (f"{BACKENDS}::test_the_moonraker_only_operations_reach_a_moonraker_printer",)),
    ("Send G-code", ("gcode", "M117"),
     (f"{BACKENDS}::test_the_moonraker_only_operations_reach_a_moonraker_printer",
      "tests/test_webui_controls.py::test_octoprint_client_posts_to_printer_command")),
    ("Emergency stop and restarts", ("power", "emergency_stop"),
     (f"{BACKENDS}::test_the_moonraker_only_operations_reach_a_moonraker_printer",)),
)
REFUSALS = (f"{BACKENDS}::test_an_unsupported_web_operation_says_why_and_contacts_nothing",
            f"{BACKENDS}::test_an_unsupported_service_operation_says_why_and_contacts_nothing",
            f"{BACKENDS}::test_an_unsupported_chat_command_answers_with_the_reason")

# (vendor, operation) -> (model, page, the page's own words).
PHYSICAL_CELLS = {
    ("bambulab", "Upload and start"): (
        "A1", "BAMBU-A1-DOCKER.md",
        "uploaded over FTPS to the A1, started with `project_file`, and the printer reported printing"),
}
# Observations that are narrower than a column above: (what, page, the page's own words).
PHYSICAL_RECORDS = (
    ("AD5X on ZMod: Z offset synced with `LOAD_ZOFFSET_NATIVE` and loaded at print start", "DEVICE-AD5X.md",
     "| Z offset sync with `LOAD_ZOFFSET_NATIVE`, screenless store loaded at print start | Verified on 2026-10-28 |"),
    ("AD5X on ZMod: full mesh run saved to `auto`", "DEVICE-AD5X.md",
     "saved to `auto`, persisted points match the probe | Verified on 2026-10-28 |"),
    ("AD5X on ZMod: slot presence read from `zmod_color`, read only", "DEVICE-AD5X.md",
     "| Screenless IFS slot presence read from `zmod_color` | Verified on 2026-10-28 (read only) |"),
)

ROSTERS = ("U1 alone", "AD5X alone", "one of each, U1 first", "one of each, AD5X first", "two U1", "two AD5X",
           "three mixed", "four mixed")
ROSTER_CHECKS = (
    ("Own settings, record and database", (f"{MATRIX}::test_each_printer_reads_its_own_model_address_and_record",)),
    ("Same file starts on its own printer",
     (f"{MATRIX}::test_the_same_file_uploads_starts_and_is_approved_on_its_own_printer",
      f"{MATRIX}::test_a_held_start_blocks_only_its_own_printer")),
    ("Status and cancel", (f"{MATRIX}::test_status_and_controls_reach_one_printer",
                           f"{MATRIX}::test_an_offline_printer_leaves_the_others_reporting")),
    ("Spool claims", (f"{MATRIX}::test_a_spool_is_loaded_on_one_printer_at_a_time",)),
    ("Channel routing", (f"{MATRIX}::test_one_shared_channel_never_decides_between_printers",
                         f"{MATRIX}::test_the_printer_question_tells_same_named_printers_apart",
                         f"{MATRIX}::test_a_dedicated_channel_belongs_to_one_printer")),
)
CHANGE_CHECKS = (
    ("Rename", f"{CHANGES}::test_a_renamed_printer_keeps_its_state"),
    ("Reorder", f"{CHANGES}::test_reordering_the_roster_moves_the_default_and_nothing_else"),
    ("Change address", f"{CHANGES}::test_a_start_after_an_address_change_goes_to_the_new_address"),
    ("Duplicate id refused", f"{CHANGES}::test_a_duplicate_id_is_refused_on_load_and_on_add"),
    ("Second entry for one address refused when added", f"{CHANGES}::test_a_second_entry_for_one_machine_is_refused"),
    ("Remove", f"{CHANGES}::test_a_removed_printers_job_and_approval_go_nowhere"),
    ("Add again", f"{CHANGES}::test_a_new_printer_does_not_take_over_a_removed_printers_state"),
    ("Fresh install", f"{CHANGES}::test_a_fresh_install_provisions_only_the_printers_it_names"),
    ("Upgrade from one printer", f"{CHANGES}::test_an_upgrade_to_a_roster_keeps_the_single_printers_state"),
    ("One damaged printer beside a healthy one", f"{CHANGES}::test_one_bad_printer_never_stops_its_neighbor"),
    ("Restart", f"{CHANGES}::test_a_restart_finds_each_printers_held_start_and_record"),
    ("Repair one record", f"{CHANGES}::test_repairing_one_record_leaves_the_other_alone"),
)

# color system -> (meaning, real-slicer tests, or () when no real slice covers it).
ARCHITECTURES = {
    "single": ("One nozzle, one filament path", (
        "tests/slicer/test_layer_color_real.py::test_ad5m_pause_choice_pauses_at_the_heights_and_never_changes_tool",
        "tests/slicer/test_per_z_real.py::test_layer_time_cooling_engages_on_short_top_layers")),
    "multi_slot": ("One nozzle fed from several slots (AD5X)", (
        "tests/slicer/test_orca_real.py::test_real_slicer_supported_nozzle_sizes",
        "tests/slicer/test_layer_color_real.py::test_ad5x_height_colors_change_tool_at_their_heights")),
    "multi_tool": ("Independent toolheads (U1, Creator 5)", (
        "tests/slicer/test_u1_picked_tool_real.py::test_real_orca_prints_an_stl_with_the_picked_u1_toolhead",
        "tests/slicer/test_u1_head_changes_real.py::test_real_orca_changes_heads_as_snapmakers_files_do",
        "tests/slicer/test_layer_color_real.py::test_creator_height_colors_change_tool_at_their_heights")),
    "shared_tool": ("Passive tools on one heater (Bondtech INDX accessory)", ()),
}


def supported(model, command):
    """Whether this model's backend carries ``command``, asked of the code that refuses it."""
    config = settings.load(local=False, user=False, environ={"PRINT_HANDY__PRINTER__MODEL": model})
    return command is None or controls.unsupported_reason(printers.get(model, config), command) is None


def cell(vendor, operation, command):
    if (vendor, operation) in PHYSICAL_CELLS:
        return f"{PHYSICAL} ({PHYSICAL_CELLS[vendor, operation][0]})"
    return CI if supported(MODELS[vendor], command) else REFUSED


def cited_tests():
    """Every test id this page rests on."""
    groups = [tests for _name, _command, tests in OPERATIONS] + [tests for _name, tests in ROSTER_CHECKS]
    groups += [(test,) for _name, test in CHANGE_CHECKS] + [tests for _meaning, tests in ARCHITECTURES.values()]
    return sorted({test for group in [*groups, REFUSALS] for test in group})


def physical_quotes():
    """(page, text) for every physical claim; the page must still say it."""
    return [(page, text) for _what, page, text in [*PHYSICAL_CELLS.values(), *PHYSICAL_RECORDS]]


def _table(header, rows):
    return ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |",
            *("| " + " | ".join(row) + " |" for row in rows), ""]


def _tests(tests):
    return ", ".join(f"`{test}`" for test in tests)


def render():
    lines = [
        "# Capability matrix", "",
        "[Documentation home](README.md) · [Printer support](PRINTER-SUPPORT.md) · "
        "[Printer profiles](PRINTER-PROFILES.md)", "",
        "<!-- Generated by scripts/capability_matrix.py; tests/test_capability_matrix_2230.py fails when it is stale. -->",
        "", "What Print Handy is shown to do, by backend, slicing architecture and roster. Each cell is one of:", "",
        f"- **{CI}**: a named automated test runs the real Print Handy code against a simulated printer, or a real "
        "slicer where the table says so. No printer was involved.",
        f"- **{PHYSICAL}**: a page in this documentation records it on a real machine, for the model named in the "
        "cell only.",
        f"- **{UNTESTED}**: neither. It may work; nothing here shows it.", "",
        f"**{REFUSED}** means Print Handy does not offer the operation on that backend: it says why and sends "
        "nothing, and a test checks that.", "",
        "A CI-verified cell is not a promise about your printer. Follow the "
        "[hardware checklist](PRINTER-SUPPORT.md#confirm-that-a-listed-printer-works) before you rely on it.", "",
        "## Backends", "",
        "One model per vendor package, through its real adapter and client. For Moonraker printers the upload command "
        "is replaced in the start test, and the start's own live checks are covered by the launch tests. Excluding one "
        "object is Moonraker only and is refused on every other connection.", ""]
    lines += _table(["Vendor package", "Connection", "Model driven", *(name for name, _c, _t in OPERATIONS)],
                    [[f"`{vendor}`", f"`{printers.VENDORS[vendor].connection}`", f"`{model}`",
                      *(cell(vendor, name, command) for name, command, _tests_ in OPERATIONS)]
                     for vendor, model in MODELS.items()])
    lines += ["Tests:", "", *(f"- {name}: {_tests(tests)}" for name, _command, tests in OPERATIONS),
              f"- Refusals: {_tests(REFUSALS)}", "", "## Slicing architectures", "",
              "Slices made by the real OrcaSlicer in the slicer jobs, for the printers those tests name.", ""]
    lines += _table(["Architecture", "What it is", "Real slicer", "Tests"],
                    [[f"`{key}`", meaning, CI if tests else UNTESTED, _tests(tests) or "none"]
                     for key, (meaning, tests) in ((key, ARCHITECTURES[key]) for key in COLOR_SYSTEMS)])
    lines += ["## Rosters", "",
              "Every printer in a roster has the same display name and prints a file of the same name. No page here "
              "records a roster of several printers observed on real machines, so that column is untested throughout.", ""]
    lines += _table(["Roster", *(name for name, _tests_ in ROSTER_CHECKS), "On real machines"],
                    [[roster, *(CI for _ in ROSTER_CHECKS), UNTESTED] for roster in ROSTERS])
    lines += ["Tests:", "", *(f"- {name}: {_tests(tests)}" for name, tests in ROSTER_CHECKS), "",
              "### Changing a roster", ""]
    lines += _table(["Change", "State", "Test"], [[name, CI, f"`{test}`"] for name, test in CHANGE_CHECKS])
    lines += ["A printer entry that does not validate stops Print Handy at startup and is named in the error. It is not "
              "skipped: with one printer missing, a shared channel would send its jobs to the printers that are left. "
              "There is no setting that disables one printer; remove its entry instead.", "",
              "## Physical records", "",
              "Everything this documentation records on a real machine that a table above rests on, or that is narrower "
              "than a column.", ""]
    rows = [[f"{model}: {operation.lower()}", f"[{page}]({page})"]
            for (_vendor, operation), (model, page, _text) in PHYSICAL_CELLS.items()]
    lines += _table(["Observation", "Recorded in"], rows + [[what, f"[{page}]({page})"]
                                                            for what, page, _text in PHYSICAL_RECORDS])
    return "\n".join(lines).rstrip() + "\n"


if __name__ == "__main__":
    PAGE.write_text(render(), encoding="utf-8", newline="\n")
    print(f"wrote {PAGE.relative_to(ROOT)}")
