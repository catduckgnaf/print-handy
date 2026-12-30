"""Bed preheat while slicing: heats only on the operator's word, never anyone else's heat.

Everything runs against an in-memory fake Moonraker; no printer is contacted. These are
simulated results, not physical observations: whether the U1's PRINT_START then waits less is
for the bench (the start G-code's own M190 sees a warm bed).
"""
import ast
import asyncio
import inspect
import textwrap
from types import SimpleNamespace as S

import pytest

from print_handy.core import prepared_intake
from print_handy.launch import preheat
from print_handy.runtime import print_next


class FakeMoonraker:
    def __init__(self, state="standby", bed=0.0, nozzle=0.0, busy="Idle"):
        self.status = {"print_stats": {"state": state}, "idle_timeout": {"state": busy},
                       "heater_bed": {"target": bed}, "extruder": {"target": nozzle}}
        self.scripts = []

    def query(self, path):
        return {k: dict(v) for k, v in self.status.items()}

    def script(self, gcode):
        self.scripts.append(gcode)
        if gcode.startswith("M140 S"):
            self.status["heater_bed"]["target"] = float(gcode.split("S", 1)[1])


@pytest.fixture(autouse=True)
def no_leftover_preheats():
    preheat._active.clear()
    yield
    preheat._active.clear()


def _session(fake, target=60.0, printer_id="snapmaker-u1", ceiling=None):
    return preheat.BedPreheat(printer_id, target, query=fake.query, script=fake.script,
                              ceiling_refusal=ceiling)


def test_bed_target_is_the_lowest_material_bed_and_unknown_refuses():
    view = {"material_temps": {"PLA": {"nozzle": 215, "bed": 55}}}
    assert preheat.bed_target_c(["PLA"], view) == 55
    assert preheat.bed_target_c(["PLA", "PETG"], view) == 55  # never above what one tool wants
    assert preheat.bed_target_c(["PETG"]) == 85
    assert preheat.bed_target_c([]) is None
    assert preheat.bed_target_c(["PLA", "unobtainium"]) is None


def test_materials_come_from_the_color_decisions_else_the_loaded_spool():
    job = {"color_decisions": {"choices": {"part:1": {"slot": 4, "material": "PLA"},
                                           "part:2": {"slot": 2, "material": "PETG"}}}}
    assert sorted(preheat.materials_of(job)) == ["PETG", "PLA"]
    assert preheat.materials_of({}, {"spool": {"material": "PLA"}}) == ["PLA"]
    # One color for everything: that spool's material, not every loaded slot's.
    one = {"color_decisions": {"mode": "single_color", "selection": {"slot": 2, "material": "PETG"}}}
    assert preheat.materials_of(one, {"filament_slots": {"1": {"material": "PLA"}}}) == ["PETG"]
    assert preheat.materials_of({}, {}) == []


def test_heats_the_bed_only_never_the_nozzle():
    fake = FakeMoonraker()
    note = _session(fake).heat()
    assert fake.scripts == ["M140 S60"] and "60" in note
    assert not any(s.startswith(("M104", "M109")) for s in fake.scripts)


def test_preheat_is_rejected_for_octoprint(monkeypatch, tmp_path):
    from print_handy import settings

    local = tmp_path / "octoprint.yaml"
    local.write_text("printers:\n  - id: octo\n    model: octoprint.ender3\n"
                     "    octoprint_url: http://octoprint.test\n")
    data = settings.load(home=settings.HOME, local=local, environ={})
    monkeypatch.setattr(settings, "current", lambda: data)
    with pytest.raises(preheat.PreheatRefused, match="only Moonraker"):
        preheat.BedPreheat.for_printer("octo", ["PLA"])


@pytest.mark.parametrize("kw", [
    {"state": "printing"}, {"state": "paused"}, {"state": "error"},
    {"busy": "Printing"}, {"bed": 70.0}, {"nozzle": 200.0},
])
def test_never_heats_a_busy_or_already_heating_printer(kw):
    fake = FakeMoonraker(**kw)
    with pytest.raises(preheat.PreheatRefused):
        _session(fake).heat()
    assert fake.scripts == []


