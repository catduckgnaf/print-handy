"""#2039: remaining alerts, watch notices, roasts, pending-launch notices, and reposts
display readable chat-safe names while keeping exact raw filenames for identity and control.
"""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace as S
from unittest import mock

from PIL import Image

from corpus import fake_discord
from print_handy.bot import runtime
from print_handy.core import launch_state, print_name
from print_handy.core import visual_watch as _vw
from print_handy.runtime import bambu_watch, lane_data_sync, plan_timelapse, print_control, roast_chat, roast_post
from print_handy.runtime import discord_print_summary as summary
from print_handy.runtime import moonraker_discord_announcements as announcer
from print_handy.runtime import moonraker_event_listener as mel
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import print_records

SHA = "5869735638d19cbd24e19e141476903f94d919f2b4f401dfe5e3b72af8b18965"
RAW = f"3mf_print/@everyone_plate_2_{SHA}.gcode"
JP = f"ドラゴン_plate_1_{SHA}.gcode"
HASH_ONLY = f"{SHA}.gcode"
WANT = "@\u200beveryone · Plate 2"


def _jpeg_bytes(color):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="JPEG")
    return buf.getvalue()


def test_bambu_watch_alerts_use_readable_chat_safe_names_and_keep_raw_identity(tmp_path, monkeypatch):
    frame_path = tmp_path / "frame.jpg"
    written = []
    web_alerts = []
    button_posts = []
    posts = []
    auto_pauses = []

    def fake_write_frame(filename, image):
        written.append(filename)
        frame_path.write_bytes(image)
        return frame_path

    monkeypatch.setattr(bambu_watch, "write_frame", fake_write_frame)
    monkeypatch.setattr(bambu_watch, "_web_alert",
                        lambda message, kind, filename, **fields: web_alerts.append((message, kind, filename)))
    monkeypatch.setattr(pab, "post_visual_alert",
                        lambda token, chat, text, filename, path, **kw: button_posts.append(("visual", text, filename)) or True)
    monkeypatch.setattr(pab, "post_visual_dark_notice",
                        lambda token, chat, text, filename, **kw: button_posts.append(("dark", text, filename)) or True)
    monkeypatch.setattr(pab, "post_visual_text_alert",
                        lambda token, chat, text, filename, **kw: button_posts.append(("text", text, filename)) or True)

    jpeg_a = _jpeg_bytes((220, 40, 40))
    jpeg_b = _jpeg_bytes((40, 40, 220))

    bambu_watch.deliver_visual_alert(RAW, jpeg_a, "spaghetti", post=posts.append,
                                     token="tok", chat_id="42", buttonless=False, identity="id-1")
    bambu_watch.deliver_dark_notice(JP, post=posts.append, token="tok", chat_id="42",
                                    buttonless=False, identity="id-2")
    bambu_watch.deliver_visual_text_alert(HASH_ONLY, "cam down", post=posts.append,
                                          token="tok", chat_id="42", buttonless=False, identity="id-3")
    bambu_watch._post_watch_not_running(RAW, posts.append)

    assert written == [RAW]
    assert [fn for _msg, _kind, fn in web_alerts] == [RAW, JP, HASH_ONLY]
    assert [fn for _kind, _text, fn in button_posts] == [RAW, JP, HASH_ONLY]
    assert button_posts[0][1].startswith(f"Print camera check: {WANT}\n")
    assert button_posts[1][1].startswith("Camera check: ドラゴン · Plate 1 —")
    assert button_posts[2][1].startswith("Print camera check: Untitled print\n")
    assert posts[0].startswith(f"Camera watch is on but not running for {WANT}:")

    cfg_data = {"visual_watch": {"enabled": True, "sensitivity": 3, "auto_pause_early": True,
                                 "early_layers": 10, "early_interval_s": 120}}
    monkeypatch.setattr(_vw._config, "cfg", lambda: cfg_data)
    frames = [jpeg_a, jpeg_b]
    verdicts = [("ok", "fine"), ("spaghetti", "tangled"), ("spaghetti", "tangled")]
    wall_t = [1000.0]

    monitor = bambu_watch.BambuPrintMonitor(
        RAW,
        status_fn=lambda: {"state": "printing", "filename": RAW, "layer": 1, "total_layer": 20},
        camera_fn=lambda: frames.pop(0) if frames else jpeg_b,
        post=posts.append,
        watch=_vw.VisualPrintWatch(),
        verdict=lambda image, prompt: verdicts.pop(0),
        alert=lambda fn, img, text, **kw: posts.append(f"ALERT:{fn}:{text}"),
        auto_pause=lambda fn, ident: auto_pauses.append((fn, ident)) or "Paused.",
        watch_mode_fn=lambda: (_vw.WATCH_MODE_EARLY, True),
        wall=lambda: wall_t[0],
        clock=lambda: wall_t[0],
    )
    monitor._note_layerless_watch()
    monkeypatch.setattr(monitor._watch.failures, "recovered", lambda: True)
    monitor._visual_check_once("periodic", 1)
    monkeypatch.setattr(monitor._watch.failures, "recovered", lambda: False)
    frames[:] = [jpeg_a, jpeg_b]
    monitor._last_frame = None
    monitor._visual_check_once("layer_progress", 1)
    wall_t[0] += _vw.EVIDENCE_MIN_SPACING_S + 1.0
    monitor._visual_check_once("layer_progress", 2)

    assert auto_pauses == [(RAW, monitor._identity)]
    assert any(p.startswith(f"Camera watch: {WANT} reports no layer numbers") for p in posts)
    assert any(p == _vw.recovery_text(WANT) for p in posts)
    assert any(p == f"Auto-pause: {WANT}\nPaused." for p in posts)
    for post_text in posts + [t for _k, t, _f in button_posts] + [m for m, _k, _f in web_alerts]:
        if post_text.startswith("ALERT:"):
            continue
        assert SHA not in post_text
        assert "@everyone" not in post_text
        assert "3mf_print/" not in post_text


