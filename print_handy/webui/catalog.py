"""The Web UI field catalog (#286, stage 1): one declarative entry per editable setting.

Every entry names a real ``[section] key`` the settings loader already
validates. The catalog is the single list a later stage renders as pickers,
so the Discord guided setup (``print_handy/bot/guided.py``), the CLI setup
wizard and the Web UI cannot drift apart: the guided-setup fields are all
here, printer-model choices come from the printer registry, platform
choices from ``print_handy.bot.platform``, and slicer/delivery choices
from the configured printer's vendor profile.

No secret ever appears here. A secret *value* is never a setting, and no
``*_env`` key (which only names the environment variable holding a secret)
is editable through the catalog either.

Per-printer fields are deliberately absent (#337, stage 2e decision): the
catalog addresses global fields only in v1 — a ``[[printers]]`` roster is
declared in the config file or through the setup surfaces, and the status
page shows it read-only. Per-printer catalog addressing is a future stage's
decision, not this one's; see docs/WEBUI.md.

Settings are read once at process start (``settings.current()`` is
cached), so every field is honestly marked ``restart_required``.
"""
from __future__ import annotations

from dataclasses import dataclass

from .. import printers, settings

# The kinds a later stage knows how to render.
KINDS = ("picker", "toggle", "number", "text", "url", "host", "id_list")

# Choices sources resolved by choices_for(): named, so a catalog entry
# stays declarative and new printer models appear without UI code changes.
SOURCE_PRINTER_REGISTRY = "printer_registry"
SOURCE_BOT_PLATFORMS = "bot_platforms"
SOURCE_VENDOR_SLICERS = "vendor_slicers"
SOURCE_VENDOR_DELIVERY = "vendor_delivery"
SOURCE_TIMEZONES = "timezones"
SOURCE_MODEL_NOZZLE_TYPES = "model_nozzle_types"
SOURCE_MODEL_NOZZLE_SIZES = "model_nozzle_sizes"
# [services] camera_source without "bambu" unless a Bambu Lab printer is
# configured: the pin resolves no camera at all on any other printer
# (go2rtc.resolve_source; only the Bambu adapter has its own camera paths).
SOURCE_CAMERA_SOURCES = "camera_sources"


@dataclass(frozen=True)
class Field:
    """One editable setting, described for a picker UI."""

    section: str
    key: str
    label: str
    kind: str
    help: str = ""
    choices: tuple = ()
    choices_source: str | None = None
    validator: str = "settings.validate"
    restart_required: bool = True
    minimum: float | None = None
    maximum: float | None = None
    # The /config page group (stage 3); every field is in exactly one,
    # assigned from GROUP_OF below so the page order stays declarative.
    group: str = ""
    # basic is the default view. advanced stays behind "Show advanced settings".
    level: str = "advanced"
    # Shown on the field and in the save review when set.
    danger: str = ""

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ValueError(f"field {self.section}.{self.key}: unknown kind {self.kind!r}")
        if self.level not in ("basic", "advanced"):
            raise ValueError(f"field {self.section}.{self.key}: level must be basic or advanced")

    @property
    def id(self):
        return f"{self.section}.{self.key}"


# Page groups for the /config page, keyed by field id. The page renders
# them in this order: printers, platform, spools, ai, camera, wrapped,
# slicing, home_assistant, notifications, logging, webui (pages.GROUPS
# carries the titles). Settings restructure stage 1 grouped the fields
# by what they serve — printer connection addresses with the printer,
# Spoolman with spools, MQTT under Home Assistant, Wrapped on its own,
# and the camera, timelapse, image and live-stream fields in one camera
# group — instead of by the settings section they happen to live in.
# Stage 2 gathered every AI surface into the ai group: the one AI
# endpoint ([llm]), design's model-name override on it, the vision
# endpoint's on/off switch (vision.ai_enabled), and the [ai] edit gate.
# The [ai] tier tables (per-purpose model names only, #1731) are
# file-only (see GROUP_FILE_ONLY_NOTES below).
GROUP_OF = {
    "printer.name": "printers",
    "printer.model": "printers",
    "printer.slicer": "slicing",
    "printer.build_plate": "printers",
    "printer.nozzle_type": "printers",
    "printer.nozzle_diameter_mm": "printers",
    "printer.tool_count": "printers",
    "printer.max_print_height_mm": "printers",
    "printer.zmod_delivery_format": "printers",
    "printer.opencreator_flow_calibration": "printers",
    "printer.opencreator_purge": "printers",
    "printer.opencreator_purge_line": "printers",
    "printer.opencreator_purge_line_all_tools": "printers",
    "printer.opencreator_bed_leveling": "printers",
    "printer.opencreator_host_pressure_advance": "printers",
    "printer.opencreator_buildplate_check": "printers",
    "printer.forgex_timelapse": "printers",
    "printer.pause_prompt": "printers",
    "delivery.methods": "slicing",
    "layout.spacing": "slicing",
    "layout.arrange_gap_mm": "slicing",
    "layout.arrange_edge_mm": "slicing",
    "layout.merge_spacing_mm": "slicing",
    "layout.merge_edge_margin_mm": "slicing",
    "layout.single_copy_edge_mm": "slicing",
    "layout.multi_copy_edge_mm": "slicing",
    "layout.max_merged_hours": "slicing",
    "prime_tower.size_mm": "slicing",
    "prime_tower.part_clearance_mm": "slicing",
    "prime_tower.edge_mm": "slicing",
    "prime_tower.merge_slack_mm": "slicing",
    "purge.mode": "slicing",
    "purge.prime_tower": "slicing",
    "printer.start_macro": "slicing",
    "printer.end_macro": "slicing",
    "slicer.flash_studio_path": "slicing",
    "slicer.parallel_preview": "slicing",
    "bot.platform": "platform",
    "discord.chat_id": "platform",
    "discord.allowed_user_ids": "platform",
    "discord.denied_user_ids": "platform",
    "discord.approval_user_id": "platform",
    "discord.approval_all_users": "platform",
    "discord.timezone": "platform",
    "discord.mention_starter": "platform",
    "discord.ask_which_parts": "platform",
    "telegram.chat_id": "platform",
    "telegram.allowed_user_ids": "platform",
    "telegram.approval_user_id": "platform",
    "matrix.homeserver_url": "platform",
    "matrix.room_id": "platform",
    "matrix.allowed_user_ids": "platform",
    "matrix.approval_user_id": "platform",
    "services.moonraker_url": "printers",
    "services.octoprint_url": "printers",
    "bambu.lan_host": "printers",
    "bambu.lan_serial": "printers",
    "prusa.link_host": "printers",
    "flashforge_stock.host": "printers",
    "elegoo_sdcp.host": "printers",
    "services.spoolman_url": "spools",
    "spool.prompt_brand": "spools",
    "spool.accounting": "spools",
    "spool.low_days": "spools",
    "spool.days_on_hand": "spools",
    "cost.currency_code": "cost",
    "cost.electricity_rate_per_kwh": "cost",
    "cost.labor_rate_per_hour": "cost",
    "cost.failure_rate_fdm": "cost",
    "cost.failure_rate_resin": "cost",
    "cost.pricing_mode": "cost",
    "cost.default_margin": "cost",
    "cost.tax_rate": "cost",
    "cost.tax_mode": "cost",
    "cost.marketplace_fee_rate": "cost",
    "cost.overhead_percent": "cost",
    "cost.flat_fee_per_job": "cost",
    "cost.default_filament_cost_per_kg": "cost",
    "cost.cost_mode": "cost",
    "cost.resin_ipa_per_print": "cost",
    "cost.resin_ppe_per_print": "cost",
    "cost.ready_card_estimate": "cost",
    "cost.printer_screen_cost": "cost",
    "notify.mqtt_enabled": "home_assistant",
    "notify.mqtt_host": "home_assistant",
    "notify.mqtt_port": "home_assistant",
    "notify.mqtt_topic": "home_assistant",
    "notify.mqtt_username": "home_assistant",
    "notify.mqtt_roast": "home_assistant",
    "notify.ntfy_enabled": "notifications",
    "notify.ntfy_url": "notifications",
    "notify.ntfy_topic": "notifications",
    "external_intake.enabled": "slicing",
    "external_intake.directory": "slicing",
    "external_intake.max_bytes": "slicing",
    "firmware.update_alerts": "notifications",
    "firmware.update_check_hours": "notifications",
    "firmware.update_channel": "notifications",
    "firmware.notice_firmwares": "notifications",
    "firmware.forgex_apply": "notifications",
    "firmware.hide_bundled_updates": "notifications",
    "llm.chat_url": "ai",
    "llm.model": "ai",
    "design.model": "ai",
    "ai.allowed_users": "ai",
    "ai.edit_requests_per_hour": "ai",
    "services.camera_source": "camera",
    "services.camera_snapshot_url": "camera",
    "timelapse.capture_source_url": "camera",
    # The vision endpoint's own switch sits with the endpoint it gates;
    # the camera group leads with the local failure detector, the
    # default camera check.
    "vision.ai_enabled": "ai",
    "vision.local_detector_enabled": "camera",
    "vision.watch_source": "camera",
    "vision.local_model_path": "camera",
    # Roasts are chat posts, not camera checks: their switch lives with
    # the chat platform fields so it can be found (#1718).
    "vision.roast_enabled": "platform",
    "vision.roast_custom_bank": "platform",
    "vision.roast_intensity": "platform",
    "vision.local_empty_enabled": "camera",
    "vision.auto_light_off_minutes": "camera",
    "vision.light_object": "camera",
    "visual_watch.enabled": "camera",
    "visual_watch.sensitivity": "camera",
    "visual_watch.early_layers": "camera",
    "visual_watch.early_interval_s": "camera",
    "visual_watch.auto_pause_early": "camera",
    "timelapse.capture_enabled": "camera",
    "timelapse.capture_trigger": "camera",
    "timelapse.capture_interval_s": "camera",
    "timelapse.capture_max_frames": "camera",
    "timelapse.capture_max_bytes": "camera",
    "timelapse.mode": "camera",
    "timelapse.render_wait_s": "camera",
    "timelapse.render_poll_s": "camera",
    "timelapse.max_bytes": "camera",
    "timelapse.local_retention_days": "camera",
    "timelapse.target_length_s": "camera",
    "timelapse.min_fps": "camera",
    "timelapse.max_fps": "camera",
    "timelapse.min_length_s": "camera",
    "timelapse.hold_last_frame_s": "camera",
    "timelapse.plan_clip_retention_days": "camera",
    "timelapse.archive_host": "camera",
    "timelapse.archive_dir": "camera",
    "timelapse.ssh_key": "camera",
    "timelapse.encoder": "camera",
    "timelapse.capture_encoder": "camera",
    "timelapse.wrapped_enabled": "wrapped",
    "timelapse.data_enabled": "wrapped",
    "timelapse.wrapped_video": "wrapped",
    "timelapse.wrapped_tts_engine": "wrapped",
    "timelapse.wrapped_music_file": "wrapped",
    "timelapse.vertical_short": "wrapped",
    "timelapse.vertical_short_mode": "wrapped",
    "timelapse.vertical_short_overlay": "wrapped",
    "logging.level": "logging",
    "logging.format": "logging",
    "logging.retention_days": "logging",
    "webui.enabled": "webui",
    "webui.host": "webui",
    "webui.port": "webui",
    "webui.require_auth": "webui",
    "webui.controls_enabled": "webui",
    "webui.cookie_secure": "webui",
    "webui.chat_llm_enabled": "webui",
    "webui.chat_enabled": "webui",
    "webui.chat_retention_days": "webui",
    "live_stream.enabled": "camera",
    "live_stream.voice_channel_id": "camera",
    "live_stream.auto_start_on_print": "camera",
    "live_stream.max_height": "camera",
    "live_stream.fps": "camera",
    "live_stream.max_bitrate_kbps": "camera",
    "live_stream.encoder": "camera",
    "live_stream.empty_timeout_s": "camera",
    "live_stream.activity_origin": "camera",
    "live_stream.port": "camera",
}


