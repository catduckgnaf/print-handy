"""#2230 P31 / P32: whatever reads or acts on a job acts on that job's printer, with an AD5X and a U1.

Both printers run a file of the same name wherever that is possible, so a consumer that finds
its printer by file name, or falls back to the default printer, is caught. Every request goes
through one simulated transport that records which printer it reached.
"""
import asyncio
import http.client
import json
import threading
from unittest import mock

import pytest

from corpus import fake_discord
from print_handy.bot import runtime
from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import next_plate_offer, print_next, print_records
from print_handy.runtime import print_alert_buttons as pab
from print_handy.webui import camera, server
from tests.two_printers_2230 import AD5X, HOST, NAME, PAIRS, U1, listener_process, make_job, start, two as two

both_ways = pytest.mark.parametrize("chosen, other", PAIRS, ids=["ad5x", "u1"])
SHARED = "plate_1.gcode"
TOKEN = "two-printers-2230"
# (what is pressed, the state it is pressed in, the state it leaves)
CONTROLS = [("pause", "printing", "paused"), ("resume", "paused", "printing"), ("cancel", "paused", "cancelled")]


def _both(two, state):
    for pid in (AD5X, U1):
        two.fleet.begin(pid, SHARED)
        two.fleet[pid].state = state


def _only(two, chosen, other, action, before, after):
    """One command, to the chosen printer; the other one still does what it did."""
    assert two.fleet.posts == [(chosen, f"/printer/print/{action}")]
    assert (two.fleet[chosen].state, two.fleet[other].state) == (after, before)


# ---------------------------------------------------------------- alerts, watchdog and camera

@pytest.mark.parametrize("action, before, after", CONTROLS)
@both_ways
def test_an_alert_button_acts_on_the_printer_that_raised_it(two, chosen, other, action, before, after):
    _both(two, before)
    for pid in (chosen, other):  # both printers number this job 000001 themselves
        with listener_process(two, pid):
            pab.note_active_print("job:000001", printer_id=pid)
    with listener_process(two, chosen):  # the alert as this printer's listener records it
        aid = pab.record("visual" if action == "pause" else "paused", SHARED,
                         **pab.alert_fields(identity="job:000001"))
    reply = pab.handle_click(action, pab.take(aid), pause_wait_s=0.1, pause_poll_s=0.01)
    assert "Nothing sent" not in reply, reply
    _only(two, chosen, other, action, before, after)


@both_ways
def test_the_watchdog_pauses_and_mutes_only_the_print_it_watched(two, chosen, other):
    _both(two, "printing")
    with listener_process(two, chosen) as mel:
        assert mel._auto_pause_early(SHARED, "job:000001", verdict="spaghetti").startswith("Paused")
        pab.mute_visual(SHARED, "job:000001", printer_id=chosen)
    _only(two, chosen, other, "pause", "printing", "paused")
    assert "possible spaghetti" in two.fleet[chosen].display and two.fleet[other].display == ""
    for pid, muted in ((chosen, True), (other, False)):  # each Moonraker numbers its own jobs from 000001
        with listener_process(two, pid):
            assert pab.visual_muted(SHARED, "job:000001") is muted


@both_ways
def test_the_camera_shown_and_judged_is_the_chosen_printers(two, chosen, other):
    fetched = []

    def fetch(url, **_kwargs):
        fetched.append(url)
        return b"\xff\xd8still"
    code, _image, kind = camera.snapshot(two.data, chosen, fetch=fetch, fanout_url=lambda view: None)
    assert (code, kind) == (200, "image/jpeg")
    with listener_process(two, chosen) as mel, mock.patch.object(mel, "_fetch_snapshot", fetch):
        mel._camera_snapshot_bytes()
    assert len(fetched) == 2 and all(HOST[chosen] in url and HOST[other] not in url for url in fetched), fetched


# ---------------------------------------------------------------- next plate

@both_ways
def test_the_next_plate_is_offered_and_started_on_the_printer_whose_bed_is_clear(two, chosen, other):
    for pid in (chosen, other):
        job = make_job(two.archive, pid)
        plan = print_records.PLANS_DIR / f"plan-{pid}.json"
        plan.parent.mkdir(parents=True, exist_ok=True)
        plan.write_text(json.dumps({"plan_id": plan.stem, "title": "Pair", "parts": [
            {"id": "plate1", "label": "Plate 1", "status": "completed", "quantity": 1, "completed_quantity": 1},
            {"id": "plate2", "label": "Plate 2", "status": "planned", "quantity": 1, "completed_quantity": 0,
             "job_json": job["job_json"], "gcode_path": job["gcode"]}]}))
        with listener_process(two, pid):
            next_plate_offer.remember(plan.stem)
    with listener_process(two, chosen):
        offer = next_plate_offer.observe("empty_idle")
    assert (offer["action"], offer["plan_id"], offer["part_id"]) == ("offer", f"plan-{chosen}", "plate2")
    target = print_next.resolve_next(print_next.load_plan(offer["plan_id"]), two.archive, offer["part_id"])
    assert NAME[chosen] in print_next.question_text(target) and two.fleet.starts == []
    ok, detail = start(two.fleet, two.disk, target)
    assert ok, detail
    assert [pid for pid, _name in two.fleet.starts] == [chosen]
    assert next_plate_offer.due(printer_id=other)  # the other bed's own offer is still waiting


