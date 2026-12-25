"""Runtime path for non-ZMod printer families: intake -> slice -> print-now -> Moonraker start, offline.

With [printer] model = klipper.generic nothing on the path may touch the ZMod/AD5X machinery:
no START_PRINT/SET_EXTRUDER_SLOT/CHANGE_ZCOLOR/LOAD_ZOFFSET/M8xx, no display_off, no stock /detail.
"""
import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from print_handy import printers, settings
from print_handy.core import model_job, orca_adapter, printer_state
from print_handy.gcode import verify as gcode_verify
from print_handy.jobs import cli as jobs_cli
from print_handy.jobs import common as jobs_common
from print_handy.jobs import prompts as jobs_prompts
from print_handy.jobs import slice as jobs_slice
from print_handy.launch import gates as launch_gates
from print_handy.launch import print_now as launch_print_now
from print_handy.printers.base import MultiColorUnsupported
from tests.bound_names import patch_bound, setattr_bound

ZMOD_STEPS = re.compile(r"SET_EXTRUDER_SLOT|\bSTART_PRINT\b|CHANGE_ZCOLOR|SET_ZCOLOR|LOAD_ZOFFSET|\bM8\d\d\b|"
                        r"zmod|display_off|save_variables|Adventurer5M|8898|/detail|\bIFS\b", re.I)

GCODE = """; nozzle_diameter = 0.4
; filament_type = PLA
; first_layer_height = 0.2
; estimated printing time (normal mode) = 1h 2m 0s
; total filament used [g] = 12.3
PRINT_START BED=60 HOTEND=215
G90
;LAYER_CHANGE
;TYPE:Outer wall
;WIDTH:0.42
G1 X10 Y10 Z0.2 E1
;LAYER_CHANGE
;WIDTH:0.42
G1 X20 Y20 Z0.4 E2
PRINT_END
"""

STATE = {"moonraker_url": "http://printer.test:7125", "printer": "Test Klipper",
         "nozzle": {"diameter_mm": 0.4, "type": "brass"}, "temps_c": {"nozzle": 215, "bed": 60},
         "temperature_resolution": {"material": "PLA", "spoolman_id": 7},
         "spool": {"spoolman_id": 7, "name": "Black PLA", "material": "PLA"}}


def use_model(monkeypatch, family):
    data = settings.load(local=False, environ={"PRINT_HANDY__PRINTER__MODEL": family})
    adapter = printers.get(family, data)
    monkeypatch.setattr(printers, "current", lambda config=None: adapter)
    return adapter


class FakeMoonraker:
    """request_json stand-in that records every request and answers like an idle stock Klipper."""

    def __init__(self, print_state="standby"):
        self.requests = []
        self.print_state = print_state
        self.started = None

    def __call__(self, url, *, data=None, headers=None, timeout=25, moonraker_url=False):
        path = url.split("7125", 1)[1]
        self.requests.append({"path": path, "body": data})
        if path == "/printer/print/start":
            self.started = data["filename"]
            return {"result": "ok"}
        if path.startswith("/printer/objects/query"):
            state = "printing" if self.started else self.print_state
            return {"result": {"status": {
                "print_stats": {"state": state, "filename": self.started or ""},
                "webhooks": {"state": "ready"}, "idle_timeout": {"state": "Printing" if self.started else "Idle"},
                "virtual_sdcard": {"is_active": bool(self.started), "file_path": ""},
                "extruder": {"temperature": 25.0, "target": 0.0}, "heater_bed": {"temperature": 24.0, "target": 0.0}}}}
        return {"result": {}}


def upload_run(cmd, *args, **kwargs):
    uploads.append(cmd)
    return mock.Mock(returncode=0, stdout=json.dumps({"result": {"item": {"root": "gcodes", "path": cmd[3]}}}), stderr="")


uploads = []


