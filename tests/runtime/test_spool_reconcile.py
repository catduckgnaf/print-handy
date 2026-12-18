"""Spoolman ph_slot as the source of truth and spool_sync.reconcile (#798 step 2).

Slot assignment lives in the Spoolman extra field ``ph_slot``
(``<printer_id>:<slot>``); ``location`` is display-only and
``printer_hardware.json`` is a cache reconcile rebuilds from Spoolman.
The fake below follows test_spool_sync.py's patterns: a callable
(method, path, body) Spoolman and a callable Moonraker.
"""
import copy
import json
from unittest import mock

import pytest

from print_handy.runtime import spool_sync

PID = "ad5x"


# ---------------------------------------------------------------- fakes

class FakeSpoolman:
    """A stateful in-memory Spoolman: field defs, spools with extra values, a call log."""

    def __init__(self, spools=(), fields=()):
        self.spools = {int(s["id"]): copy.deepcopy(s) for s in spools}
        self.fields = [dict(f) for f in fields]
        self.calls = []
        self.down = False

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        if self.down:
            raise OSError("spoolman down")
        if method == "GET" and path == "/api/v1/field/spool":
            return copy.deepcopy(self.fields)
        if method == "POST" and path == "/api/v1/field/spool/ph_slot":
            self.fields.append({"key": "ph_slot", **(body or {})})
            return {}
        if method == "GET" and path == "/api/v1/spool":
            return [copy.deepcopy(s) for s in self.spools.values()
                    if not s.get("archived")]
        if method == "GET" and path.startswith("/api/v1/spool?"):
            want_archived = "allow_archived=true" in path
            return [copy.deepcopy(s) for s in self.spools.values()
                    if want_archived or not s.get("archived")]
        if method == "GET" and path.startswith("/api/v1/spool/"):
            return copy.deepcopy(self.spools[int(path.rsplit("/", 1)[1])])
        if method == "PATCH" and path.startswith("/api/v1/spool/"):
            row = self.spools[int(path.rsplit("/", 1)[1])]
            for key, value in (body or {}).items():
                if key == "extra":
                    row.setdefault("extra", {}).update(value)
                else:
                    row[key] = value
            return {}
        if method == "DELETE" and path.startswith("/api/v1/spool/"):
            del self.spools[int(path.rsplit("/", 1)[1])]
            return {}
        return {}

    def patches(self, spool_id):
        return [c for c in self.calls if c[0] == "PATCH" and c[1] == f"/api/v1/spool/{spool_id}"]


def _spool(sid, name="Black", material="PLA", hex_code="161616", location="Shelf",
           archived=False, ph_slot=None, remaining=800):
    spool = {"id": sid, "location": location, "archived": archived,
             "remaining_weight": remaining,
             "filament": {"name": name, "material": material, "color_hex": hex_code}}
    if ph_slot is not None:
        spool["extra"] = {"ph_slot": json.dumps(ph_slot)}
    return spool


def _mr(active=None):
    """Moonraker fake: idle printer, a spool pointer, screen posts accepted."""
    active = active if active is not None else [None]

    def mr(method, path, body=None):
        if path.startswith("/printer/objects/query"):
            return {"result": {"status": {"print_stats": {"state": "standby"}}}}
        if path == "/server/spoolman/spool_id":
            if method == "POST":
                active[0] = (body or {}).get("spool_id")
                return {}
            return {"result": {"spool_id": active[0]}}
        return {"result": "ok"}

    return mr


def _state_file(tmp_path, slots):
    path = tmp_path / "printer_hardware.json"
    path.write_text(json.dumps({"nozzle": {"diameter_mm": 0.4}, "spool": {}, "filament_slots": slots}))
    return path


def _record(sid, name="Black PLA", material="PLA", color="black", hex_code="161616"):
    return {"spoolman_id": sid, "name": name, "material": material, "color": color, "hex": hex_code}