# ---------------------------------------------------------------- notifications

@both_ways
def test_a_print_from_one_printers_own_screen_is_not_announced_as_the_other_printers_model(two, chosen, other):
    job = make_job(two.archive, other, title="Their bracket")
    path = two.archive / f"job-{other}" / "JOB.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "started_by": {
        "platform": "discord", "user_id": "42"}}))
    name = job["gcode"].rsplit("/", 1)[1]  # the plain file name both printers can hold
    with listener_process(two, chosen) as mel:
        assert summary.find_job(name) == (None, None)
        text = summary.format_event("complete", name, emit=False)
        assert "Their bracket" not in text and text.splitlines()[-1] == f"Printer: {NAME[chosen]}"
        assert mel.starter_pings.ping_for("complete", job_key=name) == ""
    with listener_process(two, other) as mel:
        assert "Their bracket" in summary.format_event("complete", name, emit=False)
        assert mel.starter_pings.ping_for("complete", job_key=name) == "42"


def test_a_job_whose_printer_left_the_roster_still_names_its_print(two):
    """The id of a printer that was renamed or removed is nobody else's: the title is kept."""
    make_job(two.archive, AD5X, title="Old bracket")
    path = two.archive / f"job-{AD5X}" / "JOB.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "printer_id": "before-the-rename"}))
    with listener_process(two, U1):
        assert summary.find_job("x.gcode")[0]["title"] == "Old bracket"


# ---------------------------------------------------------------- Discord

@pytest.mark.parametrize("command, action, before, after, clicks", [
    ("/print-pause", "pause", "printing", "paused", [("Pause which", None)]),
    ("/print-resume", "resume", "paused", "printing", [("Resume which", None), ("", "Resume")]),
    ("/print-stop", "cancel", "printing", "cancelled", [("Stop which", None), ("", "Stop")]),
])
@both_ways
def test_a_chat_command_asks_which_printer_and_acts_on_that_one(
        two, chosen, other, command, action, before, after, clicks):
    _both(two, before)
    chat = fake_discord.FakeDiscord(chat_id=111, operator_id=5, clicks=[
        {"question": question, "button": button or NAME[chosen]} for question, button in clicks])
    core = runtime.BotCore(chat.client, two.data)
    asyncio.run(core.handle_message(chat.message(command)))
    asked = [q for q in chat.questions if "which" in q["question"]]
    assert len(asked) == 1, chat.sent
    offered = " ".join(asked[0]["choices"])
    assert NAME[AD5X] in offered and NAME[U1] in offered
    _only(two, chosen, other, action, before, after)


# ---------------------------------------------------------------- Web UI and Home Assistant

@pytest.fixture
def web(two):
    """The Web UI over HTTP. Its /api/printers routes are what the Home Assistant integration calls."""
    httpd = server.make_server(two.data, environ={"WEBUI_ACCESS_TOKEN": TOKEN}, port=0, snapshot_func=lambda: {})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def call(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=20)
        try:
            headers = {server.TOKEN_HEADER: TOKEN, "Content-Type": "application/json"}
            conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            reply = conn.getresponse()
            return reply.status, json.loads(reply.read())
        finally:
            conn.close()
    yield call
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("action, before, after", CONTROLS)
@both_ways
def test_a_web_or_home_assistant_control_reaches_only_the_addressed_printer(
        two, web, chosen, other, action, before, after):
    _both(two, before)
    code, body = web("POST", f"/api/printers/{chosen}/{action}", {"confirm": True})
    assert code == 200 and body["id"] == chosen, body
    _only(two, chosen, other, action, before, after)


@both_ways
def test_web_and_home_assistant_status_is_the_addressed_printers_own(two, web, chosen, other):
    _both(two, "printing")
    two.fleet[chosen].state = "paused"
    for pid, state in ((chosen, "paused"), (other, "printing")):
        code, body = web("GET", f"/api/printers/{pid}/status")
        assert code == 200 and (body["id"], body["status"]["state"]) == (pid, state)
    two.fleet[chosen].offline = True
    assert web("GET", f"/api/printers/{chosen}/status")[1]["status"]["state"] == "unavailable"
    assert web("GET", f"/api/printers/{other}/status")[1]["status"]["state"] == "printing"
    code, body = web("POST", f"/api/printers/{chosen}/pause", {})
    assert code == 502 and two.fleet.posts == []  # never the other printer instead
