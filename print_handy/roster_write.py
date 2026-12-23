"""Append a printer to the [[printers]] roster in the settings file (#537).

``settings.py`` loads and validates but has no writer, and the writers that
exist cannot do this job: the setup wizard's merge is existing-keys-win (it
can create a fresh roster but never append to one, and guided setup refuses
outright when the file already describes a printer), while the Web UI write
path covers only its global catalog fields — the roster is deliberately not
one of them.

``add_printer`` follows the Web UI's write pattern, which is the strongest
in the codebase:

1. The target is the file ``settings.load()`` would read
   (``webui.config.settings_file_path``: ``$PRINT_HANDY_CONFIG``, else
   ``config/local.yaml``). TOML targets are refused because settings are YAML-only.
2. The existing file must round-trip through the setup wizard's strict
   parse (``_load_for_rewrite``); a file that cannot be re-emitted
   faithfully is left byte-for-byte unchanged. Like the wizard merge, a
   rewrite does not preserve comments; a timestamped backup of the previous
   file is always kept next to it.
3. The new entry is appended to the declared roster. When the file has no
   roster yet — the common case, an existing single-printer install — the
   legacy per-printer settings in **this file** are first converted: the
   printer exactly as it resolves today becomes entry 1 (its connection
   values carried over, derived URLs and schema defaults left
   derived/defaulted), the legacy keys are removed from this file, and the
   new printer becomes entry 2. Without that conversion the result would be
   the mixed shape ``settings._check_mixed_shape`` refuses at startup.
   Legacy keys in a writable, safely rewritable user settings file are moved
   in the same apply, with a backup. Environment keys and user files that
   cannot be safely rewritten are refused and the locations are named.
4. The whole candidate is validated by writing it to a temp file and
   running the real ``settings.load()`` over it (with the caller's home
   layer and environment, so environment offenders surface with the
   loader's own message). Only then is the previous file backed up and the
   candidate written atomically.

Nothing here restarts anything: a written roster goes live at the next
service/container start, which the caller must say plainly.
"""
from __future__ import annotations

import copy
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import printers as printer_registry
from . import settings, setup_wizard
from .webui.config import settings_file_path

_HEADER = "# Written by Print Handy guided printer onboarding (#537). Edit freely.\n"

# Roster entry keys in the order a hand-written entry would use.
_ENTRY_ORDER = ("id", "model", "name", "chat_id", "moonraker_url", "moonraker_ws_url",
                "octoprint_url", "octoprint_api_key_env", "camera_snapshot_url", "lan_host",
                "lan_serial", "lan_access_code_env", "start_confirm_s", "link_host", "api_key_env",
                "host", "serial_env", "check_code_env", "nozzle_type", "tool_count", "bed_mm", "max_print_height_mm",
                "accessories")

# The legacy per-printer keys a conversion removes from the file, per section —
# exactly the file-side list settings._check_mixed_shape refuses alongside a
# declared roster. Everything else in those sections (Spoolman, the slicer
# command, …) is global and stays.
_LEGACY_KEYS = {
    "printer": ("model", "name", "vendor", "nozzle_type", "tool_count", "build_plate"),
    "services": ("moonraker_url", "moonraker_ws_url", "octoprint_url", "octoprint_api_key_env",
                 "camera_snapshot_url"),
    "bambu": ("lan_host", "lan_serial", "lan_access_code_env", "start_confirm_s"),
    "prusa": ("link_host", "api_key_env"),
    "elegoo_sdcp": ("host",),
    "flashforge_stock": ("host", "serial_env", "check_code_env"),
}


class RosterWriteError(RuntimeError):
    """Adding the printer was refused; nothing was written.

    ``outcome`` tells the setup surfaces these apart: ``read_only`` (a layer
    Print Handy cannot rewrite), ``environment`` (a variable managed outside
    the app), ``duplicate_id``, ``duplicate_name``, ``duplicate_address``
    (another printer already uses the address), ``leftover_state`` (a removed
    printer's saved state is still kept under the id), ``unpreserved`` (the
    candidate would drop a printer that already exists). Other refusals use
    ``refused``.
    """

    def __init__(self, message, outcome="refused"):
        super().__init__(message)
        self.outcome = outcome


