"""Design option plate planning with measured support room (#2332).

Offline tests cover the 0/5/15 mm sensitivity check, selective single-part
slicing, G-code printed-hull parsing, loaded-vs-default filament selection,
failure/timeout fallback to Option 1, speculative slicer-lane queuing,
reply wording, and determinism. No live printer, network, or real slicer runs
here; real OrcaSlicer coverage lives in tests/slicer/test_design_support_room_real.py.
"""
import asyncio
import json
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from print_handy import printers
from print_handy.core import design_options, heavy_worker, orca_adapter, owned_worker
from print_handy.core.geometry_layout import write_binary_stl
from print_handy.intake import worker as intake_worker

from tests import test_design_assembly_review_2230 as review_tests
from tests.core.test_assembly_adversarial_2230 import box
from tests.test_design_assembly_review_2230 import handed_names, multi, slice_it
from tests.test_design_options_2230 import declare, plan_post, saved_plan

design_env = review_tests.design_env


def _cfg():
    return {
        "printer": {"bed_mm": [220, 220], "max_print_height_mm": 220, "model": "flashforge.ad5x"},
        "layout": {"merge_spacing_mm": 10.0, "merge_edge_margin_mm": 8.0},
        "prime_tower": {"size_mm": 45.0, "part_clearance_mm": 8.0},
    }


def _review_ok(paths, record):
    return {"blocked": False, "failures": [], "warnings": [], "lines": [],
            "paths": paths, "record": record}


def _write_box(path, w, d, h):
    return write_binary_stl(box(w, d, h), path)


def _hull_rect(w, d):
    return [[0.0, 0.0], [float(w), 0.0], [float(w), float(d)], [0.0, float(d)]]


def _part_record(tmp_path, specs, design_opts):
    paths = []
    rows = []
    for index, (name, (w, d, h), extra) in enumerate(specs, 1):
        p = _write_box(tmp_path / f"{name.replace(' ', '-')}.stl", w, d, h)
        paths.append(p)
        row = {"index": index, "part": name, "file": p.name, "role": "structural",
               "assembly_transform": {"translate_mm": [extra.get("ox", 0.0), 0.0, 0.0]}}
        rows.append(row)
    record = {"session_id": "s1", "turn": 1, "title": "support room test",
              "parts": rows, "design_options": design_opts}
    return paths, record


def _sensitive_setup(tmp_path, *, include_option_2=False, extra_print=None):
    # Under medium spacing (edge=8, spacing=10) on a 220x220 bed:
    # 0 mm: 16 + 92 + 10 + 92 = 210 <= 220 -> 1 plate.
    # 5 mm: 26 + 92 + 20 + 92 = 230 > 220 -> 2 plates.
    # 15 mm: 46 + 92 + 40 + 92 = 270 > 220 -> 2 plates.
    specs = [
        ("supported arm", (92, 150, 15), {"ox": 0.0}),
        ("plain brace", (92, 150, 15), {"ox": 100.0}),
    ]
    print_map = {
        1: {"supports": "slicer"},
        2: {"supports": "none"},
    }
    if extra_print:
        print_map.update(extra_print)
    options = [{"number": 1, "parts": [1, 2], "joints": 1, "hardware": None}]
    if include_option_2:
        specs.append(("joined frame", (192, 150, 15), {"ox": 0.0}))
        print_map[3] = {"supports": "none"}
        options.append({"number": 2, "parts": [3], "joints": 0, "hardware": None})
    design_opts = {"options": options, "use": None, "print": print_map,
                   "keep_clear": [], "requires": []}
    return _part_record(tmp_path, specs, design_opts)


