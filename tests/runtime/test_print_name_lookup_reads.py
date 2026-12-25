"""Naming the print a printer reports hashes that print's own G-code, never the whole archive's.

/print-stop and /print-resume name the running print before they ask. The printer reports the
uploaded name (title, plate stem, SHA256), and the lookup hashed the plate_1 of every archived job
until one matched, on the bot's event loop: an urgent Stop waited for it, and so did every other
chat. Temp files only; nothing here contacts a printer.
"""
import asyncio
import json
import re
import threading
from pathlib import Path
from types import SimpleNamespace as S
from unittest import mock

import pytest

from print_handy import instance
from print_handy.bot.handlers import print_resume, print_stop as stop_handler
from print_handy.core import prompts
from print_handy.gcode.artifact import file_sha256
from print_handy.jobs.store import remote_name
from print_handy.runtime import discord_print_summary as dps
from print_handy.runtime import print_control, print_stop
from tests.pipeline.test_prepared_intake import env, run_flow  # noqa: F401 (fixture)

JOBS = 30


def _job(archive, folder, title, text, plates=1, printer_id=None):
    """One archived job; returns its JOB.json data. Every plate's text is unique to it."""
    out = archive / folder / "sliced"
    out.mkdir(parents=True)
    rows = []
    for number in range(1, plates + 1):
        gcode = out / f"plate_{number}.gcode"
        gcode.write_text(f"; estimated printing time (normal mode) = {number}h 0m 0s\n; {text} {number}\nG1 X1\n")
        rows.append({"gcode": str(gcode), "plate_id": number, "slot": 1, "part_keys": []})
    data = {"title": title, "gcode": rows[0]["gcode"], "derived_plates": rows,
            **({"printer_id": printer_id} if printer_id else {})}
    (archive / folder / "JOB.json").write_text(json.dumps(data))
    return data


def _uploaded(job, plate=1):
    gcode = job["derived_plates"][plate - 1]["gcode"]
    return remote_name(gcode, file_sha256(gcode), job)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    monkeypatch.setattr(dps, "ARCHIVE", root)
    monkeypatch.setattr(dps, "CONTEXT_PATH", tmp_path / "no-context.json")
    return S(root=root, jobs=[_job(root, f"job-{n:02d}", f"Model {n}", f"job {n}", plates=2) for n in range(JOBS)])


@pytest.fixture
def hashed(monkeypatch):
    """(job folder, was it on the main thread) for each G-code the lookup hashes."""
    seen, real = [], dps._sha256

    def counted(path):
        seen.append((Path(path).parents[1].name, threading.current_thread() is threading.main_thread()))
        return real(path)

    monkeypatch.setattr(dps, "_sha256", counted)
    return seen


def test_only_the_named_jobs_gcode_is_hashed(archive, hashed):
    job, plate = dps.find_job(_uploaded(archive.jobs[-1], plate=2))
    assert job["title"] == f"Model {JOBS - 1}" and plate["plate"] == 2 and plate["seconds"] == 7200
    assert [folder for folder, _main in hashed] == [f"job-{JOBS - 1:02d}"]


def _old_find_job(filename, archive):
    """The search as it was before: every archived job, hashing each file with the same plate stem."""
    name = Path(filename).name
    mine, first = instance.printer_id(), None
    others = {str(e.get("id")) for e in (dps._config.cfg() or {}).get("printers") or []} - {mine} if mine else set()
    for _path, job in dps._job_files(archive):
        for gcode in [job.get("gcode")] + [row.get("gcode") for row in job.get("derived_plates") or []]:
            if not gcode:
                continue
            local = Path(gcode)
            hit = local.name == name
            if not hit and local.is_file():
                tail = re.escape(local.suffix) + (r"(?:\.3mf)?" if local.suffix == ".gcode" else "")
                m = re.fullmatch(rf"(?:.+_)?{re.escape(local.stem)}_([0-9a-f]{{64}}){tail}", name)
                hit = bool(m) and file_sha256(local) == m[1]
            if hit:
                plate = next((p for p in dps.plates_of(job) if p.get("gcode") == gcode), None)
                if not mine or job.get("printer_id") == mine:
                    return job, plate
                if job.get("printer_id") not in others:
                    first = first or (job, plate)
    return first or (None, None)