def _file_entry(entry):
    """An entry as written to the file: schema keys only, canonical order,
    empty values omitted (an absent key and an empty one resolve the same,
    and the file stays readable)."""
    out = {}
    for key in _ENTRY_ORDER:
        if key not in entry:
            continue
        value = entry[key]
        if value is None or value == "" or value == []:
            continue
        out[key] = value
    return out


def _converted_entry(resolved):
    """The file form of the printer an install already runs, from its
    *resolved* roster entry: connection values carried over verbatim;
    derived values (moonraker_ws_url, camera_snapshot_url) and schema
    defaults (the shared secret env names, start_confirm_s) left out so
    they keep deriving/defaulting exactly as they do today. The per-printer
    overrides (nozzle_type, tool_count, build volume) are carried only when
    they differ from the model's own defaults: a resolved entry always holds
    a value, and pinning the default would freeze it against later model
    updates (2.2.5 review)."""
    entry = {"id": resolved["id"], "model": resolved["model"], "name": resolved["name"]}
    if resolved.get("chat_id"):
        entry["chat_id"] = resolved["chat_id"]
    for key in ("moonraker_url", "octoprint_url", "lan_host", "lan_serial", "link_host", "host"):
        if resolved.get(key):
            entry[key] = resolved[key]
    base = str(resolved.get("moonraker_url") or "").rstrip("/")
    if base:
        derived_ws = base.replace("http", "ws", 1) + "/websocket"
        if resolved.get("moonraker_ws_url") and resolved["moonraker_ws_url"] != derived_ws:
            entry["moonraker_ws_url"] = resolved["moonraker_ws_url"]
        host = base.split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[0] if "://" in base else ""
        derived_cam = f"http://{host}/webcam/?action=snapshot" if host else ""
        if resolved.get("camera_snapshot_url") and resolved["camera_snapshot_url"] != derived_cam:
            entry["camera_snapshot_url"] = resolved["camera_snapshot_url"]
    elif resolved.get("camera_snapshot_url"):
        # No Moonraker URL means no camera URL was derived from one, so a
        # resolved camera URL can only be an explicit one; keep it, or the
        # legacy strip below removes the only copy.
        entry["camera_snapshot_url"] = resolved["camera_snapshot_url"]
    if resolved.get("lan_access_code_env") not in (None, "", "BAMBU_LAN_PASSWORD"):
        entry["lan_access_code_env"] = resolved["lan_access_code_env"]
    if resolved.get("start_confirm_s") not in (None, 90):
        entry["start_confirm_s"] = resolved["start_confirm_s"]
    if resolved.get("api_key_env") not in (None, "", "PRUSA_LINK_API_KEY"):
        entry["api_key_env"] = resolved["api_key_env"]
    for key, default in (("octoprint_api_key_env", "OCTOPRINT_API_KEY"),
                         ("serial_env", "AD5X_SERIAL"), ("check_code_env", "AD5X_CHECK_CODE")):
        if resolved.get(key) not in (None, "", default):
            entry[key] = resolved[key]
    model_printer = printer_registry.MODELS[entry["model"]].defaults().get("printer") or {}
    for key in ("nozzle_type", "tool_count", "build_plate", *settings.PRINTER_ENTRY_GEOMETRY_KEYS):
        if key not in resolved:
            continue
        default = model_printer.get(key)
        if isinstance(default, tuple):
            default = list(default)
        if resolved[key] != default:
            entry[key] = resolved[key]
    if resolved.get("accessories"):
        # The printer's fitted accessories (#1198) stay on it: a single-printer
        # config's top-level list moves onto this entry (_strip_legacy drops
        # the top-level copy, which a roster refuses).
        entry["accessories"] = copy.deepcopy(resolved["accessories"])
    return entry


def _strip_legacy(candidate):
    candidate.pop("accessories", None)  # carried onto the converted entry (#1198)
    for section, keys in _LEGACY_KEYS.items():
        values = candidate.get(section)
        if not isinstance(values, dict):
            continue
        for key in keys:
            values.pop(key, None)
        if not values:
            candidate.pop(section, None)


