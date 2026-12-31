# Printer profiles and post-slice delivery

## Find your printer

What each backend is shown to do is in the [capability matrix](CAPABILITY-MATRIX.md).

Every printer Print Handy knows has a **profile**: its bed size, its
nozzles, how it takes filament, and how a finished slice gets to it.
You pick yours with one setting; the **model key**, written
`vendor.printer`, and Print Handy handles the rest. Find your brand,
then your model, then the firmware it runs; the connection comes
last, as a detail. Follow the guide for your route, and you are done
here; everything below the picker is reference for people who want
the details.

| Brand | Models, then firmware and connection |
| --- | --- |
| FlashForge | AD5X<br>**Stock factory firmware** over Factory LAN HTTP API: [Stock FlashForge](./FLASHFORGE-STOCK.md) |
| FlashForge | AD5X, AD5M, AD5M Pro, Creator 5, Creator 5 Pro<br>**ZMod** over Moonraker: [ZMod](./ZMOD.md) · [AD5X best practices](./DEVICE-AD5X.md) |
| FlashForge | AD5M, AD5M Pro<br>**Forge-X (stable 1.4.2)** over Moonraker: [Forge-X](./FORGEX.md) |
| FlashForge | Creator 5, Creator 5 Pro<br>**OpenCreator** over Kalico / Moonraker: [OpenCreator](./OPENCREATOR.md) |
| FlashForge | Creator 5, Creator 5 Pro<br>**Reforge** over Klipper / Moonraker: [Reforge](./REFORGE.md) |
| Creality | Ender-3 V3, Ender-3 V3 KE, Ender-3 V3 Plus, K1, K1C, K1 Max<br>**Model-specific Klipper firmware** over Moonraker: [Creality](./CREALITY.md) |
| Creality | Ender-3, Ender-3 Pro, Ender-3 V2, Ender-3 V3 SE<br>**Stock Marlin** over OctoPrint: [OctoPrint / Marlin](./OCTOPRINT-MARLIN.md) |
| Qidi | Q1 Pro, X-Plus 3, X-Plus 4, X-Max 3, X-Smart 3<br>**Model-specific Klipper firmware** over Moonraker: [Qidi](./QIDI.md) |
| Snapmaker | U1<br>**Klipper-based firmware** over Moonraker: [Snapmaker](./SNAPMAKER.md) |
| Bambu Lab | A1, A1 mini, A2L, P1P, P1S, P2S, X1, X1C, X1E, H2S, H2D, H2D Pro, H2C, X2D<br>**Bambu Lab firmware** over Bambu Lab LAN (slices locally; print starts are opt-in): [Bambu Lab](./BAMBU-LAB.md) |
| Prusa | MK4S, CORE One, XL, MINI+<br>**Prusa firmware** over PrusaLink: [Prusa](./PRUSA.md) |
| Elegoo | Neptune 4, Neptune 4 Pro, Neptune 4 Plus, Neptune 4 Max<br>**Klipper-based firmware** over Moonraker: [Elegoo](./ELEGOO.md) |
| Elegoo | Centauri Carbon<br>**Elegoo SDCP firmware** over SDCP: [Elegoo](./ELEGOO.md) |
| Anycubic | Kobra 2, Kobra 2 Neo, Kobra 2 Pro, Kobra 2 Plus, Kobra 2 Max<br>**Community Klipper firmware** over Moonraker: [Anycubic](./ANYCUBIC.md) |
| Anycubic | Chiron, i3 Mega S, Kobra, Kobra Max, Kobra Neo, Kobra Plus, 4Max Pro 2, Vyper<br>**Stock Marlin** over OctoPrint: [OctoPrint / Marlin](./OCTOPRINT-MARLIN.md) |
| Sovol | SV01, SV01 Pro, SV02, SV03, SV04, SV05, SV06, SV06 Plus<br>**Sovol Klipper firmware** over Moonraker: [Sovol](./SOVOL.md) |
| Sovol | SV01, SV01 Pro, SV02, SV03, SV04, SV05, SV06, SV06 Plus<br>**Stock Marlin** over OctoPrint: [Sovol](./SOVOL.md) · [OctoPrint / Marlin](./OCTOPRINT-MARLIN.md) |
| Sovol | SV06 ACE, SV06 Plus ACE, SV07, SV07 Plus, SV08, SV08 Max, Zero, M1D<br>**Sovol Klipper firmware** over Moonraker: [Sovol](./SOVOL.md) |
| Any other Klipper printer | Yours not listed? `klipper.generic` is the catch-all<br>**Your Klipper install** over Moonraker: [Printer support](./PRINTER-SUPPORT.md) |
| Any other Marlin printer | Yours not listed? `octoprint.marlin` is the catch-all<br>**Stock Marlin** over OctoPrint: [OctoPrint / Marlin](./OCTOPRINT-MARLIN.md) |

FlashForge is one brand with five profiled firmware routes: stock,
ZMod, Forge-X, OpenCreator and Reforge. The three Creator 5 firmwares
(ZMod, OpenCreator, Reforge) have separate, non-interchangeable
profiles. Reforge's are built from its published config and are not
hardware verified; see [Reforge](./REFORGE.md).

One honest note: a profile existing means Print Handy knows the
printer's shape and has tested the slicing path; it does not promise
someone has run that exact printer on real hardware. Each brand guide
says what has actually been verified. The Bambu Lab H3C is the one
known gap: it is recorded but not yet selectable, because the pinned
OrcaSlicer carries no profiles for it.

### Every model key

Every registered model, with the firmware route and connection its
profile uses. The same physical printer can hold several keys, one
per firmware it can run; pick the key for the firmware installed on
yours.