def test_one_preheat_per_printer_and_the_ceiling_is_respected():
    first, second = FakeMoonraker(), FakeMoonraker()
    _session(first).heat()
    with pytest.raises(preheat.PreheatRefused, match="another job"):
        _session(second).heat()
    with pytest.raises(preheat.PreheatRefused, match="ceiling"):
        _session(FakeMoonraker(), printer_id="other",
                 ceiling=lambda c: "the bed target is above this printer's ceiling").heat()


def test_hand_off_returns_the_target_to_zero_before_the_start():
    fake = FakeMoonraker()
    session = _session(fake)
    session.heat()
    session.hand_off()
    assert fake.scripts == ["M140 S60", "M140 S0"] and session.done
    session.cancel("late")  # after hand-off nothing more is sent
    assert fake.scripts == ["M140 S60", "M140 S0"]


def test_cancel_never_turns_off_someone_elses_heat():
    fake = FakeMoonraker()
    session = _session(fake)
    session.heat()
    fake.status["print_stats"]["state"] = "printing"  # another start took the printer
    assert session.cancel("timeout") is False
    fake2 = FakeMoonraker()
    session2 = _session(fake2, printer_id="p2")
    session2.heat()
    fake2.status["heater_bed"]["target"] = 100.0  # someone changed the target on the screen
    assert session2.cancel("timeout") is False
    assert fake2.scripts == ["M140 S60"]


class FlakyMoonraker(FakeMoonraker):
    """Reads fail the first ``failures`` times, as an unreachable printer would."""

    def __init__(self, failures, **kw):
        super().__init__(**kw)
        self.failures = failures

    def query(self, path):
        if self.failures > 0:
            self.failures -= 1
            raise OSError("printer unreachable")
        return super().query(path)


def test_a_failed_release_stays_retryable_until_it_succeeds():
    fake = FlakyMoonraker(0)
    session = _session(fake)
    session.heat()
    fake.failures = 1
    with pytest.raises(OSError):
        session.cancel("timeout")
    assert not session.done and session.heating and preheat._active["snapmaker-u1"] is session
    assert session.cancel("timeout") is True
    assert fake.scripts == ["M140 S60", "M140 S0"] and session.done
    assert "snapmaker-u1" not in preheat._active


def test_settle_retries_a_failed_release(monkeypatch):
    monkeypatch.setattr(prepared_intake, "PREHEAT_RELEASE_RETRY_S", 0)
    fake = FlakyMoonraker(0)
    session = _session(fake)
    session.heat()
    fake.failures = 2
    asyncio.run(prepared_intake._settle_preheat({"session": session}, "timeout"))
    assert fake.scripts == ["M140 S60", "M140 S0"] and session.done and not session.abandoned


def test_an_abandoned_release_is_retried_by_the_next_preheat(monkeypatch):
    monkeypatch.setattr(prepared_intake, "PREHEAT_RELEASE_RETRY_S", 0)
    old_fake = FlakyMoonraker(0)
    old = _session(old_fake)
    old.heat()
    old_fake.failures = prepared_intake.PREHEAT_RELEASE_TRIES
    asyncio.run(prepared_intake._settle_preheat({"session": old}, "timeout"))
    assert old.abandoned and not old.done and preheat._active["snapmaker-u1"] is old
    # Still unreachable: the new preheat refuses rather than heat over it.
    old_fake.failures = 1
    with pytest.raises(preheat.PreheatRefused, match="could not be turned off"):
        _session(FakeMoonraker()).heat()
    # Reachable again: the old heat goes off first, then the new one may heat.
    new_fake = FakeMoonraker()
    _session(new_fake).heat()
    assert old.done and old_fake.scripts == ["M140 S60", "M140 S0"]
    assert new_fake.scripts == ["M140 S60"]


def test_a_heat_command_that_lands_but_errors_is_owned_and_turned_off():
    class LandsThenErrors(FakeMoonraker):
        def script(self, gcode):
            super().script(gcode)
            if gcode == "M140 S60":
                raise OSError("reply lost")

    fake = LandsThenErrors()
    session = _session(fake)
    with pytest.raises(OSError):
        session.heat()
    assert session.heating and preheat._active["snapmaker-u1"] is session
    asyncio.run(prepared_intake._settle_preheat({"session": session}, "the heat command failed"))
    assert fake.scripts == ["M140 S60", "M140 S0"] and fake.status["heater_bed"]["target"] == 0.0
    assert session.done and "snapmaker-u1" not in preheat._active


