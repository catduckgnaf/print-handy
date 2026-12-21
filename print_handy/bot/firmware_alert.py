"""Deliver firmware update alerts on the platform the bot runs on ([firmware] update_alerts).

The bot heartbeat (Discord, Telegram and Matrix clients alike) calls
:meth:`FirmwareAlerter.tick`. A due printer is checked in a background
task, so the heartbeat never waits on a printer or on GitHub:

- only printers Print Handy may apply updates on
  (firmware_update.is_apply_eligible: the ZMod family and vanilla
  Klipper — generic Klipper and the Sovol Klipper family — plus
  Forge-X when ``[firmware] forgex_apply`` is on); every other family
  gets no alert (see docs/FIRMWARE-UPDATE.md);
- each printer once per ``update_check_hours`` (default 24), jittered
  so a restart or a roster of printers does not check in lockstep, and
  never while it prints: a printing, paused or unreadable printer is
  checked again later;
- a failed check is logged once (until a check succeeds again) and
  never alerts;
- one alert per release, remembered in the printer's state folder, so
  a restart does not repeat it (print_handy.firmware_alerts).

An applicable alert carries **Update** and **Skip this version**
buttons where the platform has buttons (Discord, Telegram); on Matrix
it names the typed command instead. Update runs
firmware_update.confirmed_update, the same flow as ``/print-firmware
update zmod``: prepare (eligibility, the live component, idle), the same
confirmation prompt, then send (idle again, one upgrade POST, verified
re-read). Nothing is applied without both presses.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid

from .. import firmware_alerts as fa
from .. import firmware_feed
from .. import firmware_update as fw
from .. import settings
from ..core import prompts
from . import routing

logger = logging.getLogger(__name__)

UPDATE_LABEL = "Update"
DEFER_LABEL = "Defer updates"
DEFER_DAYS = 7

# The first check after a start waits a little (the bot is still settling,
# and a crash-looping bot must not hit printers and GitHub on every start).
FIRST_CHECK_S = 120.0
FIRST_JITTER_S = 480.0
# A printer that is printing, paused or unreadable is asked again later.
BUSY_RETRY_S = 1800.0
JITTER_FRACTION = 0.1


def enabled(cfg) -> bool:
    return bool((cfg.get("firmware") or {}).get("update_alerts", True))


def notice_firmwares(cfg) -> frozenset:
    """Feed lines announced in chat ([firmware] notice_firmwares)."""
    names = (cfg.get("firmware") or {}).get("notice_firmwares")
    if names is None:
        names = settings.FIRMWARE_NOTICE_DEFAULT
    return frozenset(str(n).lower() for n in names)


def update_channel(cfg) -> str:
    """The prerelease track the owner subscribes to ([firmware] update_channel).

    Settings validation guarantees one of settings.FIRMWARE_UPDATE_CHANNELS;
    anything else read here (a configuration built by hand in a test, say)
    falls back to "stable", the default that hears about finals only.
    """
    value = str((cfg.get("firmware") or {}).get("update_channel") or "stable")
    value = value.strip().lower()
    return value if value in settings.FIRMWARE_UPDATE_CHANNELS else "stable"


def interval_s(cfg) -> float:
    hours = (cfg.get("firmware") or {}).get("update_check_hours", 24)
    try:
        return max(1.0, float(hours)) * 3600.0
    except (TypeError, ValueError):
        return 24 * 3600.0


def alert_printers(cfg):
    """(printer_id, registry entry) for every roster printer that gets alerts.

    Every apply-eligible printer (firmware_update.is_apply_eligible):
    the ZMod family (AD5X, AD5M, AD5M Pro, Creator 5 and Creator 5 Pro
    under ZMod), vanilla Klipper (generic Klipper and the Sovol Klipper
    family), and Forge-X only when ``[firmware] forgex_apply`` is on.
    Vendor forks, OpenCreator and every non-Moonraker family are left
    out by the eligibility rule itself. A roster entry whose model is
    not registered is left out.
    """
    out = []
    for row in settings.printers(cfg):
        entry = fw.printer_entry(row.get("model"))
        if entry is not None and fw.is_apply_eligible(entry, cfg):
            out.append((str(row["id"]), entry))
    return out


def feed_printers(cfg):
    """(printer_id, model key, registry entry or None) for every roster printer.

    Release notices from the firmware feed go to any printer whose model
    a feed entry covers, whatever its connection: a notice reads nothing
    from the printer.
    """
    out = []
    for row in settings.printers(cfg):
        model = row.get("model")
        if row.get("id") is not None and model:
            out.append((str(row["id"]), str(model), fw.printer_entry(model)))
    return out


def _moonraker_for(cfg, printer_id):
    from ..runtime import spool_sync
    default = settings.default_printer_id(cfg)
    return spool_sync.moonraker_for(None if printer_id == default else printer_id)


class FirmwareAlerter:
    """The bot's update-alert scheduler and delivery for one BotCore."""

    def __init__(self, core, *, transport_for=None, releases=None, clock=time.time,
                 rng=None, confirm_timeout_s=None, feed=None):
        self.core = core
        self.transport_for = transport_for or (lambda pid: _moonraker_for(core.cfg, pid))
        self.releases = releases or fa.ReleaseCache()
        self.feed = feed or firmware_feed.current
        self.clock = clock
        self.rng = rng or random.Random()
        self.confirm_timeout_s = confirm_timeout_s
        # The Web UI keeps its own alert state (firmware_alerts.surface_for).
        self.surface = fa.surface_for(getattr(core, "platform_name", ""))
        self._first_due: dict[str, float] = {}
        self._checking: set[str] = set()
        self._applying: set[str] = set()
        self._failing: set[str] = set()
        # In memory as well as on disk: a state write that fails must not make
        # the next heartbeat re-check (and re-announce) every 15 seconds.
        self._hold: dict[str, float] = {}
        self._announced_mem: dict[str, set] = {}
        self._feed_checking: set[str] = set()
        self._feed_hold: dict[str, float] = {}
        self._feed_first_due: dict[str, float] = {}
        self.tasks: set[asyncio.Task] = set()

    # -------------------------------------------------------------- scheduling

    def _state_dir(self, printer_id):
        return settings.printer_state_dir(printer_id, self.core.cfg)

    def _due(self, printer_id, state, now):
        hold = self._hold.get(printer_id, 0.0)
        stored = state.get("next_check_at")
        if isinstance(stored, (int, float)) and not isinstance(stored, bool):
            return max(float(stored), hold)
        if hold:
            return hold
        if printer_id not in self._first_due:
            self._first_due[printer_id] = now + FIRST_CHECK_S + self.rng.uniform(0, FIRST_JITTER_S)
        return self._first_due[printer_id]

    def _next(self, now):
        base = interval_s(self.core.cfg)
        return now + base * (1 + self.rng.uniform(-JITTER_FRACTION, JITTER_FRACTION))

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("firmware update alert task failed: %r", task.exception())

    def tick(self):
        """Start a background check for each due printer. Never raises, never waits."""
        try:
            cfg = self.core.cfg
            if not enabled(cfg) or getattr(getattr(self.core, "gateway", None), "setup_only", False):
                return []
            now = self.clock()
            started = []
            for printer_id, entry in alert_printers(cfg):
                if printer_id in self._checking:
                    continue
                state = fa.load(self._state_dir(printer_id), self.surface)
                if now < self._due(printer_id, state, now):
                    continue
                self._checking.add(printer_id)
                started.append(self._spawn(self.check(printer_id, entry)))
            return started
        except Exception:
            logger.exception("firmware update alert scheduling failed")
            return []

    def tick_feed(self):
        """Start a release-notice check for each due printer. Never raises, never waits.

        The feed half of the heartbeat: every roster printer whose model
        the firmware feed covers, whatever its connection. Same opt-out
        and the same interval as the ZMod alerts.
        """
        try:
            cfg = self.core.cfg
            if not enabled(cfg) or getattr(getattr(self.core, "gateway", None), "setup_only", False):
                return []
            now = self.clock()
            zmod_ids = {printer_id for printer_id, entry in alert_printers(cfg)
                        if entry.firmware_family == "zmod"}
            started = []
            for printer_id, model, entry in feed_printers(cfg):
                if printer_id in self._feed_checking:
                    continue
                state = fa.load(self._state_dir(printer_id), self.surface)
                if now < self._feed_due(printer_id, state, now):
                    continue
                self._feed_checking.add(printer_id)
                started.append(self._spawn(self.check_feed(
                    printer_id, model, entry, owns_zmod=printer_id in zmod_ids)))
            return started
        except Exception:
            logger.exception("firmware release notice scheduling failed")
            return []

    # -------------------------------------------------------------- one check

    def _fail(self, printer_id, detail):
        if printer_id not in self._failing:
            self._failing.add(printer_id)
            logger.warning("firmware update check for %s failed (no alert sent; "
                           "retrying at the next check): %s", printer_id, detail)
        else:
            logger.debug("firmware update check for %s still failing: %s", printer_id, detail)

    def _store(self, printer_id, state_dir, next_at, announced=None):
        """Write next_check_at (and new announcements) over the state as it is
        on disk now, so a Skip pressed while this check ran is kept. The hold
        is set first, in memory, so a failing write cannot cause a re-check
        storm."""
        self._hold[printer_id] = next_at
        latest = fa.load(state_dir, self.surface)
        if announced:
            latest = {**latest, "announced": {**(latest.get("announced") or {}),
                                              **announced}}
        fa.save(state_dir, {**latest, "next_check_at": next_at}, self.surface)

    async def check(self, printer_id, entry):
        """One check of one printer: read, decide, announce what is new."""
        state_dir = self._state_dir(printer_id)
        now = self.clock()
        state = fa.load(state_dir, self.surface)
        try:
            transport = self.transport_for(printer_id)
            try:
                printer_state = await asyncio.to_thread(fw.print_state, transport)
            except fw.FirmwareError as exc:
                self._fail(printer_id, exc)
                self._store(printer_id, state_dir, now + BUSY_RETRY_S)
                return []
            if printer_state not in fw.IDLE_STATES:
                # Never during a print: ask again later, alert nothing now.
                self._store(printer_id, state_dir, now + BUSY_RETRY_S)
                return []
            release = await asyncio.to_thread(self.releases.get)
            try:
                observation = await asyncio.to_thread(
                    fa.observe, transport, release,
                    vendor=entry.vendor if entry is not None else "", entry=entry)
            except fw.FirmwareError as exc:
                self._fail(printer_id, exc)
                self._store(printer_id, state_dir, self._next(now))
                return []
            self._failing.discard(printer_id)
            mem = self._announced_mem.setdefault(printer_id, set())
            # Defer is a printer-level, persisted snooze. It suppresses every
            # update notice until its deadline, then the regular check resurfaces it.
            deferred_until = state.get("defer_updates_until")
            offers = fa.offers(observation, channel=update_channel(self.core.cfg))
            fresh = [] if isinstance(deferred_until, (int, float)) and now < deferred_until else [
                offer for offer in fa.to_announce(
                    offers, state, skipped=fa.skipped_everywhere(state_dir))
                if (offer.key, offer.applicable) not in mem]
            announced = {}
            zmod = getattr(entry, "firmware_family", None) == "zmod"
            if fresh and await self.announce_digest(printer_id, entry, fresh, zmod=zmod):
                for offer in fresh:
                    mem.add((offer.key, offer.applicable))
                    announced.update(fa.record_announced({}, offer, self.clock())["announced"])
            self._store(printer_id, state_dir, self._next(now), announced)
            return fresh
        except Exception as exc:
            self._hold[printer_id] = max(self._hold.get(printer_id, 0.0), now + BUSY_RETRY_S)
            self._fail(printer_id, repr(exc))
            return []
        finally:
            self._checking.discard(printer_id)

    # -------------------------------------------------------------- feed notices

    def _feed_due(self, printer_id, state, now):
        hold = self._feed_hold.get(printer_id, 0.0)
        stored = state.get("feed_next_check_at")
        if isinstance(stored, (int, float)) and not isinstance(stored, bool):
            return max(float(stored), hold)
        if hold:
            return hold
        if printer_id not in self._feed_first_due:
            self._feed_first_due[printer_id] = (
                now + FIRST_CHECK_S + self.rng.uniform(0, FIRST_JITTER_S))
        return self._feed_first_due[printer_id]

    async def check_feed(self, printer_id, model, entry, *, owns_zmod=False):
        """One feed check for one printer: a notice per new upstream release.

        Reads the published firmware feed. It reads the printer only for
        a line whose installed version decides the notice
        (firmware_alerts.INSTALLED_LINES: the Snapmaker U1's paxx12
        firmware), with one GET of Moonraker's /printer/info; every other
        line reads nothing from the printer. A release is recorded as
        seen only once its notice was delivered, so a chat that is down
        gets the notice at the next check.
        """
        state_dir = self._state_dir(printer_id)
        now = self.clock()
        try:
            feed = await asyncio.to_thread(self.feed)
            if feed is None:
                # Unreachable feed: say nothing, look again sooner.
                self._feed_store(printer_id, state_dir, now + BUSY_RETRY_S)
                return []
            state = fa.load(state_dir, self.surface)
            wanted = notice_firmwares(self.core.cfg)
            rows = [row for row in feed.for_model(model) if row.id.lower() in wanted]
            installed = await self._installed_versions(printer_id, entry, rows)
            notices, seen = fa.feed_notices(
                rows, state,
                skip_ids=(fa.COMPONENT,) if owns_zmod else (),
                channel=update_channel(self.core.cfg), installed=installed)
            label = self._feed_label(printer_id, entry)
            delivered = []
            for notice in notices:
                if await self.announce_release(printer_id, label, notice):
                    delivered.append(notice)
                else:
                    # Not delivered: keep the previous record so the next
                    # check announces it again.
                    before = (state.get(fa.FEED_SEEN) or {}).get(notice.seen_key)
                    if before is None:
                        seen.pop(notice.seen_key, None)
                    else:
                        seen[notice.seen_key] = before
            self._feed_store(printer_id, state_dir, self._next(now), seen)
            return delivered
        except Exception as exc:
            self._feed_hold[printer_id] = max(self._feed_hold.get(printer_id, 0.0),
                                              now + BUSY_RETRY_S)
            logger.warning("firmware feed check for %s failed (no notice sent; "
                           "retrying later): %r", printer_id, exc)
            return []
        finally:
            self._feed_checking.discard(printer_id)

    async def _installed_versions(self, printer_id, entry, rows):
        """The installed versions an installed-aware feed line needs, or {}.

        Only when one of ``rows`` is such a line and the printer is on
        Moonraker. A printer that cannot be read is no notice for that
        line this time (feed_notices skips it), never a guess.
        """
        if not any(row.id in fa.INSTALLED_LINES for row in rows):
            return {}
        if getattr(entry, "connection", None) != "moonraker":
            return {}
        try:
            return await asyncio.to_thread(fa.installed_versions,
                                           self.transport_for(printer_id))
        except Exception as exc:
            logger.info("firmware release notice for %s: installed version not read "
                        "(no notice for that firmware this time): %r", printer_id, exc)
            return {}

    def _feed_store(self, printer_id, state_dir, next_at, seen=None):
        """Write the feed check time (and what was seen) over the state on disk now."""
        self._feed_hold[printer_id] = next_at
        latest = fa.load(state_dir, self.surface)
        if seen is not None:
            latest = {**latest, fa.FEED_SEEN: seen}
        fa.save(state_dir, {**latest, "feed_next_check_at": next_at}, self.surface)

    def _feed_label(self, printer_id, entry):
        name = routing.printer_name(self.core.cfg, printer_id)
        if name and name != printer_id:
            return name
        return getattr(entry, "label", None) or printer_id

    async def announce_release(self, printer_id, label, notice) -> bool:
        """Post one release notice; True only when the platform delivered it."""
        chat = self._chat(printer_id)
        if not chat:
            logger.info("firmware release notice for %s not posted: no chat configured",
                        printer_id)
            return False
        return _delivered(await self.core.adapter.send(chat_id=chat, content=notice.text(label)))

    # -------------------------------------------------------------- delivery

    def _chat(self, printer_id):
        core = self.core
        return routing.chat_for_printer(core.cfg, core.platform_name, printer_id) or core.chat_id

    def _label(self, printer_id, entry):
        name = routing.printer_name(self.core.cfg, printer_id)
        return name if name and name != printer_id else entry.label

    async def announce_digest(self, printer_id, entry, offers, *, zmod=False) -> bool:
        """Deliver one per-printer digest, retaining a distinct update choice."""
        adapter = self.core.adapter
        chat = self._chat(printer_id)
        if not chat:
            logger.info("firmware update alert for %s not posted: no chat configured", printer_id)
            return False
        label = self._label(printer_id, entry)
        grouped = {"plugin": [], "firmware": [], "software": []}
        for offer in offers:
            component = offer.component.casefold()
            if component in {"zmod", "forgex"}:
                group = "firmware"
            elif component in {"recommend", "quickswap", "timelapse", "notify"}:
                group = "plugin"
            else:
                group = "software"
            grouped[group].append(offer)
        stack = " (ZMod)" if zmod else ""
        counts = [f"{len(members)} {group} update{'s' if len(members) != 1 else ''}"
                  for group, members in grouped.items() if members]
        lines = [f"**Updates for {label}{stack}:** {', '.join(counts)}"]
        for members in grouped.values():
            for offer in members:
                track = f" ({offer.track} prerelease)" if offer.track else ""
                reason = f" — {offer.block_reason}" if offer.block else ""
                lines.append(f"• {offer.display_name}: {offer.current} → {offer.available}{track}{reason}")
        applicable = [offer for offer in offers if offer.applicable]
        if not getattr(adapter, "supports_buttons", False):
            if applicable:
                token = applicable[0].component if len(applicable) == 1 else "<component>"
                lines.append(f"Use `/print-firmware update {token}` to review and confirm one update.")
            return _delivered(await adapter.send(chat_id=chat, content="\n".join(lines)))
        # Offer each applicable component its own route through the existing
        # confirmed-update flow. Leave one platform button for deferral; if an
        # unusually large digest exceeds that surface's limit, the typed
        # command remains the fallback for components that do not fit.
        max_buttons = max(1, int(getattr(adapter, "max_buttons", 25)))
        visible = applicable[:max_buttons - 1]
        choices = [f"Update {offer.component}" for offer in visible]
        choices.append(DEFER_LABEL)
        if len(visible) < len(applicable):
            lines.append("Use `/print-firmware update <component>` to review any other update.")
        lines.append("Defer updates to get another reminder in 7 days.")
        registry = prompts.gateway()
        clarify_id = f"fwalert-{uuid.uuid4().hex[:12]}"
        session = f"firmware-alert:{chat}:{printer_id}"
        registry.register(clarify_id, session, "\n".join(lines), choices)
        try:
            sent = await adapter.send_clarify(chat_id=chat, question="\n".join(lines),
                                              choices=choices, clarify_id=clarify_id,
                                              session_key=session)
        except Exception:
            sent = None
        if not _delivered(sent):
            _close(registry, clarify_id)
            return False
        waiter = self._spawn(self._answer_digest(printer_id, entry, offers, chat, clarify_id))
        waiter.add_done_callback(lambda _task: _close(registry, clarify_id))
        return True

    async def _answer_digest(self, printer_id, entry, offers, chat, clarify_id):
        from .runtime import await_prompt
        registry = prompts.gateway()
        try:
            answer = await await_prompt(registry, clarify_id, interval_s(self.core.cfg))
        finally:
            _close(registry, clarify_id)
        if answer == DEFER_LABEL:
            state_dir = self._state_dir(printer_id)
            until = self.clock() + DEFER_DAYS * 86400
            state = fa.load(state_dir, self.surface)
            announced = dict(state.get("announced") or {})
            mem = self._announced_mem.get(printer_id, set())
            for offer in offers:
                announced.pop(offer.key, None)
                mem.discard((offer.key, offer.applicable))
            fa.save(state_dir, {**state, "announced": announced,
                                "defer_updates_until": until}, self.surface)
            await self.core.adapter.close_prompt(clarify_id, "Updates deferred for 7 days; they will resurface then.")
            return "deferred"
        if not isinstance(answer, str) or not answer.startswith("Update "):
            await self.core.adapter.close_prompt(clarify_id, "This update digest expired.")
            return "expired"
        selected = next((o for o in offers if answer == f"Update {o.component}" and o.applicable), None)
        if selected is None:
            await self.core.adapter.close_prompt(clarify_id, "That update cannot be installed from chat. Nothing was sent.")
            return "not-applicable"
        await self.core.adapter.close_prompt(clarify_id, "Checking the printer first.")
        message = await self.apply(printer_id, entry, selected.component, chat)
        await self.core.adapter.send(chat_id=chat, content=message)
        return message

    async def apply(self, printer_id, entry, component, chat) -> str:
        """The confirmed apply for one printer: firmware_update.confirmed_update."""
        if printer_id in self._applying:
            return "An update for this printer is already waiting for its answer. Nothing sent."
        self._applying.add(printer_id)
        adapter = self.core.adapter
        registry = prompts.gateway()
        timeout = self.confirm_timeout_s or _safety_timeout(self.core.cfg)

        async def ask(question, choices):
            clarify_id = f"fwapply-{uuid.uuid4().hex[:12]}"
            session = f"firmware-apply:{chat}:{printer_id}"
            registry.register(clarify_id, session, question, choices)
            try:
                sent = await adapter.send_clarify(chat_id=chat, question=question,
                                                  choices=choices, clarify_id=clarify_id,
                                                  session_key=session)
                if not _delivered(sent):
                    return None
                from .runtime import await_prompt
                return await await_prompt(registry, clarify_id, timeout)
            finally:
                _close(registry, clarify_id)

        try:
            transport = self.transport_for(printer_id)
            return await fw.confirmed_update(transport, entry, component, ask,
                                             self.core.cfg)
        except Exception:
            logger.exception("firmware update from an alert failed")
            return ("The firmware update stopped on an error. No confirmation was completed, "
                    "so nothing was sent.")
        finally:
            self._applying.discard(printer_id)


def _delivered(result):
    return result is not None and bool(getattr(result, "success", False))


def _close(registry, clarify_id):
    registry.resolve_gateway_clarify(clarify_id, registry.CANCELLED)
    registry.wait_for_response(clarify_id, 0.001)


def _safety_timeout(cfg):
    try:
        return int((cfg.get("discord") or {}).get("safety_confirm_timeout_s") or 600)
    except (TypeError, ValueError):
        return 600
