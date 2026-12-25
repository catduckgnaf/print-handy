"""The simulator over real sockets: upload, start, progress, faults, and what each printer does its own way."""
from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import time
import urllib.error
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from moonraker_sim import gcode, personality
from websockets.sync.client import connect

SIM = Path(__file__).resolve().parents[1]
NAMES = ["ad5x_zmod", "snapmaker_u1", "klipper_generic"]


def started(sim, name="part.gcode", **demo):
    assert sim.upload(name, sim.demo(**demo))[0] == 201
    sim.post("/printer/print/start", {"filename": name})
    return name


@pytest.mark.parametrize("name", NAMES)
def test_upload_start_and_watch_it_finish(sim, name):
    printer = sim(name)
    content = printer.demo(layers=30)
    status, answer = printer.upload("part.gcode", content, checksum=hashlib.sha256(content.encode()).hexdigest())
    assert status == 201 and answer["item"]["path"] == "part.gcode" and answer["item"]["root"] == "gcodes"
    assert printer.get("/server/files/metadata?filename=part.gcode")["layer_count"] == 30
    printer.post("/printer/print/start", {"filename": "part.gcode"})
    seen = []
    while not seen or seen[-1]["print_stats"]["state"] == "printing":
        seen.append(printer.objects("print_stats&virtual_sdcard&toolhead"))
        time.sleep(0.02)
    assert seen[-1]["print_stats"]["state"] == "complete"
    assert seen[-1]["print_stats"]["filename"] == "part.gcode"
    for path in (("virtual_sdcard", "progress"), ("print_stats", "filament_used"), ("print_stats", "print_duration")):
        values = [s[path[0]][path[1]] for s in seen]
        assert values == sorted(values) and len(set(values)) > 5, path
    layers = [s["print_stats"]["info"]["current_layer"] or 0 for s in seen]
    assert layers == sorted(layers) and layers[-1] == 30
    job = printer.get("/server/history/list?limit=1&order=desc")["jobs"][0]
    assert job["status"] == "completed" and job["end_time"] >= job["start_time"]
    planned = printer.get("/server/files/metadata?filename=part.gcode")["filament_total"]
    assert job["filament_used"] == pytest.approx(planned, rel=0.01)
    totals = printer.get("/server/history/totals")["job_totals"]
    assert totals["total_jobs"] == 1 and totals["total_print_time"] == pytest.approx(job["print_duration"])
    heaters = printer.get("/_sim/state")["heaters"]
    assert all(h["target"] == 0 for h in heaters.values())


def test_pause_freezes_the_print_and_resume_finishes_it(sim):
    printer = sim(speed=100)
    started(printer, layers=60)
    printer.wait(lambda s: s["progress"] > 0.1)
    assert printer.post("/_sim/pause")["state"] == "paused"
    before = printer.objects("print_stats&virtual_sdcard")
    time.sleep(0.4)
    after = printer.objects("print_stats&virtual_sdcard")
    assert after["virtual_sdcard"] == before["virtual_sdcard"] and after["virtual_sdcard"]["is_active"] is False
    assert after["print_stats"]["print_duration"] == pytest.approx(before["print_stats"]["print_duration"])
    assert after["print_stats"]["total_duration"] > before["print_stats"]["total_duration"]
    printer.post("/printer/print/resume")
    printer.post("/_sim/speed", {"factor": 2000})
    printer.wait_state("complete")


def test_the_websocket_reports_every_state_and_console_line(sim):
    printer = sim("ad5x_zmod")
    printer.upload("part.gcode", printer.demo(layers=5))
    with connect(printer.url.replace("http", "ws") + "/websocket") as ws:
        ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "printer.objects.subscribe", "params": {"objects": {
            "print_stats": ["state", "filename", "message", "info"], "gcode_move": ["gcode_position"],
            "toolhead": ["position"]}}}))
        first = json.loads(ws.recv(5))
        assert first["result"]["status"]["print_stats"]["state"] == "standby"
        threading.Thread(target=printer.post, args=("/printer/gcode/script", {
            "script": "SET_ZCOLOR FILENAME=part.gcode SILENT=1 AUTO_ASSIGN=0 LEVELING=0 T0=3"})).start()
        states, lines, layers = [], [], set()
        while "complete" not in states:
            message = json.loads(ws.recv(15))
            if message["method"] == "notify_gcode_response":
                lines += message["params"]
            if message["method"] == "notify_status_update":
                stats = message["params"][0].get("print_stats", {})
                assert set(stats) <= {"state", "filename", "message", "info"}
                states += [stats["state"]] if "state" in stats else []
                layers.add((stats.get("info") or {}).get("current_layer"))
    assert states == ["printing", "complete"]
    assert "info Printing with bed mesh: auto" in lines
    assert 5 in layers


