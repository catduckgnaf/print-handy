"""#2230 P23 / P24: a U1 and an AD5X changing spools, nozzles and syncs at the same moment.

One Spoolman serves both printers. Each race runs on real threads against the real record, spool
and control locks; a barrier or an event inside the fake Spoolman puts both sides at the same
step, so the outcome does not depend on timing. Offline: Spoolman and Moonraker are in memory.
"""
import json
import threading

import pytest

from print_handy.core import printer_state
from print_handy.runtime import spool_sync
from tests.corpus import spool_fixture
from tests.corpus.u1_roster import AD5X, U1, installed

WAIT_S = 20
PRINTERS = (AD5X, U1)


class RacingSpoolman(spool_fixture.FakeSpoolman):
    """The corpus Spoolman, one request at a time, with a hook that runs before and after a request."""

    def __init__(self):
        super().__init__()
        self._one = threading.RLock()
        self.after = lambda method, path: None

    def __call__(self, method, path, body=None):
        with self._one:
            answer = json.loads(json.dumps(super().__call__(method, path, body)))
        self.after(method, path)
        return answer

    def claims(self):
        """{spool id: "printer:slot"} for every spool that names a slot."""
        return {row["id"]: spool_sync.spool_ph_slot_text(row) for row in self.spools
                if spool_sync.spool_ph_slot(row)}


@pytest.fixture
def shop(tmp_path, monkeypatch):
    """Both printers with a hardware record and no spools; six live PLA spools on the shelf."""
    monkeypatch.setattr(printer_state, "STATE_ROOT", str(tmp_path))
    monkeypatch.delenv("PRINTER_HARDWARE_STATE", raising=False)
    monkeypatch.setattr(spool_sync._config, "state_dir", lambda: tmp_path)
    with installed(tmp_path / "settings"):
        for printer in PRINTERS:
            printer_state.save({"nozzle": {"diameter_mm": 0.4, "type": "stainless_steel"}, "spool": {},
                                "filament_slots": {}}, printer)
        spoolman = RacingSpoolman()
        for color in ("White", "Black", "Red", "Blue", "Pink", "Green"):
            spool_sync.create_spool(spool_sync.parse_new(f"Corpus, PLA, {color}, 1000"), client=spoolman)
        yield spoolman


def _bind(spoolman, printer, slot, spool_id):
    return spool_sync.bind_slot(slot, spool_id, client=spoolman, mr=spool_fixture.fake_moonraker,
                                printer_id=printer, push_screen_update=False)


def _sync(spoolman, printer):
    return spool_sync.reconcile(printer, client=spoolman, mr=spool_fixture.fake_moonraker)


def _loaded(printer):
    slots = printer_state.load(printer)["filament_slots"]
    return {int(slot): row["spoolman_id"] for slot, row in slots.items()}


def _isolated(spoolman):
    """Each printer's record names exactly the spools Spoolman says it holds, and no spool is on both."""
    maps = {printer: _loaded(printer) for printer in PRINTERS}
    assert not set(maps[AD5X].values()) & set(maps[U1].values()), maps
    expected = {spool: f"{printer}:{slot}" for printer, rows in maps.items() for slot, spool in rows.items()}
    assert spoolman.claims() == expected
    return maps


def _together(*calls):
    """Run the calls on their own threads; each result is its return value or the SpoolError it raised."""
    results = [None] * len(calls)

    def run(index, call):
        try:
            results[index] = call()
        except spool_sync.SpoolError as exc:
            results[index] = exc
    threads = [threading.Thread(target=run, args=row, daemon=True) for row in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S)
    assert not any(thread.is_alive() for thread in threads), "a spool change never finished"
    assert None not in results, "a spool change failed outside its own refusal"
    return results


def _meet_once(spoolman, method, wanted, *, may_wait=False):
    """Both threads' first matching request returns only once both have been answered.

    ``may_wait``: the two are for one spool, so the second is right to wait for the first. The
    first then goes on alone after a second; unguarded, both are here together and both go on.
    """
    meeting, seen = threading.Barrier(2), threading.local()

    def after(got, path):
        if got == method and wanted(path) and not getattr(seen, "met", False):
            seen.met = True
            try:
                meeting.wait(1 if may_wait else WAIT_S)
            except threading.BrokenBarrierError:
                assert may_wait, "one spool change waited for the other"
    spoolman.after = after


