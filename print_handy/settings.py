"""Settings load from YAML. Legacy TOML settings are refused by name.

Load order, later wins key by key:
  1. The printer's defaults: its vendor profile (print_handy/printers/<vendor>/__init__.py) under the
     printer model's own (print_handy/printers/<vendor>/<printer>.py)
  2. config/home.yaml
  3. $PRINT_HANDY_CONFIG, else config/local.yaml
  4. Environment: PRINT_HANDY__SECTION__KEY. Lists stay file-only except ENV_LISTS, which take a
     comma- or space-separated value (#270).

Keys renamed before 2.4.0 (RENAMED_KEYS) are refused by name in every layer, file and
environment, with the current name in the message (#1817): their old spelling is no longer read.

The model comes from environment, selected local configuration, then home configuration. [printer] model
is the full "vendor.printer" key, as every existing config has it, or the printer part with [printer]
vendor (printers.resolve_key); either way it is stored as the full key.
Values with mismatched types fail loudly. Unknown keys — in a config file or
the environment — are ignored with a warning that names them instead of
failing (#1058, see unknown_settings_warning): a configuration written for a
newer release must never stop an older one from starting, or rollback breaks.
"""
from __future__ import annotations

import copy
import math
import os
import re
import time
from urllib.parse import urlsplit

import yaml

# The libyaml-backed safe loader builds the same data about 12x faster (home.yaml: 40 ms -> 3 ms),
# and every process start pays one full load; the pure-Python one stays the fallback.
_yaml_safe_loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _yaml_load(stream):
    return yaml.load(stream, Loader=_yaml_safe_loader)


_YAML_ERRORS = (yaml.YAMLError,)
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

# printer_scope's view for the current thread or task; None outside any scope.
_scoped: ContextVar = ContextVar("print_handy_settings_scope", default=None)
from pathlib import Path

from . import logs
from . import printers as printer_registry

ROOT = Path(__file__).resolve().parent.parent
HOME = ROOT / "config" / "home.yaml"
LOCAL = ROOT / "config" / "local.yaml"
SHIPPED_DOCKER_CONFIGS = {(ROOT / "config" / "docker.yaml").resolve()}


class SettingsError(ValueError):
    pass


class _ResolvedSettings(dict):
    """Settings mapping that carries internal per-printer metadata without adding dict keys."""

    __slots__ = ("_hardware_explicit", "_entry_explicit", "_base_material_temps")

    def __init__(self, data=(), *, hardware_explicit=None, entry_explicit=None,
                 base_material_temps=None):
        super().__init__(data)
        self._hardware_explicit = hardware_explicit
        self._entry_explicit = entry_explicit
        self._base_material_temps = base_material_temps

    def __deepcopy__(self, memo):
        copied = _ResolvedSettings(
            copy.deepcopy(dict(self), memo),
            hardware_explicit=copy.deepcopy(self._hardware_explicit, memo),
            entry_explicit=copy.deepcopy(self._entry_explicit, memo),
            base_material_temps=copy.deepcopy(self._base_material_temps, memo),
        )
        return copied


HARDWARE_EXPLICIT_KEYS = frozenset({
    "build_plate", "plate_temps", "nozzle_type", "nozzle_diameter_mm",
    "tool_count", "toolheads", "bed_mm", "max_print_height_mm", "material_temps",
})
GENERIC_GEOMETRY_MODELS = frozenset({"klipper.generic", "octoprint.marlin"})


def explicit_hardware_keys(view) -> frozenset[str] | None:
    """Hardware keys explicitly set for this printer view, or None for a synthetic mapping."""
    return getattr(view, "_hardware_explicit", None)


# Setting keys renamed before 2.4.0 (#672, #1095, #1157, #1323). The old spelling is no
# longer read (#1817): it is refused by name in a config file and as PRINT_HANDY__SECTION__KEY,
# because each one would otherwise fall back to a default silently (hermes_home to an empty
# state folder, secure_cookie to a cookie without its Secure flag).
RENAMED_KEYS = {
    ("printer", "ifs_slots"): ("printer", "filament_slots"),
    ("webui", "secure_cookie"): ("webui", "cookie_secure"),
    ("discord", "mention_starter_on_complete"): ("discord", "mention_starter"),
    ("timelapse", "wrapped_ai_video"): ("timelapse", "wrapped_video"),
    ("paths", "hermes_home"): ("paths", "state_home"),
}


# Sections whose keys are names you choose, not a fixed set.
OPEN_SECTIONS = {"cold_pull", "nozzle_temp_offsets", "material_temps", "material_tuning",
                 # [cost_printers] (#1625): per-printer cost profiles keyed by
                 # the names the operator chooses, like material families.
                 "cost_printers"}
# Keys that can be optionally specified even if absent from base home.yaml.
OPTIONAL_KEYS = {("printer", "nozzle_type"): str, ("printer", "tool_count"): int,
                 ("printer", "build_plate"): str,
                 ("printer", "plate_temps"): dict,
                 ("printer", "toolheads"): list,
                 ("printer", "zmod_delivery_format"): str,
                 ("printer", "opencreator_flow_calibration"): str,
                 ("printer", "opencreator_purge"): str,
                 ("printer", "opencreator_purge_line"): str,
                 ("printer", "opencreator_purge_line_all_tools"): str,
                 ("printer", "opencreator_bed_leveling"): str,
                 ("printer", "opencreator_host_pressure_advance"): str,
                 ("printer", "opencreator_buildplate_check"): str,
                 ("printer", "forgex_timelapse"): str,
                 ("visual_watch", "enabled"): bool,
                 ("vision", "roast_enabled"): bool,
                 ("vision", "ai_enabled"): bool,
                 ("vision", "roast_custom_bank"): str,
                 ("vision", "roast_intensity"): str,
                 ("vision", "local_detector_enabled"): bool,
                 ("vision", "local_model_path"): str,
                 ("vision", "watch_source"): str,
                 ("vision", "local_empty_enabled"): bool,
                 ("vision", "auto_light_off_minutes"): int,
                 ("vision", "light_object"): str,
                 ("spool", "prompt_brand"): bool,
                 ("spool", "accounting"): str,
                 ("spool", "low_days"): int,
                 ("spool", "days_on_hand"): int,
                 ("services", "octoprint_url"): str, ("services", "octoprint_api_key_env"): str,
                 ("bambu", "lan_host"): str, ("bambu", "lan_serial"): str,
                 ("bambu", "lan_access_code_env"): str,
                 ("bambu", "start_confirm_s"): int,
                 ("slicer", "flash_studio_path"): str,
                 ("slicer", "parallel_preview"): bool,
                 ("webui", "enabled"): bool, ("webui", "host"): str,
                 ("webui", "port"): int, ("webui", "access_token_env"): str,
                 ("webui", "chat_llm_enabled"): bool,
                 ("webui", "chat_enabled"): bool,
                 ("webui", "chat_retention_days"): int,
                 ("webui", "trusted_proxies"): str,
                 ("design", "enabled"): bool,
                 ("design", "model"): str,
                 ("design", "timeout_s"): int, ("design", "repair_attempts"): int,
                 ("timelapse", "mode"): str, ("timelapse", "encoder"): str,
                 ("timelapse", "wrapped_enabled"): bool,
                 ("timelapse", "data_enabled"): bool,
                 ("timelapse", "wrapped_video"): bool,
                 ("timelapse", "wrapped_tts_engine"): str,
                 ("timelapse", "wrapped_music_file"): str,
                 ("services", "camera_source"): str,
                 ("live_stream", "enabled"): bool, ("live_stream", "voice_channel_id"): str,
                 ("live_stream", "auto_start_on_print"): bool, ("live_stream", "max_height"): int,
                 ("live_stream", "fps"): int, ("live_stream", "max_bitrate_kbps"): int,
                 ("live_stream", "encoder"): str, ("live_stream", "empty_timeout_s"): int,
                 ("live_stream", "activity_origin"): str,
                 ("flashforge_stock", "host"): str, ("flashforge_stock", "serial_env"): str,
                 ("flashforge_stock", "check_code_env"): str,
                 ("notify", "mqtt_enabled"): bool, ("notify", "mqtt_host"): str,
                 ("notify", "mqtt_port"): int, ("notify", "mqtt_topic"): str,
                 ("notify", "mqtt_username"): str, ("notify", "mqtt_roast"): bool,
                 ("notify", "ntfy_enabled"): bool, ("notify", "ntfy_url"): str,
                 ("notify", "ntfy_topic"): str,
                 ("firmware", "update_alerts"): bool,
                 ("firmware", "update_check_hours"): int,
                 ("firmware", "update_channel"): str,
                 ("firmware", "forgex_apply"): bool,
                 ("firmware", "hide_bundled_updates"): bool,
                 ("external_intake", "enabled"): bool,
                 ("external_intake", "directory"): str,
                 ("external_intake", "max_bytes"): int,
                 ("prusa", "link_host"): str, ("prusa", "api_key_env"): str,
                 ("discord", "denied_user_ids"): str,
                 ("discord", "approval_all_users"): bool,
                 ("discord", "mention_starter"): bool,
                 ("discord", "ask_which_parts"): bool,
                 ("elegoo_sdcp", "host"): str,
                 ("purge", "flush_multiplier"): float}
# List settings that may also come from the environment, as a comma- or space-separated value
# (PRINT_HANDY__DELIVERY__METHODS=discord,bambu_handoff,printer). Every other list or table is file
# only. [delivery] methods is here so a Docker operator can opt into the Bambu LAN print button without
# replacing the image's docker.yaml (#270); the value is validated exactly like the YAML list.
# The keys of one [ai.<tier>] table (#818): a model name only since #1731 —
# every tier posts to the one endpoint in [llm]. The tables are file only,
# so they are not in OPTIONAL_KEYS.
AI_TIER_KEYS = ("model",)
ENV_LISTS = {("delivery", "methods"), ("zmod", "plugins"), ("public_text", "denylist"),
             ("firmware", "notice_firmwares")}
# Settings whose value is a word or a list of names ([zmod] plugins: "auto" or a list). The default
# is the word, so the type check accepts either shape; _validate_purge checks the content.
MIXED_KEYS = {("zmod", "plugins")}
PURGE_MODES = ("auto", "printer_chute", "prime_tower", "slicer_chute")
PURGE_TOWER_CHOICES = ("auto", "on", "off")
# [[printers]] entry keys (#257 Stage 2a, #333; design docs/MULTI-PRINTER-DESIGN.md §2.1). The
# roster is a list, so it is file-only like every other list; scalar keys of a *declared* entry may
# be overridden from the environment with the indexed spelling PRINT_HANDY__PRINTERS__<ID>__<KEY>
# (see _from_env). moonraker_ws_url is an entry key even though the design's table names only the
# other three [services] URLs: it is a settable legacy [services] key today, and omitting it would
# make a config with an explicit websocket URL inexpressible in the roster shape.
PRINTER_ENTRY_STR_KEYS = ("name", "moonraker_url", "moonraker_ws_url", "octoprint_url",
                          "octoprint_api_key_env", "camera_snapshot_url", "lan_host", "lan_serial",
                          "lan_access_code_env", "link_host", "api_key_env", "host", "serial_env",
                          "check_code_env", "nozzle_type", "build_plate",
                          "spoolman_url", "spoolman_accounting")
# [spool] accounting and an entry's spoolman_accounting (#1536): who counts
# filament usage for a printer. "" and "auto" decide from the printer's
# detected Moonraker Spoolman link; "print_handy" and "printer" name the one
# accounting authority outright, so a print is never counted twice.
SPOOL_ACCOUNTING_VALUES = ("", "auto", "print_handy", "printer")
PRINTER_ENTRY_INT_KEYS = ("start_confirm_s", "tool_count")
PRINTER_ENTRY_FLOAT_KEYS = ("nozzle_diameter_mm",)
# Geometry overrides (P1-83): custom measured build volume, spelled exactly as
# [printer]'s keys. File-only: a list is not expressible in the indexed env spelling.
PRINTER_ENTRY_GEOMETRY_KEYS = ("bed_mm", "max_print_height_mm")
# Per-printer structured lists and tables (file-only, never leaked across entries).
PRINTER_ENTRY_LIST_KEYS = ("accessories", "toolheads")
PRINTER_ENTRY_DICT_KEYS = ("plate_temps", "material_temps")
PRINTER_ENTRY_KEYS = frozenset({"id", "model", "chat_id",
                                *PRINTER_ENTRY_STR_KEYS, *PRINTER_ENTRY_INT_KEYS,
                                *PRINTER_ENTRY_FLOAT_KEYS,
                                *PRINTER_ENTRY_GEOMETRY_KEYS, *PRINTER_ENTRY_LIST_KEYS,
                                *PRINTER_ENTRY_DICT_KEYS})
PRINTER_ENTRY_ENV_TYPES = {key: str for key in ("chat_id", *PRINTER_ENTRY_STR_KEYS)}
PRINTER_ENTRY_ENV_TYPES.update({key: int for key in PRINTER_ENTRY_INT_KEYS})
PRINTER_ENTRY_ENV_TYPES.update({key: float for key in PRINTER_ENTRY_FLOAT_KEYS})
# Entry keys whose value names the environment variable holding a printer secret;
# load() hands those names to the log redactor (#2036).
PRINTER_SECRET_ENV_KEYS = ("lan_access_code_env", "api_key_env", "octoprint_api_key_env",
                           "serial_env", "check_code_env")
PRINTER_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
DEFAULT_MATERIAL_TEMPS = {
    "PLA": {"nozzle": 210, "bed": 60}, "PETG": {"nozzle": 240, "bed": 85},
    "ABS": {"nozzle": 245, "bed": 100}, "ASA": {"nozzle": 260, "bed": 105},
    "TPU": {"nozzle": 230, "bed": 50}, "PA": {"nozzle": 260, "bed": 90},
    "PC": {"nozzle": 275, "bed": 110},
}
# Slicing tuning per material family (flow ratio Orca receives, volumetric-speed cap, minimum layer
# time, outer-wall speed cap). The printer's own defaults come from its vendor (printers/base.py,
# TESTED_PLA_TUNING) or its OrcaSlicer profile; any key set in a config file wins.
MATERIAL_TUNING_KEYS = ("flow_ratio", "max_volumetric_speed", "min_layer_time", "outer_wall_speed_max")


def _merge(base, extra):
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


# Parsed configuration files, keyed by what the file system says about them
# (#1153: the Web UI's /config page and settings.load() re-parsed every layer
# on every call). An entry is reused only while the path's stat identity is
# unchanged; a file modified within _READ_CACHE_RACY_S of being read is never
# stored, so a same-size rewrite inside one coarse timestamp tick cannot hide
# behind an old entry. Callers always get their own deep copy.
_READ_CACHE = {}
_READ_CACHE_MAX = 64
_READ_CACHE_RACY_S = 2.0