def test_moonraker_listener_alerts_use_readable_chat_safe_names(tmp_path, monkeypatch):
    posts = []
    retired = []
    monkeypatch.setattr(mel, "post", posts.append)
    monkeypatch.setattr(mel, "log", lambda line: None)
    monkeypatch.setattr(mel, "warn", lambda line: None)
    monkeypatch.setattr(mel, "capture_stop", lambda *a, **k: None)

    with mock.patch.object(mel.print_summary, "find_job",
                           return_value=({"title": "/srv/private/vault/@everyone_Bracket_v2.3mf"}, None)):
        assert mel._cancel_title(RAW) == "@\u200beveryone Bracket v2"
    with mock.patch.object(mel.print_summary, "find_job", return_value=(None, None)):
        assert mel._cancel_title(RAW) == WANT
        assert mel._cancel_title("") == "the print"

    fake_ctrl = mock.Mock()
    fake_ctrl.force_reboot.return_value = (True, "Rebooted.")
    monkeypatch.setattr("print_handy.printer_control.for_printer", lambda *a: fake_ctrl)
    monkeypatch.setattr(mel, "_buttonless_standalone", lambda: False)
    monkeypatch.setattr(mel, "_bot_token", lambda: "tok")
    monkeypatch.setattr(pab, "retire_alerts",
                        lambda tok, fn, note, **kw: retired.append((fn, note)))
    ok, _msg = mel.screen_cancel_reboot(
        RAW, status_reader=lambda: {"state": "cancelled", "klippy": "ready"},
    )
    assert ok and retired == [(RAW, "Cleared after the screen cancel; nothing to do.")]
    assert posts[0].startswith(f"Screen cancel on {WANT}. Force restarting")

    runout_generic = mel.manual_resume_tracking_message("job.gcode", slot=1)
    assert "Untitled print, IFS slot 1" in runout_generic
    runout_raw = mel.manual_resume_tracking_message(RAW, slot=2)
    assert f"Filament runout recovery for {WANT}, IFS slot 2." in runout_raw

    jam_text = mel.jam_message(RAW, {"slot": 1})
    repause_text = mel.jam_repause_message(RAW, {"slot": 1}, 2, 15)
    open_q = mel.open_question_start_notice({"filename": RAW, "slot": 1})
    assert f"while printing {WANT}." in jam_text
    assert f"while printing {WANT}, so the filament is not moving" in repause_text
    assert f"from {WANT} has not been answered" in open_q

    monkeypatch.setattr(mel.print_records, "load_context", lambda key: {})
    monkeypatch.setattr(mel.print_records, "latest_completed_record", lambda key: {})
    meta = mel._short_meta(f"/srv/private/vault/@everyone_plate_2_{SHA}.gcode")
    assert meta["title"] == "@everyone · Plate 2"
    assert "\u200b" not in meta["title"] and "/srv/private" not in meta["title"]

    lst = mel.Listener()
    lst.filename = RAW
    slot_warn = lst._slot_agreement(sources=(3, 2, None, None))
    assert f"Slot check warning for {WANT}:" in slot_warn

    lst.state = "printing"

    async def broken_on_status(_ps, _reason):
        lst.state = "error"
        raise RuntimeError("boom")

    monkeypatch.setattr(lst, "_on_status", broken_on_status)
    asyncio.run(lst.on_status({"state": "error"}, "event"))
    assert f"Printer now reports error: {WANT}." in posts[-1]

    asyncio.run(lst._handle_message(
        None, json.dumps({"method": "notify_gcode_response", "params": ["Printing with bed mesh: "]}),
    ))
    assert posts[-1] == f"{mel.NO_MESH_ALERT}\nPrint: {WANT}"

    for text in (posts + [runout_raw, jam_text, repause_text, open_q, slot_warn]):
        assert SHA not in text
        assert "@everyone" not in text
        assert "3mf_print/" not in text
        assert "/srv/private" not in text


