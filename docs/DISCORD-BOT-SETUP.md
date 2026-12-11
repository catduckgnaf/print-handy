# Discord bot setup

The goal: Print Handy in your Discord server, answering `/print-help` in its print channel. Getting there takes about 15 minutes: make a Discord bot, invite it, paste two IDs and a token. Docker users put the token in `.env` instead of the wizard.

For the standalone commands below, start in the repository root with the installation's Python environment activated. For installation itself, use [Docker](DOCKER.md) or the [standalone bot](STANDALONE.md).

The [wiki setup entry](https://github.com/catduckgnaf/print-handy/wiki/Discord-Bot-Setup)
links here: this versioned page is the authoritative guide.

## 1. Create the bot

1. Open https://discord.com/developers/applications and click **New Application**. Name it (for example "Print Handy").
2. On **General Information**, copy the **Application ID**. You need it for the invite link.
3. Open **Bot**, click **Reset Token**, and copy the token. Treat it like a password: anyone with it controls the bot.
4. Still on **Bot**, under **Privileged Gateway Intents**, turn on **MESSAGE CONTENT**. Print Handy reads
   the messages in its channel. It does not need the Server Members or Presence intents.

## 2. Invite it to your server

Replace `<APPLICATION_ID>` and open the link:

```
https://discord.com/oauth2/authorize?client_id=<APPLICATION_ID>&scope=bot+applications.commands&permissions=274878024704
```

The scopes are `bot` and `applications.commands` (slash commands). The permission number is exactly these,
nothing more:

| Permission | Why |
|---|---|
| View Channels | See the print channel |
| Send Messages | Replies and status |
| Send Messages in Threads | Replies inside print threads |
| Embed Links | Status cards |
| Attach Files | Previews, G-code and timelapse videos |
| Read Message History | Follow the conversation and approvals |

## 3. Copy the IDs

1. In Discord, open **User Settings > Advanced** and turn on **Developer Mode**.
2. Right-click the print channel and choose **Copy Channel ID**.
3. Right-click your own name and choose **Copy User ID**. Repeat for anyone else allowed to print.

## 4. Give them to Print Handy

The setup wizard asks for the channel ID, the user IDs and the token. The token is typed hidden and saved
only to the data folder's `.env` file (mode 600); it is never printed or written to `config/local.yaml`.

Doing it by hand instead:

- Docker: put `DISCORD_BOT_TOKEN=...` and `PRINT_HANDY__DISCORD__CHAT_ID=...` in the `.env` file next to `docker-compose.yml` (the [Docker quickstart](DOCKER.md#first-run-configuration) has the whole sequence), then `docker compose up -d`.
- Standalone: put `DISCORD_BOT_TOKEN=...` in `~/.local/share/print-handy/.env` (or your `paths.state_home`),
  and set `discord.chat_id` in `config/local.yaml` (`discord.allowed_user_ids` is optional; see
  [Who can use the bot](#who-can-use-the-bot)). See [standalone bot](STANDALONE.md).

Use one bot token for one bot. Running two bots on the same token makes both answer, or neither.
Stop the old owner before starting the new one.
More generally: **one token, one instance per channel.** Two running instances that serve the same print
channel (a leftover second instance next to the container is the classic case) each receive every message in
it and both act, which looks exactly like random bot misbehavior. Sharing one token across instances is
supported only with a separate channel per instance, see [multi-instance](MULTI-INSTANCE.md). The standalone
bot logs a warning when Discord hands it a second READY on a live session, one sign of a competing login.

### Standalone configuration

The installer creates the configuration. For a manual install, edit `config/local.yaml`:

```yaml
bot:
  sync_commands: true
  health_port: 0
paths:
  state_home: ~/.local/share/print-handy
discord:
  chat_id: "123456789012345678"             # replace with your channel ID
  allowed_user_ids: ""                      # optional whitelist; empty lets everyone in the channel use the bot
  token_env: DISCORD_BOT_TOKEN
```

These IDs are placeholders, not usable setup values. `paths.state_home` is the data directory;
its name is historical. Keep the printer-specific configuration
created by the installer. This example only shows the Discord fields.

Store the real token in that data directory's `.env` using a local editor, not a shell command
that leaves the token in history. Restrict access with `chmod 600 ~/.local/share/print-handy/.env`.
Do not paste tokens into Discord, issue reports or screenshots. Reset an exposed token in the
Developer Portal and replace it locally. Never commit `.env` or `config/local.yaml`.

| Setting | Meaning |
|---|---|
| `discord.chat_id` | Only this channel and its threads are served |
| `discord.allowed_user_ids` | Optional whitelist: numeric user IDs separated by commas or spaces. Empty (the default) lets everyone in the print channel use the bot |
| `discord.denied_user_ids` | Optional deny list: numeric user IDs separated by commas or spaces. A denied user is refused even when whitelisted or the approval user |
| `discord.approval_user_id` | Optional approval users: numeric user IDs separated by commas or spaces. Each is always allowed to act; setting them does not restrict anyone else |
| `discord.approval_all_users` | `true` lets anyone allowed to use the bot approve prints (the Web UI checkbox "Anyone in the channel can approve"). A denied user is still refused. Default `false` |
| `discord.token_env` | Environment variable name holding the secret, not the token itself |
| `discord.bot_name` | Name in replies, and a name the bot answers to when mentioned; left at the default, the Discord account's name is used instead. Does not change the Discord account name |
| `bot.sync_commands` | Register slash commands at startup; default `true` |
| `bot.health_port` | Default `0`: no HTTP listener; leave disabled for this setup |
| `bot.health_stale_s` | Heartbeat freshness limit; default 120 seconds |

All settings support `PRINT_HANDY__SECTION__KEY` process-environment overrides, for example
`PRINT_HANDY__DISCORD__ALLOWED_USER_IDS="234567890123456789 345678901234567890"`.
The actual token still comes from the variable named by `token_env` (default `DISCORD_BOT_TOKEN`),
not a `discord.token` field. `PRINT_HANDY_CONFIG` selects an explicit configuration file.
See [settings and optional LLM/logging fields](STANDALONE.md#settings) and
[configuration load order](CONFIGURATION-YAML.md). Discord handles commands and print flows without a chat model; `[llm]` remains available for `/print-design`. Separately, the completion post (and the failure, cancel and confirmed-spaghetti posts) carries the one-line **roast** from the local roast corpus, no LLM needed: `vision.roast_enabled` is on by default, and setting it `false` (or `PRINT_HANDY__VISION__ROAST_ENABLED=false`) turns roasts off. See [The roast](TELEGRAM-BOT-SETUP.md#the-roast).

## Who can use the bot

By default, **the print channel is the access boundary**: anyone who can post in `discord.chat_id` can use
the bot, and channel participants share the channel's session. No user list is required, and the startup log
says so (`access: channel (everyone)`). Two opt-in lists refine that default:

- `discord.allowed_user_ids`: a whitelist. When set, only the listed users (plus the approval user) can use
  the bot; the startup log reads `access: whitelist (N users)`.
- `discord.denied_user_ids`: a deny list. A denied user is refused in every mode, even when whitelisted or
  the approval user.

A refusal is never silent: the bot logs the user ID and the reason at INFO and posts one short notice in the
channel per user per hour ("You are not on this bot's allowed list."). Approvals stay separate:
`discord.approval_user_id` names who may approve prints (one ID or several) and each is always allowed to act, but setting one never
restricts anyone else, and widening intake does not widen the live camera's own allowlist
(`approval_user_id` plus `allowed_user_ids`, as before).

A question's buttons belong to the person it was asked of. Another member pressing them gets "That question
was asked of someone else. Nothing changed."; an approval user may answer anyone's question. With no approval
user configured, nobody but the person asked can answer it. The one exception is the Stop button on a slice or
start in progress: anyone allowed may press it. Telegram, Matrix and web chat follow the same rule (#1146; on
Discord since 2.3.2).

### Yolo

Saying `yolo` with a model or link, or dropping an already-sliced `.gcode` / `.gcode.3mf` file, prints
without enforcing the usual checks: each check still runs, and a failed one is posted in the thread instead
of stopping the print. Two things are never waived:

- **Who may yolo.** Only a configured approval user (`approval_user_id` on that platform). With no approval
  user configured, nobody can yolo there and the bot says how to set one; `approval_all_users = true` lets
  everyone yolo only once at least one approval user is configured. In the Web UI chat the signed-in
  operator is the approval user, so yolo works there as print approvals do.
- **The printer's mechanical limits.** A move outside the printer's axis limits, a toolpath whose bounds
  cannot be verified (for example one that uses `SET_GCODE_OFFSET`, `M206`, `G10 L2` or `G54`-`G59`),
  and a heater target above the printer's absolute maximum (the fitted nozzle's safe limit or the model's
  hotend or bed maximum) still refuse.

## 5. Verify offline before connecting

Run in the repository root using the Python environment from installation:

```bash
python3 -m print_handy.bot check
```

This does not log into Discord or contact a printer. It checks mode, token presence (not validity),
channel, allowed users, discord.py, loaded handlers and writable state.
It creates the state directory and briefly writes a probe file there. Expect exit 0 and `ok` lines;
resolve each `FAIL` before proceeding. A valid configuration is not proof the token can log in.
Do not use `python3 -m print_handy.doctor` as this offline check: doctor can contact configured services.

## 6. First launch and health

Once the offline check passes, deliberately connect the bot to Discord:

```bash
python3 -m print_handy.bot run
```

Keep the printer listener stopped during this first check. As an allowed user in the configured
channel, send `/print-help` or plain `hello` with the optional LLM disabled. Expect the command list for
`/print-help`, and the short “didn't understand” reply for `hello`;
neither starts a print. Do not send model links, files or printer-control commands for verification.
Mentioning the bot works too: `@Print Handy help` (pick the bot from Discord's mention list) answers with
the same command list, and `@Print Handy spool list` runs `/spool list`. A mention of the bot's own role
counts, and so does its account name or server nickname typed at the start ("Print Handy, help"), or
`bot_name` when you set one. This needs no extra permission or intent beyond the invite above. A stranger
or a plain message in another channel is ignored. A mention of the bot in another channel runs nothing; an
allowed user gets one "only works in its print channel" reply, a denied or unlisted user gets none.

In a second terminal using the same environment and configuration:

```bash
python3 -m print_handy.bot health
```

Expect exit 0 with `ok standalone bot: connected as ...`. This reads the local heartbeat and
process identity, not the printer. It checks a live, connected process and freshness, not printer
readiness. Stop a foreground bot with Ctrl+C. Do not run a second copy alongside a service.
For user services, `scripts/install-standalone.sh` renders units but enables nothing; review its
printed instructions in [standalone systemd setup](STANDALONE.md#systemd) before enabling services.

## 7. Live camera Activity (optional)

Print Handy can show the printer camera live inside a Discord voice channel. The bot itself
cannot send video, Discord's bot API is audio-only, so the live view is an **Activity**: a
small web page that runs inside the voice channel, served by the *same* Discord application as
the bot (no second bot, no second token). The page plays the container's go2rtc restream of
the camera (MSE over WebSocket, proxied by the Activity server itself, so go2rtc stays on
loopback and is never exposed raw). An MJPEG or snapshot camera is transcoded to H.264
for that page even when the live feed values are left at their defaults; an RTSP or
WebRTC camera is relayed as it arrives until one of those values is changed.

### How the stream reaches the voice channel (the final design)

This is the settled design, not a fallback waiting on a native bot video path:

1. The camera (Moonraker, including Fluidd and Mainsail households, or OctoPrint) is
   pulled exactly once by go2rtc on loopback. Watchdog stills and timelapse capture read
   the same fan-out; nothing opens a second connection to the camera.
2. If the source is one the Activity player cannot open (MJPEG or snapshot), or the
   operator changed a live feed value, go2rtc publishes a second stream, `camera-live`,
   transcoded to H.264 at the configured height, frame rate and bitrate cap. An RTSP or
   WebRTC source at the default feed values is relayed as it arrives, so it must
   already be H.264: the live view plays nothing else. A camera that sends H.265
   (HEVC) over RTSP shows a blank view at the defaults. Set the camera to H.264, or
   change any live feed value, which turns the H.264 transcode on for it too.
3. The Activity server (loopback only) serves the page and proxies that stream. It admits
   only the allowlist, checked server-side from a Discord sign-in, and it serves the feed
   only while a viewing session is live.
4. A named tunnel carries that one origin to Discord. The viewer joins the configured
   voice channel and launches the Print Handy Activity there; the picture they watch is
   inside that voice channel, in the channel's Activity screen.
5. The bot's part is the session, not the picture: `/print-live start`, `stop` and
   `status` (plus the optional auto-start on a print) open and close the viewing session
   and post the pointer in chat. The bot joins no voice channel, sends no video track and
   captures no audio.

Native bot video is closed, for three recorded reasons. Discord's official bot API
exposes audio only: there is no bot video track, no bot camera tile and no bot Go Live.
Every library that appears to give a bot video is built on a user token and a selfbot
client, which Discord's terms ban and this project rules out absolutely (bot token only,
ever). And since 1 March 2026 every Discord call, bots and apps included, requires the
DAVE end-to-end encryption protocol, with the unencrypted fallback removed, so a custom
sender built on the pre-DAVE voice protocol could not produce viewable video in a
current channel even if the gateway accepted its frames. The Activity is therefore the
one supported way to put the camera inside a voice channel, and it is the design the
remaining live acceptance is checked against.

> **Honest status, read this first.** The first live Discord sitting has **not run yet**:
> everything below is built and covered by offline contract tests, but none of it has been
> exercised live against Discord, a real tunnel or a real camera. Portal screens and labels
> may differ from the current Developer Portal. Treat the feature as **unverified** until
> the live sitting happens and its result is recorded on. The bot-token-only rule
> is absolute: if any step ever seems to need a user token or a selfbot library, stop; that
> path is a no-go by design, not a workaround.

### What you set up, in order

Four pieces, in four places. Nothing here is automatic: creating the Discord application
changes, the tunnel and its credentials are operator steps (they are listed as manual
follow-ups on the #311 stage 4 PR), and Print Handy only consumes the results.

**1. A private voice channel.** Create (or pick) a voice channel limited to your household, 
the camera can see your home, so this channel is the privacy boundary. Note its ID
(Developer Mode on, right-click → Copy Channel ID) for `[live_stream] voice_channel_id`.
Server members need the **Use Embedded Activities** permission in that channel to launch
the Activity. `/print-live` only ever names this one channel.

**2. The Developer Portal (the same application as the bot).**

- Open the application → **Activities** → enable Activities for the app.
- **OAuth2 → General**: note the **Client ID** (the application ID) and generate/copy the
  **Client Secret**. The secret goes only into the deployment environment
  (`DISCORD_CLIENT_SECRET`, next step), never into a settings file, a screenshot or a chat.
- **Activities → URL Mappings**: map the root prefix `/` to your tunnel hostname (step 3),
  for example `ph-live.example.com`. One mapping is enough: the page, its sign-in endpoint
  and the feed all live behind the same origin, and the Activity server proxies the feed
  to go2rtc itself.
- The bot needs no new token and no new invite for this; the Activity runs under the same
  application the bot already belongs to.

**3. A named Cloudflare Tunnel.** Quick tunnels change hostname on every start and are for
experiments only; the product setup is a **named** tunnel on a domain whose DNS is on
Cloudflare, so the hostname survives restarts:

- In the Cloudflare dashboard (Zero Trust → Networks → Tunnels), create a tunnel and note
  its **token**; a credential, handled like the bot token: environment only
  (`TUNNEL_TOKEN`), never a settings value, never in logs or screenshots.
- Add a public hostname for the tunnel (the same hostname you mapped in step 2) with its
  service pointed at the Activity server on loopback: `http://127.0.0.1:<live port>`
  (`8091` in the examples, `[live_stream] port`, which the Unraid template pre-fills).
- Run the connector beside Print Handy: with Compose, the profiled sidecar does it
  (`docker compose --profile live-stream up -d`, with `CLOUDFLARED_IMAGE` set to a tested
  connector image); on Unraid, run a separate `cloudflared` container with the same token,
  sharing Print Handy's network (Extra Parameters `--network container:<print-handy container name>`),
  because `127.0.0.1` inside a container with its own network is that container, not Print Handy.
  If the tunnel is down, only the live view is unreachable; the bot and prints are
  unaffected. Set `[live_stream] activity_origin` to the hostname's https origin, for
  example `https://ph-live.example.com`.

**4. The deployment settings and secrets.** In the Web UI's **Live camera (Discord)** group,
a config file, or environment variables (all of them are in [SETTINGS.md](SETTINGS.md)):

| Piece | Where it goes |
|---|---|
| `live_stream.enabled = true` | settings |
| `live_stream.voice_channel_id` | settings; the private channel from step 1 |
| `live_stream.activity_origin` | settings; the tunnel's https origin from step 3 |
| `live_stream.port` | settings; the loopback port from step 3 (`8091` in the examples) |
| `DISCORD_CLIENT_ID` | environment; the application ID from step 2 (a plain identifier, not a secret) |
| `DISCORD_CLIENT_SECRET` | environment, secret, from step 2 |
| `LIVE_STREAM_SESSION_SECRET` | environment, secret; a long random value you generate; it signs the Activity sessions |
| `TUNNEL_TOKEN` | `.env` only, read by the cloudflared sidecar, never by Print Handy |

Restart the container after changing them: settings are read once at start. The supervisor
starts the Activity server only when **all** of them are present (the live gate's report,
mirrored in the container healthcheck, names whatever is missing); enabled but incomplete
is a healthy, reported state, not a crash.

### The allowlist: who may watch

Signing in is checked **server-side**, never trusted from the page: the Activity hands the
server a one-time code, the server exchanges it with Discord itself, reads your Discord
user ID from Discord, and admits only IDs on the allowlist; the same users the bot already
trusts: `[discord] approval_user_id` plus `allowed_user_ids`. Anyone else gets a plain
refusal, and a leaked Activity URL without a signed-in session serves nothing: the page
and the feed both require the session the sign-in sets. Keep `allowed_user_ids` to your
household, exactly as you would for print approvals.

### Using it

- `/print-live start` opens the viewing session and posts the pointer: join the configured
  voice channel and launch the **Print Handy** activity from its activity shelf.
  `/print-live stop` ends it; `/print-live status` reports it.
- Run `/print-live` from the print channel, or from the text chat of the configured
  live voice channel (`live_stream.voice_channel_id`) itself, where viewers already are.
  The voice channel's chat accepts `/print-live` only: every other command there gets the
  usual refusal, which names the print channel. The same `allowed_user_ids` check applies
  in both places.
- With `live_stream.auto_start_on_print = true` (off by default), a print start opens the
  session and posts the pointer automatically, and the session ends when that print ends.
- A session with nobody watching ends itself after `live_stream.empty_timeout_s`
  (default 300 s): viewer presence is counted from authenticated page loads, and leaving
  the Activity notes the leave. Enforcement happens as the session is touched; a
  `/print-live` command, a print transition, or the Activity server's own periodic check
  while it runs; there is no other background timer to know about.
- The bot joins no voice channel and captures no audio; it is never "in the call". Its
  presence signal is the session itself: when a session is live, the feed is available to
  allowlisted viewers in that one channel.

### Privacy notes

- The configured private channel only; the feature names no other channel, ever.
- Nothing is recorded or archived: the feed is pass-through, and stopping the session (or
  the print ending, or the empty timeout) ends it.
- go2rtc and the Activity server bind loopback inside the deployment; the only public
  surface is the tunnel hostname, behind the allowlist sign-in. Camera credentials stay
  between Print Handy, go2rtc (loopback) and the camera on your LAN, redacted in logs as
  everywhere else in Print Handy.
- One bot serves one printer's camera per instance (the multi-instance rule): a second
  printer is a second Print Handy instance with its own channel, tunnel hostname and
  settings.
- The printer's own screen is never the camera. Z-Mod lists its screen as a webcam
  entry (the `WEB_SCREEN` redirect), and screen UIs can carry prompts and information
  meant for whoever is standing at the printer. Automatic camera selection from the
  webcam registry skips screen feeds, and every live view that resolves its source
  there gets that rule. A printer whose only listed feed is its screen reports that
  no camera is available instead of streaming the display.

### Support and verification matrix

| Piece | Status |
|---|---|
| Moonraker cameras (incl. Fluidd/Mainsail households; the same Moonraker webcam registry) | Source resolution proven offline (webcams-API fixtures, derived-URL fallback); **not live-verified** |
| OctoPrint cameras | Source resolution proven offline (settings fixtures); **not live-verified** |
| Snapshot-only cameras | Valid live source of kind `snapshot` (still-image sequence, labelled as such); **not live-verified** |
| Bambu / Prusa / SDCP / stock-Flashforge cameras | Not in v1; they join through the same camera-source seam once their stills/stream sources are verified (see #294/#295) |
| Encoder plan (VAAPI / QSV / NVENC / CPU) | Command construction pinned by offline tests per vendor; **no GPU path verified on real hardware** |
| The Activity in Discord (desktop / mobile) | **Unverified**; the first live sitting has not run; the first live result belongs on, not in this table's wording |

## What a print looks like in Discord

Once the bot is running, this is the whole conversation for one print. Every step has buttons; typing the answer works too. These are mockups built from the bot's real message text and buttons, with placeholder names.

**Share a link and pick colors.**

![Paste a model link and choose a color](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-01-link-and-colors.png)

**Choose copies and confirm.** Nothing is sent to the printer until you tap a start button.

![Copies and the confirm buttons](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-02-copies-and-confirm.png)

**The print starts.**

![Print started post](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-03-print-start.png)

**It finishes,** with a timelapse when capture is on.

![Print complete post with timelapse](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-04-print-complete.png)

### Camera watchdog example

**The camera watchdog** only alerts, unless you enable `visual_watch.auto_pause_early`, which can pause the printer after two independent suspicious early-layer views (it never cancels; set it back to `false` to turn it off). Every other printer action is your tap. The in-print watch covers Moonraker (Klipper) and Bambu Lab printers only; `bot check` names each printer's coverage on its camera watch row.

The built-in [local failure detector](SETTINGS.md#local-failure-detector) uses [PrintGuard Standard](https://github.com/oliverbravery/PrintGuard) by Oliver Bravery. Scoring locally does not submit frames for training. To donate frames to PrintGuard, use [PrintGuard Hub’s review-and-send flow](https://github.com/oliverbravery/PrintGuard/blob/main/docs/feedback.md).

**Live alert from the Discord mirror.** The [Print Handy Discord](https://discord.gg/mT2Ht3nqZu) mirrors the maintainer’s personal Print Handy feed as a carbon copy, including starts, completions, failures, and camera watchdog alerts. This excerpt shows a real layer-one alert reporting possible spaghetti at 86% confidence. It does not identify the model version or confirm the print outcome. The screenshot was cropped to the alert text for privacy.

![Sanitized live Discord alert: possible spaghetti at layer one, 86 percent confidence](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-live-local-detector-redacted.png)

**Illustrated controls.** This separate example uses sample data to show the alert buttons:

![Illustrated Discord camera alert with Pause, It's fine and Stop asking for this print](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-05-camera-watchdog.png)

**Pause and filament runout.** The spool question always has a Cancel print button.

![Paused post and runout spool question](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-06-pause-and-runout.png)

**Emergency stop.** The stop post has one button, "Restart printer & end job". It runs the same firmware restart as `/print-reboot` (no motion or heat), then cancels the stopped job if it is still loaded, and posts a maintenance reminder that offers `/print-bed-down` (Prepare to clean: separate bed and nozzle) to free the part and clean the nozzle. That command asks first, never homes or heats, and moves only when Klipper reports Z homed; right after a firmware restart Z is not homed, so it posts manual instructions and sends nothing. An emergency stop cannot be resumed, and Cancel print is not offered because it cannot clear a controller shutdown.

**A spool added directly in Spoolman** gets a one-time prompt to load it.

![New spool prompt and load flow](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-07-new-spool.png)

**Firmware updates.** Typing "update helixscreen" asks whether you meant `/print-firmware update helixscreen` before anything runs. That command then names the one component and version change and asks again. After the update, Print Handy re-reads the printer's firmware state and reports what it found, not what it hoped. See [FIRMWARE-UPDATE.md](FIRMWARE-UPDATE.md).

![Firmware update: the suggestion, the confirmation and the verified result](https://raw.githubusercontent.com/catduckgnaf/print-handy/main/assets/screenshots/discord-10-firmware-update.png)

## Recovery

| Symptom | Safe next step |
|---|---|
| `check` reports mode, channel or allowed users FAIL | Correct the named YAML field or environment override; rerun `check`. IDs must be numeric, not names |
| Token missing or Discord refuses login | Check `token_env`, the data-directory `.env` and service environment; reset/re-enter a rejected token locally. Never include its value in logs or reports |
| Privileged intents error or typed messages ignored | Enable **Message Content Intent** on the Developer Portal's **Bot** page; restart the bot deliberately |
| Bot online but no replies / missing permissions | Confirm channel and user IDs, then check channel overrides for View Channel, Send Messages and Read Message History; check Attach Files/Embed Links for attachments |
| Slash commands absent | Confirm `applications.commands` invite scope and `bot.sync_commands: true`; inspect startup errors. Allow Discord time to propagate; typed `/print-help` can test routing meanwhile |
| Login/connectivity errors | The standalone Discord bot retries transient DNS/connection failures at startup up to 5 attempts over roughly 2–3 minutes (watch for `DISCORD_STARTUP_RETRY` lines). If it still exits, inspect those log lines for the DNS, TLS or Discord availability error and resolve the reported cause; do not disable TLS checks or expose a new port |
| Health fails | Start with its reason: no heartbeat, stale heartbeat, disconnected, or replaced process. Check that both terminals/services use the same config and data directory |
| Duplicate replies | Stop the extra bot process using that token. Keep exactly one owner |

Startup logs go to stderr by default; optional logging settings are in [standalone settings](STANDALONE.md#settings).
Review and redact logs locally before sharing: diagnostic output can contain paths, channel IDs and service URLs.
In Discord, `/print-handy setup` runs a guided, resumable setup checklist and `/print-handy debugging` runs read-only, redacted diagnostics; see [guided setup and debugging](GUIDED-SETUP-DEBUGGING.md). The CLI checks above remain the offline and machine-level routes.
After a restart, intake questions held in memory must be restarted by resending the model; do not treat old
buttons as authorization. Pressing a button on a question that is no longer open (restarted, expired or already
answered) changes nothing: no approval is recorded, nothing is uploaded and no print starts. When this install
posted that message, Print Handy removes the dead buttons and tells the presser to send the model link or file
again; a print approval is always asked again. A small identity note (`prompt-ledger.json` in the state folder:
message, channel, approval flag, asker, intake) is kept only to recognize those buttons; it never answers a question. Listener alerts have separate persistent-button support.