# ---------------------------------------------------------------- ph_slot helpers

def test_format_and_parse_ph_slot():
    assert spool_sync.format_ph_slot("ad5x", 2) == "ad5x:2"
    # Spoolman JSON-encodes extra text values; a raw string is tolerated too.
    assert spool_sync.parse_ph_slot('"ad5x:2"') == ("ad5x", 2)
    assert spool_sync.parse_ph_slot("ad5x:2") == ("ad5x", 2)
    assert spool_sync.parse_ph_slot(None) is None
    assert spool_sync.parse_ph_slot("") is None
    assert spool_sync.parse_ph_slot("Shelf") is None
    assert spool_sync.parse_ph_slot("ad5x:9") is None  # not a slot
    assert spool_sync.spool_ph_slot(_spool(5, ph_slot="ad5x:3")) == ("ad5x", 3)
    assert spool_sync.spool_ph_slot(_spool(5)) is None
    assert spool_sync.spool_ph_slot({"extra": {"ph_slot": "weird"}}) is None
    assert spool_sync.spool_ph_slot_text({"extra": {"ph_slot": "weird"}}) == "weird"


def test_ensure_ph_slot_field_creates_a_missing_field_once():
    fake = FakeSpoolman()
    assert spool_sync.ensure_ph_slot_field(client=fake) is True
    assert fake.fields == [{"key": "ph_slot", "name": "Print Handy slot", "field_type": "text"}]
    calls = list(fake.calls)
    assert spool_sync.ensure_ph_slot_field(client=fake) is True
    assert not any(c[0] == "POST" for c in fake.calls[len(calls):])  # already defined: no re-create


def test_ensure_ph_slot_field_never_raises_into_callers():
    def down(method, path, body=None):
        raise OSError("down")

    assert spool_sync.ensure_ph_slot_field(client=down) is False
    # A client that answers every GET with a spool dict does not speak the
    # field endpoints: no creation is attempted and nothing raises.
    spool_only = lambda method, path, body=None: {"id": 7}
    assert spool_sync.ensure_ph_slot_field(client=spool_only) is False
    assert spool_sync.ensure_ph_slot_field(client=mock.MagicMock()) is False
    assert spool_sync.ensure_ph_slot_field(client=object()) is False


# ---------------------------------------------------------------- bind_slot writes

def _bind(tmp_path, fake, disposition="shelf", prior_ph_slot="ad5x:2"):
    state = _state_file(tmp_path, {"2": _record(3, "Pink PLA", "PLA", "pink", "F95D73")})
    return spool_sync.bind_slot(2, 7, client=fake, mr=_mr(), state_path=state,
                                push_screen_update=False, prior_disposition=disposition,
                                printer_id=PID)


def _bind_fake(prior_ph_slot="ad5x:2"):
    return FakeSpoolman([
        _spool(3, "Pink", "PLA", "F95D73", location="IFS Slot 2", ph_slot=prior_ph_slot),
        _spool(7, "Coffee", "PLA+", "6F4E37"),
    ])


def test_bind_slot_writes_ph_slot_and_shelves_the_displaced_spool(tmp_path):
    fake = _bind_fake()
    _bind(tmp_path, fake)
    assert fake.spools[7]["extra"]["ph_slot"] == '"ad5x:2"'
    assert fake.spools[7]["location"] == "IFS Slot 2"
    assert fake.spools[3]["extra"]["ph_slot"] is None
    assert fake.spools[3]["location"] == "Shelf"


def test_bind_slot_archive_clears_the_displaced_spools_claim(tmp_path):
    fake = _bind_fake()
    _bind(tmp_path, fake, disposition="archive")
    assert fake.spools[3]["archived"] is True
    assert fake.spools[3]["extra"]["ph_slot"] is None
    assert fake.spools[7]["extra"]["ph_slot"] == '"ad5x:2"'