def test_slot_agreement_warning_and_announcements_escape_and_clean_names(tmp_path, monkeypatch):
    warn_text = lane_data_sync.slot_agreement_warning(job_slot=1, ifs_chan=2, filename=RAW)
    assert warn_text is not None
    assert f"Slot check warning for {WANT}:" in warn_text
    assert SHA not in warn_text and "@everyone" not in warn_text

    monkeypatch.setattr(plan_timelapse, "clips", lambda plan_id: ["clip.mp4"])
    partial = announcer.partial_timelapse_notice("plan-1", RAW)
    assert partial == (
        f"Print stopped: {WANT}. Plan cancelled partway; partial timelapse of the plates finished so far."
    )

    state_path = tmp_path / "announcer_state.json"
    state_path.write_text(json.dumps({
        "job_key": RAW, "printing": True, "announced_completion": False,
        "record_written": False, "print_started_at": 100.0,
    }), encoding="utf-8")
    monkeypatch.setattr(announcer, "STATE", state_path)
    monkeypatch.setattr(announcer, "get_job", lambda: {
        "state": "Operational",
        "job": {"file": {"display": RAW, "path": RAW}},
        "progress": {"completion": 100.0},
        "stats": {},
    })
    monkeypatch.setattr(announcer.print_summary, "find_job",
                        lambda fn: ({"title": "/srv/private/vault/Bracket_v2.3mf"}, None))
    monkeypatch.setattr(announcer, "roast_facts", lambda *a, **k: {"print_number": 19})
    monkeypatch.setattr(announcer, "queue_completion_record", lambda *a, **k: None)
    monkeypatch.setattr(announcer, "load_context", lambda key: {})
    assert announcer.main() == 0
    saved = announcer.load_state()
    pending_roast = announcer.pending_roast_subject(saved)
    assert pending_roast["title"] == "Bracket v2"
    assert "/srv/private" not in pending_roast["title"]


def test_roast_post_and_roast_chat_use_resolved_display_names(tmp_path, monkeypatch):
    seen_titles = []
    monkeypatch.setattr(mel, "generate_roast",
                        lambda title, **kw: seen_titles.append(title) or "A dry roast.")
    monkeypatch.setattr(roast_post.announcer, "roast_facts", lambda *a, **k: {})

    with mock.patch.object(roast_post.print_summary, "find_job", return_value=(None, None)):
        assert roast_post.roast_for_print(
            "benchy_0.4n_0.2mm_PLA_MK4S_1h23m.gcode", "completed", printer_id="p1", key="k1",
        ) == "A dry roast."
        assert roast_post.roast_for_print(
            HASH_ONLY, "completed", printer_id="p1", key="k3", facts={"print_number": 14},
        ) == "A dry roast."
    with mock.patch.object(roast_post.print_summary, "find_job",
                           return_value=({"title": "/srv/private/vault/Secret-Stand_v2.3mf"}, None)):
        assert roast_post.roast_for_print(RAW, "completed", printer_id="p1", key="k2") == "A dry roast."
    assert seen_titles == ["benchy", "Print #14", "Secret-Stand v2"]

    prints = tmp_path / "Prints"
    prints.mkdir()
    monkeypatch.setattr(print_records, "PRINTS_DIR", prints)
    monkeypatch.setattr(print_control, "_load_number_registry",
                        lambda numbers_path=None: {"numbers": {}, "launches": []})
    rows = []
    for idx, title in ((1, "/srv/private/vault/Bracket_v2.3mf"), (2, HASH_ONLY)):
        job_dir = tmp_path / f"job{idx}"
        job_dir.mkdir()
        (job_dir / "JOB.json").write_text(json.dumps({"title": title}), encoding="utf-8")
        (prints / f"print-{idx:04d}.json").write_text(json.dumps({
            "print_number": idx, "title": title, "status": "completed",
            "print_duration_seconds": 600, "filament_used_g": 10.0,
            "completed_at": "2026-11-06T02:00:00Z",
        }), encoding="utf-8")
        rows.append({"index": idx, "title": title, "job_json": job_dir / "JOB.json",
                     "record": job_dir / "x.launch.json", "launched_at": float(idx)})

    state = tmp_path / "roast_state.json"
    reply_path = roast_chat.roast_reply("roast print 1", rows=rows, state_path=state)
    reply_hash = roast_chat.roast_reply("roast print 2", rows=rows, state_path=state)
    assert reply_path.startswith("Print #1, Bracket v2: ") and "/srv/private" not in reply_path
    assert reply_hash.startswith("Print #2, that print: ") and "Print #2, Print #2" not in reply_hash
    assert SHA not in reply_hash


