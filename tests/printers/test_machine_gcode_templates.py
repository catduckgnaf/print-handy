"""SAFE-9: shipped machine templates must agree with the verifiers that gate their jobs.

OctoPrint/Marlin (P1-49, P1-100): verify_gcode requires M104 S0 and M140 S0 in the
slicer-owned end sequence, so every octoprint_* template must carry the repo's Marlin
shutdown (the sovol_marlin_* templates' "M104 S0 / M140 S0 / M84") instead of an empty
machine_end_gcode the adapter passes through unchanged.

Stock Flashforge AD5X (P1-59): the stock guard forbids Klipper/ZMod macros outright, so
the stock model needs its own template whose start, end, layer-change and pause sequences
are plain G/M/T code the guard accepts. The ZMod AD5X keeps the macro template.

Marlin templates (#763): real Orca refuses every shipped marlin/marlin2 template
whose layer_change_gcode omits G92 E0 while use_relative_e_distances is on, so
every such template must carry the per-layer extruder reset.
"""
import json

import pytest

from print_handy import printers, settings
from print_handy.printers.flashforge_stock.guard import stock_gcode_problems

TEMPLATES = settings.ROOT / "print_handy" / "templates" / "orca"


def machine(folder):
    return json.loads((TEMPLATES / folder / "machine.json").read_text())


def octoprint_folders():
    return sorted(p.name for p in TEMPLATES.iterdir() if p.name.startswith("octoprint_"))


@pytest.mark.parametrize("folder", octoprint_folders())
def test_octoprint_template_end_gcode_turns_off_both_heaters(folder):
    end = machine(folder)["machine_end_gcode"]
    lines = [line.strip() for line in end.splitlines()]
    assert "M104 S0" in lines, folder
    assert "M140 S0" in lines, folder


def test_octoprint_template_end_gcode_matches_the_repo_marlin_shutdown():
    # The sovol_marlin_* templates are the repo's existing Marlin shutdown convention.
    assert machine("sovol_marlin_sv01")["machine_end_gcode"] == "M104 S0\nM140 S0\nM84"
    for folder in octoprint_folders():
        assert machine(folder)["machine_end_gcode"] == "M104 S0\nM140 S0\nM84", folder


def marlin_folders():
    folders = []
    for path in sorted(TEMPLATES.iterdir()):
        if not (path / "machine.json").is_file():
            continue
        template = machine(path.name)
        if template.get("gcode_flavor") in ("marlin", "marlin2"):
            folders.append(path.name)
    return folders


@pytest.mark.parametrize("folder", marlin_folders())
def test_marlin_template_layer_change_resets_relative_extruder(folder):
    # Bonus (not in the audit): real Orca 2.5.0-alpha refuses every shipped Marlin
    # template whose layer change omits G92 E0 while use_relative_e_distances is on
    # ("Relative extruder addressing requires resetting the extruder position at each
    # layer... Add G92 E0 to layer_gcode", return -51). Klipper-flavor templates are
    # exempt: Orca does not demand the reset for them (verified by real slice).
    template = machine(folder)
    assert str(template.get("use_relative_e_distances")) == "1", folder
    assert "G92 E0" in template["layer_change_gcode"].splitlines(), folder
    # 2.2.5 review: SET_PRINT_STATS_INFO is a Klipper macro; Marlin answers "Unknown command" every layer.
    assert "SET_PRINT_STATS_INFO" not in template["layer_change_gcode"], folder


def test_stock_ad5x_has_its_own_template_not_the_zmod_one():
    stock = printers.MODELS["flashforge_stock.ad5x"]
    zmod = printers.MODELS["flashforge.ad5x"]
    assert stock.templates != zmod.templates
    assert machine(zmod.templates)["machine_start_gcode"].startswith("START_PRINT")
    assert machine(zmod.templates)["machine_end_gcode"] == "END_PRINT"


def test_stock_ad5x_template_sequences_pass_the_stock_guard():
    stock = printers.MODELS["flashforge_stock.ad5x"]
    template = machine(stock.templates)
    for field in ("machine_start_gcode", "machine_end_gcode", "layer_change_gcode",
                  "before_layer_change_gcode", "machine_pause_gcode"):
        assert stock_gcode_problems(template[field]) == [], (field, template[field])