def test_bind_slot_depleted_clears_the_displaced_spools_claim(tmp_path):
    fake = _bind_fake()
    _bind(tmp_path, fake, disposition="depleted")
    assert fake.spools[3]["archived"] is True
    assert fake.spools[3]["location"] == "depleted"
    assert fake.spools[3]["extra"]["ph_slot"] is None


def test_bind_slot_delete_removes_the_claim_with_the_record(tmp_path):
    fake = _bind_fake()
    _bind(tmp_path, fake, disposition="delete")
    assert 3 not in fake.spools
    assert fake.spools[7]["extra"]["ph_slot"] == '"ad5x:2"'


def test_bind_slot_keep_clears_the_claim_but_leaves_the_record_alone(tmp_path):
    fake = _bind_fake()
    _bind(tmp_path, fake, disposition="keep")
    assert fake.spools[3]["extra"]["ph_slot"] is None
    assert fake.spools[3]["location"] == "IFS Slot 2"  # the caller handled its fate
    assert fake.spools[3]["archived"] is False


def test_bind_slot_without_a_screen_update_still_writes_ph_slot(tmp_path):
    # The insertion-button path passes push_screen_update=False; the Spoolman
    # assignment is still written (#798: every bind path goes through here).
    fake = _bind_fake()
    result = _bind(tmp_path, fake)
    assert result["screen"] == "not requested"
    assert fake.spools[7]["extra"]["ph_slot"] == '"ad5x:2"'


def test_bind_slot_clears_a_stale_claim_by_another_spool(tmp_path):
    fake = FakeSpoolman([
        _spool(7, "Coffee", "PLA+", "6F4E37"),
        _spool(9, "Stale", "PLA", "111111", ph_slot="ad5x:2"),
    ])
    state = _state_file(tmp_path, {})
    spool_sync.bind_slot(2, 7, client=fake, mr=_mr(), state_path=state,
                         push_screen_update=False, printer_id=PID)
    assert fake.spools[9]["extra"]["ph_slot"] is None
    assert fake.spools[7]["extra"]["ph_slot"] == '"ad5x:2"'


# ---------------------------------------------------------------- reconcile

def test_reconcile_seeds_spoolman_from_the_cache_while_it_holds_no_claim(tmp_path):
    fake = FakeSpoolman([_spool(11), _spool(12, "White", "PLA", "FFFFFF")])
    state = _state_file(tmp_path, {"1": _record(11), "2": _record(12, "White PLA", "PLA", "white", "FFFFFF")})
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["ok"] is True and result["seeded"] is True
    assert result["assignments"] == {1: 11, 2: 12}
    assert fake.spools[11]["extra"]["ph_slot"] == '"ad5x:1"'
    assert fake.spools[12]["extra"]["ph_slot"] == '"ad5x:2"'
    # The field definition was created as part of the run.
    assert any(f.get("key") == "ph_slot" for f in fake.fields)
    assert "written into Spoolman" in spool_sync.reconcile_text(result)
    # No marker is kept in the record (#1817): the claims themselves are the state.
    assert "ph_slot_migrated" not in json.loads(state.read_text())


def test_reconcile_refuses_to_create_slots_only_record_when_hardware_file_is_absent(tmp_path):
    """A startup sync must not turn a missing printer record into a slots-only record."""
    fake = FakeSpoolman([_spool(11, ph_slot=f"{PID}:1")])
    state = tmp_path / "printer_hardware.json"
    assert not state.exists()

    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")

    assert result["ok"] is False
    assert "hardware record" in result["error"].lower()
    assert "nothing was changed" in result["error"].lower()
    assert not state.exists()
    assert fake.spools[11]["extra"]["ph_slot"] == f'"{PID}:1"'


