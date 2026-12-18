"""Race and interruption tests across spool sync, discovery, settings writes and restart (#2117, phase 1).

Each test drives the real code path against the hardware record and its repair journal and asserts
the filament-slot assignments survive. Interleavings are forced with events and barriers at the
transport boundary (a gated fake Spoolman, a gated fake Moonraker opener), never with sleeps that
decide the outcome. A killed process is a real child process that dies with ``os._exit``.

Everything runs on temp files with sanitized values. Spoolman and Moonraker are in-memory fakes and
the suite's network guard stays on: no printer or service is contacted. These are simulated
results, not physical observations.
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from print_handy import roster_write, settings
from print_handy.bot import guided
from print_handy.core import hardware_repair as hr
from print_handy.core import printer_state
from print_handy.runtime import spool_sync

PID = "ad5x-bench"
U1 = "snapmaker-u1"
U1_URL = "http://u1.test:7125"
AD5X_URL = "http://ad5x.test:7125"
VIEW = {"printer": {"name": "Bench", "bed_mm": [270, 270], "max_print_height_mm": 270}}
OPERATOR = {"nozzle_diameter_mm": "0.4mm", "nozzle_type": "brass"}
WAIT = 20


def _slot(spool_id, name="White PLA", hex_code="FFFFFF"):
    return {"spoolman_id": spool_id, "name": name, "material": "PLA", "hex": hex_code}


SLOTS = {"1": _slot(11), "4": _slot(14, "Green PLA", "2E8B57")}


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    return tmp_path / "state"


@pytest.fixture
def roster(tmp_path, monkeypatch):
    """AD5X first (the default printer), then the U1, so a fix must land on the U1."""
    config = tmp_path / "roster.yaml"
    config.write_text("printers:\n"
                      f"  - id: flashforge-ad5x\n    model: flashforge.ad5x\n    moonraker_url: {AD5X_URL}\n"
                      f"  - id: {U1}\n    model: snapmaker.u1\n    moonraker_url: {U1_URL}\n")
    monkeypatch.setattr(settings, "_override", settings.load(local=config, user=False, environ={}))


def _write(printer_id, data):
    path = printer_state.state_path(printer_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def _read(path):
    return json.loads(Path(path).read_text())


def _siblings(path):
    """The repair journal, the pre-repair backup and its meta beside a record."""
    return {suffix: path.with_name(path.name + suffix).exists()
            for suffix in (".repair-journal", ".pre-repair", ".pre-repair.meta")}


def _ids(record):
    return {key: rec["spoolman_id"] for key, rec in record["filament_slots"].items()}


class FakeSpoolman:
    """In-memory Spoolman. ``gate`` runs once, on the first spool list call (a round trip in flight)."""

    def __init__(self, spools, gate=None):
        self.spools = {s["id"]: dict(s) for s in spools}
        self.gate = gate

    def __call__(self, method, path, body=None):
        if method == "GET" and path == "/api/v1/field/spool":
            return [{"key": "ph_slot"}]
        if method == "GET" and path.startswith("/api/v1/spool?"):
            if self.gate is not None:
                gate, self.gate = self.gate, None
                gate()
            return [dict(s) for s in self.spools.values()]
        if method == "GET" and path.startswith("/api/v1/spool/"):
            return dict(self.spools[int(path.rsplit("/", 1)[1])])
        if method == "PATCH" and path.startswith("/api/v1/spool/"):
            row = self.spools[int(path.rsplit("/", 1)[1])]
            for key, value in (body or {}).items():
                if key == "extra":
                    row["extra"] = {**row.get("extra", {}), **value}
                else:
                    row[key] = value
            return {}
        return {}


def _spool(spool_id, name="White", hex_code="FFFFFF", pid=PID, slot=None):
    row = {"id": spool_id, "location": "Shelf", "archived": False, "remaining_weight": 800,
           "filament": {"name": name, "material": "PLA", "color_hex": hex_code}}
    if slot is not None:
        row["extra"] = {"ph_slot": json.dumps(f"{pid}:{slot}")}
    return row


def _moonraker(method, path, body=None):
    if path.startswith("/printer/objects/query"):
        return {"result": {"status": {"print_stats": {"state": "standby"}}}}
    if path == "/server/spoolman/spool_id":
        return {"result": {"spool_id": None}}
    return {"result": "ok"}


def _run(box, key, fn):
    def target():
        try:
            box[key] = fn()
        except BaseException as exc:  # reported by the test, never lost in the thread
            box[key] = exc
    thread = threading.Thread(target=target, name=key)
    thread.start()
    return thread


def _finish(*threads):
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive(), f"{thread.name} did not finish"


def _opener(sizes, gate=None, fail_query=False):
    """A fake Moonraker answering the object list and the extruder query."""
    def opener(url):
        if url.endswith("/printer/objects/list"):
            if gate is not None:
                gate()
            return {"result": {"objects": list(sizes) + ["toolhead"]}}
        if url.endswith("?configfile"):
            return {"result": {"status": {"configfile": {"config": {
                "stepper_x": {"position_min": 0, "position_max": 271},
                "stepper_y": {"position_min": 0, "position_max": 335},
                "stepper_z": {"position_min": 0, "position_max": 270},
            }}}}}
        if fail_query:
            raise OSError("connection reset by the printer mid-read")
        return {"result": {"status": {n: {"nozzle_diameter": s} for n, s in sizes.items()}}}
    return opener


# ---- spool sync against the repair -------------------------------------------------------------


def test_a_repair_landing_during_a_reconcile_round_trip_is_kept_with_the_slots(tmp_path):
    path = _write(PID, {"filament_slots": json.loads(json.dumps(SLOTS))})   # slots only, no nozzle
    entered, release = threading.Event(), threading.Event()
    fake = FakeSpoolman([_spool(11, slot=1), _spool(12, "Pink", "FF69B4", slot=2),
                         _spool(14, "Green", "2E8B57", slot=4)],
                        gate=lambda: (entered.set(), release.wait(WAIT)))
    box = {}
    worker = _run(box, "reconcile", lambda: spool_sync.reconcile(
        PID, client=fake, mr=_moonraker, pending_path=tmp_path / "pending.json"))
    try:
        assert entered.wait(WAIT)
        # The Spoolman round trip holds no record lock, so the repair is not made to wait for it.
        assert hr.apply(PID, OPERATOR, view=VIEW)["applied"] is True
    finally:
        release.set()
    _finish(worker)
    result = box["reconcile"]
    assert not isinstance(result, BaseException), result
    assert result["ok"] is True and result["assignments"] == {1: 11, 2: 12, 4: 14}
    record = _read(path)
    assert record["nozzle"] == {"diameter_mm": 0.4, "type": "brass"}
    assert record["fact_provenance"]["nozzle.diameter_mm"]["source"] == "operator"
    assert _ids(record) == {"1": 11, "2": 12, "4": 14}
    assert not _siblings(path)[".repair-journal"]


def test_reconcile_refuses_a_slots_only_record_then_succeeds_once_it_is_repaired(tmp_path):
    path = _write(PID, {"filament_slots": json.loads(json.dumps(SLOTS))})
    before = path.read_bytes()
    fake = FakeSpoolman([_spool(11, slot=1), _spool(14, "Green", "2E8B57", slot=4)])
    first = spool_sync.reconcile(PID, client=fake, mr=_moonraker, pending_path=tmp_path / "p.json")
    assert first["ok"] is False and "nothing was changed" in first["error"].lower()
    assert path.read_bytes() == before                      # refused with the bytes untouched
    hr.apply(PID, OPERATOR, view=VIEW)
    second = spool_sync.reconcile(PID, client=fake, mr=_moonraker, pending_path=tmp_path / "p.json")
    assert second["ok"] is True
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4 and _ids(record) == {"1": 11, "4": 14}


def test_a_slot_bind_holding_the_record_makes_the_repair_wait_and_both_land(tmp_path):
    path = _write(PID, {"filament_slots": json.loads(json.dumps(SLOTS))})
    entered, release = threading.Event(), threading.Event()
    fake = FakeSpoolman([_spool(11, slot=1), _spool(12, "Pink", "FF69B4"), _spool(14, "Green", "2E8B57", slot=4)],
                        gate=lambda: (entered.set(), release.wait(WAIT)))
    box = {}
    binder = _run(box, "bind", lambda: spool_sync.bind_slot(
        2, 12, client=fake, mr=_moonraker, printer_id=PID, push_screen_update=False,
        pending_path=tmp_path / "pending.json"))
    repairer = None
    try:
        assert entered.wait(WAIT)                           # the bind is inside its Spoolman round trip
        repairer = _run(box, "repair", lambda: hr.apply(PID, OPERATOR, view=VIEW))
        repairer.join(0.5)
        assert repairer.is_alive()                          # waiting for the record, not racing the bind
        assert "nozzle" not in _read(path) and not any(_siblings(path).values())
    finally:
        release.set()
    _finish(binder, *([repairer] if repairer else []))
    assert not isinstance(box["bind"], BaseException), box["bind"]
    assert not isinstance(box["repair"], BaseException), box["repair"]
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4           # the bind's save did not erase the repair
    assert _ids(record) == {"1": 11, "2": 12, "4": 14}      # the repair did not drop the bound slot
    assert not _siblings(path)[".repair-journal"]


def test_a_reconcile_save_that_fails_leaves_the_record_whole_and_a_retry_lands(tmp_path, monkeypatch):
    path = _write(PID, {"nozzle": {"diameter_mm": 0.4, "type": "brass"},
                        "filament_slots": json.loads(json.dumps(SLOTS))})
    before = path.read_bytes()
    fake = FakeSpoolman([_spool(12, "Pink", "FF69B4", slot=1), _spool(14, "Green", "2E8B57", slot=4)])
    real = printer_state.atomic_write_json

    def failing(target, data):
        if str(target) == str(path):
            raise OSError("simulated disk failure during the replace")
        return real(target, data)

    monkeypatch.setattr(printer_state, "atomic_write_json", failing)
    interrupted = spool_sync.reconcile(PID, client=fake, mr=_moonraker, pending_path=tmp_path / "p.json")
    assert interrupted["ok"] is False
    assert path.read_bytes() == before                      # no half-written slot map
    assert not any(p.name.endswith(".tmp") for p in path.parent.iterdir())
    monkeypatch.setattr(printer_state, "atomic_write_json", real)
    retried = spool_sync.reconcile(PID, client=fake, mr=_moonraker, pending_path=tmp_path / "p.json")
    assert retried["ok"] is True
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4 and _ids(record) == {"1": 12, "4": 14}


# ---- printer discovery --------------------------------------------------------------------------


def test_a_discovery_in_flight_while_a_slot_binds_records_the_nozzle_and_keeps_the_bind(roster, tmp_path):
    path = _write(U1, {"filament_slots": json.loads(json.dumps(SLOTS))})
    entered, release = threading.Event(), threading.Event()
    box = {}
    opener = _opener({"extruder": 0.4}, gate=lambda: (entered.set(), release.wait(WAIT)))
    discoverer = _run(box, "discover", lambda: hr.record_nozzle_from_printer(U1, opener=opener))
    try:
        assert entered.wait(WAIT)                           # the printer has not answered yet
        fake = FakeSpoolman([_spool(12, "Pink", "FF69B4", pid=U1)])
        spool_sync.bind_slot(2, 12, client=fake, mr=_moonraker, printer_id=U1,
                             push_screen_update=False, pending_path=tmp_path / "pending.json")
    finally:
        release.set()
    _finish(discoverer)
    assert not isinstance(box["discover"], BaseException), box["discover"]
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4
    assert record["fact_provenance"]["nozzle.diameter_mm"]["source"] == hr.SOURCE_PRINTER
    assert _ids(record) == {"1": 11, "2": 12, "4": 14}


def test_a_printer_that_drops_mid_read_changes_nothing_and_a_retry_records_it(roster):
    path = _write(U1, {"filament_slots": json.loads(json.dumps(SLOTS))})
    before = path.read_bytes()
    with pytest.raises(hr.RepairError, match="did not answer"):
        hr.record_nozzle_from_printer(U1, opener=_opener({"extruder": 0.4}, fail_query=True))
    assert path.read_bytes() == before and not any(_siblings(path).values())
    assert "Recorded the 0.4 mm" in hr.record_nozzle_from_printer(U1, opener=_opener({"extruder": 0.4}))
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4 and record["filament_slots"] == SLOTS


def _both_preview_before_either_applies(monkeypatch):
    """Hold each thread's first (unlocked) preview at a barrier, so both previews precede both applies."""
    barrier = threading.Barrier(2, timeout=WAIT)
    seen = threading.local()
    real_plan = hr.plan

    def plan(*args, **kwargs):
        if not getattr(seen, "previewed", False):
            seen.previewed = True
            barrier.wait()
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(hr, "plan", plan)


