"""#2230 P21 / P22 and P26: starts on a U1 and an AD5X in one install never cross over.

Every file is sliced by slice_job and started by print_now, with both printers simulated at their
transport (tests/two_printers.py). The transport itself checks, at every upload and start, that the
printer reached is the one whose control lock is held and whose settings the start runs with.
Threads meet at barriers and events; no test sleeps to line them up. No printer is contacted.
"""
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from print_handy import settings
from print_handy.core import control_lock, launch_state
from print_handy.gcode.artifact import file_sha256
from print_handy.jobs import slice as jobs_slice
from tests.two_printers import AD5X, MODELS, PRINTERS, U1, WAIT_S, Shop, other

both_printers = pytest.mark.parametrize("printer", PRINTERS)
IN_FLIGHT = "another printer control action (purge, slot load or nozzle change) is in flight for this printer"


@pytest.fixture
def shop(tmp_path):
    with Shop(tmp_path / "shop").open() as opened:
        yield opened


@pytest.fixture
def pool():
    with ThreadPoolExecutor(4) as threads:
        yield threads


def _started(outcome):
    return isinstance(outcome, dict) and outcome.get("started") is True


def _sent(shop, printer):
    return [what for where, what, _name in shop.printers.sent if where == printer]


def _approvals_used(printer, path):
    job = json.loads(path.read_text())
    with launch_state.transaction(printer) as con:
        return len(launch_state.consumed(con, str(path.resolve()), file_sha256(job["gcode"])))


class Hold:
    """Stops one printer at a hook (an upload, a slice) until the test lets it go on."""

    def __init__(self, printer):
        self.printer, self.reached, self.release = printer, threading.Event(), threading.Event()

    def __call__(self, printer):
        if printer == self.printer:
            self.reached.set()
            assert self.release.wait(WAIT_S), f"{printer} was never let go on"


# ---------------------------------------------------------------- P26: two printers, two starts

def test_both_printers_launch_at_the_same_moment(shop, pool):
    """Neither upload ends before the other has begun, so one start waiting for the other would hang."""
    jobs = {printer: shop.sliced(printer) for printer in PRINTERS}
    uploading = threading.Barrier(2)
    shop.printers.on_upload = lambda printer: uploading.wait(WAIT_S)
    starts = {printer: pool.submit(shop.start, path) for printer, path in jobs.items()}
    for printer, path in jobs.items():
        assert _started(starts[printer].result(WAIT_S)), starts[printer].result()
        assert _sent(shop, printer) == ["upload", "start"]
        (name,) = shop.printers.printing(printer)
        assert file_sha256(json.loads(path.read_text())["gcode"]) in name
        assert (_approvals_used(printer, path), _approvals_used(other(printer), path)) == (1, 0)


@both_printers
def test_competing_starts_serialize_on_one_printer_only(shop, pool, printer):
    first, second, elsewhere = shop.sliced(printer), shop.sliced(printer), shop.sliced(other(printer))
    hold = shop.printers.on_upload = Hold(printer)
    running = pool.submit(shop.start, first)
    try:
        assert hold.reached.wait(WAIT_S)
        asked = len(shop.printers.asked(printer))
        refused = shop.start(second)
        assert IN_FLIGHT in refused and "Nothing uploaded or started" in refused
        assert len(shop.printers.asked(printer)) == asked, "the refused start still reached the printer"
        assert _started(shop.start(elsewhere)), "the other printer waited for this one"
    finally:
        hold.release.set()
    assert _started(running.result(WAIT_S))
    assert "printer is busy" in shop.start(second)  # refused now because the first is printing
    assert _sent(shop, printer) == _sent(shop, other(printer)) == ["upload", "start"]
    assert _approvals_used(printer, second) == 0


@both_printers
def test_starts_pressed_together_start_each_printer_once(shop, pool, printer):
    jobs = [shop.sliced(printer), shop.sliced(printer), shop.sliced(other(printer))]
    pressed = threading.Barrier(len(jobs))

    def press(path):
        pressed.wait(WAIT_S)
        return shop.start(path)
    *same, elsewhere = pool.map(press, jobs, timeout=WAIT_S)
    assert sorted(_started(outcome) for outcome in same) == [False, True], same
    assert next(outcome for outcome in same if not _started(outcome)).startswith("REFUSED: ")
    assert _started(elsewhere), elsewhere
    assert _sent(shop, printer) == _sent(shop, other(printer)) == ["upload", "start"]