def test_a_heat_command_that_never_landed_is_released_without_a_reset():
    class Refuses(FakeMoonraker):
        def script(self, gcode):
            self.scripts.append(gcode)
            raise OSError("connection refused")

    fake = Refuses()
    session = _session(fake)
    with pytest.raises(OSError):
        session.heat()
    asyncio.run(prepared_intake._settle_preheat({"session": session}, "the heat command failed"))
    assert fake.scripts == ["M140 S60"] and session.done and "snapmaker-u1" not in preheat._active


def test_settle_to_slice_only_lowers():
    fake = FakeMoonraker()
    session = _session(fake, target=60)
    session.heat()
    session.settle_to_slice(65)
    session.settle_to_slice(None)
    assert fake.scripts == ["M140 S60"]
    session.settle_to_slice(55)
    assert fake.scripts == ["M140 S60", "M140 S55"] and session.target_c == 55


def test_a_lowered_target_that_lands_with_an_error_is_still_turned_off():
    class LandsThenErrors(FakeMoonraker):
        def script(self, gcode):
            super().script(gcode)
            if gcode == "M140 S55":
                raise OSError("reply lost")

    fake = LandsThenErrors()
    session = _session(fake, target=60)
    session.heat()
    with pytest.raises(OSError):
        session.settle_to_slice(55)
    assert fake.status["heater_bed"]["target"] == 55.0
    assert session.cancel("intake ended") is True
    assert fake.scripts[-1] == "M140 S0" and fake.status["heater_bed"]["target"] == 0.0


def test_an_ignored_lower_keeps_the_old_target_and_is_still_turned_off():
    class IgnoresLower(FakeMoonraker):
        def script(self, gcode):
            if gcode == "M140 S55":
                self.scripts.append(gcode)
                return
            super().script(gcode)

    fake = IgnoresLower()
    session = _session(fake, target=60)
    session.heat()
    session.settle_to_slice(55)
    assert session.target_c == 60  # not confirmed, so not taken as the new target
    assert session.cancel("intake ended") is True
    assert fake.status["heater_bed"]["target"] == 0.0


def test_sliced_bed_reads_the_start_sequence(tmp_path):
    plate = tmp_path / "plate_1.gcode"
    plate.write_text("; head\nPRINT_START BED_TEMP=58 EXTRUDER_TEMP=215\nG1 X1\n")
    assert preheat.sliced_bed_c(plate) == 58
    assert preheat.sliced_bed_c(tmp_path / "missing.gcode") is None


def test_intake_hands_off_before_print_now_and_settles_when_no_start(monkeypatch):
    fake = FakeMoonraker()
    session = _session(fake)
    session.heat()
    seen = []

    async def start(target):
        seen.append(list(fake.scripts))
        return False, "REFUSED: printer is offline/unreachable. Nothing uploaded or started."
    monkeypatch.setattr(print_next, "start", start)

    async def run():
        token = prepared_intake._PREHEAT.set({"session": session})
        try:
            return await prepared_intake._start_after_preheat({"gcode": "x"})
        finally:
            prepared_intake._PREHEAT.reset(token)
    ok, _ = asyncio.run(run())
    assert not ok and seen == [["M140 S60", "M140 S0"]]


def _start_with(session, monkeypatch):
    started = []

    async def start(target):
        started.append(target)
        return True, "START OK"
    monkeypatch.setattr(print_next, "start", start)

    async def run():
        token = prepared_intake._PREHEAT.set({"session": session})
        try:
            return await prepared_intake._start_after_preheat({"gcode": "x"})
        finally:
            prepared_intake._PREHEAT.reset(token)
    return asyncio.run(run()), started


def test_a_failed_hand_off_refuses_the_start_and_stays_retryable(monkeypatch):
    monkeypatch.setattr(prepared_intake, "PREHEAT_HANDOFF_RETRY_S", 0)
    fake = FlakyMoonraker(0)
    session = _session(fake)
    session.heat()
    fake.failures = prepared_intake.PREHEAT_HANDOFF_TRIES
    (ok, detail), started = _start_with(session, monkeypatch)
    assert not ok and started == [] and fake.scripts == ["M140 S60"]
    assert prepared_intake._safe_preupload_refusal(detail)
    assert not session.done and preheat._active["snapmaker-u1"] is session
    # The intake's own cleanup then turns the heat off.
    asyncio.run(prepared_intake._settle_preheat({"session": session}, "start refused"))
    assert fake.scripts == ["M140 S60", "M140 S0"] and session.done