def test_two_discoveries_of_the_same_nozzle_record_it_once_and_keep_the_slots(roster, monkeypatch):
    path = _write(U1, {"filament_slots": json.loads(json.dumps(SLOTS))})
    _both_preview_before_either_applies(monkeypatch)
    box = {}
    threads = [_run(box, name, lambda: hr.record_nozzle_from_printer(U1, opener=_opener({"extruder": 0.4})))
               for name in ("a", "b")]
    _finish(*threads)
    assert not any(isinstance(v, BaseException) for v in box.values()), box
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4 and record["filament_slots"] == SLOTS
    assert not _siblings(path)[".repair-journal"]


def test_two_discoveries_that_disagree_record_one_and_the_other_does_not_claim_success(roster, monkeypatch):
    path = _write(U1, {"filament_slots": json.loads(json.dumps(SLOTS))})
    _both_preview_before_either_applies(monkeypatch)
    box = {}
    threads = [_run(box, "small", lambda: hr.record_nozzle_from_printer(U1, opener=_opener({"extruder": 0.4}))),
               _run(box, "large", lambda: hr.record_nozzle_from_printer(U1, opener=_opener({"extruder": 0.6})))]
    _finish(*threads)
    record = _read(path)
    recorded = record["nozzle"]["diameter_mm"]
    assert recorded in (0.4, 0.6) and record["filament_slots"] == SLOTS
    claims = [v for v in box.values() if isinstance(v, str)]
    refusals = [v for v in box.values() if isinstance(v, hr.RepairError)]
    assert len(claims) == 1 and len(refusals) == 1, box     # the loser must not say it recorded its value
    assert f"{recorded:g} mm" in claims[0] and "--replace" in str(refusals[0])