def _backup(target, stamp):
    """A timestamped copy of the current file next to it (the Web UI pattern)."""
    backup = target.with_name(f"{target.name}.bak-{stamp}")
    counter = 1
    while backup.exists():
        backup = target.with_name(f"{target.name}.bak-{stamp}-{counter}")
        counter += 1
    shutil.copyfile(target, backup)
    return backup


def _user_layer_for_validation(target, environ):
    """The user-settings argument for validating a candidate.

    When the file being rewritten is itself the user settings file, the
    on-disk copy still has the legacy keys the candidate already stripped.
    Passing it in again would refuse a conversion of the only file. A
    different user settings file is left for the loader to name.
    """
    user_path = settings.user_config_path(environ)
    if user_path is not None and settings._same_path(user_path, target):
        return False
    return None


def _validate_candidate(candidate, target, *, home, environ, user_text=None, user_dir=None):
    """Run the candidate mapping through the real settings loader, written
    to a temp file the loader reads; the loader's own message on failure.

    ``user_text`` is a replacement for the operator's own settings file for
    this one check (the legacy keys already removed). The real file is not
    opened as the user layer while it is set, and nothing is written to it.
    """
    text = setup_wizard._dump(candidate)
    fd, tmp = tempfile.mkstemp(prefix=".roster-candidate.", suffix=".yaml",
                               dir=str(target.parent))
    user_tmp = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        kwargs = {"home": home, "local": Path(tmp), "environ": environ,
                  "user": _user_layer_for_validation(target, environ)}
        if user_text is not None:
            parent = user_dir or target.parent
            ufd, user_tmp = tempfile.mkstemp(prefix=".roster-user.", suffix=".yaml",
                                              dir=str(parent))
            with os.fdopen(ufd, "w", encoding="utf-8") as handle:
                handle.write(user_text)
            kwargs["user"] = Path(user_tmp)
        return settings.load(**kwargs)
    except settings.SettingsError as exc:
        raise RosterWriteError(f"the updated settings do not validate, so nothing was "
                               f"written: {exc}") from None
    finally:
        for path in (tmp, user_tmp):
            if path and os.path.exists(path):
                os.unlink(path)


# The settings file baked into the Docker image (Dockerfile: PRINT_HANDY_CONFIG=
# /app/config/docker.yaml). It is root-owned and lives in the image, not on a
# volume, so a write fails for the container user and would not survive a
# container recreate even if it succeeded.
_IMAGE_SETTINGS = Path(__file__).resolve().parent.parent / "config" / "docker.yaml"


def _unwritable_reason(target):
    """Why ``target`` cannot take a durable roster write, or None."""
    try:
        baked = target.resolve() == _IMAGE_SETTINGS
    except OSError:
        baked = False
    if baked:
        return f"{target} is the settings file baked into the Docker image"
    if not os.access(target, os.W_OK) or not os.access(target.parent, os.W_OK):
        return f"{target} (or its folder) is not writable by this process"
    return None


def write_refusal(environ=None):
    """The refusal text when the settings file can't take a roster write, else None.

    For callers that should refuse before walking anyone through a flow
    (``/print-handy add-printer``). A missing file is not refused here:
    ``add_printer`` names that case itself (run setup first).
    """
    target = settings_file_path(os.environ if environ is None else environ)
    if target.suffix.lower() == ".toml":
        return f"{target}: TOML settings are no longer supported; convert to YAML before adding a printer"
    if not target.exists():
        return None
    reason = _unwritable_reason(target)
    return str(_refusal(reason)) if reason else None


def _refusal(reason):
    return RosterWriteError(
        f"{reason}, so the printer can't be added from chat. On Docker, copy the "
        "settings file onto a mounted volume (for example /data/state/local.yaml), "
        "set PRINT_HANDY_CONFIG to that path, recreate the container, then try "
        "again, or reply `manual` for the YAML to add by hand. Nothing was changed.",
        outcome="read_only")


