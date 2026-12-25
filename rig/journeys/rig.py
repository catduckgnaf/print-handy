"""Print Handy rig: drive the staging bot over Matrix as @driver and check what happened.

Standard library only. Runs on the rig machine, next to the homeserver, the simulators and the
staging container. A journey is a plain script: say things, answer the bot's numbered
questions by their choice text, then assert on chat, simulator, Spoolman and logs.
"""
from __future__ import annotations

import json
import mimetypes
import pathlib
import re
import subprocess
import time
import urllib.parse
import urllib.request
import uuid

HOME = pathlib.Path.home() / "ph-rig"
STATE = json.loads((HOME / "matrix" / "rig-state.json").read_text())
HS = "http://127.0.0.1:8008"
ROOM = urllib.parse.quote(STATE["room_id"])
BOT = STATE["users"]["printhandy"]
STAGING = "ph-rig-staging"
LAST_CHAT = None
SIMS = {"sim-ad5x": "http://127.0.0.1:7125", "sim-u1": "http://127.0.0.1:7126"}
_CHOICE = re.compile(r"^(\d{1,3})\.\s+(.*)$")


class JourneyError(AssertionError):
    pass


def _http(method, url, body=None, raw=None, ctype="application/json", token=None, timeout=60):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    headers = {"Content-Type": ctype}
    if token:
        headers["Authorization"] = "Bearer " + token
    with urllib.request.urlopen(urllib.request.Request(url, method=method, data=data, headers=headers),
                                timeout=timeout) as resp:
        return json.load(resp)


class Chat:
    """The test room as @driver. Only messages after this object was made are seen."""

    def __init__(self, name):
        self.name = name
        self.token = STATE["driver_token"]
        self.started = time.time()
        self.mark = self._send({"msgtype": "m.notice", "body": f"--- journey: {name} ---"})
        self.used = set()  # event ids of prompts already answered
        global LAST_CHAT
        LAST_CHAT = self

    def _mx(self, method, path, **kw):
        return _http(method, HS + path, token=self.token, **kw)

    def _send(self, content):
        return self._mx("PUT", f"/_matrix/client/v3/rooms/{ROOM}/send/m.room.message/{uuid.uuid4().hex}",
                        body=content)["event_id"]

    def say(self, text):
        print(f"  > {text}")
        return self._send({"msgtype": "m.text", "body": text})

    def upload(self, path):
        path = pathlib.Path(path)
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        mxc = self._mx("POST", "/_matrix/media/v3/upload?filename=" + urllib.parse.quote(path.name),
                       raw=path.read_bytes(), ctype=ctype)["content_uri"]
        print(f"  > [file {path.name}]")
        return self._send({"msgtype": "m.file", "body": path.name, "url": mxc,
                           "info": {"size": path.stat().st_size, "mimetype": ctype}})

    def bot_messages(self):
        """Bot messages since the journey began, oldest first, edits folded into their original."""
        chunk = self._mx("GET", f"/_matrix/client/v3/rooms/{ROOM}/messages?dir=b&limit=100")["chunk"]
        events, out, seen = list(reversed(chunk)), [], False
        for event in events:
            if event["event_id"] == self.mark:
                seen = True
                continue
            if not seen or event.get("type") != "m.room.message" or event["sender"] != BOT:
                continue
            content = event["content"]
            relates = content.get("m.relates_to") or {}
            if relates.get("rel_type") == "m.replace":
                for row in out:
                    if row["id"] == relates.get("event_id"):
                        row["body"] = (content.get("m.new_content") or {}).get("body", content.get("body", ""))
                continue
            out.append({"id": event["event_id"], "body": content.get("body", "")})
        return out

    def wait_for(self, needle, timeout=120, fresh=False):
        """The first bot message containing ``needle`` (``fresh``: one not yet answered)."""
        end = time.time() + timeout
        while time.time() < end:
            for row in self.bot_messages():
                if needle.lower() in row["body"].lower() and not (fresh and row["id"] in self.used):
                    return row
            time.sleep(1.5)
        tail = "\n".join(f"    | {line}" for row in self.bot_messages()[-4:] for line in row["body"].splitlines())
        raise JourneyError(f"no bot message containing {needle!r} within {timeout} s. Last messages:\n{tail}")

    def first_of(self, needles, timeout=120):
        """Whichever of ``needles`` the bot says first, in an unanswered message: (needle, message)."""
        end = time.time() + timeout
        while time.time() < end:
            for row in self.bot_messages():
                for needle in needles:
                    if needle.lower() in row["body"].lower() and row["id"] not in self.used:
                        return needle, row
            time.sleep(1.5)
        raise JourneyError(f"none of {needles} within {timeout} s")

    def answer(self, question, choice, timeout=120, ack=True):
        """Answer the numbered question containing ``question`` with the choice whose text starts with ``choice``.

        Replies with the number, never the text: free text can be claimed by another handler."""
        row = self.wait_for(question, timeout, fresh=True)
        choices = {m[2].strip(): m[1] for line in row["body"].splitlines() if (m := _CHOICE.match(line.strip()))}
        for text, number in choices.items():
            if text.lower().startswith(choice.lower()):
                self.used.add(row["id"])
                print(f"  ? {row['body'].splitlines()[0][:90]}")
                self.say(number)
                if ack:  # the copies question is answered without an "Answered by message" note
                    self.wait_for(f"Answered by message: {text}", 30)
                return text
        raise JourneyError(f"question {question!r} has no choice starting {choice!r}; it offers {list(choices)}")

    def expect_absent(self, needle):
        hits = [row["body"].splitlines()[0] for row in self.bot_messages() if needle.lower() in row["body"].lower()]
        if hits:
            raise JourneyError(f"bot said something containing {needle!r}: {hits}")