# ---- settings writes ----------------------------------------------------------------------------

ROSTER_ONE = """
discord:
  chat_id: "111"
printers:
  - id: garage-a1
    name: Garage A1
    model: bambulab.a1
    lan_host: 192.0.2.60
    lan_serial: "00M00A000000000"
    lan_access_code_env: BAMBU_LAN_PASSWORD_GARAGE_A1
"""
NEW_BAMBU = {"id": "bench-p1", "model": "bambulab.p1s", "name": "Bench P1",
             "lan_host": "192.0.2.61", "lan_serial": "01P00A000000000",
             "lan_access_code_env": "BAMBU_LAN_PASSWORD_BENCH_P1"}
SEED_VIEW = {"printer": {"name": "Bench P1", "bed_mm": [256, 256], "max_print_height_mm": 256,
                         "nozzle_diameter_mm": 0.4},
             "services": {"moonraker_url": ""},
             "material_temps": {"PLA": {"nozzle": 210, "bed": 60}}}


def _add_printer(config):
    return roster_write.add_printer(NEW_BAMBU, config_path=config, home=settings.HOME, environ={},
                                    timestamp="20261028-120000")


def test_a_failed_first_record_rolls_the_roster_back_and_keeps_the_other_printers_slots(tmp_path, monkeypatch):
    config = tmp_path / "local.yaml"
    config.write_text(ROSTER_ONE)
    original = config.read_text()
    garage = _write("garage-a1", {"nozzle": {"diameter_mm": 0.4, "type": "brass"},
                                  "filament_slots": json.loads(json.dumps(SLOTS))})
    garage_before = garage.read_bytes()
    real_seed = printer_state.seed_hardware_record

    def failing_seed(printer_id, view=None):
        raise OSError("state directory is not writable")

    result = _add_printer(config)
    assert "bench-p1" in config.read_text()
    monkeypatch.setattr(printer_state, "seed_hardware_record", failing_seed)
    with pytest.raises(OSError):
        try:
            printer_state.seed_hardware_record("bench-p1", SEED_VIEW)
        except Exception:
            guided._rollback_roster_write(result)           # the onboarding apply's own rollback
            raise
    assert config.read_text() == original                  # the append is gone
    assert garage.read_bytes() == garage_before             # the other printer's record is untouched
    assert not printer_state.state_path("bench-p1").exists()

    # A restart reloads the roster as it was; the retry is not blocked by its own earlier attempt.
    monkeypatch.setattr(printer_state, "seed_hardware_record", real_seed)
    reloaded = settings.load(home=settings.HOME, local=config, environ={})
    assert [p["id"] for p in reloaded["printers"]] == ["garage-a1"]
    retry = _add_printer(config)
    assert printer_state.seed_hardware_record("bench-p1", SEED_VIEW) is True
    assert "bench-p1" in [p["id"] for p in settings.load(home=settings.HOME, local=config,
                                                         environ={})["printers"]]
    assert retry["applied"] is True and garage.read_bytes() == garage_before