def test_pending_launch_notice_and_alert_button_reposts_hide_paths_and_hashes(cfg, tmp_path, monkeypatch):
    discord = fake_discord.FakeDiscord(
        auto=False, chat_id=int(cfg["discord"]["chat_id"]),
        operator_id=int(cfg["discord"]["allowed_user_ids"]),
    )
    core = runtime.BotCore(discord.client, cfg)
    lease = launch_state.acquire("printer-a", remote=RAW)
    lease.submitting()
    try:
        asyncio.run(core.announce_pending_launch())
    finally:
        lease.release()
        launch_state.reset_submitted()

    assert len(discord.sent) == 1
    assert WANT in discord.sent[0]
    assert "@everyone" not in discord.sent[0] and SHA not in discord.sent[0] and "3mf_print/" not in discord.sent[0]

    discord2 = fake_discord.FakeDiscord(
        auto=False, chat_id=int(cfg["discord"]["chat_id"]),
        operator_id=int(cfg["discord"]["allowed_user_ids"]),
    )
    core2 = runtime.BotCore(discord2.client, cfg)
    monkeypatch.setattr(launch_state, "pending_for_roster",
                        lambda *a, **k: [{"printer": "printer-a", "remote": "",
                                          "job_json": "/srv/private/vault/Secret_Job_v2.json"}])
    asyncio.run(core2.announce_pending_launch())
    assert "Secret Job v2" in discord2.sent[0]
    assert "/srv/private" not in discord2.sent[0] and ".json" not in discord2.sent[0]

    reposted = []
    alerts_state = tmp_path / "alerts.json"
    monkeypatch.setattr(pab, "STATE", alerts_state)
    monkeypatch.setattr(pab._config, "discord_token", lambda: "tok")
    monkeypatch.setattr(pab._config, "discord_chat_id", lambda: "42")
    monkeypatch.setattr(pab, "post_with_buttons",
                        lambda token, ch, content, kind, fn, **kw: reposted.append((content, kind, fn)) or False)

    fake_ctrl = mock.Mock()
    fake_ctrl.is_bambu_lan.return_value = False
    fake_ctrl.resume.return_value = (False, "Resume sent, but the printer still reports paused.")
    with mock.patch("print_handy.printer_control.for_printer", return_value=fake_ctrl), \
            mock.patch.object(print_control, "status", return_value={"klippy": "ready", "state": "printing", "filename": RAW}):
        pab.handle_click("pause", {"kind": "visual", "filename": RAW}, pause_wait_s=0.01, pause_poll_s=0)
    with mock.patch("print_handy.printer_control.for_printer", return_value=fake_ctrl), \
            mock.patch.object(print_control, "status", return_value={"klippy": "ready", "state": "paused", "filename": RAW}):
        pab.handle_click("resume", {"kind": "paused", "filename": RAW})

    assert len(reposted) == 2
    assert reposted[0][0].startswith(f"Camera check: {WANT} is still printing")
    assert reposted[1][0] == f"Still paused: {WANT}. Tap Resume or Cancel below."
    assert all(fn == RAW for _c, _k, fn in reposted)
    stored = json.loads(alerts_state.read_text(encoding="utf-8"))
    assert len(stored) == 2 and all(row["filename"] == RAW for row in stored.values())
    assert all(SHA not in text and "@everyone" not in text for text, _k, _fn in reposted)