def test_one_spool_claimed_by_both_printers_at_once_goes_to_one_of_them(shop):
    _bind(shop, AD5X, 1, 1)
    _bind(shop, U1, 1, 2)
    _meet_once(shop, "GET", lambda path: path.endswith("/spool/3"), may_wait=True)
    outcomes = _together(lambda: _bind(shop, AD5X, 2, 3), lambda: _bind(shop, U1, 4, 3))
    (refused,) = [row for row in outcomes if isinstance(row, spool_sync.SpoolError)]
    winner, loser = (AD5X, U1) if refused is outcomes[1] else (U1, AD5X)
    assert f"already loaded on {winner}" in str(refused) and "Nothing changed" in str(refused)
    maps = _isolated(shop)
    assert 3 in maps[winner].values() and maps[loser] == {1: 1 if loser == AD5X else 2}


def test_different_spools_bound_at_once_never_wait_for_each_other(shop):
    """Both binds are past every check and writing to Spoolman at the same moment."""
    _meet_once(shop, "PATCH", lambda path: path.endswith(("/spool/1", "/spool/2")))
    assert [row["spool_id"] for row in _together(lambda: _bind(shop, AD5X, 1, 1),
                                                 lambda: _bind(shop, U1, 1, 2))] == [1, 2]
    assert _isolated(shop) == {AD5X: {1: 1}, U1: {1: 2}}


def test_a_swap_never_takes_a_spool_the_other_printer_is_loading(shop):
    """Spoolman already gives spool 3 to the U1, whose record has not caught up; the AD5X loads it."""
    _bind(shop, U1, 1, 2)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{U1}:2")}})
    _meet_once(shop, "GET", lambda path: path.endswith("/spool/3"), may_wait=True)

    def swap():
        return spool_sync.swap_slots(1, 2, client=shop, mr=spool_fixture.fake_moonraker, printer_id=U1)
    outcomes = _together(lambda: _bind(shop, AD5X, 1, 3), swap)
    assert sum(isinstance(row, spool_sync.SpoolError) for row in outcomes) == 1, outcomes
    assert "already loaded on" in str(next(row for row in outcomes if isinstance(row, spool_sync.SpoolError)))
    _isolated(shop)


@pytest.mark.parametrize("syncing,changing", [(U1, AD5X), (AD5X, U1)])
def test_a_sync_that_read_an_old_claim_does_not_load_the_other_printers_spool(shop, syncing, changing):
    """The spool moves to the other printer after this sync listed Spoolman and before it saves."""
    _bind(shop, syncing, 1, 1)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{syncing}:2")}})

    def moves(method, path):
        if path == "/api/v1/spool?allow_archived=true":
            shop.after = lambda *_: None
            _bind(shop, changing, 4, 3)
    shop.after = moves
    result = _sync(shop, syncing)
    assert result["ok"] is True and result["assignments"] == {1: 1}
    assert _isolated(shop) == {syncing: {1: 1}, changing: {4: 3}}


def test_a_spool_moved_in_spoolman_still_reaches_the_printer_it_was_moved_to(shop):
    """Spoolman wins: the printer that lost the spool has simply not synced yet."""
    _bind(shop, AD5X, 1, 1)
    _bind(shop, AD5X, 2, 3)
    _bind(shop, U1, 1, 2)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{U1}:2")}})
    assert _sync(shop, U1)["assignments"] == {1: 2, 2: 3}
    assert _sync(shop, AD5X)["assignments"] == {1: 1}
    assert _isolated(shop) == {AD5X: {1: 1}, U1: {1: 2, 2: 3}}


