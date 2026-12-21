"""'print N' in chat: the exact reprint on N's printer, or a re-slice (#2234).

The exact reprint starts print N's own G-code on the printer N ran on,
behind the bed-clear button, with a re-slice choice beside it. When the
exact reprint is impossible (here: the job was re-sliced for the other
printer after N ran), chat says why in one line and starts the normal
model intake on the job's saved source, where the printer and colors are
picked again. Nothing ever substitutes another slice silently.
"""
import asyncio
import json
from types import SimpleNamespace as S

import pytest

from print_handy.bot import runtime
from print_handy.runtime import print_control as pc
from print_handy.runtime import print_next
from tests.bot.test_shared_channel import (GARAGE, HOME, OPERATOR, WORKSHOP, PickingAdapter,
                                           SharedGateway, shared_event, two_printer_cfg)

WORKSHOP_CHAT = "100000000000000777"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def plugin_cfg(monkeypatch):
    import copy

    from print_handy import settings
    from print_handy.runtime import _config
    data = two_printer_cfg(copy.deepcopy(_config.cfg()))
    monkeypatch.setattr(_config, "_override", data)
    monkeypatch.setattr(settings, "_override", data)  # the roster the launch path reads
    return data


def _plugin():
    from tests.handler_namespace import plugin
    return plugin


def _archive(tmp_path, monkeypatch, *, ran_on, now_on=None):
    """One job printed once on ``ran_on`` (print #1); optionally re-sliced for ``now_on`` since."""
    monkeypatch.setattr(pc, "ARCHIVE", tmp_path)
    monkeypatch.setattr(pc, "PRINT_NUMBERS", tmp_path / "print_numbers.json")
    monkeypatch.setenv("REPRINT_QUEUE_STATE", str(tmp_path / "reprint_queue.json"))
    run_dir = tmp_path / "wall-hook--a"
    first = run_dir / "sliced/orca/first"
    first.mkdir(parents=True)
    g1 = first / "plate_1.gcode"
    g1.write_text("; first slice\nG1 X1\n")
    model = run_dir / "wall-hook.3mf"
    model.write_bytes(b"model bytes")
    job = {"title": "Wall Hook", "gcode": str(g1), "printer_id": ran_on, "intake_id": "intake-1",
           "selected_source": {"title": "Wall Hook"}, "downloaded_file": str(model)}
    job_json = run_dir / "JOB.json"
    job_json.write_text(json.dumps(job))
    (first / "plate_1.launch.json").write_text(json.dumps({"file": "wall-hook.gcode"}))
    number = pc.mint_launch_number(job_json.resolve(), artifact=g1.resolve())
    assert number == 1
    if now_on:
        second = run_dir / "sliced/orca/second"
        second.mkdir(parents=True)
        g2 = second / "plate_1.gcode"
        g2.write_text("; second slice\nG1 X2\n")
        job_json.write_text(json.dumps({**job, "gcode": str(g2), "printer_id": now_on}))
    return job_json, g1


def _stubs(monkeypatch, started, calls):
    from print_handy.core import prepared_intake, printer_state

    async def fake_start(target):
        started.append(target)
        return True, "started"

    async def fake_prepare(event, adapter, state, root, **kwargs):
        calls.append(("prepare", kwargs))
        return {"action": "skip", "reason": "recorded intake"}

    monkeypatch.setattr(print_next, "start", fake_start)
    monkeypatch.setattr(pc, "queue_copies", lambda target, **kw: None)
    monkeypatch.setattr("print_handy.runtime.discord_print_summary.gcode_metadata", lambda gcode: (60, 10))
    monkeypatch.setattr("print_handy.runtime.discord_print_summary._print_number", lambda job: None)
    monkeypatch.setattr(printer_state, "load", lambda **kwargs: S())
    monkeypatch.setattr(prepared_intake, "prepare_link", fake_prepare)
    monkeypatch.setattr("print_handy.runtime.print_control.status", lambda **kwargs: {"state": "standby"})


def routed_event(text, chat_id=WORKSHOP_CHAT):
    source = runtime.make_source(OPERATOR, chat_id, platform_name="discord")
    return S(source=source, text=text, internal=False, metadata={}, media_urls=[], message_id="m1")


