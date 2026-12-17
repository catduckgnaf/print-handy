"""Status voice wiring (#1326) for the support-clearance fixes: rotation and mesh_repair.

Same contract as test_status_voice_wiring.py, on this suite's own intake
fixture: the quip follows the factual notice, and an empty quip leaves the
notice byte-identical.
"""
import pytest

from print_handy.jobs import sources as jobs_sources
from .test_intake_support_precheck import V12_FIXTURE, _copy, env, run_flow  # noqa: F401  (pytest fixture)
from .test_status_voice_wiring import seed


# rotation and mesh_repair: the posts after a chosen support-clearance fix.

REORIENTED = ('Reoriented: laid the largest face flat. The support question will be evaluated '
              'again for the new orientation.')


@pytest.mark.parametrize('speak', [True, False])
def test_reorient_notice_carries_the_rotation_quip(env, monkeypatch, speak):
    seed(monkeypatch, speak)
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(V12_FIXTURE, dest))
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st: 1)
    # The fixture already lies flat (its lay-flat turn is identity, which
    # records nothing), so the search is pinned to a real turn. The repeated
    # question no longer offers Reorient, so cancel is index 7.
    from print_handy.core import edit_plan, support_clearance
    on_side = edit_plan.rotation_matrix('x', 90)

    def _lay_flat_on_side(source_path):
        tris = [tuple(map(tuple, tri)) for p in support_clearance.leaves(str(source_path)) for tri in p['tris']]
        return on_side, edit_plan.mesh_envelope(on_side, tris)

    monkeypatch.setattr(edit_plan, 'lay_flat_for_source', _lay_flat_on_side)
    adapter, _result, _receipt = run_flow(env, [2, 0, 4, 7])
    assert (REORIENTED + (' [rotation quip]' if speak else '')) in adapter.sent


@pytest.mark.parametrize('speak', [True, False])
def test_extend_underside_notice_carries_the_mesh_repair_quip(env, monkeypatch, speak):
    seed(monkeypatch, speak)
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(V12_FIXTURE, dest))
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st: 1)
    adapter, _result, _receipt = run_flow(env, [2, 0, 0, 2])
    notice = [m for m in adapter.sent if m.startswith('Extended underside to touch build plate')]
    assert len(notice) == 1
    assert notice[0].endswith('Re-analyzing... [mesh_repair quip]' if speak else 'Re-analyzing...')


def test_a_second_repair_in_one_intake_does_not_repeat_the_mesh_repair_quip(env, monkeypatch):
    """#2038: extend and sink share one quip key per intake, so a repair that
    leaves the low gap and a second repair replayed the first notice's line."""
    seed(monkeypatch)
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(V12_FIXTURE, dest))
    from print_handy.core import orca_adapter, support_clearance
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st: 1)
    # An extend that changes nothing leaves the finding, so the repairs are offered again.
    monkeypatch.setattr(support_clearance, 'extend_underside',
                        lambda path, gap_mm: {'modified_vertices': 0, 'added_volume_mm3': 0})
    # picks: color offer, slot 1, extend, extend again, sink, then cancel on the repaired menu.
    adapter, _result, _receipt = run_flow(env, [2, 0, 0, 0, 1, 5])
    repairs = [m for m in adapter.sent if m.startswith(('Extended underside', 'Flattened model'))]
    assert len(repairs) == 3
    assert [m.endswith('Re-analyzing... [mesh_repair quip]') for m in repairs] == [True, False, False]
    assert all(m.endswith('Re-analyzing...') for m in repairs[1:])  # the facts still post