def test_reconcile_preserves_an_unreadable_hardware_record(tmp_path):
    """A bad local record is an operator-visible refusal, never a rebuild from slot claims."""
    fake = FakeSpoolman([_spool(11, ph_slot=f"{PID}:1")])
    state = tmp_path / "printer_hardware.json"
    original = "not json"
    state.write_text(original)

    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")

    assert result["ok"] is False
    assert "hardware record" in result["error"].lower()
    assert "nothing was changed" in result["error"].lower()
    assert state.read_text() == original
    assert fake.spools[11]["extra"]["ph_slot"] == f'"{PID}:1"'


@pytest.mark.parametrize("operation", ["unbind", "swap"])
def test_slot_mutations_refuse_a_missing_hardware_record_before_spoolman_writes(
        tmp_path, operation):
    claims = [_spool(11, ph_slot=f"{PID}:1")]
    if operation == "swap":
        claims.append(_spool(12, name="White", hex_code="FDFDFD", ph_slot=f"{PID}:2"))
    fake = FakeSpoolman(claims)
    state = tmp_path / "printer_hardware.json"

    with pytest.raises(spool_sync.SpoolError, match="hardware record"):
        if operation == "unbind":
            spool_sync.unbind_slot(1, client=fake, mr=_mr(), state_path=state,
                                   pending_path=tmp_path / "pending.json", printer_id=PID)
        else:
            spool_sync.swap_slots(1, 2, client=fake, mr=_mr(), state_path=state,
                                 pending_path=tmp_path / "pending.json", printer_id=PID)

    assert not state.exists()
    assert not any(call[0] in {"PATCH", "DELETE"} for call in fake.calls)



@pytest.mark.parametrize("record", [{}, {"filament_slots": {}}], ids=["empty", "slots-only"])
def test_reconcile_refuses_a_readable_but_incomplete_hardware_record(tmp_path, record):
    """Readable JSON is not a complete printer record unless nozzle facts are present."""
    fake = FakeSpoolman([_spool(11, ph_slot=f"{PID}:1")])
    state = tmp_path / "printer_hardware.json"
    original = json.dumps(record)
    state.write_text(original)

    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")

    assert result["ok"] is False
    assert "valid nozzle diameter" in result["error"]
    assert "nothing was changed" in result["error"].lower()
    assert json.loads(state.read_text()) == record
    assert fake.spools[11]["extra"]["ph_slot"] == f'"{PID}:1"'


def test_reconcile_seed_rolls_back_a_partial_spoolman_write(tmp_path):
    """A later slot write that fails must not leave the earlier claim behind."""

    class FailSecondSlotWrite(FakeSpoolman):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.slot_writes = 0

        def __call__(self, method, path, body=None):
            extra = (body or {}).get("extra") if isinstance(body, dict) else None
            if method == "PATCH" and isinstance(extra, dict) and extra.get("ph_slot") is not None:
                self.slot_writes += 1
                if self.slot_writes == 2:
                    raise OSError("spoolman refused the second slot write")
            return super().__call__(method, path, body)

    fake = FailSecondSlotWrite([_spool(11), _spool(12, "White", "PLA", "FFFFFF")])
    state = _state_file(tmp_path, {
        "1": _record(11),
        "2": _record(12, "White PLA", "PLA", "white", "FFFFFF"),
    })
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["assignments"] == {}
    assert result.get("seeded") is not True
    assert spool_sync.spool_ph_slot(fake.spools[11]) is None
    assert spool_sync.spool_ph_slot(fake.spools[12]) is None
    assert any("could not be written" in line for line in result["conflicts"])


