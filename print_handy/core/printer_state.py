#!/usr/bin/env python3
"""Installed nozzle + loaded spool: single source of truth and live cross-check.

State file: <state_dir>/printers/<printer_id>/printer_hardware.json (#334, design §2.4) for
every printer; with no printer named, the default printer's. The pre-2.4 root-level
<state_dir>/printer_hardware.json is no longer read: a default printer whose record is still
only there is refused with the move that fixes it (print_handy.state_layout, #1817).
Live checks: Klipper (via Moonraker) nozzle_diameter + probe z_offset, Moonraker
active Spoolman spool, Spoolman spool record.

probe.z_offset, the screenless saved gcode_offsets.z, and the native screen
zProbeOffset are separate stores. None is copied into another, and none is
marked verified just because a config number was readable.

  python3 -m print_handy.core.printer_state check          -> prints one summary line, exit 0 OK / 2 mismatch
  python3 -m print_handy.core.printer_state show           -> prints the state JSON
  python3 -m print_handy.core.printer_state set --spool 7  -> operator-instructed change; also sets Moonraker active spool
  python3 -m print_handy.core.printer_state set --nozzle 0.4 --nozzle-type "brass" (syncs printer.cfg, restarts Klipper, marks z_offset unverified)
  python3 -m print_handy.core.printer_state set --z-offset N -> record a measured user offset; does not write Klipper
  python3 -m print_handy.core.printer_state set --sync-z   -> record live probe.z_offset as the probe store only
"""
import logging

logger = logging.getLogger(__name__)
import argparse, contextlib, datetime, json, math, os, re, sys, threading
from pathlib import Path

from .. import printers, settings
from . import filament_color, spoolman_client
from .gcode_lines import Anchor
from ..gcode import tool_map

# The state folder hardware records live under. None (production) resolves
# <state_home>/state through runtime._config, the same root every runtime
# state file uses; tests point it at a temp folder.
STATE_ROOT = None
# An explicit hardware-record file that wins for every printer (an operator and
# test seam, as it always was for the runtime readers).
HARDWARE_ENV = "PRINTER_HARDWARE_STATE"


_FAMILY_BASES = ("PETG", "PCTG", "PLA", "ABS", "ASA", "TPU", "PA", "PC")


# Conservative documented fallback targets, configurable in [material_temps].
# Values reflect representative material profiles, not universal guarantees.
DEFAULT_MATERIAL_TEMPS = {
    "PLA": {"nozzle": 210, "bed": 60},
    "PETG": {"nozzle": 240, "bed": 85},
    # PCTG is its own family, not folded into PETG: it runs ~10 C hotter and a little cooler on the
    # bed, and a PCTG spool must not silently stand in for a PETG record (same_material). Vendor
    # ranges are 240-270 C nozzle, 70-90 C bed; these are the conservative middle.
    "PCTG": {"nozzle": 250, "bed": 80},
    "ABS": {"nozzle": 245, "bed": 100},
    "ASA": {"nozzle": 260, "bed": 105},
    "TPU": {"nozzle": 230, "bed": 50},
    "PA": {"nozzle": 260, "bed": 90},
    "PC": {"nozzle": 275, "bed": 110},
}


# Per-variant adjustments on top of the family defaults (#512). A variant is
# a named blend or finish within a family — Silk PLA, PLA+, Matte PLA, the
# fibre-reinforced *-CF / *-GF variants — whose representative printing
# behaviour differs from the plain family profile. Values are conservative
# representative defaults, not universal guarantees: a temperature the
# operator recorded on the Spoolman filament itself always wins and is never
# adjusted, and the family [material_temps] configuration remains the base
# these deltas apply to. ``outer_wall_speed_factor`` scales the process
# profile's outer-wall speed when slicing (Silk PLA's gloss needs slower
# outer walls); 1.0 means no change. ``outer_wall_speed_max`` caps the result in mm/s and
# ``slow_down_layer_time_min`` raises the filament's minimum layer time in seconds; None means
# no cap. Silk's values are OrcaSlicer's own: its fdm_filament_pla_silk profile asks for 40 to
# 60 mm/s outer walls and an 8 s minimum layer time. A factor alone is not enough: 0.7 x a
# 200 mm/s template is still 140 mm/s.
# ``max_volumetric_speed_max`` lowers the filament's max volumetric speed (mm³/s), never raising it.
# Silk's 12 is Flashforge's own Generic PLA-Silk profile, which its AD5X Silk profile inherits; the
# AD5X template allows 25, and Print #64's tall walls peaked near 25.
MATERIAL_VARIANT_ADJUSTMENTS = {
    "SILK PLA": {"nozzle_delta": 10, "bed_delta": 0, "outer_wall_speed_factor": 0.7,
                 "outer_wall_speed_max": 60, "slow_down_layer_time_min": 8, "max_volumetric_speed_max": 12,
                 # Silk oozes more than plain PLA: retract at each layer change, wipe after a wall and lift
                 # less on travel, or a comb of small features strings and gets seam blobs (2026-12-20, U1).
                 "filament_overrides": {"filament_retract_when_changing_layer": "1", "filament_wipe": "1",
                                        "filament_z_hop": "0.2"},
                 "note": "Silk PLA prints hotter than plain PLA and needs slower outer walls (at most 60 mm/s) for its gloss; "
                         "it retracts at layer changes, wipes after walls and lifts 0.2 mm on travel to limit stringing."},
    "PLA+": {"nozzle_delta": 5, "bed_delta": 0, "outer_wall_speed_factor": 1.0,
             "note": "PLA+ / PLA Pro blends print slightly hotter than plain PLA."},
    "MATTE PLA": {"nozzle_delta": 5, "bed_delta": 0, "outer_wall_speed_factor": 0.9,
                  "note": "Matte PLA's additives print slightly hotter, with slightly slower outer walls."},
    "PLA-CF": {"nozzle_delta": 5, "bed_delta": 0, "outer_wall_speed_factor": 1.0,
               "note": "Carbon-fibre PLA prints slightly hotter than plain PLA."},
    "PETG-CF": {"nozzle_delta": 5, "bed_delta": 0, "outer_wall_speed_factor": 1.0,
                "note": "Carbon-fibre PETG prints slightly hotter than plain PETG."},
    "PA-CF": {"nozzle_delta": 10, "bed_delta": 0, "outer_wall_speed_factor": 1.0,
              "note": "Carbon-fibre nylon prints hotter than unfilled nylon."},
    "REINFORCED": {"nozzle_delta": 5, "bed_delta": 0, "outer_wall_speed_factor": 1.0,
                   "note": "Fibre-reinforced variants print slightly hotter than their base polymer."},
}

_NO_ADJUSTMENT = {"nozzle_delta": 0, "bed_delta": 0, "outer_wall_speed_factor": 1.0,
                  "outer_wall_speed_max": None, "slow_down_layer_time_min": None,
                  "max_volumetric_speed_max": None, "filament_overrides": {}, "note": ""}


def _material_tokens(material):
    return re.findall(r"[A-Z0-9]+", str(material or "").upper())


def material_variants(material):
    """Every adjustment variant key that applies to a material label, in a fixed order.

    Silk and Matte are finishes that can sit either side of the family token ("Silk PLA",
    "PLA Silk"); PLA+ / PLA Pro is its own blend; a fibre-reinforced family (PLA-CF, PA-GF, ...)
    keys by family, falling back to the generic REINFORCED entry when no family-specific entry
    exists. Variants stack ("PLA+ Silk", "Matte PLA+", "Silk PLA-CF" carry two keys): the order
    is finishes, then the blend, then the reinforcement. Bare "Silk" is Silk PLA.
    """
    label = str(material or "").upper()
    squashed = re.sub(r"[\s_+\-]+", "", label)
    tokens = _material_tokens(material)
    family = material_family(material)
    base = family.split("-", 1)[0]
    keys = []
    if base == "PLA":
        if "SILK" in squashed:
            keys.append("SILK PLA")
        if "MATTE" in squashed:
            keys.append("MATTE PLA")
        if "+" in label or "PLUS" in tokens or "PRO" in tokens:
            keys.append("PLA+")
    if family.endswith(("-CF", "-GF", "-CARBONFIBER", "-GLASSFIBER")):
        keys.append(family if family in MATERIAL_VARIANT_ADJUSTMENTS else "REINFORCED")
    return tuple(keys)


def material_variant(material):
    """The dominant adjustment variant key for a material label, or None for a plain family label.

    With stacked variants the one with the larger nozzle delta leads (ties keep the order of
    material_variants), so "PLA+ Silk" and "Silk PLA-CF" report SILK PLA.
    """
    keys = material_variants(material)
    if not keys:
        return None
    return max(keys, key=lambda k: MATERIAL_VARIANT_ADJUSTMENTS[k]["nozzle_delta"])


def _smallest(values):
    values = [v for v in values if v is not None]
    return min(values) if values else None


def _largest(values):
    values = [v for v in values if v is not None]
    return max(values) if values else None


def material_adjustments(material):
    """The variant adjustments for a material label (#512): temperature deltas
    on the family defaults plus the outer-wall speed factor, with its note.

    Stacked variants combine conservatively: the larger nozzle and bed delta (the hotter
    material's behaviour wins), the smaller outer-wall speed factor and cap (the slower finish wins)
    and the longer minimum layer time.
    "abrasive" carries the nozzle-wear flag for the same label, so a finish never hides CF.
    Plain family labels (PLA, PETG, ABS, ASA, TPU, PA, PC, ...) get the zero adjustment. The
    returned dict always carries every key.
    """
    from .nozzle import is_abrasive_material
    keys = material_variants(material)
    abrasive = is_abrasive_material(material)
    if not keys:
        return {"variant": None, "variants": (), "abrasive": abrasive, **_NO_ADJUSTMENT}
    rows = [MATERIAL_VARIANT_ADJUSTMENTS[k] for k in keys]
    return {"variant": material_variant(material), "variants": keys, "abrasive": abrasive,
            "nozzle_delta": max(r["nozzle_delta"] for r in rows),
            "bed_delta": max(r["bed_delta"] for r in rows),
            "outer_wall_speed_factor": min(r["outer_wall_speed_factor"] for r in rows),
            "outer_wall_speed_max": _smallest(r.get("outer_wall_speed_max") for r in rows),
            "slow_down_layer_time_min": _largest(r.get("slow_down_layer_time_min") for r in rows),
            "max_volumetric_speed_max": _smallest(r.get("max_volumetric_speed_max") for r in rows),
            "filament_overrides": {k: v for r in rows for k, v in (r.get("filament_overrides") or {}).items()},
            "note": " ".join(r["note"] for r in rows)}


