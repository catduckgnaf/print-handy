"""Create the rig accounts and the unencrypted test room. Safe to rerun."""
import json, os, urllib.request, urllib.error, pathlib
HS = "http://127.0.0.1:8008"
env = dict(l.split("=", 1) for l in pathlib.Path(".env").read_text().split())
def call(method, path, body=None, token=None):
    req = urllib.request.Request(HS + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, json.load(e)
def account(user, password):
    code, out = call("POST", "/_matrix/client/v3/login", {"type": "m.login.password", "identifier": {"type": "m.id.user", "user": user}, "password": password, "initial_device_display_name": "ph-rig bootstrap"})
    if code == 200: return out
    body = {"username": user, "password": password, "initial_device_display_name": "ph-rig bootstrap"}
    code, out = call("POST", "/_matrix/client/v3/register", body)
    if code == 401:
        body["auth"] = {"type": "m.login.registration_token", "token": env["REG_TOKEN"], "session": out["session"]}
        code, out = call("POST", "/_matrix/client/v3/register", body)
    assert code == 200, (user, code, out)
    return out
who = {n: account(n, env[k]) for n, k in (("catduck", "CATDUCK_PASSWORD"), ("printhandy", "BOT_PASSWORD"), ("driver", "DRIVER_PASSWORD"))}
tok = {n: v["access_token"] for n, v in who.items()}
state = pathlib.Path("rig-state.json")
saved = json.loads(state.read_text()) if state.exists() else {}
room = saved.get("room_id")
if not room:
    code, out = call("POST", "/_matrix/client/v3/createRoom", {"name": "Print Handy Rig", "preset": "private_chat", "invite": [who["printhandy"]["user_id"], who["driver"]["user_id"]],
                     "power_level_content_override": {"users": {who["printhandy"]["user_id"]: 50}}}, tok["catduck"])
    assert code == 200, out
    room = out["room_id"]
for n in ("printhandy", "driver"):
    code, out = call("POST", f"/_matrix/client/v3/rooms/{room}/join", {}, tok[n]); assert code == 200, (n, out)
saved = {"room_id": room, "users": {n: v["user_id"] for n, v in who.items()}, "bot_token": tok["printhandy"], "driver_token": tok["driver"]}
state.write_text(json.dumps(saved, indent=1)); os.chmod(state, 0o600)
code, out = call("GET", f"/_matrix/client/v3/rooms/{room}/state/m.room.encryption", token=tok["catduck"])
print("room", room, "users", saved["users"], "encrypted" if code == 200 else "unencrypted")