def test_an_ad5x_start_holds_the_request_while_it_prepares(sim):
    printer = sim("ad5x_zmod", speed=100)
    printer.upload("part.gcode", printer.demo())
    answered = threading.Event()

    def start():
        printer.post("/printer/gcode/script", {"script": "SET_ZCOLOR FILENAME=part.gcode SILENT=1 T0=4"})
        answered.set()
    threading.Thread(target=start).start()
    printer.wait(lambda s: s["heaters"]["extruder"]["target"] == 220)
    status = printer.objects("print_stats&idle_timeout&virtual_sdcard")
    assert status["print_stats"]["state"] == "standby" and status["print_stats"]["filename"] == ""
    assert status["idle_timeout"]["state"] == "Printing" and not answered.is_set()
    printer.wait_state("printing")
    assert answered.wait(2)
    status = printer.objects("zmod_color&zmod_ifs&FFMInfo")
    assert (status["zmod_color"]["channel"], status["zmod_ifs"]["Chan"], status["FFMInfo"]["channel"]) == (4, 4, 4)


def test_an_ad5x_prints_a_package_from_the_gcode_it_unpacks(sim):
    printer = sim("ad5x_zmod", speed=3000)
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", printer.demo())
    assert printer.upload("part.gcode.3mf", package.getvalue())[0] == 201
    printer.post("/printer/gcode/script", {"script": "SET_ZCOLOR FILENAME=part.gcode.3mf T0=2"})
    assert printer.wait_state("complete")["filename"] == "3mf_print/part.gcode"


def test_a_missing_mesh_leaves_the_line_blank(sim):
    printer = sim("ad5x_zmod", speed=3000)
    printer.post("/printer/gcode/script", {"script": "BED_MESH_PROFILE REMOVE=auto"})
    started(printer)
    printer.wait_state("complete")
    lines = [row["message"] for row in printer.get("/server/gcode_store?count=100")["gcode_store"]]
    assert "info Printing with bed mesh: " in lines


def test_layer_comments_do_not_reach_print_stats(sim):
    """Klipper ignores ;LAYER_CHANGE: a file that never sends CURRENT_LAYER reports layer 0 throughout."""
    printer = sim("snapmaker_u1", speed=3000)
    content = re.sub(r"(?m)^SET_PRINT_STATS_INFO CURRENT_LAYER=.*\n", "", printer.demo(layers=12))
    printer.upload("part.gcode", content)
    printer.post("/printer/print/start", {"filename": "part.gcode"})
    assert printer.wait_state("complete")["layer"] == 12
    assert printer.objects("print_stats")["print_stats"]["info"] == {"total_layer": 12, "current_layer": 0}


def test_filament_is_counted_per_tool_and_slot(sim):
    printer = sim("ad5x_zmod", speed=3000)
    content = printer.demo(layers=20, tools="0,1")
    printer.upload("two.gcode", content)
    printer.post("/printer/gcode/script", {"script": "SET_ZCOLOR FILENAME=two.gcode T0=3 T1=1"})
    state = printer.wait_state("complete")
    planned = [float(v) for v in re.search(r"filament used \[mm\] = (.*)", content).group(1).split(",")]
    assert state["used_mm_by_tool"] == pytest.approx({"0": planned[0], "1": planned[1]}, rel=0.01)
    assert state["used_mm_by_slot"] == pytest.approx({"3": planned[0], "1": planned[1]}, rel=0.01)


def test_a_u1_changes_heads_and_has_no_spoolman(sim):
    printer = sim("snapmaker_u1")
    started(printer, layers=40, tools="0,2,3")
    seen = set()
    while (state := printer.objects("print_stats=state&toolhead=extruder"))["print_stats"]["state"] == "printing":
        seen.add(state["toolhead"]["extruder"])
        time.sleep(0.01)
    assert seen == {"extruder", "extruder2", "extruder3"} and state["print_stats"]["state"] == "complete"
    assert printer.request("/server/spoolman/spool_id")[0] == 404