def material_family(material):
    """Slicing family for a material label: PLA+, PLA Pro, Matte PLA, Silk PLA -> PLA.

    Carbon fiber stays distinct (PLA-CF). Unknown materials compare by their
    normalized label, so PETG never matches PLA.

    Vocabulary decisions (2026-10-31 audit):
      * PA6, PA11, PA12, PA66, PAHT -> PA; with CF/GF -> PA-CF / PA-GF (the grade changes the
        recommended temperature, which the Spoolman filament carries, not the family).
      * PET -> PETG. Unmodified PET prints like PETG (it is the same polymer without the glycol
        modifier, sold interchangeably, and uses the same vendor profiles); PET-CF -> PETG-CF.
      * PCTG stays its own family (see DEFAULT_MATERIAL_TEMPS).
      * Shore hardness ("TPU 95A") and colour-effect or fill words are not part of the family.
      * Bare "Silk" is Silk PLA: it is how the AD5X screen and several vendors write it.
      * Bambu support grades PLA-S / PA-S are SUPPORT-PLA / SUPPORT-PA: distinct families that
        match only themselves and have no print temperatures, so they are refused as model
        material instead of being mistaken for the polymer they support.
      * Speed/flow grades (HS, HF, High Speed) stay refused: no checked profile exists for them.
    """
    # A vendor name is never part of the family: Bambu sub-brands read "Bambu PLA Basic".
    label = _BRAND_WORDS.sub(" ", str(material or "").upper())
    m = re.sub(r"[\s_+\-]+", "", label)
    support = {"PLAS": "SUPPORT-PLA", "PAS": "SUPPORT-PA", "SUPPORTFORPLA": "SUPPORT-PLA",
               "SUPPORTPLA": "SUPPORT-PLA", "PLASUPPORT": "SUPPORT-PLA",
               "SUPPORTFORPA": "SUPPORT-PA", "SUPPORTPA": "SUPPORT-PA", "PASUPPORT": "SUPPORT-PA"}
    if m in support:
        return support[m]
    # Labels may place the polymer name before or after a descriptor (Matte PLA).
    # Match only complete known base tokens, never a substring like PETG inside another label.
    for base in _FAMILY_BASES:
        if m == base:
            return base
        if m.startswith(base):
            suffix = m[len(base):]
            if suffix in {"PRO", "PLUS", "MATTE", "SILK", "FLEX", "TOUGH"}:
                return base
            if suffix in {"CF", "GF", "CARBONFIBER", "GLASSFIBER"}:
                return f"{base}-{suffix}"
        if m.endswith(base) and m[:-len(base)] in {"MATTE", "SILK", "TOUGH", "PRO"}:
            return base
    if m in {"FLEXIBLE", "NYLON", "POLYAMIDE"}:
        return {"FLEXIBLE": "TPU", "NYLON": "PA", "POLYAMIDE": "PA"}[m]
    # Fallback for labels the rules above do not resolve: drop finish, colour, fill and hardness
    # words around one polymer token ("Shiny Silk PLA", "PLA (Silk)", "Wood PLA", "TPU 95A",
    # "Silk PLA-CF"), optionally followed by a CF/GF reinforcement. Only an exact known base
    # survives, so blends ("PLA/PHA"), speed/flow grades and unknown names stay refused rather
    # than guessed.
    if "/" not in str(material or ""):
        words = _polymer_words(material)
        if len(words) == 1 and words[0] in _FAMILY_BASES:
            return words[0]
        if len(words) == 2 and words[0] in _FAMILY_BASES and words[1] in {"CF", "GF"}:
            return f"{words[0]}-{words[1]}"
        if len(words) == 2 and words[1] in _FAMILY_BASES and words[0] in {"CF", "GF"}:  # "Carbon Fiber PETG"
            return f"{words[1]}-{words[0]}"
        if not words and "SILK" in _material_tokens(label):
            return "PLA"
    return m


# Vendor and brand names are tracking data, never part of a material's
# identity: "eSUN PLA+" is PLA+, "Polymaker PETG" is PETG (owner ruling,
# 2026-11-11). Spoolman keeps the vendor in its own field; these names are
# stripped when a vendor is also written into the material label. Speed or
# flow lines that change how a filament prints (Creality Hyper, Elegoo
# Rapid) are not vendor names and stay out of this list.
_VENDOR_NAMES = (
    r"BAMBU\s*LAB", "BAMBU", "GENERIC", "ESUN", "POLYMAKER", "OVERTURE", "SUNLU", "ELEGOO",
    "CREALITY", "PRUSAMENT", "PRUSA", "HATCHBOX", "INLAND", "JAYO", "KINGROON", "ANYCUBIC",
    "FLASHFORGE", "SOVOL", "QIDI", "SNAPMAKER", "ATOMIC", "MATTERHACKERS", "AMOLEN",
    "GEEETECH", "DURAMIC", "COLORFABB", "FILLAMENTUM", "EXTRUDR", "FORMFUTURA", "SPECTRUM",
    r"SIRAYA\s*TECH", "SIRAYA", "ERYONE", "TINMORRY", "ZIRO", "KEXCELLED", "SAKATA", "ZYLTECH",
    r"PUSH\s*PLASTIC", "PROTOPASTA", "NINJATEK", "3DXTECH", "TTYT3D", "IIIDMAX", "ANKERMAKE",
    "ANKER", "VOXELAB", "FIBERLOGY", r"DAS\s*FILAMENT", "AZUREFILM", "ROSA3D", "GIANTARM",
    "MIKA3D", "YOUSU", "ARIA", r"3D\s*FUEL", "CC3D", "VERBATIM",
)
_BRAND_WORDS = re.compile(r"(?<![A-Z0-9])(?:" + "|".join(_VENDOR_NAMES) + r")(?![A-Z0-9])")
_POLYMER_ALIASES = {"PET": "PETG", "PAHT": "PA", "NYLON": "PA", "POLYAMIDE": "PA", "FLEXIBLE": "TPU"}
_POLYMER_TOKEN = re.compile(r"^(PA\d{1,3}|PAHT|PET|PETG|PCTG|PLA|ABS|ASA|TPU|PC)(CF|GF)?$")
_SHORE_HARDNESS = re.compile(r"^\d{2,3}[AD]$")


def _polymer_words(material):
    """The label's tokens after dropping finish, colour, fill and Shore-hardness words, with
    polymer grades canonicalised (PA12 -> PA, PET -> PETG) and fused reinforcement split (PA6CF)."""
    words = []
    for token in _material_tokens(_BRAND_WORDS.sub(" ", str(material or "").upper())):
        if token in _FINISH_WORDS or token in _FILL_WORDS or token in _COLOR_WORDS or _SHORE_HARDNESS.match(token):
            continue
        if re.fullmatch(r"TPU\d{2,3}[AD]", token):
            token = "TPU"
        match = _POLYMER_TOKEN.match(token)
        if match:
            base, fibre = match.groups()
            base = "PA" if base.startswith("PA") and base != "PAHT" else base
            words.append(_POLYMER_ALIASES.get(base, base))
            if fibre:
                words.append(fibre)
            continue
        words.append(token)
    # "Carbon Fiber" / "Glass Fibre" are CF / GF spelled out.
    joined = " ".join(words)
    joined = re.sub(r"\bCARBON FIB(?:ER|RE)\b", "CF", joined)
    joined = re.sub(r"\bGLASS FIB(?:ER|RE)\b", "GF", joined)
    return joined.split()


# Surface-finish descriptors that do not change the thermal family (#512 covers the
# adjustments that matter: Silk, Matte, PLA+). Speed/flow grades (HS, HF) print hotter and
# reinforcement (CF/GF) is abrasive, so both stay distinct families, never folded in here.
_FINISH_WORDS = frozenset({"SILK", "MATTE", "SHINY", "GLOSSY", "SATIN", "BASIC", "PRO", "PLUS", "TOUGH",
                           "METALLIC", "PEARL", "PEARLESCENT"})
# Colour-effect and colour words: pigments, not polymers ("Silk Rainbow PLA", "Dual-Color Silk PLA",
# "Tri-color Silk PLA", "Silk PLA Metallic Gold").
_COLOR_WORDS = frozenset({
    "RAINBOW", "DUAL", "TRI", "BI", "COLOR", "COLOUR", "COLORS", "COLOURS", "TRICOLOR", "DUALCOLOR",
    "BICOLOR", "MULTICOLOR", "MULTI", "GRADIENT", "COEXTRUDED",
    "GOLD", "GOLDEN", "SILVER", "BLACK", "WHITE", "RED", "BLUE", "GREEN", "YELLOW", "ORANGE", "PURPLE",
    "PINK", "GRAY", "GREY", "BROWN", "TEAL", "CYAN", "MAGENTA", "VIOLET", "NAVY", "BEIGE", "IVORY"})
# Fill and additive words: the polymer underneath prints at its own temperatures, but most of
# these wear a brass nozzle, which core.nozzle.is_abrasive_material flags separately.
_FILL_WORDS = frozenset({
    "WOOD", "HARDWOOD", "WOODEN", "GLOW", "LUMINOUS", "MARBLE", "SPARKLE", "GALAXY", "GLITTER",
    "METAL", "BASALT", "CERAMIC", "COPPER", "BRONZE", "STEEL", "ALUMINUM", "ALUMINIUM", "MICA",
    "MAGNETIC", "STONE", "FILL", "FILLED"})


_DISPLAY_ACRONYMS = frozenset({"PLA", "PETG", "PET", "PCTG", "ABS", "ASA", "TPU", "TPE", "PA", "PA6", "PA11",
                               "PA12", "PC", "PVA", "BVOH", "HIPS", "PP", "PE", "PEEK", "PEI", "CF", "GF", "HT", "HF"})


def display_material(material):
    """A material label for chat: polymer names upper-case, other lower-case words capitalised.

    'Pla' -> 'PLA', 'silk pla' -> 'Silk PLA', 'petg-cf' -> 'PETG-CF'. Display only: stored and
    compared labels (Spoolman, job records, material_family) are never rewritten with this.
    """
    def word(match):
        text = match.group(0)
        if text.upper() in _DISPLAY_ACRONYMS:
            return text.upper()
        return text[:1].upper() + text[1:] if text.islower() else text
    return re.sub(r"[A-Za-z0-9]+", word, str(material or "").strip())


def same_material(a, b):
    """True when two material labels slice as the same family."""
    fa, fb = material_family(a), material_family(b)
    return bool(fa) and fa == fb


def printer_view(config=None, printer_id=None, state=None):
    """The settings view a per-printer resolution reads (#2232).

    The view the caller passes, else the roster entry the caller or the state names, else
    settings.current(): this process's printer, or the one an open settings.printer_scope names.
    A caller that names its printer therefore never reads another printer's plate, nozzle or
    material table, and one that names none reads what every unscoped settings reader does.
    """
    if config is not None:
        return config
    wanted = printer_id or (state.get("printer_id") if isinstance(state, dict) else None)
    return settings.view_for(wanted) if wanted else settings.current()


def resolve_material_temperatures(material, filament, config=None, *, printer_id=None):
    """Resolve validated nozzle/bed targets and provenance from a Spoolman filament."""
    import math
    family = material_family(material)
    aliases = {"FLEXIBLE": "TPU", "NYLON": "PA", "POLYAMIDE": "PA"}
    # Abrasive reinforced variants retain their distinct family for nozzle
    # safety checks, but inherit their base polymer's thermal profile.
    thermal_family = family.split("-", 1)[0] if family.endswith(("-CF", "-GF", "-CARBONFIBER", "-GLASSFIBER")) else family
    thermal_family = aliases.get(thermal_family, thermal_family)
    config = printer_view(config, printer_id)
    defaults = {k: dict(v) for k, v in DEFAULT_MATERIAL_TEMPS.items()}
    for mat_key, row in (config.get("material_temps") or {}).items():
        if isinstance(row, dict):
            defaults.setdefault(mat_key, {}).update(row)
    if thermal_family not in defaults:
        raise ValueError(f"Unsupported filament material {material!r}; configure a recognized material profile, no PLA fallback is allowed")
    base = defaults[thermal_family]
    for key in ("nozzle", "bed"):
        value = base.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or not 0 < float(value) <= 300:
            raise ValueError(f"Invalid configured {thermal_family} {key} temperature {value!r} °C")
    result, sources = {}, {}
    adjustments = material_adjustments(material)
    deltas = {"nozzle": adjustments["nozzle_delta"], "bed": adjustments["bed_delta"]}
    for key, field in (("nozzle", "settings_extruder_temp"), ("bed", "settings_bed_temp")):
        value = filament.get(field)
        # Spoolman stores "not set" as 0 or null: neither is an explicit operator temperature.
        if value is not None and not isinstance(value, bool) and isinstance(value, (int, float)) and value == 0:
            value = None
        if value is None:
            # The variant adjustment (#512) refines the family default only:
            # a temperature recorded on the Spoolman filament is explicit
            # operator/manufacturer data and is never adjusted.
            value = base[key] + deltas[key]
            sources[key] = (f"material default + {' + '.join(adjustments['variants'])} adjustment"
                            if adjustments["variant"] and deltas[key] else "material default")
        else:
            sources[key] = "Spoolman filament"
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or not 0 < float(value) <= 300:
            raise ValueError(f"Invalid {key} temperature {value!r} °C for {material}; expected a finite value from 1 to 300 °C")
        result[key] = float(value) if not float(value).is_integer() else int(value)
    # A plate's configured or documented temperature is the most specific bed target;
    # otherwise the Spoolman value and then the material default remain intact.
    from . import build_plate
    resolved_plate = build_plate.bed_temperature_for_config(config, thermal_family)
    if resolved_plate is not None:
        result["bed"], sources["bed"] = resolved_plate
    return family, result, sources