def test_two_first_syncs_that_name_one_spool_leave_it_with_one_printer(shop):
    """Two old records name spool 3 and Spoolman has no claim yet: both syncs offer to write it."""
    for printer, own in ((AD5X, 1), (U1, 2)):
        def old_record(state, own=own):
            state["filament_slots"] = {"1": {"spoolman_id": own, "material": "PLA"},
                                       "2": {"spoolman_id": 3, "material": "PLA"}}
        printer_state.update(old_record, printer)
    _meet_once(shop, "GET", lambda path: path == "/api/v1/spool?allow_archived=true")
    first, second = _together(lambda: _sync(shop, AD5X), lambda: _sync(shop, U1))
    assert first["ok"] and second["ok"]
    holders = [row["printer_id"] for row in (first, second) if 3 in row["assignments"].values()]
    assert holders in ([AD5X], [U1])
    other = second if holders == [AD5X] else first
    assert any("#3" in line and f"{holders[0]}:2" in line for line in other["conflicts"]), other["conflicts"]
    assert shop.claims() == {1: f"{AD5X}:1", 2: f"{U1}:1", 3: f"{holders[0]}:2"}
    shop.after = lambda *_: None
    assert _sync(shop, AD5X)["ok"] and _sync(shop, U1)["ok"]
    _isolated(shop)


@pytest.mark.parametrize("syncing,changing", [(U1, AD5X), (AD5X, U1)])
def test_a_nozzle_and_spool_change_on_one_printer_during_the_others_sync_stays_its_own(shop, syncing, changing):
    """The sync is held inside Spoolman while the other printer's nozzle and spool are both changed."""
    _bind(shop, syncing, 1, 1)
    _bind(shop, changing, 1, 2)
    listed, changed = threading.Event(), threading.Event()
    syncer = []

    def hold(method, path):
        if syncer and threading.current_thread() is syncer[0] and path == "/api/v1/spool?allow_archived=true":
            listed.set()
            assert changed.wait(WAIT_S), "the other printer's change waited for this printer's sync"
    shop.after = hold
    results = []
    syncer.append(threading.Thread(target=lambda: results.append(_sync(shop, syncing)), daemon=True))
    syncer[0].start()
    assert listed.wait(WAIT_S)
    before = printer_state.load(syncing)
    printer_state.update(lambda state: state["nozzle"].update(diameter_mm=0.6), changing)
    _bind(shop, changing, 2, 4)
    assert _sync(shop, changing)["ok"] is True  # the other printer's control lock is free
    changed.set()
    syncer[0].join(WAIT_S)
    assert results and results[0]["ok"] is True
    assert printer_state.load(syncing) == before
    assert printer_state.load(changing)["nozzle"]["diameter_mm"] == 0.6
    assert _isolated(shop) == {syncing: {1: 1}, changing: {1: 2, 2: 4}}


def test_a_nozzle_change_during_the_same_printers_sync_is_kept(shop):
    """The record is read again after Spoolman answers, so the sync never writes an old nozzle back."""
    _bind(shop, U1, 1, 1)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{U1}:2")}})

    def change(method, path):
        if path == "/api/v1/spool?allow_archived=true":
            shop.after = lambda *_: None
            printer_state.update(lambda state: state["nozzle"].update(diameter_mm=0.6), U1)
    shop.after = change
    assert _sync(shop, U1)["assignments"] == {1: 1, 2: 3}
    assert printer_state.load(U1)["nozzle"]["diameter_mm"] == 0.6
    assert printer_state.load(AD5X)["nozzle"]["diameter_mm"] == 0.4


def test_a_sync_that_cannot_read_the_list_again_changes_nothing(shop):
    """Whose the spool is cannot be known then, so the record stays as it was and the sync says so."""
    _bind(shop, U1, 1, 1)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{U1}:2")}})

    def moves(method, path):
        if path == "/api/v1/spool?allow_archived=true":
            shop.after = lambda *_: None
            _bind(shop, AD5X, 4, 3)
            shop.fail_first = 1
    shop.after = moves
    before = printer_state.load(U1)
    result = _sync(shop, U1)
    assert result["ok"] is False and "Spoolman did not answer" in result["error"]
    assert printer_state.load(U1) == before and _loaded(AD5X) == {4: 3}