- `anycubic.kobra2`: Anycubic Kobra 2, community Klipper firmware over Moonraker
- `anycubic.kobra2max`: Anycubic Kobra 2 Max, community Klipper firmware over Moonraker
- `anycubic.kobra2neo`: Anycubic Kobra 2 Neo, community Klipper firmware over Moonraker
- `anycubic.kobra2plus`: Anycubic Kobra 2 Plus, community Klipper firmware over Moonraker
- `anycubic.kobra2pro`: Anycubic Kobra 2 Pro, community Klipper firmware over Moonraker
- `bambulab.a1`: Bambu Lab A1, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.a1mini`: Bambu Lab A1 mini, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.a2l`: Bambu Lab A2L, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.h2c`: Bambu Lab H2C, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.h2d`: Bambu Lab H2D, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.h2dpro`: Bambu Lab H2D Pro, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.h2s`: Bambu Lab H2S, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.p1p`: Bambu Lab P1P, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.p1s`: Bambu Lab P1S, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.p2s`: Bambu Lab P2S, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.x1`: Bambu Lab X1, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.x1c`: Bambu Lab X1 Carbon, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.x1e`: Bambu Lab X1E, Bambu Lab firmware over Bambu Lab LAN
- `bambulab.x2d`: Bambu Lab X2D, Bambu Lab firmware over Bambu Lab LAN
- `creality.ender3v3`: Creality Ender-3 V3, model-specific Klipper firmware over Moonraker
- `creality.ender3v3ke`: Creality Ender-3 V3 KE, model-specific Klipper firmware over Moonraker
- `creality.ender3v3plus`: Creality Ender-3 V3 Plus, model-specific Klipper firmware over Moonraker
- `creality.k1`: Creality K1, model-specific Klipper firmware over Moonraker
- `creality.k1c`: Creality K1C, model-specific Klipper firmware over Moonraker
- `creality.k1max`: Creality K1 Max, model-specific Klipper firmware over Moonraker
- `elegoo.neptune4`: Elegoo Neptune 4, klipper-based firmware over Moonraker
- `elegoo.neptune4max`: Elegoo Neptune 4 Max, klipper-based firmware over Moonraker
- `elegoo.neptune4plus`: Elegoo Neptune 4 Plus, klipper-based firmware over Moonraker
- `elegoo.neptune4pro`: Elegoo Neptune 4 Pro, klipper-based firmware over Moonraker
- `elegoo_sdcp.centauricarbon`: Elegoo Centauri Carbon, Elegoo SDCP firmware over SDCP
- `flashforge.ad5m`: Flashforge AD5M, ZMod over Moonraker
- `flashforge.ad5m_pro`: Flashforge AD5M Pro, ZMod over Moonraker
- `flashforge.ad5x`: Flashforge AD5X, ZMod over Moonraker
- `flashforge.creator5`: Flashforge Creator 5, ZMod over Moonraker
- `flashforge.creator5_pro`: Flashforge Creator 5 Pro, ZMod over Moonraker
- `flashforge_forgex.ad5m`: Flashforge AD5M, Forge-X stable 1.4.2 over Moonraker
- `flashforge_forgex.ad5m_pro`: Flashforge AD5M Pro, Forge-X stable 1.4.2 over Moonraker
- `flashforge_opencreator.creator5`: Flashforge Creator 5, OpenCreator over Moonraker
- `flashforge_opencreator.creator5_pro`: Flashforge Creator 5 Pro, OpenCreator over Moonraker
- `flashforge_reforge.creator5`: Flashforge Creator 5, Reforge over Moonraker
- `flashforge_reforge.creator5_pro`: Flashforge Creator 5 Pro, Reforge over Moonraker
- `flashforge_stock.ad5x`: Flashforge Adventurer 5X, stock factory firmware over Factory LAN HTTP API
- `klipper.generic`: Generic Klipper, your Klipper install over Moonraker
- `octoprint.chiron`: Anycubic Chiron, stock Marlin over OctoPrint
- `octoprint.ender3`: Creality Ender-3, stock Marlin over OctoPrint
- `octoprint.ender3pro`: Creality Ender-3 Pro, stock Marlin over OctoPrint
- `octoprint.ender3v2`: Creality Ender-3 V2, stock Marlin over OctoPrint
- `octoprint.ender3v3se`: Creality Ender-3 V3 SE, stock Marlin over OctoPrint
- `octoprint.i3megas`: Anycubic i3 Mega S, stock Marlin over OctoPrint
- `octoprint.kobra`: Anycubic Kobra, stock Marlin over OctoPrint
- `octoprint.kobramax`: Anycubic Kobra Max, stock Marlin over OctoPrint
- `octoprint.kobraneo`: Anycubic Kobra Neo, stock Marlin over OctoPrint
- `octoprint.kobraplus`: Anycubic Kobra Plus, stock Marlin over OctoPrint
- `octoprint.marlin`: Marlin via OctoPrint, stock Marlin over OctoPrint
- `octoprint.maxpro2`: Anycubic 4Max Pro 2, stock Marlin over OctoPrint
- `octoprint.vyper`: Anycubic Vyper, stock Marlin over OctoPrint
- `prusa.coreone`: Prusa CORE One, Prusa firmware over PrusaLink
- `prusa.miniplus`: Prusa MINI+, Prusa firmware over PrusaLink
- `prusa.mk4s`: Prusa MK4S, Prusa firmware over PrusaLink
- `prusa.xl`: Prusa XL (5-tool), Prusa firmware over PrusaLink
- `qidi.q1pro`: Qidi Q1 Pro, model-specific Klipper firmware over Moonraker
- `qidi.xmax3`: Qidi X-Max 3, model-specific Klipper firmware over Moonraker
- `qidi.xplus3`: Qidi X-Plus 3, model-specific Klipper firmware over Moonraker
- `qidi.xplus4`: Qidi X-Plus 4, model-specific Klipper firmware over Moonraker
- `qidi.xsmart3`: Qidi X-Smart 3, model-specific Klipper firmware over Moonraker
- `snapmaker.u1`: Snapmaker U1, klipper-based firmware over Moonraker
- `sovol.m1d`: Sovol M1D, Sovol Klipper firmware over Moonraker
- `sovol.sv01`: Sovol SV01, Sovol Klipper firmware over Moonraker
- `sovol.sv01_pro`: Sovol SV01 Pro, Sovol Klipper firmware over Moonraker
- `sovol.sv02`: Sovol SV02, Sovol Klipper firmware over Moonraker
- `sovol.sv03`: Sovol SV03, Sovol Klipper firmware over Moonraker
- `sovol.sv04`: Sovol SV04, Sovol Klipper firmware over Moonraker
- `sovol.sv05`: Sovol SV05, Sovol Klipper firmware over Moonraker
- `sovol.sv06`: Sovol SV06, Sovol Klipper firmware over Moonraker
- `sovol.sv06_ace`: Sovol SV06 ACE, Sovol Klipper firmware over Moonraker
- `sovol.sv06_plus`: Sovol SV06 Plus, Sovol Klipper firmware over Moonraker
- `sovol.sv06_plus_ace`: Sovol SV06 Plus ACE, Sovol Klipper firmware over Moonraker
- `sovol.sv07`: Sovol SV07, Sovol Klipper firmware over Moonraker
- `sovol.sv07_plus`: Sovol SV07 Plus, Sovol Klipper firmware over Moonraker
- `sovol.sv08`: Sovol SV08, Sovol Klipper firmware over Moonraker
- `sovol.sv08_max`: Sovol SV08 Max, Sovol Klipper firmware over Moonraker
- `sovol.zero`: Sovol Zero, Sovol Klipper firmware over Moonraker
- `sovol_marlin.sv01`: Sovol SV01, stock Marlin over OctoPrint
- `sovol_marlin.sv01_pro`: Sovol SV01 Pro, stock Marlin over OctoPrint
- `sovol_marlin.sv02`: Sovol SV02, stock Marlin over OctoPrint
- `sovol_marlin.sv03`: Sovol SV03, stock Marlin over OctoPrint
- `sovol_marlin.sv04`: Sovol SV04, stock Marlin over OctoPrint
- `sovol_marlin.sv05`: Sovol SV05, stock Marlin over OctoPrint
- `sovol_marlin.sv06`: Sovol SV06, stock Marlin over OctoPrint
- `sovol_marlin.sv06_plus`: Sovol SV06 Plus, stock Marlin over OctoPrint

### In plain words

- **Colors.** A printer is one of three shapes: *single* (one
  filament), *multi-slot* (one extruder fed by several slots; the
  AD5X's IFS, a Bambu AMS), or *multi-tool* (several independent
  toolheads, like the Creator 5 or Prusa XL). The shape decides how
  Print Handy asks about colors and matches spools.
- **Warmth.** Enclosures, chamber heaters and fans are recorded per
  printer, but only when a real source (firmware, vendor docs, a
  checked profile) proves them. "Unknown" stays unknown rather than
  guessed.