# Named file-only subsections: settings that belong to a group but are
# deliberately not fields (the no-secrets and no-table-kind rules). The
# config page renders the note inside the group so the file-only home is
# discoverable from the UI instead of silent.
GROUP_FILE_ONLY_NOTES = {
    "cost": "File-only in this section: the cost_printers table holds one "
            "cost profile per printer (technology, purchase price, lifetime "
            "hours, watts, resin screen and film figures), keyed by roster id "
            "or printer name. It is a table of tables, so it is edited in the "
            "settings file only; the workspace defaults above are fields.",
    "ai": "File-only in this section: the ai tier tables — ai.small, "
          "ai.chat and ai.heavy — hold a per-purpose model name only "
          "and are edited in the settings file only; there are no fields "
          "for them here. Every model call posts to the one endpoint "
          "above (llm). The llm.api_key_env setting stays file-only "
          "too: it names an environment variable, never a key value.",
    "slicing": "File-only in this section: the per-material tables "
               "material_temps, material_tuning, nozzle_temp_offsets "
               "and cold_pull (you choose their keys, so there is no "
               "fixed field for each one), the optional purge "
               "flush_multiplier (unset means the profile's own flush "
               "volumes, which a number field cannot leave unset), "
               "zmod plugins (auto or a list of plugin names), the "
               "OrcaSlicer and Bambu Studio commands and the Orca "
               "template folder. Edit them in the settings file.",
}


def _plain_help(text):
    """Help shown on the page never uses [section] or [[table]] syntax."""
    import re
    text = text.replace("[[printers]]", "the printers roster")
    return re.sub(r"\[([A-Za-z0-9_.]+)\]", r"\1", text)


def _field(section, key, label, kind, help, **kwargs):
    return Field(section, key, label, kind, help=_plain_help(help),
                 group=GROUP_OF[f"{section}.{key}"], **kwargs)