@pytest.fixture
def rig(monkeypatch, tmp_path):
    uploads.clear()
    fake = FakeMoonraker()
    setattr_bound(monkeypatch, jobs_common, "request_json", fake)
    monkeypatch.setattr(printer_state, "load", lambda *_a, **_k: dict(STATE))
    monkeypatch.setattr(printer_state, "check",
                        lambda st=None, printer_id=None, adapter=None, *, live=True: (True, [], {}))
    monkeypatch.setattr(model_job.subprocess, "run", upload_run)
    setattr_bound(monkeypatch, launch_print_now, "record_start", lambda *a, **k: str(tmp_path / "note.md"))
    monkeypatch.setattr(model_job.time, "sleep", lambda s: None)
    gcode = tmp_path / "plate_1.gcode"
    gcode.write_text(GCODE)
    return fake, gcode


def write_job(tmp_path, gcode, **extra):
    job = {"title": "Cube", "model_id": "m1", "gcode": str(gcode), **extra}
    path = tmp_path / "JOB.json"
    path.write_text(json.dumps(job))
    return path


def test_generic_print_now_runs_no_zmod_step(monkeypatch, rig, tmp_path):
    adapter = use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    out = launch_print_now.print_now(write_job(tmp_path, gcode, printer_model="klipper.generic"))
    assert out["started"] is True
    starts = [r for r in fake.requests if r["path"] == "/printer/print/start"]
    assert [r["body"]["filename"] for r in starts] == [fake.started]
    assert adapter.moonraker_start_commands(fake.started)[0]["body"] == starts[0]["body"]
    assert len(uploads) == 1
    for request in fake.requests:
        assert not ZMOD_STEPS.search(json.dumps(request)), request
    assert not ZMOD_STEPS.search(gcode.read_text())
    assert "Calibration:" not in out["details"]
    assert "Test Klipper" in out["details"]


FINISHED = {"state": "complete", "filename": "cube.gcode", "total_duration": 612.0}


@pytest.mark.parametrize("during_upload, refusal", [
    ({"state": "complete", "filename": "other.gcode", "total_duration": 60.0}, "last job changed"),
    ({"state": "complete", "filename": "cube.gcode", "total_duration": 598.0}, "last job changed"),
    ({"state": "printing", "filename": "other.gcode", "total_duration": 5.0}, "busy"),
    (None, None),
])
def test_a_job_run_during_the_upload_refuses_the_start(monkeypatch, rig, tmp_path, during_upload, refusal):
    """The bed was confirmed clear before the upload. A job run from the printer's screen while the
    file uploads leaves a part behind, even when it has already ended and the printer is idle again."""
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    shown = dict(FINISHED)

    def moonraker(url, **kwargs):
        reply = fake(url, **kwargs)
        if "/printer/objects/query" in url and not fake.started:
            reply["result"]["status"]["print_stats"] = dict(shown)
        return reply

    def upload(cmd, *args, **kwargs):
        shown.update(during_upload or {})
        return upload_run(cmd, *args, **kwargs)
    setattr_bound(monkeypatch, jobs_common, "request_json", moonraker)
    monkeypatch.setattr(model_job.subprocess, "run", upload)
    path = write_job(tmp_path, gcode, printer_model="klipper.generic")
    if refusal is None:
        assert launch_print_now.print_now(path)["started"] is True
        return
    with pytest.raises(SystemExit, match=f"REFUSED: .*{refusal}.*othing started"):
        launch_print_now.print_now(path)
    assert len(uploads) == 1
    assert not [r for r in fake.requests if r["path"] == "/printer/print/start"]
    assert not json.loads(path.read_text()).get("approvals")  # the approval was not used up


