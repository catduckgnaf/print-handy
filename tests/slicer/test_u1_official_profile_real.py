"""The recorded official Snapmaker U1 G-code is what the pinned OrcaSlicer ships (#2230 section 2).

tests/printers/test_u1_official_profile_2230.py holds Print Handy's U1 G-code to a recorded copy of
OrcaSlicer's profile. Here that copy is held to the installed OrcaSlicer's own profiles, so an Orca bump
that changes the U1's start, end or head change fails until the copy and the listed differences are read
again. Skipped unless PRINT_HANDY_REAL_SLICER=1 (CI's Slicer test jobs). Reads files only.
"""
import os

import pytest

from print_handy.printers.bambulab import profiles
from tests.printers.test_u1_official_profile_2230 import GCODE, OFFICIAL, _lines

from .test_orca_real_bambu_a1 import installed_resources

REAL = os.environ.get("PRINT_HANDY_REAL_SLICER") == "1"
pytestmark = pytest.mark.skipif(not REAL, reason="set PRINT_HANDY_REAL_SLICER=1 to read the real Orca's profiles")


@pytest.mark.parametrize("nozzle", OFFICIAL["nozzles_with_this_gcode"])
def test_the_recorded_gcode_is_what_the_installed_orca_ships(nozzle):
    _version, names, source = profiles._sources(installed_resources(), "Snapmaker")
    name = f"Snapmaker U1 ({nozzle} nozzle)"
    assert name in names
    shipped = source(name)
    for key, recorded in GCODE.items():
        assert _lines(shipped[key]) == _lines(recorded), f"{name} {key}"