HOLD_LOCK = """
import sys
from pathlib import Path
from print_handy.core import control_lock
lock = control_lock.control_lock(sys.argv[1], state_dir=Path(sys.argv[2]))
assert lock.acquire(blocking=False)
print("held", flush=True)
sys.stdin.read()
"""


@both_printers
def test_a_control_action_in_another_process_blocks_its_own_printer_only(shop, printer):
    """A purge, slot load or another bot holds the lock from its own process."""
    path, elsewhere = shop.sliced(printer), shop.sliced(other(printer))
    state = control_lock.control_lock(printer).path().parents[2]
    asked = len(shop.printers.requests)
    with subprocess.Popen([sys.executable, "-c", HOLD_LOCK, printer, str(state)], cwd=settings.ROOT, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as holder:
        try:
            assert holder.stdout.readline().strip() == "held"
            assert IN_FLIGHT in shop.start(path)
            assert len(shop.printers.requests) == asked, "refused before any printer is read"
            assert _started(shop.start(elsewhere))
        finally:
            holder.stdin.close()
            holder.wait(WAIT_S)
    assert _started(shop.start(path))


@both_printers
def test_one_printer_slices_while_the_other_starts_and_prints(shop, pool, printer):
    waiting = shop.sliced(other(printer))
    path = shop.take_in(printer)
    hold = shop.on_slice = Hold(printer)
    asked = len(shop.printers.asked(printer))
    slicing = pool.submit(jobs_slice.slice_job, path)
    try:
        assert hold.reached.wait(WAIT_S)
        assert _started(shop.start(waiting)), "the other printer waited for a slice"
        assert shop.printers.printing(other(printer)) and not slicing.done()
    finally:
        hold.release.set()
    slicing.result(WAIT_S)
    job = json.loads(path.read_text())
    assert job["gcode_verified"] is True and job["printer_model"] == MODELS[printer]
    assert _sent(shop, printer) == [], "slicing sent something to a printer"
    assert all(method == "GET" for method, _url in shop.printers.asked(printer)[asked:])
    assert _started(shop.start(path))  # and now both are printing
    assert shop.printers.printing(AD5X) and shop.printers.printing(U1)


# ---------------------------------------------------------------- P21 / P22: no fallback, no wrong printer

@both_printers
def test_an_unavailable_printer_never_falls_back_to_the_other(tmp_path, printer):
    with Shop(tmp_path / "shop").open() as shop:
        path = shop.sliced(printer)
        shop.printers.offline.add({AD5X: "ad5x.test", U1: "u1.test"}[printer])
        asked = len(shop.printers.asked(other(printer)))
        assert "printer is offline/unreachable. Nothing uploaded or started." in shop.start(path)
        assert shop.printers.sent == [] and len(shop.printers.asked(other(printer))) == asked
        shop.printers.offline.clear()
        assert _started(shop.start(path))  # the refusal used up no approval
        assert _sent(shop, other(printer)) == []


@both_printers
def test_a_file_made_for_the_other_printer_is_refused_before_any_request(shop, printer):
    """The bed was confirmed on the printer the job now names; its file is the other model's."""
    path = shop.sliced(other(printer))
    job = json.loads(path.read_text())
    path.write_text(json.dumps({**job, "printer_id": printer, "slice_recipe": None, "artifact_binding": None,
                                "color_decisions": None}))
    asked = len(shop.printers.requests)
    refused = shop.start(path)
    assert f"this job was prepared for {MODELS[other(printer)]}, but printer '{printer}'" in refused
    assert len(shop.printers.requests) == asked and shop.printers.sent == []


@both_printers
def test_a_bed_confirmed_on_the_other_printer_is_refused_before_any_request(shop, printer):
    path = shop.sliced(printer)
    asked = len(shop.printers.requests)
    refused = shop.start(path, confirmed=other(printer))
    assert f"confirmed clear on printer '{other(printer)}', but this print would start on '{printer}'" in refused
    assert len(shop.printers.requests) == asked and shop.printers.sent == []
    assert _started(shop.start(path))