CATALOG = (
    # Printer (guided setup: name and model, plus the vendor-offered slicer/delivery sets).
    _field("printer", "name", "Printer name", "text",
           "The display name for this printer, used in chat, on the status page and in "
           "messages.",
           validator="settings printer name type check", level="basic"),
    _field("printer", "model", "Printer model", "picker",
           "The printer model. Changing it changes the model's defaults, its connection "
           "kind and its slicer and delivery choices, so check the connection fields "
           "after a change.",
           choices_source=SOURCE_PRINTER_REGISTRY, validator="guided model / settings model check", level="basic"),
    _field("printer", "slicer", "Slicer", "picker",
           "Slicer for this printer; only the ones its vendor profile offers.",
           choices_source=SOURCE_VENDOR_SLICERS, validator="settings vendor choices", level="advanced"),
    _field("delivery", "methods", "Delivery methods", "picker",
           "Post-slice options offered, as a list; only the ones the printer's vendor profile offers.",
           choices_source=SOURCE_VENDOR_DELIVERY, validator="settings vendor choices", level="advanced"),
    _field("layout", "spacing", "Plate spacing", "picker",
           "How much room auto-layout leaves between parts it arranges on a plate: "
           "minimum, low, medium or high. A gap named explicitly in the settings "
           "file wins over the preset for that gap.",
           choices=tuple(settings.SPACING_PRESETS), validator="settings layout check", level="advanced"),
    # The gaps the spacing preset fills, one field each. The /config save
    # writes only the fields you change, so an untouched gap keeps
    # following the preset; a changed one is pinned in the settings file
    # and wins over the preset from then on. Like every [layout],
    # [prime_tower] and [printer] value, they apply to the default
    # printer: other printers in a [[printers]] roster keep their model's.
    _field("layout", "arrange_gap_mm", "Gap between arranged parts (mm)", "number",
           "Room auto-layout leaves between parts it rearranges onto one plate. "
           "Changing it pins this gap; the Plate spacing preset no longer sets it. "
           "In a printer roster it applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("layout", "arrange_edge_mm", "Bed-edge margin for arranged parts (mm)", "number",
           "How close rearranged parts may come to the bed edge; a job's brim is "
           "added on top. Changing it pins this gap; the Plate spacing preset no "
           "longer sets it. In a printer roster it applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("layout", "merge_spacing_mm", "Gap between merged plates (mm)", "number",
           "Room kept between the parts of plates merged onto one bed. Changing it "
           "pins this gap; the Plate spacing preset no longer sets it. In a printer "
           "roster it applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("layout", "merge_edge_margin_mm", "Bed-edge margin for merged plates (mm)", "number",
           "How close merged plates may come to the bed edge. Changing it pins this "
           "gap; the Plate spacing preset no longer sets it. In a printer roster it "
           "applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("layout", "single_copy_edge_mm", "Bed-edge margin for one copy (mm)", "number",
           "How close a lone part may sit to the bed edge. The Plate spacing preset "
           "does not change this one; the printer model sets its default. In a "
           "printer roster it applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("layout", "multi_copy_edge_mm", "Bed-edge margin for several copies (mm)", "number",
           "How close copies of a part may sit to the bed edge when several share a "
           "plate. The Plate spacing preset does not change this one; the printer "
           "model sets its default. In a printer roster it applies to the default "
           "printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("layout", "max_merged_hours", "Longest merged plate (hours)", "number",
           "Plates are only merged onto one bed when the merged print would take at "
           "most this many hours; longer ones stay separate prints. 12 by default.",
           validator="settings layout check", minimum=0.5, maximum=168, level="advanced"),
    _field("prime_tower", "size_mm", "Prime tower size (mm)", "number",
           "Width of the prime tower a multicolor slice reserves room for. Only "
           "printers that print more than one filament use a tower. In a printer "
           "roster it applies to the default printer.",
           validator="settings layout check", minimum=5, maximum=100, level="advanced"),
    _field("prime_tower", "part_clearance_mm", "Prime tower to part clearance (mm)", "number",
           "Room kept between the prime tower and any part. Changing it pins this "
           "gap; the Plate spacing preset no longer sets it. In a printer roster it "
           "applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("prime_tower", "edge_mm", "Prime tower to bed edge clearance (mm)", "number",
           "How close the prime tower (with its brim and wipe passes) may sit to the "
           "bed edge. Changing it pins this gap; the Plate spacing preset no longer "
           "sets it. In a printer roster it applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("prime_tower", "merge_slack_mm", "Prime tower room when merging (mm)", "number",
           "Extra room reserved for the prime tower when plates are merged. Every "
           "tower spot is still checked by the tower search. Changing it pins this "
           "gap; the Plate spacing preset no longer sets it. In a printer roster it "
           "applies to the default printer.",
           validator="settings layout check", minimum=0.1, maximum=100, level="advanced"),
    _field("purge", "mode", "ZMod color-change purge", "picker",
           "ZMod printers (the AD5X family) only: where the purge at each color "
           "change goes. auto follows the printer's own use_trash_on_print setting; "
           "printer_chute = the printer purges into the chute and the slice has no "
           "prime tower; prime_tower = the slicer purges into a tower; slicer_chute "
           "= the slicer's filament-change G-code, which is refused for now. A fixed "
           "choice is honored even when the printer cannot be read. Applies to every "
           "ZMod printer in a roster.",
           choices=tuple(settings.PURGE_MODES), validator="settings purge check", level="advanced"),
    _field("purge", "prime_tower", "ZMod prime tower", "picker",
           "ZMod printers only: whether the slice gets a prime tower and the fit "
           "check keeps room for one. auto = off when the purge goes to the printer's "
           "chute, on otherwise (including when the printer's setting cannot be "
           "read); on and off force it.",
           choices=tuple(settings.PURGE_TOWER_CHOICES), validator="settings purge check", level="advanced"),
    _field("printer", "start_macro", "Klipper start macro", "text",
           "Stock Klipper printers (generic Klipper, Sovol and Snapmaker models) "
           "only: the macro name each sliced file calls to start a print, with the "
           "bed and nozzle temperatures, for example PRINT_START or START_PRINT. "
           "It must match a macro in your printer.cfg. In a printer roster it "
           "applies to the default printer.",
           validator="settings printer macro check", level="advanced"),
    _field("printer", "end_macro", "Klipper end macro", "text",
           "Stock Klipper printers only: the macro name each sliced file ends with, "
           "for example PRINT_END or END_PRINT. A file that does not end with it is "
           "refused before it reaches the printer. In a printer roster it applies to "
           "the default printer.",
           validator="settings printer macro check", level="advanced"),
    _field("slicer", "flash_studio_path", "Flash Studio executable", "text",
           "Flashforge printers only: the path to a Flash Studio program you "
           "installed yourself, used to slice instead of OrcaSlicer. Empty (the "
           "default) keeps OrcaSlicer. A path that is missing or not executable "
           "makes slicing fail with that reason rather than quietly falling back. "
           "Print Handy never downloads or bundles Flash Studio.",
           validator="settings slicer path check", level="advanced"),
    _field("slicer", "parallel_preview", "Slice both previews at once", "toggle",
           "On (the default): slices the with-supports and without-supports previews at "
           "the same time on a non-Flatpak host with at least 4 CPUs and 4 GiB RAM, never "
           "more than two slicer runs at once. Set Off, a Flatpak slicer, or a host with "
           "fewer resources to slice one preview at a time.", level="advanced"),
    _field("printer", "build_plate", "Build plate", "picker",
           "The plate on this printer. Empty means unknown: nothing warns and the slicer's default "
           "plate stands. Set, the slicer uses that plate's bed type and temperature, and the "
           "preparation message warns when a material can damage it (PETG on smooth PEI). "
           "Glacier uses a bed target within its PLA and PETG ranges.",
           choices=("", "smooth_pei", "textured_pei", "smooth_pc", "cool_plate", "cryogrip_glacier"),
           validator="settings build plate check", level="advanced"),
    _field("printer", "nozzle_type", "Nozzle material", "picker",
           "The nozzle material fitted on this printer, limited to what the model supports. "
           "Empty uses the hardware record or the model default.",
           choices_source=SOURCE_MODEL_NOZZLE_TYPES,
           validator="settings printer nozzle check", level="advanced"),
    _field("printer", "nozzle_diameter_mm", "Nozzle diameter (mm)", "picker",
           "The nozzle diameter fitted on this printer, limited to sizes the model supports.",
           choices_source=SOURCE_MODEL_NOZZLE_SIZES,
           validator="settings printer nozzle size check", level="advanced"),
    _field("printer", "tool_count", "Toolhead count", "number",
           "Independent toolheads on a multi-tool printer. Single-tool models must stay at 1.",
           validator="settings printer tool_count check", level="advanced"),
    _field("printer", "max_print_height_mm", "Max print height (mm)", "number",
           "Usable print height in millimeters. Non-generic models cannot exceed their model limit.",
           validator="settings printer geometry check", level="advanced"),
    _field("printer", "zmod_delivery_format", "ZMod delivery format", "picker",
           "Flashforge/ZMod printers only: auto sends the sliced .gcode.3mf when the printer "
           "reports ZMod 1.7.5+ and plain .gcode otherwise; gcode always sends .gcode; "
           "3mf always sends the package.",
           choices=("auto", "gcode", "3mf"), validator="settings zmod delivery format check", level="advanced"),
    _field("printer", "opencreator_flow_calibration", "OpenCreator: Flow calibration", "picker",
           "OpenCreator printers only. printer leaves flow (pressure advance) calibration at print start to the printer's own switch; "
           "on or off overrides it for every print Print Handy slices, by writing the full "
           "C5_PRINT_START line into the file. OpenCreator 0.1.11 and later ignore this setting.",
           choices=("printer", "on", "off"), validator="settings opencreator override check", level="advanced"),
    _field("printer", "opencreator_purge", "OpenCreator: Bucket purge", "picker",
           "OpenCreator printers only. printer leaves purging each prepared tool into the bucket to the printer's own switch; "
           "on or off overrides it for every print Print Handy slices, by writing the full "
           "C5_PRINT_START line into the file.",
           choices=("printer", "on", "off"), validator="settings opencreator override check", level="advanced"),
    _field("printer", "opencreator_purge_line", "OpenCreator: Purge line", "picker",
           "OpenCreator printers only. printer leaves the purge line drawn in front of the print to the printer's own switch; "
           "on or off overrides it for every print Print Handy slices, by writing the full "
           "C5_PRINT_START line into the file.",
           choices=("printer", "on", "off"), validator="settings opencreator override check", level="advanced"),
    _field("printer", "opencreator_purge_line_all_tools", "OpenCreator: Purge line for every tool", "picker",
           "OpenCreator printers only. printer leaves a purge line for every used tool to the printer's own switch; "
           "on or off overrides it for every print Print Handy slices, by writing the full "
           "C5_PRINT_START line into the file.",
           choices=("printer", "on", "off"), validator="settings opencreator override check", level="advanced"),
    _field("printer", "opencreator_bed_leveling", "OpenCreator: Bed leveling", "picker",
           "OpenCreator printers only. printer leaves a fresh adaptive mesh before each print to the printer's own switch; "
           "on or off overrides it for every print Print Handy slices, by writing the full "
           "C5_PRINT_START line into the file.",
           choices=("printer", "on", "off"), validator="settings opencreator override check", level="advanced"),
    _field("printer", "opencreator_host_pressure_advance", "OpenCreator: Host pressure advance test", "picker",
           "OpenCreator printers only. printer leaves the experimental host pressure advance test to the printer's own switch; "
           "on or off overrides it for every print Print Handy slices, by writing the full "
           "C5_PRINT_START line into the file.",
           choices=("printer", "on", "off"), validator="settings opencreator override check", level="advanced"),
    _field("printer", "opencreator_buildplate_check", "OpenCreator: build plate check", "picker",
           "OpenCreator printers only. printer leaves the firmware's build plate check on; off "
           "skips it for prints Print Handy slices, by writing the full C5_PRINT_START line "
           "into the file.",
           choices=("printer", "off"), validator="settings opencreator override check", level="advanced"),
    _field("printer", "forgex_timelapse", "Forge-X: timelapse", "picker",
           "Forge-X printers only. printer leaves the printer's own timelapse switch in charge; "
           "off adds TIMELAPSE=0 to the start line of prints Print Handy slices, so they make "
           "no timelapse. Forge-X cannot be told to make one for a single print.",
           choices=("printer", "off"), validator="settings forgex timelapse check", level="advanced"),
    _field("printer", "pause_prompt", "Pause reason pop-up", "toggle",
           "When Print Handy pauses this printer it always puts the reason in the printer "
           "message (M117), which HelixScreen, the printer's LCD, Mainsail and Fluidd show. "
           "Turn this on to also pop up a Klipper prompt with the reason, for screens that "
           "never show that message, such as Guppy Screen. Off by default, so a screen that "
           "already shows the reason does not show it twice. Klipper printers only.",
           validator="settings pause prompt check", level="advanced"),
    # Bot and chat platform (guided setup: mode, plus bot platform from #164).
    _field("bot", "platform", "Bot platform", "picker",
           "Chat platform the standalone bot talks to.",
           choices_source=SOURCE_BOT_PLATFORMS, validator="settings bot platform check", level="basic"),
    _field("discord", "chat_id", "Discord print channel", "text",
           "Numeric ID of the print channel (Developer Mode > Copy Channel ID).",
           validator="guided chat ID", level="advanced"),
    _field("discord", "allowed_user_ids", "Discord allowed users", "id_list",
           "Optional whitelist: numeric Discord user IDs allowed to use Print Handy, separated "
           "by commas or spaces. Empty (the default) lets everyone in the print channel use it.",
           validator="guided user IDs / settings.user_ids", level="advanced"),
    _field("discord", "denied_user_ids", "Discord denied users", "id_list",
           "Optional deny list: numeric Discord user IDs refused even when listed or the "
           "approval user, separated by commas or spaces.",
           validator="settings.user_ids", level="advanced"),
    _field("discord", "approval_user_id", "Discord approval users", "id_list",
           "Numeric Discord user IDs allowed to approve prints, separated by commas or spaces. "
           "Each one is always allowed to use the bot. Add everyone who should be able to approve.",
           validator="settings.user_ids", level="advanced"),
    _field("discord", "approval_all_users", "Anyone in the channel can approve", "toggle",
           "When on, every user allowed to use the bot in the print channel can approve prints, "
           "and the approval users above are no longer required for that. Off by default; "
           "leave it off to restrict approval to the approval users above.",
           validator="settings approval check", level="advanced",
           danger="Turning this on lets every allowed user in the print channel approve a print start."),
    _field("discord", "timezone", "Timezone", "picker",
           "IANA timezone name used for display and the daily reset.",
           choices_source=SOURCE_TIMEZONES, level="basic"),
    _field("discord", "mention_starter", "Mention who started the print", "toggle",
           "On by default: when a print needs its starter (Discord, Telegram or Matrix), the post @mentions "
           "only the user who started that print — the post that ends it (complete, "
           "cancelled or stopped with an error) and the alerts that need a person (the "
           "camera watchdog, a pause or stop from an error or runout), once per problem. "
           "Setup, slicing, progress and other routine posts never mention anyone, so "
           "everyone else in the channel can use mention-only notifications and stay "
           "unpinged by other people's prints. Off: no post mentions anyone, as before. "
           "A print started outside the bot (at the printer, from another app) has no "
           "recorded starter and never mentions anyone.",
           validator="settings discord check", level="advanced"),
    _field("discord", "ask_which_parts", "Ask which parts to print", "toggle",
           "Off by default: when a model's files are all different parts (a shell, a "
           "lid and a spring, with no versions to choose between), every part prints "
           "on one job and the chat says which. On: ask Print all or Choose files "
           "first, so you can print only some of them. Versions of one part, and a "
           "3MF offered next to its STL files, are always asked. Applies on every "
           "chat platform.",
           validator="settings discord check", level="advanced"),
    _field("telegram", "chat_id", "Telegram chat", "text",
           "Telegram chat (group) ID; group and channel IDs are negative.",
           validator="settings telegram check", level="advanced"),
    _field("telegram", "allowed_user_ids", "Telegram allowed users", "id_list",
           "Telegram user IDs allowed to use the standalone bot, separated by commas or spaces.",
           validator="settings.user_ids (telegram)", level="advanced"),
    _field("telegram", "approval_user_id", "Telegram approval users", "id_list",
           "Telegram user IDs allowed to approve prints, separated by commas or spaces; always allowed.",
           validator="settings.user_ids (telegram)", level="advanced"),
    _field("matrix", "homeserver_url", "Matrix homeserver URL", "url",
           "Matrix homeserver base URL, for example https://matrix.org.",
           validator="settings matrix check", level="advanced"),
    _field("matrix", "room_id", "Matrix room", "text",
           "Matrix room ID of the print room (starts with '!'); the room must be unencrypted.",
           validator="settings matrix check", level="advanced"),
    _field("matrix", "allowed_user_ids", "Matrix allowed users", "id_list",
           "Matrix user IDs allowed to use the standalone bot, full @user:server form, "
           "separated by commas or spaces.",
           validator="settings.matrix_user_ids", level="advanced"),
    _field("matrix", "approval_user_id", "Matrix approval users", "id_list",
           "Matrix user IDs allowed to approve prints, full @user:server form, separated by "
           "commas or spaces; always allowed.",
           validator="settings.matrix_user_ids", level="advanced"),
    # Printer connections and Spoolman (guided setup: Moonraker and Spoolman URLs).
    _field("services", "moonraker_url", "Moonraker URL", "url",
           "The address Print Handy uses to talk to a Moonraker printer. That can be "
           "Moonraker on the printer, or Klipper on another computer. Example: "
           "http://printer.local:7125.",
           validator="guided service URL / settings services check", level="basic"),
    _field("services", "octoprint_url", "OctoPrint URL", "url",
           "The address Print Handy uses to talk to OctoPrint, including an OctoPi "
           "that is not running on the printer. Example: http://octopi.local.",
           validator="settings services check", level="basic"),
    _field("bambu", "lan_host", "Bambu Lab LAN host", "host",
           "Bambu Lab LAN hostname or IP. Not a full URL. Empty means no LAN connection.",
           validator="settings bambu check", level="basic"),
    _field("bambu", "lan_serial", "Printer serial", "text",
           "Bambu Lab printer serial number. The LAN connection needs the host and "
           "the serial together — settings validation refuses one without the other. "
           "The LAN access code itself stays in the environment, never here.",
           validator="settings bambu check", level="basic"),
    _field("prusa", "link_host", "PrusaLink host", "host",
           "PrusaLink hostname or IP. Not a full URL. Empty means no LAN connection.",
           validator="settings prusa check", level="basic"),
    _field("flashforge_stock", "host", "Flashforge stock host", "host",
           "Stock Flashforge LAN hostname or IP. Not a full URL. Empty means offline.",
           validator="settings flashforge stock check", level="basic"),
    _field("elegoo_sdcp", "host", "Elegoo SDCP host", "host",
           "Elegoo SDCP hostname or IP. Not a full URL. Empty means no LAN connection.",
           validator="settings elegoo sdcp check", level="basic"),
    _field("services", "spoolman_url", "Spoolman URL", "url",
           "Spoolman URL for filament inventory; empty when Spoolman is not used.",
           validator="guided Spoolman URL / settings services check", level="basic"),
    _field("spool", "accounting", "Spoolman accounting", "picker",
           "Who counts filament usage: auto keeps Print Handy counting, "
           "except on firmware that picks the active spool itself (OpenCreator) "
           "with a Moonraker Spoolman link; print_handy or printer name the one authority. The "
           "other side never charges, so nothing is counted twice. A printer "
           "entry's spoolman_accounting overrides this for that printer.",
           choices=settings.SPOOL_ACCOUNTING_VALUES[1:],
           validator="settings spool check", level="basic"),
    _field("spool", "prompt_brand", "Ask brand for new spools", "toggle",
           "Ask for the brand/vendor during the conversational new-spool "
           "walkthrough. On by default: the brand step is part of the "
           "walkthrough; off skips brand and the spool is created "
           "without one.",
           validator="settings spool check", level="basic"),
    _field("spool", "low_days", "Running low after", "number",
           "How many days of filament left counts as running low on the Data page.",
           validator="settings spool check", minimum=1, maximum=365, level="basic"),
    _field("spool", "days_on_hand", "Days of filament to keep", "number",
           "The restock list suggests enough grams to cover this many days, "
           "minus what is already on hand, including sealed spools.",
           validator="settings spool check", minimum=1, maximum=365, level="basic"),
    # Print cost calculator (#1625): the workspace defaults the one cost
    # engine reads. Every field here is consumed by core.cost; per-printer
    # profiles are the file-only [cost_printers] table (see the group note).
    _field("cost", "currency_code", "Cost currency code", "picker",
           "ISO currency code for every cost figure and stored quote. "
           "Historical records keep the currency "
           "they were stored with; they are never converted.",
           choices=("USD", "EUR", "GBP", "JPY", "CAD", "AUD", "NZD", "CHF",
                    "CNY", "HKD", "SGD", "SEK", "NOK", "DKK", "PLN", "CZK",
                    "HUF", "KRW", "INR", "BRL", "MXN", "ZAR", "TRY", "ILS",
                    "AED"),
           validator="settings cost check", level="basic"),
    _field("cost", "electricity_rate_per_kwh", "Electricity rate per kWh", "number",
           "Your electricity price per kilowatt hour. Print energy is "
           "average watts times hours, never the power supply rating.",
           validator="settings cost check", minimum=0, level="basic"),
    _field("cost", "labor_rate_per_hour", "Labor rate per hour", "number",
           "Prep, post-processing and packing time priced at this rate. "
           "Set 0 for the hobby preset: the labor line still shows, at zero.",
           validator="settings cost check", minimum=0, level="advanced"),
    _field("cost", "failure_rate_fdm", "Failure rate (FDM)", "number",
           "Share of FDM attempts that fail, as a fraction (0.05 is 5 "
           "percent). Repeatable lines are divided by 1 minus this rate.",
           validator="settings cost check", minimum=0, maximum=0.95, level="advanced"),
    _field("cost", "failure_rate_resin", "Failure rate (resin)", "number",
           "Share of resin attempts that fail, as a fraction (0.10 is 10 "
           "percent). Repeatable lines are divided by 1 minus this rate.",
           validator="settings cost check", minimum=0, maximum=0.95, level="advanced"),
    _field("cost", "pricing_mode", "Selling price mode", "picker",
           "Margin (share of the final price): price is cost divided by "
           "1 minus the margin. Markup (added to cost): price is cost "
           "times 1 plus the markup. The two are not interchangeable.",
           choices=("margin", "markup"), validator="settings cost check", level="advanced"),
    _field("cost", "default_margin", "Default margin or markup", "number",
           "The default profit fraction for selling prices, read as a "
           "margin or a markup according to the selling price mode.",
           validator="settings cost check", minimum=0, maximum=0.95, level="advanced"),
    _field("cost", "tax_rate", "Tax rate", "number",
           "Sales tax or VAT rate as a fraction (0.20 is 20 percent), "
           "applied to selling prices according to the tax mode.",
           validator="settings cost check", minimum=0, level="advanced"),
    _field("cost", "tax_mode", "Tax mode", "picker",
           "add_on_top adds tax to the selling price; included means the "
           "selling price already contains the tax; none applies no tax.",
           choices=("add_on_top", "included", "none"), validator="settings cost check", level="advanced"),
    _field("cost", "marketplace_fee_rate", "Marketplace fee rate", "number",
           "Marketplace fee as a fraction of the selling price; the "
           "price is grossed up by it before tax. 0 means no marketplace.",
           validator="settings cost check", minimum=0, maximum=0.95, level="advanced"),
    _field("cost", "overhead_percent", "Overhead percent", "number",
           "Optional overhead as a fraction of the job subtotal (rent, "
           "software, support time), counted once per job. 0 is off.",
           validator="settings cost check", minimum=0, level="advanced"),
    _field("cost", "flat_fee_per_job", "Flat fee per job", "number",
           "Optional flat fee added to every job at cost. 0 is off.",
           validator="settings cost check", minimum=0, level="advanced"),
    _field("cost", "default_filament_cost_per_kg", "Default filament cost per kilogram", "number",
           "Fallback material price when neither Spoolman nor the slicer "
           "embedded a price for a filament line.",
           validator="settings cost check", minimum=0, level="advanced"),
    _field("cost", "cost_mode", "Cost mode", "picker",
           "hobby leads answers and Wrapped with what a print cost out of "
           "pocket (filament, power, consumables). seller leads with the "
           "full cost a quote must recover, labor and machine wear "
           "included, and shows selling prices. Both are always recorded.",
           choices=("hobby", "seller"), validator="settings cost check", level="advanced"),
    _field("cost", "resin_ipa_per_print", "Resin IPA per print", "number",
           "IPA lost per wash, priced per resin print.",
           validator="settings cost check", minimum=0, level="advanced"),
    _field("cost", "resin_ppe_per_print", "Resin cleanup and PPE per print", "number",
           "Gloves, towels and other cleanup per resin print.",
           validator="settings cost check", minimum=0, level="advanced"),
    _field("cost", "ready_card_estimate", "Show estimated cost on the Ready card", "toggle",
           "Turn this on to add an Estimated cost line to the chat Ready card once a job "
           "is sliced, and to the convert result. Off by default, including every other "
           "message and screen. The /print-cost command, the Web UI calculator "
           "and the stored cost are not affected.",
           validator="settings cost check", level="advanced"),
    _field("cost", "printer_screen_cost", "Show cost on the printer's screen", "toggle",
           "Turn this on to send the filament and power cost of each print to the "
           "printer's own screen: an estimate when the print is sent and the recorded "
           "cost when it finishes. It needs a printer reached through Moonraker with "
           "HelixScreen. Off by default: nothing about cost is written to the printer. "
           "A cost sent earlier stays on the printer for that file until it is sliced again.",
           validator="settings cost check", level="advanced"),
    # Event notifications (#622): print events out of chat, over MQTT
    # and/or ntfy. Neither channel's credential is a field: the MQTT
    # password is MQTT_PASSWORD and the ntfy access token is
    # NTFY_ACCESS_TOKEN, both environment only — the help texts say so,
    # matching the catalog's no-secrets rule.
    _field("notify", "mqtt_enabled", "MQTT events", "toggle",
           "Publish print events (started, paused, runout, complete, failed) to "
           "an MQTT broker. Off by default; a failed publish never "
           "blocks chat or a print.",
           validator="settings notify check", level="advanced"),
    _field("notify", "mqtt_host", "MQTT broker host", "host",
           "MQTT broker hostname or IP; empty keeps MQTT off even with the "
           "switch on.",
           validator="settings notify check", level="advanced"),
    _field("notify", "mqtt_port", "MQTT broker port", "number",
           "MQTT broker port; 0 uses the default 1883.",
           validator="settings notify check", minimum=0, maximum=65535, level="advanced"),
    _field("notify", "mqtt_topic", "MQTT topic root", "text",
           "Topic root each event is published under, as <topic root>/<event> — "
           "for example print-handy/print_started.",
           validator="settings notify check", level="advanced"),
    _field("notify", "mqtt_username", "MQTT username", "text",
           "MQTT broker username; empty connects anonymously. The password is "
           "MQTT_PASSWORD in the environment — it is never a setting and has "
           "no field here.",
           validator="settings notify check", level="advanced"),
    _field("notify", "mqtt_roast", "MQTT last-roast sensor", "toggle",
           "Publish each printer's last roast as a retained MQTT sensor "
           "for Home Assistant, with discovery, on the broker above: "
           "<topic root>/<printer>/last_roast. On by default; it rides "
           "the MQTT switch and the roast switch, so it is off whenever "
           "either is. Turn it off to keep the event topics without the "
           "per-printer roast sensor.",
           validator="settings notify check", level="advanced"),
    _field("notify", "ntfy_enabled", "ntfy events", "toggle",
           "Publish the same print events to an ntfy topic. Off by "
           "default; a failed publish never blocks chat or a print.",
           validator="settings notify check", level="advanced"),
    _field("notify", "ntfy_url", "ntfy server URL", "url",
           "ntfy server URL, for example https://ntfy.sh. The topic below is "
           "appended to it, or name the topic in the URL itself and leave "
           "the topic empty.",
           validator="settings notify check", level="advanced"),
    _field("notify", "ntfy_topic", "ntfy topic", "text",
           "ntfy topic the events are published to. A protected topic's access "
           "token is NTFY_ACCESS_TOKEN in the environment — never a setting.",
           validator="settings notify check", level="advanced"),
    # Firmware update alerts: one chat alert per new release of a
    # component an apply-eligible printer's Moonraker reports, with an
    # Update button that runs the confirmed /print-firmware update path.
    _field("firmware", "update_alerts", "Firmware update alerts", "toggle",
           "Post one chat notice when the firmware a printer runs has a new "
           "release, and on a printer Print Handy can apply updates on, one "
           "alert per new component version its Moonraker reports (ZMod, "
           "HelixScreen, Klipper, Moonraker, Fluidd and the rest). The alert's "
           "Update button asks once more and "
           "checks the printer is idle before anything is sent; nothing updates "
           "on its own.",
           validator="settings firmware check", level="advanced"),
    _field("firmware", "update_check_hours", "Update check interval (hours)", "number",
           "Hours between update checks for each printer (1 to 168). A check is "
           "skipped while the printer is printing.",
           validator="settings firmware check", minimum=1, maximum=168, level="advanced"),
    _field("firmware", "update_channel", "Firmware prerelease subscription", "picker",
           "The least stable prerelease track to hear about, for firmware that "
           "publishes prereleases: stable hears about finals only, rc adds "
           "release candidates, beta adds betas, and alpha adds every other "
           "prerelease. A subscribed prerelease is announced and shown like a "
           "release, labeled with its track, and is still installed only "
           "through the confirmed update path.",
           choices=tuple(settings.FIRMWARE_UPDATE_CHANNELS),
           validator="settings firmware check", level="advanced"),
    _field("firmware", "hide_bundled_updates", "Hide bundled component updates", "toggle",
           "On by default for all printers. Off shows bundled components in reports only. "
           "It does not allow independent installs or bypass stock firmware compatibility checks.",
           validator="settings firmware check", level="advanced"),
    _field("firmware", "forgex_apply", "Forge-X: install updates from chat", "toggle",
           "Off by default. On lets /print-firmware update forge-x install a Forge-X "
           "update within your version line, after a confirmation, only while the printer "
           "is idle, verified by re-reading. Not yet verified on a real Forge-X printer.",
           validator="settings firmware check", level="advanced",
           danger="Turning this on lets a chat command install a firmware update on the printer."),
    _field("firmware", "notice_firmwares", "Firmware release notices", "picker",
           "Which firmware lines get a chat notice when they publish a new release. "
           "Others show on the Firmware page only.",
           choices=("zmod", "opencreator", "forge-x", "paxx12", "helixscreen", "klipper",
                    "moonraker", "octoprint", "marlin", "prusa-buddy-mk4s", "prusa-buddy-coreone",
                    "prusa-buddy-xl", "prusa-buddy-mini", "qidi-q1pro", "qidi-xplus3",
                    "qidi-xplus4", "qidi-xmax3", "qidi-xsmart3"),
           validator="settings firmware check", level="advanced"),
    # External sliced-job intake (#1525): the opt-in watched folder. The
    # directory is the one allowlisted folder; a draft card never prints
    # or charges on its own.
    _field("external_intake", "enabled", "External intake (watched folder)", "toggle",
           "Off by default. On lets the External intake page watch the one "
           "folder named below for jobs sliced outside Print Handy and show "
           "them as draft cards. A card never prints or charges a spool; "
           "recording a print takes the page's Mark as printed confirmation.",
           validator="settings external intake check", level="advanced"),
    _field("external_intake", "directory", "External intake folder", "text",
           "The one folder the external intake may look in. Empty scans "
           "nothing. Files elsewhere are never intake, and links out of "
           "this folder are refused.",
           validator="settings external intake check", level="advanced"),
    _field("external_intake", "max_bytes", "External intake max file size (bytes)", "number",
           "Largest single file the intake accepts, in bytes.",
           validator="settings external intake check", minimum=1, maximum=2147483648, level="advanced"),
    # AI and models: the one OpenAI-compatible endpoint in one group.
    # Only the URL and model names are fields — the endpoint's API key
    # stays in the environment, like every other secret. Every model
    # call posts here (#1731): Web Chat replies, design, camera and
    # image checks, label and purchase reads and model-file edits. A
    # per-purpose model name (design.model, or the file-only [ai] tier
    # tables) overrides the model for that purpose only.
    _field("llm", "chat_url", "AI endpoint URL", "url",
           "The one OpenAI-compatible endpoint every model call posts to: "
           "Web Chat replies, design, camera and image checks, label and "
           "purchase reads and model-file edits. Empty leaves every AI "
           "feature off. Its API key stays in the environment.",
           validator="settings llm check", level="advanced"),
    _field("llm", "model", "AI model", "text",
           "Model the AI endpoint uses, unless a per-purpose model name "
           "(design model below, or a file-only [ai] tier table) overrides "
           "it for that purpose.", level="advanced"),
    _field("design", "model", "Design model", "text",
           "Model name /print-design uses on the AI endpoint; empty uses "
           "the AI model. Also the heavy tier's default model name.", level="advanced"),
    _field("ai", "allowed_users", "AI edit users", "id_list",
           "Who may use the AI edit lane: user IDs in the form your platform "
           "uses — numeric IDs on Discord and Telegram, full Matrix IDs like "
           "@user:server on Matrix — separated by commas or spaces. Empty "
           "(the default) leaves the lane open to every user the gateway "
           "already authorizes.",
           validator="settings ai check", level="advanced"),
    _field("ai", "edit_requests_per_hour", "AI edit requests per hour", "number",
           "How many AI edit requests each authorized user may make per "
           "hour; 20 by default. 0 disables the limit.",
           validator="settings ai check", minimum=0, level="advanced"),
    _field("vision", "ai_enabled", "Send camera frames to the AI endpoint", "toggle",
           "Off by default: camera checks run on this machine with the local "
           "failure detector (Camera, timelapse and images), and no frame or "
           "photo leaves it. On sends camera frames and photos to the one AI "
           "endpoint (the [ai.small] tier over [llm]) for the camera watchdog, "
           "the idle plate checks, spool label reads and purchase reads. With "
           "an endpoint configured it is tried before the local detector.",
           validator="settings vision check", level="advanced"),
    # Images (the camera source type and the snapshot URL the watchdog
    # uses; visual_watch itself is the next group. The endpoint's API key
    # stays in the environment, and there is no key field.)
    _field("services", "camera_source", "Camera source", "picker",
           "Which camera still images come from: auto follows the configured "
           "printer vendor's rule, or pin one source — moonraker = the Moonraker "
           "webcam snapshot only, bambu = the printer's own Bambu camera, go2rtc = "
           "the go2rtc fan-out only (put the camera's rtsp:// address in RTSP "
           "stream URL), none = no camera images anywhere. The watchdog stills, "
           "the timelapse capture source and the Bambu camera paths all honor "
           "the pin and name it when they refuse. bambu is offered only when a "
           "Bambu Lab printer is configured.",
           choices_source=SOURCE_CAMERA_SOURCES, validator="settings camera source check", level="advanced"),
    _field("services", "camera_snapshot_url", "Camera snapshot URL", "url",
           "Camera snapshot URL for status images and the camera watchdog. Left "
           "empty in the settings file, it is derived from the Moonraker host "
           "(http://<host>/webcam/?action=snapshot), and this field shows that "
           "derived address; saving it unchanged keeps it derived.",
           validator="settings services check", level="advanced"),
    _field("timelapse", "capture_source_url", "RTSP stream URL", "text",
           "An rtsp:// or rtsps:// address. Print Handy hands it to go2rtc, which holds "
           "the one camera connection and fans the stream out for timelapse and live view. "
           "A go2rtc ffmpeg: source is also accepted. Empty keeps the snapshot URL.",
           validator="settings timelapse check", level="advanced"),
    _field("vision", "local_detector_enabled", "Local failure detector", "toggle",
           "On by default: the camera watchdog checks prints with a failure "
           "detector that runs on this machine, so spaghetti and other failed "
           "prints are spotted with no AI service, no cloud and no key, and no "
           "frame leaves the house. The pinned model (PrintGuard Standard "
           "failure detector by Oliver Bravery, AGPL-3.0-only weights, about "
           "21 MB) ships inside "
           "the Docker image; a source install downloads it once from the "
           "pinned PrintGuard GitHub commit. It is SHA-256 verified. It spots "
           "failures only: the empty-plate check needs the local empty-plate "
           "reference or a vision endpoint. Off turns it off.",
           validator="settings vision check", level="advanced"),
    _field("vision", "watch_source", "Watchdog verdict source", "picker",
           "Which route judges the camera watchdog's frames: auto (the default) "
           "uses the local failure detector, unless camera frames go to a vision "
           "endpoint (AI and models) and one is configured, which is then tried "
           "first; local always uses the local detector and never calls an "
           "endpoint, and counts as turning the detector on for the watch; "
           "endpoint uses only the vision endpoint and never the local "
           "detector. Spool-label reads and roasts never follow this setting.",
           choices=tuple(settings.WATCH_SOURCES), validator="settings vision check", level="advanced"),
    _field("vision", "local_model_path", "Local detector model path", "text",
           "Where the local failure detector's ONNX model file lives. "
           "Empty uses the default location (a models folder under the "
           "data folder) and the pinned model; name a model file you "
           "placed yourself to run fully offline.",
           validator="settings vision check", level="advanced"),
    _field("vision", "roast_enabled", "Roasts", "toggle",
           "The one-line roast: one per print on the completion post, and on "
           "request in chat (\"roast my last print\"), on every platform. "
           "On by default; it comes from the local roast corpus and needs no "
           "LLM or endpoint. Off turns roasts off everywhere — chat posts, "
           "the printer screen tip and the Home Assistant roast sensor — "
           "without disabling camera checks.",
           validator="settings vision check", level="advanced"),
    _field("vision", "roast_intensity", "Roast intensity", "text",
           "Tone preference for labelled jokes: mild, sharp (default), or harsh. "
           "Not a safety filter for older unlabelled jokes.",
           validator="settings vision check", level="advanced"),
    _field("vision", "roast_custom_bank", "Roast custom bank", "text",
           "Path to a JSON file of your own roast lines, drawn alongside the "
           "shipped local corpus on completed prints. "
           "Empty (the default) means no custom bank. Entries pass the "
           "same validation as the shipped corpus; a file that cannot be "
           "read is ignored with the problem named in the log.",
           validator="settings vision check", level="advanced"),
    _field("vision", "local_empty_enabled", "Local empty-plate reference", "toggle",
           "The idle empty-plate checks (auto light-off, the next-plate "
           "offer) can judge the plate against a reference photo of your "
           "empty plate, captured once with /print-plate-calibrate in "
           "chat — entirely on this machine, no vision endpoint needed. "
           "Off by default. Idle checks only; a reference older than "
           "30 days stops being trusted, so capture again after moving "
           "the camera or the plate.",
           validator="settings vision check", level="advanced"),
    _field("vision", "auto_light_off_minutes", "Auto light-off minutes", "number",
           "Auto light-off: the printer light turns on when a print "
           "starts and off again after the camera has seen an empty plate "
           "for this many minutes. 0 = off (the default). Needs the local "
           "empty-plate reference or a vision endpoint: the local failure "
           "detector cannot tell an empty plate. Covers Moonraker, Bambu "
           "Lab and Elegoo SDCP printers; other families have no light "
           "to switch.",
           validator="settings vision check", minimum=0, level="advanced"),
    _field("vision", "light_object", "Light object", "text",
           "The Moonraker light object the auto light-off switches, for "
           "example 'led chamber_led', 'neopixel sb_leds' or "
           "'output_pin caselight'. Empty auto-discovers: the printer's "
           "light object is used only when there is exactly one. Bambu "
           "Lab and Elegoo SDCP printers ignore this — their chamber "
           "light is a fixed protocol target.",
           validator="settings vision check", level="advanced"),
    # Camera watch.
    _field("visual_watch", "enabled", "Camera watch", "toggle",
           "Camera watchdog switch; the watchdog is alert-only and never controls the printer.",
           validator="settings visual_watch check", level="advanced"),
    _field("visual_watch", "sensitivity", "Camera watch sensitivity", "number",
           "Camera watchdog sensitivity, 1 (quietest) to 5 (most alerts).",
           validator="settings visual_watch check", minimum=1, maximum=5, level="advanced"),
    _field("visual_watch", "early_layers", "Camera watch early layers", "number",
           "Risky prints (slicer finding, print anyway, supports decision) are checked on every layer change for this many first layers.",
           validator="settings visual_watch check", minimum=1, maximum=1000, level="advanced"),
    _field("visual_watch", "early_interval_s", "Camera watch early interval", "number",
           "Seconds between camera checks of a risky print during its early layers, even when no layer changes.",
           validator="settings visual_watch check", minimum=1, maximum=3600, level="advanced"),
    _field("visual_watch", "auto_pause_early", "Camera watch auto-pause (pauses the printer)", "toggle",
           "PAUSES THE PRINTER after two suspicious camera verdicts in a row during a risky print's early layers. Never cancels; the alert keeps stop and resume. Off by default.",
           validator="settings visual_watch check", level="advanced"),
    # Timelapse (the mode type picker, render waiting, size cap, retention,
    # and the SSH archive target). ssh_key is a filesystem *path* — the
    # same plain string the YAML already stores — never key contents, so
    # it is a text field like any other path and no secret value is involved.
    _field("timelapse", "capture_enabled", "In-container capture", "toggle",
           "Print Handy captures the timelapse itself, polling camera frames "
           "in-container. In rendered mode a finished capture is "
           "preferred over the printer-rendered clip; in container mode "
           "capture is the timelapse; mode off stops capture whatever "
           "this says.",
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "capture_trigger", "Capture trigger", "picker",
           "How in-container capture takes frames: interval = "
           "a frame every capture interval; layer = a frame on each layer "
           "change the printer reports; both = either trigger takes a frame.",
           choices=tuple(settings.CAPTURE_TRIGGERS),
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "capture_interval_s", "Capture interval", "number",
           "Seconds between captured frames for the interval capture "
           "trigger; above 0, at most 3600.",
           validator="settings timelapse check", maximum=3600, level="advanced"),
    _field("timelapse", "capture_max_frames", "Capture max frames", "number",
           "Most frames captured for one print. Capture stops "
           "at the cap and keeps the frames already taken; 0 turns the cap off.",
           validator="settings timelapse check", minimum=0, level="advanced"),
    _field("timelapse", "capture_max_bytes", "Capture max size", "number",
           "Largest total size of one print's captured frames, in bytes. "
           "Capture stops at the cap and keeps the frames "
           "already taken; 0 turns the cap off.",
           validator="settings timelapse check", minimum=0, level="advanced"),
    _field("timelapse", "mode", "Timelapse mode", "picker",
           "How timelapses are made: rendered = the printer renders it "
           "(moonraker-timelapse), with in-container capture preferred when on; "
           "container = the in-container capture is the timelapse and the "
           "printer-rendered path is not used; off = no timelapses — capture "
           "and the rendered path both stop. A file value left empty derives "
           "rendered when a Moonraker URL is configured, else container when "
           "in-container capture is on, else off.",
           choices=tuple(settings.TIMELAPSE_MODES), validator="settings timelapse check", level="advanced"),
    _field("timelapse", "encoder", "Timelapse encoder", "picker",
           "ffmpeg encoder for the timelapse sizing shrink: cpu (libx264), "
           "vaapi, qsv or nvenc. Hardware choices need the GPU passed "
           "through to the container; a hardware encode that fails falls "
           "back to cpu automatically.",
           choices=tuple(settings.TIMELAPSE_ENCODERS), validator="settings timelapse check", level="advanced"),
    _field("timelapse", "capture_encoder", "Capture encoder", "picker",
           "Encoder preference for the in-container capture assembly "
           "encode: cpu (libx264, no GPU probing), auto (VAAPI, then "
           "NVENC, then QSV, then CPU), vaapi, nvenc or qsv. A failing or "
           "unavailable hardware encoder falls back to CPU.",
           choices=tuple(settings.CAPTURE_ENCODERS), validator="settings timelapse check", level="advanced"),
    _field("timelapse", "render_wait_s", "Timelapse render wait", "number",
           "How long to wait for a printer-rendered timelapse to appear after a print "
           "finishes, in seconds.",
           validator="settings type check", minimum=1, level="advanced"),
    _field("timelapse", "render_poll_s", "Timelapse render poll", "number",
           "How often to check for the rendered timelapse while waiting, in seconds.",
           validator="settings type check", minimum=1, level="advanced"),
    _field("timelapse", "max_bytes", "Timelapse max size", "number",
           "Largest timelapse file kept or sent, in bytes.",
           validator="settings type check", minimum=1, level="advanced"),
    _field("timelapse", "local_retention_days", "Timelapse local retention", "number",
           "Days a rendered timelapse is kept locally before cleanup.",
           validator="settings type check", minimum=0, level="advanced"),
    _field("timelapse", "target_length_s", "Target timelapse length", "number",
           "Length in seconds the finished timelapse aims for; frames per second is chosen from the frame count to hit it.",
           validator="settings type check", minimum=1, level="advanced"),
    _field("timelapse", "min_fps", "Timelapse minimum fps", "number",
           "Lowest playback frames per second. A long capture is decimated to stay at or under the target length.",
           validator="settings type check", minimum=1, level="advanced"),
    _field("timelapse", "max_fps", "Timelapse maximum fps", "number",
           "Highest playback frames per second. A short capture is held on each frame to reach the minimum length.",
           validator="settings type check", minimum=1, level="advanced"),
    _field("timelapse", "min_length_s", "Timelapse minimum length", "number",
           "Shortest finished timelapse in seconds; a very short capture holds frames to reach it. 0 turns it off.",
           validator="settings type check", minimum=0, level="advanced"),
    _field("timelapse", "hold_last_frame_s", "Timelapse end hold", "number",
           "Seconds the last frame stays on screen at the end. 0 turns it off.",
           validator="settings type check", minimum=0, level="advanced"),
    _field("timelapse", "plan_clip_retention_days", "Plan clip retention", "number",
           "Days an unfinished plan's timelapse clip store is kept before cleanup.",
           validator="settings type check", minimum=0, level="advanced"),
    _field("timelapse", "archive_host", "Timelapse archive host", "host",
           "SSH host finished timelapses are copied to for archiving; empty turns archiving off.",
           validator="settings type check", level="advanced"),
    _field("timelapse", "archive_dir", "Timelapse archive directory", "text",
           "Directory on the archive host that receives timelapse files.",
           validator="settings type check", level="advanced"),
    _field("timelapse", "ssh_key", "Timelapse archive SSH key path", "text",
           "Filesystem path of the SSH private key for the archive host; only the path "
           "is stored here, never the key contents.",
           validator="settings type check", level="advanced"),
    _field("timelapse", "wrapped_enabled", "Wrapped", "toggle",
           "Pasta Wrapped: the once-a-year recap over the "
           "print records. On by default and counting all year, but like any good "
           "present it stays wrapped: the year opens on December 1, and the Wrapped "
           "tab shows under Data only in December and January. While off, the "
           "Wrapped page is not in the navigation and its routes refuse by name. "
           "The Data tab has its own switch below.",
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "data_enabled", "Data tab", "toggle",
           "The Data tab: read-only statistics over the print "
           "records. On by default; while the key is unset it follows "
           "the Wrapped switch above, and setting it pins the Data "
           "tab on or off independently. Saving a change to the "
           "Wrapped switch alone keeps it following, so after the "
           "restart the Data tab takes Wrapped's new value; changing "
           "this toggle is what sets it. While off, the "
           "Data page is not in the navigation and its routes refuse "
           "by name.",
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "wrapped_video", "Wrapped video", "toggle",
           "The on-demand Wrapped video compile: a local video of the "
           "year's slides, the local commentary and the year's timelapses. No "
           "AI model is used. On by "
           "default, and it needs the Wrapped switch above on. "
           "The video is generated only when the operator asks, and never sent anywhere.",
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "wrapped_tts_engine", "Wrapped narration", "picker",
           "Spoken narration for the Wrapped video: piper (the default; the "
           "local Piper binary, paths.piper with the voice model at "
           "paths.piper_model, used when it is available — a missing binary "
           "or model is named in the video result and the video is still "
           "made, without narration) or none (no narration). No AI model "
           "and no cloud service: the narration never leaves this machine.",
           choices=tuple(settings.WRAPPED_TTS_ENGINES),
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "vertical_short", "Vertical short timelapse", "toggle",
           "Also post a 9:16 vertical version of each finished timelapse, "
           "alongside the timelapse itself. Off by default.",
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "vertical_short_mode", "Vertical short fill", "picker",
           "How a vertical short fills its 9:16 frame: pad fills it with a "
           "blurred background; crop center-crops.",
           choices=tuple(settings.VERTICAL_SHORT_MODES),
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "vertical_short_overlay", "Vertical short overlay", "toggle",
           "Burn the print title, printer, filament and time overlay into "
           "the vertical short. On by default.",
           validator="settings timelapse check", level="advanced"),
    _field("timelapse", "wrapped_music_file", "Wrapped music file", "text",
           "An audio file you supply, used as the music bed of the Wrapped "
           "video and the pasta reel instead of the bundled track (Pole "
           "Position Nights). Empty keeps the bundled track; a file that "
           "cannot be read is named in the video result and the bundled "
           "track is used.",
           validator="settings timelapse check", level="advanced"),
    # Logging.
    _field("logging", "level", "Log level", "picker",
           "Log verbosity.",
           choices=tuple(settings.LOG_LEVELS), level="advanced"),
    _field("logging", "format", "Log format", "picker",
           "text is one readable line per event; json is one JSON object per line.",
           choices=tuple(settings.LOG_FORMATS), level="advanced"),
    _field("logging", "retention_days", "Log retention", "number",
           "Days of daily log files kept when a log file is set (the Docker image keeps "
           "them under /data/state/logs); older files are deleted.",
           validator="settings type check", minimum=1, level="advanced"),
    # The Web UI itself. access_token_env is deliberately not editable here:
    # no *_env key is in the catalog (see the module docstring).
    _field("webui", "enabled", "Web UI", "toggle",
           "Web UI switch; on by default, and nothing listens while disabled or while no port is chosen.",
           validator="settings webui check", level="basic"),
    _field("webui", "host", "Web UI host", "host",
           "Host the Web UI binds to when enabled; a plain IP address or hostname.",
           validator="settings webui check", level="basic"),
    _field("webui", "port", "Web UI port", "number",
           "Port the Web UI binds to when enabled; 0 means no port has been chosen yet.",
           validator="settings webui check", minimum=0, maximum=65535, level="basic"),
    _field("webui", "require_auth", "Web UI login", "toggle",
           "On: the Web UI access token or a saved password is required once one "
           "is set. Off: the access token is neither required nor checked, even "
           "on a LAN bind — anyone who can reach the port gets the Web UI. Only "
           "for a network you trust.",
           validator="settings webui check", level="advanced",
           danger="Turning this off lets anyone who can reach the Web UI use it without logging in."),
    _field("webui", "controls_enabled", "Web UI printer controls", "toggle",
           "On: the Web UI printer control routes (pause, resume, cancel, target "
           "temperature and the rest) send commands. Off: they answer 403 and "
           "send nothing. Off by default.",
           validator="settings webui check", level="advanced", danger="Turning this on lets the browser pause, cancel and send commands to the printer."),
    _field("webui", "cookie_secure", "Secure session cookie", "toggle",
           "On: the Web UI session cookie is marked Secure, so browsers send it "
           "only over HTTPS. Keep off for plain-HTTP LAN access; turn on when "
           "the Web UI is exposed through an HTTPS reverse proxy.",
           validator="settings webui check", level="advanced"),
    _field("webui", "chat_llm_enabled", "Web chat AI replies", "toggle",
           "Off by default. On: text in the Web UI chat page that no command or handler "
           "takes may be answered by the configured [llm] lane — the one "
           "conversational model lane; Discord, Telegram and Matrix are pure "
           "bots. Off: web chat is a pure bot — commands, design and the "
           "print flow still work, but no model call is made for web chat text "
           "and unmatched text gets the short not-understood reply. If the Web UI "
           "is left open on the LAN with no password or token, anyone who can "
           "reach it can spend the model endpoint's budget through web chat.",
           validator="settings webui check", level="advanced"),
    _field("webui", "chat_enabled", "Web chat", "toggle",
           "On by default: the Web UI chat page — the bot in the browser. "
           "Off: the chat page shows that web chat is turned off, and no web "
           "chat message or button press is processed. This is the page's "
           "own switch; Web chat AI replies above only governs the model "
           "lane.",
           validator="settings webui check", level="advanced"),
    _field("webui", "chat_retention_days", "Web chat history", "number",
           "Days a saved web chat conversation is kept after its last message. "
           "0, the default, keeps conversations until they are cleared on the "
           "chat page. Each conversation keeps its newest 200 messages either way.",
           validator="settings webui check", minimum=0, level="advanced",
           danger="Any number above 0 permanently deletes web chat conversations that "
                  "have been idle for more than that many days, in every browser."),
    # Live camera in Discord (#311): the [live_stream] section. No secret
    # is a field here — the Discord client secret and the Activity
    # session secret live only in the environment, and the tunnel token
    # belongs to the cloudflared sidecar; this group carries exactly the
    # settings the loader validates.
    _field("live_stream", "enabled", "Live camera in Discord", "toggle",
           "Live camera viewing in Discord switch; off by default, and "
           "/print-live only reports that while disabled.",
           validator="settings live_stream check", level="advanced"),
    _field("live_stream", "voice_channel_id", "Live voice channel", "text",
           "Numeric ID of the one private Discord voice channel the live "
           "Activity is launched in; the bot never names another channel.",
           validator="settings live_stream check", level="advanced"),
    _field("live_stream", "auto_start_on_print", "Auto-start on print", "toggle",
           "Start the live view automatically when a print starts and post "
           "the Activity pointer; off by default — /print-live start is the "
           "manual trigger. The session still ends itself after the empty "
           "timeout below.",
           validator="settings live_stream check", level="advanced"),
    _field("live_stream", "max_height", "Live feed height", "number",
           "Live feed height cap in pixels; width follows the camera's aspect. "
           "While all four feed values (height, frame rate, bitrate cap, "
           "encoder) hold their defaults, an RTSP or WebRTC camera is "
           "relayed as it arrives and an MJPEG or snapshot camera is "
           "transcoded to H.264, because the Activity plays only MSE. "
           "Changing any one makes the live view a transcoded feed with "
           "all four applied. Timelapse capture keeps the camera's own "
           "stream either way.",
           validator="settings live_stream check", minimum=144, maximum=2160, level="advanced"),
    _field("live_stream", "fps", "Live feed frame rate", "number",
           "Live feed frame-rate cap, in frames per second; applied by the "
           "live transcode described under Live feed height.",
           validator="settings live_stream check", minimum=1, maximum=60, level="advanced"),
    _field("live_stream", "max_bitrate_kbps", "Live feed bitrate cap", "number",
           "Live feed bitrate cap in kbit/s; applied by the live transcode "
           "described under Live feed height.",
           validator="settings live_stream check", minimum=100, maximum=20000, level="advanced"),
    _field("live_stream", "encoder", "Live feed encoder", "picker",
           "Encoder preference for the live feed's transcode: auto picks the "
           "best encoder the machine's ffmpeg reports (hardware first, CPU "
           "last); a named encoder is preferred and falls back in that order "
           "when it is unavailable.",
           choices=tuple(settings.LIVE_STREAM_ENCODERS),
           validator="settings live_stream check", level="advanced"),
    _field("live_stream", "empty_timeout_s", "Live empty timeout", "number",
           "Seconds the live view may stay empty of viewers before the "
           "session ends itself.",
           validator="settings live_stream check", minimum=1, level="advanced"),
    _field("live_stream", "activity_origin", "Live Activity origin", "url",
           "Public https origin the Discord Activity page is served from: "
           "the named Cloudflare Tunnel hostname mapped in the Developer "
           "Portal (see docs/DISCORD-BOT-SETUP.md).",
           validator="settings live_stream check", level="advanced"),
    _field("live_stream", "port", "Live Activity port", "number",
           "Loopback port the supervised Activity server binds inside the "
           "deployment; 0 means no port has been chosen yet, so the server "
           "does not start.",
           validator="settings live_stream check", minimum=0, maximum=65535, level="advanced"),
)