@pytest.mark.parametrize(("name", "content", "text"), [
    ("snapmaker_u1", "PRINT_START\nM140 S60\nG28 X Y\nT0\nT1\n", "Must home Z axis first"),
    ("snapmaker_u1", "PRINT_START\nT0\n", "Must home X axis first"),
    ("klipper_generic", "G1 X10 Y10 F6000\n", "Must home axis first"),
    ("klipper_generic", "PRINT_START BED=60 HOTEND=210\nG1 X265 F6000\n", "Move out of range"),
    ("klipper_generic", "G28\nM83\nG1 X10 E1 F600\n", "Extrude below minimum temp"),
])
def test_a_file_klipper_would_stop_fails_the_print(sim, name, content, text):
    printer = sim(name, speed=3000)
    printer.upload("bad.gcode", content)
    printer.post("/printer/print/start", {"filename": "bad.gcode"})
    assert text in printer.wait_state("error")["message"]
    assert printer.get("/server/history/list")["jobs"][0]["status"] == "error"
    assert any(row["message"].startswith("!! " + text) for row in printer.get("/server/gcode_store")["gcode_store"])


def test_refusals_look_like_moonraker(sim):
    printer = sim(speed=10)
    status, answer = printer.request("/printer/print/start", {"filename": "nope.gcode"})
    assert status == 400 and answer["error"]["message"] == "Unable to open file"
    assert printer.upload("part.gcode", "G28\n", checksum="0" * 64)[0] == 422
    assert printer.get("/server/files/list?root=gcodes") == []
    assert printer.upload("../../escape.gcode", "G28\n")[0] == 400
    started(printer)
    assert printer.request("/printer/print/start", {"filename": "part.gcode"})[0] == 400
    assert printer.upload("part.gcode", "G28\n")[0] == 403
    assert printer.request("/server/nothing/here")[0] == 404
    assert [e["path"] for e in printer.get("/_sim/log?unhandled=1")] == ["/server/nothing/here"]


def test_cancel_is_stock_on_klipper_and_goes_to_standby_on_zmod(sim):
    stock, zmod = sim(), sim("ad5x_zmod")
    for printer, state, name in ((stock, "cancelled", "part.gcode"), (zmod, "standby", "")):
        started(printer, layers=200)
        printer.wait(lambda s: s["progress"] > 0.05)
        printer.post("/printer/print/cancel")
        stats = printer.objects("print_stats&heater_bed")
        assert (stats["print_stats"]["state"], stats["print_stats"]["filename"]) == (state, name)
        assert stats["heater_bed"]["target"] == 0
        assert printer.get("/server/history/list")["jobs"][0]["status"] == "cancelled"


def test_a_runout_pauses_again_until_filament_is_loaded(sim):
    printer = sim("ad5x_zmod")
    started(printer, layers=400)
    printer.wait(lambda s: s["progress"] > 0.05)
    assert printer.post("/_sim/runout")["state"] == "paused"
    status = printer.objects("zmod_color=slots&filament_switch_sensor%20head_switch_sensor")
    assert status["filament_switch_sensor head_switch_sensor"]["filament_detected"] is False
    assert [s["hasFilament"] for s in status["zmod_color"]["slots"]] == [False, True, True, True]
    printer.post("/printer/print/resume")
    printer.wait_state("paused")
    printer.post("/_sim/filament", {"slot": 1})
    printer.post("/printer/print/resume")
    time.sleep(0.3)
    assert printer.get("/_sim/state")["state"] == "printing"


def test_a_jam_names_itself_on_the_console(sim):
    printer = sim("ad5x_zmod", speed=60)
    started(printer, layers=200)
    printer.wait(lambda s: s["progress"] > 0)
    assert printer.post("/_sim/jam")["state"] == "paused"
    assert printer.objects("print_stats")["print_stats"]["message"] == ""
    lines = [row["message"] for row in printer.get("/server/gcode_store")["gcode_store"]]
    assert "!! Filament jam detected (IFS)." in lines