- **After a slice.** Your printer's profile decides what you are
  offered: start the print, have the files sent to the chat, or, for
  Bambu; a packaged file to hand off. The full menu and its safety
  rules are under [After a slice](#after-a-slice) below.

## How profiles are put together (the technical version)

Printer support is organised **vendor first, then printer**. A vendor profile holds what all of a vendor's printers share. Each printer profile holds only what is different about that printer, and inherits everything else from its vendor. The options offered after a slice (print, send the files to Discord, package for Bambu) come from these profiles. A Bambu printer offers the Bambu handoff; a Klipper printer never does.

## Layout

```
print_handy/printers/
  base.py                VendorProfile, PrinterModel, PrinterAdapter, start_code_problems
  flashforge/
    __init__.py          VENDOR  Flashforge: Moonraker, ZMod START_PRINT start code, OrcaSlicer, .gcode
    ad5x.py              MODEL   flashforge.ad5x: 220 mm bed, 4-slot IFS, 0.25 to 0.8 mm nozzles
    ad5m.py              MODEL   flashforge.ad5m: 220 mm bed, single extruder (no IFS), 0.25 to 0.8 mm nozzles
    ad5m_pro.py          MODEL   flashforge.ad5m_pro: the AD5M geometry; enclosure, camera and filtration
    creator5.py          MODEL   flashforge.creator5: 256 mm bed, 4 independent toolheads (tools, not IFS slots)
    creator5_pro.py      MODEL   flashforge.creator5_pro: the Creator 5 toolheads; enclosure, chamber heat and filtration
  flashforge_stock/
    __init__.py          VENDOR  Flashforge stock: LAN HTTP on port 8898, slicer-owned start code, OrcaSlicer, .gcode
    ad5x.py              MODEL   flashforge_stock.ad5x: the AD5X bed, one tool, four IFS bays, no Moonraker.
                                 IFS occupancy is read from /detail and is not verified on a live printer.
                                 (adapter.py, client.py, guard.py)
  klipper/
    __init__.py          VENDOR  Klipper: Moonraker, PRINT_START/PRINT_END macros, OrcaSlicer, .gcode
    generic.py           MODEL   klipper.generic
  sovol/
    __init__.py          VENDOR  Sovol: the Klipper profile under the Sovol name
    sv06.py              MODEL   sovol.sv06
    sv01.py, sv08.py, …  MODEL   the rest of the Klipper line; see SOVOL.md
  sovol_marlin/
    __init__.py          VENDOR  Sovol on stock Marlin, through OctoPrint
    sv06.py              MODEL   sovol_marlin.sv06
  octoprint/
    __init__.py          VENDOR  OctoPrint: REST to Marlin, slicer-owned start code, OrcaSlicer, .gcode
    marlin.py            MODEL   octoprint.marlin
    ender3.py            MODEL   octoprint.ender3: the Ender-3 preset (220 mm bed, 250 mm height)
    ender3pro.py         MODEL   octoprint.ender3pro: the Ender-3 Pro preset
    ender3v2.py          MODEL   octoprint.ender3v2: the Ender-3 V2 preset (0.4 mm nozzle only)
    ender3v3se.py        MODEL   octoprint.ender3v3se: the Ender-3 V3 SE preset (Marlin firmware)
  bambulab/
    __init__.py          VENDOR  Bambu Lab: opt-in LAN MQTT status, upload and print start, Bambu start code, Orca or Bambu Studio,
                                 .gcode.3mf handoff
    a1.py                MODEL   bambulab.a1: 256 mm bed, 0.4 mm nozzle, 4-slot AMS Lite (multi_slot), slicing offline
                                 (adapter.py, guard.py, facts.py, profiles.py; see BAMBU-LAB.md)
    p1s.py               MODEL   bambulab.p1s: 256 mm bed, 250 mm Orca height, 0.4 mm nozzle, 4-slot AMS (multi_slot), slicing offline
    a1mini.py, p1p.py, x1.py, x1c.py, x1e.py, p2s.py, h2s.py, a2l.py
                         MODEL   #127 Stage 1: the remaining single-nozzle models, same shape as the P1S
                                 (a2l.py joined with the move to OrcaSlicer's 2.5 profiles)
    h2d.py, h2dpro.py, x2d.py, h2c.py
                         MODEL   The dual-nozzle models
  prusa/
    __init__.py          VENDOR  Prusa: PrusaLink LAN, slicer-owned start code, OrcaSlicer, .gcode/.bgcode
    mk4s.py              MODEL   prusa.mk4s: 250 x 210 mm bed, 220 mm height, single tool
    coreone.py           MODEL   prusa.coreone: 250 x 220 mm bed, 270 mm height, enclosed
    xl.py                MODEL   prusa.xl: 360 mm cube, 5 toolheads (multi-tool model)
    miniplus.py          MODEL   prusa.miniplus: 180 mm cube, Orca MINI profiles
                                 (adapter.py, client.py, guard.py, facts.py, profiles.py; see PRUSA.md)
  elegoo/
    __init__.py          VENDOR  Elegoo: Moonraker, template-inline start code, OrcaSlicer, .gcode
    neptune4.py          MODEL   elegoo.neptune4: 230 x 230 mm bed, 265 mm height
    neptune4pro.py       MODEL   elegoo.neptune4pro: 230 x 230 mm bed, 265 mm height
    neptune4plus.py      MODEL   elegoo.neptune4plus: 325 x 325 mm bed, 385 mm height
    neptune4max.py       MODEL   elegoo.neptune4max: 426 x 426 mm bed, 480 mm height
                                 (adapter.py, guard.py, facts.py, profiles.py; see ELEGOO.md)
  elegoo_sdcp/
    __init__.py          VENDOR  Elegoo (SDCP): SDCP LAN, slicer-owned start code, OrcaSlicer, .gcode/.bgcode
    centauricarbon.py    MODEL   elegoo_sdcp.centauricarbon: 256 mm cube, enclosed CoreXY
                                 (adapter.py, client.py, guard.py, facts.py, profiles.py; see ELEGOO.md)
  qidi/
    __init__.py          VENDOR  Qidi: Moonraker, template start code (PRINT_START-led), OrcaSlicer, .gcode
    q1pro.py             MODEL   qidi.q1pro: 245 x 245 mm bed, 240 mm height, enclosed CoreXY
    xplus3.py            MODEL   qidi.xplus3: 280 x 280 mm bed, 270 mm height, enclosed CoreXY
    xplus4.py            MODEL   qidi.xplus4: 305 x 305 mm bed, 280 mm height, enclosed CoreXY
    xmax3.py             MODEL   qidi.xmax3: 325 x 325 mm bed, 315 mm height, enclosed CoreXY
    xsmart3.py           MODEL   qidi.xsmart3: 175 x 180 mm bed, 170 mm height, enclosed CoreXY
                                 (adapter.py, guard.py, facts.py, profiles.py; see QIDI.md)
  creality/
    __init__.py          VENDOR  Creality: Moonraker, template start code (START_PRINT-led or inline), OrcaSlicer, .gcode
    ender3v3.py          MODEL   creality.ender3v3: 220 x 220 mm bed, 250 mm height
    ender3v3ke.py        MODEL   creality.ender3v3ke: 220 x 220 mm bed, 245 mm height
    ender3v3plus.py      MODEL   creality.ender3v3plus: 300 x 300 mm bed, 330 mm height
    k1.py                MODEL   creality.k1: 220 x 220 mm bed, 250 mm height, enclosed CoreXY
    k1c.py               MODEL   creality.k1c: 220 x 220 mm bed, 250 mm height, enclosed CoreXY
    k1max.py             MODEL   creality.k1max: 300 x 300 mm bed, 300 mm height, enclosed CoreXY
                                 (adapter.py, guard.py, facts.py, profiles.py; see CREALITY.md)
  anycubic/
    __init__.py          VENDOR  Anycubic: Moonraker (community-firmware installs), template start code (fully inline), OrcaSlicer, .gcode
    kobra2.py            MODEL   anycubic.kobra2: 220 x 220 mm bed, 250 mm height
    kobra2neo.py         MODEL   anycubic.kobra2neo: 220 x 220 mm bed, 250 mm height
    kobra2pro.py         MODEL   anycubic.kobra2pro: 220 x 220 mm bed, 250 mm height
    kobra2plus.py        MODEL   anycubic.kobra2plus: 320 x 320 mm bed, 400 mm height
    kobra2max.py         MODEL   anycubic.kobra2max: 420 x 420 mm bed, 500 mm height
                                 (adapter.py, guard.py, facts.py, profiles.py; see ANYCUBIC.md)
  snapmaker/
    __init__.py          VENDOR  Snapmaker: Moonraker, Klipper-macro start, OrcaSlicer, .gcode
    u1.py                MODEL   snapmaker.u1: 270 mm cube, 4 toolheads (tool changer, not IFS)
                                 (adapter.py, guard.py, facts.py; generic templates; see SNAPMAKER.md)
templates/orca/<folder>/ machine.json, process.json, filament.json per printer; a model with
                         generated_templates (every Bambu Lab, Prusa, Creality, Qidi, Elegoo and Anycubic model) ships none: <state>/orca-profiles/<folder>
```

The `[printer] model` key is `<vendor>.<printer>`, which is the package name and the module name. Existing keys did not change.

### What lives where

| Vendor profile (`VENDOR = VendorProfile(...)`) | Printer profile (`MODEL = PrinterModel(...)`) |
|---|---|
| `connection`: `moonraker`, `octoprint`, `offline`, `bambulab_lan`, `flashforge_stock`, `prusalink` or `elegoo_sdcp` | `bed_mm`, `max_print_height_mm` (printable area) |
| `start_code`: `zmod`, `klipper_macro`, `marlin`, `bambu`, `flashforge_stock`, `prusa`, `elegoo_sdcp`, `elegoo_inline`, `qidi`, `creality` or `anycubic` | printable-area exclusions and motion envelope (in its Orca `machine.json` and adapter) |
| `slicers`: allowed `[printer] slicer` values, first is default | `supported_nozzle_sizes`, `supported_nozzle_types`, `nozzle_diameter_mm` |
| `fallback_slicer`: one isolated attempt after an Orca failure | `color_system` (see Color architectures), `filament_slots` / AMS / AMS Lite, multi-color support |
| `file_formats`: what the printer takes, primary first | `adapter` class, Orca `templates` folder, protected-settings `baseline` |
| `delivery` and `default_delivery`: post-slice options | `label`, `printer.name` |
| `settings`: shared `firmware`, macro names, layout margins, prime tower, cold pull | any vendor setting it needs to override |

Settings merge in this order, later wins key by key:

1. vendor `settings`
2. printer `settings`
3. `config/home.yaml`
4. `config/local.yaml` (or `PRINT_HANDY_CONFIG`)
5. environment variables

The loaded settings also carry `printer.vendor`, `printer.slicer` and `delivery.methods`.

`tests/printers/golden/model_defaults.json` and `model_settings.json` were captured before the vendor layer existed. `tests/printers/test_vendor_profiles.py` checks that every existing printer still produces exactly those settings. The only differences are the three keys above.

## Color architectures

Every model names its color architecture in `MODEL.color_system` (and in the printer
registry), one of three classes:

| Class | Meaning | Models |
|---|---|---|
| `single` | One extruder, one filament position. | Every model not listed below. |
| `multi_slot` | One extruder fed by several filament slots: `[printer] filament_slots` is greater than 1. For the AD5X pair the feeder is an IFS whose slots are bound to spools in the hardware record, and slot mapping, spool-slot validation and native slot sync hang off this class. For the Bambu AMS models the feeder is the AMS: the class and the slot count are the same vocabulary, but the binding is the printer's own tray report (matched to a job's filament slots at print start), so the record-bound IFS slicing machinery does not engage for them. | `flashforge.ad5x` (ZMod), `flashforge_stock.ad5x`; the single-nozzle Bambu AMS models (`bambulab.a1`, `a1mini`, `a2l`, `p1p`, `p1s`, `p2s`, `x1`, `x1c`, `x1e`, `h2s`) |
| `multi_tool` | Several independent toolheads, each with its own extruder and filament: `[printer] tool_count` is greater than 1 and `filament_slots` stays 1, so no IFS behavior switches on; slicer tool *i* always prints with toolhead *i*. | `flashforge.creator5`, `flashforge.creator5_pro`, `flashforge_opencreator.creator5`, `flashforge_opencreator.creator5_pro`, `flashforge_reforge.creator5`, `flashforge_reforge.creator5_pro`, `prusa.xl`, `snapmaker.u1` |

The class is the authority: the adapter properties `multi_slot` / `multi_tool` and the
settings validation for `filament_slots` / `tool_count` read it, instead of re-inferring the
architecture from counts or adapter flags. The classes are mutually exclusive by
construction, and a model whose settings contradict its class (`filament_slots` above 1
outside `multi_slot`, `tool_count` above 1 outside `multi_tool`) is refused when the
profile loads. One recorded posture: the dual-nozzle Bambu models (H2D, H2D Pro,
X2D, H2C) are `single` deliberately: two independent extruders, each fed by
its own AMS, are neither the one-extruder `multi_slot` shape nor the `multi_tool`
tool-changer contract, so neither class is claimed for them; the slicer assigns
their filaments to extruders in the file itself, and print starts resolve AMS trays
per filament slot. The Prusa XL's Stage 1 posture ended with #670: it is
`multi_tool`, driven through the same adapter contract as the Creator pair.

