"""Write the JOB.json record scripts/bench/elf_ready_bench.py needs, for the U1 or the AD5X (#2147).

The bench replays an intake from a link to the Ready question. It reads these keys of the record:

- ``printer_model``: sets ``PRINT_HANDY__PRINTER__MODEL`` before settings load, so the intake,
  the printer adapter and the Orca profile are the U1's or the AD5X's.
- ``hardware``: written as the printer hardware record; its service URLs are replaced with
  loopback. The bench's fake Moonraker answers the slice-time printer check from
  ``nozzle.diameter_mm``, ``pressure_advance.value`` (optional), ``z_offset_mm`` and
  ``spool.spoolman_id``. ``filament_slots`` are the loaded spools the color questions offer.
  Built from the sanitized fixture tests/pipeline/fixtures/printer_hardware.json (moonraker.test
  URLs, invented Spoolman ids); the four slots hold white, black, red and blue PLA, the same
  colors as the model's four source filaments, so the intake proposes a complete mapping.
- ``color_decisions.selection``: ``slot`` (int) and ``color`` (a word). The bench's fake chat
  answers a "Choose ... color" question with the button carrying that word. The flow this record
  is built for never asks one: the model's author colors match the loaded spools, the intake
  offers "Use these colors" and the fake chat takes the first button of a prompt it cannot match
  by color (listed in the report's ``unmatched``). That keeps all four painted colors on the
  slice (``per_part``), the harder path, instead of ``single_color``.
- ``url``: a MakerWorld link, so the intake takes the maker_inventory / maker_download route the
  bench fakes; ``#profileId-N`` names the one source row.
- ``site``, ``model_id``, ``title``, ``slug``, ``license``, ``summary``, ``sources``: what the
  faked ``maker_inventory`` returns, in its row shape (print_handy/jobs/sources.py) with the
  ``makerworld_profiles.annotate`` keys it adds.

    python -m tests.corpus.large_painted.make_job {u1|ad5x} OUT.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[2] / 'pipeline' / 'fixtures' / 'printer_hardware.json'
MODEL_ID, PROFILE_ID = '9000001', 9000002
SLUG = 'synthetic-painted-torus-set'
# Loaded spools: same colors as the model's source filaments 1..4 (make_model.PALETTE). Ids are invented.
SLOTS = (('white', 'FFFFFF', 101), ('black', '000000', 102), ('red', 'FF0000', 103), ('blue', '0000FF', 104))
PRINTERS = {
    'u1': {'printer_model': 'snapmaker.u1', 'printer': 'Snapmaker U1', 'bed_mm': [270, 270],
           'max_print_height_mm': 270},
    'ad5x': {'printer_model': 'flashforge.ad5x', 'printer': 'Flashforge AD5X', 'bed_mm': [220, 220],
             'max_print_height_mm': 220},
}


def _slots():
    return {str(n): {'slot': n, 'material': 'PLA', 'color': color, 'hex': hexcode, 'spoolman_id': spool,
                     'name': f'{color.title()} PLA', 'remaining_grams': 1000.0,
                     'physical_color_verified': True, 'physical_loading_verified': True}
            for n, (color, hexcode, spool) in enumerate(SLOTS, 1)}


def hardware(printer):
    """The hardware record for one printer, starting from the sanitized AD5X fixture."""
    spec = PRINTERS[printer]
    hw = json.loads(FIXTURE.read_text())
    hw.update(printer=spec['printer'], bed_mm=spec['bed_mm'], max_print_height_mm=spec['max_print_height_mm'],
              filament_slots=_slots())
    first = SLOTS[0]
    hw['spool'] = {'spoolman_id': first[2], 'name': f'{first[0].title()} PLA', 'material': 'PLA',
                   'density': 1.24, 'diameter_mm': 1.75, 'color': first[0], 'color_code': first[1]}
    # The fake Moonraker reports a screenless printer (display off, saved z offset loaded).
    hw['calibration_authority'] = {'mode': 'screenless', 'operator_confirmed': True}
    if printer == 'u1':
        # Four toolheads, one nozzle each; the U1 has no IFS, Z offset or pressure-advance record.
        hw['nozzle'] = {'diameter_mm': 0.4, 'per_tool_mm': {f'T{n}': 0.4 for n in range(4)}, 'type': 'stock'}
        hw['axis_limits_mm'] = {'x': [0, 270], 'y': [0, 270], 'z': [0, 270]}
        for key in ('z_offset_mm', 'z_offset_verified', 'calibration_baseline'):
            hw.pop(key, None)
    else:
        hw['pressure_advance'] = {'value': 0.065}
        hw['axis_limits_mm'] = {'x': [0, 220], 'y': [0, 220], 'z': [0, 220]}
    return hw


def _source_row():
    profile = {'printer': 'X1 Carbon', 'nozzle_mm': 0.4, 'volume_mm': [256.0, 256.0, 256.0],
               'bed_fit': 'may need scaling', 'rank': [1, 0, 0, 'X1 Carbon']}
    return {'n': 1, 'instance_id': PROFILE_ID, 'title': '0.2mm layer, 2 walls, 15% infill', 'site_nozzle_mm': 0.4,
            'site_printer': 'X1 Carbon',
            'compatibility': {'devModelName': 'BL-P001', 'devProductName': 'X1 Carbon', 'nozzleDiameter': 0.4},
            'other_compatibility': [], 'plates': [{'name': '', 'objects': 1, 'weight_g': 60, 'prediction_s': 10800}],
            'materials': ['PLA'] * 4,
            'filaments': [{'source_index': n, 'material': 'PLA', 'color': '#' + hexcode}
                          for n, (_, hexcode, _) in enumerate(SLOTS, 1)],
            'source_parts': [{'plate': 1, 'objects': []}], 'is_default': True,
            'bambu_profiles': [profile], 'recommended_profile': profile, 'bed_fit_220': 'may need scaling'}


def job(printer):
    spec = PRINTERS[printer]
    color, _, spool = SLOTS[0]
    return {
        '_doc': 'Bench job record for the large painted slice budget gate; see make_job.py for every field.',
        'printer_model': spec['printer_model'],
        'url': f'https://makerworld.com/en/models/{MODEL_ID}-{SLUG}#profileId-{PROFILE_ID}',
        'site': 'makerworld', 'model_id': MODEL_ID, 'title': 'Synthetic painted torus set', 'slug': SLUG,
        'license': 'Standard Digital File License', 'summary': 'Synthetic painted torus set',
        'sources': [_source_row()],
        'hardware': hardware(printer),
        'color_decisions': {'mode': 'per_part', 'schema': 'part_slots_v1',
                            'selection': {'slot': 1, 'color': color, 'material': 'PLA', 'spoolman_id': spool}},
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('printer', choices=sorted(PRINTERS))
    ap.add_argument('out')
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(job(args.printer), indent=2) + '\n')
    print(out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