@pytest.mark.parametrize("linked_id", [19, "19", "\u0661\u0669"])
def test_reconcile_reports_stale_lane_link_without_overwriting_it(tmp_path, linked_id):
    fake = FakeSpoolman([_spool(16, "Black", "PLA", "161616", ph_slot="ad5x:1")])
    state = _state_file(tmp_path, {})
    base_mr = _mr()

    def moonraker(method, path, body=None):
        if method == "GET" and path == spool_sync.LANE_DATA_PATH:
            return {"result": {"value": {"lane1": {"spool_id": linked_id}}}}
        return base_mr(method, path, body)

    mr = mock.Mock(side_effect=moonraker)
    with (mock.patch.object(spool_sync, "_lane_spool_id", wraps=spool_sync._lane_spool_id) as read_link,
          mock.patch.object(spool_sync, "_toolhead_lane_namespace", return_value=False)):
        result = spool_sync.reconcile(PID, client=fake, mr=mr, state_path=state,
                                      pending_path=tmp_path / "pending.json")

    conflict = "\n".join(result["conflicts"])
    assert f"screen lane still names spool #{linked_id}" in conflict
    # Spool 19 is not in Spoolman, so it cannot be loaded: no operator
    # question, /spool sync relinks it (#2186; the live case is in
    # tests/runtime/test_lane_conflict_question_2186.py).
    assert "Spoolman no longer has live" in conflict
    assert "Run `/spool sync`" in conflict
    assert spool_sync.open_lane_conflicts(PID, state_path=state) == {}
    read_link.assert_called_once_with(mr, 1)
    mr.assert_any_call("GET", spool_sync.LANE_DATA_PATH, None)
    assert any("Slot 1: pushed" in line for line in result["screens"])
    # Screen G-code and usage updates are allowed; database mutations are not.
    assert not [
        call for call in mr.call_args_list
        if call.args[0] != "GET" and call.args[1].startswith("/server/database/item")
    ]
    assert result["assignments"] == {1: 16}


@pytest.mark.parametrize(
    "lane_response",
    [
        None,
        {"result": "unexpected"},
        {"result": {"value": {}}},
        {"result": {"value": {"lane1": {}}}},
        {"result": {"value": {"lane1": {"spool_id": None}}}},
        {"result": {"value": {"lane1": {"spool_id": "unknown"}}}},
        {"result": {"value": {"lane1": {"spool_id": "\u00b2"}}}},
        {"result": {"value": {"lane1": {"spool_id": "16"}}}},
        {"result": {"value": {"lane1": {"spool_id": "\u0661\u0666"}}}},
        {"result": {"value": {"lane1": {"spool_id": 16}}}},
        OSError("lane database unavailable"),
    ],
    ids=["missing-response", "malformed-result", "missing-lane", "missing-id",
         "null-id", "invalid-id", "non-convertible-digit", "matching-string-id",
         "matching-unicode-id", "matching-id", "read-error"],
)
def test_reconcile_does_not_report_stale_link_without_readable_mismatch(tmp_path, lane_response):
    fake = FakeSpoolman([_spool(16, ph_slot="ad5x:1")])
    state = _state_file(tmp_path, {})
    base_mr = _mr()

    def moonraker(method, path, body=None):
        if method == "GET" and path == spool_sync.LANE_DATA_PATH:
            if isinstance(lane_response, Exception):
                raise lane_response
            return lane_response
        return base_mr(method, path, body)

    mr = mock.Mock(side_effect=moonraker)
    with mock.patch.object(spool_sync, "_toolhead_lane_namespace", return_value=False):
        result = spool_sync.reconcile(PID, client=fake, mr=mr, state_path=state,
                                      pending_path=tmp_path / "pending.json")

    assert result["ok"] is True
    assert result["assignments"] == {1: 16}
    assert len(result["screens"]) == 1
    assert result["screens"][0].startswith("Slot 1: pushed")
    mr.assert_any_call("GET", spool_sync.LANE_DATA_PATH, None)
    assert not any("screen lane still names spool" in line for line in result["conflicts"])
    assert not [
        call for call in mr.call_args_list
        if call.args[0] != "GET" and call.args[1].startswith("/server/database/item")
    ]