def test_no_slice_runs_when_0_5_and_15_mm_give_the_same_plates(tmp_path):
    specs = [
        ("small arm", (40, 40, 15), {"ox": 0.0}),
        ("small base", (40, 40, 15), {"ox": 50.0}),
    ]
    design_opts = {
        "options": [{"number": 1, "parts": [1, 2], "joints": 1, "hardware": None}],
        "use": None,
        "print": {1: {"supports": "slicer"}, 2: {"supports": "none"}},
        "keep_clear": [], "requires": [],
    }
    paths, record = _part_record(tmp_path, specs, design_opts)
    measure = mock.Mock(side_effect=AssertionError("should not slice when 0/5/15 agree"))
    out = design_options.minimize(paths, record, cfg=_cfg(), review=_review_ok,
                                  measure_part=measure)
    measure.assert_not_called()
    assert len(out["plan"]["options"][0]["plates"]) == 1
    assert out["plan"]["footprints"]["supports"] == "assumed"
    assert out["plan"]["footprints"]["sliced"] is False
    text = "\n".join(out["lines"])
    assert "0, 5 and 15 mm give the same plates" in text
    assert "Provisional: nothing is sliced yet" in text


def test_only_supports_slicer_parts_are_sliced_when_0_5_15_differ(tmp_path):
    specs = [
        ("supported arm", (92, 150, 15), {"ox": 0.0}),
        ("plain brace", (92, 150, 15), {"ox": 100.0}),
        ("designed support clip", (20, 20, 10), {"ox": 200.0}),
    ]
    design_opts = {
        "options": [{"number": 1, "parts": [1, 2, 3], "joints": 1, "hardware": None}],
        "use": None,
        "print": {
            1: {"supports": "slicer"},
            2: {"supports": "none"},
            3: {"supports": "designed"},
        },
        "keep_clear": [], "requires": [],
    }
    paths, record = _part_record(tmp_path, specs, design_opts)
    sliced = []

    def fake_measure(part, *, cfg, state, timeout):
        sliced.append(part["name"])
        # Measured hull is only 1 mm wider than the bare mesh: fits together on 1 plate.
        return {"hull": _hull_rect(93, 150), "filament_source": "loaded",
                "filament_material": "PETG"}

    out = design_options.minimize(paths, record, cfg=_cfg(), review=_review_ok,
                                  state={"spool": {"material": "PETG"}},
                                  measure_part=fake_measure)
    assert sliced == ["supported arm"]
    assert len(out["plan"]["options"][0]["plates"]) == 1
    fp = out["plan"]["footprints"]
    assert fp["supports"] == "measured"
    assert fp["sliced"] is True
    assert fp["filament_source"] == "loaded"
    assert fp["filament_material"] == "PETG"
    assert out["plan"]["provisional"] is True
    text = "\n".join(out["lines"])
    assert "Support and brim room was measured by slicing supported arm alone using loaded PETG." in text


def test_gcode_printed_hull_includes_supports_and_brim_and_excludes_skirt_purge_and_tower():
    gcode = "\n".join([
        "M83",
        "; Untyped start purge line far outside the print",
        "G1 X0 Y0 F6000",
        "G1 X200 Y200 E5",
        ";TYPE:Custom",
        "G1 X0 Y0 F6000",
        "G1 X210 Y210 E2",
        ";TYPE:Skirt",
        "G1 X10 Y10 F6000",
        "G1 X190 Y190 E2",
        ";TYPE:Prime tower",
        "G1 X150 Y150 F6000",
        "G1 X195 Y195 E2",
        ";TYPE:Outer wall",
        "G1 X50 Y60 F6000",
        "G1 X70 Y60 E1",
        "G1 X70 Y80 E1",
        ";TYPE:Support",
        "G1 X40 Y60 F6000",
        "G1 X42 Y65 E1",
        ";TYPE:Support interface",
        "G1 X42 Y65 F6000",
        "G1 X75 Y80 E1",
        ";TYPE:Brim",
        "G1 X50 Y55 F6000",
        "G1 X70 Y55 E1",
        "; Arc moving further out to X80",
        "G3 X70 Y55 I5 J0 E1",
        "; Absolute extrusion check",
        "M82",
        "G92 E0",
        ";TYPE:Support",
        "G1 X70 Y85 E0.0",
        "G1 X70 Y90 E1.0",
    ])
    hull = orca_adapter.gcode_printed_hull(gcode, half_line_width_mm=0.2)
    xs = [p[0] for p in hull]
    ys = [p[1] for p in hull]
    # X spans 40.0..80.0 plus 0.2 on each side = 40.4 mm.
    # Y spans 50.0 (from G3 arc centered at 75,55 radius 5)..90.0 plus 0.2 on each side = 40.4 mm.
    assert min(xs) == 0.0
    assert min(ys) == 0.0
    assert max(xs) == pytest.approx(40.4, abs=0.05)
    assert max(ys) == pytest.approx(40.4, abs=0.05)