def test_a_job_run_after_the_upload_check_leaves_no_start_announced(monkeypatch, rig, tmp_path):
    """The printer changes between the two checks: the display and job card must not show a start."""
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    shown = dict(FINISHED)

    def moonraker(url, **kwargs):
        reply = fake(url, **kwargs)
        if "/printer/objects/query" in url and not fake.started:
            reply["result"]["status"]["print_stats"] = dict(shown)
        return reply
    announce, card, estimate = mock.Mock(), mock.Mock(), mock.Mock()
    setattr_bound(monkeypatch, jobs_common, "request_json", moonraker)
    # Runs right after the first check.
    monkeypatch.setattr(launch_print_now, "_claim_start_quietly",
                        lambda *a, **k: shown.update(filename="other.gcode", total_duration=60.0))
    monkeypatch.setattr(launch_print_now, "_announce_print_name", announce)
    monkeypatch.setattr(launch_print_now, "_publish_job_card", card)
    monkeypatch.setattr(launch_print_now, "_publish_cost_estimate_in_background", estimate)
    path = write_job(tmp_path, gcode, printer_model="klipper.generic")
    with pytest.raises(SystemExit, match="REFUSED: .*last job changed.*othing started"):
        launch_print_now.print_now(path)
    assert shown["filename"] == "other.gcode" and len(uploads) == 1
    assert not [r for r in fake.requests if r["path"] == "/printer/print/start"]
    for effect in (announce, card, estimate):
        effect.assert_not_called()


@pytest.mark.parametrize("before", [{}, None])
def test_an_empty_job_read_before_the_upload_does_not_skip_the_check(before):
    """A printer that named no last job before the upload still must not have run one during it."""
    ran = {"state": "complete", "filename": "other.gcode", "total_duration": 60.0}
    with pytest.raises(SystemExit, match="REFUSED: .*last job changed.*othing started"):
        launch_print_now._require_same_idle_job(lambda: ran, before)
    launch_print_now._require_same_idle_job(lambda: before, before)  # nothing ran: no refusal


def test_generic_readiness_comes_from_the_adapter(monkeypatch, rig, tmp_path):
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    fake.print_state = "printing"
    with patch_bound(launch_gates, "_printer_phase", return_value=("standby", "", "Ready")):
        with pytest.raises(SystemExit, match=r"REFUSED: .*Generic Klipper readiness unavailable.*busy \(printing\).*Nothing uploaded"):
            launch_print_now.print_now(gcode)
    assert not uploads
    assert not [r for r in fake.requests if r["path"] == "/printer/print/start"]


def test_generic_refuses_multicolor_gcode_cleanly(monkeypatch, rig, tmp_path):
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    gcode.write_text(GCODE + "T1\nG1 X5\n")
    with pytest.raises(SystemExit, match=r"REFUSED: .*single extruder.*Nothing uploaded or started"):
        launch_print_now.print_now(gcode)
    assert not uploads


def test_generic_verify_gcode_needs_its_own_start_macro(monkeypatch, rig):
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    assert gcode_verify.verify_gcode(gcode) is True
    gcode.write_text(GCODE.replace("PRINT_START BED=60", "PRINT_START BED=70"))
    with pytest.raises(RuntimeError, match="missing PRINT_START matching bed 60"):
        gcode_verify.verify_gcode(gcode)
    assert not [r for r in fake.requests if ZMOD_STEPS.search(json.dumps(r))]


def test_generic_verify_gcode_reads_a_quoted_material(monkeypatch, rig):
    # Orca quotes a material with a space. Unquoted, \"Silk PLA\" is family PLA and
    # matches the loaded PLA spool; read raw it was \"SILKPLA and refused (2026-10-30).
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    gcode.write_text(GCODE.replace("; filament_type = PLA", '; filament_type = "Silk PLA"'))
    assert gcode_verify.verify_gcode(gcode) is True
    gcode.write_text(GCODE.replace("; filament_type = PLA", '; filament_type = "Silk PETG"'))
    with pytest.raises(RuntimeError, match="G-code filament_type"):
        gcode_verify.verify_gcode(gcode)


# A job sliced by the Sovol Zero profiles (issue #612, rpcyan586/svzero-profiles):
# a bare START_PRINT whose temperatures ride on the heater lines, END_PRINT at
# the tail. The stock variant is what the same profiles emit on stock firmware
# (the pack-only calls are unknown commands there and Klipper steps over them);
# the pack variant adds the chamber/clean/cooldown calls the macro pack defines.
SVZERO_HEADER = """; nozzle_diameter = 0.4
; filament_type = PLA
; first_layer_height = 0.2
; estimated printing time (normal mode) = 1h 2m 0s
; total filament used [g] = 12.3
"""