def _resolve_slice_temperatures(state, filament=None, fetch_filament=None, stored_ok=True,
                                printer_model=None, printer_id=None, config=None):
    """Nozzle/bed targets for slicing the job's selected spool, resolved from that spool.

    The stored temps_c is a printer-wide record: `set --spool` writes it, but slot
    selection, active-spool sync and Spoolman slot sync change the spool without it.
    It is used only when its temperature_resolution names this exact spool and
    material, whether or not the caller prefetched the spool's filament (P2-273).
    Every other record (a resolution for another spool or material, the
    "resolved per slice" markers that seeding and spool sync write, or no
    resolution at all) is resolved again from the material defaults, the
    variant adjustment (#512) and the spool's Spoolman temperatures. ``filament`` is
    the spool's Spoolman filament when the caller already has it; ``fetch_filament`` is
    called for it only when needed (Spoolman is advisory: None means defaults).
    ``stored_ok=False`` always resolves (a slot spool other than the active one).
    Returns (temps_c, temperature_resolution). Unknown materials raise; no PLA fallback.
    """
    printer_id = printer_id or state.get("printer_id")
    plate_config = printer_view(config, printer_id)
    spool = state.get("spool") or {}
    material = spool.get("material")
    stored, resolution = state.get("temps_c"), state.get("temperature_resolution") or {}
    if not material:
        if stored:
            return dict(stored), resolution  # _material_temperature_contract reports the missing material
        raise RuntimeError("selected spool has no material; cannot determine safe temperatures")
    if stored_ok and stored and isinstance(resolution, dict) \
            and resolution.get("material") == material \
            and resolution.get("spoolman_id") == spool.get("spoolman_id"):
        # A plate's explicit bed temperature outranks a spool-attested bed
        # target, while the stored nozzle remains valid for this exact spool.
        from . import build_plate
        thermal_family = material_family(material).split("-", 1)[0]
        resolved_plate = build_plate.bed_temperature_for_config(plate_config, thermal_family)
        if resolved_plate is None:
            return dict(stored), resolution
        plate_bed, bed_source = resolved_plate
        temperatures = {**stored, "bed": plate_bed}
        resolution = dict(resolution)
        layers = dict(resolution.get("layer_temperatures") or {})
        layers["bed"] = plate_bed
        layers["bed_initial_layer"] = plate_bed
        sources = dict(resolution.get("sources") or {})
        sources["bed"] = bed_source
        resolution.update(layer_temperatures=layers, sources=sources,
                          source=" / ".join(dict.fromkeys(sources.values())))
        return temperatures, resolution
    if filament is None and fetch_filament is not None and spool.get("spoolman_id") is not None:
        try:
            filament = fetch_filament(spool["spoolman_id"])
        except Exception:
            filament = None
        if filament is not None and not same_material(filament.get("material"), material):
            filament = None  # a different material on file: the slot record decides, at its defaults
    if filament and filament.get("material") and not same_material(filament["material"], material):
        filament = None
    try:
        family, targets, sources = resolve_material_temperatures(
            material, filament or {}, config=plate_config)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    # Orca vendor temperatures are the material defaults when available; explicit
    # Spoolman/operator values remain authoritative. Keep normal and initial-layer
    # targets together so slicing and artifact verification share one resolution.
    # The caller passes the active adapter's model explicitly. State is persisted across
    # adapter changes and may contain a stale printer_model, so it is never authoritative.
    if printer_model is None:
        printer_model = (plate_config.get("printer") or {}).get("model")
    model = printer_model
    targets.update({"nozzle_initial_layer": targets["nozzle"], "bed_initial_layer": targets["bed"]})
    try:
        import math
        from . import orca_profile_db, filament_type as _ftype
        ftype = _ftype.from_spoolman_filament(filament) if filament else None
        if ftype is None or ftype.family is None:
            ftype = _ftype.from_text(material, spool.get("name") or spool.get("color"))
        nozzle_dia = (state.get("nozzle") or {}).get("diameter_mm")
        # The Orca vendor DB is only authoritative for Flashforge profiles in this
        # resolver. Other adapter templates may carry stale printer identity in state;
        # never apply a foreign vendor's material defaults to them.
        if model and str(model).startswith("flashforge.") and nozzle_dia and family != "PLA":
            from . import orca_profile_db
            from .. import printers as _printers
            template = _printers.get(model, settings.current()).templates_dir() / "machine.json"
            machine = json.loads(template.read_text(encoding="utf-8"))
            preset = orca_profile_db.printer_preset(
                machine.get("printer_model"), float(nozzle_dia), preferred=machine.get("name"))
            brand = spool.get("brand") or (filament or {}).get("vendor")
            vendor = orca_profile_db.resolve(preset, ftype, brand=brand) if preset else None
            if vendor is not None:
                for key, fields in {
                    "nozzle": ("nozzle_temperature", "nozzle_temperature_initial_layer"),
                    "bed": ("hot_plate_temp", "textured_plate_temp", "cool_plate_temp"),
                }.items():
                    if not str(sources.get(key, "")).startswith("material default"):
                        continue
                    # Prefer the active machine plate target, with other Orca plate
                    # variants as a safe fallback. Initial nozzle target defaults to normal.
                    bed_field = next((f for f in fields if vendor.get(f) is not None
                                      and str(vendor.get(f)).strip() not in {"0", "0.0"}), fields[0])
                    raw_normal = vendor.get(bed_field) if key == "bed" else vendor.get(fields[0])
                    initial_key = (bed_field if key == "bed" else fields[0]) + "_initial_layer"
                    raw_initial = vendor.get(initial_key)
                    for suffix, raw in (("", raw_normal), ("_initial_layer", raw_initial if raw_initial is not None else raw_normal)):
                        if raw is None:
                            continue
                        try:
                            value = float(raw)
                            if not math.isfinite(value) or not 0 < value <= 300:
                                raise ValueError("temperature outside supported range")
                        except (ValueError, TypeError):
                            logger.warning("ignoring invalid vendor %s temperature %r", key, raw)
                            continue
                        target_key = key + suffix
                        targets[target_key] = int(value) if value.is_integer() else value
                        sources[key] = f"vendor profile ({vendor.name})"
                # Bed profiles use the same initial target when present; otherwise normal.
                if str(sources.get("bed", "")).startswith("material default"):
                    bed_field = next((f for f in ("hot_plate_temp", "textured_plate_temp", "cool_plate_temp")
                                      if vendor.get(f) is not None), None)
                    if bed_field and str(vendor.get(bed_field)).strip() not in {"0", "0.0"}:
                        raw_initial = vendor.get(bed_field + "_initial_layer")
                        if raw_initial is not None:
                            try:
                                value = float(raw_initial)
                                if math.isfinite(value) and 0 < value <= 300:
                                    targets["bed_initial_layer"] = int(value) if value.is_integer() else value
                                    sources["bed"] = f"vendor profile ({vendor.name})"
                            except (ValueError, TypeError):
                                logger.warning("ignoring invalid vendor initial bed temperature %r", raw_initial)
    except (OSError, RuntimeError, ValueError, TypeError, orca_profile_db.ProfileDatabaseError):
        logger.warning("vendor profile temperatures were not applied; material defaults stand", exc_info=True)
    # The configured plate target governs both regular and initial-layer bed
    # temperatures, even when a vendor profile supplied a distinct first-layer value.
    from . import build_plate
    resolved_plate = build_plate.bed_temperature_for_config(plate_config, family.split("-", 1)[0])
    if resolved_plate is not None:
        plate_bed, bed_source = resolved_plate
        targets["bed"] = plate_bed
        targets["bed_initial_layer"] = plate_bed
        sources["bed"] = bed_source
    return ({"nozzle": targets["nozzle"], "bed": targets["bed"]},
            {"material_family": family, "material": material, "spoolman_id": spool.get("spoolman_id"),
             "layer_temperatures": {"nozzle": targets["nozzle_initial_layer"],
                                    "bed": targets["bed_initial_layer"]},
             "sources": sources,
             "source": " / ".join(dict.fromkeys(sources.values()))})


# A per-job bed target (#2130): the Web UI print API slices one job at a
# bed temperature the caller names, without touching the saved material
# defaults, Spoolman or the hardware record. slice_job puts it on the
# state it loaded for that job; every temperature resolution of that
# state (the single-spool slice, the slot paths, the post-slice check)
# then answers with it, so the slicer profile, the recorded provenance and
# launch verification all agree on one bed target.
JOB_BED_OVERRIDE_KEY = "job_bed_override_c"
JOB_BED_OVERRIDE_SOURCE = "job override"


def job_bed_override(value):
    """The validated per-job bed target in °C, or None when the job names none.

    Refuses a value that is not a finite number from 1 to 300 °C (the same
    range the material temperature contract accepts). The printer's own
    heater ceiling is enforced where the value comes in (the Web UI print
    API) and again at launch by the mechanical-limit checks.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(float(value)) or not 1 <= float(value) <= 300:
        raise ValueError(f"invalid job bed temperature {value!r} °C; expected a finite value from 1 to 300 °C")
    value = float(value)
    return int(value) if value.is_integer() else value


def with_job_bed_override(state, job):
    """``state`` carrying ``job``'s per-job bed target, or ``state`` itself when it names none."""
    bed = job_bed_override((job or {}).get("bed_override_c") if isinstance(job, dict) else None)
    if bed is None:
        return state
    return {**state, JOB_BED_OVERRIDE_KEY: bed}


def slice_temperatures(state, filament=None, fetch_filament=None, stored_ok=True,
                       printer_model=None, printer_id=None, config=None):
    """Nozzle/bed targets for slicing the job's selected spool (see _resolve_slice_temperatures).

    A state carrying a per-job bed target (with_job_bed_override) answers
    with that bed for the first layer and every later layer; the nozzle and
    every other field resolve exactly as without it.
    """
    temps, resolution = _resolve_slice_temperatures(
        state, filament, fetch_filament, stored_ok, printer_model, printer_id, config=config)
    bed = job_bed_override(state.get(JOB_BED_OVERRIDE_KEY)) if isinstance(state, dict) else None
    if bed is None:
        return temps, resolution
    resolution = dict(resolution or {})
    layers = dict(resolution.get("layer_temperatures") or {})
    layers.setdefault("nozzle", temps.get("nozzle"))
    layers["bed"] = bed
    sources = dict(resolution.get("sources") or {})
    sources["bed"] = JOB_BED_OVERRIDE_SOURCE
    resolution.update(layer_temperatures=layers, sources=sources,
                      source=next(iter(set(sources.values()))) if len(set(sources.values())) == 1
                      else "material default / Spoolman filament / vendor profile / job override")
    temps = {**temps, "bed": bed}
    if "bed_initial_layer" in temps:  # a stored record can carry its own first-layer bed
        temps["bed_initial_layer"] = bed
    return temps, resolution

# One filament profile per slot of a multicolor job. Orca emits an M104 for each tool change (the
# wipe tower / filament-change sequence sets the new filament's nozzle_temperature), so a single
# heater follows the slots, but it cannot wait for a large swing mid-print: a job whose slots
# resolve to nozzle targets further apart than this is refused on a printer with one heater.
# The bed is one plate for the whole job, so its slots must agree on the same bound.
MULTICOLOR_TEMPERATURE_TOLERANCE_C = 10


