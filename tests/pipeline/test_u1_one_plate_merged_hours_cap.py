"""The merged-plate hour cap never refuses a one-plate source on a toolhead printer.

Incident (Dec 17 2026, Discord, Snapmaker U1): a one-plate, one-color MakerWorld 3MF went
through the toolhead path's merged slice, Orca estimated 20 h 20 m, and the 12 h
``layout.max_merged_hours`` cap refused it as "does not merge onto one bed". Nothing was
merged: the cap exists to keep several source plates from becoming one overlong job.
"""
import pytest

from print_handy.jobs import slice as jobs_slice


@pytest.mark.parametrize('plates_in', [0, 1, '1'])
def test_one_plate_source_is_not_held_to_the_merged_cap(plates_in):
    assert jobs_slice.merged_hours_cap_applies(plates_in) is False


@pytest.mark.parametrize('plates_in', [2, 5, '3'])
def test_several_source_plates_keep_the_merged_cap(plates_in):
    assert jobs_slice.merged_hours_cap_applies(plates_in) is True


@pytest.mark.parametrize('plates_in', [None, 'many', object()])
def test_an_unknown_plate_count_keeps_the_cap(plates_in):
    assert jobs_slice.merged_hours_cap_applies(plates_in) is True