def sim(printer, path):
    return _http("GET", SIMS[printer] + path, timeout=15)["result"]


def print_state(printer):
    status = sim(printer, "/printer/objects/query?print_stats&virtual_sdcard")["status"]
    return status["print_stats"]["state"], status["print_stats"]["filename"]


def wait_state(printer, wanted, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        state, _name = print_state(printer)
        if state in wanted:
            return state
        time.sleep(2)
    raise JourneyError(f"{printer} did not reach {wanted} within {timeout} s (now {print_state(printer)})")


def spools():
    """{spool id: remaining grams} from the staging container's bundled Spoolman."""
    code = ("import json,urllib.request;"
            "print(json.dumps({s['id']: s['remaining_weight'] for s in "
            "json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/v1/spool'))}))")
    out = subprocess.run(["docker", "exec", STAGING, "python3", "-c", code], capture_output=True, text=True,
                         check=True).stdout
    return {int(k): float(v) for k, v in json.loads(out).items()}


def staging_errors(since_epoch):
    """ERROR lines and tracebacks the staging container logged since ``since_epoch``."""
    out = subprocess.run(["docker", "logs", STAGING, "--since", str(int(since_epoch))], capture_output=True,
                         text=True)
    lines = (out.stdout + out.stderr).splitlines()
    return [line for line in lines if " ERROR " in line or line.startswith("Traceback")]


def image():
    out = subprocess.run(["docker", "inspect", STAGING, "--format",
                          '{{index .Config.Labels "org.opencontainers.image.revision"}}'],
                         capture_output=True, text=True).stdout.strip()
    return out[:10] or "unknown"


def check(ok, what):
    print(f"  {'ok  ' if ok else 'FAIL'} {what}")
    if not ok:
        raise JourneyError(what)


def sim_post(printer, path, body=None):
    return _http("POST", SIMS[printer] + "/_sim/" + path, body=body or {}, timeout=15)


def sim_state(printer):
    return sim(printer, "/_sim/state")


def start_single_color(chat, model, printer_name="Sim U1", color="White PLA"):
    """The shared opening: upload, pick the printer, color, one copy, slice and print. Returns the start post."""
    chat.upload(model)
    chat.answer("Which printer should I print this on?", printer_name)
    asked, _row = chat.first_of(("sliced this exact file before", "Choose the color for"), 180)
    if asked.startswith("sliced"):
        chat.answer("sliced this exact file before", "Start over")
    chat.answer("Choose the color for", color, timeout=180)
    chat.answer("How many copies?", "One copy", ack=False)
    chat.answer("Ready to slice", "Slice and print now", timeout=180)
    return chat.wait_for("Print started:", 420)


def transcript(chat, last=12):
    for row in chat.bot_messages()[-last:]:
        print("    | " + row["body"].replace("\n", "\n    | "))


def notice(text):
    """Post a notice to the test room as @driver. The bot does not answer notices."""
    _http("PUT", HS + f"/_matrix/client/v3/rooms/{ROOM}/send/m.room.message/{uuid.uuid4().hex}",
          body={"msgtype": "m.notice", "body": text}, token=STATE["driver_token"])