def _is_active_spool(state, record):
    """True when a slot record is the active spool itself (same spool and material): only then does the
    printer-wide temps_c describe it. Any other slot spool is resolved from its own filament."""
    spool = state.get("spool") or {}
    norm = lambda m: " ".join(str(m or "").split()).casefold()  # noqa: E731
    return (record.get("spoolman_id") == spool.get("spoolman_id")
            and norm(record.get("material")) == norm(spool.get("material")))


def multicolor_slot_temperatures(state, slots, fetch_filament=None, *, shared_heater=True, label="slot",
                                 reference_material=None, printer_id=None, config=None, positions=None):
    """Per-slot temperatures for one multicolor job, under the one rule every multi-filament printer follows.

    ``slots`` is the job's slot records (material, spoolman_id) in tool order. Rule: the job's spools
    must all be the same material family (PLA + Silk PLA + PLA+ is allowed, PLA + PETG is not), and
    each slot is sliced at its own spool's temperatures (slice_temperatures with that slot's spool).
    On a printer with one heater (``shared_heater``) the nozzle targets may differ by at most
    MULTICOLOR_TEMPERATURE_TOLERANCE_C; the bed is shared by every printer, so its targets must agree
    within the same bound. ``reference_material`` (the active spool) must be of that family too.
    Returns [(temps_c, resolution)] in slot order; otherwise raises a SliceRefusal (a RuntimeError)
    whose plain reason names each position (``positions``: the physical slot or toolhead number of
    each record, default 1..n) with its material or temperature.
    """
    records = [dict(slot) for slot in slots]
    labels = [str(r.get("material") or "") for r in records]
    families = {material_family(m) for m in labels + ([str(reference_material)] if reference_material else [])}
    if len(families) > 1:
        from .slice_refusal import SliceRefusal
        named = ", ".join(f"{label} {i} {display_material(m) if m else 'no material'}"
                          for i, m in zip(positions or range(1, len(labels) + 1), labels))
        raise SliceRefusal(
            "mixed materials in one job: " +
            ", ".join(dict.fromkeys(labels + ([str(reference_material)] if reference_material else []))) +
            ". Only finishes of one material family (PLA with Silk PLA or PLA+) can share a "
            "job; slice each material separately",
            plain=(f"This job mixes materials that cannot print on one plate ({named}), so I stopped "
                   "before slicing. One plate has one bed temperature, and only finishes of one "
                   "material family (PLA with Silk PLA or PLA+) can share it."),
            next_step=f"Pick spools of one material family for every {label} this job uses, "
                      "or print each material as its own job.")
    spool = state.get("spool") or {}
    eff_printer_id = printer_id or state.get("printer_id")
    out = []
    for record in records:
        slot_state = {**state, "spool": {**spool, "spoolman_id": record.get("spoolman_id"),
                                         "material": record.get("material"), "name": record.get("name")}}
        out.append(slice_temperatures(slot_state, None, fetch_filament,
                                      stored_ok=_is_active_spool(state, record),
                                      printer_id=eff_printer_id, config=config))
    for key, shared, noun in (("nozzle", shared_heater, "nozzle"), ("bed", True, "bed")):
        if not shared:
            continue
        values = [float(temps[key]) for temps, _ in out]
        if max(values) - min(values) > MULTICOLOR_TEMPERATURE_TOLERANCE_C:
            from .slice_refusal import SliceRefusal
            detail = ", ".join(f"{label} {i} {r.get('material')} {temps[key]:g} C"
                               for i, (r, (temps, _)) in enumerate(zip(records, out), 1))
            shown = ", ".join(f"{label} {i} {r.get('material')} {temps[key]:g} °C" for i, (r, (temps, _))
                              in zip(positions or range(1, len(records) + 1), zip(records, out)))
            what = "one heater" if key == "nozzle" else "one bed"
            raise SliceRefusal(
                f"the {noun} temperatures of this job's spools differ by more than "
                f"{MULTICOLOR_TEMPERATURE_TOLERANCE_C} C ({detail}); {what} "
                "cannot follow that safely. Use spools with closer temperatures, or slice them separately",
                plain=(f"The {noun} temperatures of this job's spools are more than "
                       f"{MULTICOLOR_TEMPERATURE_TOLERANCE_C} °C apart ({shown}), and {what} cannot follow "
                       "that safely, so I stopped before slicing."),
                next_step="Pick spools whose temperatures are closer, or print them as separate jobs.")
    return out


def recorded_nozzle_type(state, adapter=None, view=None):
    """The canonical nozzle type a job on this state's printer is sliced and checked against (#2232).

    The hardware record's type, else this printer's configured type, else its model default
    (hardware.fitted_nozzle_type): the same answer the slice used, so a check never computes another
    nozzle-type temperature offset than the one in the G-code. The printer is the adapter's, else
    the one the state names, else the default printer. With no layer naming a type the answer is
    brass, the softest nozzle: the lowest ceiling and no abrasive filament, never a hardened guess.
    """
    from . import hardware
    from .nozzle import NozzleError
    try:
        return hardware.fitted_nozzle_type(state if isinstance(state, dict) else {}, adapter=adapter, view=view)
    except NozzleError:
        return "brass"


# The GcodeLines anchor for the tool-line header question, which does not start
# with a fixed literal; offline verification declares it in its one scan (#1153 item 7).
TOOL_LINE_ANCHOR = Anchor(r"[ \t]*T\d")


def _header_numbers(text, key, lines=None):
    """The numbers of an Orca config line (`; nozzle_temperature = 220,210`), or [] when absent or not numeric."""
    pattern = rf"^; {re.escape(key)} = (.+)$"
    match = lines.search(pattern, f"; {key} = ") if lines is not None else re.search(pattern, text or "", re.M)
    try:
        return [float(piece) for piece in match.group(1).split(",")] if match else []
    except ValueError:
        return []


def gcode_tool_temperatures(state, materials, text, fetch_filament=None, lines=None, config=None):
    """Temperatures a multi-filament G-code must carry, checked per tool against its own header, or None.

    The header lists each filament's nozzle target (already raised by the nozzle-type offset). Every
    tool the file uses must carry what a slot spool holding that material resolves to, and the
    filament that heats the nozzle at the start (the first T command, else T0) sets the job's
    nozzle temperature. None when the header does not list one target per filament (not Orca output): the
    caller then keeps the active spool's targets.

    ``lines`` is the caller's GcodeLines scan of ``text`` (offline verification, #1153 item 7): the same
    lookups, answered from that one scan instead of a pass each.
    """
    from .nozzle import effective_nozzle_temperature
    listed = [" ".join(str(m).split()) for m in materials]
    header = (_header_numbers(text, "nozzle_temperature_initial_layer", lines)
              or _header_numbers(text, "nozzle_temperature", lines))
    if len(header) != len(listed):
        return None
    tool_pattern = r"^[ \t]*T(\d+)\b"
    found = (lines.findall(tool_pattern, TOOL_LINE_ANCHOR) if lines is not None
             else re.findall(tool_pattern, text or "", re.M))
    tools = [int(n) for n in found]
    start = min(tools[0] if tools else 0, len(listed) - 1)
    used = {t for t in tools if t < len(listed)} | {start}
    offset = effective_nozzle_temperature(recorded_nozzle_type(state, view=config), 200.0, config=config) - 200.0
    slots = [rec for rec in (state.get("filament_slots") or {}).values() if isinstance(rec, dict)]
    spool = state.get("spool") or {}
    resolved = {}
    for tool in sorted(used):
        label, shown = listed[tool], header[tool]
        norm = lambda m: " ".join(str(m or "").split()).casefold()  # noqa: E731
        # The slot spools holding exactly this label decide; the family only when no slot holds it.
        holders = ([rec for rec in slots if norm(rec.get("material")) == norm(label)]
                   or [rec for rec in slots if same_material(rec.get("material"), label)])
        ids = sorted({rec.get("spoolman_id") for rec in holders}, key=str) or [spool.get("spoolman_id")]
        options = [slice_temperatures({**state, "spool": {**spool, "spoolman_id": sid, "material": label}},
                                      None, fetch_filament,
                                      stored_ok=_is_active_spool(state, {"spoolman_id": sid, "material": label}),
                                      config=config)[0]
                   for sid in ids]
        matching = [o for o in options if abs(float(o["nozzle"]) - (shown - offset)) <= 1e-3]
        if not matching:
            raise RuntimeError(f"G-code tool T{tool} ({label}) is set to {shown:g} C but its spool resolves to "
                               + " or ".join(f"{float(o['nozzle']) + offset:g} C" for o in options))
        # The bed is the matching spool's, not the first candidate's (P2-277):
        # options are sorted by spool id, and the spool whose nozzle target
        # the header carries need not be the lowest-numbered holder.
        resolved[tool] = {"nozzle": shown - offset, "bed": matching[0]["bed"]}
    nozzle = resolved[start]["nozzle"]
    # One plate heats the whole job: its target is the lowest-numbered tool's, the one orca_adapter sliced the bed at.
    return {"nozzle": int(nozzle) if float(nozzle).is_integer() else nozzle, "bed": resolved[min(resolved)]["bed"]}


def _job_map_spool_ids(state, text, lines=None):
    """The spool ids an artifact's tool map (gcode.tool_map) names, in tool order.

    The map is the artifact's own record of what it was sliced for: an
    entry carries the spool id directly, or only the physical slot, whose
    bound spool the slot record supplies. An unreadable map names nothing.
    An absent one names nothing either, except on a state
    with_artifact_spool filled from the job's selected slot: a
    stock-firmware artifact carries no map, and ``job_spool_ids`` names that
    slot's spool in its place. A file sliced before 2.4.0 (old map line
    only) raises tool_map.StaleToolMap: reslice it.
    """
    try:
        parsed = tool_map.parse(text, lines)
    except tool_map.StaleToolMap:
        raise
    except tool_map.ToolMapError:
        return []
    if parsed is None:
        return list(state.get("job_spool_ids") or [])
    slots = state.get("filament_slots") or {}
    ids = []
    for value in parsed.values():
        sid = value.get("spoolman_id")
        if sid is None and value.get("physical_slot") is not None:
            sid = (slots.get(str(value["physical_slot"])) or {}).get("spoolman_id")
        if sid is not None and sid not in ids:
            ids.append(sid)
    return ids


def gcode_temperatures(state, materials, fetch_filament=None, text=None, lines=None, config=None):
    """The temperatures a G-code sliced for ``materials`` (its filament_type list) must carry,
    resolved for the same spool slice_temperatures used: the spool the artifact's
    tool map names when it names exactly one, else the active spool when its
    material is the G-code's, else the one slot spool holding that material, else the
    material defaults.
    A multi-filament G-code (``text`` given) is checked per tool against its own header instead
    (gcode_tool_temperatures). Two slot spools with that material and different targets are
    ambiguous and refuse.
    ``lines`` (a GcodeLines scan of ``text``) answers the header lookups from the caller's one scan.
    """
    labels = {" ".join(str(m).split()) for m in materials or () if str(m).strip()}
    spool = state.get("spool") or {}
    if text is not None and len([m for m in materials or () if str(m).strip()]) > 1:
        per_tool = gcode_tool_temperatures(state, [m for m in materials if str(m).strip()], text, fetch_filament,
                                           lines=lines, config=config)
        if per_tool is not None:
            return per_tool
    def resolve_for(spool_state, stored_ok=True):
        temps, resolution = slice_temperatures(spool_state, None, fetch_filament, stored_ok=stored_ok,
                                               config=config)
        resolution = resolution or {}
        layers = resolution.get("layer_temperatures") or {}
        result = dict(temps)
        sources = resolution.get("sources") or {}
        if layers.get("nozzle", temps["nozzle"]) != temps["nozzle"] or str(sources.get("nozzle", "")).startswith("vendor profile"):
            result["nozzle_initial_layer"] = layers.get("nozzle", temps["nozzle"])
        if layers.get("bed", temps["bed"]) != temps["bed"] or str(sources.get("bed", "")).startswith("vendor profile"):
            result["bed_initial_layer"] = layers.get("bed", temps["bed"])
        return result

    if len(labels) != 1:
        return resolve_for(state)
    label = labels.pop()
    mapped = _job_map_spool_ids(state, text, lines)
    if len(mapped) == 1:
        # The artifact names the one spool it was sliced for (P2-272):
        # resolve that spool, not whichever spool is active now — launch
        # synchronizes the active spool only after verification, so the
        # active spool merely holding the same material proves nothing.
        sid = mapped[0]
        return resolve_for({**state, "spool": {**spool, "spoolman_id": sid, "material": label}},
                           stored_ok=sid == spool.get("spoolman_id"))
    ids = sorted({rec.get("spoolman_id") for rec in (state.get("filament_slots") or {}).values()
                  if isinstance(rec, dict) and " ".join(str(rec.get("material") or "").split()).casefold()
                  == label.casefold()}, key=str)
    if not ids or spool.get("spoolman_id") in ids:
        # The active spool holds it, or no slot does (a single-spool printer): slice_model sliced
        # the active spool, so resolve the same way.
        return resolve_for(state)
    # Another slot's spool(s): resolve each from its own profile, then refuse ambiguity.
    resolved = [resolve_for({**state, "spool": {**spool, "spoolman_id": sid, "material": label}},
                            stored_ok=False) for sid in ids]
    if any(r != resolved[0] for r in resolved):
        raise RuntimeError(f"slots holding {label} resolve to different temperatures; reslice from one slot")
    return resolved[0]