def test_gcode_printed_hull_keeps_machine_position_across_g92_xy():
    # G92 X0 Y0 at (100, 50) renames that point; it does not move the nozzle. The
    # next moves to X10 and Y20 therefore print at machine X110 and Y70.
    gcode = "\n".join([
        "M83",
        ";TYPE:Outer wall",
        "G1 X90 Y50 F6000",
        "G1 X100 Y50 E1",
        "G92 X0 Y0",
        "G1 X10 Y0 E1",
        "G1 X10 Y20 E1",
    ])
    hull = orca_adapter.gcode_printed_hull(gcode, half_line_width_mm=0.2)
    # X spans 90..110 and Y spans 50..70, plus 0.2 on each side.
    assert max(p[0] for p in hull) == pytest.approx(20.4, abs=0.01)
    assert max(p[1] for p in hull) == pytest.approx(20.4, abs=0.01)

    # A clockwise full circle (G2 back to its start) is counted whole.
    circle = "\n".join([
        "M83",
        ";TYPE:Outer wall",
        "G1 X70 Y55 F6000",
        "G2 X70 Y55 I5 J0 E1",
    ])
    hull = orca_adapter.gcode_printed_hull(circle, half_line_width_mm=0.2)
    assert max(p[0] for p in hull) == pytest.approx(10.4, abs=0.01)
    assert max(p[1] for p in hull) == pytest.approx(10.4, abs=0.01)


def test_loaded_filament_is_used_when_clear_and_default_when_unclear():
    templates = printers.get("flashforge.ad5x").templates_dir()
    cfg = {"printer": {"model": "flashforge.ad5x"}, "orca": {"templates": templates}}
    default_path = templates / "filament.json"
    default_mat = json.loads(default_path.read_text(encoding="utf-8"))["filament_type"][0]

    # Single active spool: unambiguous.
    res = orca_adapter.resolve_support_measurement_filament(
        cfg, state={"spool": {"material": "PETG"}, "temps_c": {"nozzle": 245}})
    assert res["source"] == "loaded"
    assert res["material"] == "PETG"
    assert res["profile"]["nozzle_temperature"] == ["245"]

    # Multiple slots all loaded with the same material: unambiguous.
    res = orca_adapter.resolve_support_measurement_filament(
        cfg, state={"filament_slots": {"1": {"material": "PETG"}, "2": {"material": "petg"}}})
    assert res["source"] == "loaded"
    assert res["material"] == "PETG"

    # Mixed slots, declared material picks one clearly.
    res = orca_adapter.resolve_support_measurement_filament(
        cfg,
        state={"filament_slots": {"1": {"material": "PLA"}, "2": {"material": "PETG"}}},
        declared_material="PETG",
    )
    assert res["source"] == "loaded"
    assert res["material"] == "PETG"

    # Unclear states fall back to the printer's default template.
    for unclear in (
        None,
        {},
        {"filament_slots": {"1": {"material": "PLA"}, "2": {"material": "PETG"}}},
    ):
        res = orca_adapter.resolve_support_measurement_filament(cfg, state=unclear)
        assert res["source"] == "printer_default"
        assert res["material"] == default_mat
        assert res["profile"] is None


def test_failed_slice_keeps_option_1_with_5mm_provisional_plan(tmp_path):
    paths, record = _sensitive_setup(tmp_path, include_option_2=True)

    def fail_measure(part, *, cfg, state, timeout):
        raise RuntimeError("orca exited 253")

    out = design_options.minimize(paths, record, cfg=_cfg(), review=_review_ok,
                                  measure_part=fail_measure)
    assert out["plan"]["chosen"] == 1
    assert out["plan"]["footprints"]["supports"] == "assumed"
    assert out["plan"]["footprints"]["support_fallback"] == "failed"
    assert out["plan"]["footprints"]["sliced"] is False
    assert out["plan"]["provisional"] is True
    assert len(out["plan"]["options"][0]["plates"]) == 2
    text = "\n".join(out["lines"])
    assert "Supports are counted as a fixed 5 mm around supported arm, not measured." in text
    assert "support slice failed" in text
    assert "Option 1 is kept" in text