## Thermal capabilities

Every registered model carries a structured thermal record in its
`[printer.thermal]` table in `print_handy/data/printers-registry/<vendor>.toml`,
loaded as `PrinterEntry.thermal` by `print_handy/knowledge/registry.py` and
surfaced by `print_handy/knowledge/thermal.py`:

- **Enclosure:** `enclosed`, `open`, or `unknown`, plus whether door or lid
  state is knowable at all (`yes` / `no` / `unknown`).
- **Chamber heater:** whether one is present (`present` / `absent` /
  `unknown`) and whether active control is `supported`, `not_supported`, or
  `unknown`. Control is recorded as `supported` only when
  `chamber_heater_evidence` names a verified firmware command or macro.
  For example, the Creator 5 Pro's control was recorded `unknown` in #720
  because the Creator models' stock firmware support is undocumented; the
  #740 evidence pass found the ZMod config for this record carries a
  `[heater_generic chamber_heater]` with PID control, so control is now
  `supported` for the ZMod record, still on named evidence, never
  inferred from "enclosed". The AD5M Pro is enclosed and passive (no chamber heater).
  The AD5X has no chamber heater, but its enclosure is a separate kit, so
  its enclosure is recorded `unknown` and guided setup asks about it. An open-frame model such as the AD5M or the Ender-3
  presets has no chamber heater.
- **Chamber sensor:** whether one is present, and whether a connected
  printer can report a fresh reading at slice time. The #740 evidence
  pass filled these from named sources (firmware configs, vendor API
  surfaces, upstream OrcaSlicer system profiles, vendor documentation);
  both stay `unknown` for any model no source settles.
- **Fan mapping:** part-cooling, auxiliary, exhaust, and filtration fans,
  each `present` / `absent` / `unknown` with a mapping that is either a
  verified index or macro name or `unknown`. Orca's documented convention
  (M106 P0 part, P2 auxiliary, P3 exhaust) is not assumed to be a model's
  actual wiring; a mapping is recorded only when a source names the
  index, macro, or fan object for that model. Print Handy's
  own Orca templates are never evidence: they carry boilerplate accessory
  values even on open-frame models.
- **Provenance:** each fact group (enclosure, chamber, fans) names its
  provenance: `vendor documentation`, `verified profile`,
  `operator-confirmed`, or `unknown`. A fact is only recorded as known
  when a named source supports it; since #740 those sources are the
  per-family evidence tables on that issue (firmware/vendor configs and
  API surfaces first, upstream OrcaSlicer system profiles second, vendor
  manuals and specs for presence claims only). When in doubt, the value
  is `unknown`, and a test pins that any known fan, sensor, or door fact
  carries a non-`unknown` provenance.

Two surfaces use the record, and neither changes any behavior:

- **Guided setup** (`print_handy/setup_wizard.py`) lists, for the chosen
  model, questions for only the thermal facts that are unknown for that
  model; the questions come from `thermal_setup_questions`. Known facts
  are not asked about again.
- **Slice summary** (`format_slice_summary`) appends the thermal
  assumption lines from `thermal_assumptions_lines` when a job names a
  registered model and prints a material that needs an enclosure (ABS,
  ASA, PC, nylon and similar): enclosure, chamber capability, and fan
  facts, with unknown shown as unknown, so the operator sees what was
  assumed before confirming. Jobs in PLA, PETG, TPU and other materials
  that print fine on an open frame show no thermal lines. The start
  question after slicing follows the same rule.

### Per-printer facts from the connected printer

Some facts differ per install: an optional fan kit, a chamber reading the
connected surface may or may not carry, a fan mapping the vendor never
published. `/print-handy add-printer` settles those from the printer itself.
After the live connection test passes, it runs a read-only thermal probe
(`print_handy/core/thermal_probe.py`):

- **Moonraker / Klipper:** lists the printer's objects and queries the
  temperature, fan, heater and button objects. A chamber-named
  `temperature_sensor`, `temperature_fan` or `heater_generic` (or an
  exhaust-named `temperature_fan`, the Sovol Zero shape) proposes a chamber
  sensor with a fresh reading. `fan_generic` / `temperature_fan` objects
  named for a role (exhaust, filter, auxiliary, part) propose that fan as
  present, mapped to the object name. A door- or lid-named `gcode_button`
  or `filament_switch_sensor` proposes door state knowable. The object list
  is complete, so a role with no object is proposed `absent` / `no`, except
  that no fan role is proposed absent while a fan object with an unclear
  name exists (the review lists those).
- **Bambu Lab LAN:** one full status report. `print.chamber_temper` or
  `device.ctc.info.temp` settles the chamber reading; `cooling_fan_speed`,
  `big_fan1_speed` and `big_fan2_speed` settle part, auxiliary and exhaust
  fans (`M106 P1` / `P2` / `P3`). Door state is not probed.
- **Elegoo SDCP:** one status frame. `TempOfBox` and the `ModelFan`,
  `AuxiliaryFan` and `BoxFan` channels propose sensor and fan presence.
- **PrusaLink:** a schema check of `/api/v1/status` on the printer's
  firmware. Today it has no chamber or door field, which confirms `no`; a
  firmware that adds one is picked up by name.
- **OctoPrint and other connections:** cannot be probed; the thermal
  questions stay the route.