SVZERO_BODY = """G90
;LAYER_CHANGE
;TYPE:Outer wall
;WIDTH:0.42
G1 X10 Y10 Z0.2 E1
;LAYER_CHANGE
;WIDTH:0.42
G1 X20 Y20 Z0.4 E2
END_PRINT
"""

SVZERO_STOCK = SVZERO_HEADER + """SVZERO_REQUIRE VERSION=2.1.2 MODE=standard
_PREFLIGHT
M140 S60
M190 S60
START_PRINT
M104 S215
M109 S215
PURGE_LINE VOL_MAX=12 FIL_D=1.75 NOZZLE=0.4 CLEAR=8
""" + SVZERO_BODY

SVZERO_PACK = SVZERO_HEADER + """SVZERO_REQUIRE VERSION=2.1.2 MODE=standard
_PREFLIGHT
M140 S60
M141 S32
SET_CLEAN_TEMP MATERIAL=PLA
COOLDOWN_ARM MATERIAL=PLA
M190 S60
START_PRINT
SVZERO_NOZZLE_GROWTH TEMP=215
M104 S215
M109 S215
PURGE_LINE VOL_MAX=12 FIL_D=1.75 NOZZLE=0.4 CLEAR=8
""" + SVZERO_BODY


@pytest.mark.parametrize("text", [SVZERO_STOCK, SVZERO_PACK],
                         ids=["stock-firmware", "macro-pack"])
def test_generic_verify_gcode_accepts_a_sovol_style_start(monkeypatch, rig, text):
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    gcode.write_text(text)
    assert gcode_verify.verify_gcode(gcode) is True


def test_generic_verify_gcode_refuses_a_sovol_style_start_with_wrong_heaters(monkeypatch, rig):
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    gcode.write_text(SVZERO_STOCK.replace("M109 S215", "M109 S200"))
    with pytest.raises(RuntimeError, match=r"missing PRINT_START matching bed 60.*accepted starts"):
        gcode_verify.verify_gcode(gcode)


def test_sovol_style_start_arguments_are_the_contract_when_present():
    # With BED_TEMP/EXTRUDER_TEMP arguments the arguments decide, in both
    # directions: heater lines cannot rescue a wrong-argument start.
    heaters = "M190 S60\nM109 S215\n"
    assert gcode_verify.sovol_style_start_matches(
        "START_PRINT BED_TEMP=60 EXTRUDER_TEMP=215\n" + heaters, 60, 215)
    assert not gcode_verify.sovol_style_start_matches(
        "START_PRINT BED_TEMP=70 EXTRUDER_TEMP=215\n" + heaters, 60, 215)
    assert gcode_verify.sovol_style_start_matches("START_PRINT\n" + heaters, 60, 215)
    assert not gcode_verify.sovol_style_start_matches("START_PRINT\nM190 S60\n", 60, 215)
    assert not gcode_verify.sovol_style_start_matches("START_PRINT_EXTRA\n" + heaters, 60, 215)
    assert not gcode_verify.sovol_style_start_matches(heaters, 60, 215)


@pytest.mark.parametrize("configured,recorded", [("klipper.generic", "flashforge.ad5x"),
                                                 ("flashforge.ad5x", "klipper.generic"),
                                                 ("sovol.sv06", "klipper.generic")])
def test_model_mismatch_refuses_before_upload(monkeypatch, rig, tmp_path, configured, recorded):
    use_model(monkeypatch, configured)
    fake, gcode = rig
    extra = {"printer_model": recorded} if recorded else {}
    with pytest.raises(SystemExit, match=r"REFUSED: this job was prepared for .*configured printer model is "
                                         + configured + r".*nothing uploaded"):
        launch_print_now.print_now(write_job(tmp_path, gcode, **extra))
    assert not uploads and not fake.requests


@pytest.mark.parametrize("job", [{"title": "old"}, None, {"printer_family": "flashforge_zmod"},
                                 {"printer_model": ""}])