# ---- restart ------------------------------------------------------------------------------------


def _child(code):
    root = Path(printer_state.__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if k != "PRINTER_HARDWARE_STATE"}
    return subprocess.run([sys.executable, "-c", code], cwd=root, env=env, timeout=120,
                          capture_output=True, text=True)


def test_a_repair_killed_mid_replace_leaves_the_record_and_lock_usable_and_keeps_later_slots(state_root):
    """The process dies after the journal is written and before the record is replaced."""
    path = _write(U1, {"filament_slots": json.loads(json.dumps(SLOTS))})
    before = path.read_bytes()
    died = _child(
        "import os\n"
        "from print_handy.core import printer_state, hardware_repair as hr\n"
        f"printer_state.STATE_ROOT = {str(state_root)!r}\n"
        "real = printer_state.atomic_write_json\n"
        "def die(target, data):\n"
        f"    if str(target) == {str(path)!r}:\n"
        "        os._exit(3)\n"
        "    return real(target, data)\n"
        "printer_state.atomic_write_json = die\n"
        f"hr.apply({U1!r}, {OPERATOR!r}, view={VIEW!r})\n")
    assert died.returncode == 3, died.stderr
    assert path.read_bytes() == before                      # the original survived the kill
    assert _siblings(path)[".repair-journal"] and _siblings(path)[".pre-repair"]
    assert hr.plan(U1, OPERATOR, view=VIEW)["interrupted"] is True

    # The dead process held the record lock; the kernel released it, so a slot write goes straight through.
    with printer_state.hardware_lock(U1, timeout=1.0):
        pass
    printer_state.update(lambda s: s["filament_slots"].__setitem__("2", _slot(12, "Pink PLA", "FF69B4")), U1)

    repeated = hr.apply(U1, OPERATOR, view=VIEW)            # repeating the same repair finishes it
    assert repeated["applied"] is True and not _siblings(path)[".repair-journal"]
    record = _read(path)
    assert record["nozzle"]["diameter_mm"] == 0.4 and _ids(record) == {"1": 11, "2": 12, "4": 14}

    hr.rollback(U1)                                         # undoing the repair must not undo the slot write
    record = _read(path)
    assert "nozzle" not in record and _ids(record) == {"1": 11, "2": 12, "4": 14}