# The temperature_resolution a verification fill carries: it names no material
# family, so _material_temperature_contract checks only that the material is a
# known one, and the stored printer-wide temperatures attest nothing for it.
ARTIFACT_SPOOL_RESOLUTION = {"source": "active spool empty; verified on the job's slot spool, resolved per slice"}


def with_artifact_spool(state, text, lines=None, slot=None):
    """state whose empty active-spool record is filled from the slot spool(s) this job was sliced on.

    The active-spool record is legitimately empty after an unassign or on a
    fresh install; launch sync (print_now._sync_active_spool) fills it only
    after verification. The spools come from the artifact's own
    tool map, else from ``slot`` (the job's selected physical
    slot: a stock-firmware artifact carries no map). Every named spool must
    have a slot record with a material; the first in tool order fills the
    record's name and material, so verification reads the material the slice
    used instead of refusing with "selected spool has no material"
    (2.3.4, 2026-11-15).

    The fill deliberately leaves out ``spoolman_id`` and replaces the
    temperature resolution (#1524 review): the stored temps_c is the
    printer-wide record, not this spool's, so gcode_temperatures must resolve
    the slot spool afresh, exactly as slice_model did. A record that already
    names a material is returned untouched: a real mismatch is still reported.
    """
    spool = state.get("spool") or {}
    if spool.get("material"):
        return state
    slots = state.get("filament_slots") or {}
    records = []
    mapped = _job_map_spool_ids(state, text, lines)
    if mapped:
        for sid in mapped:
            record = next((r for r in slots.values()
                           if isinstance(r, dict) and r.get("spoolman_id") == sid and r.get("material")), None)
            if record is None:
                return state
            records.append(record)
    elif slot is not None:
        record = slots.get(str(slot)) or slots.get(slot)
        if not isinstance(record, dict) or not record.get("material"):
            return state
        records.append(record)
    if not records:
        return state
    first = records[0]
    filled = {**state, "spool": {**spool, "name": first.get("name"), "material": first["material"]},
              "temperature_resolution": dict(ARTIFACT_SPOOL_RESOLUTION)}
    if not mapped and first.get("spoolman_id") is not None:
        # No map: name the slot's spool for gcode_temperatures, so four PLA
        # slots with different Spoolman temperatures resolve this one exactly
        # instead of refusing as ambiguous (#1524 review).
        filled["job_spool_ids"] = [first["spoolman_id"]]
    return filled


def recorded_nozzle_diameter(state):
    """The installed nozzle diameter this hardware record names, in mm, or None.

    None when the record carries no nozzle, or a diameter that is not a finite number above zero.
    There is no fallback: neither the model's stock size nor the configured one stands in for a
    nozzle nobody recorded, so a caller that needs the diameter refuses on None.
    """
    nozzle = (state or {}).get("nozzle")
    value = nozzle.get("diameter_mm") if isinstance(nozzle, dict) else None
    if value is None or isinstance(value, bool):
        return None
    try:
        diameter = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return diameter if math.isfinite(diameter) and diameter > 0 else None


def _material_temperature_contract(state):
    """Validate that the selected material is known and matches the temperatures' resolution."""
    material = (state.get("spool") or {}).get("material")
    if not material:
        raise RuntimeError("selected spool has no material; cannot determine safe temperatures")
    resolution = state.get("temperature_resolution")
    if resolution and resolution.get("material_family"):
        if resolution["material_family"] != material_family(material):
            raise RuntimeError("stored temperature material does not match selected spool")
        return
    # A resolution without material_family is the "resolved per slice" marker that seeding,
    # slot sync and launch sync write; it names no material, so it cannot mismatch one. Fall
    # through to the recognised-material check instead of refusing every slice (2.2.3, Discord
    # 2026-10-31). This only validates material recognition; it never substitutes PLA for
    # another family.
    family = material_family(material)
    aliases = {"FLEXIBLE": "TPU", "NYLON": "PA", "POLYAMIDE": "PA"}
    family = aliases.get(family, family)
    config = settings.current()
    if family not in config.get("material_temps", DEFAULT_MATERIAL_TEMPS):
        raise RuntimeError(f"Unsupported filament material {material!r}; no PLA fallback is allowed")


def _settings(data=None):
    if data is not None:
        return data
    from ..runtime import _config
    return _config.cfg()


def state_root(data=None):
    """The state folder: STATE_ROOT when set, else <state_home>/state (of ``data``, or this process)."""
    if STATE_ROOT is not None:
        return Path(STATE_ROOT)
    return settings.state_dir(_settings(data))


def default_printer_id(data=None):
    """The roster's default printer, resolved through the same settings as state_root()."""
    return settings.default_printer_id(_settings(data))


def state_path(printer_id=None, *, data=None):
    """The hardware record for one printer: <state>/printers/<id>/printer_hardware.json.

    The one resolver for every reader and writer (printer_state, spool_sync,
    the listener, the doctor). No printer named: the default printer. The
    $PRINTER_HARDWARE_STATE override, when set, wins for every printer.
    ``data`` resolves against one settings dict (the doctor's) instead of
    this process's.
    """
    override = os.environ.get(HARDWARE_ENV)
    if override:
        return Path(override)
    return state_root(data) / "printers" / str(printer_id or default_printer_id(data)) / "printer_hardware.json"


def refuse_stranded_record(path, *, data=None):
    """Raise when ``path`` is missing because the record is still at the pre-2.4 root (#1817).

    Without this a load would fail as a plain missing file, or a caller that
    seeds on a missing record would start the printer empty while the real
    record (loaded spools, nozzle, z-offset) sits unread at the root.
    """
    from .. import state_layout
    if os.environ.get(HARDWARE_ENV) or Path(path).exists() or Path(path) != state_path(data=data):
        return
    message = state_layout.stranded_error(state_root(data), default_printer_id(data), "printer_hardware.json")
    if message:
        raise state_layout.StrandedStateError(message)


def load(printer_id=None):
    path = state_path(printer_id)
    refuse_stranded_record(path)
    with open(path) as f:
        state = json.load(f)
    # A loaded slot with no color code gets one derived from its name (or a
    # neutral default it says out loud), never overwriting a valid hex. The
    # next save persists it; the listener upgrades it from Spoolman or the
    # printer's own report when those answer.
    from .filament_color import adopt_renamed_slots_key, fill_missing_slot_hexes
    adopt_renamed_slots_key(state)
    fill_missing_slot_hexes(state)
    _apply_moonraker_url(state, printer_id)
    return state


def _apply_moonraker_url(state, printer_id):
    """Give a record the Moonraker URL its printer's settings name.

    Every Moonraker reader (the pre-start idle check, print-now, the readiness
    check) reads ``state["moonraker_url"]``. Seeded records carry it, but a
    record written by hand or by an older tool may not, and the start then
    failed closed on a bare KeyError ('moonraker_url') that read as a printer
    problem (Snapmaker U1, 2026-12-17). The printer's address lives in
    settings, so the value is taken from there in memory. That includes a
    record that names another URL (#2230): every record is seeded with the
    address of the day, so after an address change in settings the upload and
    start went to the old address while status, pause and cancel went to the
    new one, and two printers that swapped addresses started each other's
    jobs. The stored URL is used only when settings name none.
    """
    if not isinstance(state, dict):
        return
    try:
        view = settings.view_for(printer_id) if printer_id else settings.current()
        url = str(((view or {}).get("services") or {}).get("moonraker_url") or "").strip()
    except Exception:  # no roster entry or unreadable settings: leave the record as stored
        logger.debug("could not read the Moonraker URL from settings for %r", printer_id, exc_info=True)
        return
    if url:
        state["moonraker_url"] = url


def atomic_write_json(target, data):
    """Write JSON to `target` so a crash leaves the old file or the whole new one.

    Unique same-directory temp file (a shared "<file>.tmp" let two writers
    interleave), flush + fsync, then rename. Atomic, not isolated: wrap a
    read-modify-write in `hardware_lock`.
    """
    import tempfile
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            logger.debug("Best-effort recovery from OSError", exc_info=True)
        raise


_LOCK_DEPTH = threading.local()


@contextlib.contextmanager
def hardware_lock(printer_id=None, path=None, timeout=30.0):
    """Interprocess lock around one hardware record's read-modify-write.

    flock on a sibling `<record>.lock` file (released by the kernel if the
    holder dies, so there is no stale-lock recovery). Re-entrant within a
    thread. Raises TimeoutError rather than hanging. Spoolman and the printer
    are separate systems: this serializes local record updates only.
    """
    target = Path(path) if path is not None else state_path(printer_id)
    key = str(target)
    held = getattr(_LOCK_DEPTH, "held", None)
    if held is None:
        held = _LOCK_DEPTH.held = {}
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    import fcntl, time
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"hardware record {target} is locked by another process")
                time.sleep(0.02)
        held[key] = 1
        try:
            yield
        finally:
            held.pop(key, None)
    finally:
        os.close(fd)


def update(mutate, printer_id=None):
    """Locked load -> mutate(state) -> save. Returns the saved state."""
    with hardware_lock(printer_id):
        st = load(printer_id)
        result = mutate(st)
        if result is not None:
            st = result
        save(st, printer_id)
        return st


def save(st, printer_id=None):
    atomic_write_json(state_path(printer_id), st)


def _model_nozzle_default(view=None):
    """The nozzle type the printer model ships with: the configured/model [printer] nozzle_type,
    else None (unknown). Used to resolve a "stock" record to something the model really has."""
    try:
        return ((view if view is not None else settings.current()).get("printer") or {}).get("nozzle_type") or None
    except Exception:
        return None


def _seed_nozzle_type(printer, view):
    """The nozzle type a new record starts with: the model's own stock type when known (its
    configured/model default, else the first type it supports), else "stock" (unconfirmed,
    which refuses abrasive filament until the operator records the real nozzle)."""
    declared = printer.get("nozzle_type") or _model_nozzle_default(view)
    if declared:
        return declared
    try:
        return printers.get(printer["model"], view).supported_nozzle_types[0]
    except Exception:
        return "stock"