def test_reconcile_rebuilds_the_cache_from_spoolman(tmp_path):
    fake = FakeSpoolman([
        _spool(11, ph_slot="ad5x:1"),
        _spool(12, "White", "PLA", "FFFFFF", ph_slot="ad5x:2"),
        _spool(13, "Other printer", "PLA", "222222", ph_slot="other:1"),
    ])
    state = _state_file(tmp_path, {"1": _record(99, "Gone PLA")})
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["ok"] is True and result["seeded"] is False
    assert result["assignments"] == {1: 11, 2: 12}
    saved = json.loads(state.read_text())["filament_slots"]
    assert saved["1"]["spoolman_id"] == 11 and saved["1"]["name"] == "Black PLA"
    assert saved["2"]["spoolman_id"] == 12
    assert any("Slot 1: pushed" in line for line in result["screens"])


def test_reconcile_names_two_spools_claiming_one_slot(tmp_path):
    fake = FakeSpoolman([
        _spool(11, ph_slot="ad5x:1"),
        _spool(13, "Green", "PLA", "00FF00", ph_slot="ad5x:1"),
    ])
    state = _state_file(tmp_path, {"1": _record(11)})
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["assignments"] == {}
    conflict = "\n".join(result["conflicts"])
    assert "#11" in conflict and "#13" in conflict and "both claim" in conflict
    # Neither was picked: the local record for the slot is left as it was.
    assert json.loads(state.read_text())["filament_slots"]["1"]["spoolman_id"] == 11
    assert "both claim" in spool_sync.reconcile_text(result)


def test_reconcile_names_and_clears_an_archived_spools_claim(tmp_path):
    fake = FakeSpoolman([
        _spool(11, ph_slot="ad5x:1"),
        _spool(14, "Used Up", "PLA", "333333", archived=True, ph_slot="ad5x:2"),
    ])
    state = _state_file(tmp_path, {})
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["assignments"] == {1: 11}
    conflict = "\n".join(result["conflicts"])
    assert "#14" in conflict and "archived" in conflict
    assert fake.spools[14]["extra"]["ph_slot"] is None
    assert "2" not in json.loads(state.read_text())["filament_slots"]


def test_reconcile_names_a_local_spool_spoolman_no_longer_has(tmp_path):
    fake = FakeSpoolman([_spool(11, ph_slot="ad5x:1")])
    state = _state_file(tmp_path, {"3": _record(99, "Deleted PLA")})
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert any("#99" in c and "no longer" in c for c in result["conflicts"])
    assert "3" not in json.loads(state.read_text())["filament_slots"]


def test_reconcile_names_an_identity_cross_check_mismatch(tmp_path):
    fake = FakeSpoolman([_spool(11, ph_slot="ad5x:1")])
    state = _state_file(tmp_path, {"1": _record(11, "Pink PETG", "PETG", "pink", "F95D73")})
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["assignments"] == {1: 11}
    assert any("PETG" in c for c in result["conflicts"])
    # Spoolman still wins the rebuild.
    assert json.loads(state.read_text())["filament_slots"]["1"]["material"] == "PLA"


def test_reconcile_is_idempotent(tmp_path):
    fake = FakeSpoolman([
        _spool(11, ph_slot="ad5x:1"),
        _spool(12, "White", "PLA", "FFFFFF", ph_slot="ad5x:2"),
    ])
    state = _state_file(tmp_path, {})
    kwargs = dict(client=fake, mr=_mr(), state_path=state, pending_path=tmp_path / "pending.json")
    first = spool_sync.reconcile(PID, **kwargs)
    assert first["ok"] is True
    after_first = state.read_text()
    fake.calls.clear()
    second = spool_sync.reconcile(PID, **kwargs)
    assert second["ok"] is True and second["changed"] is False
    assert second["assignments"] == first["assignments"]
    assert not any(c[0] == "PATCH" for c in fake.calls)
    assert state.read_text() == after_first