def test_error_shutdown_disconnect_and_restart(sim):
    printer = sim(speed=60)
    started(printer, layers=200)
    assert printer.post("/_sim/error", {"message": "Lost communication with MCU"})["state"] == "error"
    assert printer.objects("print_stats")["print_stats"]["message"] == "Lost communication with MCU"
    assert printer.request("/_sim/error", {"message": "again"})[0] == 409

    printer.post("/_sim/reset")
    started(printer, layers=200)
    with connect(printer.url.replace("http", "ws") + "/websocket") as ws:
        printer.post("/printer/emergency_stop")
        assert printer.get("/printer/info")["state"] == "shutdown"
        assert printer.request("/printer/gcode/script", {"script": "M140 S60"})[0] == 400
        assert printer.get("/server/history/list")["jobs"][0]["status"] == "klippy_shutdown"
        printer.printer.personality.restart_s = 0.3
        printer.post("/printer/firmware_restart")
        assert printer.request("/printer/info")[0] == 503
        assert printer.get("/server/info")["klippy_state"] == "disconnected"
        methods = []
        while "notify_klippy_ready" not in methods:
            methods.append(json.loads(ws.recv(5))["method"])
    assert [m for m in methods if "klippy" in m] == ["notify_klippy_shutdown", "notify_klippy_disconnected",
                                                     "notify_klippy_ready"]
    assert printer.objects("print_stats")["print_stats"]["state"] == "standby"

    printer.post("/_sim/disconnect")
    assert printer.request("/printer/objects/query?print_stats")[0] == 503
    printer.post("/_sim/reconnect")
    assert printer.get("/printer/info")["state"] == "ready"


def test_holds_delay_fail_and_drop_answers(sim):
    printer = sim()
    script = "/printer/gcode/script"
    printer.post("/_sim/hold", {"path": script, "contains": "M140", "seconds": 0.5})
    begun = time.monotonic()
    printer.post(script, {"script": "M104 S100"})
    assert time.monotonic() - begun < 0.4
    printer.post(script, {"script": "M140 S50"})
    assert time.monotonic() - begun >= 0.5
    printer.post("/_sim/hold", {"path": script, "status": 503, "before": True})
    assert printer.request(script, {"script": "M140 S0"})[0] == 503
    assert printer.objects("heater_bed")["heater_bed"]["target"] == 50
    printer.post("/_sim/hold", {"path": script, "drop": True})
    with pytest.raises((urllib.error.URLError, ConnectionError)):
        printer.request(script, {"script": "M140 S0"})
    assert printer.objects("heater_bed")["heater_bed"]["target"] == 0, "the printer acted; only the answer was lost"
    # A hold without seconds lasts until it is released, after it was used up too.
    printer.post("/_sim/hold", {"path": script})
    waiting = threading.Thread(target=printer.post, args=(script, {"script": "M140 S40"}))
    waiting.start()
    waiting.join(0.3)
    assert waiting.is_alive()
    assert printer.request("/_sim/hold", method="DELETE")[0] == 200
    waiting.join(2)
    assert not waiting.is_alive()


def test_yes_and_no_mean_the_same_in_the_query_and_in_json(sim):
    printer = sim("ad5x_zmod")

    def loaded():
        return [row["hasFilament"] for row in printer.objects("zmod_color=slots")["zmod_color"]["slots"]]

    printer.post("/_sim/filament?slot=2&present=false")
    assert loaded() == [True, False, True, True]
    printer.post("/_sim/filament?slot=2&present=true")
    printer.post("/_sim/filament", {"slot": 3, "present": False})
    printer.post("/_sim/runout?slot=4&slot_empty=false")
    assert loaded() == [True, True, False, True]
    printer.upload("part.gcode", "G28\n")
    printer.post("/_sim/reset?everything=false")
    assert [f["path"] for f in printer.get("/server/files/list")] == ["part.gcode"]
    printer.post("/_sim/hold?path=/printer/info&drop=false&before=false&seconds=0")
    assert printer.get("/printer/info")["state"] == "ready"
    assert len(printer.get("/_sim/log?unhandled=false")) == len(printer.get("/_sim/log")) > 0
    assert printer.get("/_sim/log?unhandled=true") == []
    assert printer.request("/_sim/filament?slot=2&present=maybe", b"", method="POST")[0] == 400
    printer.post("/_sim/reset?everything=true")
    assert printer.get("/server/files/list") == []


def test_an_external_start_and_the_log(sim):
    printer = sim(speed=20)
    assert printer.post("/_sim/external_start")["filename"] == "Screen-Print.gcode"
    assert printer.get("/_sim/log") == [], "what the screen did is not something the bot sent"
    printer.upload("part.gcode", "G28\n")
    printer.request("/printer/print/start?filename=part.gcode", b"", method="POST")
    upload, start = printer.get("/_sim/log")
    assert upload["upload"]["name"] == "part.gcode" and upload["status"] == 201
    assert start["query"] == {"filename": "part.gcode"} and start["status"] == 400
    assert printer.get(f"/_sim/log?since={upload['n']}") == [start]


