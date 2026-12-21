# Print Handy YAML Configuration

The checked-in `config/home.yaml` is the default. Use the gitignored `config/local.yaml` for one installation, or set `PRINT_HANDY_CONFIG=/path/to/settings.yaml` to select a YAML settings file. From 2.3.7 onward, `home.toml`, `local.toml`, `docker.toml`, and any explicitly named `.toml` settings path are **refused** rather than silently ignored or migrated. If `local.toml` exists without `local.yaml`, startup refuses and names the missing YAML migration. Convert its section tables to YAML mappings before upgrading, preserve the same keys, and keep secrets out of source control. Docker uses `/app/config/docker.yaml` by default; a mounted YAML file replaces that layer, so copy `config/docker.yaml` when you want its defaults. Environment overrides can still supply individual scalars and `delivery.methods`.

The optional [Web UI](WEBUI.md) is an editor for this same selected settings file, not another configuration layer: it shows the effective value and source layer for each catalogued setting, and a confirmed save writes only that file after validation.

Settings are merged key by key in this order: vendor profile defaults, printer model defaults, home configuration, selected local configuration, your own user settings file (`PRINT_HANDY_USER_CONFIG`, default `~/.config/print-handy/settings.yaml`), then environment overrides (`PRINT_HANDY__SECTION__KEY`; the old short names are not read since 2.3.7). Environment values are scalars, except four lists that take a comma- or space-separated value and are validated exactly like the YAML list: `PRINT_HANDY__DELIVERY__METHODS` (`discord,bambu_handoff,printer`), `PRINT_HANDY__ZMOD__PLUGINS`, `PRINT_HANDY__PUBLIC_TEXT__DENYLIST` and `PRINT_HANDY__FIRMWARE__NOTICE_FIRMWARES`; an empty value keeps the file value. Every other list or table stays file-only. Existing explicit runtime arguments and persisted job state continue to take precedence at their call sites. Settings are loaded once per process, so restart the relevant process after changing configuration. YAML does not support secrets: keep credentials in existing environment or secret files. Runtime state remains in the existing state files, never YAML.

The checked-in `config/home.yaml`, the [All settings table](PROJECT-REFERENCE.md#all-settings), and the selected printer model's defaults form the supported settings inventory; [SETTINGS.md](SETTINGS.md) lists every key with its environment variable. Model IDs are `<vendor>.<printer>`: `flashforge.ad5x`, `sovol.sv06`, `klipper.generic`, `octoprint.marlin` and `bambulab.a1`, `bambulab.p1s` (slicing is offline; `services.moonraker_url` and `services.octoprint_url` must stay empty; `[bambu] lan_host`/`lan_serial` plus the access-code secret add LAN status and, with `printer` in `delivery.methods`, LAN printing; see [Bambu Lab printers](BAMBU-LAB.md)); `printer.vendor` plus the printer part (`vendor: sovol`, `model: sv06`) is also accepted. `printer.slicer` and `delivery.methods` must be options the vendor profile offers (Bambu Studio is the default for every Bambu Lab printer, OrcaSlicer for every other vendor); see [Printer profiles](PRINTER-PROFILES.md). Optional `printer.nozzle_type` values are limited to the selected model's supported set: `brass`, `hardened_steel`, `stainless_steel`, `ruby`, `tungsten_carbide` or `diamond`. `nozzle_temp_offsets` accepts those known names with values from −10 to +15 °C. `visual_watch.sensitivity` is an integer from 1 to 5; `visual_watch.enabled` is a YAML boolean and defaults to `true` in `home.yaml`, preserving the behavior of existing TOML configurations, which had no toggle and always ran camera checks.

Defaults are documented representative targets, not universal material guarantees. The selected Spoolman filament's explicit temperatures take precedence; missing targets use the matching profile below. Unknown materials fail closed. Local overrides may replace nozzle and bed values for a recognized profile.

```yaml
material_temps:
  PLA: {nozzle: 210, bed: 60}
  PETG: {nozzle: 240, bed: 85}
  ABS: {nozzle: 245, bed: 100}
  ASA: {nozzle: 260, bed: 105}
  TPU: {nozzle: 230, bed: 50}
  PA: {nozzle: 260, bed: 90}
  PC: {nozzle: 275, bed: 110}
```

The targets use representative points within the documented manufacturer/profile ranges: PLA 185–235/50–60 °C, PETG 215–270/70–90 °C, ABS 230–255/95–110 °C, ASA 220–275/90–110 °C, TPU 220–260/40–85 °C, PA 240–285/70–115 °C, and PC 270–275/100–115 °C. Brand, formulation, printer capability, and enclosure affect the correct settings. Every resolved nozzle target still passes the active nozzle type's safety limit, and the existing printer start/slice validation remains authoritative.

Named variants within a family adjust the fallback: Silk PLA resolves +10 °C over the PLA nozzle target (220 °C against the default above, inside Silk PLA's usual 215–230 °C range) and slices with its outer-wall speed scaled by 0.7 and capped at 60 mm/s, with an 8 s minimum layer time, at most 12 mm³/s max volumetric speed, retraction at every layer change, a wipe after walls and a 0.2 mm travel lift (OrcaSlicer's own Silk profile asks for 40 to 60 mm/s walls and 8 s); PLA+, Matte PLA and fibre-reinforced variants (any family's *-CF / *-GF) resolve +5 °C (PA-CF +10 °C), and Matte PLA scales outer-wall speed by 0.9. Adjustments apply only when the fallback is used; a temperature recorded on the Spoolman filament is never adjusted.

```yaml
spool:
  # Ask for the brand/vendor during the conversational new-spool
  # walkthrough. Default true. Set false to skip brand; spools are then
  # created without one.
  prompt_brand: true
```

The walkthrough's photo label step has no setting of its own: it is offered when any label-reading route is available, the label's barcode/QR code (zxing-cpp), the AI endpoint (the one `[llm]` endpoint with `vision.ai_enabled` on, the camera watchdog's rule), or local OCR (a tesseract binary; installed in the container image), and the photo's label temperatures are recorded on the Spoolman filament, where they win over the material defaults above for every material.

`logging.level` is `DEBUG`, `INFO`, `WARNING` or `ERROR` (case does not matter) and `logging.format` is `text` or `json`; anything else stops startup with a message naming the key. `logging.file` is empty by default; a path adds daily log files beside it (`print-handy.log` becomes `print-handy-YYYY-MM-DD.log`), kept for `logging.retention_days` days (default 14), next to the standard error output that systemd and Docker already capture. Logs name the component, the intake id while an intake runs, and how long each slicer run took. Discord and bearer tokens, `token=`/`password=` style values, URL credentials and the values of `*_TOKEN`, `*_KEY`, `*_SECRET` and `*_PASSWORD` environment variables are replaced with `***` in the message and the traceback. The bot and the printer listener configure logging.

Example:

```yaml
printer:
  model: klipper.generic
visual_watch:
  enabled: true
  sensitivity: 3
logging:
  level: DEBUG
  format: json
  file: /var/log/print-handy/print-handy.log
```

During migration, convert a TOML document by preserving its section names and keys as YAML mappings, then set `PRINT_HANDY_CONFIG` to that YAML file or use `config/local.yaml`. Compare the effective values before removing the old TOML file. Do not copy secrets into either file.