def test_a_slot_write_after_landed_interrupted_repair_keeps_original_rollback_backup(state_root):
    """A landed partial repair stays undoable even when a later slot write changes the file hash."""
    path = _write(U1, {"filament_slots": json.loads(json.dumps(SLOTS))})
    died = _child(
        "import os\n"
        "from print_handy.core import printer_state, hardware_repair as hr\n"
        f"printer_state.STATE_ROOT = {str(state_root)!r}\n"
        "real = printer_state.atomic_write_json\n"
        "def die_after_replace(target, data):\n"
        f"    result = real(target, data) if str(target) == {str(path)!r} else real(target, data)\n"
        f"    if str(target) == {str(path)!r}: os._exit(4)\n"
        "    return result\n"
        "printer_state.atomic_write_json = die_after_replace\n"
        f"hr.apply({U1!r}, {{'nozzle_diameter_mm': '0.4mm'}}, view={VIEW!r})\n")
    assert died.returncode == 4, died.stderr
    assert _read(path)["nozzle"]["diameter_mm"] == 0.4
    assert _siblings(path)[".repair-journal"]

    with printer_state.hardware_lock(U1, timeout=1.0):
        pass
    printer_state.update(lambda s: s["filament_slots"].__setitem__("2", _slot(12, "Pink PLA", "FF69B4")), U1)

    hr.apply(U1, OPERATOR, view=VIEW)                       # completes the partial repair
    hr.rollback(U1)
    record = _read(path)
    assert "nozzle" not in record
    assert _ids(record) == {"1": 11, "2": 12, "4": 14}