def test_job_without_a_printer_model_is_refused_by_name(monkeypatch, job):
    # No default model is assumed (#1817): not the AD5X, and not 2.0.2/2.0.3's printer_family.
    with pytest.raises(printers.JobModelMismatch, match="records no printer model; prepare it again"):
        printers.job_model(job)
    use_model(monkeypatch, "flashforge.ad5x")
    with pytest.raises(printers.JobModelMismatch, match="records no printer model"):
        printers.check_job_model(job)
    assert printers.job_model({"printer_model": "sovol.sv06", "printer_family": "flashforge_zmod"}) == "sovol.sv06"


def test_print_now_refuses_a_job_without_a_printer_model_by_name(monkeypatch, rig, tmp_path):
    use_model(monkeypatch, "flashforge.ad5x")
    fake, gcode = rig
    with pytest.raises(SystemExit, match=r"REFUSED: this job records no printer model; prepare it again"):
        launch_print_now.print_now(write_job(tmp_path, gcode))
    assert not fake.requests


def test_printer_override_is_recorded_on_the_job(monkeypatch, tmp_path):
    use_model(monkeypatch, "flashforge.ad5x")
    job = write_job(tmp_path, tmp_path / "x.gcode")
    argv = ["model_job.py", "slice", str(job), "--approved", "--printer", "sovol.sv06"]
    with mock.patch.object(sys, "argv", argv), \
         mock.patch.object(model_job.printer_state, "load", return_value=dict(STATE)), \
         patch_bound(jobs_prompts, "intake_color_choices", return_value=True), \
         patch_bound(jobs_slice, "slice_job", return_value="x.gcode") as sliced:
        jobs_cli.main()
    assert json.loads(job.read_text())["printer_model"] == "sovol.sv06"
    sliced.assert_called_once()
    with mock.patch.object(sys, "argv", argv[:-1] + ["prusa"]), pytest.raises(SystemExit) as bad:
        jobs_cli.main()
    assert bad.value.code == 2


def stl(path):
    path.write_text("solid x\nendsolid x\n")
    return path


def slice_job_rig(monkeypatch, tmp_path, family):
    use_model(monkeypatch, family)
    src = stl(tmp_path / "cube.stl")
    job = write_job(tmp_path, tmp_path / "none.gcode", downloaded_file=str(src),
                    audit={"plates": 1, "size_x": "20", "size_y": "20", "size_z": "20"})
    state = dict(STATE, bed_mm=[220, 220], max_print_height_mm=250)
    out = tmp_path / "sliced" / "plate_1.gcode"
    out.parent.mkdir()
    out.write_text(GCODE)
    monkeypatch.setattr(printer_state, "load", lambda *_a, **_k: dict(state))
    return job, out


def test_generic_slice_records_model_and_skips_zmod_finalize(monkeypatch, tmp_path):
    job, out = slice_job_rig(monkeypatch, tmp_path, "klipper.generic")
    forbid = mock.Mock(side_effect=AssertionError("ZMod finalization ran"))
    with mock.patch("print_handy.printers.flashforge.zmod.multicolor_contract.finalize", forbid), \
         mock.patch("print_handy.printers.flashforge.zmod.finalize", forbid), \
         mock.patch.object(orca_adapter, "slice_model", return_value=(out, {}, [])) as sliced, \
         patch_bound(gcode_verify, "verify_gcode") as verify:
        assert jobs_slice.slice_job(job) == out
    recorded = json.loads(job.read_text())
    assert recorded["printer_model"] == "klipper.generic"
    assert "filament_slot" not in sliced.call_args.kwargs
    verify.assert_called_once_with(out)
    forbid.assert_not_called()