def test_reconcile_with_spoolman_down_leaves_the_cache_untouched(tmp_path):
    fake = FakeSpoolman([_spool(11, ph_slot="ad5x:1")])
    fake.down = True
    state = _state_file(tmp_path, {"1": _record(11)})
    before = state.read_text()
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["ok"] is False
    assert "Spoolman did not answer" in spool_sync.reconcile_text(result)
    assert state.read_text() == before


def test_reconcile_derives_the_default_printer_from_config():
    fake = FakeSpoolman()
    fake.down = True
    result = spool_sync.reconcile(client=fake, mr=_mr())
    assert result["printer_id"] == spool_sync._default_printer_id()
    assert result["printer_id"] is not None


# ---------------------------------------------------------------- Codex P1 fixes on PR #802

def test_reconcile_seeds_a_second_printer_after_the_first_created_values(tmp_path):
    # Two printers share one Spoolman: printer A already has ph_slot values,
    # newly added printer B has none. B's reconcile must seed Spoolman from
    # its own cache, not rebuild it away to empty.
    fake = FakeSpoolman(spools=[
        _spool(11, ph_slot="printera:1"),
        _spool(21, name="White", hex_code="FFFFFF"),
    ])
    state_b = _state_file(tmp_path, {"2": _record(21, name="White PLA", color="white", hex_code="FFFFFF")})
    result = spool_sync.reconcile("printerb", client=fake, mr=_mr(), state_path=state_b,
                                  pending_path=tmp_path / "pending.json")
    assert result["ok"] is True
    assert result["assignments"] == {2: 21}
    assert spool_sync.spool_ph_slot(fake.spools[21]) == ("printerb", 2)
    saved = json.loads(state_b.read_text())
    assert saved["filament_slots"]["2"]["spoolman_id"] == 21
    assert "ph_slot_migrated" not in saved


def test_reconcile_does_not_resurrect_a_cleared_assignment(tmp_path):
    fake = FakeSpoolman(spools=[_spool(5)])
    state = _state_file(tmp_path, {"1": _record(5)})
    first = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                 pending_path=tmp_path / "pending.json")
    assert first["assignments"] == {1: 5}
    # The operator clears the slot: no claim in Spoolman and nothing in the
    # cache. With no marker kept, the empty cache must not seed it back.
    fake.spools[5]["extra"] = {}
    state.write_text(json.dumps({"nozzle": {"diameter_mm": 0.4}, "spool": {}, "filament_slots": {}}))
    fake.calls.clear()
    second = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert second["assignments"] == {} and second["seeded"] is False
    assert not any(c[0] == "PATCH" for c in fake.calls)
    saved = json.loads(state.read_text())
    assert saved["filament_slots"] == {}


def test_reconcile_seeding_never_takes_a_spool_another_printer_claims(tmp_path):
    # A stale cache entry on a printer with no claims must not move a spool
    # Spoolman assigns elsewhere: that seeding now runs on every reconcile.
    fake = FakeSpoolman(spools=[_spool(11, ph_slot="printera:1"), _spool(12, "White", "PLA", "FFFFFF")])
    state = _state_file(tmp_path, {"1": _record(11), "2": _record(12, "White PLA", "PLA", "white", "FFFFFF")})
    result = spool_sync.reconcile("printerb", client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["assignments"] == {2: 12}
    assert spool_sync.spool_ph_slot(fake.spools[11]) == ("printera", 1)
    assert any("#11" in c and "printera:1" in c for c in result["conflicts"])


def test_reconcile_carries_a_slot_replacement_into_the_active_spool(tmp_path):
    fake = FakeSpoolman(spools=[
        _spool(11, name="Old", hex_code="111111"),
        _spool(12, name="Bronze", hex_code="CD7F32", ph_slot="ad5x:1"),
    ])
    path = tmp_path / "printer_hardware.json"
    path.write_text(json.dumps({
        "nozzle": {"diameter_mm": 0.4},
        "spool": {"spoolman_id": 11, "name": "Old"},
        "filament_slots": {"1": _record(11, name="Old PLA", color="old", hex_code="111111")},
    }))
    active = [11]
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(active), state_path=path,
                                  pending_path=tmp_path / "pending.json")
    assert result["assignments"] == {1: 12}
    saved = json.loads(path.read_text())
    assert saved["spool"]["spoolman_id"] == 12
    assert saved["spool"]["name"] == "Bronze"
    # Usage repair no longer counts the displaced spool as loaded.
    assert active[0] == 12