def seed_hardware_record(printer_id, view=None):
    """Create a newly onboarded printer's first hardware record (#537).

    Nothing else creates one: records otherwise appear only as a side
    effect of state-writing flows, and ``load``/``check`` raise on a
    missing file — so a printer added to the roster without a record could
    never pass readiness or bind a first spool. The seed carries only what
    the printer's own settings view already states (identity, bed, height,
    the configured nozzle size, the PLA temperature defaults, the Moonraker
    URL for the Moonraker check path) plus an empty spool and empty IFS
    slots: no spool is claimed loaded, no offset is marked verified. An
    existing record is never overwritten. Returns True when a record was
    created.
    """
    if state_path(printer_id).exists():
        return False
    refuse_stranded_record(state_path(printer_id))
    view = view if view is not None else settings.view_for(printer_id)
    save(_seed_record(view, printer_id), printer_id)
    return True


def _seed_record(view, printer_id):
    """The minimal truthful first record for one printer, from its settings view alone."""
    printer = view["printer"]
    pla = (view.get("material_temps") or {}).get("PLA") or DEFAULT_MATERIAL_TEMPS["PLA"]
    return {
        "printer": printer.get("name") or printer_id,
        "moonraker_url": (view.get("services") or {}).get("moonraker_url") or "",
        "bed_mm": [float(v) for v in printer["bed_mm"]],
        "max_print_height_mm": float(printer["max_print_height_mm"]),
        "nozzle": {"diameter_mm": float(printer["nozzle_diameter_mm"]), "type": _seed_nozzle_type(printer, view),
                   "installed": datetime.date.today().isoformat()},
        "temps_c": {"nozzle": pla["nozzle"], "bed": pla["bed"]},
        "temperature_resolution": {"source": "seed; resolved per slice"},
        "spool": {},
        "filament_slots": {},
    }


def provision_default_record(view=None):
    """Create the default printer's first hardware record on a fresh install (P1-7).

    A clean install has no record at all, and every pipeline command —
    including ``printer_state set``, which loads before it saves — failed on
    the missing file, so the mandatory state could only appear by
    hand-writing JSON. The seed is the same minimal record guided onboarding
    writes for a newly added printer (#537), written to the default printer's
    own <state>/printers/<id>/printer_hardware.json. An existing record is
    never overwritten, and a record still at the pre-2.4 root is refused with
    the move that fixes it rather than shadowed by an empty seed. Returns
    True when a record was created.
    """
    default_id = default_printer_id()
    return seed_hardware_record(default_id, view)


def _get(url, data=None, method=None, timeout=6):
    # Moonraker-only transport (every caller passes a Moonraker URL), so it
    # goes through the one helper and carries the API key (#1466).
    from .. import moonraker
    return moonraker.url_json(url, data=data, method=method, timeout=timeout,
                              headers={"Content-Type": "application/json"}, moonraker=True)


# ZMod's AD5X colour-change purge, the saved variable use_trash_on_print
# (SAVE_ZMOD_DATA USE_TRASH_ON_PRINT=n; https://wiki.zmod.link/Global/ and
# https://wiki.zmod.link/AD5X/):
#   0 "Nopoop": ZMod does not purge into the trash chute; the slicer must purge
#     into the prime tower (Orca "Purge in prime tower", flush volumes).
#   1 default: ZMod purges into the trash chute on every colour change.
#   2 slicer-controlled poop: ZMod parks at the chute and the slicer's own
#     change-filament G-code purges there (ZMod's Orca profiles only).
PURGE_MODES = {0: "nopoop (slicer purges into the prime tower)",
               1: "trash chute (ZMod purges on color change)",
               2: "slicer-controlled poop (ZMod profile G-code purges)"}


def purge_mode(variables):
    """use_trash_on_print from a save_variables dict: 0, 1 or 2, else None (missing or unknown)."""
    value = variables.get("use_trash_on_print") if isinstance(variables, dict) else None
    return value if type(value) is int and value in PURGE_MODES else None


def read_purge_mode(st):
    """The live ZMod purge mode for st's printer, or None when Moonraker cannot say.

    An authentication failure (401/403 on a key-protected Moonraker) is NOT
    folded into None (#1466): it raises MoonrakerAuthError, because "could
    not confirm" and "the key is wrong" need different answers at the
    launch gate.
    """
    from .. import moonraker
    url = (st or {}).get("moonraker_url")
    if not url:
        return None
    try:
        status = _get(f"{url}/printer/objects/query?save_variables")["result"]["status"]
        return purge_mode((status.get("save_variables") or {}).get("variables"))
    except moonraker.MoonrakerAuthError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        # Transport and payload-shape failures only (#1467): this feeds the
        # towerless launch gate, which treats None as "could not confirm", so
        # the cause is logged instead of swallowed. A programming error in the
        # try body is not a transport failure and still raises.
        logger.warning("could not read the live purge mode from %s (%s: %s); "
                       "treating the purge mode as unknown", url, type(exc).__name__, exc)
        return None


def sync_klipper_nozzle(moonraker_url, nozzle_diameter):
    """Update nozzle_diameter in printer.cfg via Moonraker upload API and restart Klipper."""
    from .. import moonraker as _moonraker
    cfg_url = f"{moonraker_url}/server/files/config/printer.cfg"
    with _moonraker.open_url(cfg_url, timeout=10, moonraker=True) as r:
        content = r.read().decode("utf-8")

    pattern = r"^(nozzle_diameter\s*:\s*)([0-9.]+)"
    match = re.search(pattern, content, flags=re.MULTILINE)
    if not match:
        raise ValueError("Could not find nozzle_diameter in printer.cfg")

    current_val = float(match.group(2))
    if abs(current_val - nozzle_diameter) < 1e-4:
        return False

    new_content = re.sub(pattern, rf"\g<1>{nozzle_diameter:.3f}", content, count=1, flags=re.MULTILINE)

    boundary = "----KlipperConfigUploadBoundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="root"\r\n\r\n'
        f"config\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="printer.cfg"\r\n'
        f"Content-Type: text/plain\r\n\r\n"
        f"{new_content}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")

    upload_url = f"{moonraker_url}/server/files/upload"
    with _moonraker.open_url(upload_url, data=body, method="POST", timeout=15, moonraker=True,
                             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}) as r:
        pass

    restart_url = f"{moonraker_url}/printer/restart"
    with _moonraker.open_url(restart_url, data=b"{}", method="POST", timeout=10, moonraker=True,
                             headers={"Content-Type": "application/json"}) as r:
        pass

    return True


def pressure_advance_problems(st, live_pa):
    """Recorded pressure advance must match Klipper and belong to the installed nozzle."""
    rec = st.get("pressure_advance")
    if not rec:
        return []
    probs = []
    if rec.get("nozzle_installed") != (st.get("nozzle") or {}).get("installed"):
        probs.append(f"Pressure advance {rec.get('value')} was tuned for a different nozzle; retune it")
    try:
        if live_pa is not None and abs(float(live_pa) - float(rec["value"])) > 1e-4:
            probs.append(f"Klipper pressure_advance {live_pa} != recorded {rec['value']}")
    except (KeyError, TypeError, ValueError):
        probs.append("Recorded pressure advance is unreadable")
    return probs