def test_a_hand_off_that_recovers_on_retry_starts(monkeypatch):
    monkeypatch.setattr(prepared_intake, "PREHEAT_HANDOFF_RETRY_S", 0)
    fake = FlakyMoonraker(0)
    session = _session(fake)
    session.heat()
    fake.failures = prepared_intake.PREHEAT_HANDOFF_TRIES - 1
    (ok, _), started = _start_with(session, monkeypatch)
    assert ok and started == [{"gcode": "x"}]
    assert fake.scripts == ["M140 S60", "M140 S0"] and session.done


@pytest.mark.parametrize("change", ["busy", "target"])
def test_a_hand_off_that_cannot_confirm_a_cold_bed_refuses_the_start(monkeypatch, change):
    fake = FakeMoonraker()
    session = _session(fake)
    session.heat()
    if change == "busy":
        fake.status["print_stats"]["state"] = "printing"  # another start took the printer
    else:
        fake.status["heater_bed"]["target"] = 100.0  # someone changed the target on the screen
    (ok, detail), started = _start_with(session, monkeypatch)
    assert not ok and started == [] and prepared_intake._safe_preupload_refusal(detail)
    assert fake.scripts == ["M140 S60"]  # their heat is left alone


def test_a_hand_off_whose_read_back_failed_still_counts_the_landed_reset(monkeypatch):
    monkeypatch.setattr(prepared_intake, "PREHEAT_HANDOFF_RETRY_S", 0)

    class ReadBackFails(FakeMoonraker):
        def query(self, path):
            if self.scripts[-1:] == ["M140 S0"] and not getattr(self, "failed", False):
                self.failed = True
                raise OSError("read-back lost")
            return super().query(path)

    fake = ReadBackFails()
    session = _session(fake)
    session.heat()
    (ok, _), started = _start_with(session, monkeypatch)
    assert ok and started == [{"gcode": "x"}] and fake.scripts == ["M140 S60", "M140 S0"]


def test_a_reset_that_does_not_take_stays_retryable(monkeypatch):
    monkeypatch.setattr(prepared_intake, "PREHEAT_RELEASE_RETRY_S", 0)

    class IgnoresFirstReset(FakeMoonraker):
        def script(self, gcode):
            if gcode == "M140 S0" and not getattr(self, "ignored", False):
                self.ignored = True
                self.scripts.append(gcode)  # sent, but the printer keeps its target
                return
            super().script(gcode)

    fake = IgnoresFirstReset()
    session = _session(fake)
    session.heat()
    with pytest.raises(RuntimeError, match="still 60"):
        session.cancel("timeout")
    assert not session.done and session.heating and preheat._active["snapmaker-u1"] is session
    asyncio.run(prepared_intake._settle_preheat({"session": session}, "timeout"))
    assert session.done and fake.status["heater_bed"]["target"] == 0.0
    assert "snapmaker-u1" not in preheat._active


def test_intake_end_without_a_start_turns_the_heat_off():
    fake = FakeMoonraker()
    session = _session(fake)
    session.heat()
    asyncio.run(prepared_intake._settle_preheat({"session": session}, "cancelled"))
    assert fake.scripts == ["M140 S60", "M140 S0"]
    asyncio.run(prepared_intake._settle_preheat({"session": None}, "nothing"))
    asyncio.run(prepared_intake._settle_preheat(None, "nothing"))


def test_prepare_link_settles_a_preheat_however_the_intake_ends(monkeypatch):
    fake = FakeMoonraker()
    session = _session(fake)

    async def intake(*args, **kwargs):
        prepared_intake._PREHEAT.get()["session"] = session
        session.heat()
        raise RuntimeError("slice failed")
    monkeypatch.setattr(prepared_intake, "_prepare_link_intake", intake)
    with pytest.raises(RuntimeError):
        asyncio.run(prepared_intake.prepare_link(S(text=""), None, {}, None, timeout=1))
    assert fake.scripts == ["M140 S60", "M140 S0"]