The probe sends no fan, heater or G-code command and skips a printer that is
printing. A failed probe proposes nothing. Only findings that differ from the
model record are shown, each with its evidence and, where the model record
already has a value, that value too. The operator replies `all`, `none`, or
the numbers to keep. Confirmed facts are stored in that printer's hardware
record (`thermal_install`, provenance `operator-confirmed`, source "probed
from the connected printer on <date>"), only at `apply`. They replace the
model value for that printer in the remaining thermal questions and in its
slice summary, where the line names them. The registry is never written,
and a declined or failed probe leaves the hardware record unchanged.

No setting is added and no default changes: no fan, temperature, or
chamber command is sent or enabled by recording or showing these facts.
A note that says a model's geometry is the same as another model's means
geometry only; the thermal facts are recorded separately, as above.
Surface verdict: no new variable, Defaults tree, environment loader,
Web UI catalog, and Unraid templates are unchanged, and `docs/SETTINGS.md`
needs no row because there is no new setting.

## Config

Existing configs keep working unchanged:

```yaml
printer:
  model: flashforge.ad5x       # the full vendor.printer key, as before
```

These forms are also accepted, and are stored as the full key:

```yaml
printer:
  vendor: sovol                # "bambu" is accepted for "bambulab"
  model: sv06                  # the printer part; on its own it works when only one vendor has that name
                               # (a bare sv06 still means sovol.sv06, as before sovol_marlin.sv06 existed)
  slicer: orca                 # orca everywhere; bambu_studio only where the vendor allows it (Bambu Lab)
delivery:
  methods: [printer, discord]  # a subset of the vendor's delivery options; default is the vendor default
```

Combinations the vendor does not offer stop startup and name the setting. Examples are a vendor that disagrees with a full model key, `slicer: bambu_studio` on a Klipper printer, and `bambu_handoff` on a Flashforge printer. Every vendor except Bambu Lab (`[discord, bambu_handoff]`), Prusa and Elegoo SDCP (`[discord]`) defaults to `methods: [printer]`, so its print flow is exactly what it was. Add `discord` to get a "Send the files here" button in the post-slice print menu as well. Either way, choosing **Slice and Download** always offers "Send the files here" when the vendor offers `discord` at all: Slice and Download is a request for the file, including on a default Flashforge install (#1443).

## Adding a printer

A new Sovol printer is one module plus its Orca templates. Everything not listed comes from the Sovol vendor profile:

```python
# print_handy/printers/sovol/sv08.py
"""Sovol SV08 on stock Klipper. Templates: templates/orca/sovol_sv08."""
from ..base import PrinterModel
from ..klipper.adapter import KlipperAdapter
from . import VENDOR

MODEL = PrinterModel(
    key="sovol.sv08",
    label="Sovol SV08 (Klipper)",
    adapter=KlipperAdapter,
    templates="sovol_sv08",
    vendor=VENDOR,
    supported_nozzle_sizes=(0.4,),
    settings={"printer": {"name": "Sovol SV08", "bed_mm": [350.0, 350.0], "max_print_height_mm": 345.0,
                          "nozzle_diameter_mm": 0.4, "filament_slots": 1}},
)
```

Then add `print_handy/templates/orca/sovol_sv08/{machine,process,filament}.json` and select it with `printer: {model: sovol.sv08}`. Discovery registers the new module automatically. A module that leaves out `vendor=` inherits its package's `VENDOR`. A module that names another vendor is refused.

If OrcaSlicer has a profile for the printer, add it to `PRESETS` in `scripts/build_orca_motion.py` and run that script, so the templates do not keep another printer's speeds.

### Speeds and accelerations

Every Sovol, OctoPrint and generic Klipper template moves by OrcaSlicer's own profile for that printer: speeds, accelerations, retraction, Z hop height and firmware limits. `scripts/build_orca_motion.py` writes them from the OrcaSlicer release Print Handy ships, into the folder's `machine.json` and `process.json` (0.4 mm) and `motion.json` (one entry per nozzle size OrcaSlicer has a profile for, with the profile's name). A slice with another nozzle size uses that size's entry; a size without one keeps the 0.4 mm speeds, and the filament's flow limit still slows wide lines down.

- The same file holds the flow ratio, volumetric speed and minimum layer time of OrcaSlicer's PLA profile for the printer. A PLA slice uses them; `material_tuning` in your settings wins over them. Flashforge printers and the Snapmaker U1 keep the PLA recipe tested on the AD5X instead, and a printer whose templates are generated from your OrcaSlicer (Creality K1 and Ender-3 V3, QIDI, Elegoo, Prusa, Anycubic Kobra 2) uses the PLA values in those templates.
- OrcaSlicer has no profile for the Sovol SV03, SV04 and M1D. They use its generic Marlin profile, which is slow on purpose.
- `klipper.generic` uses OrcaSlicer's generic Klipper profile: 5,000 mm/s² printing and 7,000 mm/s² travel. Klipper follows the accelerations in the file even above `max_accel` in printer.cfg, so lower them in your own `[orca] templates` folder if your printer cannot take them.
- The Z hop type is always Normal Lift, whatever OrcaSlicer's profile says. Print Handy refuses a file with any other type, because the others move sideways as they lift.
- A templates folder without `motion.json`, such as your own `[orca] templates`, is used exactly as it stands.

A new vendor is a package with an `__init__.py` defining `VENDOR = VendorProfile(key="<package name>", ...)`. `VendorProfile` checks its own consistency. An offline vendor cannot offer `printer`, and only Bambu start code can offer `bambu_handoff`.

## After a slice

The Discord flow is unchanged up to the slice: preview, colors, copies, then "Slice and print now" (its Discord and Telegram button reads "Print now"; pressing it confirms the bed is clear), "Slice and Download", "Scale the model" and "Cancel print request". The question shows the nozzle and bed temperatures the sliced file prints at. "Scale the model" asks bigger or smaller, then 1%, 5% or 10%, and repeats the confirmation at the new size; a size that does not fit the bed is refused, and the bot offers the biggest size that does fit instead. The slice summary still shows per-plate artifacts, estimates and validation. A printer whose configured `delivery.methods` omits `printer` (the default on Bambu Lab, Prusa and Elegoo SDCP) does not get the "Slice and print now" button.

After **Slice and Download**: one menu with the options the profile enables, plus the download the Slice and Download choice itself asks for:

  - **Start next plate · bed is clear** (`printer`): the same per-job bed-clear button, and still the only way to print. It runs every existing print-now gate.
  - **Send the files here** (`discord`): attaches each plate's file to the thread. Offered whenever the vendor profile offers `discord` at all (a default `methods: [printer]` install included), because Slice and Download is a request for the file (#1443). A vendor that does not offer chat delivery gets no new option.
  - **Package for Bambu (no upload)** (`bambu_handoff`): builds a `.gcode.3mf` per plate, with the plate preview PNGs the printer and the Bambu apps show.
  - **Done, don't print**

  After a delivery the menu returns without that option ("Anything else for this slice?"). Each method runs to completion at most once per slice.

Slicer choice, file delivery, printer handoff and print authorization are separate decisions. A delivery never creates, uses up or implies a bed-clear approval.

**Binding.** When the slice returns, the receipt records each G-code's SHA256. A delivery sends only files listed in this job's `JOB.json` whose bytes still match. A changed, missing or unknown file gets "Not delivered: ..." and nothing is sent.

**Discord size limits.** `[discord] upload_max_bytes` (default 9.5 MB, under Discord's 10 MB limit for servers without boosts) is the cap per file:

- A file under the cap is attached as is.
- A larger `.gcode` is zipped (G-code usually shrinks 4 to 6 times) and the zip is sent if it fits.
- If it still does not fit, or it is already compressed (`.3mf`), it is not sent. The reply gives its size and its path on the Print Handy host.

Every file is one message with one `MEDIA:` attachment, labelled "Plate n of m". A summary line follows: "Sent n of m file(s) here. Too big for Discord: ... Failed: ...".

**Said before the button, not after.** The post-slice menu sizes each file before it offers "Send the files here". A plain `.gcode` over the cap is deflated once, in memory, to learn what its zip would weigh; a `.gcode.3mf` package counts as is. A file that cannot fit in any form is named in the same message with its size, the cap and its path on the Print Handy host (for a Bambu package, `<archive>/<job>/sliced/.../bambu/plate_1.gcode.3mf`), and when nothing fits the button is left out, so the operator never picks a download that fails. Files under the cap are attached exactly as before. The per-file check at send time stays as a safety net for a borderline file. The cap is [`discord.upload_max_bytes`](SETTINGS.md) (`PRINT_HANDY__DISCORD__UPLOAD_MAX_BYTES`); raise it only when your server's boost level allows larger uploads. Large files stay on the host: fetch them from the archive path it names, or download them from the Web UI's Sliced files page ([WEBUI.md](WEBUI.md)), which serves the same archived plate files behind the Web UI login.

**Failures and retries.** A failed upload (the adapter reports `success=False`, or the send raises) is reported with the error, and the option stays in the menu. A retry sends only the files not yet delivered. Too-big files cannot be fixed by a retry, so they count as reported and the option closes. Every attempt is recorded under `deliveries` in the intake receipt. Expiry and cancellation behave as before.

## Projects from another printer or slicer

A 3MF made for another printer (a Bambu Lab project from MakerWorld, an Orca project for a Creality, a PrusaSlicer project) carries that printer's whole profile. Print Handy never slices with it. It slices from the target printer's own Orca template and copies back only the settings that describe the model rather than the machine. The rules follow the ones [ForgeBridge](https://forgebridge.app/) publishes for converting projects to Flashforge printers; the key tables and the code are Print Handy's own.

**Kept from the project (author intent).** Wall count and wall generator, sparse infill density, pattern and angle (`infill_direction`), top and bottom shell layers and thickness, top and bottom surface patterns, seam position, wall order (`wall_sequence`), ironing (type, pattern, flow, spacing), elephant-foot compensation, gap fill, brim width and gap, and the support switch, type, style, threshold angle, placement options and object XY distance. Support top and bottom Z distances belong to the layer height they were designed for: the designer's are kept when the designer's layer height is, and otherwise follow the layer actually sliced the way OrcaSlicer's AD5X profiles pair them (0.5 x layer + 0.06 mm, capped at one layer for fine layers). Painted support enforcers and the designer's own supports survive the flex-profile retry; a chat edit of the support type keeps the designer's auto/manual placement and resets a style that belongs to the other type (#1373). Layer height and first layer height are kept when they fall inside the fitted nozzle's tuned range (0.08-0.28 mm for a 0.4 mm nozzle), clamped to that range with a note when they do not, and the nozzle's tuned default (0.24 mm for a 0.4 mm nozzle) applies only when the project sets none (#1373); the brim type is always the template's. Arachne walls are kept as the designer's wall generator: they no longer swap in the flex print-in-place profile, which stays only as the recovery when Orca rejects a slice (#1373).

**Speeds.** Speeds come from the template. An author speed is kept only when the designer set it lower than the template's own value for that key (a slow bridge, a gentle outer wall); a faster one is ignored. Percentages and 0 ("use the default") are never treated as speeds. Accelerations, jerk, temperatures and fans always come from the template, the filament family and the loaded spool.

A project is immutable input: conversion provenance is recorded in the slice job rather than written back to the source. Each slice's `conversion_provenance` (schema version 1) is written as its own authoritative job artifact, `conversion_provenance.json`, beside the slice output it describes; `JOB.json` keeps the same record embedded in its slice provenance and names the artifact in the record's `artifact` field, and a derived plate's record and artifact travel with that plate's slice exactly the same way. The record carries the source format and slicer version, project and target values, selected values, an intent origin/reason, unresolved value conflicts, and existing conversion notes. Each setting row also names who set its selected value in `selected_reason`: `designer`, `operator` (a brim width, a supports decision or a chat edit), `job` (Print Handy's own recipe, such as a fit brim, a first-layer test, the fitted nozzle's tuned profile or the prime tower), `material_profile` (a material variant's outer-wall speed), `compatibility_fallback` (a registry substitution such as an enum fallback or the flex profile), or `destination_profile` when the template's value stands. Designer intent only exists for a project from a slicer: for a plain STL or a native job the record's `intent_status` and every row's origin are `not_applicable`, never `unknown`, and the Discord summary says nothing about it. Orca/Bambu `different_settings_to_system` names deliberate project changes; an absent field is explicitly `unknown`, not inferred from a difference alone. Source preset values are compared only when an exact embedded preset setting record is available; unavailable comparisons remain unknown.

The record's version fields state only what a real source states, and each holds what its name says. `source_slicer` and `source_slicer_version` are the producing application's own name and version: the model's `Application` metadata for a Bambu Studio or OrcaSlicer project (a project's `version` setting is preset bookkeeping and is never read as the application's version), the `; generated by` line for a PrusaSlicer one. `source_slicer_version_status` is `recorded`, `not_recorded_by_source` or `not_applicable`. `source_profile_version` and `source_profile_name` come from the source 3MF's own embedded preset record when it carries them; a source that records no profile version keeps the field null, and `source_profile_version_status` says why: `recorded`, `not_recorded_by_source` (the source was inspected and carries none, a fact about the source and not an unwired field), or `not_applicable` (the source is not a slicer project at all). `destination_slicer_version` is the version in the producing slicer's own identity line in its output (the identity the slice guard itself verifies), so a fallback slice records the fallback slicer's version. `destination_profile_name` and `destination_profile_id` (the template's Orca `setting_id`, an identity rather than a version) identify the destination process template actually applied. `destination_profile_version` is a real version or null: the template's own `version` when it carries one, else the vendor version recorded in the template folder's `SOURCE.json` when the templates were generated from a vendor's profiles; `destination_profile_version_status` is `recorded` or `not_recorded_by_template`. `governing_rules` lists, in registry order, the ids of every versioned compatibility registry rule whose decision point the conversion actually reached (see [Versioned compatibility registry](#versioned-compatibility-registry)); a rule is never left out because of its declared versions. `rules_outside_declared_versions` lists, one row per side, each of those rules whose declared family or version range does not cover the recorded source or the producing slicer, an unknown version included. `registry_version` names the registry the ids belong to. The Discord slice summary stays concise over this record: it reports only consequential items (unknown designer intent, the count of resolved conflicts) plus the artifact's name as the full record, never the record itself. This provenance explains conversion, it does not establish support adequacy or override target-machine, loaded-filament, calibration, authorization, temperature, or readiness checks.

The exact source preset is not bundled or otherwise resolved for every possible project, and `different_settings_to_system` alone cannot identify every inherited versus edited value. Per-setting provenance therefore marks a key designer when the changed-settings list names it or it differs from the exact source preset, inherited when a present list does not name it or it matches the exact source preset, and unknown when neither evidence exists. The list holds one entry per preset (the print preset first, then each filament preset, then the printer preset); only the print preset's entry is read for process settings. A present list whose print entry is empty says nothing was changed, so every setting is inherited and intent is known. `intent_status` is `known` only when every recorded setting's origin is established, and `unknown` otherwise. PrusaSlicer does not write a changed-settings list and does not embed its source preset, so a PrusaSlicer project's intent is always unknown. It does not infer designer intent from a profile difference that was not verified against the source preset.

**Values OrcaSlicer cannot read.** An author value for an option list (`sparse_infill_pattern`, `support_style`, `support_type`, `seam_position`, `top_surface_pattern`, `bottom_surface_pattern`, `ironing_type`, `ironing_pattern`, `wall_sequence`, `wall_generator`, `gap_fill_target`) that OrcaSlicer does not accept, such as another slicer's spelling or a newer slicer's option, is replaced by the template's value. Organic tree supports slice as Tree Hybrid when the project uses variable layer height or the support top Z distance is 0.

**Painted supports.** A project with painted support enforcers and supports turned off slices with supports on, unless the operator decided supports for the job (a "no supports" answer wins). Painting only blockers changes nothing. When the model is sliced from rebuilt geometry rather than the project itself, the painting does not reach the slicer, so the supports are generated automatically.

**Per-object and per-part settings.** Settings the author put on one object or volume (in `model_settings.config`, or PrusaSlicer's `Slic3r_PE_model.config`) are kept on every route, under the same rule as project-level settings: only the author-intent keys above, with values Orca accepts. Object-level settings apply to every part of the object, and a part's own value wins over its object's. That includes modifier volumes: a volume that only changes settings (a denser infill zone, a different seam) keeps those settings when Print Handy rebuilds the geometry, instead of keeping only its shape. A source that carries per-part settings is rebuilt as a 3MF rather than flattened to STL, so the settings have somewhere to live. Settings outside the author-intent list (a per-part temperature, a machine value) are not carried; the job's profiles own those.

**A dedicated support filament.** When the author designated a filament for the supports (`support_filament`, and `support_interface_filament` for the interface layers; PrusaSlicer's `support_material_extruder`), Print Handy keeps it, the way ForgeBridge 1.1.4 does. The designated filament prints no part of its own, so intake asks about it like any other source color ("Choose the loaded color/material for the support filament …"), the spool picked for it is loaded as one of the job's filaments, and the slice points the support settings at it. Picking the same spool as a part's color is fine; the supports then print in that spool. What this means per printer:

- **AD5X (ZMod or stock), four IFS slots:** the support spool takes one of the four slots, alongside the part colors.
- **Creator 5 / Creator 5 Pro, four toolheads:** the support spool is one of the toolheads; a toolhead no part uses can be picked for supports alone.
- **AD5M / AD5M Pro (one extruder):** there is no second filament to load, so a multicolor project is already split or paused by the normal single-extruder flow; on a one-filament job the supports print in the job's filament.
- **A derived one-filament plate** always prints its supports in the plate's own filament, whatever the source project designated.

If the operator turns supports off for the job, no support spool is loaded. A designation of 0 (the slicer's "the object's own filament") is not a designation and changes nothing.

**Per-plate filament usage.** Intake analyzes every source plate separately and records, in the job's color manifest (`plate_usage`), which source filaments the plate uses and why, one usage class at a time, each with its evidence: object/part extruder assignments, triangle painting (paint states decoded per part; a part's unpainted and base-state triangles count its base extruder, and PrusaSlicer `mmu_segmentation` paint, which is not decoded per state, counts every palette filament, exactly as the geometry exporters treat it), per-layer tool changes for that plate, height-range extruder assignments (`layer_config_ranges.xml`), and the wall, infill, support, support-interface and prime-tower assignments. The analysis merges with the slicer-reported per-plate totals (`slice_info.config`) where a sliced source carries them: where the two name different filament sets for a plate, the plate's usage is unknown and the disagreement is recorded. Neither claim is dropped or averaged, and a damaged slicer usage record likewise makes the plate's usage unknown rather than absent. Three class outcomes stay distinct: a class the source determines is *known*; a class the source should carry but that cannot be determined (a part with no extruder assignment, a tool change naming no extruder, height ranges that cannot be parsed, paint that cannot be decoded) is *unknown*, never guessed and never silently zero; and a class the source format names no assignment for is *not carried by format*, a stated limitation rather than a hidden filament. The Bambu/Orca and PrusaSlicer project formats name no distinct wall, infill or prime-tower filament (walls and infill print with the object filament; the tower prints with the filaments in play), while a PrusaSlicer project does name per-feature extruders (`perimeter_extruder`, `infill_extruder`, `solid_infill_extruder`), which are read as the wall and infill assignments. Logical source filament IDs are retained end to end (a plate that uses only source filament 3 is recorded as using filament 3, never renumbered), and they stay distinct from the loaded slots a decision maps them to and from the destination's physical nozzles.

A job that records a plate selection (`selected_plates` in JOB.json) is a selected-plate print, and the selection scopes everything downstream. The color questions (in the chat intake, the Discord color flow and the color-plan packet alike, all of which generate their questions from the same prompt layer) cover only the colors the selected plates actually use, per the analysis: an unselected plate's parts, painted colors, layer changes and designated filaments never prompt, and decisions are validated against exactly that scoped question set. A filament a selected plate uses only through a class with no question of its own (a height-range assignment, a PrusaSlicer wall or infill extruder) gets its own question naming the class, so every used color can be mapped. Automated print readiness then blocks, with the reason named, when a selected plate's mapping cannot be validated: a usage class for the plate is unknown, the slicer-reported and analyzed filament sets disagree, or a filament the plate uses has no validated slot mapping in the job's source-bound decisions. An unselected plate's unresolved colors never block, and the spool projection for a selected-plate job counts only the selected plates' validated slicer-reported grams. The mapping is validated against the destination's real loaded-slot capacity: the AD5X's four IFS spools share one nozzle, and that shared nozzle adds no slots and no spools, so a mapping naming a fifth slot is not validated however the destination's nozzles are arranged. This blocking is additive: every existing support, launch, authorization, temperature and capacity gate stands as it was.

**PrusaSlicer projects.** The common settings in `Metadata/Slic3r_PE.config` are translated to their Orca names and then follow the same rules: `perimeters`, `fill_density`, `fill_pattern`, `fill_angle`, `top_solid_layers`, `bottom_solid_layers`, `top_solid_min_thickness`, `bottom_solid_min_thickness`, `top_fill_pattern`, `bottom_fill_pattern`, `support_material`, `support_material_auto` and `support_material_style`, `support_material_threshold` (0 means automatic and is skipped), `support_material_buildplate_only`, `seam_position` (`rear` becomes `back`), `external_perimeters_first`, `ironing` and its type, flow and spacing, `elefant_foot_compensation`, `brim_width`, `brim_separation` and the print speeds. Unmapped keys are ignored. `perimeter_generator` is not mapped: PrusaSlicer defaults to Arachne, and Arachne walls select the print-in-place flex profile. Per-object settings in `Metadata/Slic3r_PE_model.config` are translated the same way (object settings apply to all of the object's volumes; a volume's own settings and its extruder assignment are carried too), and `support_material_extruder` names the support filament as above. PrusaSlicer stores an object's modifier, negative, support blocker and support enforcer volumes as triangle ranges of the object's one mesh; Print Handy splits them out and carries each as its own typed volume (a modifier keeps its settings and, in a multicolor job, its filament), so none of them prints as plastic. A split or one-color plate copy cannot carry a volume inside one mesh, so such an object is refused there by name, as is a project whose volume ranges do not match its mesh. A negative volume from any slicer is refused by name by a design edit, a mesh repair and a combined upload, which turn the model into one plain mesh and cannot cut its hole.

**Split and merged plates.** A plate Print Handy derives from the source (a split, a merge, one color per plate) is a copy of the source package, so the source's `project_settings.config` travels with it. Before Orca reads that copy, every setting the job's own machine, process and filament profile sets is rewritten to the job's value. A machine, speed, acceleration, temperature or G-code setting the job leaves unset is removed, so Orca uses its default. The bed type becomes the job's (OrcaSlicer's default Cool Plate on Flashforge printers, never a Supertack or textured plate from the source). `inherits` and `different_settings_to_system` are cleared. Per-object and per-part overrides in `model_settings.config` and height-range overrides keep only the author-intent settings above, and a plate keeps no machine or bed setting. A PrusaSlicer plate carries its settings in `Slic3r_PE.config` and `Slic3r_PE_model.config` instead: on the copy Orca reads, the first is translated and adopted exactly like a `project_settings.config` (and seeded with the job's machine half), the second is converted to a `model_settings.config` with every volume on the plate's one filament, and both Prusa files are removed. The source file itself is never changed. The prime tower is kept inside the bed on every plate using the tower width the job actually builds (the configured size, raised for a larger nozzle), not the template's.

**Protected settings.** Every Flashforge printer (AD5X, AD5M, AD5M Pro, Creator 5, Creator 5 Pro and the stock AD5X) ships an approved protected-settings baseline, so a slice whose start or end G-code differs from the approved one is refused instead of only warned about. The AD5X's came from a real slice. The other five were approved with the same `approve-baseline` command from each model's slice header rebuilt from its templates, the method that reproduces the AD5X's real approval exactly, and the real-slicer CI test checks each against Orca's own output. The Forge-X, OpenCreator and Reforge models carry their own approved baselines too.

**Height-based color changes.** A project can change color by layer height (`Metadata/custom_gcode_per_layer.xml`, ChromaCanvas-style prints and signs). Those tool changes are carried: each extruder they switch to is asked about like any other source color, and the changes are written into the sliced geometry with the extruders remapped to the slots or toolheads the operator picked, so the print changes tool at the recorded heights. On a single-extruder printer (AD5M, AD5M Pro, stock AD5X) the operator chooses instead: pause at each change height and swap the filament by hand, or print in one color; the question names the colors and heights that would be lost, and the choice is recorded on the job, never left silent. Pauses and custom G-code in the same file are reported in the inventory but not carried. On a derived single-color plate the file still travels byte for byte, and the post-slice guard refuses a plate whose G-code changes to a tool the plate does not have.

**The rules in one table.** What happens to each kind of setting in a foreign project, on every Flashforge model (AD5X stock and ZMod, AD5M, AD5M Pro, Creator 5, Creator 5 Pro):

| Setting in the source project | Fate |
|---|---|
| Author quality settings (walls, infill, shells, seam, wall order, surface patterns, ironing, elephant foot, gap fill, brim width/gap, support switch/type/style/placement) | **Kept**, project level, per-object and per-part, with values Orca accepts; an unacceptable value falls back to the template's |
| Designer-lowered speeds | **Kept**; only where strictly below the template's value for that key |
| PrusaSlicer setting names | **Renamed**, translated to the Orca names above (`perimeters` → `wall_loops`, `fill_density` → `sparse_infill_density`, …); a name with no translation is dropped |
| Printer model, machine start/end G-code, bed type, printable area, motion limits | **Replaced**; the target model's own template values |
| Speeds the designer raised, accelerations, jerk | **Replaced**; the template's values |
| Layer height, first layer height | **Kept** inside the fitted nozzle's tuned range, **clamped** to it with a note outside it; the tuned default only when the project sets none (#1373). Until 2.3.2 every job was forced to the tuned default, which OrcaSlicer ships as its AD5X Draft height, under the Standard profile's name |
| Temperatures | **Replaced, never clamped**; the loaded spool's values (Spoolman wins); a job whose spool temperature is out of range is refused, not adjusted |
| A dedicated support / interface filament | **Kept**, asked about at intake, loaded, and pointed at (see above); on a one-filament plate or a single-extruder job it prints in the job's filament |
| Height-based color changes | **Kept**, asked about and remapped; single-extruder printers get the recorded pause-or-one-color choice |
| `inherits`, `different_settings_to_system`, preset bookkeeping | **Dropped**, cleared, so nothing is re-applied as a "user change" over the job's profile |
| Foreign keys the job's profile does not set and Print Handy does not keep (machine, motion, temperature and G-code names) | **Dropped** on any copy Orca reads directly; on rebuilt routes they never enter the export |
| Prime tower | **Rebuilt**; the job's tower at the job's effective width, kept inside the bed; only the author's on/off intent informs it |
| The prime-tower / purge behavior of the source printer (AMS, chute, vendor macros) | **Dropped**; the target printer's own purge rules apply |

**The audit behind the table.** A PrusaSlicer project and a Bambu-derivative (Creality/Orca) project were run through every Flashforge model, whole-model and as a derived plate, and each combination's kept / replaced / dropped sets were checked against what Orca actually reads (`tests/pipeline/test_foreign_audit_matrix.py`); the PrusaSlicer fixture also slices with the real Orca in CI (`tests/slicer/test_prusa_foreign_real.py`), supports printing in the designated support spool included. Every cell came out the same, which is the point of the table above:

| Source | AD5X (ZMod and stock) | AD5M / AD5M Pro | Creator 5 / Creator 5 Pro |
|---|---|---|---|
| PrusaSlicer project | kept: translated walls/infill, per-object settings · replaced: machine, speeds, temps · dropped: untranslated keys, Prusa files on plate copies · leaked: none | same | same |
| Bambu-derivative project | kept: walls/infill, per-object settings, support filament · replaced: machine, speeds, temps, bed · dropped: differs/inherit bookkeeping · leaked: none | same | same |

"Leaked: none" is a checked result, not a hope: each run asserts the source printer's name and start-G-code marker appear in no config and no member of the copy Orca reads, and a regression test keeps the author's own settings reachable even when the project's `different_settings_to_system` names them (the silent-drop failure ForgeBridge documented).

**If a project still does not convert well.** Print Handy converts locally and never sends a file anywhere. As a manual fallback, an operator can run the file through [ForgeBridge](https://forgebridge.app/), Rodrigo Mass's Bambu/Prusa → Flashforge converter, whose published rules this conversion follows, and then drop the converted file into Print Handy like any other model. Print Handy will treat the converted project as a Flashforge project and apply the same rules above to whatever author intent it still carries.

## Source-profile compatibility warnings

A model's project settings can name the printer they were authored for (`printer_model_id` / `printer_settings_id` in `project_settings.config`). When that printer is demonstrably not the target printer (an exact name match after ignoring case, separators and a nozzle suffix, against the target label and the `printer_model` / `printer_settings_id` its own machine template declares; a variant such as "Kobra 2 Pro" is never treated as "Kobra 2"), Print Handy compares the authored motion and fan values against the target's verified facts, the axis speed and acceleration limits in its own machine template, and the 0–100% fan scale, checked for every filament in a multi-filament project, and shows a warning on the slice confirmation for each value outside them, naming the value, the source profile it came from, and the target fact it conflicts with. Values with no verified target range (wall count, brim width) are never warned about, and a source that names no printer produces no warnings.

The values a warning names are not used for slicing. Print Handy slices from the target printer's own template and carries over only the author-intent settings listed under [Projects from another printer or slicer](#projects-from-another-printer-or-slicer); speeds come from the template unless the designer set one lower, and accelerations and fan values always do. The warning says so ("Print Handy does not slice with this value; the <printer> profile's own setting is used."). Warnings change nothing themselves. The precedence is: template/vendor profile first, then the carried author-intent settings, the filament-family overlay, material-variant adjustments, and operator/spool values last (they win).

### Compatibility rules with direct regression evidence

- **Orca percentage line widths to Bambu Studio:** Orca expresses `*_line_width` values ending in `%` relative to nozzle diameter; the Bambu fallback receives absolute millimeters. The fallback converts each percentage using the destination machine's nozzle diameter and fails closed if that diameter cannot be read. `tests/pipeline/test_orca_adapter.py::test_bambu_fallback_converts_percent_line_widths` asserts concrete values and that no percentage width reaches Bambu.
- **Unsupported author enumerations:** `author_settings.carry` validates author enum values against values accepted by the selected Orca process profile; unsupported values use that target profile's setting or slicer default with an explicit conversion note. `tests/pipeline/test_author_settings.py::test_unknown_author_enum_falls_back_to_the_template` covers unsupported values; `test_bad_enum_never_reaches_the_slice_profile` verifies the emitted profile.
- **Source hardware keys and commands:** source machine settings and startup/end commands are not imported into the destination machine profile; the target template supplies machine setup. `tests/pipeline/test_port_contracts.py` asserts the generated machine profile contract; `tests/printers/test_vendor_profiles.py` checks foreign machine macros. These behavior rules are now recorded as rules in the versioned compatibility registry below, each with its source/destination version applicability and regression evidence.

## Versioned compatibility registry

Every compatibility decision described above is a rule in a versioned registry in the code (`print_handy/core/compat_registry.py`, registry version 1). The converter does not keep separate ad-hoc tables: the author-settings module and the Orca adapter build their live key, value, enumeration, pattern and profile tables from the registry rule parameters, and the call sites resolve their rule by id for the parameters they use, so the registry and the behavior cannot drift apart. A parity test (`tests/pipeline/test_compat_registry.py`) asserts exactly that, and an integrity test checks that rule ids are unique, that every rule carries its required fields, that every version applicability spec parses, and that every cited test and documentation section exists.

Each rule carries: a unique id; a decision kind; the source slicer family and a version applicability spec; the destination slicer family and its spec; the reason for the decision; the parameters it governs (the exact keys, values, patterns or profile; no rule is a broad unexplained substitution); and regression evidence, named tests and/or a section of this page. A version spec is `any` or comparisons such as `>=2.4,<3.0`. An unknown version matches only an unrestricted (`any`) spec: a rule written for known versions never silently governs a source or destination whose version was not established.

| Rule | Kind | Source | Destination |
|---|---|---|---|
| `author-intent-allowlist` | allowlist | any any | orca >=2.4,<3.0 |
| `prusa-key-translation` | key_translation | prusaslicer any | orca >=2.4,<3.0 |
| `prusa-value-translation` | value_translation | prusaslicer any | orca >=2.4,<3.0 |
| `prusa-support-threshold-zero-drop` | value_drop | prusaslicer any | orca >=2.4,<3.0 |
| `prusa-ironing-translation` | value_translation | prusaslicer any | orca >=2.4,<3.0 |
| `prusa-support-style-translation` | value_translation | prusaslicer any | orca >=2.4,<3.0 |
| `prusa-wall-sequence-translation` | value_translation | prusaslicer any | orca >=2.4,<3.0 |
| `orca-enum-fallback` | enum_fallback | any any | orca >=2.4,<3.0 |
| `designer-lowered-speed-carry` | speed_carry | any any | orca >=2.4,<3.0 |
| `organic-tree-hybrid-conversion` | support_style_conversion | any any | orca >=2.4,<3.0 |
| `painted-supports-enable-generation` | support_enable | any any | orca >=2.4,<3.0 |
| `arachne-flex-profile` | profile_substitution | any any | orca >=2.4,<3.0 |
| `gap-fill-default` | default_value | any any | orca >=2.4,<3.0 |
| `imported-auto-sentinel-normalization` | sentinel_normalization | any any | orca >=2.4,<3.0 |
| `imported-template-override` | template_override | any any | orca >=2.4,<3.0 |
| `settings-id-validation` | settings_id_validation | any any | orca >=2.4,<3.0 |
| `wipe-tower-bed-clamp` | value_clamp | any any | orca >=2.4,<3.0 |
| `foreign-machine-key-removal` | hardware_key_removal | any any | orca >=2.4,<3.0 |
| `bed-type-replacement` | value_replacement | any any | orca >=2.4,<3.0 |
| `preset-bookkeeping-clearing` | bookkeeping_clearing | any any | orca >=2.4,<3.0 |
| `override-restriction` | override_restriction | any any | orca >=2.4,<3.0 |
| `orca-percent-line-width-to-bambu-mm` | unit_conversion | any any | bambu_studio any |
| `orca-range-error-clamp` | value_clamp | any any | orca >=2.4,<3.0 |
| `support-filament-designation` | designation_carry | any any | orca >=2.4,<3.0 |
| `prusa-plate-adoption-seeding` | profile_seeding | prusaslicer any | orca >=2.4,<3.0 |
| `mmu-segmentation-paint-translation` | paint_translation | prusaslicer any | orca >=2.4,<3.0 |
| `per-filament-array-permutation` | array_permutation | any any | orca >=2.4,<3.0 |
| `flush-matrix-permutation` | purge_permutation | any any | orca >=2.4,<3.0 |
| `flush-vector-unestablished-refusal` | refusal | any any | orca >=2.4,<3.0 |
| `support-designation-remap` | designation_remap | any any | orca >=2.4,<3.0 |
| `height-range-extruder-remap` | range_remap | any any | orca >=2.4,<3.0 |
| `remap-member-classification` | member_classification | any any | orca >=2.4,<3.0 |

How Phase A of the #1110 completion program consumes this registry: conversion provenance records a version pair for each job (`source_slicer_version`, `destination_slicer_version`, `source_profile_version`, `destination_profile_version`, the field names the registry module declares), filled from the source project's own evidence, the destination template actually applied, and the producing slicer's own identity line, as described under [Projects from another printer or slicer](#projects-from-another-printer-or-slicer). The provenance's `governing_rules` are the registry ids whose decision points that conversion reached, all of them, and `rules_outside_declared_versions` names any of those whose declared family or versions do not cover the recorded pair; `registry_version` records which registry version the ids belong to. For a project from another slicer, a rule outside its declared versions is an unsupported combination: the slice is refused by the post-slice guard, with the rule and the versions named, instead of being offered for printing. A plain STL or a native job is never refused for this. A rule whose destination is OrcaSlicer is not checked against the version of a Bambu Studio fallback or of Flash Studio, since no OrcaSlicer produced that output; the bundled OrcaSlicer's version is inside every rule's declared range, and a test fails if a slicer update ever leaves one. The registry is the source of the version-pair shape and the rule ids; the recording adds no second compatibility table.

Two conversion-adjacent decisions are deliberately not registry rules, because they are not source/destination slicer compatibility decisions: the fitted nozzle's tuned profile and the ZMod purge profile are destination hardware facts owned by the printer profiles, and source-profile compatibility warnings only display a warning; they convert nothing. Temperatures follow the loaded spool and the filament family, never a slicer-pair rule, and a job whose spool temperature is out of range is refused rather than adjusted.

## Bambu Lab

| Capability | Status |
|---|---|
| Vendor profile, settings, delivery options | Implemented. Printer profiles: A1, A1 mini, A2L, P1P, P1S, P2S, X1, X1 Carbon, X1E, H2S (single nozzle) and H2D, H2D Pro, X2D, H2C (dual nozzle); LAN status/upload/start are opt-in (see BAMBU-LAB.md) |
| Start-code guard | Implemented. After slicing, and again before packaging, every G-code line for a Bambu printer must be a plain G, M or T code. Klipper or ZMod macros (`PRINT_START`, `START_PRINT ... MESH=`, `CHANGE_ZCOLOR`, `LOAD_ZOFFSET`, `BED_MESH_*`) block the slice or the package |
| `.gcode.3mf` packaging | Implemented, offline and deterministic. Contents: `Metadata/plate_<n>.gcode`, its upper-case MD5 in `Metadata/plate_<n>.gcode.md5`, `Metadata/slice_info.config` with the plate index and nozzle, and an empty `3D/3dmodel.model`, plus the plate previews `Metadata/plate_<n>.png` (512 px) and `Metadata/plate_<n>_small.png` (128 px) from Orca's embedded thumbnail or an offline render of the sliced geometry, laid out the way Bambu Studio exports a sliced plate. **Not yet verified on Bambu hardware or in Bambu Studio.** `printer_model_id` is not written |
| Discord delivery | Implemented. Bambu Lab's primary format is `.gcode.3mf`, so "Send the files here" sends the packages |
| Bambu Studio as the primary slicer | Implemented, the default for every Bambu Lab printer (`printer.slicer: orca` opts back into Orca), allowed only by the Bambu Lab profile. Runs the configured `[bambu] command` (Flathub Bambu Studio with `--unshare=network`) with the same CLI flags as the existing fallback: `--datadir`, `--load-settings`, `--load-filaments`, `--arrange`/`--orient`, `--slice 0`, `--outputdir`. Orca is not run and there is no fallback. Every Print Handy guard still applies to its output. The real-slicer CI job covers OrcaSlicer only, so this path is tested with a mocked CLI |
| LAN upload | Implemented opt-in: FTPS upload with size readback, used by the gated LAN print path. Cloud upload is unsupported. Read-only LAN MQTT *status* is separate, see the telemetry row in [BAMBU-LAB](BAMBU-LAB.md) |
| Starting a print | Opt-in: the Start button appears only when the operator adds `printer` to `[delivery] methods`, with LAN configured and the printer in Developer Mode; the start then runs every gate (readiness twice, bed-clear approval, verified upload, telemetry confirmation). Otherwise no Start button is offered, open the package in Bambu Studio or Bambu Handy, or copy it to the SD card |
| Pausing or stopping a print | Pause, resume and stop go over LAN MQTT (`BambuAdapter.control`) from chat and from the pause-alert buttons |
| Telemetry | Read-only and opt-in: with `[bambu] lan_host`/`lan_serial` configured, the health check reads one LAN MQTT status snapshot, and the Bambu listener holds a long-lived MQTT session (see BAMBU-LAB.md). **Not tested on a printer** |
| AMS / AMS Lite multi-color | Unsupported, per the printer profile |
| H3C tool changer | Initial support only: sourced facts and the `32X` HMS serial prefix are recorded (`facts.py`), and H3C fault texts resolve per model once the HMS table regenerated from Bambu Studio 02.09.01.70 is in. Not a selectable model; the pinned OrcaSlicer carries no H3C profiles, so no checked identity exists yet. Unverified on hardware; see [BAMBU-LAB.md](BAMBU-LAB.md) |

Bambu Studio is not treated as a submission path. Picking it as the slicer changes only which program writes the G-code. Live upload or print control would need its own evaluation of firmware, LAN versus cloud authentication and credential handling before any of it is built.