def test_generic_slice_refuses_multicolor_source(monkeypatch, tmp_path):
    job, out = slice_job_rig(monkeypatch, tmp_path, "klipper.generic")
    manifest = {"requires_choices": True, "source_sha256": "abc"}
    with mock.patch("print_handy.core.source_colors.inventory", return_value=manifest), \
         mock.patch.object(orca_adapter, "slice_model") as sliced:
        with pytest.raises(MultiColorUnsupported, match="single extruder"):
            jobs_slice.slice_job(job)
        sliced.assert_not_called()
    with mock.patch("print_handy.core.source_colors.inventory", return_value=manifest):
        with pytest.raises(MultiColorUnsupported, match="single extruder"):
            jobs_prompts.intake_color_choices(job, dict(STATE))
    argv = ["model_job.py", "slice", str(job), "--approved"]
    with mock.patch.object(sys, "argv", argv), \
         patch_bound(jobs_prompts, "intake_color_choices", side_effect=MultiColorUnsupported("one extruder only")):
        with pytest.raises(SystemExit, match="REFUSED: one extruder only"):
            jobs_cli.main()


def test_u1_saved_full_size_split_is_explained_without_retry(monkeypatch, tmp_path):
    from print_handy.core import slice_failure, worker_errors

    job, _ = slice_job_rig(monkeypatch, tmp_path, "snapmaker.u1")
    saved = json.loads(job.read_text())
    saved["full_size_split_plan"] = {"plates": [["build:0"], ["build:1"]]}
    job.write_text(json.dumps(saved))
    with mock.patch.object(orca_adapter, "slice_model") as sliced:
        with pytest.raises(RuntimeError) as exc:
            jobs_slice.slice_job(job)
        sliced.assert_not_called()
    remote = worker_errors.decode(json.loads(json.dumps(worker_errors.encode(exc.value))))
    explanation = slice_failure.explain(remote)
    assert not explanation.retryable
    assert "Snapmaker U1" in explanation.plain and "split" in explanation.plain
    assert "single extruder" not in str(remote)
    assert "one plate" in explanation.next_step


def test_saved_split_stays_refused_for_a_height_color_source(monkeypatch, tmp_path):
    """A height-color source does not reopen a saved full-size split.

    layered_single is false when the plan is set, which is the same exclusion
    the previous capability guard used. The refusal stays the non-retryable
    split explanation, not the multicolor retry.
    """
    from print_handy.core import slice_failure, source_colors, worker_errors

    job, _ = slice_job_rig(monkeypatch, tmp_path, "snapmaker.u1")
    saved = json.loads(job.read_text())
    saved["full_size_split_plan"] = {"plates": [["build:0"], ["build:1"]]}
    saved["color_decisions"] = {"mode": "single_color"}
    job.write_text(json.dumps(saved))
    manifest = {
        "requires_choices": False, "source_sha256": "abc", "painted": False,
        "layer_changes": [{"top_z": 1.0, "source_extruder": 1}],
        "parts": [{"source_extruder": 1}],
    }
    with mock.patch.object(source_colors, "inventory", return_value=manifest), \
         mock.patch.object(orca_adapter, "slice_model") as sliced:
        with pytest.raises(RuntimeError) as exc:
            jobs_slice.slice_job(job)
        sliced.assert_not_called()
    remote = worker_errors.decode(json.loads(json.dumps(worker_errors.encode(exc.value))))
    explanation = slice_failure.explain(remote)
    assert not explanation.retryable
    assert "split" in explanation.plain
    assert "single extruder" not in str(remote)


def test_generic_height_color_single_color_still_slices(monkeypatch, tmp_path):
    """The height-color exemption still reaches the slicer when no split plan is saved."""
    from print_handy.core import source_colors

    job, out = slice_job_rig(monkeypatch, tmp_path, "klipper.generic")
    src = Path(json.loads(job.read_text())["downloaded_file"])
    preview = source_colors.inventory(src)
    saved = json.loads(job.read_text())
    saved["color_decisions"] = {
        "mode": "single_color", "source_sha256": preview["source_sha256"],
        "height_colors": "one_color",
        "selection": {"slot": 1, "color": "Black PLA", "material": "PLA", "spoolman_id": 7},
    }
    job.write_text(json.dumps(saved))
    state = dict(STATE, bed_mm=[220, 220], max_print_height_mm=250, filament_slots={
        "1": {"spoolman_id": 7, "material": "PLA", "color": "Black PLA", "physical_color_verified": True},
    })
    monkeypatch.setattr(printer_state, "load", lambda *_a, **_k: dict(state))
    real = source_colors.inventory

    def inventory(path, *args, **kwargs):
        manifest = real(path, *args, **kwargs)
        manifest["layer_changes"] = [{"top_z": 1.0, "source_extruder": 1}]
        manifest["painted"] = False
        return manifest

    with mock.patch.object(source_colors, "inventory", inventory), \
         mock.patch.object(orca_adapter, "slice_model", return_value=(out, {}, [])) as sliced, \
         patch_bound(gcode_verify, "verify_gcode"):
        assert jobs_slice.slice_job(job) == out
    sliced.assert_called_once()