def test_no_offer_for_scripted_adapters_or_without_a_printer():
    holder = {}
    adapter = S(picks=[], sent=[])

    async def run(pid):
        token = prepared_intake._PREHEAT.set({"session": None})
        try:
            await prepared_intake._offer_preheat(adapter, S(chat_id="c"), "k", None, pid, {}, {}, holder)
        finally:
            prepared_intake._PREHEAT.reset(token)
    asyncio.run(run(None))
    asyncio.run(run("snapmaker-u1"))
    assert "cid" not in holder


def test_before_colors_the_loaded_slots_set_the_target_materials():
    state = {"filament_slots": {"1": {"material": "PETG"}, "4": {"material": "PLA"}, "2": {}},
             "spool": {"material": "ABS"}}
    assert sorted(preheat.materials_of({}, state)) == ["PETG", "PLA"]
    assert preheat.bed_target_c(preheat.materials_of({}, state)) == 60  # the lowest, PLA


class _Session:
    def __init__(self):
        self.target_c, self.heated, self.done, self.heating = 60.0, 0, False, False

    def check(self):
        return None

    def heat(self):
        self.heated += 1
        self.heating = True
        return "Bed heating to 60 °C."

    def cancel(self, reason=""):
        self.done = True


class _Adapter:
    def __init__(self):
        self.clarify, self.sent, self.retired, self.deleted = [], [], [], []

    async def send_clarify(self, **kw):
        self.clarify.append(kw)
        return S(success=True, message_id="m1")

    async def send(self, **kw):
        self.sent.append(kw.get("content"))

    async def retire_prompt(self, cid):
        self.retired.append(cid)

    async def delete_message(self, chat_id, message_id, metadata=None):
        self.deleted.append((chat_id, message_id))
        return True


def _run_offer(monkeypatch, press):
    from print_handy.core.prompts import gateway
    session = _Session()
    monkeypatch.setattr(preheat.BedPreheat, "for_printer", classmethod(lambda cls, pid, mats: session))
    adapter = _Adapter()

    async def run():
        box = {"session": None}
        token = prepared_intake._PREHEAT.set(box)
        try:
            await prepared_intake._open_preheat_offer(adapter, S(chat_id="c"), "k", None, "snapmaker-u1", {}, {})
            first = box["offer"]
            # The offer is posted before the open returns: the next question lands below it.
            assert adapter.clarify, "the next question could post before the preheat offer"
            await prepared_intake._open_preheat_offer(adapter, S(chat_id="c"), "k", None, "snapmaker-u1", {}, {})
            assert box["offer"] is first  # one offer per intake
            for _ in range(200):
                if box["holder"].get("cid") and adapter.clarify:
                    break
                await asyncio.sleep(0.01)
            cid = box["holder"]["cid"]
            if press:
                gateway().resolve_gateway_clarify(cid, prepared_intake.PREHEAT_LABEL)
                await asyncio.wait_for(asyncio.shield(first), 5)
            await prepared_intake._close_box_offer(adapter)
            await prepared_intake._open_preheat_offer(adapter, S(chat_id="c"), "k", None, "snapmaker-u1", {}, {})
            assert box["offer"] is first  # closed for good: never offered again
            return box, cid
        finally:
            prepared_intake._PREHEAT.reset(token)
    box, cid = asyncio.run(run())
    return session, adapter, box, cid


def test_unanswered_offer_retires_when_the_ready_question_is_answered(monkeypatch):
    session, adapter, box, cid = _run_offer(monkeypatch, press=False)
    assert session.heated == 0 and box["session"] is None
    assert adapter.retired == [cid]
    assert adapter.clarify[0]["choices"] == [prepared_intake.PREHEAT_LABEL]
    # Taken out of the chat, so it does not sit above the Ready question's own bed-clear line.
    assert adapter.deleted == [("c", "m1")]


@pytest.mark.parametrize("can_delete", [True, False])
def test_an_unanswered_offer_without_retirable_buttons_is_deleted_or_explained(can_delete):
    """Telegram, Matrix and web chat have no retire_prompt: their offer used to stay with live-looking buttons."""
    done = []

    class Chat:
        async def delete_message(self, chat_id, message_id, metadata=None):
            done.append(("delete", message_id))
            return can_delete

        async def close_prompt(self, cid, note):
            done.append(("close", note))

    asyncio.run(prepared_intake._remove_preheat_offer(Chat(), "cid", {"message_id": "m1", "chat_id": "c"}))
    assert done == [("delete", "m1")] + ([] if can_delete else [("close", "Not needed any more. The bed was not heated.")])