def test_time_limit_keeps_option_1_with_5mm_provisional_plan(tmp_path):
    paths, record = _sensitive_setup(tmp_path, include_option_2=True)
    now = [0.0]

    def slow_measure(part, *, cfg, state, timeout):
        now[0] += design_options.TIME_LIMIT_S + 1.0
        return {"hull": _hull_rect(92, 150), "filament_source": "printer_default",
                "filament_material": "PLA"}

    out = design_options.minimize(paths, record, cfg=_cfg(), review=_review_ok,
                                  clock=lambda: now[0], measure_part=slow_measure)
    assert out["plan"]["chosen"] == 1
    assert out["plan"]["time_limit_reached"] is True
    assert out["plan"]["footprints"]["supports"] == "assumed"
    assert out["plan"]["footprints"]["support_fallback"] == "timeout"
    assert out["plan"]["footprints"]["sliced"] is False
    assert len(out["plan"]["options"][0]["plates"]) == 2
    text = "\n".join(out["lines"])
    assert "Supports are counted as a fixed 5 mm around supported arm, not measured." in text
    assert "time limit ran out" in text
    assert "Option 1 is kept" in text


def test_measurement_waiting_behind_another_slice_gives_up_at_limit_and_never_delays_it(
        design_env):
    """Hold owned_worker.SLICER with an active normal slice while a design measurement waits."""
    source = declare(
        multi([("supported arm", (92, 150, 15)), ("plain brace", (92, 150, 15)),
               ("joined frame", (192, 150, 15))],
              assembly=[(1, "translate=[0, 0, 0]"), (2, "translate=[92, 0, 0]"),
                        (3, "translate=[0, 0, 0]")]),
        "// Option 1: parts=[1, 2]; joints=1",
        "// Option 2: parts=[3]; joints=0",
        "// Print 1: supports=slicer",
        "// Print 2: supports=none",
        "// Print 3: supports=none",
    )
    active_started = threading.Event()
    release_active = threading.Event()
    normal_wait_done = threading.Event()
    called_slicer = []
    timings = {}

    def fake_measure(*args, **kwargs):
        called_slicer.append(args)
        return {"hull": _hull_rect(92, 150), "filament_source": "loaded",
                "filament_material": "PLA"}

    def run_busy_lane_check():
        async def scenario():
            loop = asyncio.get_running_loop()

            async def active_slice():
                async with owned_worker.SLICER.slot(speculative=False):
                    active_started.set()
                    await loop.run_in_executor(None, release_active.wait, 5.0)

            async def queued_normal_slice():
                await loop.run_in_executor(None, active_started.wait, 5.0)
                t0 = time.monotonic()
                async with owned_worker.SLICER.slot(speculative=False):
                    timings["normal_acquired_at"] = time.monotonic() - t0
                    normal_wait_done.set()

            holder = asyncio.create_task(active_slice())
            waiter = asyncio.create_task(queued_normal_slice())
            await loop.run_in_executor(None, active_started.wait, 5.0)

            t_meas = time.monotonic()
            with pytest.raises(owned_worker.WorkerTimeout):
                await intake_worker.run_support_measurement(
                    fake_measure, Path("dummy.stl"), limit_s=0.15)
            timings["measurement_elapsed"] = time.monotonic() - t_meas

            release_active.set()
            await asyncio.gather(holder, waiter)

        asyncio.run(scenario())

    run_busy_lane_check()
    assert not called_slicer
    assert normal_wait_done.is_set()
    assert timings["measurement_elapsed"] < 1.0
    assert timings["normal_acquired_at"] < 1.0

    # Through the real design handoff with a tight limit and a busy slicer lane,
    # Option 1 is kept with the 5 mm provisional plan.
    def timeout_on_lane(part_path, **kwargs):
        async def busy():
            async with owned_worker.SLICER.slot(speculative=False):
                await intake_worker.run_support_measurement(
                    fake_measure, part_path, limit_s=0.05)

        return asyncio.run(busy())

    with mock.patch.object(design_options, "TIME_LIMIT_S", 0.2), \
            mock.patch.object(orca_adapter, "measure_support_footprint",
                              side_effect=timeout_on_lane):
        run = slice_it(source)
    assert handed_names(run) == ["supported-arm.stl", "plain-brace.stl"]
    post = plan_post(run)
    assert "Option 1 is kept, as designed." in post
    assert "time limit ran out" in post
    assert "Supports are counted as a fixed 5 mm around supported arm, not measured." in post
    assert saved_plan(run)["footprints"]["support_fallback"] == "timeout"
    assert not called_slicer