_FIELDS = {field.id: field for field in CATALOG}


# (label, help) of what only the printer editor shows: keys of one printer's
# own entry that are not a [section] key, so they have no Field above. They
# live here so the catalog stays the only source of printer labels and help.
PRINTER_ENTRY_TEXT = {
    "chat_id": ("Chat channel",
                "The channel or room this printer answers in, on the platform the bot runs "
                "(Discord channel ID, Telegram chat ID, or Matrix room ID). Empty means the "
                "platform's shared channel."),
    "plate_temps": ("Plate temperatures (°C)",
                    "Optional per-material bed temperatures for this printer's plate, overriding "
                    "the built-in plate table. Leave blank to keep the default."),
    "bed_mm_x": ("Bed width X (mm)", ""),
    "bed_mm_y": ("Bed depth Y (mm)", ""),
}


def field_by_id(field_id):
    """The catalog field for ``"section.key"`` (or a ``(section, key)`` pair), else None.

    A ``Field`` instance is resolved by its id through the catalog too:
    the instance itself is never trusted, so a caller-built field naming
    an uncatalogued setting resolves to None exactly like its string id.
    """
    if isinstance(field_id, Field):
        field_id = field_id.id
    if isinstance(field_id, tuple):
        field_id = f"{field_id[0]}.{field_id[1]}"
    return _FIELDS.get(str(field_id))