@pytest.mark.parametrize("syncing,changing", [(U1, AD5X), (AD5X, U1)])
def test_a_spool_loaded_just_after_a_sync_looked_goes_to_one_printer(shop, monkeypatch, syncing, changing):
    """The other printer's bind begins between the sync's check of the records and its save."""
    _bind(shop, syncing, 1, 1)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{syncing}:2")}})
    save, outcomes = spool_sync._reconcile_rebuild, []

    def bind():
        try:
            outcomes.append(_bind(shop, changing, 4, 3))
        except spool_sync.SpoolError as exc:
            outcomes.append(exc)
    binder = threading.Thread(target=bind, daemon=True)

    def bind_then_save(*args, **kwargs):
        binder.start()
        binder.join(1)  # unguarded, the bind is done by now; guarded, it waits for the sync
        return save(*args, **kwargs)
    monkeypatch.setattr(spool_sync, "_reconcile_rebuild", bind_then_save)
    assert _sync(shop, syncing)["assignments"] == {1: 1, 2: 3}
    binder.join(WAIT_S)
    assert f"already loaded on {syncing}" in str(outcomes[0])
    assert _isolated(shop) == {syncing: {1: 1, 2: 3}, changing: {}}


@pytest.mark.parametrize("syncing,changing", [(U1, AD5X), (AD5X, U1)])
def test_a_sync_waits_for_the_other_printers_unfinished_bind(shop, syncing, changing):
    """The bind has claimed the spool in Spoolman and not yet saved its record; the sync's list is older."""
    _bind(shop, syncing, 1, 1)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{syncing}:2")}})
    claimed, listed_again = threading.Event(), threading.Event()
    lists = []

    def hold(method, path):
        if threading.current_thread() is binder:
            if method == "PATCH" and shop.claims().get(3) == f"{changing}:4" and not claimed.is_set():
                claimed.set()
                assert not listed_again.wait(1), "the sync read on before the bind was done"
        elif path == "/api/v1/spool?allow_archived=true":
            lists.append(path)
            if len(lists) == 1:
                binder.start()
                assert claimed.wait(WAIT_S)
            else:
                listed_again.set()
    binder = threading.Thread(target=_bind, args=(shop, changing, 4, 3), daemon=True)
    shop.after = hold
    assert _sync(shop, syncing)["assignments"] == {1: 1}
    binder.join(WAIT_S)
    assert _isolated(shop) == {syncing: {1: 1}, changing: {4: 3}}


def _during_the_list(shop, change):
    """Run ``change`` once, just after the next sync has read Spoolman's list."""
    def after(method, path):
        if path == "/api/v1/spool?allow_archived=true":
            shop.after = lambda *_: None
            change()
    shop.after = after


def _unbind(spoolman, printer, slot):
    return spool_sync.unbind_slot(slot, client=spoolman, mr=spool_fixture.fake_moonraker, printer_id=printer)


@pytest.mark.parametrize("printer", PRINTERS)
def test_a_spool_unloaded_during_the_same_printers_sync_stays_unloaded(shop, printer):
    _bind(shop, printer, 1, 1)
    _bind(shop, printer, 2, 3)
    _during_the_list(shop, lambda: _unbind(shop, printer, 2))
    assert _sync(shop, printer)["assignments"] == {1: 1}
    assert _isolated(shop)[printer] == {1: 1}


@pytest.mark.parametrize("printer", PRINTERS)
def test_a_spool_loaded_during_the_same_printers_sync_stays_loaded(shop, printer):
    _bind(shop, printer, 1, 1)
    _during_the_list(shop, lambda: _bind(shop, printer, 2, 3))
    assert _sync(shop, printer)["assignments"] == {1: 1, 2: 3}
    assert _isolated(shop)[printer] == {1: 1, 2: 3}


def test_a_spool_the_other_printer_loaded_and_unloaded_during_a_sync_is_on_neither(shop):
    _bind(shop, U1, 1, 1)
    shop("PATCH", "/api/v1/spool/3", {"extra": {"ph_slot": json.dumps(f"{U1}:2")}})

    def load_and_unload():
        _bind(shop, AD5X, 4, 3)
        _unbind(shop, AD5X, 4)
    _during_the_list(shop, load_and_unload)
    assert _sync(shop, U1)["assignments"] == {1: 1}
    assert _isolated(shop) == {AD5X: {}, U1: {1: 1}}