def test_reset_clears_the_printer_and_everything_clears_its_memory(sim):
    printer = sim(speed=60)
    started(printer, layers=100)
    printer.post("/server/database/item", {"namespace": "lane_data", "key": "lane1", "value": {"spool_id": 3}})
    state = printer.post("/_sim/reset")
    assert state["state"] == "standby" and state["heaters"]["extruder"] == {"temperature": 25.0, "target": 0.0}
    assert len(printer.get("/server/history/list")["jobs"]) == 1
    assert printer.get("/server/database/item?namespace=lane_data")["value"] == {"lane1": {"spool_id": 3}}
    printer.post("/_sim/reset", {"everything": True})
    assert printer.get("/server/history/list")["jobs"] == [] and printer.get("/server/files/list") == []
    assert printer.request("/server/database/item?namespace=lane_data")[0] == 404
    assert printer.get("/server/files/list?root=config")[0]["path"] == "printer.cfg"


def test_the_active_spool_is_charged_while_printing(sim):
    used = []

    class FakeSpoolman(BaseHTTPRequestHandler):
        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            used.append((self.path, body["use_length"]))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeSpoolman)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        printer = sim(speed=3000, spoolman_url=f"http://127.0.0.1:{server.server_address[1]}")
        printer.post("/server/spoolman/spool_id", {"spool_id": 7})
        started(printer)
        printer.wait_state("complete")
        job = printer.get("/server/history/list")["jobs"][0]
        assert job["auxiliary_data"][0]["value"] == [7]
        deadline = time.monotonic() + 5
        while sum(mm for _path, mm in used) < job["filament_used"] - 0.01 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert {path for path, _mm in used} == {"/api/v1/spool/7/use"}
        assert sum(mm for _path, mm in used) == pytest.approx(job["filament_used"], rel=0.001)
        # Klipper restarting puts the extruder back at zero; the next print is still charged in full.
        printer.post("/_sim/reset")
        used.clear()
        printer.post("/printer/print/start", {"filename": "part.gcode"})
        printer.wait_state("complete")
        deadline = time.monotonic() + 5
        while sum(mm for _path, mm in used) < job["filament_used"] - 0.01 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sum(mm for _path, mm in used) == pytest.approx(job["filament_used"], rel=0.001)
        printer.post("/server/spoolman/spool_id", {})
        assert printer.get("/server/spoolman/spool_id") == {"spool_id": None}
    finally:
        server.shutdown()


@pytest.mark.parametrize("path", sorted((SIM.parents[1] / "tests/printers/fixtures/u1_native").glob("*.gcode"))
                         or [None], ids=lambda p: p.stem if p else "none")
def test_files_a_real_u1_printed_do_not_stop_the_simulated_one(path, tmp_path):
    if path is None:
        pytest.skip("run outside a Print Handy checkout")
    u1 = personality.load("snapmaker_u1")
    timeline = gcode.Interpreter(u1.rules, u1.machine(), None).file(path)
    assert [value for _t, kind, value in timeline.events if kind == "error"] == []
    unknown = {value for _t, kind, value in timeline.events if kind == "console" and "Unknown" in value}
    assert unknown <= {'// Unknown command:"SET_PRINT_AUTO_BED_LEVELING"', '// Unknown command:"SET_TIME_LAPSE_CAMERA"'}


def test_a_new_printer_is_only_a_new_file(sim, tmp_path):
    source = (SIM / "personalities/klipper_generic.toml").read_text(encoding="utf-8")
    mine = tmp_path / "my_voron.toml"
    mine.write_text(source.replace("Generic Klipper", "My Voron").replace('hostname = "voron"', 'hostname = "mine"'))
    printer = sim(str(mine))
    assert printer.get("/printer/info")["hostname"] == "mine"
    assert printer.get("/_sim/state")["personality"] == "my_voron"


@pytest.mark.parametrize("name", NAMES)
def test_every_assumption_is_listed_in_the_readme(name):
    marked = set(re.findall(r"ASSUMED\(([\w-]+)\)", (SIM / f"personalities/{name}.toml").read_text(encoding="utf-8")))
    listed = set(re.findall(r"^\| `([\w-]+)` \|", (SIM / "README.md").read_text(encoding="utf-8"), re.M))
    assert marked <= listed
    prefix = {"ad5x_zmod": "ad5x-", "snapmaker_u1": "u1-"}.get(name)
    assert not prefix or {i for i in listed if i.startswith(prefix)} == marked