def offset_authority_problems(st, variables, native):
    """Compare like-for-like stores; never substitute probe or another mode's offset."""
    import math
    def numeric(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    authority = st.get("calibration_authority") or {}
    mode = variables.get("display_off")
    if mode == 0:
        expected = (st.get("calibration_baseline") or {}).get("native_zProbeOffset")
        actual = (native.get("leftExtruderOffset") or {}).get("zProbeOffset")
        if authority.get("mode") != "native" or authority.get("operator_confirmed") is not True:
            return ["native calibration authority is not operator confirmed"]
        if not numeric(expected) or not numeric(actual) or abs(expected - actual) > 0.000001:
            return ["native zProbeOffset missing or differs from the operator-confirmed baseline"]
        return []
    if mode == 1:
        expected = st.get("z_offset_mm")
        actual = (variables.get("gcode_offsets") or {}).get("z")
        if (authority.get("mode") != "screenless" or authority.get("operator_confirmed") is not True
                or not st.get("z_offset_verified") or variables.get("load_zoffset") != 1
                or not numeric(expected) or not numeric(actual) or abs(expected - actual) > 0.000001):
            return ["screenless user offset has no verified matching authority; native calibration cannot substitute"]
        return []
    return ["calibration mode is unknown; no offset substitution permitted"]


def spoolman_url(st=None, printer_id=None):
    """The Spoolman base URL settings name, or "" when they name none.

    `services.spoolman_url` in settings (which includes the
    PRINT_HANDY__SERVICES__SPOOLMAN_URL and legacy SPOOLMAN_URL environment
    variables) is the operator's current configuration. With a printer_id,
    that printer's roster view is read instead, so an entry's own
    spoolman_url (an outside Spoolman, #1536) wins for that printer. A
    ``spoolman_url`` left in an old hardware record is never read: it once
    kept pointing at a decommissioned host (#235). ``st`` is not read.
    """
    try:
        data = settings.current()
        if printer_id:
            data = settings.view_for(printer_id, data)
        configured = (data.get("services") or {}).get("spoolman_url")
    except Exception:
        configured = None
    if isinstance(configured, str) and configured.strip():
        return configured.strip().rstrip("/")
    return ""


def _ams_disagreements(st, facts):
    """The Bambu printer's own AMS report (#307) against the configured spool record.

    Advisory only, on the #235 pattern: the decoded active tray (ams.py, surfaced on
    facts["bambu"]["ams"]) is an additional source next to the record, never a
    replacement for it — the configured record stays authoritative, so a disagreement
    is appended to facts["warnings"] to be shown, never silently resolved, and never
    a readiness problem. Colour is compared only when both sides are hex, and only a
    clear difference warns (filament_color.same_color), so FFFFFF against FAFAFA is quiet.
    The record side is the spool's hex, else its colour field when that is itself hex;
    a colour name is never compared against the printer's hex.
    """
    decoded = (facts.get("bambu") or {}).get("ams") or {}
    active = None
    if decoded.get("active_tray") == 254:  # the external spool is the active tray
        active = decoded.get("external")
    else:
        for unit in decoded.get("units") or []:
            for tray in unit.get("trays") or []:
                if tray.get("active"):
                    active = tray
    if not active or not active.get("present"):
        return
    spool = st.get("spool") or {}
    warnings = facts["warnings"]
    live_material, recorded_material = active.get("material"), spool.get("material")
    if (live_material and recorded_material
            and not same_material(live_material, recorded_material)):
        warnings.append(f"the printer reports its active Bambu tray holds {live_material}, "
                        f"but the recorded spool is {recorded_material}; the record is kept — "
                        "check what is loaded before printing")
    live_color = filament_color.first_hex(active.get("color"))
    recorded_color = filament_color.first_hex(spool.get("hex")) or filament_color.first_hex(spool.get("color"))
    if filament_color.same_color(live_color, recorded_color) is False:
        warnings.append(f"the printer reports its active Bambu tray color is #{live_color}, "
                        f"but the recorded spool color is #{recorded_color}; the record is kept")


def _live_spool_view(st, facts, warnings):
    """The record with Moonraker's live active spool in place of a stale cached one.

    printer_hardware.json can lag behind the printer: a host copy left over from a
    migration kept naming spool #7 long after Moonraker's active spool was #15, and
    the Spoolman lookup below then described the wrong spool. When Moonraker reports
    a different active spool, that live pointer wins for the Spoolman lookup and the
    disagreement is surfaced as a warning. The record on disk is never rewritten
    here, and nothing becomes a readiness problem (#235).
    """
    live = facts.get("moonraker_active_spool")
    recorded = (st.get("spool") or {}).get("spoolman_id")
    if live is None or isinstance(live, bool) or live == recorded:
        return st
    try:
        live = int(live)
    except (TypeError, ValueError):
        return st
    facts["effective_spool_id"] = live
    facts["effective_spool_source"] = "moonraker"
    warnings.append(f"the printer's live active spool is #{live}, but the recorded spool is "
                    f"#{recorded}; using the live spool #{live} for the Spoolman check — "
                    "the hardware record is stale")
    view = dict(st)
    # The cached name/material describe the stale spool; drop them so the live
    # spool is not reported as "renamed" against a different spool's label.
    view["spool"] = {"spoolman_id": live}
    return view


def _check_spoolman(st, warnings, facts):
    """The recorded spool against its Spoolman record; every outcome is a warning (#235).

    Spoolman is inventory/accounting, never a hardware gate: a lookup failure,
    timeout, missing record, archived spool or name drift must warn and let
    slicing and printing proceed on the recorded state (material, density and
    temperatures already live in printer_hardware.json). Nothing here appends
    to the caller's problems list.
    """
    spool_id = (st.get("spool") or {}).get("spoolman_id")
    base = spoolman_url(st)
    if not base or spool_id is None:
        warnings.append("Spoolman check skipped: no Spoolman URL or no recorded spool; "
                        "continuing on the recorded spool state")
        return
    try:
        sp = spoolman_client.request("GET", f"/api/v1/spool/{spool_id}", base_url=base)
        filament = sp["filament"]
        facts["spool_name"] = filament["name"]
        facts["spool_material"] = filament.get("material")
        facts["spool_remaining_g"] = round(sp.get("remaining_weight") or 0)
        if sp.get("archived"):
            warnings.append(f"Spoolman spool #{sp['id']} is archived")
        recorded_name = st["spool"].get("name")
        if recorded_name is not None and filament["name"] != recorded_name:
            warnings.append(f"Spoolman #{sp['id']} is '{filament['name']}', state says '{recorded_name}'")
        recorded_material, spoolman_material = st["spool"].get("material"), filament.get("material")
        if recorded_material and spoolman_material and not same_material(recorded_material, spoolman_material):
            warnings.append(f"Spoolman #{sp['id']} material is {spoolman_material!r}, but the recorded spool "
                            f"is {recorded_material!r}; the record is kept — check what is loaded, then "
                            "re-run set --spool if Spoolman is right")
    except Exception as e:
        warnings.append("Spoolman could not be reached, so the recorded spool was used instead; "
                        "printing can continue")


# check()'s problem when a Moonraker printer does not answer; chat words the refusal from it.
UNREACHABLE_PROBLEM = "the printer could not be reached — check it is on and on the network, then try again"


def check(st=None, printer_id=None, adapter=None, *, live=True):
    """Return (ok, problems, facts). Never raises on network errors; reports them.

    Spoolman outcomes never affect `ok`: they are collected in
    facts["warnings"] (alias facts["spoolman_warnings"]) so callers can surface
    them without refusing work (#235). Problems are the real hardware gates:
    Moonraker/Klipper state, nozzle, calibration authority and adapter readiness.

    With a `printer_id` (#334) the record and the adapter are that roster
    entry's — the adapter is built on the entry's settings view — and the
    result's facts name the printer ("printer_id", "printer_name"). Without
    one, this is the configured default printer, exactly as before.

    `live=False` is for offline slice verification (P2-73): the LAN families
    then run their record-only readiness checks without fetching a live
    snapshot, so a busy printer or Developer Mode being off cannot fail a
    slice-time verify — the print paths re-check live readiness before any
    write. The default keeps every other caller on the live behavior.
    """
    st = st or load(printer_id)
    probs, facts = [], {}
    warnings = []
    facts["warnings"] = warnings
    facts["spoolman_warnings"] = warnings
    if adapter is None:
        if printer_id is not None:
            entry = settings.by_id(printer_id)
            adapter = printers.get(entry["model"], settings.view_for(printer_id))
            facts["printer_id"], facts["printer_name"] = entry["id"], entry["name"]
        else:
            adapter = printers.current()
            try:
                entry = settings.printers()[0]
                facts["printer_id"], facts["printer_name"] = entry["id"], entry["name"]
            except Exception:
                logger.debug("Best-effort recovery from Exception", exc_info=True)
    elif printer_id is not None:
        facts["printer_id"] = printer_id
    if getattr(adapter, 'transport', None) == 'octoprint':
        try:
            snapshot = adapter.client().status()
            facts['octoprint'] = adapter.normalize_status(snapshot)
            probs.extend(adapter.readiness_problems(st, snapshot))
        except RuntimeError as exc:
            probs.append(str(exc))
        # Nozzle/calibration and loaded spool are operator records on Marlin.
        return (not probs), probs, facts
    if getattr(adapter, 'transport', None) == 'bambulab_lan':
        # Bambu Lab: the hardware record and Spoolman, plus read-only LAN MQTT telemetry when the
        # operator configured [bambu] lan_host/lan_serial. Never Moonraker. An unconfigured LAN is
        # the original offline behaviour, not an error.
        facts["connection"] = "bambulab_lan"
        facts["lan_configured"] = adapter.lan_configured()
        if live and adapter.lan_configured():
            try:
                snapshot = adapter.client().snapshot()
                facts["bambu"] = adapter.normalize_status(snapshot)
                probs.extend(adapter.readiness_problems(st, snapshot))
                _ams_disagreements(st, facts)
            except RuntimeError as exc:
                probs.append(str(exc))
        else:
            probs.extend(adapter.readiness_problems(st, {}))
        _check_spoolman(st, warnings, facts)
        return (not probs), probs, facts
    if getattr(adapter, 'transport', None) == 'prusalink':
        # Prusa: the hardware record and Spoolman, plus read-only PrusaLink status when the
        # operator configured [prusa] link_host. Never Moonraker. An unconfigured link is the
        # offline behaviour, not an error.
        facts["connection"] = "prusalink"
        facts["link_configured"] = adapter.link_configured()
        if live and adapter.link_configured():
            try:
                snapshot = adapter.client().snapshot()
                facts["prusa"] = adapter.normalize_status(snapshot)
                probs.extend(adapter.readiness_problems(st, snapshot))
            except RuntimeError as exc:
                probs.append(str(exc))
        else:
            probs.extend(adapter.readiness_problems(st, {}))
        _check_spoolman(st, warnings, facts)
        return (not probs), probs, facts
    if getattr(adapter, 'transport', None) == 'elegoo_sdcp':
        # Elegoo SDCP: the hardware record and Spoolman, plus read-only SDCP status when the
        # operator configured [elegoo_sdcp] host. Never Moonraker. An unconfigured host is
        # the offline behaviour, not an error.
        facts["connection"] = "elegoo_sdcp"
        facts["sdcp_configured"] = adapter.sdcp_configured()
        if live and adapter.sdcp_configured():
            try:
                snapshot = adapter.client().status()
                facts["elegoo_sdcp"] = adapter.normalize_status(snapshot)
                probs.extend(adapter.readiness_problems(st, snapshot))
            except RuntimeError as exc:
                probs.append(str(exc))
        else:
            probs.extend(adapter.readiness_problems(st, {}))
        _check_spoolman(st, warnings, facts)
        return (not probs), probs, facts
    if getattr(adapter, 'transport', None) == 'flashforge_stock':
        # Stock Flashforge: the hardware record and Spoolman, plus read-only /detail over the
        # stock LAN API. Never Moonraker: stock firmware does not speak it (#211).
        facts["connection"] = "flashforge_stock"
        if live:
            # Stock Flashforge readiness has no record-only checks: its
            # verdict is entirely the live /detail state, so an offline
            # verify skips it rather than judging an empty payload (P2-73).
            try:
                detail = adapter.client().detail()
                facts["flashforge_stock"] = adapter.normalize_status(detail)
                probs.extend(adapter.readiness_problems(st, detail))
            except RuntimeError as exc:
                probs.append(str(exc))
        _check_spoolman(st, warnings, facts)
        return (not probs), probs, facts
    if adapter.connection == 'offline':
        # No printer connection: the hardware record and Spoolman only, never Moonraker.
        facts["connection"] = "offline"
        probs.extend(adapter.readiness_problems(st, {}))
        _check_spoolman(st, warnings, facts)
        return (not probs), probs, facts
    native = adapter.has_native_screen  # offset authority is a ZMod screen concept
    mr = st["moonraker_url"]
    try:
        s = _get(f"{mr}/printer/objects/query?configfile=settings")["result"]["status"]["configfile"]["settings"]
        facts["klipper_nozzle"] = float(s["extruder"]["nozzle_diameter"])
        facts["klipper_probe_z_offset"] = float(s.get("probe", {}).get("z_offset", "nan"))
        probs.extend(pressure_advance_problems(st, s["extruder"].get("pressure_advance")))
        recorded_probe = (st.get("calibration_baseline") or {}).get("probe_z_offset", st.get("z_offset_mm"))
        if native and abs(facts["klipper_probe_z_offset"] - float(recorded_probe)) > 1e-3:
            probs.append(
                f"Klipper probe.z_offset {facts['klipper_probe_z_offset']} != recorded probe offset {recorded_probe}. "
                "This is the probe trigger, not the user offset; do not copy it into gcode_offsets.z or zProbeOffset"
            )
    except Exception as e:
        probs.append(UNREACHABLE_PROBLEM)
    if "klipper_nozzle" in facts and abs(facts["klipper_nozzle"] - st["nozzle"]["diameter_mm"]) > 1e-3:
        probs.append(f"Klipper nozzle_diameter {facts['klipper_nozzle']} != state {st['nozzle']['diameter_mm']}")
    try:
        facts["moonraker_active_spool"] = _get(f"{mr}/server/spoolman/spool_id")["result"].get("spool_id")
        recorded_spool_id = (st.get("spool") or {}).get("spoolman_id")
        if facts["moonraker_active_spool"] != recorded_spool_id:
            facts["active_spool_mismatch"] = f"Moonraker active spool {facts['moonraker_active_spool']} != state #{recorded_spool_id}"
    except Exception as e:
        warnings.append("the printer's active spool could not be checked, so the recorded spool was used")
    # Spoolman link detection (#1536): is this printer's Moonraker itself
    # linked to a Spoolman, and which instance? Best-effort facts for the
    # status surfaces and the one-accounting-authority resolution; the
    # resolution's warnings join the spool warnings. Never a gate.
    try:
        from . import spoolman_link

        def _mr_call(method, path):
            return _get(f"{mr}{path}", method=method)

        detection = spoolman_link.detect_spoolman_link(_mr_call)
        facts["spoolman_link"] = detection
        view = (settings.view_for(facts["printer_id"]) if facts.get("printer_id")
                else settings.current())
        resolved = spoolman_link.resolve_accounting_authority(
            (view.get("spool") or {}).get("accounting") or "", detection,
            (view.get("services") or {}).get("spoolman_url") or "",
            firmware_assigns_spools=spoolman_link.firmware_assigns_spools(adapter),
            identity_probe=spoolman_link._production_identity_fetch)
        facts["spool_accounting"] = resolved
        warnings.extend(resolved["warnings"])
    except Exception:
        logger.debug("Best-effort recovery from Exception", exc_info=True)
    _check_spoolman(_live_spool_view(st, facts, warnings), warnings, facts)
    try:
        if not native:
            return (not probs), probs, facts
        variables = _get(f"{mr}/printer/objects/query?save_variables")["result"]["status"]["save_variables"]["variables"]
        native = _get(f"{mr}/server/files/config/Adventurer5M.json") if variables.get("display_off") == 0 else {}
        calibration_problems = offset_authority_problems(st, variables, native)
        probs.extend(calibration_problems)
        facts["calibration_valid"] = not calibration_problems
        facts["calibration_owner"] = "native" if variables.get("display_off") == 0 else "screenless" if variables.get("display_off") == 1 else "unknown"
        facts["purge_mode"] = PURGE_MODES.get(purge_mode(variables), f"purge mode unknown, assuming trash chute (use_trash_on_print={variables.get('use_trash_on_print')!r})")
    except Exception as e:
        probs.append("the printer's saved calibration could not be read — check the printer screen, then try again")
    return (not probs), probs, facts


def summary(st, calibration_owner="unknown", calibration_valid=None):
    resolution = st.get("temperature_resolution") or {}
    spool = st.get("spool") or {}
    material = spool.get("material", "unknown")
    source = resolution.get("source", "resolved per slice")
    # A per-slot printer (the U1) keeps no printer-wide temps_c: each slot's
    # temperatures are resolved per slice. Say so instead of raising KeyError,
    # which used to drop the whole start record.
    temps = st.get("temps_c") or {}
    nozzle_c, bed_c = temps.get("nozzle"), temps.get("bed")
    if nozzle_c is None and bed_c is None:
        temp_summary = f"{material}, temperatures resolved per slice"
        temp_short = "temperatures per slice"
    else:
        nozzle_text = "unknown" if nozzle_c is None else f"{nozzle_c}°C"
        bed_text = "unknown" if bed_c is None else f"{bed_c}°C"
        temp_summary = f"{material} nozzle {nozzle_text}, bed {bed_text} ({source})"
        temp_short = f"{'?' if nozzle_c is None else nozzle_c}/{'?' if bed_c is None else bed_c} C"
    # A freshly provisioned record names no spool yet (P1-7): the summary
    # says so instead of crashing on the absent spool fields.
    spool_summary = (f"Spoolman #{spool['spoolman_id']} {spool['name']} ({material})"
                     if spool.get("spoolman_id") is not None else "no spool recorded")
    # A nozzle size read from the printer (record_nozzle_from_printer) has no type: a printer cannot report one.
    nozzle_summary = " ".join(str(part) for part in (f"{st['nozzle']['diameter_mm']} mm", st["nozzle"].get("type"),
                                                     "nozzle") if part)
    if not printers.current().has_native_screen:
        return (f"{nozzle_summary}, "
                f"{spool_summary}, "
                f"{temp_summary}")
    if calibration_owner == "native":
        offset = (st.get("calibration_baseline") or {}).get("native_zProbeOffset", "unknown")
        calibration = f"native zProbeOffset {offset} (screenless user offset not applicable)"
    elif calibration_owner == "screenless":
        value = st.get("z_offset_mm")
        verified = st.get("z_offset_verified") is True
        calibration = f"screenless user offset {value} ({'verified' if verified else 'unverified'})"
    else:
        calibration = f"user offset {st.get('z_offset_mm')} ({'unverified' if not st.get('z_offset_verified') else 'verified'}); calibration mode unknown"
    # Only the live checker may report validation. A renderer without its live
    # inputs must not synthesize a failure from absent gcode_offsets/native data.
    if calibration_valid is False:
        calibration += "; strict calibration validation failed"
    return (f"{nozzle_summary}, "
            f"probe z_offset {((st.get('calibration_baseline') or {}).get('probe_z_offset', st.get('z_offset_mm')))}, "
            f"{calibration}, "
            f"{spool_summary}, "
            f"{temp_short}")


def fetch_spoolman_spool(spool_id, st=None):
    """The Spoolman record for the operator `set --spool` command.

    An explicit operator operation against Spoolman itself, so an
    unavailable Spoolman raises (SpoolmanUnavailable) instead of being
    swallowed; the transport is still the one wrapper (#387).
    """
    return spoolman_client.request("GET", f"/api/v1/spool/{spool_id}",
                                   base_url=spoolman_url(st))


def _nozzle_arg(text):
    """argparse type for --nozzle: accepts units and comma decimals like validate_nozzle_setting."""
    from .nozzle import NozzleError, parse_nozzle_diameter
    try:
        return parse_nozzle_diameter(text)
    except NozzleError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "repair":
        # Preview or apply a safe record repair (#2117); see core/hardware_repair.py.
        from . import hardware_repair
        sys.exit(hardware_repair.main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "readiness":
        # Read-only readiness levels and the fix command per missing fact (#2117).
        from . import readiness_levels
        sys.exit(readiness_levels.main(sys.argv[2:]))
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check"); sub.add_parser("show")
    sub.add_parser("provision", help="create the default printer's first hardware record "
                                     "on a fresh install; never overwrites an existing one")
    s = sub.add_parser("set")
    s.add_argument("--spool", type=int); s.add_argument("--nozzle", type=_nozzle_arg, help="diameter in mm: 0.4, 0,4 or 0.40mm")
    s.add_argument("--nozzle-type"); s.add_argument("--nozzle-temp", type=int); s.add_argument("--bed-temp", type=int)
    s.add_argument("--z-offset", type=float, help="record a measured user offset; does not write Klipper or the native screen")
    s.add_argument("--sync-z", action="store_true", help="record live probe.z_offset as the probe store only; never marks the user offset verified")
    s.add_argument("--pressure-advance", type=float, help="record the pressure advance tuned for the installed nozzle; does not write Klipper")
    s.add_argument("--no-sync-klipper", action="store_true", help="skip syncing nozzle to Klipper printer.cfg")
    a = ap.parse_args()
    if a.cmd == "provision":
        created = provision_default_record()
        print(f"{'Created' if created else 'Already present:'} {state_path()}")
        return
    try:
        st = load()
    except FileNotFoundError:
        if a.cmd != "set":
            print(f"No hardware record yet at {state_path()}: this install has not been provisioned. "
                  "Run `python3 -m print_handy.core.printer_state provision` to create the default "
                  "printer's record from the configured settings, then record the real hardware "
                  "with `printer_state set`.", file=sys.stderr)
            sys.exit(2)
        # A fresh install: `set` is how the record is filled in, so it
        # provisions the seed first instead of failing on the load (P1-7).
        provision_default_record()
        st = load()
    if a.cmd == "show":
        print(json.dumps(st, indent=2)); return
    if a.cmd == "check":
        ok, probs, facts = check(st)
        print(("HW OK: " if ok else "HW MISMATCH: ") + summary(st, facts.get("calibration_owner", "unknown"), facts.get("calibration_valid")) +
              (f", {facts.get('spool_remaining_g')} g left" if "spool_remaining_g" in facts else "") +
              (f", IFS purge: {facts['purge_mode']}" if "purge_mode" in facts else ""))
        for p in probs:
            print("  - " + p)
        for w in facts.get("warnings") or []:
            print("  - warning: " + w)
        spacing = settings.spacing_summary(settings.current())
        print(f"  part spacing: {spacing['label']} preset - "
              + ", ".join(f"{name} {value:g}" for name, value in spacing["values"].items())
              + (f" (set explicitly: {', '.join(spacing['overridden'])})" if spacing["overridden"] else ""))
        sys.exit(0 if ok else 2)
    # set
    if a.spool is not None:
        sp = fetch_spoolman_spool(a.spool, st)
        f = sp["filament"]
        st["spool"] = {"spoolman_id": a.spool, "name": f["name"], "material": f.get("material"),
                       "diameter_mm": f.get("diameter", 1.75), "density": f.get("density", 1.24)}
        spool_hex = filament_color.first_hex(f.get("color_hex")) or filament_color.first_hex(f.get("multi_color_hexes"))
        if spool_hex:
            st["spool"]["hex"] = spool_hex
        cli_printer_id = st.get("printer_id")
        family, targets, sources = resolve_material_temperatures(
            f.get("material"), f, printer_id=cli_printer_id)
        from .nozzle import effective_nozzle_temperature, recorded_nozzle_type
        cli_view = settings.view_for(cli_printer_id) if cli_printer_id else None
        nozzle_type = recorded_nozzle_type((st.get("nozzle") or {}).get("type"), _model_nozzle_default())
        effective_nozzle_temperature(nozzle_type, targets["nozzle"], config=cli_view)
        st["temps_c"] = {"nozzle": targets["nozzle"], "bed": targets["bed"]}
        st["temperature_resolution"] = {"material_family": family, "material": f.get("material"),
                                         "spoolman_id": a.spool, "sources": sources,
                                         "source": "Spoolman filament" if all(v == "Spoolman filament" for v in sources.values()) else "material default / Spoolman filament" if len(set(sources.values())) > 1 else next(iter(sources.values()), "material default")}
        _get(f"{st['moonraker_url']}/server/spoolman/spool_id", {"spool_id": a.spool}, "POST")
    if a.nozzle is not None or a.nozzle_type is not None:
        from .nozzle import (CANONICAL_NOZZLE_SIZES, NozzleError, normalize_nozzle_type, recorded_nozzle_type,
                             validate_nozzle_setting)
        current_nozzle = st.get("nozzle") or {}
        dia_in = a.nozzle if a.nozzle is not None else current_nozzle.get("diameter_mm", 0.4)
        raw_type = a.nozzle_type if a.nozzle_type is not None else recorded_nozzle_type(
            current_nozzle.get("type"), _model_nozzle_default())
        
        # Check against active printer capabilities if available
        supported_sizes = None
        supported_types = None
        try:
            cur_p = printers.current()
            supported_sizes = cur_p.supported_nozzle_sizes
            supported_types = cur_p.supported_nozzle_types
        except Exception:
            logger.debug("Best-effort recovery from Exception", exc_info=True)

        try:
            dia, norm_type = validate_nozzle_setting(
                dia_in,
                raw_type,
                supported_sizes=supported_sizes,
                supported_types=supported_types,
            )
        except NozzleError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)

        st["nozzle"] = {
            "diameter_mm": dia,
            "type": norm_type,
            "installed": datetime.date.today().isoformat() if a.nozzle is not None else current_nozzle.get("installed", datetime.date.today().isoformat()),
        }
        if a.nozzle is not None:
            st["z_offset_verified"] = False
            st["z_offset_mm"] = None
            st["calibration_authority"] = {"mode": None, "operator_confirmed": False, "reason": "Nozzle changed; previous calibration is historical only"}
            st["z_offset_note"] = "Nozzle changed; calibration needs a measured confirmation for the active mode. --sync-z only records the probe trigger."
            if st.get("pressure_advance"):
                st["pressure_advance"]["stale"] = True
            if not a.no_sync_klipper:
                try:
                    if sync_klipper_nozzle(st["moonraker_url"], a.nozzle):
                        print(f"Klipper printer.cfg updated to {a.nozzle:.3f} mm and Klipper restarted.")
                    else:
                        print(f"Klipper printer.cfg already matches {a.nozzle:.3f} mm.")
                except Exception as e:
                    print(f"Warning: Failed to sync nozzle to Klipper printer.cfg: {e}")
    if getattr(a, "sync_z", False):
        try:
            s = _get(f"{st['moonraker_url']}/printer/objects/query?configfile=settings")["result"]["status"]["configfile"]["settings"]
            live_z = float(s.get("probe", {}).get("z_offset", "nan"))
            if live_z == live_z:
                st.setdefault("calibration_baseline", {})["probe_z_offset"] = live_z
                print(f"Recorded live Klipper probe.z_offset ({live_z} mm) as the probe store only. User offset unchanged.")
            else:
                print("Warning: Could not read probe.z_offset from Klipper.")
        except Exception as e:
            print(f"Warning: Failed to read live z_offset from Klipper: {e}")
    if a.z_offset is not None:
        st["z_offset_mm"], st["z_offset_verified"] = a.z_offset, True
        st["z_offset_note"] = (
            f"Operator-supplied measured user offset on {datetime.date.today()} with "
            f"{st['nozzle']['diameter_mm']} {st['nozzle']['type']}. Not copied from probe.z_offset."
        )
    if a.pressure_advance is not None:
        st["pressure_advance"] = {"value": a.pressure_advance, "nozzle_installed": st["nozzle"].get("installed"),
                                  "recorded": datetime.date.today().isoformat()}
    if a.nozzle_temp: st["temps_c"]["nozzle"] = a.nozzle_temp
    if a.bed_temp: st["temps_c"]["bed"] = a.bed_temp
    if a.nozzle_temp or a.bed_temp:
        # An explicit temperature holds for this spool only; another spool resolves its own.
        spool = st.get("spool") or {}
        st["temperature_resolution"] = {**(st.get("temperature_resolution") or {}),
                                        "material_family": material_family(spool.get("material")),
                                        "material": spool.get("material"), "spoolman_id": spool.get("spoolman_id"),
                                        "source": "operator setting"}
    st["updated"] = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    save(st)
    print("saved: " + summary(st))


if __name__ == "__main__":
    main()