@pytest.mark.parametrize("serving", [None, "printer-a", "printer-b"])
def test_answers_match_the_full_search(archive, monkeypatch, serving):
    root = archive.root
    monkeypatch.setattr(dps._config, "cfg", lambda: {"printers": [{"id": "printer-a"}, {"id": "printer-b"}]})
    monkeypatch.setattr(instance, "_printer_id", serving)
    accent = _job(root, "k-accent", "Tür & Café_plate", "accent")
    untitled = _job(root, "k-untitled", None, "untitled")
    renamed = _job(root, "k-renamed", "Old title", "renamed")
    renamed_as = _uploaded(renamed)
    (root / "k-renamed" / "JOB.json").write_text(json.dumps({**renamed, "title": "New title"}))
    edited = _job(root, "k-edited", "Edited", "before")
    edited_as = _uploaded(edited)
    Path(edited["gcode"]).write_text("; other bytes\n")
    owned = [_job(root, f"k-{p}", "Shared", "same bytes", printer_id=p) for p in ("printer-a", "printer-b")]
    twice = [_job(root, f"k-twice-{n}", "Twice", "twice") for n in (1, 2)]
    names = [_uploaded(job, plate) for job in archive.jobs[:3] for plate in (1, 2)]
    names += [_uploaded(job) for job in (accent, untitled, *owned, *twice)] + [renamed_as, edited_as]
    names += [names[0] + ".3mf", "3mf_print/" + names[0], names[0].split("_", 1)[1], "plate_1.gcode",
              f"Nobody_plate_1_{'0' * 64}.gcode", f"plate_1_{'0' * 64}.gcode", "x.gcode", ""]
    for name in names:
        assert dps.find_job(name) == _old_find_job(name, root), name
    if serving is None:
        assert dps.find_job(renamed_as)[0]["title"] == "New title"
        assert dps.find_job(edited_as) == (None, None)


def test_identical_gcode_is_named_by_the_title_the_printer_shows(archive):
    """Two jobs with the same bytes: the old search took the first folder, whatever the name said."""
    _job(archive.root, "a-first", "Vase", "same bytes")
    lamp = _job(archive.root, "b-second", "Lamp", "same bytes")
    assert dps.find_job(_uploaded(lamp))[0]["title"] == "Lamp"


class _Chat:
    def __init__(self):
        self.sent, self.questions = [], []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(str(content))
        return S(success=True)

    async def send_clarify(self, **kw):
        self.questions.append(kw["question"])
        prompts.resolve_gateway_clarify(kw["clarify_id"], kw["choices"][-1])  # keep printing, leave paused
        return S(success=True)


@pytest.mark.parametrize("command", ["/print-stop", "/print-resume", "/print-stop while starting"])
def test_stop_and_resume_name_the_print_off_the_loop(archive, hashed, command):
    adapter, filename = _Chat(), _uploaded(archive.jobs[-1])
    gateway = S(_is_user_authorized_for_source=lambda s: True, _delivery_adapter_for=lambda s: adapter,
                _session_key_for_source=lambda s: "session-key")
    text = command.split(" while")[0]
    event = S(source=S(platform=S(value="discord"), is_bot=False, user_id="u", chat_id="c", thread_id=None),
              text=text, internal=False)
    status = {"klippy": "ready", "filename": filename, "layer": 1, "total_layer": 9}
    dispatch = print_resume.print_resume_dispatch if text == "/print-resume" else stop_handler.print_stop_dispatch
    starting = {"file": filename} if "while" in command else None
    with mock.patch.object(print_stop, "status", return_value={
            **status, "state": "standby" if starting else "printing"}), \
            mock.patch.object(print_control, "status", return_value={**status, "state": "paused"}), \
            mock.patch.object(print_stop, "start_in_flight", return_value=starting):
        asyncio.run(dispatch(event, gateway))
    assert len(adapter.questions) == 1 and f"Model {JOBS - 1}" in adapter.questions[0]
    assert "Nothing sent" in adapter.sent[-1]
    assert hashed and not any(main for _folder, main in hashed)


def test_a_start_reads_the_plate_as_text_once(env, monkeypatch):  # noqa: F811
    """Only the slot map needs the whole text after the tap; the start read it again for an unused estimate."""
    reads, real = [], Path.read_text

    def counted(self, *args, **kwargs):
        if self.name == "plate_1.gcode":
            reads.append(self.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    run_flow(env, [2, 0, 0])
    assert len(env.starts) == 1 and len(reads) == 1