def choices_for(field, *, model_key=None, data=None):
    """The current choices for a picker field, resolved from its choices source.

    Vendor sources need the configured printer model: pass ``model_key``
    or a loaded settings mapping as ``data``.
    """
    field = field_by_id(field)
    if field is None:
        raise ValueError(f"unknown catalog field {field!r}")
    if field.choices_source is None:
        return tuple(field.choices)
    if field.choices_source == SOURCE_PRINTER_REGISTRY:
        return tuple(sorted(
            printers.MODELS,
            key=lambda key: (printers.MODELS[key].label.casefold(), key),
        ))
    if field.choices_source == SOURCE_BOT_PLATFORMS:
        from ..bot.platform import KNOWN_PLATFORMS
        return tuple(KNOWN_PLATFORMS)
    if field.choices_source == SOURCE_CAMERA_SOURCES:
        if data is None or any(m.vendor.key == "bambulab" for m in _roster_models(data)):
            return tuple(settings.CAMERA_SOURCES)
        return tuple(s for s in settings.CAMERA_SOURCES if s != "bambu")
    if field.choices_source == SOURCE_TIMEZONES:
        from zoneinfo import available_timezones
        return tuple(sorted(available_timezones()))
    if field.choices_source in (SOURCE_MODEL_NOZZLE_TYPES, SOURCE_MODEL_NOZZLE_SIZES):
        if model_key is None and data is not None:
            model_key = (data.get("printer") or {}).get("model")
        if not model_key:
            raise ValueError(f"{field.id}: choices need the configured printer model")
        model = printers.MODELS[settings._model_key(model_key)]
        if field.choices_source == SOURCE_MODEL_NOZZLE_TYPES:
            return ("", *model.supported_nozzle_types)
        return tuple(f"{size:g}" for size in model.supported_nozzle_sizes)
    if field.choices_source in (SOURCE_VENDOR_SLICERS, SOURCE_VENDOR_DELIVERY):
        if model_key is None and data is not None:
            model_key = (data.get("printer") or {}).get("model")
        if not model_key:
            raise ValueError(f"{field.id}: choices need the configured printer model")
        vendor = printers.MODELS[settings._model_key(model_key)].vendor
        return tuple(vendor.slicers if field.choices_source == SOURCE_VENDOR_SLICERS
                     else vendor.delivery)
    raise ValueError(f"{field.id}: unknown choices source {field.choices_source!r}")  # pragma: no cover


