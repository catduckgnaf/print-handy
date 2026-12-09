"""Synthetic regression for validated positions being changed during serialization."""
from print_handy.core.split_fit import _placement


def test_fractional_exclusion_edge_survives_placement_serialization():
    # Only the space to the right of this exclusion can hold the envelope.
    exclusion_right = 20.0004
    placement = _placement((10, 10), 50, 10, 0, [(0, 0, exclusion_right, 10)])
    assert placement is not None
    assert placement[0] >= exclusion_right
    assert placement[0] + 10 <= 50