def test_exact_reprint_starts_print_n_on_its_own_printer(plugin_cfg, monkeypatch, tmp_path):
    _job_json, g1 = _archive(tmp_path, monkeypatch, ran_on=WORKSHOP)
    started, calls = [], []
    _stubs(monkeypatch, started, calls)
    adapter = PickingAdapter(pick=lambda q, choices: pc.AGAIN_LABEL)
    gateway = SharedGateway(adapter, shared={HOME: [GARAGE, WORKSHOP]})
    out = run(_plugin().print_again_dispatch(shared_event("/print-again 1"), gateway))
    assert out == {"action": "skip", "reason": "deterministic print again handled"}
    assert len(started) == 1
    assert started[0]["gcode"] == str(g1.resolve()) and started[0]["printer_id"] == WORKSHOP
    question, choices = adapter.questions[-1]
    assert pc.AGAIN_RESLICE_LABEL in choices and pc.AGAIN_LABEL in choices
    assert not any("Which printer" in q for q, _c in adapter.questions)
    assert calls == []


def test_resliced_job_offers_a_reslice_instead_of_substituting(plugin_cfg, monkeypatch, tmp_path):
    """Print #1 ran on the workshop printer; the job was re-sliced for the garage one since."""
    _archive(tmp_path, monkeypatch, ran_on=WORKSHOP, now_on=GARAGE)
    started, calls = [], []
    _stubs(monkeypatch, started, calls)
    adapter = PickingAdapter(pick=lambda q, choices: "Workshop AD5X" if "Workshop AD5X" in choices else choices[0])
    gateway = SharedGateway(adapter, shared={HOME: [GARAGE, WORKSHOP]})
    out = run(_plugin().print_again_dispatch(shared_event("/print-again 1"), gateway))
    assert started == [], "no slice is started in place of print #1's own"
    assert not any(pc.AGAIN_LABEL in choices for _q, choices in adapter.questions)
    assert any("cannot be repeated exactly" in text and "Re-slicing it instead" in text
               for _chat, text in adapter.sent)
    # The normal intake runs on the saved source, and the printer is picked.
    assert any("Which printer" in q for q, _c in adapter.questions)
    assert out == {"action": "skip", "reason": "recorded intake"}
    assert calls and calls[0][1]["reuse"]["title"] == "Wall Hook"
    assert calls[0][1]["printer_id"] == WORKSHOP


def test_reslice_choice_beside_the_exact_reprint_starts_the_intake(plugin_cfg, monkeypatch, tmp_path):
    _archive(tmp_path, monkeypatch, ran_on=WORKSHOP)
    started, calls = [], []
    _stubs(monkeypatch, started, calls)

    def pick(question, choices):
        if pc.AGAIN_RESLICE_LABEL in choices:
            return pc.AGAIN_RESLICE_LABEL
        return "Garage AD5X" if "Garage AD5X" in choices else choices[0]

    adapter = PickingAdapter(pick=pick)
    gateway = SharedGateway(adapter, shared={HOME: [GARAGE, WORKSHOP]})
    out = run(_plugin().print_again_dispatch(shared_event("/print-again 1"), gateway))
    assert started == []
    assert out == {"action": "skip", "reason": "recorded intake"}
    assert any("Which printer" in q for q, _c in adapter.questions)
    # The garage printer is the default one: the legacy call shape, no printer_id.
    assert calls == [("prepare", {"reuse": calls[0][1]["reuse"]})]
    assert calls[0][1]["reuse"]["intake_id"] == "intake-1"


def test_printer_channel_reslices_another_printers_print_for_itself(plugin_cfg, monkeypatch, tmp_path):
    """In the workshop printer's channel, print #1 (garage) is not started there; a re-slice is."""
    _archive(tmp_path, monkeypatch, ran_on=GARAGE)
    started, calls = [], []
    _stubs(monkeypatch, started, calls)
    adapter = PickingAdapter(pick=lambda q, choices: choices[0])
    gateway = SharedGateway(adapter, routed={WORKSHOP_CHAT: WORKSHOP})
    out = run(_plugin().print_again_dispatch(routed_event("/print-again 1"), gateway))
    assert started == []
    assert any("cannot be repeated exactly here" in text for _chat, text in adapter.sent)
    assert out == {"action": "skip", "reason": "recorded intake"}
    assert calls and calls[0][1]["printer_id"] == WORKSHOP
    assert not any("Which printer" in q for q, _c in adapter.questions)