def _read_identity(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.abspath(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _reject_toml(path):
    """Refuse the retired settings syntax even if a TOML path has not been created yet."""
    path = Path(path)
    if path.suffix.lower() == ".toml":
        raise SettingsError(
            f"{path}: TOML settings are no longer supported (since 2.3.7); "
            "convert the file to YAML and select a .yaml file instead")
    return path


def _read(path):
    """Read a YAML settings file (cached for unchanged files)."""
    path = _reject_toml(path)
    identity = _read_identity(path)
    if identity is not None:
        cached = _READ_CACHE.get(identity)
        if cached is not None:
            return copy.deepcopy(cached)
    data = _read_uncached(path)
    if (identity is not None and _read_identity(path) == identity
            and time.time_ns() - identity[4] > _READ_CACHE_RACY_S * 1e9):
        if len(_READ_CACHE) >= _READ_CACHE_MAX:
            _READ_CACHE.clear()
        _READ_CACHE[identity] = copy.deepcopy(data)
    return data


def _read_uncached(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = _yaml_load(f)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise SettingsError(f"{path}: top-level config must be a mapping")
        return data
    except (OSError, *_YAML_ERRORS) as exc:
        raise SettingsError(f"{path}: {exc}") from None


def _same_type(expected, value):
    if isinstance(expected, bool) or isinstance(value, bool):
        return isinstance(expected, bool) and isinstance(value, bool)
    if isinstance(expected, (int, float)):
        return isinstance(value, (int, float))
    return type(expected) is type(value)


def _unknown_message(source, section, key):
    hint = ""
    if (section, key) == ("printer", "family"):
        hint = ' ([printer] family was replaced by model, e.g. model = "klipper.generic"; see README "Printer models")'
    elif (section, key) in RENAMED_KEYS:
        new_section, new_key = RENAMED_KEYS[(section, key)]
        hint = (f" (renamed to [{new_section}] {new_key}, environment "
                f"PRINT_HANDY__{new_section.upper()}__{new_key.upper()})")
    return f"{source}: unknown setting [{section}] {key}{hint}"


# The unknown settings the most recent load() ignored, as _unknown_message
# strings, in the order the layers were read. load() resets the list; the
# startup surfaces name its contents via unknown_settings_warning() (#1058).
_unknown_settings = []


_CREDENTIAL_WORDS = ("password", "secret", "token", "api_key", "apikey",
                     "private_key", "credential")


def _credential_shaped(key):
    """True when an unknown key's name looks like a credential.

    Credential-shaped keys in settings FILES stay refused rather than
    warned-and-dropped: secrets are environment-only in Print Handy, and
    silently accepting one could mask that a secret was written into a
    settings file. Known keys are never affected — this is consulted only
    on the unknown-key path.
    """
    lowered = str(key).lower()
    return any(word in lowered for word in _CREDENTIAL_WORDS)


def _note_unknown(entry):
    if entry not in _unknown_settings:
        _unknown_settings.append(entry)


def _check_keys(home, extra, source):
    """Check one config layer against the defaults tree; return it cleaned.

    Sections and keys the defaults do not define are no longer fatal
    (#1058): they are recorded for unknown_settings_warning() and dropped
    from the returned layer, so a config file written for a newer release
    cannot stop this one from starting. A value of the wrong type for a
    KNOWN key still fails loudly, exactly as before.
    """
    cleaned = {}
    for section, values in extra.items():
        if section == "printers":
            # The roster is a list, not a table, and never appears in the defaults tree; its
            # entries are shape-checked in validate() (_check_roster).
            if not isinstance(values, list) or not all(isinstance(entry, dict) for entry in values):
                raise SettingsError(f"{source}: [printers] must be a list of printer entries "
                                    "(use a list under printers: in YAML)")
            cleaned[section] = values
            continue
        if section == "accessories":
            # A single-printer config's accessories list (#1198), shaped like
            # the roster: a list of tables, never in the defaults tree. It is
            # that one printer's; validate() refuses it beside a [[printers]]
            # list (each entry carries its own) and checks its entries
            # against the model (_check_accessories).
            if not isinstance(values, list) or not all(isinstance(entry, dict) for entry in values):
                raise SettingsError(f"{source}: [accessories] must be a list of accessory entries "
                                    "(use a list under accessories: in YAML)")
            cleaned[section] = values
            continue
        if section not in home:
            # A section the defaults tree does not define is still a known
            # section when every key in it is an OPTIONAL_KEYS entry for that
            # section: [notify] before it joined the tree, and the legacy
            # vendor sections [prusa] and [elegoo_sdcp], whose keys live only
            # in OPTIONAL_KEYS (#1461). The values are type-checked against
            # OPTIONAL_KEYS exactly like the in-tree optional keys below.
            if (isinstance(values, dict)
                    and values and all((section, key) in OPTIONAL_KEYS for key in values)):
                for key, value in values.items():
                    expected_type = OPTIONAL_KEYS[(section, key)]
                    if not isinstance(value, expected_type):
                        raise SettingsError(f"{source}: [{section}] {key} should be {expected_type.__name__}, got {value!r}")
                cleaned[section] = values
                continue
            if section == "notify":
                # The closed [notify] table again (see _from_env): anything
                # beyond its OPTIONAL_KEYS — above all a credential key such
                # as mqtt_password — is refused, never silently accepted as
                # a setting (test_notify_mqtt pins this).
                raise SettingsError(f"{source}: unknown section [{section}]")
            if isinstance(values, dict) and any(_credential_shaped(k) for k in values):
                raise SettingsError(f"{source}: unknown section [{section}]")
            _note_unknown(f"{source}: unknown section [{section}]")
            continue
        if not isinstance(values, dict):
            raise SettingsError(f"{source}: unknown section [{section}]")
        kept = {}
        for key, value in values.items():
            if key not in home[section]:
                if section in OPEN_SECTIONS:
                    kept[key] = value
                    continue
                if (section, key) in OPTIONAL_KEYS:
                    expected_type = OPTIONAL_KEYS[(section, key)]
                    if not isinstance(value, expected_type):
                        raise SettingsError(f"{source}: [{section}] {key} should be {expected_type.__name__}, got {value!r}")
                    kept[key] = value
                    continue
                if section == "notify":
                    # The closed [notify] table (see the unknown-section
                    # branch above): non-optional keys stay refused.
                    raise SettingsError(_unknown_message(source, section, key))
                if _credential_shaped(key):
                    # Refused, not warned-and-dropped (see _credential_shaped).
                    raise SettingsError(_unknown_message(source, section, key))
                if (section, key) == ("printer", "family") or (section, key) in RENAMED_KEYS:
                    # The deliberate exceptions: family and the renamed keys are
                    # RETIRED keys with a known replacement, not unknown ones.
                    # Silently ignoring one would run the printer on the wrong
                    # profile, or fall back to a default the operator had
                    # changed, so they keep failing by name (test_adapters pins this).
                    raise SettingsError(_unknown_message(source, section, key))
                _note_unknown(_unknown_message(source, section, key))
                continue
            if (section, key) in MIXED_KEYS and isinstance(value, (str, list)):
                kept[key] = value
                continue
            if not _same_type(home[section][key], value):
                raise SettingsError(f"{source}: [{section}] {key} should be like {home[section][key]!r}, got {value!r}")
            kept[key] = value
        cleaned[section] = kept
    return cleaned


def _coerce(expected, raw, name):
    try:
        if isinstance(expected, bool):
            value = raw.strip().lower()
            if value in ("1", "true", "yes", "on"):
                return True
            if value in ("0", "false", "no", "off"):
                return False
            raise SettingsError(f"${name} must be true or false, got {raw!r}")
        if isinstance(expected, int):
            return int(raw)
        if isinstance(expected, float):
            return float(raw)
    except SettingsError:
        raise
    except ValueError:
        raise SettingsError(f"${name} should be a number, got {raw!r}") from None
    if isinstance(expected, str):
        return raw
    raise SettingsError(f"${name}: [list] settings cannot come from the environment")


def _split_list(raw):
    """A comma- or space-separated environment value as a list of strings; empty entries are dropped."""
    return [part for part in re.split(r"[\s,]+", raw.strip()) if part]


def _from_env(home, environ, declared=None):
    out = {}
    # Indexed [[printers]] overrides (#333): `declared` is the roster the config files declare.
    # The environment may retarget scalar keys of a declared entry, never create one — the same
    # refusal _from_env gives an unknown section/key, applied to entry ids.
    declared_ids = {entry.get("id") for entry in declared
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str)} \
        if isinstance(declared, list) else set()
    roster = None
    for name, raw in environ.items():
        if name.startswith("PRINT_HANDY__"):
            parts = name[len("PRINT_HANDY__"):].lower().split("__")
            if len(parts) == 3 and parts[0] == "printers":
                pid, key = parts[1], parts[2]
                if pid not in declared_ids:
                    raise SettingsError(f"${name}: no printer with id {pid!r} is declared in the config "
                                        "file; the environment can override a declared [[printers]] "
                                        "entry but never create one")
                if key in ("id", "model"):
                    raise SettingsError(f"${name}: [printers] {key} is part of the entry's identity in "
                                        "the config file and cannot be overridden from the environment")
                if key in PRINTER_ENTRY_LIST_KEYS:
                    raise SettingsError(f"${name}: [printers] {key} is a list of tables, set in the "
                                        "config file only; the environment cannot express it")
                if key in PRINTER_ENTRY_DICT_KEYS:
                    raise SettingsError(f"${name}: [printers] {key} is a mapping table, set in the "
                                        "config file only; the environment cannot express it")
                if key not in PRINTER_ENTRY_ENV_TYPES:
                    raise SettingsError(f"${name}: unknown [printers] entry key {key!r} "
                                        f"(entry keys: {', '.join(sorted(PRINTER_ENTRY_KEYS))})")
                if roster is None:
                    roster = copy.deepcopy(declared)
                    out["printers"] = roster
                entry = next(entry for entry in roster
                             if isinstance(entry, dict) and entry.get("id") == pid)
                entry[key] = _coerce(PRINTER_ENTRY_ENV_TYPES[key](), raw, name)
                continue
            if len(parts) != 2:
                raise SettingsError(f"${name} must look like PRINT_HANDY__SECTION__KEY")
            section, key = parts
            if (section, key) in RENAMED_KEYS:
                raise SettingsError(_unknown_message(f"${name}", section, key))
            if section == "printers":
                # The roster is reached only through the indexed
                # PRINT_HANDY__PRINTERS__<ID>__<KEY> form above; a two-part
                # printers name is a malformed override, not a setting.
                raise SettingsError(_unknown_message(f"${name}", section, key))
        else:
            continue
        if (section, key) in ENV_LISTS:
            # An empty value changes nothing, like every other Docker feature variable left blank;
            # the list itself is checked by validate() (for [delivery] methods: _validate_vendor_choices).
            if raw.strip():
                out.setdefault(section, {})[key] = _split_list(raw)
            continue
        if key not in home.get(section, {}):
            if (section, key) in OPTIONAL_KEYS:
                expected_type = OPTIONAL_KEYS[(section, key)]
                if expected_type in (dict, list):
                    raise SettingsError(f"${name}: [{section}] {key} is a structured {expected_type.__name__}, "
                                        "set in the config file only; the environment cannot express it")
                expected = expected_type() if expected_type in (bool, int, float) else ""
            else:
                # Unknown setting (#1058): a variable a newer release added
                # must not stop this one from starting (rollback). Warn via
                # unknown_settings_warning() and skip the variable entirely.
                # [printer] family stays the exception (see _check_keys):
                # a retired key with a migration path, refused by name.
                if (section, key) == ("printer", "family"):
                    raise SettingsError(_unknown_message(f"${name}", section, key))
                if section == "notify":
                    # [notify] is a closed table defined by OPTIONAL_KEYS
                    # alone — credentials are environment-only, never
                    # settings — so a non-optional key there stays refused.
                    raise SettingsError(_unknown_message(f"${name}", section, key))
                _note_unknown(_unknown_message(f"${name}", section, key))
                continue
        else:
            expected = home[section][key]
        # A blank value is "not supplied", not an override (P1-64): Compose
        # injects an empty string for every feature variable the operator
        # left unset, and because the environment layer merges last it would
        # erase the mounted config file's value — an existing vision endpoint
        # became empty, disabling camera checks. String settings follow the
        # same rule the list settings above already follow ("an empty value
        # keeps the file value", docs/SETTINGS.md). Non-string settings keep
        # their strict parsing, so a blank number or boolean still errors.
        if isinstance(expected, str) and not raw.strip():
            continue
        out.setdefault(section, {})[key] = _coerce(expected, raw, name)
    return out


# Part gaps and margins as one choice (layout.spacing). "minimum" is the smallest
# set measured safe with the real Orca CLI (tests/slicer/test_spacing_minimums_real.py):
#   arrange_gap_mm / merge_spacing_mm 2.0  Orca accepts 0.5 mm gaps (brims merge); 2 mm
#                                          keeps first-layer squish from bridging parts.
#   arrange_edge_mm / merge_edge_margin_mm 1.0  a part 0.5 mm from the edge slices and
#                                          passes the bed-bounds guard; Orca clips a brim at
#                                          the bed edge, and any brim policy adds its own
#                                          width on top (orca_adapter.required_feature_edge).
#   prime_tower.part_clearance_mm 3.5      Orca reports G-code conflicts at 2.5 mm, accepts 3.
#   prime_tower.edge_mm 4.0                the tower's brim/wipe passes the bed edge at 3 mm,
#                                          fits at 3.5.
#   prime_tower.merge_slack_mm 1.0         the reserved tower strip is a fast path; every tower
#                                          spot is still proved by the tower search.
# "medium" (Standard) is the pre-2.2 fixed set. "low" is halfway between minimum and
# medium and "high" is 1.5 x medium, rounded to 0.5 mm, for big brims or warping materials.
SPACING_KEYS = (("layout", "arrange_gap_mm"), ("layout", "arrange_edge_mm"),
                ("layout", "merge_spacing_mm"), ("layout", "merge_edge_margin_mm"),
                ("prime_tower", "part_clearance_mm"), ("prime_tower", "edge_mm"),
                ("prime_tower", "merge_slack_mm"))
_SPACING_MINIMUM = (2.0, 1.0, 2.0, 1.0, 3.5, 4.0, 1.0)
_SPACING_STANDARD = (5.0, 5.0, 10.0, 8.0, 8.0, 10.0, 5.0)


def _half_mm(value):
    return math.floor(value * 2 + 0.5) / 2


SPACING_PRESETS = {
    "minimum": dict(zip(SPACING_KEYS, _SPACING_MINIMUM)),
    "low": dict(zip(SPACING_KEYS, (_half_mm((a + b) / 2) for a, b in zip(_SPACING_MINIMUM, _SPACING_STANDARD)))),
    "medium": dict(zip(SPACING_KEYS, _SPACING_STANDARD)),
    "high": dict(zip(SPACING_KEYS, (_half_mm(b * 1.5) for b in _SPACING_STANDARD))),
}
SPACING_LABELS = {"minimum": "Minimum", "low": "Low", "medium": "Medium (Standard)", "high": "High"}


def _explicit_keys(*layers):
    """(section, key) pairs the operator set in any of the given layers."""
    return {(section, key) for layer in layers for section, values in (layer or {}).items()
            if isinstance(values, dict) for key in values}


def apply_spacing_preset(data, explicit=()):
    """Fill every spacing key from layout.spacing unless the operator set it explicitly."""
    preset = data.get("layout", {}).get("spacing", "minimum")
    if preset not in SPACING_PRESETS:
        raise SettingsError(f"[layout] spacing must be one of {', '.join(SPACING_PRESETS)}, got {preset!r}")
    for (section, key), value in SPACING_PRESETS[preset].items():
        if (section, key) not in explicit:
            data.setdefault(section, {})[key] = value
    return data


def spacing_summary(data):
    """The active preset and every resolved spacing value, for status output."""
    layout = data.get("layout", {})
    preset = layout.get("spacing", "minimum")
    values = {f"{section}.{key}": data.get(section, {}).get(key) for section, key in SPACING_KEYS}
    overridden = sorted(name for name, value in values.items()
                        if value != SPACING_PRESETS.get(preset, {}).get(tuple(name.split(".", 1))))
    return {"preset": preset, "label": SPACING_LABELS.get(preset, preset), "values": values,
            "overridden": overridden}


def _positive(data, section, key, kind=float):
    try:
        value = data[section][key]
    except KeyError:
        raise SettingsError(f"missing setting [{section}] {key}") from None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise SettingsError(f"[{section}] {key} must be a positive number, got {value!r}")
    if kind is int and value != int(value):
        raise SettingsError(f"[{section}] {key} must be a whole number, got {value!r}")
    return kind(value)


def _model_key(model, vendor=None):
    try:
        return printer_registry.resolve_key(model, vendor)
    except ValueError as exc:
        raise SettingsError(str(exc)) from None


def _validate_vendor_choices(data, model):
    """[printer] slicer and [delivery] methods must be ones the printer's vendor profile offers."""
    vendor = model.vendor
    slicer = data["printer"].setdefault("slicer", vendor.slicers[0])
    if slicer not in vendor.slicers:
        raise SettingsError(f"[printer] slicer {slicer!r} is not available for vendor {vendor.key!r} "
                            f"(available: {', '.join(vendor.slicers)})")
    methods = data.setdefault("delivery", {}).setdefault("methods", list(vendor.default_delivery))
    if not isinstance(methods, list) or not methods or not all(isinstance(m, str) for m in methods):
        raise SettingsError(f"[delivery] methods must be a non-empty list, like {list(vendor.default_delivery)!r}")
    unknown = [m for m in methods if m not in vendor.delivery]
    if unknown:
        raise SettingsError(f"[delivery] methods {unknown} are not offered for vendor {vendor.key!r} "
                            f"(available: {', '.join(vendor.delivery)})")
    # Vendor order, no repeats: the post-slice buttons follow it.
    data["delivery"]["methods"] = [m for m in vendor.delivery if m in methods]


def _validate_zmod_delivery_format(data, model):
    """[printer] zmod_delivery_format (#564): the ZMod family's print-file format choice.

    "gcode" is today's plain .gcode delivery, "3mf" always delivers the sliced
    .gcode.3mf package, and "auto" (the Flashforge vendor default) delivers
    3MF only when the printer reports ZMod 1.7.5+ at print time. The key is
    meaningless on other vendors — their formats are their own profiles' —
    so, like the [bambu] LAN keys, setting it there is refused, not ignored.
    """
    value = data["printer"].get("zmod_delivery_format")
    if value is None:
        return
    if model.vendor.key != "flashforge":
        raise SettingsError("[printer] zmod_delivery_format only applies to Flashforge/ZMod printers")
    if value not in ("gcode", "3mf", "auto"):
        raise SettingsError(f"[printer] zmod_delivery_format must be \"gcode\", \"3mf\" or \"auto\", got {value!r}")


def _validate_forgex_timelapse(data, model):
    """[printer] forgex_timelapse (#1506): "printer" or "off", Forge-X only when not the default."""
    from .printers.flashforge_forgex import start_contract
    try:
        value = start_contract.timelapse_choice(data["printer"])
    except ValueError as error:
        raise SettingsError(str(error)) from None
    if value != "printer" and model.vendor.key != "flashforge_forgex":
        raise SettingsError("[printer] forgex_timelapse only applies to Flashforge printers on Forge-X firmware")


def _validate_pause_prompt(data, model):
    """[printer] pause_prompt (helixscreen#2130): also show Print Handy's pause reason as a
    Klipper action:prompt dialog, for screens that never show the display message.

    True or false, off by default. It is a Klipper prompt, so turning it on for a
    printer that is not on Moonraker is refused, not ignored.
    """
    value = data["printer"].get("pause_prompt")
    if value is None:
        return
    if not isinstance(value, bool):
        raise SettingsError(f"[printer] pause_prompt must be true or false, got {value!r}")
    if value and model.vendor.connection != "moonraker":
        raise SettingsError("[printer] pause_prompt only applies to Klipper printers on Moonraker")


def _validate_opencreator_overrides(data, model):
    """[printer] opencreator_* (#1490 tranche 5): per-print C5_PRINT_START overrides.

    Each switch is "printer" (send nothing), "on" or "off"; the build plate
    check is "printer" or "off". They mean nothing on other firmware, so setting one
    there is refused, not ignored, like zmod_delivery_format.
    """
    from .printers.flashforge_opencreator import start_contract
    printer = data["printer"]
    try:
        start_contract.override_params(printer)
    except ValueError as error:
        raise SettingsError(str(error)) from None
    # A value at its default ("printer") asks for nothing, so it is accepted
    # anywhere: the config page submits hidden fields too, and a default must
    # not fail another printer.
    keys = [k for k in (*start_contract.OVERRIDE_SETTINGS, start_contract.BUILDPLATE_SETTING)
            if printer.get(k) not in (None, "printer")]
    if not keys:
        return
    if model.vendor.key != "flashforge_opencreator":
        raise SettingsError(f"[printer] {keys[0]} only applies to Flashforge printers on OpenCreator firmware")


def _validate_bambu_lan(data, model):
    """[bambu] LAN keys (#187 stage b): host and serial together, Bambu models only; start_confirm_s (#271).

    The access code itself is never a setting: [bambu] lan_access_code_env names the environment
    variable that holds it, the same indirection as [discord] token_env and [llm] api_key_env.
    """
    bambu = data.setdefault("bambu", {})
    host = str(bambu.setdefault("lan_host", "") or "").strip()
    serial = str(bambu.setdefault("lan_serial", "") or "").strip().upper()
    env_name = str(bambu.setdefault("lan_access_code_env", "BAMBU_LAN_PASSWORD") or "BAMBU_LAN_PASSWORD")
    if (host or serial) and model.vendor.key != "bambulab":
        raise SettingsError("[bambu] lan_host and lan_serial only apply to Bambu Lab printers")
    if bool(host) != bool(serial):
        raise SettingsError("[bambu] lan_host and lan_serial must be set together (the printer's LAN address "
                            "and the serial number printed on it and shown in Settings > WLAN)")
    if host and not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        raise SettingsError(f"[bambu] lan_host must be a plain IP address or hostname without scheme or port, got {host!r}")
    if serial and not re.fullmatch(r"[A-Z0-9]+", serial):
        raise SettingsError(f"[bambu] lan_serial must be the printer's alphanumeric serial number, got {serial!r}")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        raise SettingsError(f"[bambu] lan_access_code_env must be an environment variable name, got {env_name!r}")
    bambu["lan_host"], bambu["lan_serial"], bambu["lan_access_code_env"] = host, serial, env_name
    # How long a LAN print start is polled for the printer to report the file (#271). Whole seconds,
    # 1-300: the bot gives the whole print-now child 420 s including the upload, so the window
    # must leave room for a large package.
    bambu.setdefault("start_confirm_s", 90)
    window = _positive(data, "bambu", "start_confirm_s", int)
    if window > 300:
        raise SettingsError(f"[bambu] start_confirm_s must be at most 300 seconds, got {window!r}")
    bambu["start_confirm_s"] = window


def _validate_stock_lan(data, model):
    """[flashforge_stock] host: a plain IP or hostname, and only on the stock model.

    The serial and check code are never settings: serial_env and check_code_env
    name the environment variables that hold them (#2036), so two stock printers
    can carry their own pair. The defaults are AD5X_SERIAL and AD5X_CHECK_CODE,
    the names the ZMod /detail reader uses.
    """
    section = data.setdefault("flashforge_stock", {})
    host = str(section.setdefault("host", "") or "").strip()
    if host and model.vendor.key != "flashforge_stock":
        raise SettingsError("[flashforge_stock] host only applies to the stock Flashforge printer")
    if host and not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        raise SettingsError(f"[flashforge_stock] host must be a plain IP address or hostname without scheme or port, got {host!r}")
    section["host"] = host
    for key, default in (("serial_env", "AD5X_SERIAL"), ("check_code_env", "AD5X_CHECK_CODE")):
        env_name = str(section.get(key) or default)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
            raise SettingsError(f"[flashforge_stock] {key} must be an environment variable name, got {env_name!r}")
        section[key] = env_name


def _validate_octoprint_key_env(services):
    """[services] octoprint_api_key_env (#2036): the environment variable holding this
    printer's OctoPrint API key. Unset means the shared OCTOPRINT_API_KEY, and the key
    stays absent like octoprint_url, so a legacy [services] view is unchanged."""
    env_name = str(services.get("octoprint_api_key_env") or "")
    if not env_name:
        services.pop("octoprint_api_key_env", None)
        return
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        raise SettingsError(f"[services] octoprint_api_key_env must be an environment variable name, got {env_name!r}")
    services["octoprint_api_key_env"] = env_name


def _validate_prusa_link(data, model):
    """[prusa] PrusaLink keys (#242): a plain host, Prusa models only.

    The API key itself is never a setting: [prusa] api_key_env names the environment variable
    that holds it, the same indirection as [bambu] lan_access_code_env.
    """
    prusa = data.setdefault("prusa", {})
    host = str(prusa.setdefault("link_host", "") or "").strip()
    env_name = str(prusa.setdefault("api_key_env", "PRUSA_LINK_API_KEY") or "PRUSA_LINK_API_KEY")
    if host and model.vendor.key != "prusa":
        raise SettingsError("[prusa] link_host only applies to Prusa printers")
    if host and not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        raise SettingsError(f"[prusa] link_host must be a plain IP address or hostname without scheme or port, got {host!r}")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        raise SettingsError(f"[prusa] api_key_env must be an environment variable name, got {env_name!r}")
    prusa["link_host"], prusa["api_key_env"] = host, env_name


def _validate_elegoo_sdcp(data, model):
    """[elegoo_sdcp] host (#243): a plain host, Elegoo SDCP models only. SDCP has no
    credentials at all, so there is no secret to indirect through the environment."""
    section = data.setdefault("elegoo_sdcp", {})
    host = str(section.setdefault("host", "") or "").strip()
    if host and model.vendor.key != "elegoo_sdcp":
        raise SettingsError("[elegoo_sdcp] host only applies to Elegoo SDCP printers (the Centauri line)")
    if host and not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        raise SettingsError(f"[elegoo_sdcp] host must be a plain IP address or hostname without scheme or port, got {host!r}")
    section["host"] = host


def _check_service_urls(services):
    for key, value in services.items():
        if key.endswith("_url") and value and not value.startswith(("ws://", "wss://") if key == "moonraker_ws_url" else ("http://", "https://")):
            raise SettingsError(f"[services] {key} must be a URL, got {value!r}")


def _check_connection_urls(services, model):
    if model.vendor.connection in ("offline", "bambulab_lan", "flashforge_stock", "prusalink", "elegoo_sdcp") and (services["moonraker_url"] or services.get("octoprint_url")):
        # The listener, /print-stop and /print-resume would otherwise act on whatever answers at that URL.
        raise SettingsError(f"[services] moonraker_url and octoprint_url must be empty for model {model.key!r}: "
                            "Print Handy has no Moonraker or OctoPrint connection to it")


def _derive_service_urls(services):
    if services["moonraker_url"]:
        base = services["moonraker_url"].rstrip("/")
        host = base.split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[0]
        services["moonraker_ws_url"] = services["moonraker_ws_url"] or base.replace("http", "ws", 1) + "/websocket"
        services["camera_snapshot_url"] = services["camera_snapshot_url"] or f"http://{host}/webcam/?action=snapshot"


# ---------------------------------------------------------------------------
# [[printers]]: the multi-printer roster (#257 Stage 2a, #333).
#
# A config file may declare its printers as a list of entries instead of the
# legacy singleton sections. Loading resolves the roster AND keeps the legacy
# singleton view (data["printer"], the [services] URLs, the vendor sections)
# populated from the first entry, so every existing consumer sees exactly what
# it sees today; with no [[printers]] in the file, validate() synthesises a
# one-entry roster from the legacy sections. Migration is in memory only —
# config files are never rewritten by loading. Design:
# docs/MULTI-PRINTER-DESIGN.md §2.1.


def _printer_id_slug(name):
    """The synthesised entry id for a legacy config: slug of [printer] name, else "printer"."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").lower()).strip("-_")
    return slug or "printer"


def _check_roster(raw):
    """Shape-check a [[printers]] list from a config file; return entry stubs.

    A stub carries only the keys the file actually set (chat_id normalised to
    a string, model resolved to its full registry key). _project_entry folds
    the first stub into the legacy sections; _validate_entry checks the rest.
    Every refusal names the entry.
    """
    if not isinstance(raw, list):
        raise SettingsError("[printers] must be a list of printer entries "
                            "(use a list under printers: in YAML)")
    if not raw:
        raise SettingsError("[printers] must name at least one printer")
    stubs, seen = [], set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise SettingsError(f"[printers] entry {index + 1} must be a table of keys, got {entry!r}")
        pid = entry.get("id")
        label = f"[printers] entry {pid!r}" if isinstance(pid, str) and pid else f"[printers] entry {index + 1}"
        unknown = sorted(set(entry) - PRINTER_ENTRY_KEYS)
        if unknown:
            raise SettingsError(f"{label}: unknown key(s) {', '.join(unknown)} "
                                f"(entry keys: {', '.join(sorted(PRINTER_ENTRY_KEYS))})")
        if not isinstance(pid, str) or not PRINTER_ID.fullmatch(pid):
            raise SettingsError(f"[printers] entry {index + 1}: id is required and must be a slug "
                                f"(a-z, 0-9, '-' and '_', starting with a letter or digit), got {pid!r}")
        if pid in seen:
            raise SettingsError(f"[printers] duplicate printer id {pid!r}")
        seen.add(pid)
        if "model" not in entry:
            raise SettingsError(f"[printers] entry {pid!r}: model is required")
        stub = {"id": pid, "model": _model_key(entry["model"])}
        model = printer_registry.MODELS[stub["model"]]
        if entry.get("host") and model.vendor.key not in ("elegoo_sdcp", "flashforge_stock"):
            raise SettingsError(f"[printers] entry {pid!r}: host only applies to Elegoo SDCP and stock "
                                "Flashforge printers (it is the [elegoo_sdcp] / [flashforge_stock] host)")
        for key, value in entry.items():
            if key in ("id", "model"):
                continue
            if key == "chat_id":
                if isinstance(value, bool) or not isinstance(value, (str, int)):
                    raise SettingsError(f"[printers] entry {pid!r}: chat_id must be a channel ID, got {value!r}")
                stub[key] = str(value)
            elif key == "bed_mm":
                if (not isinstance(value, (list, tuple)) or len(value) != 2
                        or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
                                   for v in value)):
                    raise SettingsError(f"[printers] entry {pid!r}: bed_mm must be two positive "
                                        f"numbers, got {value!r}")
                stub[key] = [float(v) for v in value]
            elif key == "max_print_height_mm":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
                    raise SettingsError(f"[printers] entry {pid!r}: max_print_height_mm must be a "
                                        f"positive number, got {value!r}")
                stub[key] = float(value)
            elif key in PRINTER_ENTRY_STR_KEYS:
                if not isinstance(value, str):
                    raise SettingsError(f"[printers] entry {pid!r}: {key} should be a string, "
                                        f"got {value!r}")
                stub[key] = value
            elif key in PRINTER_ENTRY_INT_KEYS:
                if isinstance(value, bool) or not isinstance(value, int):
                    raise SettingsError(f"[printers] entry {pid!r}: {key} should be a whole "
                                        f"number, got {value!r}")
                stub[key] = value
            elif key in PRINTER_ENTRY_FLOAT_KEYS:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or value <= 0:
                    raise SettingsError(f"[printers] entry {pid!r}: {key} must be a positive "
                                        f"number, got {value!r}")
                stub[key] = float(value)
            elif key == "accessories":
                stub[key] = _check_accessories(value, model, f"[printers] entry {pid!r} accessories")
            elif key == "plate_temps":
                stub[key] = _validate_plate_temps(value, f"[printers] entry {pid!r}: plate_temps")
            elif key == "material_temps":
                stub[key] = _validate_entry_material_temps(value, f"[printers] entry {pid!r}: material_temps")
            elif key == "toolheads":
                if not isinstance(value, list):
                    raise SettingsError(f"[printers] entry {pid!r}: toolheads must be a list of tables, got {value!r}")
                stub[key] = copy.deepcopy(value)
            else:
                stub[key] = value
        stubs.append(stub)
    return stubs


# The entry key each connection's commands are addressed by.
_ADDRESS_KEYS = {"moonraker": "moonraker_url", "octoprint": "octoprint_url", "bambulab_lan": "lan_host",
                 "prusalink": "link_host", "elegoo_sdcp": "host", "flashforge_stock": "host"}


def printer_destination(entry):
    """Where a roster entry's commands go, as a comparable value; None when it names no usable address.

    Two entries with one destination are one machine under two ids, with two launch
    leases and two hardware records. The connection is part of the value, because one
    host can serve an OctoPrint printer and a Moonraker printer. The URL scheme is not:
    one host and port is one listener, whichever scheme an entry names (without a port,
    http and https already differ as 80 and 443). Names are compared as written: a host name and its IP address do not match.
    """
    try:
        connection = printer_registry.MODELS[_model_key(entry.get("model"))].vendor.connection
        address = str(entry.get(_ADDRESS_KEYS.get(connection)) or "").strip()
        if not address:
            return None
        parts = urlsplit(address if "://" in address else "//" + address)
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
        return (connection, (parts.hostname or "").rstrip("."), port, parts.path.rstrip("/"))
    except (SettingsError, ValueError):
        return None  # an unknown model or malformed address is the loader's refusal to word


def shared_destination(entry, entries):
    """The id of another entry that already uses ``entry``'s address, or None."""
    wanted = printer_destination(entry)
    if wanted is None:
        return None
    return next((other["id"] for other in entries if isinstance(other, dict) and other.get("id")
                 and other["id"] != entry.get("id") and printer_destination(other) == wanted), None)


def _check_accessories(raw, model, label):
    """Validate one printer's accessories list (#1198) against its model; return it.

    ``label`` names where the list was written ("[printers] entry 'x'" or the
    single-printer "[accessories]"). Every refusal from the accessories
    registry (an unknown or misspelled accessory or entry key, the same
    accessory twice, a host whose connection or adapter the accessory does
    not attach to, a bad INDX tool record) surfaces as a SettingsError
    naming that place; nothing is silently dropped.
    """
    from .printers import accessories as _accessories
    try:
        return _accessories.check_entries(raw, model)
    except ValueError as exc:
        raise SettingsError(f"{label}: {exc}") from None


def _validate_plate_temps(raw, label):
    """Validate a per-printer plate_temps table: {MATERIAL_FAMILY: temp_c}."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SettingsError(f"{label} must be a mapping of material names to bed temperatures in °C, got {raw!r}")
    from .core.printer_state import material_family
    cleaned = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise SettingsError(f"{label}: material key must be a non-empty string, got {key!r}")
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(float(value)) or not 0 < float(value) <= 300):
            raise SettingsError(f"{label}.{key} must be between 1 and 300 °C, got {value!r}")
        family = material_family(key) or key.strip().upper()
        fval = float(value)
        cleaned[family] = int(fval) if fval.is_integer() else fval
    return cleaned


def _validate_entry_material_temps(raw, label):
    """Validate a per-entry material_temps override: {FAMILY: {nozzle?, bed?}}."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise SettingsError(f"{label} must be a mapping of material families to temperature tables, got {raw!r}")
    cleaned = {}
    for family_key, profile in raw.items():
        if not isinstance(family_key, str) or not family_key.strip():
            raise SettingsError(f"{label}: material key must be a non-empty string, got {family_key!r}")
        family = family_key.strip().upper()
        if not isinstance(profile, dict) or not profile or not set(profile).issubset({"nozzle", "bed"}):
            raise SettingsError(f"{label}.{family} must be a non-empty table with nozzle and/or bed")
        entry_profile = {}
        for tkey, value in profile.items():
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(float(value)) or not 0 < float(value) <= 300):
                raise SettingsError(f"{label}.{family}.{tkey} must be between 1 and 300 °C, got {value!r}")
            fval = float(value)
            entry_profile[tkey] = int(fval) if fval.is_integer() else fval
        cleaned[family] = entry_profile
    return cleaned


def _merge_material_temps(base, override):
    """Deep-merge per-material {nozzle, bed} overrides onto the install-wide base."""
    merged = copy.deepcopy(base)
    for family, profile in (override or {}).items():
        if isinstance(profile, dict):
            target = merged.setdefault(family, {})
            if isinstance(target, dict):
                target.update(copy.deepcopy(profile))
            else:
                merged[family] = copy.deepcopy(profile)
    return merged


def _match_nozzle_size(raw, model, label):
    """Match a nozzle diameter to model.supported_nozzle_sizes within 0.01 mm."""
    if (isinstance(raw, bool) or not isinstance(raw, (int, float))
            or not math.isfinite(float(raw)) or float(raw) <= 0):
        raise SettingsError(f"{label} must be a positive number, got {raw!r}")
    dia = float(raw)
    matched = next((float(s) for s in model.supported_nozzle_sizes if abs(float(s) - dia) < 0.01), None)
    if matched is None:
        supported = ", ".join(f"{s:g}" for s in sorted(model.supported_nozzle_sizes))
        raise SettingsError(f"{label} {dia:g} is not supported by model {model.key!r} (supported: {supported})")
    return matched


def _validate_toolheads(raw, model, tool_count, label):
    """Validate optional per-toolhead nozzle list for multi-tool printers."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise SettingsError(f"{label} must be a list of toolhead tables, got {raw!r}")
    if not raw:
        return []
    if model.color_system != "multi_tool" and (tool_count or 1) <= 1:
        raise SettingsError(f"{label}: per-toolhead nozzles apply only to multi-tool models ({model.key!r} is single tool)")
    limit = int(tool_count or 1)
    if len(raw) > limit:
        raise SettingsError(f"{label}: has {len(raw)} entries but tool_count is {limit}")
    from .core.nozzle import NozzleError, normalize_nozzle_type
    cleaned = []
    for index, item in enumerate(raw):
        item_label = f"{label}[{index}]"
        if not isinstance(item, dict):
            raise SettingsError(f"{item_label} must be a table, got {item!r}")
        unknown = sorted(set(item) - {"nozzle_type", "nozzle_diameter_mm"})
        if unknown:
            raise SettingsError(f"{item_label}: unknown key(s) {', '.join(unknown)} (allowed: nozzle_type, nozzle_diameter_mm)")
        row = {}
        if "nozzle_type" in item and item["nozzle_type"] is not None:
            raw_type = item["nozzle_type"]
            try:
                norm_type = normalize_nozzle_type(raw_type, model=model)
            except NozzleError as exc:
                raise SettingsError(f"{item_label}.nozzle_type: {exc}") from None
            if norm_type not in model.supported_nozzle_types:
                supported_types = ", ".join(sorted(model.supported_nozzle_types))
                raise SettingsError(f"{item_label}.nozzle_type {raw_type!r} is not supported by model {model.key!r} (supported: {supported_types})")
            row["nozzle_type"] = norm_type
        if "nozzle_diameter_mm" in item and item["nozzle_diameter_mm"] is not None:
            row["nozzle_diameter_mm"] = _match_nozzle_size(
                item["nozzle_diameter_mm"], model, f"{item_label}.nozzle_diameter_mm")
        cleaned.append(row)
    return cleaned


def _normalize_geometry(printer, label="[printer]"):
    """Check the shape of bed_mm and max_print_height_mm and store them as floats."""
    bed = printer.get("bed_mm")
    if bed is not None:
        if (not isinstance(bed, (list, tuple)) or len(bed) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                           and math.isfinite(float(v)) and float(v) > 0 for v in bed)):
            raise SettingsError(f"{label} bed_mm must be two positive numbers, got {bed!r}")
        printer["bed_mm"] = [float(v) for v in bed]
    height = printer.get("max_print_height_mm")
    if height is not None:
        if (isinstance(height, bool) or not isinstance(height, (int, float))
                or not math.isfinite(float(height)) or float(height) <= 0):
            raise SettingsError(f"{label} max_print_height_mm must be a positive number, got {height!r}")
        printer["max_print_height_mm"] = float(height)


def geometry_limit_problems(printer, model):
    """How a bed_mm / max_print_height_mm pair exceeds what ``model`` itself can reach; [] when it does not.

    A named model's own bed and height are what its steppers and slicer profile allow, so a larger
    value is a problem for anything that writes one (the Web UI printer editor refuses it) or applies
    one to the slicer's printable area. The loader still accepts it, as it always has: a settings
    file that loaded before keeps loading, and ``doctor`` reports the drift from the template.
    The generic models have no geometry of their own to exceed.
    """
    if model is None or model.key in GENERIC_GEOMETRY_MODELS:
        return []
    model_printer = model.defaults().get("printer") or {}
    problems = []
    bed, model_bed = printer.get("bed_mm"), model_printer.get("bed_mm")
    if (isinstance(bed, (list, tuple)) and len(bed) == 2
            and isinstance(model_bed, (list, tuple)) and len(model_bed) == 2):
        bx, by = float(bed[0]), float(bed[1])
        mx, my = float(model_bed[0]), float(model_bed[1])
        if bx > mx or by > my:
            problems.append(f"bed_mm [{bx:g}, {by:g}] exceeds model {model.key!r} limit [{mx:g}, {my:g}]")
    height, model_height = printer.get("max_print_height_mm"), model_printer.get("max_print_height_mm")
    if (isinstance(height, (int, float)) and not isinstance(height, bool)
            and isinstance(model_height, (int, float))):
        if float(height) > float(model_height):
            problems.append(f"max_print_height_mm {float(height):g} exceeds model {model.key!r} "
                            f"limit {float(model_height):g}")
    return problems


def _effective_tool_count(data, model):
    """Tool count including any fitted multi-tool accessory (for validating toolheads)."""
    printer = data.get("printer") or {}
    count = int(printer.get("tool_count") or 1)
    for acc in data.get("accessories") or ():
        if isinstance(acc, dict) and isinstance(acc.get("tool_count"), int):
            count = max(count, acc["tool_count"])
    if count == 1 and model.color_system == "multi_tool":
        count = int((model.defaults().get("printer") or {}).get("tool_count") or 1)
    return count


def _project_entry(data, stub):
    """Fold the default (first) roster entry into the legacy singleton sections.

    After this, validate()'s existing checks run on the entry exactly as they
    run on a legacy config, and every legacy consumer reads the entry's values.
    Connection keys the entry does not set are cleared in the vendor sections
    (not left at a value inherited from elsewhere); the vendor validators
    re-apply their own scalar defaults.
    """
    model = printer_registry.MODELS[stub["model"]]
    printer = data.setdefault("printer", {})
    printer["model"], printer["vendor"] = stub["model"], model.vendor.key
    # This printer's own accessories (#1198), already validated against its
    # model; a view never carries another printer's accessories.
    data["accessories"] = copy.deepcopy(stub.get("accessories") or [])
    if "name" in stub:
        printer["name"] = stub["name"]
    # nozzle_type / tool_count are [printer] overrides: set only when the entry sets them. The
    # defaults base is built from this entry's model (see load()), so a value already there is
    # that model's own default — the same value a legacy config for the model resolves to.
    for key in ("nozzle_type", "nozzle_diameter_mm", "tool_count", "build_plate", "plate_temps", "toolheads"):
        if key in stub:
            printer[key] = copy.deepcopy(stub[key])
    # Geometry overrides likewise: the entry's measured build volume replaces
    # the model default in this printer's view only (P1-83).
    for key in PRINTER_ENTRY_GEOMETRY_KEYS:
        if key in stub:
            printer[key] = copy.deepcopy(stub[key])
    if stub.get("material_temps"):
        data["material_temps"] = _merge_material_temps(data.get("material_temps") or {}, stub["material_temps"])
    services = data.setdefault("services", {})
    for key in ("moonraker_url", "moonraker_ws_url", "camera_snapshot_url"):
        services[key] = stub.get(key, "")
    # octoprint_url is an optional key, absent from the defaults tree: the legacy view only
    # carries it when it is set, so the projection must not invent it for an entry without one.
    for key in ("octoprint_url", "octoprint_api_key_env"):
        if key in stub:
            services[key] = stub[key]
        else:
            services.pop(key, None)
    bambu = data.setdefault("bambu", {})
    bambu["lan_host"], bambu["lan_serial"] = stub.get("lan_host", ""), stub.get("lan_serial", "")
    for key in ("lan_access_code_env", "start_confirm_s"):
        if key in stub:
            bambu[key] = stub[key]
        else:
            bambu.pop(key, None)
    prusa = data.setdefault("prusa", {})
    prusa["link_host"] = stub.get("link_host", "")
    if "api_key_env" in stub:
        prusa["api_key_env"] = stub["api_key_env"]
    else:
        prusa.pop("api_key_env", None)
    host = stub.get("host", "")
    data.setdefault("elegoo_sdcp", {})["host"] = host if model.vendor.key == "elegoo_sdcp" else ""
    stock = data.setdefault("flashforge_stock", {})
    stock["host"] = host if model.vendor.key == "flashforge_stock" else ""
    for key in ("serial_env", "check_code_env"):
        if key in stub:
            stock[key] = stub[key]
        else:
            stock.pop(key, None)
    # Per-printer Spoolman (#1536): Spoolman stays the one shared inventory
    # unless this entry names its own (outside) instance; the entry's
    # accounting choice projects into [spool] accounting the same way.
    if stub.get("spoolman_url"):
        services["spoolman_url"] = stub["spoolman_url"]
    if stub.get("spoolman_accounting"):
        data.setdefault("spool", {})["accounting"] = stub["spoolman_accounting"]


def _capture_entry(data, stub):
    """The resolved roster entry for a fully validated settings-shaped view.

    `data` is the real settings for the default entry (or a legacy config's
    one synthesised entry, stub=None) and a scratch view for the rest; either
    way the per-printer values are read back out of the normalised legacy
    sections, so the entry and the legacy view can never disagree.
    """
    model = printer_registry.MODELS[data["printer"]["model"]]
    printer, services = data["printer"], data["services"]
    bambu, prusa = data.get("bambu", {}), data.get("prusa", {})
    stock = data.get("flashforge_stock", {})
    if model.vendor.key == "elegoo_sdcp":
        host = data.get("elegoo_sdcp", {}).get("host", "")
    elif model.vendor.key == "flashforge_stock":
        host = data.get("flashforge_stock", {}).get("host", "")
    else:
        host = ""
    entry = {
        "id": stub["id"] if stub else _printer_id_slug(printer.get("name")),
        "model": data["printer"]["model"],
        "name": printer.get("name") or model.label,
        "chat_id": stub.get("chat_id", "") if stub else "",
        "moonraker_url": services.get("moonraker_url", ""),
        "moonraker_ws_url": services.get("moonraker_ws_url", ""),
        "octoprint_url": services.get("octoprint_url", ""),
        "octoprint_api_key_env": services.get("octoprint_api_key_env") or "OCTOPRINT_API_KEY",
        "camera_snapshot_url": services.get("camera_snapshot_url", ""),
        "lan_host": bambu.get("lan_host", ""),
        "lan_serial": bambu.get("lan_serial", ""),
        "lan_access_code_env": bambu.get("lan_access_code_env", "BAMBU_LAN_PASSWORD"),
        "start_confirm_s": bambu.get("start_confirm_s", 90),
        "link_host": prusa.get("link_host", ""),
        "api_key_env": prusa.get("api_key_env", "PRUSA_LINK_API_KEY"),
        "host": host,
        "serial_env": stock.get("serial_env", "AD5X_SERIAL"),
        "check_code_env": stock.get("check_code_env", "AD5X_CHECK_CODE"),
        "spoolman_url": services.get("spoolman_url", ""),
        "spoolman_accounting": str((data.get("spool") or {}).get("accounting") or "").strip().lower(),
    }
    for key in ("nozzle_type", "nozzle_diameter_mm", "tool_count", "build_plate", "plate_temps", "toolheads"):
        if key in printer and printer[key] is not None:
            entry[key] = copy.deepcopy(printer[key])
    for key in PRINTER_ENTRY_GEOMETRY_KEYS:
        if key in printer:
            entry[key] = copy.deepcopy(printer[key])
    if stub and stub.get("material_temps"):
        entry["material_temps"] = copy.deepcopy(stub["material_temps"])
    if data.get("accessories"):
        entry["accessories"] = copy.deepcopy(data["accessories"])
    return entry


def _entry_default_name(model):
    """An entry's display name when the file does not set one: the name the model's own
    defaults give [printer] (the same string a legacy config for that model resolves to),
    falling back to the registry label."""
    return (model.defaults().get("printer") or {}).get("name") or model.label


def _normalize_build_plate(printer):
    """[printer] build_plate (#1788 phase C): one of build_plate.PLATES or its aliases, or unset."""
    if printer.get("build_plate") is None:
        return
    from .core.build_plate import BuildPlateError, normalize
    try:
        printer["build_plate"] = normalize(printer["build_plate"])
    except BuildPlateError as exc:
        raise SettingsError(f"[printer] build_plate: {exc}") from None


def _validate_entry_overrides(scratch, model):
    """An entry's hardware overrides, checked as [printer]'s are in validate()."""
    printer = scratch["printer"]
    if "nozzle_diameter_mm" in printer and printer["nozzle_diameter_mm"] is not None:
        printer["nozzle_diameter_mm"] = _match_nozzle_size(
            printer["nozzle_diameter_mm"], model, "[printer] nozzle_diameter_mm")
    nozzle_type = printer.get("nozzle_type")
    if nozzle_type is not None:
        from .core.nozzle import NozzleError, normalize_nozzle_type
        try:
            norm_type = normalize_nozzle_type(nozzle_type, model=model, config=scratch)
        except NozzleError as exc:
            raise SettingsError(f"[printer] nozzle_type: {exc}") from None
        if norm_type not in model.supported_nozzle_types:
            supported_types = ", ".join(sorted(model.supported_nozzle_types))
            raise SettingsError(f"[printer] nozzle_type {nozzle_type!r} is not supported by model {model.key!r} (supported: {supported_types})")
        printer["nozzle_type"] = norm_type
    _normalize_build_plate(printer)
    if printer.get("plate_temps") is not None:
        printer["plate_temps"] = _validate_plate_temps(printer["plate_temps"], "[printer] plate_temps")
    _normalize_geometry(printer, "[printer]")
    if "tool_count" in printer:
        printer["tool_count"] = _positive(scratch, "printer", "tool_count", int)
        if printer["tool_count"] != 1 and model.color_system != "multi_tool":
            raise SettingsError(f"[printer] tool_count must be 1 for model {model.key!r} (single tool)")
    if printer.get("toolheads") is not None:
        printer["toolheads"] = _validate_toolheads(
            printer["toolheads"], model, _effective_tool_count(scratch, model), "[printer] toolheads")


def _validate_entry(stub):
    """Validate one non-default [[printers]] entry against its own model.

    The entry is rebuilt as a scratch view shaped like today's singleton
    sections, so the existing vendor validators (which already take a model)
    check it unchanged; the normalised entry is captured back out of the
    scratch view, exactly as the default entry is captured from the real one.
    """
    model = printer_registry.MODELS[stub["model"]]
    scratch = {
        "printer": {"model": stub["model"], "vendor": model.vendor.key,
                    "name": stub.get("name") or _entry_default_name(model)},
        "services": {key: stub.get(key, "") for key in
                     ("moonraker_url", "moonraker_ws_url", "octoprint_url", "camera_snapshot_url",
                      "spoolman_url")},
        "spool": {"accounting": stub.get("spoolman_accounting") or ""},
        "bambu": {"lan_host": stub.get("lan_host", ""), "lan_serial": stub.get("lan_serial", "")},
        "prusa": {"link_host": stub.get("link_host", "")},
        "elegoo_sdcp": {"host": stub.get("host", "") if model.vendor.key == "elegoo_sdcp" else ""},
        "flashforge_stock": {"host": stub.get("host", "") if model.vendor.key == "flashforge_stock" else ""},
        "accessories": stub.get("accessories") or [],
    }
    for key in ("lan_access_code_env", "start_confirm_s"):
        if key in stub:
            scratch["bambu"][key] = stub[key]
    if "api_key_env" in stub:
        scratch["prusa"]["api_key_env"] = stub["api_key_env"]
    if "octoprint_api_key_env" in stub:
        scratch["services"]["octoprint_api_key_env"] = stub["octoprint_api_key_env"]
    for key in ("serial_env", "check_code_env"):
        if key in stub:
            scratch["flashforge_stock"][key] = stub[key]
    # Seed the scratch printer from the model's own defaults before the
    # stub's explicit values: the default entry gets nozzle_type /
    # tool_count from the defaults merge in load(), and a non-default
    # entry must resolve the same way or its consumers see a thinner
    # printer than the model describes.
    model_printer = model.defaults().get("printer") or {}
    for key in ("nozzle_type", "nozzle_diameter_mm", "tool_count", "build_plate", "plate_temps", "toolheads"):
        if key in model_printer:
            scratch["printer"][key] = copy.deepcopy(model_printer[key])
        if key in stub:
            scratch["printer"][key] = copy.deepcopy(stub[key])
    for key in PRINTER_ENTRY_GEOMETRY_KEYS:
        if key in stub:
            scratch["printer"][key] = copy.deepcopy(stub[key])
    try:
        _check_service_urls(scratch["services"])
        accounting = str(stub.get("spoolman_accounting") or "").strip().lower()
        if accounting not in SPOOL_ACCOUNTING_VALUES:
            raise SettingsError(f"spoolman_accounting must be one of auto, print_handy or printer, "
                                f"got {stub.get('spoolman_accounting')!r}")
        _check_connection_urls(scratch["services"], model)
        _validate_octoprint_key_env(scratch["services"])
        _validate_bambu_lan(scratch, model)
        _validate_stock_lan(scratch, model)
        _validate_prusa_link(scratch, model)
        _validate_elegoo_sdcp(scratch, model)
        _derive_service_urls(scratch["services"])
        _validate_entry_overrides(scratch, model)
    except SettingsError as exc:
        raise SettingsError(f"[printers] entry {stub['id']!r}: {exc}") from None
    return _capture_entry(scratch, stub)


def _check_chat_claims(data, entries):
    """Shared claims are legal (#536): two entries claiming the same chat make it a
    shared channel, where printer-bound handlers ask which printer instead of the
    channel deciding. There is nothing to refuse here; the claim model itself lives
    in print_handy.bot.routing (channel_claims / shared_channel_map). Kept as a
    named validation step so the roster pass reads the same either way."""


# Legacy per-printer locations a declared roster replaces, as environment names.
_MIXED_ENV_NAMES = ("PRINT_HANDY__PRINTER__MODEL", "PRINT_HANDY__PRINTER__NAME",
                    "PRINT_HANDY__PRINTER__VENDOR", "PRINT_HANDY__PRINTER__NOZZLE_TYPE",
                    "PRINT_HANDY__PRINTER__TOOL_COUNT", "PRINT_HANDY__SERVICES__MOONRAKER_URL",
                    "PRINT_HANDY__SERVICES__MOONRAKER_WS_URL", "PRINT_HANDY__SERVICES__OCTOPRINT_URL",
                    "PRINT_HANDY__SERVICES__CAMERA_SNAPSHOT_URL", "PRINT_HANDY__BAMBU__LAN_HOST",
                    "PRINT_HANDY__BAMBU__LAN_SERIAL", "PRINT_HANDY__BAMBU__START_CONFIRM_S",
                    "PRINT_HANDY__PRUSA__LINK_HOST", "PRINT_HANDY__ELEGOO_SDCP__HOST",
                    "PRINT_HANDY__FLASHFORGE_STOCK__HOST")
_MIXED_ENV_DEFAULTED = (("PRINT_HANDY__BAMBU__LAN_ACCESS_CODE_ENV", "BAMBU_LAN_PASSWORD"),
                        ("PRINT_HANDY__PRUSA__API_KEY_ENV", "PRUSA_LINK_API_KEY"),
                        ("PRINT_HANDY__SERVICES__OCTOPRINT_API_KEY_ENV", "OCTOPRINT_API_KEY"),
                        ("PRINT_HANDY__FLASHFORGE_STOCK__SERIAL_ENV", "AD5X_SERIAL"),
                        ("PRINT_HANDY__FLASHFORGE_STOCK__CHECK_CODE_ENV", "AD5X_CHECK_CODE"))


def _legacy_offenders(extra):
    """Legacy per-printer keys set in one settings mapping, as ``[section] key``."""
    def section(name):
        values = extra.get(name) if isinstance(extra, dict) else None
        return values if isinstance(values, dict) else {}

    offenders = []
    printer = section("printer")
    for key in ("model", "name", "vendor"):
        if printer.get(key):
            offenders.append(f"[printer] {key}")
    # [printer] nozzle_diameter_mm is not listed: a roster written before #2232 could not carry the
    # diameter on an entry, so a settings file may still set it here for its first printer.
    for key in ("nozzle_type", "tool_count", "build_plate", "plate_temps", "toolheads"):
        if printer.get(key) is not None:
            offenders.append(f"[printer] {key}")
    services = section("services")
    for key in ("moonraker_url", "moonraker_ws_url", "octoprint_url", "camera_snapshot_url"):
        if services.get(key):
            offenders.append(f"[services] {key}")
    if services.get("octoprint_api_key_env") not in (None, "", "OCTOPRINT_API_KEY"):
        offenders.append("[services] octoprint_api_key_env")
    bambu = section("bambu")
    for key in ("lan_host", "lan_serial"):
        if bambu.get(key):
            offenders.append(f"[bambu] {key}")
    if bambu.get("lan_access_code_env") not in (None, "", "BAMBU_LAN_PASSWORD"):
        offenders.append("[bambu] lan_access_code_env")
    if bambu.get("start_confirm_s") is not None:
        offenders.append("[bambu] start_confirm_s")
    prusa = section("prusa")
    if prusa.get("link_host"):
        offenders.append("[prusa] link_host")
    if prusa.get("api_key_env") not in (None, "", "PRUSA_LINK_API_KEY"):
        offenders.append("[prusa] api_key_env")
    if section("elegoo_sdcp").get("host"):
        offenders.append("[elegoo_sdcp] host")
    stock = section("flashforge_stock")
    if stock.get("host"):
        offenders.append("[flashforge_stock] host")
    for key, default in (("serial_env", "AD5X_SERIAL"), ("check_code_env", "AD5X_CHECK_CODE")):
        if stock.get(key) not in (None, "", default):
            offenders.append(f"[flashforge_stock] {key}")
    return offenders


def _env_legacy_offenders(environ):
    offenders = []
    for name in _MIXED_ENV_NAMES:
        if environ.get(name):
            offenders.append(f"${name}")
    for name, default in _MIXED_ENV_DEFAULTED:
        value = environ.get(name)
        if value and value != default:
            offenders.append(f"${name}")
    return offenders


def legacy_locations(extra, environ):
    """Return legacy file keys and environment names, never their values."""
    return _legacy_offenders(extra) + _env_legacy_offenders(environ or {})


def _same_path(left, right):
    """True when two settings paths are the same file. A missing path is not the same as anything."""
    if not left or not right:
        return False
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return os.path.abspath(left) == os.path.abspath(right)


def _check_mixed_shape(extra, environ, sources=None):
    """Refuse a config that declares [[printers]] AND sets legacy per-printer locations.

    Only the operator's own layers are checked — the settings file, the user
    settings file, and the environment. The shipped defaults tree
    (config/home.yaml) always carries legacy values; those are the base the
    roster replaces, not a second roster. The image's shipped docker config
    is the same kind of base when the roster comes from the operator's file.

    ``sources``, when given, is ``[(label, mapping), ...]`` so the refusal
    names the file each key was read from. Loading does not migrate keys.
    """
    offenders = []
    if sources is None:
        offenders.extend(_legacy_offenders(extra))
    else:
        for label, layer in sources:
            offenders.extend(f"{item} in {label}" for item in _legacy_offenders(layer))
    offenders.extend(_env_legacy_offenders(environ or {}))
    if offenders:
        raise SettingsError(
            "[[printers]] is declared, so the legacy per-printer settings are not used "
            "and are not moved for you. Delete them where they are set and put the values "
            "on the [[printers]] entry they belong to: " + ", ".join(offenders))


# [vision] watch_source (#455): which route judges the camera watchdog's
# frames. "auto" is today's precedence (the one AI endpoint, then the
# local detector when no endpoint route is configured);
# "endpoint" pins the watch to the endpoint routes and never consults the
# local detector; "local" pins the watch to the built-in local detector
# and never calls an endpoint. Label reads and roasts are not verdicts and
# never follow this setting.
WATCH_SOURCES = ("auto", "endpoint", "local")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
LOG_FORMATS = ("text", "json")
# [timelapse] mode (#246/#295): "rendered" keeps the printer-rendered
# moonraker-timelapse path, "container" is #246's in-container capture,
# "off" disables timelapses. An empty file value derives in validate():
# "rendered" when a Moonraker URL is configured, else "container" when
# in-container capture is enabled, else "off". The mode is resolved
# here; the gates that consume it live in print_handy.go2rtc
# (capture_active / rendered_active, 2.2.2): "off" vetoes both paths,
# "container" opens the capture gate and closes the rendered path, and
# "rendered" leaves the capture gate to capture_enabled exactly as
# before.
TIMELAPSE_MODES = ("rendered", "container", "off")
# [timelapse] capture_trigger (#246 stage 2): how in-container frame capture
# decides a frame is due. "interval" is the default (printer-agnostic);
# "layer" captures on Moonraker layer changes (moonraker-timelapse
# semantics); "both" fires on either. The owner's trigger preference on
# #246 is still open, so the trigger is a setting, not a hard-coded choice.
CAPTURE_TRIGGERS = ("interval", "layer", "both")
# [timelapse] capture_encoder (#246): the Stage 3 encode preference,
# validated now so Stage 3 needs no settings migration. Capture itself
# (Stage 2) never encodes; "auto" will probe in the order vaapi, nvenc,
# qsv and fall back to cpu.
CAPTURE_ENCODERS = ("auto", "vaapi", "nvenc", "qsv", "cpu")
# [timelapse] encoder (#314): which ffmpeg encoder the timelapse sizing
# shrink uses. "cpu" (libx264) is the default and always available; the
# hardware choices are live_stream's vendor names (#311) and need the
# GPU passed through to the container (docs/DOCKER.md). A hardware
# encode that fails falls back to CPU in the listener — it never fails
# a completion post.
TIMELAPSE_ENCODERS = ("cpu", "vaapi", "qsv", "nvenc")
# [services] camera_source (#294): which camera the still images come
# from. "auto" follows the printer vendor's rule; the explicit values pin
# one source; "none" turns camera images off. The pin is consumed by
# print_handy.go2rtc.resolve_source (the fan-out source selection), by
# the stills fetch in the Moonraker listener, and by the Bambu adapter's
# camera paths (2.2.2).
CAMERA_SOURCES = ("auto", "moonraker", "bambu", "go2rtc", "none")


def user_ids(value, section="discord", platform_label="Discord", key="allowed_user_ids"):
    """User IDs from a comma or space separated string. A non-numeric entry is an error."""
    ids = [part for part in re.split(r"[\s,]+", str(value or "").strip()) if part]
    for part in ids:
        if not part.isdigit():
            raise SettingsError(f"[{section}] {key} must be numeric {platform_label} user IDs, got {part!r}")
    return ids


def _validate_telegram(data):
    """The [telegram] section (#164 stage 2). Absent in an older config means the defaults.

    Telegram group and channel IDs are negative, so chat_id is a signed
    integer kept as a string; user IDs are positive integers. The token
    itself is never a setting: token_env names the environment variable
    holding it, the same indirection as [discord] token_env.
    """
    telegram = data.setdefault("telegram", {})
    telegram.setdefault("token_env", "TELEGRAM_BOT_TOKEN")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(telegram["token_env"])):
        raise SettingsError(f"[telegram] token_env must be an environment variable name, got {telegram['token_env']!r}")
    chat = str(telegram.setdefault("chat_id", "") or "").strip()
    if chat and not re.fullmatch(r"-?\d+", chat):
        raise SettingsError(f"[telegram] chat_id must be a numeric Telegram chat ID "
                            f"(group and channel IDs are negative), got {chat!r}")
    telegram["chat_id"] = chat
    user_ids(telegram.setdefault("allowed_user_ids", ""), "telegram", "Telegram")
    approvers = user_ids(telegram.setdefault("approval_user_id", ""), "telegram", "Telegram", key="approval_user_id")
    telegram["approval_user_id"] = ", ".join(approvers)
    telegram.setdefault("upload_max_bytes", 50_000_000)
    telegram["upload_max_bytes"] = _positive(data, "telegram", "upload_max_bytes", int)


def approver_ids(section):
    """Approval user IDs from a platform settings section (``approval_user_id``).

    The key keeps its single-user name so existing configs and environment
    overrides work unchanged, but it takes several IDs separated by commas
    or spaces. An empty or missing value is no approvers.
    """
    return [part for part in re.split(r"[\s,]+", str((section or {}).get("approval_user_id") or "").strip()) if part]


MATRIX_ID = r"@[A-Za-z0-9._=+/\-]+:[A-Za-z0-9.\-]+(?::[0-9]+)?"


def matrix_user_ids(value, section="matrix"):
    """Matrix user IDs from a comma or space separated string of full @user:server IDs."""
    ids = [part for part in re.split(r"[\s,]+", str(value or "").strip()) if part]
    for part in ids:
        if not re.fullmatch(MATRIX_ID, part):
            raise SettingsError(f"[{section}] allowed_user_ids must be full Matrix user IDs "
                                f"like '@name:matrix.org', got {part!r}")
    return ids


def _validate_matrix(data):
    """The [matrix] section (#164 stage 3). Absent in an older config means the defaults.

    Matrix user IDs are full ``@user:server`` IDs, not numbers, and a room ID
    starts with ``!``. The access token itself is never a setting:
    access_token_env names the environment variable holding it, the same
    indirection as [discord] token_env.
    """
    matrix = data.setdefault("matrix", {})
    url = str(matrix.setdefault("homeserver_url", "") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise SettingsError(f"[matrix] homeserver_url must be an http(s) URL, got {url!r}")
    matrix["homeserver_url"] = url
    matrix.setdefault("access_token_env", "MATRIX_ACCESS_TOKEN")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(matrix["access_token_env"])):
        raise SettingsError(f"[matrix] access_token_env must be an environment variable name, "
                            f"got {matrix['access_token_env']!r}")
    room = str(matrix.setdefault("room_id", "") or "").strip()
    if room and not room.startswith("!"):
        raise SettingsError(f"[matrix] room_id must be a Matrix room ID starting with '!', got {room!r}")
    matrix["room_id"] = room
    matrix_user_ids(matrix.setdefault("allowed_user_ids", ""))
    approvers = [part for part in re.split(r"[\s,]+", str(matrix.setdefault("approval_user_id", "") or "").strip()) if part]
    for part in approvers:
        if not re.fullmatch(MATRIX_ID, part):
            raise SettingsError(f"[matrix] approval_user_id must be full Matrix user IDs like "
                                f"'@name:matrix.org', got {part!r}")
    matrix["approval_user_id"] = ", ".join(approvers)
    bot_user = str(matrix.setdefault("bot_user_id", "") or "").strip()
    if bot_user and not re.fullmatch(MATRIX_ID, bot_user):
        raise SettingsError(f"[matrix] bot_user_id must be a full Matrix user ID like "
                            f"'@name:matrix.org', got {bot_user!r}")
    matrix["bot_user_id"] = bot_user
    matrix.setdefault("upload_max_bytes", 50_000_000)
    matrix["upload_max_bytes"] = _positive(data, "matrix", "upload_max_bytes", int)


def trusted_proxy_networks(value):
    """``[webui] trusted_proxies`` as a tuple of ip_network objects.

    The value is a comma- or space-separated string (or a list) of IP
    addresses and CIDR networks; empty means no proxy is trusted.
    Raises ValueError naming the first entry that is not an address or
    a network."""
    import ipaddress
    if isinstance(value, (list, tuple)):
        items = [str(item) for item in value]
    else:
        items = str(value or "").replace(",", " ").split()
    networks = []
    for item in items:
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            raise ValueError(f"{item!r} is not an IP address or network") from None
    return tuple(networks)


def _validate_webui(data):
    """The [webui] section (#286). Absent in an older config means the defaults.

    The Web UI is on by default: ``enabled`` defaults to true on every
    install, bare-metal included. ``port`` 0 still means no port has
    been chosen yet (the same convention as [bot] health_port), and
    nothing listens until a port is chosen; ``host`` defaults to
    127.0.0.1, so a default bare-metal install serves only its own
    machine until the operator binds wider. The access token itself is
    never a setting: access_token_env names the environment variable
    holding it, the same indirection as [discord] token_env.
    """
    webui = data.setdefault("webui", {})
    enabled = webui.setdefault("enabled", True)
    if not isinstance(enabled, bool):
        raise SettingsError(f"[webui] enabled must be true or false, got {enabled!r}")
    host = str(webui.setdefault("host", "127.0.0.1") or "").strip()
    if not host:
        host = "127.0.0.1"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        raise SettingsError(f"[webui] host must be a plain IP address or hostname without scheme or port, got {host!r}")
    webui["host"] = host
    port = webui.setdefault("port", 0)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise SettingsError(f"[webui] port must be a port number from 0 to 65535, got {port!r}")
    env_name = str(webui.setdefault("access_token_env", "WEBUI_ACCESS_TOKEN") or "WEBUI_ACCESS_TOKEN")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        raise SettingsError(f"[webui] access_token_env must be an environment variable name, got {env_name!r}")
    webui["access_token_env"] = env_name
    # require_auth = false is the explicit opt-out for a trusted network:
    # the access token is then neither required nor checked, even on a
    # non-loopback bind. On by default; a missing key means true.
    require_auth = webui.setdefault("require_auth", True)
    if not isinstance(require_auth, bool):
        raise SettingsError(f"[webui] require_auth must be true or false, got {require_auth!r}")
    # controls_enabled (#708): the printer control routes (pause, resume,
    # cancel, target temperature) answer 403 and send nothing until this
    # is true. Off by default; a missing key means false.
    controls = webui.setdefault("controls_enabled", False)
    if not isinstance(controls, bool):
        raise SettingsError(f"[webui] controls_enabled must be true or false, got {controls!r}")
    # cookie_secure: marks the Web UI session cookie Secure so browsers only
    # transmit it over HTTPS. Off by default for plain-HTTP LAN access; set true
    # when exposing the Web UI through an HTTPS reverse proxy.
    cookie_secure = webui.setdefault("cookie_secure", False)
    if not isinstance(cookie_secure, bool):
        raise SettingsError(f"[webui] cookie_secure must be true or false, got {cookie_secure!r}")
    # chat_llm_enabled: the web chat page's stray-chat model switch, the
    # [discord] switch's twin. Off runs web chat as a pure bot — commands
    # and handlers still run, no [llm]/[agent] lane is called for web
    # chat text. Off by default (#1376: AI is for designing models); a
    # missing key means false.
    chat_llm = webui.setdefault("chat_llm_enabled", False)
    if not isinstance(chat_llm, bool):
        raise SettingsError(f"[webui] chat_llm_enabled must be true or false, got {chat_llm!r}")
    # chat_enabled: the web chat page's own switch (PR #1106 review).
    # Off, /chat shows a disabled state and the web chat service
    # processes no message and no button press. Distinct from
    # chat_llm_enabled above, which only governs the stray-chat model
    # lane. On by default; a missing key means true.
    chat_page = webui.setdefault("chat_enabled", True)
    if not isinstance(chat_page, bool):
        raise SettingsError(f"[webui] chat_enabled must be true or false, got {chat_page!r}")
    # chat_retention_days (#1763): how long a saved web chat conversation
    # is kept after its last message. 0 (the default, and a missing key)
    # keeps it until it is cleared on the chat page.
    keep_days = webui.setdefault("chat_retention_days", 0)
    if isinstance(keep_days, bool) or not isinstance(keep_days, int) or keep_days < 0:
        raise SettingsError("[webui] chat_retention_days must be a whole number of days, "
                            f"0 or more, got {keep_days!r}")
    # trusted_proxies (#1145): the reverse proxies whose X-Forwarded-For
    # header names the client for the login throttle. IP addresses or
    # CIDR networks, comma- or space-separated; empty (the default)
    # trusts no proxy, so the header is never read. Stored normalized
    # as one comma-separated string.
    proxies = webui.setdefault("trusted_proxies", "")
    if proxies is None:
        proxies = ""
    if not isinstance(proxies, (str, list, tuple)):
        raise SettingsError("[webui] trusted_proxies must be a list of IP addresses or "
                            f"networks, got {proxies!r}")
    try:
        networks = trusted_proxy_networks(proxies)
    except ValueError as exc:
        raise SettingsError(f"[webui] trusted_proxies: {exc}; use IP addresses or CIDR "
                            "networks such as 192.0.2.10 or 198.51.100.0/24") from None
    webui["trusted_proxies"] = ",".join(str(net) for net in networks)


VERTICAL_SHORT_MODES = ("pad", "crop")
WRAPPED_TTS_ENGINES = ("none", "piper")


def _validate_timelapse(data):
    """The [timelapse] section: the capture mode (#246/#295), the
    vertical-short switches (#317) and the sizing encoder (#314).
    Absent keys get the defaults.

    The mode derives from the configured services when absent or empty:
    "rendered" (the printer-rendered moonraker-timelapse path) when a
    Moonraker URL is set, else "container" when in-container capture is
    enabled, else "off". The middle case matters since 2.2.2, when the
    mode started gating the paths (print_handy.go2rtc.capture_active /
    rendered_active): a non-Moonraker install with capture on IS in
    container mode, and deriving "off" there would have vetoed the
    capture it explicitly enabled. An explicit value always wins,
    including "off" over an enabled capture."""
    timelapse = data.setdefault("timelapse", {})
    timelapse.setdefault("capture_enabled", False)
    raw = timelapse.setdefault("mode", "")
    mode = str(raw or "").strip().lower()
    # Whether the operator named a mode: a derived mode is a property of
    # the default entry's services, so view_for re-derives it per printer;
    # an explicit mode is the operator's choice for every printer.
    timelapse["mode_explicit"] = bool(mode)
    if not mode:
        if data["services"].get("moonraker_url"):
            mode = "rendered"
        elif timelapse.get("capture_enabled"):
            mode = "container"
        else:
            mode = "off"
    if mode not in TIMELAPSE_MODES:
        raise SettingsError(f"[timelapse] mode must be one of {', '.join(TIMELAPSE_MODES)}, got {raw!r}")
    timelapse["mode"] = mode
    for key, default in (("vertical_short", False), ("vertical_short_overlay", True),
                         ("wrapped_enabled", True), ("wrapped_video", True)):
        value = timelapse.setdefault(key, default)
        if not isinstance(value, bool):
            raise SettingsError(f"[timelapse] {key} must be true or false, got {value!r}")
    # The Data tab's own switch (settings restructure stage 5): while
    # data_enabled is unset it follows wrapped_enabled, so an install
    # that only ever set the one combined switch keeps its meaning; an
    # explicit data_enabled pins the Data tab independently. The
    # setdefault bakes the followed value into the loaded mapping,
    # which is what the Web UI field shows; data_enabled_explicit
    # records whether the operator actually set the key (the
    # mode_explicit pattern), so a followed value is never mistaken
    # for a pinned one: the Data gate keeps following wrapped_enabled
    # while the flag is false. A Web UI save writes data_enabled only
    # when the operator changed the Data toggle in that save (#1229).
    if "data_enabled" in timelapse and not isinstance(timelapse["data_enabled"], bool):
        raise SettingsError(
            f"[timelapse] data_enabled must be true or false, got {timelapse['data_enabled']!r}")
    timelapse["data_enabled_explicit"] = "data_enabled" in timelapse
    timelapse.setdefault("data_enabled", timelapse["wrapped_enabled"])
    # Wrapped narration (#981 step 4): the TTS engine choice. "piper" is
    # the default (#1718): the local Piper binary under [paths], used
    # when it is available — a missing binary or voice model is named in
    # the video result and the video is still made, without narration.
    # "none" turns narration off. There is deliberately no cloud or
    # AI-model engine: narration never leaves this machine.
    engine = str(timelapse.setdefault("wrapped_tts_engine", "piper") or "").strip().lower()
    if engine not in WRAPPED_TTS_ENGINES:
        raise SettingsError(
            f"[timelapse] wrapped_tts_engine must be one of {', '.join(WRAPPED_TTS_ENGINES)}, "
            f"got {timelapse['wrapped_tts_engine']!r}")
    timelapse["wrapped_tts_engine"] = engine
    music_file = timelapse.setdefault("wrapped_music_file", "")
    if not isinstance(music_file, str):
        raise SettingsError(f"[timelapse] wrapped_music_file must be a file path, got {music_file!r}")
    timelapse["wrapped_music_file"] = music_file.strip()
    short_mode = str(timelapse.setdefault("vertical_short_mode", "pad") or "").strip().lower()
    if short_mode not in VERTICAL_SHORT_MODES:
        raise SettingsError(
            f"[timelapse] vertical_short_mode must be one of {', '.join(VERTICAL_SHORT_MODES)}, got {short_mode!r}")
    timelapse["vertical_short_mode"] = short_mode
    # In-container capture (#246 stages 1-2). capture_enabled and
    # capture_source_url arrived with Stage 1 (the go2rtc gate reads them
    # with its own defaults); the Stage 2 keys are normalised here so a
    # config file that predates them — including config/docker.yaml, which
    # carries only [timelapse] mode — still loads with the defaults.
    # (capture_enabled itself is setdefault'd above: the mode derivation
    # reads it.)
    timelapse.setdefault("capture_source_url", "")
    trigger = str(timelapse.setdefault("capture_trigger", "interval") or "interval").strip().lower()
    if trigger not in CAPTURE_TRIGGERS:
        raise SettingsError(
            f"[timelapse] capture_trigger must be one of {', '.join(CAPTURE_TRIGGERS)}, got {trigger!r}")
    timelapse["capture_trigger"] = trigger
    encoder = str(timelapse.setdefault("capture_encoder", "cpu") or "cpu").strip().lower()
    if encoder not in CAPTURE_ENCODERS:
        raise SettingsError(
            f"[timelapse] capture_encoder must be one of {', '.join(CAPTURE_ENCODERS)}, got {encoder!r}")
    timelapse["capture_encoder"] = encoder
    interval = timelapse.setdefault("capture_interval_s", 5.0)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) \
            or not 0 < float(interval) <= 3600:
        raise SettingsError(
            f"[timelapse] capture_interval_s must be a number of seconds above 0 and at most 3600, "
            f"got {interval!r}")
    timelapse["capture_interval_s"] = float(interval)
    for key, default in (("capture_max_frames", 3600), ("capture_max_bytes", 512 * 1024 * 1024)):
        value = timelapse.setdefault(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SettingsError(
                f"[timelapse] {key} must be a whole number, 0 or more (0 disables the cap), got {value!r}")
    # #906: bounded playback length. Seconds and frames per second, all above 0 (hold may be 0).
    for key, default in (("target_length_s", 20), ("min_fps", 10), ("max_fps", 60),
                         ("min_length_s", 5), ("hold_last_frame_s", 1)):
        value = timelapse.setdefault(key, default)
        numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        floor_ok = numeric and (value >= 0 if key in ("hold_last_frame_s", "min_length_s") else value > 0)
        if not numeric or not floor_ok or value > 3600:
            raise SettingsError(f"[timelapse] {key} must be a number of "
                                f"{'frames per second' if key.endswith('fps') else 'seconds'} "
                                f"(above 0{', 0 allowed' if key in ('hold_last_frame_s', 'min_length_s') else ''}"
                                f", at most 3600), got {value!r}")
    if timelapse["max_fps"] < timelapse["min_fps"]:
        raise SettingsError("[timelapse] max_fps must be at least min_fps, got "
                            f"min_fps={timelapse['min_fps']!r} max_fps={timelapse['max_fps']!r}")
    raw_encoder = timelapse.setdefault("encoder", "cpu")
    encoder = str(raw_encoder or "").strip().lower()
    if encoder not in TIMELAPSE_ENCODERS:
        raise SettingsError(
            f"[timelapse] encoder must be one of {', '.join(TIMELAPSE_ENCODERS)}, got {raw_encoder!r}")
    timelapse["encoder"] = encoder


def _validate_camera_source(data):
    """The [services] camera_source (#294): "auto" follows the configured
    printer vendor's camera rule; an explicit value pins one source."""
    services = data.setdefault("services", {})
    raw = services.setdefault("camera_source", "auto")
    source = str(raw or "auto").strip().lower()
    if source not in CAMERA_SOURCES:
        raise SettingsError(f"[services] camera_source must be one of {', '.join(CAMERA_SOURCES)}, got {raw!r}")
    services["camera_source"] = source


LIVE_STREAM_ENCODERS = ("auto", "vaapi", "qsv", "nvenc", "cpu")


def _validate_live_stream(data):
    """The [live_stream] section (#311 stage 3). Absent in an older config means the defaults.

    Live camera viewing in Discord is optional and off by default; while
    enabled is false the bot's /print-live command only reports that.
    voice_channel_id is the one Discord voice channel the live Activity is
    launched in — a snowflake kept as a string, empty until the operator
    picks the channel; the bot never names another channel. The encoder
    preference reuses the stage 2 plan's names in print_handy.live_stream.
    activity_origin is the public https origin the Discord Activity page
    is served from (reached through the named Cloudflare Tunnel and the
    Developer Portal URL mapping, stage 4); port is the loopback port
    the supervised Activity server binds inside the deployment, 0 when
    no port has been chosen yet. No secret is a setting here: the
    Discord client secret and the Activity session secret live only in
    the environment (print_handy.live_activity).
    """
    live = data.setdefault("live_stream", {})
    enabled = live.setdefault("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError(f"[live_stream] enabled must be true or false, got {enabled!r}")
    auto = live.setdefault("auto_start_on_print", False)
    if not isinstance(auto, bool):
        raise SettingsError(f"[live_stream] auto_start_on_print must be true or false, got {auto!r}")
    channel = str(live.setdefault("voice_channel_id", "") or "").strip()
    if channel and not channel.isdigit():
        raise SettingsError(f"[live_stream] voice_channel_id must be a numeric Discord channel ID, got {channel!r}")
    live["voice_channel_id"] = channel
    live.setdefault("max_height", 720)
    height = _positive(data, "live_stream", "max_height", int)
    if not 144 <= height <= 2160:
        raise SettingsError(f"[live_stream] max_height must be between 144 and 2160, got {height!r}")
    live["max_height"] = height
    live.setdefault("fps", 15)
    fps = _positive(data, "live_stream", "fps", int)
    if fps > 60:
        raise SettingsError(f"[live_stream] fps must be at most 60, got {fps!r}")
    live["fps"] = fps
    live.setdefault("max_bitrate_kbps", 2500)
    bitrate = _positive(data, "live_stream", "max_bitrate_kbps", int)
    if not 100 <= bitrate <= 20000:
        raise SettingsError(f"[live_stream] max_bitrate_kbps must be between 100 and 20000, got {bitrate!r}")
    live["max_bitrate_kbps"] = bitrate
    encoder = str(live.setdefault("encoder", "auto") or "auto").strip().lower()
    if encoder not in LIVE_STREAM_ENCODERS:
        raise SettingsError(f"[live_stream] encoder must be one of {', '.join(LIVE_STREAM_ENCODERS)}, "
                            f"got {live['encoder']!r}")
    live["encoder"] = encoder
    live.setdefault("empty_timeout_s", 300)
    live["empty_timeout_s"] = _positive(data, "live_stream", "empty_timeout_s", int)
    live.setdefault("port", 0)
    port = live["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise SettingsError(f"[live_stream] port must be a whole number from 0 to 65535, got {port!r}")
    origin = str(live.setdefault("activity_origin", "") or "").strip().rstrip("/")
    if origin and not origin.startswith("https://"):
        raise SettingsError(f"[live_stream] activity_origin must be an https URL or empty, got {origin!r}")
    live["activity_origin"] = origin


def _validate_vision(data):
    """The [vision] section: the camera-check model and the roast switch.

    ``roast_enabled`` is on by default. Roasts come from the local roast
    corpus (core/roast.py, #1002) with no LLM and no endpoint: exactly one
    line per print on the completion post, one on the failure and cancel
    posts and on a confirmed-spaghetti camera alert, and on request in
    chat ("roast my last print"), on every platform. Set it false to turn
    roasts off without touching the camera watchdog. The retired
    ``roast_model`` key is gone (#1146): a config still carrying it loads
    with the usual unknown-setting warning and the value is dropped.
    Absent in an older config means the default (on).
    """
    vision = data.setdefault("vision", {})
    # AI image checks (#1376): off by default, because AI is for designing
    # models. While false, no frame or image is sent to the one AI
    # endpoint (the [ai.small] tier over [llm]): the camera watchdog, the
    # idle plate checks, label reads and purchase reads treat the endpoint
    # as not configured. The local detector and plate reference below keep
    # their own switches. True restores the endpoint route exactly as
    # before.
    ai_enabled = vision.setdefault("ai_enabled", False)
    if not isinstance(ai_enabled, bool):
        raise SettingsError(f"[vision] ai_enabled must be true or false, got {ai_enabled!r}")
    enabled = vision.setdefault("roast_enabled", True)
    if not isinstance(enabled, bool):
        raise SettingsError(f"[vision] roast_enabled must be true or false, got {enabled!r}")
    # Custom roast bank (#1002 Phase 4): empty (the default) means the
    # shipped corpus alone. A path names a local JSON file of the
    # operator's own roast lines; the engine validates its entries
    # through the shipped corpus's gates and draws the survivors
    # alongside the shipped lines. A file that cannot be read or entries
    # that fail validation are refused by name in the log — roasts
    # continue from the shipped corpus, never a failed start.
    custom_bank = vision.setdefault("roast_custom_bank", "")
    if not isinstance(custom_bank, str):
        raise SettingsError(f"[vision] roast_custom_bank must be a path string or empty, "
                            f"got {custom_bank!r}")
    vision["roast_custom_bank"] = custom_bank.strip()
    intensity = vision.setdefault("roast_intensity", "sharp")
    if not isinstance(intensity, str) or intensity not in ("mild", "sharp", "harsh"):
        raise SettingsError("[vision] roast_intensity must be mild, sharp, or harsh")
    # Local failure detector (#455): on by default, so the camera watchdog
    # judges frames with the built-in ONNX detector (runtime.local_vision)
    # out of the box. Vision endpoint routes keep precedence only while
    # ai_enabled is on (off by default). local_model_path names the
    # weights file when the operator supplies their own; empty uses the
    # pinned model, downloaded once into the model directory. False turns
    # the detector off.
    local_detector = vision.setdefault("local_detector_enabled", True)
    if not isinstance(local_detector, bool):
        raise SettingsError(f"[vision] local_detector_enabled must be true or false, "
                            f"got {local_detector!r}")
    local_model_path = vision.setdefault("local_model_path", "")
    if not isinstance(local_model_path, str):
        raise SettingsError(f"[vision] local_model_path must be a path string or empty, "
                            f"got {local_model_path!r}")
    vision["local_model_path"] = local_model_path.strip()
    # Verdict source for the camera watchdog (#455): "auto" keeps the
    # route precedence described above; "endpoint" never consults the
    # local detector for the watch; "local" judges watch frames with the
    # local detector even when an endpoint is configured (and counts as
    # enabling the detector for the watch — local_detector_enabled keeps
    # its auto-mode meaning). Only the watchdog's verdicts follow this;
    # label reads and roasts keep their own routes.
    watch_source = vision.setdefault("watch_source", "auto")
    if not isinstance(watch_source, str):
        raise SettingsError(f"[vision] watch_source must be one of "
                            f"{', '.join(WATCH_SOURCES)}, got {watch_source!r}")
    watch_source = watch_source.strip().lower()
    if watch_source not in WATCH_SOURCES:
        raise SettingsError(f"[vision] watch_source must be one of "
                            f"{', '.join(WATCH_SOURCES)}, got {watch_source!r}")
    vision["watch_source"] = watch_source
    # Local empty-plate producer (#455 item 4, Stage 1): off by default,
    # and a separate switch from the failure detector — a different
    # mechanism (difference against a calibrated plate reference,
    # runtime.local_empty) with a different failure mode. When on, idle
    # plate checks (auto light-off, the next-plate offer) can be answered
    # locally when no vision endpoint route is configured; it respects
    # vision.watch_source's routing rule and never feeds the in-print
    # watch.
    local_empty = vision.setdefault("local_empty_enabled", False)
    if not isinstance(local_empty, bool):
        raise SettingsError(f"[vision] local_empty_enabled must be true or false, "
                            f"got {local_empty!r}")
    # Auto light-off (#516): off by default (0). When set above zero, the
    # printer's light turns on at print start and, after a print ends,
    # off again once the camera verdict has seen an empty plate for
    # that many minutes. It needs a vision endpoint (the same
    # vision_ready gate as the camera watchdog) and a light target,
    # which is family-shaped: on Moonraker, light_object names one
    # ("led chamber_led") or empty auto-discovers (discovery only acts
    # when the printer lists exactly one light object); on Bambu Lab
    # the target is the chamber light and on Elegoo SDCP its Cmd 403
    # light — light_object does not apply to either. The strict
    # Moonraker name validation lives in runtime.light_control (the
    # listener refuses an unusable name there); here the shape is just
    # int / string.
    minutes = vision.setdefault("auto_light_off_minutes", 0)
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
        raise SettingsError(f"[vision] auto_light_off_minutes must be a whole number of minutes "
                            f"from 0 (off) up, got {minutes!r}")
    light_object = vision.setdefault("light_object", "")
    if not isinstance(light_object, str):
        raise SettingsError(f"[vision] light_object must be a Moonraker light object name "
                            f"like 'led chamber_led' or empty, got {light_object!r}")
    vision["light_object"] = light_object.strip()


FIRMWARE_CHECK_HOURS_MAX = 168
# Firmware lines whose new releases are announced in chat by default (catduck, 2026-11-15): the
# firmwares Print Handy supports on Flashforge printers. Forge-X follows its feed channel, stable
# since the 1.4.2 audit (docs/FORGEX.md). paxx12, the Snapmaker U1's community Extended
# Firmware, is noticed only when the printer reports an older paxx12 build (#2234). Ids are the
# firmware feed's (docs/firmware-feed.toml).
FIRMWARE_NOTICE_DEFAULT = ("zmod", "opencreator", "forge-x", "paxx12")
# Prerelease tracks an owner can subscribe to with [firmware] update_channel
# (#1627), most stable first as written in a settings file. The value names
# the least stable track wanted; firmware_alerts.TRACKS carries the same
# words for the runtime gate (the two are pinned together by tests).
FIRMWARE_UPDATE_CHANNELS = ("stable", "rc", "beta", "alpha")


def _validate_firmware(data):
    """[firmware]: chat alerts when a printer firmware update is available.

    ``update_alerts`` (default true) posts one alert per new component
    version for each apply-eligible printer (ZMod, vanilla Klipper, and
    Forge-X's ``forge-x`` component when ``forgex_apply`` is on), with an
    Update button that
    runs the same confirmed apply as ``/print-firmware update <component>``. Nothing is ever
    applied without that press and its confirmation. ``update_check_hours``
    is how often each printer is checked (1 to 168 hours, default 24).
    ``notice_firmwares`` lists the firmware feed lines whose new releases
    get a chat notice (default zmod, opencreator, forge-x, paxx12); every other
    line stays in the feed and on the Web UI's Firmware page only.
    ``update_channel`` (default "stable") is the least stable prerelease
    track the owner subscribes to (#1627): "rc" adds release candidates,
    "beta" adds betas, "alpha" adds every other prerelease a firmware
    publishes. It changes what is surfaced, never what is applied: a
    subscribed prerelease still goes through the same confirmed path.
    """
    firmware = data.setdefault("firmware", {})
    alerts = firmware.setdefault("update_alerts", True)
    if not isinstance(alerts, bool):
        raise SettingsError(f"[firmware] update_alerts must be true or false, got {alerts!r}")
    channel = firmware.setdefault("update_channel", "stable")
    if not isinstance(channel, str) or channel.strip().lower() not in FIRMWARE_UPDATE_CHANNELS:
        raise SettingsError(f"[firmware] update_channel must be one of "
                            f"{list(FIRMWARE_UPDATE_CHANNELS)}, got {channel!r}")
    firmware["update_channel"] = channel.strip().lower()
    hours = firmware.setdefault("update_check_hours", 24)
    if isinstance(hours, bool) or not isinstance(hours, int)             or not 1 <= hours <= FIRMWARE_CHECK_HOURS_MAX:
        raise SettingsError(f"[firmware] update_check_hours must be a whole number of hours "
                            f"from 1 to {FIRMWARE_CHECK_HOURS_MAX}, got {hours!r}")
    hide_bundled = firmware.setdefault("hide_bundled_updates", True)
    if not isinstance(hide_bundled, bool):
        raise SettingsError("[firmware] hide_bundled_updates must be true or false")
    forgex_apply = firmware.setdefault("forgex_apply", False)
    if not isinstance(forgex_apply, bool):
        raise SettingsError(f"[firmware] forgex_apply must be true or false, got {forgex_apply!r}")
    names = firmware.setdefault("notice_firmwares", list(FIRMWARE_NOTICE_DEFAULT))
    if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) for n in names):
        raise SettingsError(f"[firmware] notice_firmwares must be a list of firmware feed ids, "
                            f"like {list(FIRMWARE_NOTICE_DEFAULT)!r}, got {names!r}")
    firmware["notice_firmwares"] = [n.strip().lower() for n in names if n.strip()]


EXTERNAL_INTAKE_MAX_BYTES_CAP = 2 * 1024 * 1024 * 1024


def _validate_external_intake(data):
    """The [external_intake] section (#1525): the opt-in watched folder.

    Off by default. While ``enabled`` is false or ``directory`` is empty,
    nothing is scanned: the Web UI's External intake page shows the
    disabled state and no draft cards are made. The directory is the one
    allowlisted folder the intake may look in — the watcher never scans
    anywhere else, and a draft card never prints or charges a spool on
    its own (see core.external_intake). ``max_bytes`` bounds one intake
    file (default 512 MiB, the library's own default).
    """
    intake = data.setdefault("external_intake", {})
    enabled = intake.setdefault("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError(f"[external_intake] enabled must be true or false, got {enabled!r}")
    directory = intake.setdefault("directory", "")
    if directory is None:
        directory = ""
    if not isinstance(directory, str):
        raise SettingsError(f"[external_intake] directory must be a folder path, got {directory!r}")
    intake["directory"] = directory.strip()
    max_bytes = intake.setdefault("max_bytes", 512 * 1024 * 1024)
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) \
            or not 1 <= max_bytes <= EXTERNAL_INTAKE_MAX_BYTES_CAP:
        raise SettingsError(f"[external_intake] max_bytes must be a whole number of bytes "
                            f"from 1 to {EXTERNAL_INTAKE_MAX_BYTES_CAP}, got {max_bytes!r}")


def _validate_notify(data):
    """The [notify] section (#622): print events out to MQTT and ntfy.

    Both channels are off by default and independent: either, both or
    neither may be on. The section joined the defaults tree in 2.2.2
    (it was OPTIONAL_KEYS-only before, so the section appeared in loaded
    settings only when a file set it). Neither channel's credential is a
    setting: the MQTT password is MQTT_PASSWORD in the environment and
    the ntfy access token is NTFY_ACCESS_TOKEN, the same env-only rule
    as every other secret. mqtt_port 0 reads as the default 1883 at
    publish time (notify.py), the port convention the shipped docs
    already promised.
    """
    notify = data.setdefault("notify", {})
    for key in ("mqtt_enabled", "ntfy_enabled"):
        value = notify.setdefault(key, False)
        if not isinstance(value, bool):
            raise SettingsError(f"[notify] {key} must be true or false, got {value!r}")
    # The last-roast MQTT sensor (#1672) defaults on: it rides the MQTT
    # switch above, so an operator who never enables MQTT never sees it.
    roast = notify.setdefault("mqtt_roast", True)
    if not isinstance(roast, bool):
        raise SettingsError(f"[notify] mqtt_roast must be true or false, got {roast!r}")
    host = notify.setdefault("mqtt_host", "")
    if not isinstance(host, str):
        raise SettingsError(f"[notify] mqtt_host must be a broker hostname or empty, got {host!r}")
    notify["mqtt_host"] = host.strip()
    port = notify.setdefault("mqtt_port", 1883)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise SettingsError(f"[notify] mqtt_port must be a port number from 0 to 65535 "
                            f"(0 uses 1883), got {port!r}")
    for key, default in (("mqtt_topic", "print-handy"), ("mqtt_username", ""), ("ntfy_topic", "")):
        value = notify.setdefault(key, default)
        if not isinstance(value, str):
            raise SettingsError(f"[notify] {key} must be a string, got {value!r}")
        notify[key] = value.strip()
    notify["mqtt_topic"] = notify["mqtt_topic"].strip("/") or "print-handy"
    url = str(notify.setdefault("ntfy_url", "") or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise SettingsError(f"[notify] ntfy_url must be an http(s) URL or empty, got {url!r}")
    notify["ntfy_url"] = url
    if notify["ntfy_enabled"] and not url:
        raise SettingsError("[notify] ntfy_enabled is true but ntfy_url is empty; "
                            "set the ntfy server (for example https://ntfy.sh) or turn ntfy off")
    if notify["ntfy_enabled"] and not notify["ntfy_topic"] and not urlsplit(url).path.strip("/"):
        raise SettingsError("[notify] ntfy_enabled is true but no ntfy topic is set; "
                            "set ntfy_topic, or include the topic in ntfy_url "
                            "(for example https://ntfy.sh/my-topic), or turn ntfy off")


def _validate_spool(data):
    """The [spool] section (#512): new-spool intake preferences.

    ``prompt_brand`` is on by default (#1718): the conversational new-spool
    walkthrough asks the brand/vendor question; an operator who does not
    track brands sets it false and the walkthrough skips the question
    entirely (the spool is created with no brand). Absent in an older
    config means the default (on).
    """
    spool = data.setdefault("spool", {})
    prompt_brand = spool.setdefault("prompt_brand", True)
    if not isinstance(prompt_brand, bool):
        raise SettingsError(f"[spool] prompt_brand must be true or false, got {prompt_brand!r}")
    # Who counts filament usage (#1536): "auto" (or empty) follows the
    # printer's detected Moonraker Spoolman link; "print_handy" and
    # "printer" name the one accounting authority. A roster entry's
    # spoolman_accounting overrides this for its printer.
    accounting = spool.setdefault("accounting", "")
    if not isinstance(accounting, str):
        raise SettingsError(f"[spool] accounting must be a string, got {accounting!r}")
    normalized = accounting.strip().lower()
    if normalized not in SPOOL_ACCOUNTING_VALUES:
        raise SettingsError(f"[spool] accounting must be one of auto, print_handy or printer, "
                            f"got {accounting!r}")
    spool["accounting"] = normalized
    for key, default in (("low_days", 14), ("days_on_hand", 30)):
        value = spool.setdefault(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 365:
            raise SettingsError(
                f"[spool] {key} must be a whole number from 1 to 365, got {value!r}")


def _validate_design(data):
    """The [design] section (#388 Stage 1; auto-on posture from the close-out ruling).

    ``enabled`` is tri-state. Absent (None here) means AUTO: design turns
    on whenever the one AI endpoint ([llm]) is resolvable — the same
    posture the camera checks have (on whenever an endpoint is available).
    ``enabled = true`` forces it on (an unconfigured endpoint is then a
    visible failure, not a silent off), and ``enabled = false`` turns it
    off in all cases. Design has no endpoint of its own (#1731): it posts
    to the [llm] endpoint, and ``design.model`` is only a model-name
    override on it (a stronger model for design turns). The shipped
    config files deliberately carry no ``enabled`` line, so a config that
    never mentions it gets the auto posture; the effective state is
    resolved by ``print_handy.core.design.effective_enabled``.
    """
    design = data.setdefault("design", {})
    enabled = design.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise SettingsError(f"[design] enabled must be true or false, got {enabled!r}")
    design["enabled"] = enabled
    model = design.setdefault("model", "")
    if not isinstance(model, str):
        raise SettingsError(f"[design] model must be a model name or empty, got {model!r}")
    design["model"] = model.strip()
    design.setdefault("timeout_s", 180)
    design["timeout_s"] = _positive(data, "design", "timeout_s", int)
    attempts = design.setdefault("repair_attempts", 3)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 0 <= attempts <= 10:
        raise SettingsError(f"[design] repair_attempts must be a whole number from 0 to 10, got {attempts!r}")
    design["repair_attempts"] = attempts


def ai_allowed_users(value) -> list[str]:
    """The [ai] allowed_users IDs as a list, from the stored comma- or space-separated string."""
    out = []
    for part in re.split(r"[\s,]+", str(value or "")):
        if part and part not in out:
            out.append(part)
    return out


def _validate_ai(data):
    """The [ai] section (#818): optional small, chat and heavy tiers, each a table.

    A tier table holds a model name only (#1731): every tier posts to the
    one endpoint in [llm], and a tier's ``model`` overrides the model name
    for that tier's calls. Any other key in a tier table is refused here,
    so a typo (or an endpoint key retired in #1731) fails at load, not on
    the first print.
    """
    ai = data.setdefault("ai", {})
    # Who may use the AI edit lane (#902), and how often. Empty allowed_users keeps the
    # lane open to every user the gateway already authorizes; 0 requests per hour disables
    # the limit.
    # The value is one comma- or space-separated string, like the other user ID settings,
    # stored back in its canonical form so the Web UI text field shows it unchanged.
    allowed = ai.setdefault("allowed_users", "")
    if isinstance(allowed, bool) or not isinstance(allowed, (str, int)):
        raise SettingsError(f"[ai] allowed_users must be one string of user IDs, got {allowed!r}")
    ai["allowed_users"] = ", ".join(ai_allowed_users(allowed))
    per_hour = ai.setdefault("edit_requests_per_hour", 20)
    if isinstance(per_hour, bool) or not isinstance(per_hour, int) or per_hour < 0:
        raise SettingsError(f"[ai] edit_requests_per_hour must be a whole number 0 or more, got {per_hour!r}")
    for tier in ("small", "chat", "heavy"):
        values = ai.setdefault(tier, {})
        if not isinstance(values, dict):
            raise SettingsError(f"[ai] {tier} must be a table, got {values!r}")
        unknown = sorted(set(values) - set(AI_TIER_KEYS))
        if unknown:
            # Tier tables are a closed vocabulary with their own validator,
            # not part of the open settings space #1058 relaxed: an unknown
            # tier key stays refused (test_ai_routes pins this).
            raise SettingsError(f"[ai.{tier}] unknown setting {', '.join(unknown)} "
                                f"(known: {', '.join(AI_TIER_KEYS)})")
        model = values.get("model", "")
        if model is None:
            model = ""
        if not isinstance(model, str):
            raise SettingsError(f"[ai.{tier}] model must be text, got {model!r}")
        model = model.strip()
        if model:
            values["model"] = model
        else:
            values.pop("model", None)


def _validate_logging(data):
    """The [logging] section (#150). Absent in a hand-made home file means the defaults."""
    logging_cfg = data.setdefault("logging", {})
    level = str(logging_cfg.setdefault("level", "INFO")).upper()
    if level not in LOG_LEVELS:
        raise SettingsError(f"[logging] level must be one of {', '.join(LOG_LEVELS)}, got {logging_cfg['level']!r}")
    logging_cfg["level"] = level
    kind = str(logging_cfg.setdefault("format", "text")).lower()
    if kind not in LOG_FORMATS:
        raise SettingsError(f"[logging] format must be one of {', '.join(LOG_FORMATS)}, got {logging_cfg['format']!r}")
    logging_cfg["format"] = kind
    path = logging_cfg.setdefault("file", "")
    if not isinstance(path, str):
        raise SettingsError(f"[logging] file must be a path or empty, got {path!r}")
    keep = logging_cfg.setdefault("retention_days", 14)
    try:
        keep_days = int(keep)
    except (TypeError, ValueError):
        keep_days = 0
    if isinstance(keep, bool) or keep_days < 1:
        raise SettingsError(f"[logging] retention_days must be a whole number of days, 1 or more, got {keep!r}")
    logging_cfg["retention_days"] = keep_days
    # Per-subsystem verbosity (#390 stage 4): {logger name: level}, so one
    # noisy subsystem can be raised without a wall of debug output.
    levels = logging_cfg.setdefault("levels", {})
    if not isinstance(levels, dict):
        raise SettingsError(f"[logging] levels must be a table of logger name to level, got {levels!r}")
    for name, value in levels.items():
        normalised = str(value).upper()
        if normalised not in LOG_LEVELS:
            raise SettingsError(f"[logging] levels.{name} must be one of "
                                f"{', '.join(LOG_LEVELS)}, got {value!r}")
        levels[name] = normalised


def _validate_public_text(data):
    """The [public_text] section (#1020): operator machine names the log
    sanitizer strips from exports. Absent means the shipped empty list."""
    section = data.setdefault("public_text", {})
    names = section.setdefault("denylist", [])
    if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) for n in names):
        raise SettingsError(f"[public_text] denylist must be a list of machine names, got {names!r}")
    section["denylist"] = [name.strip() for name in names if name.strip()]


def public_text_denylist(data=None):
    """The configured operator machine names for the export sanitizer (#1020)."""
    data = current() if data is None else data
    names = (data.get("public_text") or {}).get("denylist") or []
    return [str(name).strip() for name in names if str(name).strip()]


def _validate_bot(data):
    """The standalone bot sections (#73). Absent sections in a hand-made home file get the defaults."""
    bot = data.setdefault("bot", {})
    # The chat platform the standalone bot talks to (#164). The known set is
    # owned by print_handy.bot.platform; a config without the key (every
    # config written before #164) keeps the Discord default.
    from .bot.platform import KNOWN_PLATFORMS
    platform = str(bot.setdefault("platform", "discord")).strip().lower()
    if platform not in KNOWN_PLATFORMS:
        raise SettingsError(f"[bot] platform must be one of {', '.join(KNOWN_PLATFORMS)}, got {bot['platform']!r}")
    bot["platform"] = platform
    port = bot.setdefault("health_port", 0)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise SettingsError(f"[bot] health_port must be a port number from 0 to 65535, got {port!r}")
    bot.setdefault("health_stale_s", 120)
    bot["health_stale_s"] = _positive(data, "bot", "health_stale_s", int)
    bot.setdefault("sync_commands", True)
    discord = data["discord"]
    discord.setdefault("token_env", "DISCORD_BOT_TOKEN")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(discord["token_env"])):
        raise SettingsError(f"[discord] token_env must be an environment variable name, got {discord['token_env']!r}")
    user_ids(discord.setdefault("allowed_user_ids", ""))
    user_ids(discord.setdefault("denied_user_ids", ""), key="denied_user_ids")
    discord["approval_user_id"] = ", ".join(
        user_ids(discord.setdefault("approval_user_id", ""), key="approval_user_id"))
    # Broad print approval is opt-in. Keep the restricted default for installs
    # that have never explicitly configured this setting.
    approval_all = discord.setdefault("approval_all_users", False)
    if not isinstance(approval_all, bool):
        raise SettingsError(f"[discord] approval_all_users must be true or false, got {approval_all!r}")
    # Mention the starter when a print needs them: on by default, so a
    # terminal post (complete / cancelled / error) and an alert post that
    # needs a person (watchdog, error pause, runout) on Discord @mention
    # only the user who started that print — the one person who needs the
    # notification. False restores the previous behavior: no post mentions
    # anyone. Prints with no recorded starter never mention anyone either
    # way. The pre-#1095 spelling mention_starter_on_complete is refused (RENAMED_KEYS).
    mention_starter = discord.setdefault("mention_starter", True)
    if not isinstance(mention_starter, bool):
        raise SettingsError(f"[discord] mention_starter must be true or false, got {mention_starter!r}")
    # Ask which parts to print: a model whose files are all different
    # parts (no versions to pick between) prints them all by default and
    # says which. True asks "Print all N / Choose files" first instead.
    # Versions of one part and a 3MF against its STLs are always asked.
    ask_which_parts = discord.setdefault("ask_which_parts", False)
    if not isinstance(ask_which_parts, bool):
        raise SettingsError(f"[discord] ask_which_parts must be true or false, got {ask_which_parts!r}")
    _validate_telegram(data)
    _validate_matrix(data)
    llm = data.setdefault("llm", {})
    for key, default in (("chat_url", ""), ("model", ""), ("api_key_env", "LLM_API_KEY")):
        llm.setdefault(key, default)
    if llm["chat_url"] and not llm["chat_url"].startswith(("http://", "https://")):
        raise SettingsError(f"[llm] chat_url must be a URL, got {llm['chat_url']!r}")
    if llm["chat_url"] and not llm["model"]:
        raise SettingsError("[llm] model is required when chat_url is set")
    llm.setdefault("timeout_s", 20)
    llm["timeout_s"] = _positive(data, "llm", "timeout_s")


