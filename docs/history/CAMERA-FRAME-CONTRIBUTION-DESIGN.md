# Camera frame contribution design (#1966)

Developer record, written 2026-12-04. This is a research and design decision, not a feature. Nothing described here is built, and nothing in Print Handy sends camera frames anywhere.

## Question

Would a separate Print Handy inbox produce useful, permissioned training examples for PrintGuard without burdening PrintGuard, and can a genuinely opt-in flow work across Discord, Matrix, Telegram and the Web UI?

## Oliver's feedback

From [PrintGuard #217](https://github.com/oliverbravery/PrintGuard/issues/217):

- 2026-11-30: PrintGuard's feedback endpoint stays PrintGuard-only. It runs on Cloudflare's free tier with a shared 1,000-frame/day cap and depends on PrintGuard Hub's review flow and per-frame metadata. Interested users should contribute through PrintGuard Hub directly. He would like reproducible edge-case and false-positive sequences, and needs two things alongside any evaluation or training set: a clear licence to evaluate and train both the `AGPL-3.0-only` and commercially licensed models, and confirmation that whoever captured the frames consented.
- 2026-12-04: he is still deciding how best to take example frames, including whether a separate inbox is worth it. For now, small sets can go to him by email, starting with the AD5X replay.

So the handoff route, the format and the consent requirements are answered for small curated sets. Whether a larger inbox is wanted is Oliver's open question, and Print Handy should not build one ahead of his answer.

## Options compared

| | A. Manual curated handoff | B. Private pilot inbox | C. Community inbox |
| --- | --- | --- | --- |
| What it is | catduck selects, reviews and packages his own frames; one email per set | A Print Handy hosted endpoint that only maintainers can write to | Any Print Handy user can send reviewed frames to a Print Handy hosted endpoint |
| Volume | Tens of frames per set | Hundreds per week at most | Unbounded without caps |
| Cost | None | Small object storage bill | Storage, egress, abuse handling, moderation time |
| Oliver's time | Reads a manifest and a zip when it arrives | Pulls from a second bucket | Pulls and triages a second public stream |
| Consent | One rights holder, one written grant | One rights holder per uploader | Per user recorded consent, revocation and deletion |
| Risk | Low | Low | Privacy (people, homes, screens in frame), unlicensed frames, abuse |
| Overlap with Hub | None | None | Competes with Hub's review-and-send flow, which already exists and which Oliver asked users to use |

PrintGuard Hub's flow already covers what a community inbox would do: per-print review, labeling, a preview of exactly what is sent, minimal metadata, per-hub, per-network and global caps, 30-day inbox retention, re-encoding to strip everything but pixels, and deletion by hub ID ([feedback.md](https://github.com/oliverbravery/PrintGuard/blob/v3.1.0/docs/feedback.md)). Rebuilding that in Print Handy would duplicate his work for a smaller audience. The 1,000-frame/day figure is PrintGuard's shared global cap, not a target for Print Handy; option C would have to be sized from scratch if it were ever wanted.

## Recommendation and decision

**Go** for option A, the manual curated handoff, now. It has no cost, no new code and no new data path, and it is what Oliver asked for. The first set (the AD5X purge-strand replay, #1967) was sent on 2026-12-04 by email.

**No-go** for options B and C for now. Revisit only if Oliver says a separate inbox would help him. Until then, Print Handy users who want to contribute frames are pointed to PrintGuard Hub's own review-and-send flow, as `docs/DISCORD-BOT-SETUP.md` already does.

Any future implementation goes in its own issue, with the offline consent and privacy acceptance tests listed below.

## First handoff: the AD5X purge-strand replay (#1967)

- **Set:** the 12 healthy 1280x720 frames in `tests/runtime/fixtures/timelapse_real`, from one print on catduck's FlashForge AD5X built-in chamber camera. Frame 9 shows a thin stray purge strand on the bed.
- **Scores (PrintGuard Standard v3.1.0, byte-identical to v3.0.1):** frame 9 left tile 0.6464, frame 10 0.0722. All 12 frames have per-tile scores in the package. The watchdog replay reports 11 scheduled checks: 10 ok, 1 uncertain, and no posted alert. Frame 1 is at simulated time zero, when the watchdog is not yet due, so it has a score but no replay check verdict. PrintGuard Hub 3.1.0's own tiling and preprocessing code gives identical per-tile scores on Pillow-decoded pixels; Hub's `POST /api/v1/classify` path, which decodes with PyAV, scores frame 9 at 0.5868. Light v3.1.0 peaks at 0.4618 (frame 1) and 0.3572 (frame 9).
- **Package:** the frames, `manifest.json` (SHA-256 per frame, tile boxes, per-tile scores from Print Handy and from Hub's code with both decoders), `README.md`, `REPRODUCE.md` with the replay command (`python -m tests.runtime.vision_eval --model printguard-standard.onnx --frames frames`) and the two scoring scripts, and `PERMISSION.txt`.
- **Privacy review:** all 12 frames reviewed; they show only the printer interior, plate, print head and part. None carries EXIF or XMP metadata. No redaction or re-encoding was needed, so the scores are for the exact files sent.
- **Permission:** catduck, who captured the frames on his own printer, confirmed on 2026-12-04 that Oliver Bravery may evaluate and train PrintGuard models on them for both `AGPL-3.0-only` and commercially licensed releases. Their presence in this public repository as a test fixture is not what grants that; `PERMISSION.txt` is.
- **Transfer:** emailed to the address Oliver gave in PrintGuard #217 on 2026-12-04, separate from PrintGuard's training inbox.
- **Limits:** one session, one printer, one camera; a healthy-only case, not an accuracy benchmark. The original capture interval was not recorded with the frames; the replay treats them as 600 s apart.

## Data and consent policy (draft, for any future set)

These rules apply to manual handoffs now, and are the minimum for any future inbox.

1. **Who may contribute.** Only the person who owns the printer and camera, or someone with their written permission. For option A that is catduck.
2. **What may be sent.** Only frames a person picked and previewed, at the resolution they saw. No faces or people, no screens or documents, no windows showing outdoors, no addresses, labels or serial numbers that identify a person. Every pixel is reviewed before sending. EXIF, XMP and any other embedded metadata are stripped; the manifest carries only printer model, camera placement, frame size, relative timing, label and model scores.
3. **Two separate grants.** Consent for Print Handy to keep frames locally for review is separate from permission to share them with Oliver. The sharing grant names the recipient (Oliver Bravery), the purpose (evaluating and training PrintGuard detection models) and covers both `AGPL-3.0-only` and commercially licensed releases, as Oliver requires. It travels with the set as `PERMISSION.txt`.
4. **Labels.** Every frame carries an honest label: healthy, or the failure seen. A healthy print with a high score is labeled healthy.
5. **Retention and deletion.** Print Handy keeps no copy of a sent set beyond what is already in the repo or the sender's own records. A request to delete frames before handoff is honored at once. After handoff, a deletion request goes to Oliver; frames already used in a training run cannot be removed from the trained weights, and the grant says so plainly before anyone agrees.
6. **Telemetry stays separate.** Print Handy diagnostics, if any are ever added, never include camera frames and never share an opt-in with frame contribution. Nothing is offered, collected or sent on a default path.

## Per-surface user flow (design for a future option B or C, not built)

The flow starts only when a user deliberately asks for it. No onboarding offer, banner, unsolicited prompt or background collection.

- **Web UI (the only place frames are reviewed).** A user opens the print's archive page and chooses "Contribute frames". A protected page, behind the existing Web UI login, shows the print's frames. The user selects frames, sees each at full size with its score and label, can relabel or remove any, reads the recipient, purpose, retention and deletion terms, and then chooses Send or Cancel. Cancel and an expired review (24 hours) delete the selection. Send needs the owner role.
- **Discord, Matrix and Telegram.** A command such as `/contribute` (or the equivalent button on a completed or failed print card) replies privately with a link to that Web UI review page. Chat surfaces never show or upload camera frames for preview, and a frame never passes through a chat provider.
- **Revocation.** One control on the same page withdraws consent: queued frames are deleted, nothing retries silently, and the page explains what has already been sent and how to ask for its deletion.

Acceptance tests any implementation must have before rollout, all offline: no network activity on any default path; denied roles cannot open the review page or send; cancel, expiry and revocation each leave nothing queued and send nothing; an unauthorized recipient is refused; and the manifest contains only the allowed fields.