def test_reply_names_measured_or_assumed_for_supports_and_prime_tower(tmp_path):
    # Case 1: supports measured, multi-color part reserves an assumed prime tower.
    # On 220x220 (edge=8, spacing=10, tower=45):
    # 0 mm: 16 + 65 + 10 + 65 + 10 + 45 = 211 <= 220 -> 1 plate (with tower).
    # 5 mm: 26 + 65 + 20 + 65 + 20 + 45 = 241 > 220 (and 26 + 130 + 20 + 45 = 221 > 220) -> 2 plates.
    specs = [
        ("color arm", (65, 130, 15), {"ox": 0.0}),
        ("color brace", (65, 130, 15), {"ox": 75.0}),
    ]
    design_opts = {
        "options": [{"number": 1, "parts": [1, 2], "joints": 1, "hardware": None}],
        "use": None,
        "print": {
            1: {"supports": "slicer", "colors": ["black", "white"]},
            2: {"supports": "none", "colors": ["black", "white"]},
        },
        "keep_clear": [], "requires": [],
    }
    paths, record = _part_record(tmp_path, specs, design_opts)
    out_measured = design_options.minimize(
        paths, record, cfg=_cfg(), review=_review_ok,
        measure_part=lambda part, **kw: {
            "hull": _hull_rect(65, 130),
            "filament_source": "printer_default",
            "filament_material": "PLA",
        },
    )
    text_measured = "\n".join(out_measured["lines"])
    assert "Support and brim room was measured" in text_measured
    assert "printer default PLA" in text_measured
    assert "Prime tower room is assumed (45 mm configured square" in text_measured
    assert out_measured["plan"]["footprints"]["prime_tower"] == "assumed"
    assert out_measured["plan"]["footprints"]["supports"] == "measured"

    # Case 2: supports assumed (0/5/15 agree), prime tower still assumed.
    specs_small = [
        ("small color arm", (30, 30, 15), {"ox": 0.0}),
        ("small color brace", (30, 30, 15), {"ox": 40.0}),
    ]
    paths_s, record_s = _part_record(tmp_path, specs_small, design_opts)
    out_assumed = design_options.minimize(paths_s, record_s, cfg=_cfg(), review=_review_ok)
    text_assumed = "\n".join(out_assumed["lines"])
    assert "Supports are counted as a fixed 5 mm around" in text_assumed
    assert "Prime tower room is assumed (45 mm configured square" in text_assumed
    assert out_assumed["plan"]["footprints"]["supports"] == "assumed"
    assert out_assumed["plan"]["footprints"]["prime_tower"] == "assumed"


def test_same_files_and_settings_give_the_same_plan(tmp_path):
    paths, record = _sensitive_setup(tmp_path, include_option_2=True)

    def measure(part, *, cfg, state, timeout):
        return {"hull": _hull_rect(94, 152), "filament_source": "loaded",
                "filament_material": "PLA"}

    first = design_options.minimize(paths, record, cfg=_cfg(), review=_review_ok,
                                    measure_part=measure)
    second = design_options.minimize(paths, record, cfg=_cfg(), review=_review_ok,
                                     measure_part=measure)
    assert first["plan"] == second["plan"]
    assert first["lines"] == second["lines"]


def test_support_measurement_is_registered_on_slicer_lane():
    entry = ("orca_adapter", "measure_support_footprint")
    assert entry in heavy_worker.ALLOWED
    assert entry in intake_worker._OFFLOAD
    assert entry in intake_worker._SLICER_STEPS