def test_the_offer_still_asks_for_the_bed_and_says_what_heats(monkeypatch):
    _session_, adapter, _box, _cid = _run_offer(monkeypatch, press=False)
    question = adapter.clarify[0]["question"]
    assert "Is the bed clear?" in question and "warm the bed to 60 °C" in question
    assert "turns off again if you don't print" in question and "nozzle" not in question


def test_pressing_the_offer_heats_and_hands_the_session_to_the_intake(monkeypatch):
    session, adapter, box, cid = _run_offer(monkeypatch, press=True)
    assert session.heated == 1 and box["session"] is session
    # Its answer line says so; a separate "Bed heating" post landed under the next question.
    assert adapter.sent == []
    assert adapter.retired == [] and adapter.deleted == []  # an answered prompt stays as answered


def _start_calls(func):
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "start" and getattr(f.value, "id", "") == "print_next":
                names.append("print_next.start")
            elif isinstance(f, ast.Name) and f.id == "_start_after_preheat":
                names.append("_start_after_preheat")
    return names


def test_every_link_intake_start_goes_through_the_preheat_hand_off():
    """The link intake (the only flow that offers a preheat) starts prints in one place, the
    loop after the Ready answer; it must hand the preheat off there, never call print-now directly."""
    calls = _start_calls(prepared_intake._prepare_link)
    assert calls and set(calls) == {"_start_after_preheat"}


class KlipperBlip(FakeMoonraker):
    """Klipper's idle_timeout reads "Printing" for a moment after any heater command."""

    def __init__(self, blips, **kw):
        super().__init__(**kw)
        self.blips_left = 0
        self.blips = blips

    def script(self, gcode):
        super().script(gcode)
        self.blips_left = self.blips

    def query(self, path):
        status = super().query(path)
        if self.blips_left:
            self.blips_left -= 1
            status["idle_timeout"]["state"] = "Printing"
        return status


def test_hand_off_waits_out_klippers_busy_blip_after_its_own_reset(monkeypatch):
    # Snapmaker U1, 2026-12-19: the read-back right after M140 S0 saw idle_timeout "Printing"
    # and the start was refused for a reset the hand-off itself had sent.
    monkeypatch.setattr(preheat, "RESET_SETTLE_S", 0)
    fake = KlipperBlip(blips=0)
    session = _session(fake)
    session.heat()
    fake.blips = 3
    assert session.hand_off() is True
    assert fake.scripts == ["M140 S60", "M140 S0"] and session.cold


def test_hand_off_still_refuses_when_the_printer_stays_busy(monkeypatch):
    monkeypatch.setattr(preheat, "RESET_SETTLE_S", 0)
    fake = KlipperBlip(blips=0)
    session = _session(fake)
    session.heat()
    fake.blips = preheat.RESET_SETTLE_READS + 5
    assert session.hand_off() is False
    assert "printing" in session.readback and "bed target 0" in session.readback


def test_a_hand_off_refusal_names_what_the_printer_read_back(monkeypatch):
    monkeypatch.setattr(preheat, "RESET_SETTLE_S", 0)
    fake = KlipperBlip(blips=0)
    session = _session(fake)
    session.heat()
    fake.blips = preheat.RESET_SETTLE_READS + 5
    (ok, detail), started = _start_with(session, monkeypatch)
    assert not ok and started == [] and prepared_intake._safe_preupload_refusal(detail)
    assert "busy or its bed target was changed" not in detail
    text = prepared_intake._launch_refusal_text(detail)
    assert text.startswith("Didn't start: before starting I turn my bed preheat back over")
    assert "bed target 0" in text and "press Retry" in text


def test_cool_plate_preheats_pla_at_the_cool_plate_target():
    view = {"printer": {"build_plate": "cool_plate"},
            "material_temps": {"PLA": {"nozzle": 215, "bed": 60}}}
    assert preheat.bed_target_c(["PLA"], view) == 35
    assert preheat.bed_target_c(["TPU"], view) == 30
