"""#2328: a U1 is told which heads to prime and to probe the bed before a plain Moonraker start."""
import pytest

from print_handy import printers
from print_handy.printers.base import PrinterAdapter
from print_handy.printers.snapmaker import print_task

COMMANDS = {print_task.USED_HEADS: {}, print_task.PREFERENCES: {}}


class Firmware:
    """The print task of Snapmaker's firmware, with what a test wants wrong about it."""

    def __init__(self, commands=COMMANDS, used=(False,) * 4, mesh=False, force=None):
        self.commands, self.force, self.scripts = commands, force or {}, []
        self.task = {"extruders_used": list(used), "auto_bed_leveling": mesh}

    def query(self, objects):
        status = {"gcode": {"commands": self.commands}, "print_task_config": {**self.task, **self.force}}
        return {name: status[name] for name in (part.split("=")[0] for part in objects.split("&"))}

    def run(self, script):
        self.scripts.append(script)
        name, argument = script.split(" ", 1)
        if name == print_task.USED_HEADS:
            used = [int(head) for head in argument.removeprefix("EXTRUDERS=").split(",")]
            self.task["extruders_used"] = [head in used for head in range(4)]
        else:
            assert argument == "BED_LEVEL=1"
            self.task["auto_bed_leveling"] = True


@pytest.mark.parametrize(("lines", "heads"), [
    ("T0\nG1 X1 E1", "0"),
    ("T2\nG1 X1 E1", "2"),
    ("T1\nG1 X1 E1\nT3\nG1 X2 E1\nT1\nG1 X3 E1", "1,3"),
    ("T3\nG1 X1 E1\nT0\nT1\nT2", "0,1,2,3"),
])
def test_exactly_the_heads_a_file_uses_are_flagged_and_the_mesh_is_on(lines, heads):
    firmware = Firmware(used=(True, False, False, True))  # a leftover must not survive
    assert print_task.prepare(lines, 4, firmware.query, firmware.run).note is None
    assert firmware.scripts == [f"SET_PRINT_USED_EXTRUDERS EXTRUDERS={heads}", "SET_PRINT_PREFERENCES BED_LEVEL=1"]


@pytest.mark.parametrize("commands", [{}, {print_task.USED_HEADS: {}}, {print_task.PREFERENCES: {}}])
def test_a_firmware_without_the_commands_is_sent_nothing_and_named(commands):
    firmware = Firmware(commands=commands)
    assert print_task.prepare("T0", 4, firmware.query, firmware.run) == (print_task.UNSUPPORTED_NOTE, None)
    assert firmware.scripts == []


def test_a_printer_without_the_print_task_is_sent_nothing_and_named():
    sent = []
    assert print_task.prepare("T0", 4, lambda objects: {}, sent.append) == (print_task.UNSUPPORTED_NOTE, None)
    assert sent == []


@pytest.mark.parametrize(("force", "reason"), [
    ({"extruders_used": [True, False, False, False]}, "reports toolheads 1 in use, but this print needs 1, 2"),
    ({"extruders_used": [True, True, True, False]}, "reports toolheads 1, 2, 3 in use, but this print needs 1, 2"),
    ({"auto_bed_leveling": False}, "did not turn the bed mesh on"),
])
def test_a_printer_that_reports_something_else_is_refused(force, reason):
    firmware = Firmware(force=force)
    with pytest.raises(RuntimeError, match=reason):
        print_task.prepare("T0\nG1 X1 E1\nT1", 4, firmware.query, firmware.run)


def test_a_file_that_names_no_head_still_gets_the_mesh_and_says_so():
    firmware = Firmware()
    assert print_task.prepare("G1 X1 E1", 4, firmware.query, firmware.run) == (print_task.NO_HEAD_NOTE, None)
    assert firmware.scripts == ["SET_PRINT_PREFERENCES BED_LEVEL=1"]


def test_a_file_that_names_no_head_does_not_start_on_flags_left_from_an_earlier_start():
    firmware = Firmware(used=(False, True, False, True))
    with pytest.raises(RuntimeError, match="still has toolheads 2, 4 flagged from an earlier start"):
        print_task.prepare("G1 X1 E1", 4, firmware.query, firmware.run)