def choice_label(field, choice) -> str:
    """The text a picker shows for one stored choice. Model keys stay the values."""
    field = field_by_id(field)
    if field is not None and field.choices_source == SOURCE_PRINTER_REGISTRY:
        model = printers.MODELS.get(str(choice))
        if model is not None:
            return model.label
    return str(choice)


# One connection, one address field. The others stay in the form as hidden
# inputs so a save does not clear a URL that belongs to a different model.
PRINTER_URL_BY_CONNECTION = {
    "moonraker": "services.moonraker_url",
    "octoprint": "services.octoprint_url",
    "bambulab_lan": "bambu.lan_host",
    "prusalink": "prusa.link_host",
    "flashforge_stock": "flashforge_stock.host",
    "elegoo_sdcp": "elegoo_sdcp.host",
}


def _configured_model(data):
    if not isinstance(data, dict):
        return None
    raw = (data.get("printer") or {}).get("model")
    if not raw:
        return None
    try:
        return printers.MODELS[settings._model_key(raw)]
    except (KeyError, ValueError, AttributeError):
        return None


def _roster_models(data):
    """Every printer model the install runs: the [printer] model plus each
    [[printers]] entry's, skipping any that does not resolve."""
    found = []
    model = _configured_model(data)
    if model is not None:
        found.append(model)
    entries = (data or {}).get("printers") if isinstance(data, dict) else None
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict) or not entry.get("model"):
            continue
        try:
            found.append(printers.MODELS[settings._model_key(entry["model"])])
        except (KeyError, ValueError, AttributeError):
            continue
    return found