def _validate_purge(data):
    """[purge] and [zmod]: where a ZMod printer's color-change purge goes (#832)."""
    purge = data.setdefault("purge", {})
    for key, choices in (("mode", PURGE_MODES), ("prime_tower", PURGE_TOWER_CHOICES)):
        value = purge.setdefault(key, "auto")
        if isinstance(value, bool) or value not in choices:
            raise SettingsError(f"[purge] {key} must be one of {', '.join(choices)}, got {value!r}")
    multiplier = purge.get("flush_multiplier")
    if multiplier is not None:
        if (isinstance(multiplier, bool) or not isinstance(multiplier, (int, float))
                or not math.isfinite(multiplier) or not 0.05 <= multiplier <= 5):
            raise SettingsError(f"[purge] flush_multiplier must be a number from 0.05 to 5, got {multiplier!r}")
        purge["flush_multiplier"] = float(multiplier)
    zmod = data.setdefault("zmod", {})
    plugins = zmod.setdefault("plugins", "auto")
    if isinstance(plugins, list) and plugins == ["auto"]:
        plugins = zmod["plugins"] = "auto"  # the environment spelling of auto
    if plugins != "auto":
        if (not isinstance(plugins, list)
                or not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", name) for name in plugins)):
            raise SettingsError(f"[zmod] plugins must be auto or a list of plugin names, got {plugins!r}")
        zmod["plugins"] = [name.lower() for name in plugins]


def validate(data, *, _explicit=None):
    """Normalize types and fail loudly on a typo instead of slicing with a bad bed."""
    # [[printers]] (#333): an explicit roster projects its first (default) entry into the legacy
    # singleton sections, so every check below validates that entry exactly as it validates a
    # legacy config; the resolved roster itself is captured once those sections are normalised.
    raw_roster = data.pop("printers", None)
    # Accessories are per printer (#1198). With a roster each entry carries its
    # own `accessories`; a top-level list would not say which printer has the
    # hardware, so it is refused by name rather than applied to every printer.
    # Without a roster (a single-printer config) the top-level list is that one
    # printer's, validated against its model below.
    top_accessories = data.pop("accessories", None)
    if raw_roster is not None and top_accessories:
        raise SettingsError("[accessories] at the top level applies only to a single-printer config "
                            "with no [[printers]] list; with a printers list, put each accessory on the "
                            "entry of the printer it is fitted to (an `accessories` list inside that "
                            "[[printers]] entry)")
    stubs = _check_roster(raw_roster) if raw_roster is not None else None
    # Save and validate the install-wide [material_temps] base BEFORE projecting
    # the default roster entry's per-entry override so other printers never inherit it.
    material_temps = data.setdefault("material_temps", {})
    for family, defaults in DEFAULT_MATERIAL_TEMPS.items():
        profile = material_temps.setdefault(family, defaults.copy())
        if not isinstance(profile, dict) or set(profile) != {"nozzle", "bed"}:
            raise SettingsError(f"[material_temps] {family} must define exactly nozzle and bed")
        for key, value in profile.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 300:
                raise SettingsError(f"[material_temps] {family}.{key} must be between 1 and 300 °C, got {value!r}")
    base_material_temps = copy.deepcopy(material_temps)
    if stubs is not None:
        _project_entry(data, stubs[0])
    tuning = data.get("material_tuning")
    if tuning is None:
        tuning = data["material_tuning"] = {}
    if not isinstance(tuning, dict):
        raise SettingsError(f"[material_tuning] must be a table of material families, got {tuning!r}")
    limits = {"flow_ratio": (0.5, 1.5), "max_volumetric_speed": (0.5, 100.0),
              "min_layer_time": (0.0, 120.0), "outer_wall_speed_max": (1.0, 1000.0)}
    for family, profile in tuning.items():
        if not isinstance(profile, dict):
            raise SettingsError(f"[material_tuning] {family} must be a table, got {profile!r}")
        for key, value in profile.items():
            if key not in limits:
                raise SettingsError(f"[material_tuning] {family}.{key} is not a tuning key "
                                    f"(use {', '.join(MATERIAL_TUNING_KEYS)})")
            if value is None:
                continue  # null: keep the printer template's own value for this key
            low, high = limits[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                raise SettingsError(f"[material_tuning] {family}.{key} must be between {low:g} and {high:g}, "
                                    f"got {value!r}")
            profile[key] = float(value)
    # [cost] workspace defaults and [cost_printers] profiles (#1625).
    # Cost is informational only; validation here only refuses values
    # the engine cannot compute with, never a print.
    cost_cfg = data.get("cost") or {}
    if not isinstance(cost_cfg, dict):
        raise SettingsError(f"[cost] must be a table, got {cost_cfg!r}")
    for key in ("electricity_rate_per_kwh", "labor_rate_per_hour", "tax_rate",
                "marketplace_fee_rate", "overhead_percent", "flat_fee_per_job",
                "default_filament_cost_per_kg", "resin_ipa_per_print", "resin_ppe_per_print"):
        value = cost_cfg.get(key)
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, (int, float)) or value < 0):
            raise SettingsError(f"[cost] {key} must be a number at or above 0, got {value!r}")
    ready_estimate = cost_cfg.get("ready_card_estimate", False)
    if not isinstance(ready_estimate, bool):
        raise SettingsError(f"[cost] ready_card_estimate must be true or false, got {ready_estimate!r}")
    screen_cost = cost_cfg.get("printer_screen_cost", False)
    if not isinstance(screen_cost, bool):
        raise SettingsError(f"[cost] printer_screen_cost must be true or false, got {screen_cost!r}")
    for key in ("failure_rate_fdm", "failure_rate_resin", "default_margin"):
        value = cost_cfg.get(key)
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, (int, float)) or not 0 <= value < 1):
            raise SettingsError(f"[cost] {key} must be a fraction from 0 to under 1, got {value!r}")
    if str(cost_cfg.get("pricing_mode", "margin")).lower() not in ("margin", "markup"):
        raise SettingsError("[cost] pricing_mode must be margin or markup, "
                            f"got {cost_cfg.get('pricing_mode')!r}")
    if str(cost_cfg.get("cost_mode", "hobby")).lower() not in ("hobby", "seller"):
        raise SettingsError("[cost] cost_mode must be hobby or seller, "
                            f"got {cost_cfg.get('cost_mode')!r}")
    if str(cost_cfg.get("tax_mode", "add_on_top")).lower() not in ("add_on_top", "included", "none"):
        raise SettingsError("[cost] tax_mode must be add_on_top, included or none, "
                            f"got {cost_cfg.get('tax_mode')!r}")
    cost_printers = data.get("cost_printers") or {}
    if not isinstance(cost_printers, dict) or not all(
            isinstance(v, dict) for v in cost_printers.values()):
        raise SettingsError("[cost_printers] must be a table of per-printer profile tables")
    bed = data.get("printer", {}).get("bed_mm")
    if (not isinstance(bed, list) or len(bed) != 2
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in bed)):
        raise SettingsError(f"[printer] bed_mm must be two positive numbers, got {bed!r}")
    data["printer"]["bed_mm"] = [float(v) for v in bed]
    for key in ("max_print_height_mm", "nozzle_diameter_mm"):
        data["printer"][key] = _positive(data, "printer", key)
    data["printer"]["filament_slots"] = _positive(data, "printer", "filament_slots", int)
    for name, raw_offset in data.get("nozzle_temp_offsets", {}).items():
        if name not in ("brass", "hardened_steel", "stainless_steel", "ruby", "tungsten_carbide", "diamond"):
            raise SettingsError(f"[nozzle_temp_offsets] unknown nozzle type {name!r}")
        if isinstance(raw_offset, bool) or not isinstance(raw_offset, (int, float)) or not -10 <= raw_offset <= 15:
            raise SettingsError(f"[nozzle_temp_offsets] {name} must be between -10 and +15 °C, got {raw_offset!r}")
        data["nozzle_temp_offsets"][name] = float(raw_offset)
    key = _model_key(data["printer"].get("model"), data["printer"].get("vendor"))
    model = printer_registry.MODELS[key]
    data["printer"]["model"], data["printer"]["vendor"] = key, model.vendor.key
    if stubs is None:
        # The single printer's top-level accessories list (#1198), checked
        # against the model it resolved to; the roster case was projected above.
        data["accessories"] = _check_accessories(top_accessories, model, "[accessories]")
    nozzle_size = data["printer"]["nozzle_diameter_mm"]
    data["printer"]["nozzle_diameter_mm"] = _match_nozzle_size(nozzle_size, model, "[printer] nozzle_diameter_mm")
    _normalize_geometry(data["printer"], "[printer]")
    nozzle_type = data["printer"].get("nozzle_type")
    if nozzle_type is not None:
        from .core.nozzle import NozzleError, normalize_nozzle_type
        try:
            norm_type = normalize_nozzle_type(nozzle_type, model=model, config=data)
        except NozzleError as exc:
            raise SettingsError(f"[printer] nozzle_type: {exc}") from None
        if norm_type not in model.supported_nozzle_types:
            supported_types = ", ".join(sorted(model.supported_nozzle_types))
            raise SettingsError(f"[printer] nozzle_type {nozzle_type!r} is not supported by model {key!r} (supported: {supported_types})")
        data["printer"]["nozzle_type"] = norm_type
    _normalize_build_plate(data["printer"])
    if data["printer"].get("plate_temps") is not None:
        data["printer"]["plate_temps"] = _validate_plate_temps(data["printer"]["plate_temps"], "[printer] plate_temps")
    if model.color_system != "multi_slot" and data["printer"]["filament_slots"] != 1:
        # The class carries this now: both AD5X profiles are multi_slot (one tool,
        # several IFS bays), so no per-model exception is needed here. Stock
        # Flashforge keeps one tool and still has four physical IFS bays;
        # occupancy is checked at print start; this is not a multicolor profile.
        raise SettingsError(f"[printer] filament_slots must be 1 for model {key!r} (single extruder)")
    if "tool_count" in data["printer"]:
        # Independent toolheads (a tool changer) are tools, not IFS slots: the count
        # is only meaningful on a multi-tool model, where filament_slots still stays 1.
        data["printer"]["tool_count"] = _positive(data, "printer", "tool_count", int)
        if data["printer"]["tool_count"] != 1 and model.color_system != "multi_tool":
            raise SettingsError(f"[printer] tool_count must be 1 for model {key!r} (single tool)")
    if data["printer"].get("toolheads") is not None:
        data["printer"]["toolheads"] = _validate_toolheads(
            data["printer"]["toolheads"], model, _effective_tool_count(data, model), "[printer] toolheads")
    _validate_vendor_choices(data, model)
    for key, default in (("start_macro", "PRINT_START"), ("end_macro", "PRINT_END")):
        macro = data["printer"].setdefault(key, default)
        if not isinstance(macro, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", macro):
            raise SettingsError(f"[printer] {key} must be a Klipper macro name, got {macro!r}")
    if data["layout"].get("spacing", "minimum") not in SPACING_PRESETS:
        raise SettingsError(f"[layout] spacing must be one of {', '.join(SPACING_PRESETS)}, "
                            f"got {data['layout'].get('spacing')!r}")
    for key in ("single_copy_edge_mm", "multi_copy_edge_mm", "merge_edge_margin_mm", "merge_spacing_mm",
                "arrange_gap_mm", "arrange_edge_mm"):
        data["layout"][key] = _positive(data, "layout", key)
    data["layout"]["max_merged_hours"] = _positive(data, "layout", "max_merged_hours")
    for key in ("size_mm", "part_clearance_mm", "edge_mm", "merge_slack_mm"):
        data["prime_tower"][key] = _positive(data, "prime_tower", key)
    for section in ("orca", "bambu"):
        command = data.get(section, {}).get("command")
        if not isinstance(command, list) or not command or not all(isinstance(v, str) and v for v in command):
            raise SettingsError(f"[{section}] command must be a list of strings, like [\"flatpak\", \"run\", \"com.orcaslicer.OrcaSlicer\"]")
    services = data["services"]
    _check_service_urls(services)
    _check_connection_urls(services, model)
    _validate_octoprint_key_env(services)
    _validate_bambu_lan(data, model)
    _validate_zmod_delivery_format(data, model)
    _validate_opencreator_overrides(data, model)
    _validate_forgex_timelapse(data, model)
    _validate_pause_prompt(data, model)
    _validate_stock_lan(data, model)
    _validate_prusa_link(data, model)
    _validate_elegoo_sdcp(data, model)
    _derive_service_urls(services)
    # The legacy per-printer sections are now fully normalised, so the roster is captured from
    # them: the default entry IS the legacy view, further entries are validated against their
    # own models, and a legacy config synthesises its single entry here (#333).
    if stubs is not None:
        entries = [_capture_entry(data, stubs[0])]
        entries.extend(_validate_entry(stub) for stub in stubs[1:])
        _check_chat_claims(data, entries)
        entry_explicit = {
            stub["id"]: frozenset(k for k in stub if k in HARDWARE_EXPLICIT_KEYS)
            for stub in stubs
        }
    else:
        entries = [_capture_entry(data, None)]
        explicit_set = _explicit if _explicit is not None else frozenset()
        legacy_hw = frozenset(
            key for section_name, key in explicit_set
            if section_name == "printer" and key in HARDWARE_EXPLICIT_KEYS
        )
        entry_explicit = {entries[0]["id"]: legacy_hw}
    data["printers"] = entries
    for key, value in data["paths"].items():
        if key in ("ffmpeg", "piper") and "/" not in value:
            continue  # a bare name is looked up on PATH
        if key == "piper_model" and not str(value or "").strip():
            data["paths"][key] = ""
            continue  # an unset Piper voice model stays unset, not the repo root
        path = Path(value).expanduser()
        data["paths"][key] = path if path.is_absolute() else ROOT / path
    enabled = data["visual_watch"].get("enabled", True)
    if not isinstance(enabled, bool):
        raise SettingsError("[visual_watch] enabled must be true or false")
    data["visual_watch"]["enabled"] = enabled
    level = data["visual_watch"]["sensitivity"]
    if isinstance(level, bool) or not isinstance(level, (int, float)) or not math.isfinite(level) \
            or level != int(level) or not 1 <= level <= 5:
        raise SettingsError(f"[visual_watch] sensitivity must be a whole number from 1 to 5, got {level!r}")
    data["visual_watch"]["sensitivity"] = int(level)
    # #913: early-layer watch for risky prints, and the opt-in auto-pause.
    for key, default, top in (("early_layers", 10, 1000), ("early_interval_s", 120, 3600)):
        value = data["visual_watch"].setdefault(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= top:
            raise SettingsError(f"[visual_watch] {key} must be a whole number from 1 to {top}, got {value!r}")
    auto_pause = data["visual_watch"].setdefault("auto_pause_early", False)
    if not isinstance(auto_pause, bool):
        raise SettingsError("[visual_watch] auto_pause_early must be true or false")
    for key in ("question_timeout_s", "safety_confirm_timeout_s", "upload_wait_s", "cold_pull_outcome_s"):
        data["discord"][key] = _positive(data, "discord", key, int)
    _validate_bot(data)
    _validate_ai(data)
    _validate_design(data)
    _validate_purge(data)
    _validate_vision(data)
    _validate_spool(data)
    _validate_notify(data)
    _validate_external_intake(data)
    _validate_firmware(data)
    _validate_logging(data)
    _validate_public_text(data)
    _validate_webui(data)
    _validate_timelapse(data)
    _validate_camera_source(data)
    _validate_live_stream(data)
    templates = data.get("orca", {}).get("templates")
    if templates == "" and model.generated_templates:
        templates = str(generated_templates_dir(model, data))
    if not isinstance(templates, str) or not templates:
        raise SettingsError("[orca] templates must be a folder path")
    path = Path(templates).expanduser()
    data["orca"]["templates"] = path if path.is_absolute() else ROOT / path
    default_id = entries[0]["id"]
    return _ResolvedSettings(
        data,
        hardware_explicit=entry_explicit.get(default_id, frozenset()),
        entry_explicit=entry_explicit,
        base_material_temps=base_material_temps,
    )


def user_config_path(environ):
    """The operator's own settings file, layered over the selected config and never shipped by an image.

    $PRINT_HANDY_USER_CONFIG, else $XDG_CONFIG_HOME/print-handy/settings.yaml, else
    $HOME/.config/print-handy/settings.yaml (in Docker HOME=/data, so /data/.config, which the
    Unraid template already mounts from appdata). None when the environment names no home.
    """
    explicit = environ.get("PRINT_HANDY_USER_CONFIG")
    if explicit:
        return Path(explicit)
    base = environ.get("XDG_CONFIG_HOME") or (environ.get("HOME") and str(Path(environ["HOME"]) / ".config"))
    return Path(base) / "print-handy" / "settings.yaml" if base else None


def load(home=None, local=None, environ=None, user=None):
    """Read and validate YAML settings (legacy TOML paths are refused).

    Load order: model defaults, home.yaml, explicit PRINT_HANDY_CONFIG (or
    local.yaml), then environment. PRINT_HANDY_CONFIG selects one file.
    The operator's own file (user_config_path) is layered over that file and under the
    environment, so an image update that replaces the shipped config never touches it.
    Pass environ={} to ignore the process environment.
    """
    environ = os.environ if environ is None else environ
    _unknown_settings.clear()
    if home is None:
        home = HOME
    home_data = _read(home)
    if local is None:
        env = environ.get("PRINT_HANDY_CONFIG")
        if env:
            local = _reject_toml(env)
            if not local.is_file():
                raise SettingsError(f"PRINT_HANDY_CONFIG points to a missing file: {local}")
        elif LOCAL.is_file():
            local = LOCAL
        elif LOCAL.with_suffix(".toml").is_file():
            raise SettingsError(
                f"{LOCAL.with_suffix('.toml')}: TOML settings are no longer supported (since 2.3.7); "
                f"convert this file to {LOCAL} before starting")
    local_layer = _read(local) if local else {}
    extra = local_layer
    if user is None:
        user = user_config_path(environ)
        if user is not None:
            _reject_toml(user)
        if user is not None and not user.is_file():
            if environ.get("PRINT_HANDY_USER_CONFIG"):
                # A path the operator named must exist, like PRINT_HANDY_CONFIG (2.2.5 review of #783);
                # only the default $HOME location may be absent.
                raise SettingsError(f"PRINT_HANDY_USER_CONFIG points to a missing file: {user}")
            user = None
    elif user and not Path(user).is_file():
        _reject_toml(user)
        raise SettingsError(f"user settings file is missing: {user}")
    if user:
        _reject_toml(user)
    user_extra = _read(user) if user else {}
    shipped = bool(local) and Path(local).resolve() in SHIPPED_DOCKER_CONFIGS
    extra = _merge(extra, user_extra)
    declared = _merge(home_data, extra).get("printers")
    if declared is not None:
        # A declared roster replaces the legacy per-printer locations; setting both is refused
        # with the offenders named, including which file holds each one (#333, #1987). Only the
        # operator's layers are checked: home.yaml's own legacy values are the defaults base, not
        # a second roster, and so are the image's shipped docker config's when the roster comes
        # from the operator's own file. Keys are not migrated out of the user settings file.
        sources = []
        if local and not shipped:
            sources.append((str(local), local_layer))
        if user and not _same_path(local, user):
            sources.append((str(user), user_extra))
        _check_mixed_shape({}, environ, sources=sources)
    def pick(name):
        return (environ.get(f"PRINT_HANDY__PRINTER__{name.upper()}") or extra.get("printer", {}).get(name)
                or home_data.get("printer", {}).get(name))
    first = declared[0] if isinstance(declared, list) and declared and isinstance(declared[0], dict) else None
    if first is not None and first.get("model"):
        # The defaults base (bed geometry, vendor sections) belongs to the default entry's model.
        key = _model_key(first["model"])
    else:
        key = _model_key(pick("model"), pick("vendor"))
    data = _merge(printer_registry.MODELS[key].defaults(), home_data)
    base = copy.deepcopy(data)
    if user:
        user_extra = _check_keys(base, user_extra, user)
    if local:
        local_layer = _check_keys(base, local_layer, local)
    if user or local:
        # Rebuild the merged layer from the cleaned ones (#1058): sections
        # and keys _check_keys recorded as unknown never reach the data.
        extra = _merge(local_layer, user_extra)
    data = _merge(data, extra)
    env_layer = _from_env(base, environ, declared)
    data = _merge(data, env_layer)
    # layout.spacing fills the gap/margin keys; a key the operator set anywhere wins.
    apply_spacing_preset(data, _explicit_keys(home_data, extra, env_layer))
    data = validate(data, _explicit=_explicit_keys(extra, env_layer))
    # A legacy single-printer config has one entry too, captured from its [services] and
    # [flashforge_stock] sections, so its custom variable names are registered here as well.
    logs.add_secret_env_names(entry.get(key) for entry in data["printers"]
                              for key in PRINTER_SECRET_ENV_KEYS)
    return data


_override = None


def unknown_settings():
    """The unknown settings the most recent load() ignored, as message strings.

    Each entry names its source and the setting, e.g.
    "$PRINT_HANDY__DISCORD__MENTION_STARTER: unknown setting
    [discord] mention_starter". Empty when the last load saw none.
    """
    return list(_unknown_settings)


def unknown_settings_warning():
    """A startup warning naming the settings the most recent load() ignored, or None.

    Unknown settings are ignored, never fatal (#1058): they are usually a
    configuration written for a newer release running on an older one (the
    rollback case), or a typo. Either way the operator must see them named —
    the startup gates, the listener and `bot check` (doctor) print this.
    """
    if not _unknown_settings:
        return None
    return ("unknown setting(s) ignored — this version of Print Handy does not know them, "
            "so they were not applied (a configuration written for a newer release, or a "
            "typo?): " + "; ".join(_unknown_settings))


@contextmanager
def printer_scope(printer_id):
    """Inside the block, current() is printer `printer_id`'s view; the previous settings come back after.

    A start for a routed printer must read that printer's settings everywhere,
    not only where an adapter is passed in: the launch gates and the start
    waits call printers.current() and settings.current(), and outside a scope
    those name the default printer. On 2026-12-17 a Snapmaker U1 start read the
    default AD5X's native-screen flag and was refused because the U1 has no
    ZMod display_off variable. No id, or an id the roster does not know, leaves
    settings as they are (the caller's own roster check refuses an unknown id).

    The scope is context-local (a ContextVar), never the process-wide override: a
    concurrent reader in another thread or task keeps its own settings, and nested
    scopes restore exactly what they replaced. asyncio tasks and asyncio.to_thread
    inherit it; a raw thread started inside the scope must be started in a copy of
    the context (contextvars.copy_context().run) to see it.
    """
    base = _unscoped()
    view = None
    if printer_id:
        try:
            view = view_for(printer_id, base)
        except SettingsError:
            view = None
    if view is None:
        yield
        return
    token = _scoped.set((base, view))
    try:
        yield
    finally:
        _scoped.reset(token)


def in_printer_scope():
    """Whether current() is a printer_scope's view here, not this process's own settings."""
    return _scoped.get() is not None


@contextmanager
def outside_printer_scope():
    """Inside the block, current() is what it is with no printer_scope open; the open one comes back after."""
    token = _scoped.set(None)
    try:
        yield
    finally:
        _scoped.reset(token)


def set_override(data):
    """Install `data` as this process's settings, replacing current().

    A listener instance process (#336) serves exactly one roster printer:
    the registry launcher resolves that printer's view (view_for) and
    installs it here, so every settings consumer in the process — adapters,
    the runtime _config fallback, the healthcheck — reads the printer it
    serves. Tests use it the same way runtime._config.set_override is used.
    Pass None to clear.
    """
    global _override
    _override = data


@lru_cache(maxsize=1)
def _load_cached():
    return load()


def current():
    """Settings for this process, read once; inside a printer_scope, that printer's view."""
    scoped = _scoped.get()
    if scoped is not None:
        return scoped[1]
    if _override is not None:
        return _override
    return _load_cached()


def _unscoped():
    """The settings an open printer_scope replaced, or current() when none is open.

    Per-printer views are always built from these, never from another
    printer's view: inside a U1 scope, view_for("flashforge-ad5x") must still
    be the AD5X's settings, not the U1 view current() returns there.
    """
    scoped = _scoped.get()
    return scoped[0] if scoped is not None else current()


def printers(data=None):
    """The resolved [[printers]] roster (#333): one entry per configured printer.

    The first entry is the default printer — the one the legacy singleton
    view (data["printer"], the [services] URLs, printers.current()) is
    populated from. Runtime consumers include the healthcheck, listener gate,
    diagnostics bundle, doctor, launch state and the web UI status page.
    """
    return list((data or current())["printers"])


def by_id(printer_id, data=None):
    """The roster entry with id `printer_id`; an unknown id is a SettingsError naming it."""
    for entry in printers(data):
        if entry["id"] == printer_id:
            return entry
    raise SettingsError(f"no printer with id {printer_id!r} is configured")


def state_dir(data=None):
    """Where runtime state files live: <state_home>/state."""
    return (data or current())["paths"]["state_home"] / "state"


def default_printer_id(data=None):
    """The roster id of the default (first) printer — the legacy singleton's identity (#334)."""
    return printers(data)[0]["id"]


def printer_state_dir(printer_id=None, data=None):
    """One printer's state folder: <state>/printers/<id> (design §2.4, #334).

    Everything that is about one machine — its hardware record, its launch
    database, its maintenance record — lives under here from Stage 2b on, so
    two printers sharing one instance never share a lease, an approval table
    or a hardware record. The default is the default printer's folder.
    """
    return state_dir(data) / "printers" / (printer_id or default_printer_id(data))


def view_for(printer_id, data=None):
    """A settings-shaped view of one roster entry (#334).

    A deep copy of the resolved settings with the entry projected into the
    legacy singleton sections (the same projection validate() applies to the
    first entry), so an adapter built on the view reads that printer's model,
    geometry and connection keys. Global sections ([paths], [discord],
    [delivery]) stay shared, exactly as the design keeps them global;
    [services] spoolman_url and [spool] accounting stay shared too unless
    the entry overrides them with its own spoolman_url /
    spoolman_accounting (#1536). The roster itself is carried over
    unchanged. The default printer's view is the resolved settings
    themselves.
    """
    data = data or _unscoped()
    entry = by_id(printer_id, data)
    if entry["id"] == default_printer_id(data):
        return data
    view = copy.deepcopy(data)
    base_mt = getattr(data, "_base_material_temps", None)
    if base_mt is not None:
        view["material_temps"] = copy.deepcopy(base_mt)
    model = printer_registry.MODELS[entry["model"]]
    defaults = model.defaults()
    if "printer" in defaults:
        view["printer"] = copy.deepcopy(defaults["printer"])
    # [layout], [prime_tower] and [cold_pull] have no per-printer form: what the
    # operator set there (part spacing, tower size) is for every printer. Only a
    # value that is still the default printer's own model value gives way to this
    # model's. A key no model sets (max_merged_hours) is the operator's too: a
    # wholesale replacement dropped it, and a U1 view then failed with KeyError:
    # 'max_merged_hours' on 2026-12-20.
    default_defaults = printer_registry.MODELS[by_id(default_printer_id(data), data)["model"]].defaults()
    for section in ("layout", "prime_tower", "cold_pull"):
        inherited = default_defaults.get(section) or {}
        own = copy.deepcopy(defaults.get(section) or {})
        for key, value in (data.get(section) or {}).items():
            if key not in own or key not in inherited or value != inherited[key]:
                own[key] = copy.deepcopy(value)
        view[section] = own
    view["material_tuning"] = _material_tuning_for(data, defaults, default_defaults)
    _project_entry(view, dict(entry))
    _derive_service_urls(view["services"])
    if not view["timelapse"].get("mode_explicit"):
        # The resolved mode was derived from the DEFAULT entry's services;
        # derive this view's mode from its own, the same rule
        # _validate_timelapse applies (an explicit mode is left alone).
        if view["services"].get("moonraker_url"):
            view["timelapse"]["mode"] = "rendered"
        elif view["timelapse"].get("capture_enabled"):
            view["timelapse"]["mode"] = "container"
        else:
            view["timelapse"]["mode"] = "off"
    templates = defaults.get("orca", {}).get("templates", "")
    if model.generated_templates:
        view["orca"]["templates"] = generated_templates_dir(model, view)
    elif templates:
        path = Path(templates).expanduser()
        view["orca"]["templates"] = path if path.is_absolute() else ROOT / path
    view["printers"] = data["printers"]
    entry_explicit = getattr(data, "_entry_explicit", None)
    hw_explicit = entry_explicit.get(entry["id"], frozenset()) if isinstance(entry_explicit, dict) else None
    return _ResolvedSettings(
        view,
        hardware_explicit=hw_explicit,
        entry_explicit=copy.deepcopy(entry_explicit) if isinstance(entry_explicit, dict) else None,
        base_material_temps=copy.deepcopy(base_mt) if base_mt is not None else None,
    )


def _material_tuning_for(data, defaults, default_defaults):
    """[material_tuning] for a printer that is not the default one: its model's own rows, then what the operator set.

    A value that is still the default printer's model value is that printer's, not the operator's, so it is left
    behind, as in view_for's other sections.
    """
    own = copy.deepcopy(defaults.get("material_tuning") or {})
    inherited = default_defaults.get("material_tuning") or {}
    for family, row in (data.get("material_tuning") or {}).items():
        theirs = inherited.get(family) or {}
        mine = {key: value for key, value in row.items() if key not in theirs or value != theirs[key]}
        if mine:
            own[family] = {**(own.get(family) or {}), **mine}
    return own


def generated_templates_dir(model, data=None):
    """Where a model's generated Orca templates live (never the repository): <state>/orca-profiles/<templates>."""
    return state_dir(data) / "orca-profiles" / model.templates


def _main(argv):
    """python3 -m print_handy.settings get services.moonraker_url  (for shell scripts)"""
    if len(argv) != 2 or argv[0] != "get" or argv[1].count(".") != 1:
        raise SystemExit("usage: python3 -m print_handy.settings get SECTION.KEY")
    section, key = argv[1].split(".")
    try:
        value = current()[section][key]
    except KeyError:
        raise SystemExit(f"unknown setting {argv[1]}") from None
    print(" ".join(map(str, value)) if isinstance(value, list) else value)


if __name__ == "__main__":
    import sys
    _main(sys.argv[1:])
