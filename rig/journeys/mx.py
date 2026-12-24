"""Tiny Matrix driver for the rig: say something as @driver, print what the bot answers.
usage: mx.py say "text" [wait_s]   |   mx.py file path [wait_s]   |   mx.py tail [n]"""
import json, sys, time, uuid, urllib.request, urllib.parse, pathlib, mimetypes
S = json.loads(pathlib.Path.home().joinpath("ph-rig/matrix/rig-state.json").read_text())
HS, TOK, ROOM, BOT = "http://127.0.0.1:8008", S["driver_token"], S["room_id"], S["users"]["printhandy"]
def call(method, path, body=None, raw=None, ctype="application/json"):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(HS + path, method=method, data=data, headers={"Authorization": "Bearer " + TOK, "Content-Type": ctype})
    with urllib.request.urlopen(req, timeout=60) as r: return json.load(r)
R = urllib.parse.quote(ROOM)
def send(content): return call("PUT", f"/_matrix/client/v3/rooms/{R}/send/m.room.message/{uuid.uuid4().hex}", content)["event_id"]
def messages(n=30):
    out = call("GET", f"/_matrix/client/v3/rooms/{R}/messages?dir=b&limit={n}")["chunk"]
    return [e for e in reversed(out) if e.get("type") == "m.room.message"]
def show(after=None, n=30):
    seen = after is None
    for e in messages(n):
        if seen:
            c = e["content"]; who = "BOT" if e["sender"] == BOT else e["sender"].split(":")[0]
            edit = " (edit)" if c.get("m.relates_to", {}).get("rel_type") == "m.replace" else ""
            print(f"--- {who}{edit} [{c.get("msgtype")}]\n{c.get("body", "")}")
        if e["event_id"] == after: seen = True
def settle(after, wait):
    last, end = None, time.time() + wait
    while time.time() < end:
        time.sleep(2); ids = [e["event_id"] for e in messages()]
        if ids and ids[-1] != after and ids[-1] == last: break
        last = ids[-1] if ids else None
    show(after)
cmd = sys.argv[1]
if cmd == "say":
    settle(send({"msgtype": "m.text", "body": sys.argv[2]}), float(sys.argv[3]) if len(sys.argv) > 3 else 20)
elif cmd == "file":
    p = pathlib.Path(sys.argv[2]); ct = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    mxc = call("POST", "/_matrix/media/v3/upload?filename=" + urllib.parse.quote(p.name), raw=p.read_bytes(), ctype=ct)["content_uri"]
    settle(send({"msgtype": "m.file", "body": p.name, "url": mxc, "info": {"size": p.stat().st_size, "mimetype": ct}}), float(sys.argv[3]) if len(sys.argv) > 3 else 60)
else:
    show(n=int(sys.argv[2]) if len(sys.argv) > 2 else 15)