# Vendors whose sliced files call [printer] start_macro / end_macro: the
# stock Klipper adapter and the vendors built on it. Every other vendor
# writes its own start and end G-code and never reads the two macro names.
START_MACRO_VENDORS = frozenset({"klipper", "sovol"})
# Vendors whose slices can route through a user-installed Flash Studio
# (core/orca_adapter._flash_studio_command refuses every other vendor).
FLASH_STUDIO_VENDORS = frozenset({"flashforge", "flashforge_stock"})


def _setting(data, field_id):
    section, _, key = field_id.partition(".")
    return ((data or {}).get(section) or {}).get(key) if isinstance(data, dict) else None


# Chat platforms whose settings hide until the platform is configured
# (settings restructure stage 4): the field ids per platform, and the
# identity keys whose presence counts as configured even when
# bot.platform names another platform (an install mid-setup).
CONDITIONAL_CHAT_FIELDS = {
    "telegram": ("telegram.chat_id", "telegram.allowed_user_ids",
                 "telegram.approval_user_id"),
    "matrix": ("matrix.homeserver_url", "matrix.room_id",
               "matrix.allowed_user_ids", "matrix.approval_user_id"),
}
_CHAT_IDENTITY_KEYS = {
    "telegram": (("telegram", "chat_id"),),
    "matrix": (("matrix", "homeserver_url"), ("matrix", "room_id")),
}


