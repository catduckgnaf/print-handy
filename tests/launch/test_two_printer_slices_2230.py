"""#2230 P25 / P27: the same model for a U1 and an AD5X stays two jobs, and a change to one printer
outdates only that printer's slice.

slice_job and print_now are the production code; the slicer program and both printers' transport are
simulated (tests/two_printers.py). No printer is contacted.
"""
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from print_handy.core import orca_adapter, printer_state
from print_handy.gcode.artifact import file_sha256
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import store as jobs_store
from print_handy.printers import get as get_adapter
from tests.two_printers import AD5X, MODELS, PRINTERS, U1, WAIT_S, Shop, other

both_printers = pytest.mark.parametrize("printer", PRINTERS)


@pytest.fixture
def shop(tmp_path):
    with Shop(tmp_path / "shop").open() as opened:
        yield opened


def _job(path):
    return json.loads(Path(path).read_text())


def _slice_together(shop, paths):
    """slice_job on every path at once: no slicer run ends before all of them have begun."""
    slicing = threading.Barrier(len(paths))
    shop.on_slice = lambda printer: slicing.wait(WAIT_S)
    try:
        with ThreadPoolExecutor(len(paths)) as pool:
            return [str(out) for out in pool.map(jobs_slice.slice_job, paths, timeout=WAIT_S)]
    finally:
        shop.on_slice = lambda printer: None


def test_the_same_file_sliced_for_both_printers_at_once_stays_two_jobs(shop):
    paths = {printer: shop.take_in(printer) for printer in PRINTERS}
    outputs = dict(zip(PRINTERS, _slice_together(shop, list(paths.values())), strict=True))
    jobs = {printer: _job(path) for printer, path in paths.items()}
    assert Path(jobs[AD5X]["downloaded_file"]).name == Path(jobs[U1]["downloaded_file"]).name
    assert file_sha256(jobs[AD5X]["downloaded_file"]) == file_sha256(jobs[U1]["downloaded_file"])
    for printer, path in paths.items():
        job = jobs[printer]
        assert Path(job["gcode"]) == Path(outputs[printer]) and path.parent in Path(outputs[printer]).parents
        assert all(path.parent in Path(config).parents for config in job["slice_config"])
        assert (job["printer_id"], job["slice_recipe"]["recipe"]["printer_model"]) == (printer, MODELS[printer])
        assert job["artifact_binding"]["gcode_sha256"] == file_sha256(job["gcode"])
        assert jobs_store.unverified_artifact(job) is None
        text = Path(job["gcode"]).read_text()
        assert ("PRINT_START\n" in text) == (printer == U1) and ("START_PRINT" in text) == (printer == AD5X)
        spool = printer_state.load(printer)["filament_slots"]["2"]["spoolman_id"]
        assert job["filament_selection"]["spoolman_id"] == spool
    keys = [(job["slice_recipe"]["sha256"], jobs_store.remote_name(job["gcode"], file_sha256(job["gcode"]), job))
            for job in jobs.values()]
    assert len({key for key, _name in keys}) == len({name for _key, name in keys}) == 2


@both_printers
def test_the_same_file_sent_twice_to_one_printer_at_once_stays_two_jobs(shop, printer):
    paths = [shop.take_in(printer), shop.take_in(printer)]
    outputs = _slice_together(shop, paths)
    first, second = (_job(path) for path in paths)
    assert first["intake_id"] != second["intake_id"] and paths[0].parent != paths[1].parent
    assert len(set(outputs)) == 2 and [first["gcode"], second["gcode"]] == outputs
    # One recipe is right: nothing that decides the file differs. The files are still each job's own.
    assert first["slice_recipe"]["sha256"] == second["slice_recipe"]["sha256"]
    Path(first["gcode"]).write_text("; damaged\n")
    assert jobs_store.unverified_artifact(_job(paths[0])) is not None
    assert jobs_store.unverified_artifact(_job(paths[1])) is None


# ---------------------------------------------------------------- P27: what a change outdates

def _nozzle(_monkeypatch, _tmp_path, printer):
    printer_state.update(lambda state: state["nozzle"].update(type="hardened_steel"), printer)


def _spool(_monkeypatch, _tmp_path, printer):
    printer_state.update(lambda state: state["filament_slots"]["3"].update(material="PETG"), printer)


def _profile(monkeypatch, tmp_path, printer):
    """The printer's process profile is edited; the other printer's is another file."""
    adapter = get_adapter(MODELS[printer])
    shipped = Path(orca_adapter.TEMPLATES) if printer == AD5X else Path(adapter.templates_dir())
    edited = tmp_path / "edited-profiles"
    shutil.copytree(shipped, edited)
    process = json.loads((edited / "process.json").read_text())
    (edited / "process.json").write_text(json.dumps({**process, "sparse_infill_density": "33%"}))
    if printer == AD5X:
        monkeypatch.setattr(orca_adapter, "TEMPLATES", edited)
    else:
        monkeypatch.setattr(type(adapter), "templates_dir", lambda self: edited)


@both_printers
@pytest.mark.parametrize("change", [_nozzle, _spool, _profile], ids=["nozzle", "spool", "profile"])
def test_a_change_to_one_printer_outdates_only_its_own_slice(shop, monkeypatch, tmp_path, printer, change):
    changed, untouched = shop.sliced(printer), shop.sliced(other(printer))
    kept = _job(untouched)
    change(monkeypatch, tmp_path, printer)
    asked = len(shop.printers.asked(printer))
    with pytest.raises(RuntimeError, match="reslice before launch"):
        shop.start(changed)
    assert len(shop.printers.asked(printer)) == asked and shop.printers.sent == []
    assert shop.start(untouched)["started"] is True
    assert _job(untouched)["slice_recipe"] == kept["slice_recipe"] and _job(untouched)["gcode"] == kept["gcode"]
    before = _job(changed)["slice_recipe"]["sha256"]
    jobs_slice.slice_job(changed)
    assert _job(changed)["slice_recipe"]["sha256"] != before
    assert shop.start(changed)["started"] is True


@both_printers
def test_a_change_on_the_other_printer_during_a_slice_does_not_disturb_it(shop, printer):
    path = shop.take_in(printer)

    def change(_printer):
        printer_state.update(lambda state: state["nozzle"].update(type="hardened_steel"), other(printer))
    shop.on_slice = change
    jobs_slice.slice_job(path)
    assert _job(path)["gcode_verified"] is True
    assert shop.start(path)["started"] is True