def _stranded(monkeypatch):
    """load_state refuses the way printer_state does for a root-only record (#1817 D)."""
    from print_handy.state_layout import StrandedStateError
    message = "printer_hardware.json is still at the old root: mkdir -p printers/ad5x && mv a b"

    def refuse(*_a, **_k):
        raise StrandedStateError(message)

    saved = []
    monkeypatch.setattr(spool_sync, "load_state", refuse)
    monkeypatch.setattr(spool_sync, "save_state", lambda *a, **k: saved.append((a, k)))
    return message, saved


def test_reconcile_never_rebuilds_over_a_stranded_hardware_record(tmp_path, monkeypatch):
    """B1: the startup reconcile must not write a slots-only record over the real one."""
    message, saved = _stranded(monkeypatch)
    fake = FakeSpoolman([_spool(11, ph_slot="ad5x:1")])
    state = tmp_path / "printers" / PID / "printer_hardware.json"
    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")
    assert result["ok"] is False
    assert "mv" in result["error"] and message in result["error"]
    assert saved == []
    assert not state.exists()


def test_outside_spoolman_sync_never_writes_over_a_stranded_hardware_record(tmp_path, monkeypatch):
    message, saved = _stranded(monkeypatch)
    fake = FakeSpoolman([_spool(11, ph_slot="ad5x:1")])
    state = tmp_path / "printers" / PID / "printer_hardware.json"
    result = spool_sync.sync_external_spoolman(PID, client=fake, mr=_mr(), state_path=state,
                                               pending_path=tmp_path / "pending.json")
    assert message in (result.get("error") or "")
    assert saved == []
    assert not state.exists()


@pytest.mark.parametrize("payload, expected_detail", [
    ({"nozzle": {"diameter_mm": 0.4}, "filament_slots": []}, "filament_slots"),
    ([], "json object"),
])
def test_reconcile_reports_validation_refusal_instead_of_unreadable(tmp_path, payload, expected_detail):
    fake = FakeSpoolman([_spool(11, ph_slot=f"{PID}:1")])
    state = tmp_path / "printer_hardware.json"
    original = json.dumps(payload)
    state.write_text(original)

    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")

    assert result["ok"] is False
    error = result["error"].lower()
    assert "unreadable" not in error
    assert expected_detail in error
    assert "nothing was changed" in error
    assert state.read_text() == original
    assert fake.spools[11]["extra"]["ph_slot"] == f'"{PID}:1"'

    state.write_text("not json")
    bad_json = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                    pending_path=tmp_path / "pending.json")
    assert bad_json["ok"] is False and "unreadable" in bad_json["error"].lower()


def test_reconcile_reports_invalid_utf8_record_as_unreadable(tmp_path):
    """UnicodeDecodeError is a ValueError, but it is an unreadable record, not a validation refusal."""
    fake = FakeSpoolman([_spool(11, ph_slot=f"{PID}:1")])
    state = tmp_path / "printer_hardware.json"
    original = b'{"nozzle": "\xff\xfe"}'
    state.write_bytes(original)

    result = spool_sync.reconcile(PID, client=fake, mr=_mr(), state_path=state,
                                  pending_path=tmp_path / "pending.json")

    assert result["ok"] is False
    assert "unreadable" in result["error"].lower()
    assert "nothing was changed" in result["error"].lower()
    assert state.read_bytes() == original
    assert fake.spools[11]["extra"]["ph_slot"] == f'"{PID}:1"'