def test_orca_adapter_skips_zmod_md5_for_generic(monkeypatch):
    adapter = use_model(monkeypatch, "klipper.generic")
    assert adapter.has_native_screen is False
    assert printers.get("flashforge.ad5x").has_native_screen is True


def test_listener_skips_screen_machinery_for_generic(monkeypatch):
    from print_handy.runtime import moonraker_event_listener as listener
    use_model(monkeypatch, "klipper.generic")
    boom = mock.AsyncMock(side_effect=AssertionError("stock detail read"))
    obj = listener.Listener()
    with mock.patch.object(listener.Listener, "read_slots", boom):
        asyncio.run(obj.poll_native_presence())
        assert asyncio.run(obj.classify_runout()) == (False, None)
    assert obj.start_screen_cancel_reboot("test") is False
    boom.assert_not_called()


def test_printer_state_check_skips_calibration_authority_for_generic(monkeypatch):
    use_model(monkeypatch, "klipper.generic")
    urls = []

    def get(url, data=None, method=None, timeout=6):
        urls.append(url)
        if "configfile" in url:
            return {"result": {"status": {"configfile": {"settings": {"extruder": {"nozzle_diameter": "0.4"}}}}}}
        if "spool_id" in url:
            return {"result": {"spool_id": 7}}
        return {"id": 7, "filament": {"name": "Black PLA", "material": "PLA"}}

    with mock.patch.object(printer_state, "_get", get):
        ok, problems, _ = printer_state.check(dict(STATE, spoolman_url="http://spoolman.test", spool=dict(STATE["spool"])))
    assert ok, problems
    assert not [u for u in urls if "save_variables" in u or "Adventurer5M" in u]


def use_generic_with_end_macro(monkeypatch, macro):
    data = settings.load(local=False, environ={
        "PRINT_HANDY__PRINTER__MODEL": "klipper.generic",
        "PRINT_HANDY__PRINTER__END_MACRO": macro})
    adapter = printers.get("klipper.generic", data)
    monkeypatch.setattr(printers, "current", lambda config=None: adapter)
    return adapter


def test_generic_verify_gcode_requires_the_configured_end_macro(monkeypatch, rig):
    # P2-13: with a customized [printer] end_macro, a file ending in the stock
    # PRINT_END no longer passes; only the configured macro is a safe end.
    use_generic_with_end_macro(monkeypatch, "END_MY_PRINT")
    fake, gcode = rig
    with pytest.raises(RuntimeError, match="missing END_MY_PRINT"):
        gcode_verify.verify_gcode(gcode)
    gcode.write_text(GCODE.replace("PRINT_END", "END_MY_PRINT"))
    assert gcode_verify.verify_gcode(gcode) is True


def test_generic_verify_gcode_default_end_macro_keeps_standard_ends(monkeypatch, rig):
    # No customization: the standard PRINT_END/END_PRINT acceptance is unchanged
    # (foreign-sliced files such as the Sovol Zero pack end in END_PRINT).
    use_model(monkeypatch, "klipper.generic")
    fake, gcode = rig
    assert gcode_verify.verify_gcode(gcode) is True
    gcode.write_text(GCODE.replace("PRINT_END", "END_PRINT"))
    assert gcode_verify.verify_gcode(gcode) is True