def test_landed_legacy_slot_migration_then_later_slot_write_keeps_rollback_safe(state_root):
    """A landed legacy-key migration is transaction metadata, not a slot fact to undo."""
    path = _write(U1, {"ifs_slots": json.loads(json.dumps(SLOTS))})
    died = _child(
        "import os\n"
        "from print_handy.core import printer_state, hardware_repair as hr\n"
        f"printer_state.STATE_ROOT = {str(state_root)!r}\n"
        "real = printer_state.atomic_write_json\n"
        "def die_after_replace(target, data):\n"
        "    result = real(target, data)\n"
        f"    if str(target) == {str(path)!r}: os._exit(5)\n"
        "    return result\n"
        "printer_state.atomic_write_json = die_after_replace\n"
        f"hr.apply({U1!r}, {OPERATOR!r}, view={VIEW!r})\n")
    assert died.returncode == 5, died.stderr
    assert "filament_slots" in _read(path) and "ifs_slots" not in _read(path)
    assert _siblings(path)[".repair-journal"]

    with printer_state.hardware_lock(U1, timeout=1.0):
        pass
    printer_state.update(lambda s: s["filament_slots"].__setitem__("2", _slot(12, "Pink PLA", "FF69B4")), U1)

    repeated = hr.apply(U1, OPERATOR, view=VIEW)
    assert repeated.get("completed_interrupted_repair") is True
    hr.rollback(U1)
    record = _read(path)
    assert "nozzle" not in record
    assert _ids(record) == {"1": 11, "2": 12, "4": 14}


def test_interrupted_migration_only_rollback_preserves_a_later_slot_write(state_root):
    path = _write(U1, {"printer": "Bench", "spool": {}, "nozzle": {"diameter_mm": 0.4, "type": "brass"},
                       "bed_mm": [270, 270], "max_print_height_mm": 270,
                       "ifs_slots": json.loads(json.dumps(SLOTS))})
    died = _child(
        "import os\n"
        "from print_handy.core import printer_state, hardware_repair as hr\n"
        f"printer_state.STATE_ROOT = {str(state_root)!r}\n"
        "real = printer_state.atomic_write_json\n"
        "def die_after_replace(target, data):\n"
        "    result = real(target, data)\n"
        f"    if str(target) == {str(path)!r}: os._exit(6)\n"
        "    return result\n"
        "printer_state.atomic_write_json = die_after_replace\n"
        f"hr.apply({U1!r}, {{}}, view={VIEW!r})\n")
    assert died.returncode == 6, died.stderr
    assert _siblings(path)[".repair-journal"]
    assert "filament_slots" in _read(path) and "ifs_slots" not in _read(path)

    printer_state.update(lambda state: state["filament_slots"].__setitem__(
        "2", _slot(12, "Pink PLA", "FF69B4")), U1)
    completed = hr.apply(U1, {}, view=VIEW)
    assert completed.get("completed_interrupted_repair") is True
    hr.rollback(U1)

    record = _read(path)
    # The rename is not undone in a selective rollback (the runtime adopts the old key anyway),
    # so the later slot write survives under the current key and no stale map comes back.
    assert "ifs_slots" not in record
    assert _ids(record) == {"1": 11, "2": 12, "4": 14}
    assert record["nozzle"] == {"diameter_mm": 0.4, "type": "brass"}


def test_a_process_killed_while_holding_the_record_lock_does_not_wedge_it(state_root):
    path = _write(U1, {"filament_slots": json.loads(json.dumps(SLOTS))})
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys, time\n"
         "from print_handy.core import printer_state\n"
         f"with printer_state.hardware_lock(path={str(path)!r}):\n"
         "    print('locked', flush=True)\n"
         "    time.sleep(120)\n"],
        cwd=Path(printer_state.__file__).resolve().parents[2], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
        with pytest.raises(TimeoutError):
            with printer_state.hardware_lock(U1, timeout=0.3):
                pass                                        # a live holder still excludes writers
    finally:
        holder.kill()
        holder.wait(30)
    with printer_state.hardware_lock(U1, timeout=5.0):      # a dead one does not
        printer_state.update(lambda s: s["filament_slots"].__setitem__("2", _slot(12)), U1)
    assert _ids(_read(path)) == {"1": 11, "2": 12, "4": 14}