def _endpoint(entry):
    """Show only the connection origin, never URL credentials, paths or queries."""
    for key in ("moonraker_url", "octoprint_url", "lan_host", "link_host", "host"):
        if entry.get(key):
            value = str(entry[key])
            try:
                has_scheme = "://" in value
                parsed = urlsplit(value if has_scheme else "//" + value)
                hostname = parsed.hostname
                port = parsed.port
                if not hostname or any(c.isspace() for c in hostname):
                    return "(endpoint hidden)"
                host = f"[{hostname}]" if ":" in hostname else hostname
                origin = f"{parsed.scheme}://{host}" if has_scheme else host
                return f"{origin}:{port}" if port is not None else origin
            except ValueError:
                return "(endpoint hidden)"
    return "none"


def _home_channel(current):
    for section, key in (("discord", "chat_id"), ("telegram", "chat_id"), ("matrix", "room_id")):
        value = str((current.get(section) or {}).get(key) or "")
        if value:
            return value
    return ""


def _rows(entries, home):
    rows = []
    for index, entry in enumerate(entries, start=1):
        channel = str(entry.get("chat_id") or "") or home or "(no channel)"
        rows.append({"id": entry["id"], "order": index, "endpoint": _endpoint(entry),
                     "channel": channel})
    return rows


def _user_layer(environ, target):
    """The operator's own settings file, when it exists and load() would read it.

    Returns ``(path or None, mapping or None, rewritable)``. A missing default
    location is no layer. A named missing file is left for ``settings.load``.
    """
    path = settings.user_config_path(environ)
    if path is None or not path.is_file():
        return None, None, True
    if path.resolve() == target.resolve():
        return None, None, True
    text = path.read_text(encoding="utf-8")
    parsed = setup_wizard._load_for_rewrite(text)
    if parsed is not None:
        return path, parsed, True
    import yaml
    try:
        loose = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        loose = None
    if not isinstance(loose, dict):
        loose = {}
    return path, loose, False


def _layer_refusal(environ, target):
    """A refusal for a legacy key Print Handy must not silently overwrite.

    The environment is managed outside the app. A user settings file that is
    read-only or cannot be rewritten names that file and the keys, never the
    values. A writable user file is not refused here: the apply strips it.
    """
    env_keys = [key for key in settings.legacy_locations({}, environ) if key.startswith("$")]
    if env_keys:
        listed = ", ".join(env_keys)
        return RosterWriteError(
            "the environment layer sets " + listed + ". Print Handy cannot change "
            "the environment. Unset those variables where they are managed (the "
            "service definition or the container settings), then open Add a printer "
            "again. Nothing was written.",
            outcome="environment")
    path, mapping, rewritable = _user_layer(environ, target)
    if path is None or not mapping:
        return None
    keys = settings.legacy_locations(mapping, {})
    if not keys:
        return None
    writable = os.access(path, os.W_OK) and os.access(path.parent, os.W_OK)
    if writable and rewritable:
        return None
    why = ("is not writable by this process" if not writable
           else "cannot be safely rewritten")
    listed = ", ".join(keys) if keys else "legacy per-printer keys"
    return RosterWriteError(
        f"the user settings file ({path.name}) {why}, and it sets {listed}. "
        "Remove those keys from that file, or make the file writable, then open "
        "Add a printer again. The values are not shown here. Nothing was written.",
        outcome="read_only")


def _stripped_user(environ, target):
    """``(path, stripped mapping, key names)`` when the user file holds legacy keys we can remove."""
    path, mapping, rewritable = _user_layer(environ, target)
    if path is None or not mapping or not rewritable:
        return None, None, []
    keys = settings.legacy_locations(mapping, {})
    if not keys:
        return None, None, []
    stripped = copy.deepcopy(mapping)
    _strip_legacy(stripped)
    return path, stripped, list(keys)