@pytest.mark.parametrize("model", ["flashforge.ad5x", "klipper.generic", "sovol.sv06", "octoprint.marlin",
                                   "bambulab.a1"])
def test_no_other_printer_is_sent_anything_before_its_start(model):
    adapter = printers.get(model, printers.model(model).defaults())
    assert type(adapter).prepare_start is PrinterAdapter.prepare_start
    assert adapter.prepare_start("T0", None, None) is None


def test_a_setup_refusal_does_not_promise_a_retry_it_cannot_give():
    """The file is on the printer after this refusal, so its receipt cannot be retried: the text must not say Retry."""
    from print_handy.core import intake_retry, prepared_intake
    raw = ("REFUSED: the printer could not be set up for this print (it did not turn the bed mesh on). "
           "The file was uploaded, but nothing started.")
    text = prepared_intake._refusal_text(raw)
    assert "it did not turn the bed mesh on" in text and "Retry" not in text
    assert text.endswith("then send the model link or file again to retry.")
    receipt = {"status": "START_REFUSED", "uploaded": prepared_intake._printer_rejected(raw), "started": False,
               "start_refusal_detail": raw, "retry_target": {"gcode": "a.gcode", "gcode_sha256": "0" * 64}}
    assert not intake_retry.retryable(receipt)


@pytest.mark.parametrize("lost", [print_task.PREFERENCES, print_task.USED_HEADS])
@pytest.mark.parametrize(("used", "restored"), [
    ((False, True, False, False), ["SET_PRINT_USED_EXTRUDERS EXTRUDERS=1"]),
    ((False,) * 4, []),
])
def test_a_failure_after_the_head_flags_were_written_says_they_may_remain(used, restored, lost):
    """The firmware cannot clear the flags alone: earlier flags are sent again, and the refusal names the rest.

    ``lost`` is the request whose reply never arrives; the flag write itself can be the one, after it applied.
    """
    firmware, failed = Firmware(used=used), []

    def run(script):
        if script.startswith(lost) and not failed:
            if lost == print_task.USED_HEADS:
                firmware.run(script)  # applied, then the reply is lost
            failed.append(script)
            raise OSError("connection lost")
        firmware.run(script)
    with pytest.raises(RuntimeError, match="the request failed: OSError. The toolhead flags sent for this print may"):
        print_task.prepare("T0\nG1 X1 E1", 4, firmware.query, run)
    assert firmware.scripts == ["SET_PRINT_USED_EXTRUDERS EXTRUDERS=0"] + restored


@pytest.mark.parametrize(("used", "sent", "left"), [
    ((False, True, False, True), ["SET_PRINT_USED_EXTRUDERS EXTRUDERS=1,3"], None),
    ((True, False, False, False), [], None),  # the same head as this print's: nothing to put back
    ((False,) * 4, [], print_task.LEFT_FLAGGED),
])
def test_undo_sends_the_flags_from_before_the_setup_again(used, sent, left):
    firmware = Firmware(used=used)
    setup = print_task.prepare("T0\nG1 X1 E1", 4, firmware.query, firmware.run)
    firmware.scripts.clear()
    assert setup.undo() == left
    assert firmware.scripts == sent


def test_undo_leaves_flags_that_another_print_has_changed():
    firmware = Firmware(used=(False, True, False, False))
    setup = print_task.prepare("T0\nG1 X1 E1", 4, firmware.query, firmware.run)
    firmware.scripts.clear()
    firmware.task["extruders_used"] = [False] * 4  # the firmware clears them when a print ends
    assert setup.undo() is None and firmware.scripts == []


@pytest.mark.parametrize("fails", ["read", "send", "ignored"])
def test_an_undo_that_fails_never_raises_and_says_flags_may_remain(fails):
    firmware, broken = Firmware(used=(False, True, False, False)), []

    def query(objects):
        if broken and fails == "read":
            raise OSError("connection lost")
        return firmware.query(objects)

    def run(script):
        if broken and fails == "send":
            raise OSError("connection lost")
        if not broken:
            firmware.run(script)
    setup = print_task.prepare("T0\nG1 X1 E1", 4, query, run)
    broken.append(True)
    assert setup.undo() == print_task.LEFT_FLAGGED