def test_stock_ad5x_template_heats_waits_homes_and_shuts_down():
    stock = printers.MODELS["flashforge_stock.ad5x"]
    template = machine(stock.templates)
    start = template["machine_start_gcode"]
    assert "M190 S[bed_temperature_initial_layer_single]" in start
    assert "M109 S[nozzle_temperature_initial_layer]" in start
    assert "G28" in start.splitlines()
    end = [line.strip() for line in template["machine_end_gcode"].splitlines()]
    assert "M104 S0" in end and "M140 S0" in end
    # No Klipper statistics or timelapse macros ride along on layer changes.
    assert "SET_PRINT_STATS_INFO" not in template["layer_change_gcode"]
    assert "TIMELAPSE_TAKE_FRAME" not in template["layer_change_gcode"]
    # Real-Orca evidence (2.5.0-alpha, this lane): with the klipper flavor Orca emits
    # SET_VELOCITY_LIMIT lines the stock guard forbids; with marlin2 it requires the
    # per-layer G92 E0 extruder reset for relative E. A full real slice of this
    # template passes stock_gcode_problems with no problems.
    assert template["gcode_flavor"] == "marlin2"
    assert "G92 E0" in template["layer_change_gcode"].splitlines()


# ZMod 1.7.8 audit (#2263): the release removed SKIP_LEVELING from START_PRINT.
# The parameters ZMod's wiki documents for START_PRINT at tag 1.7.8 (Main.md).
ZMOD_178_START_PRINT_PARAMETERS = frozenset({
    "EXTRUDER_TEMP", "BED_TEMP", "MESH", "FORCE_LEVELING", "FORCE_KAMP", "Z_OFFSET",
    "INTERNAL", "EXTERNAL"})
ZMOD_MODEL_KEYS = ("flashforge.ad5x", "flashforge.ad5m", "flashforge.ad5m_pro",
                   "flashforge.creator5", "flashforge.creator5_pro")


def start_print_parameters(text):
    """The parameter names of the one START_PRINT line in a start sequence.

    Fails on a sequence with no START_PRINT line, more than one, or a word after
    the command that is not NAME=value, so a malformed line cannot pass unread.
    """
    lines = [line.split(";", 1)[0].split() for line in text.splitlines()]
    starts = [words for words in lines if words and words[0] == "START_PRINT"]
    assert len(starts) == 1, f"expected exactly one START_PRINT line, found {len(starts)}"
    names = []
    for word in starts[0][1:]:
        name, sep, value = word.partition("=")
        assert sep and name and value, f"START_PRINT word {word!r} is not NAME=value"
        names.append(name)
    assert len(names) == len(set(names)), f"START_PRINT repeats a parameter: {names}"
    return set(names)


@pytest.mark.parametrize("key", ZMOD_MODEL_KEYS)
def test_zmod_start_print_passes_only_parameters_zmod_178_documents(key, tmp_path):
    config = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": key,
                                                 "PRINT_HANDY__PATHS__STATE_HOME": str(tmp_path)})
    adapter = printers.get(key, config)
    template_start = machine(printers.MODELS[key].templates)["machine_start_gcode"]
    sliced_start = adapter.machine_start_gcode(template_start, "auto")
    planned_start = "\n".join(adapter.start_plan(60, 215, mesh="auto"))
    for label, text in (("template", template_start), ("sliced", sliced_start),
                        ("start plan", planned_start)):
        names = start_print_parameters(text)
        assert names == {"BED_TEMP", "EXTRUDER_TEMP", "MESH"}, (key, label, names)
        assert names <= ZMOD_178_START_PRINT_PARAMETERS, (key, label, names)
        assert "SKIP_LEVELING" not in text, (key, label)


def test_start_print_parameter_reader_refuses_malformed_lines():
    assert start_print_parameters("G90\nSTART_PRINT BED_TEMP=60 MESH=auto ; note\n") == {
        "BED_TEMP", "MESH"}
    for bad in ("G90\nM83",                                  # no START_PRINT at all
                "START_PRINT BED_TEMP=60\nSTART_PRINT MESH=a",  # two of them
                "START_PRINT BED_TEMP=60 SKIP_LEVELING",      # a bare word
                "START_PRINT BED_TEMP= MESH=auto",            # an empty value
                "START_PRINT MESH=a MESH=b"):                 # a repeated parameter
        with pytest.raises(AssertionError):
            start_print_parameters(bad)


def test_no_shipped_file_names_the_removed_skip_leveling_parameter():
    package = settings.ROOT / "print_handy"
    hits = [str(path.relative_to(package)) for path in sorted(package.rglob("*"))
            if path.is_file() and path.suffix in (".py", ".json", ".toml", ".cfg", ".md", ".txt")
            and "SKIP_LEVELING" in path.read_text(encoding="utf-8", errors="replace")]
    assert hits == [], hits