def _commit(target, candidate, user_path, user_candidate, stamp):
    """Back up, then write the settings file and (when set) the user file.

    The user file is written second. If that write fails, the settings file
    is put back from its backup before the error is raised, so a failed apply
    does not leave a roster beside the legacy keys that blocked it.
    """
    backup = _backup(target, stamp)
    user_backup = _backup(user_path, stamp) if user_path is not None else None
    try:
        setup_wizard._atomic_write(target, _HEADER + setup_wizard._dump(candidate), 0o644)
        if user_path is not None:
            setup_wizard._atomic_write(
                user_path, _HEADER + setup_wizard._dump(user_candidate), 0o644)
    except OSError as exc:
        try:
            if backup.is_file():
                shutil.copyfile(backup, target)
        except OSError as restore_exc:
            raise RosterWriteError(
                f"The settings write failed and the original could not be restored "
                f"({restore_exc.strerror or restore_exc}). Restore {target} from "
                f"the backup {backup} before restarting.", outcome="restore_failed") from restore_exc
        raise _refusal(f"{target} could not be written ({exc.strerror or exc})") from None
    return backup, user_backup


def _has_saved_state(folder):
    """Whether a printer's state folder holds anything but lock files.

    A folder that cannot be listed counts as holding something: it cannot be shown empty.
    """
    try:
        return any(not path.name.endswith(".lock") for path in folder.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def former_ids(data):
    """Ids of printers no longer on the roster whose state folder is still kept.

    Removing a printer leaves its hardware record, consumed approvals, held start,
    calibration and maintenance history on disk, and its jobs still name the id. A
    new printer must not get one of these ids, or it would silently inherit all of
    it (#2230). Empty when the settings name no state folder.
    """
    if not (data.get("paths") or {}).get("state_home"):
        return set()
    roster = {entry["id"] for entry in data.get("printers") or []}
    try:
        folders = list((settings.state_dir(data) / "printers").iterdir())
    except OSError:
        return set()
    return {folder.name for folder in folders
            if folder.name not in roster and folder.is_dir() and _has_saved_state(folder)}


def add_printer(new_entry, *, config_path=None, home=None, environ=None, timestamp=None,
               apply=True):
    """Append ``new_entry`` (a roster entry dict) to the settings file's roster.

    Returns ``{"path", "backup", "converted", "printer_ids", "user_path",
    "user_backup", "before", "after"}``. ``user_path`` is set when legacy
    per-printer keys were removed from the operator's own settings file in
    the same apply. Raises :class:`RosterWriteError` — writing nothing — when
    the target is TOML, missing, unroundtrippable, the id, display name or
    address is already taken, a removed printer's state is still kept under
    the id, a layer outside the file blocks the roster, or the
    candidate fails validation.
    """
    environ = os.environ if environ is None else environ
    target = Path(config_path) if config_path is not None else settings_file_path(environ)
    if target.suffix.lower() == ".toml":
        raise RosterWriteError(
            f"{target} is a TOML settings file; guided onboarding writes YAML only. "
            "Convert this file to YAML, select config/local.yaml (docs/SETTINGS.md, 'Printers list'), "
            "then add the printer. Nothing was changed.")
    if not target.is_file():
        raise RosterWriteError(
            f"there is no settings file at {target} yet — run `/print-handy setup` "
            "for the first printer before adding another.")
    reason = _unwritable_reason(target)
    if reason:
        raise _refusal(reason)
    parsed = setup_wizard._load_for_rewrite(target.read_text(encoding="utf-8"))
    if parsed is None:
        raise RosterWriteError(
            f"{target} cannot be safely rewritten (it does not parse, repeats a key, or "
            "would change meaning when re-emitted), so it was left unchanged. Fix it by "
            "hand (docs/CONFIGURATION-YAML.md) or move it aside, then try again.")
    blocked = _layer_refusal(environ, target)
    if blocked is not None and not isinstance(parsed.get("printers"), list):
        # A legacy install whose connection lives in another layer. Refuse
        # before building a roster that the next load would reject.
        raise blocked
    try:
        current = settings.load(home=home, local=target, environ=environ)
    except settings.SettingsError as exc:
        hint = ""
        if blocked is not None:
            hint = f" {blocked}"
        raise RosterWriteError(f"the current settings do not load, so nothing was "
                               f"changed: {exc}.{hint}",
                               outcome=getattr(blocked, "outcome", "refused")) from None
    if blocked is not None:
        # The file already has a roster, and another layer still sets legacy keys.
        raise blocked
    existing = current["printers"]
    new_id = str(new_entry.get("id") or "")
    if new_id in {entry["id"] for entry in existing}:
        raise RosterWriteError(f"a printer with id {new_id!r} already exists",
                               outcome="duplicate_id")
    new_name = str(new_entry.get("name") or "")
    if new_name and new_name.casefold() in {str(e["name"]).casefold() for e in existing}:
        raise RosterWriteError(f"a printer named {new_name!r} already exists — in a shared "
                               "channel the name is how prints are told apart, so each "
                               "printer needs its own",
                               outcome="duplicate_name")
    taken = settings.shared_destination(new_entry, existing)
    if taken is not None:
        raise RosterWriteError(f"printer {taken!r} already uses that address, so both entries would "
                               "control one machine. Nothing was written.", outcome="duplicate_address")
    if new_id and settings.PRINTER_ID.fullmatch(new_id) \
            and _has_saved_state(settings.printer_state_dir(new_id, current)):
        raise RosterWriteError(
            f"a printer with id {new_id!r} was on this install before, and its saved state (hardware "
            "record, calibration, approvals and any start still waiting to be settled) is kept under "
            "that id. A new printer does not take it over: choose another id. To bring the same "
            "printer back with that state, add its entry to the settings file by hand. "
            "Nothing was written.", outcome="leftover_state")

    candidate = copy.deepcopy(parsed)
    converted = False
    if isinstance(candidate.get("printers"), list):
        candidate["printers"] = [*candidate["printers"], _file_entry(new_entry)]
    else:
        # No roster in THIS file: a legacy single-printer config resolves
        # to exactly one entry, but a roster inherited from the home layer
        # resolves to several — convert every resolved entry, or writing
        # only the first would shadow the inherited roster and drop the
        # rest. Connection values come from the resolved printer, including
        # a value that lives in the user settings file.
        candidate["printers"] = [_converted_entry(entry) for entry in existing]
        candidate["printers"].append(_file_entry(new_entry))
        _strip_legacy(candidate)
        converted = True
    user_path, user_candidate, stripped_keys = _stripped_user(environ, target)
    user_text = setup_wizard._dump(user_candidate) if user_candidate is not None else None
    # An environment offender is refused above only when this file has no
    # roster yet. Re-check here too: validation would otherwise report the
    # variable with no layer name, and a value must not be echoed.
    env_block = None
    env_keys = [key for key in settings.legacy_locations({}, environ) if key.startswith("$")]
    if env_keys:
        env_block = _layer_refusal(environ, target)
        if env_block is not None:
            raise env_block
    try:
        resolved = _validate_candidate(
            candidate, target, home=home, environ=environ, user_text=user_text,
            user_dir=user_path.parent if user_path is not None else None)
    except OSError as exc:  # the temp candidate could not be created next to the file
        raise _refusal(f"{target} could not be written ({exc.strerror or exc})") from None
    ids = [entry["id"] for entry in resolved["printers"]]
    if new_id not in ids:  # the loader resolved a different roster than was written
        raise RosterWriteError("the updated settings resolved without the new printer, "
                               "so nothing was written")
    missing = [entry["id"] for entry in existing if entry["id"] not in ids]
    if missing:  # no write may silently drop a printer that was already there
        raise RosterWriteError(f"the updated settings resolved without existing "
                               f"printer(s) {', '.join(missing)}, so nothing was written",
                               outcome="unpreserved")
    home_channel = _home_channel(current)
    before = _rows(existing, home_channel)
    after = _rows(resolved["printers"], home_channel)
    planned = {"path": target, "backup": None, "converted": converted, "printer_ids": ids,
               "user_path": user_path, "user_backup": None,
               "before": before, "after": after, "stripped_keys": stripped_keys,
               "layers": ([f"user settings file ({user_path.name})"] if user_path else []),
               "applied": False}
    if not apply:
        return planned
    stamp = timestamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        backup, user_backup = _commit(target, candidate, user_path, user_candidate, stamp)
    except OSError as exc:
        raise _refusal(f"{target} could not be written ({exc.strerror or exc})") from None
    planned.update(backup=backup, user_backup=user_backup, applied=True)
    return planned