def _value_is_set(value) -> bool:
    """Whether a stored settings value counts as set: a non-blank string,
    a non-empty list, or any other truthy value."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(_value_is_set(item) for item in value)
    return bool(value)


def chat_platform_configured(data, platform) -> bool:
    """Whether a conditional chat platform counts as configured: it is
    the selected bot platform, one of its identity keys is set, or any
    field in its group holds a value — a value stored without an
    identity key (say, only allowed_user_ids pasted in) must not be
    hidden from its owner behind the reveal row."""
    bot = (data or {}).get("bot") or {}
    if str(bot.get("platform") or "") == platform:
        return True
    data = data or {}
    keys = list(_CHAT_IDENTITY_KEYS[platform])
    for field_id in CONDITIONAL_CHAT_FIELDS[platform]:
        section, _, key = field_id.partition(".")
        keys.append((section, key))
    return any(_value_is_set((data.get(section) or {}).get(key))
               for section, key in keys)


def unconfigured_chat_platforms(data):
    """The conditional chat platforms whose fields the rule currently
    hides — the config page offers each a "Set up" reveal row."""
    return tuple(platform for platform in CONDITIONAL_CHAT_FIELDS
                 if not chat_platform_configured(data, platform))


def config_page_visible(field, data, reveal=None) -> bool:
    """Whether /config draws this field. Hidden fields are still submitted.

    ``reveal`` names a conditional chat platform whose fields draw
    anyway (the "Set up Telegram" / "Set up Matrix" reveal on /config
    and the walkthrough's chat step, which is the setup surface).
    """
    field = field_by_id(field)
    if field is None:
        return True
    for platform, field_ids in CONDITIONAL_CHAT_FIELDS.items():
        if field.id in field_ids:
            return (reveal == platform
                    or chat_platform_configured(data, platform))
    model = _configured_model(data)
    if field.id == "printer.zmod_delivery_format":
        return bool(model and model.vendor.key == "flashforge")
    if field.id == "printer.forgex_timelapse":
        return bool(model and model.vendor.key == "flashforge_forgex")
    if field.id == "printer.pause_prompt":
        return bool(model is None or model.vendor.connection == "moonraker")
    if field.id.startswith("printer.opencreator_"):
        return bool(model and model.vendor.key == "flashforge_opencreator")
    if field.id in ("printer.start_macro", "printer.end_macro"):
        return model is None or model.vendor.key in START_MACRO_VENDORS
    if field.id.startswith("prime_tower."):
        # Only a printer that prints more than one filament slices a
        # tower; a fitted accessory (an INDX toolchanger) can make a
        # single-filament model one.
        return (model is None or model.color_system != "single"
                or bool((data or {}).get("accessories")))
    if field.id.startswith("purge."):
        # ZMod's purge plan (core/purge.py) runs only on a printer with
        # the native ZMod screen; a value moved off auto stays visible so
        # it can be put back.
        return (any(getattr(m.adapter, "has_native_screen", False) for m in _roster_models(data))
                or _setting(data, field.id) not in (None, "auto"))
    if field.id == "slicer.flash_studio_path":
        return (any(m.vendor.key in FLASH_STUDIO_VENDORS for m in _roster_models(data))
                or bool(str(_setting(data, field.id) or "").strip()))
    if field.id == "bambu.lan_serial":
        # The serial belongs with the Bambu LAN address: it follows the
        # same per-model visibility as bambu.lan_host, so the pair the
        # validator requires is always shown (or hidden) together.
        return config_page_visible("bambu.lan_host", data)
    if field.id in PRINTER_URL_BY_CONNECTION.values():
        if model is None:
            return field.id == "services.moonraker_url"
        return field.id == PRINTER_URL_BY_CONNECTION.get(
            model.vendor.connection, "services.moonraker_url")
    return True
