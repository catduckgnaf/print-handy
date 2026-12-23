"""#2230 P19: a start approval covers one job's exact G-code on one printer, once.

The G-code hash already binds an approval to its file (#1147). These pin the printer half,
through print_next.start and through print-now's own command line, and pin that a saved Start
button approves what it was shown for, not whatever its plate has become since. Only the
print-now child process and the launch body are stand-ins; no printer is contacted.
"""
import asyncio
import json
from pathlib import Path

import pytest

from print_handy.core import model_job
from print_handy.jobs import cli as jobs_cli
from print_handy.jobs import common as jobs_common
from print_handy.launch import print_now as launch_print_now
from print_handy.runtime import print_alert_buttons as pab
from print_handy.runtime import print_next
from tests.bound_names import setattr_bound
from tests.runtime.test_print_next import Interaction, make_job, make_plan, plate_clicks

OTHER = 'another-printer'


def _write(path, **changes):
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


@pytest.fixture
def approved(tmp_path):
    """An approved start target, and a fake print-now that records every run."""
    folder, rows = make_job(tmp_path)
    plans = make_plan(tmp_path, folder, rows)
    target = print_next.resolve_next(print_next.load_plan('ghost', plans), tmp_path / 'archive')
    log, fake = tmp_path / 'calls.txt', tmp_path / 'fake_model_job.sh'
    log.write_text('')
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\necho "START REQUEST ACCEPTED"\n')
    fake.chmod(0o755)
    checked = []

    async def start(given=target):
        return await print_next.start(given, model_job=fake, idle_check=lambda: checked.append(1),
                                      claims_dir=tmp_path / 'claims')
    start.target, start.job, start.rows = target, folder / 'JOB.json', rows
    start.runs = lambda: log.read_text().splitlines()
    start.checked, start.claims = checked, tmp_path / 'claims'
    return start


def _refused(start, outcome):
    ok, detail = outcome
    assert not ok and print_next.explicit_refusal(detail), detail
    assert start.runs() == [] and start.checked == []  # not even the other printer was asked
    assert not list(start.claims.glob('*.json'))  # nothing consumed: a new approval can start it
    return detail


def test_an_approval_does_not_carry_to_another_printer(approved):
    assert approved.target['printer_id'] == print_next.job_printer_id(json.loads(approved.job.read_text()))
    _write(approved.job, printer_id=OTHER)
    assert OTHER in _refused(approved, asyncio.run(approved()))


def test_an_approval_does_not_carry_to_another_file(approved):
    """The same plate id and printer, but another of the job's own verified files."""
    _refused(approved, asyncio.run(approved({**approved.target, 'gcode': approved.rows[0]['gcode']})))


@pytest.mark.parametrize('printer_id', ['', '  ', 7, ['x'], {}])
def test_a_malformed_approved_printer_is_refused_not_ignored(approved, printer_id):
    _refused(approved, asyncio.run(approved({**approved.target, 'printer_id': printer_id})))


@pytest.mark.parametrize('job', ['', '[]', '{"gcode": '])
def test_an_unreadable_job_cannot_confirm_its_printer(approved, job):
    approved.job.write_text(job)
    _refused(approved, asyncio.run(approved()))


def test_two_presses_at_once_start_the_plate_once(approved):
    async def both():
        return await asyncio.gather(approved(), approved())
    outcomes = asyncio.run(both())
    assert sorted(ok for ok, _ in outcomes) == [False, True]
    assert len(approved.runs()) == 1
    assert 'already started' in next(detail for ok, detail in outcomes if not ok)


# ---------------------------------------------------------------- print-now itself

@pytest.fixture
def print_now_cli(approved, tmp_path, monkeypatch):
    """The real print-now command line, down to the launch body, which is recorded."""
    setattr_bound(monkeypatch, jobs_common, 'ARCHIVE', tmp_path / 'archive')
    launched = []
    monkeypatch.setattr(launch_print_now, '_print_now_locked',
                        lambda target, **kw: launched.append(str(target)) or {'started': False})

    def run(*extra):
        monkeypatch.setattr(model_job.sys, 'argv',
                            ['model_job', 'print-now', approved.target['gcode'], '--bed-clear-sha256',
                             approved.target['gcode_sha256'], *extra])
        jobs_cli._main()
        return launched
    run.launched = launched
    return run


@pytest.mark.parametrize('extra', [(), ('--yolo',)])
def test_print_now_refuses_a_job_that_moved_after_start_checked_it(approved, print_now_cli, extra):
    """The job can move between print_next.start's read and print-now's own: print-now decides."""
    confirmed = approved.target['printer_id']
    _write(approved.job, printer_id=OTHER)
    with pytest.raises(SystemExit, match='REFUSED: the bed was confirmed clear on printer'):
        print_now_cli('--bed-clear-printer', confirmed, *extra)
    with pytest.raises(SystemExit, match='REFUSED: the bed was confirmed clear on printer'):
        print_now_cli('--bed-clear-printer', '', *extra)
    assert print_now_cli.launched == []


def test_print_now_launches_on_the_confirmed_printer(approved, print_now_cli):
    assert print_now_cli('--bed-clear-printer', approved.target['printer_id']) == [approved.target['gcode']]


# ---------------------------------------------------------------- saved Start buttons

def _confirm_button(on_interaction, picker, plate='plate2'):
    pick = Interaction(f'pbplate:pick:{picker}', [plate])
    asyncio.run(on_interaction(pick))
    return pick.out[0][2].items[0].custom_id


def _plate(plans, number=2):
    return json.loads((plans / 'trio.json').read_text())['parts'][number - 1]


def _slice_again(plans, button):
    Path(_plate(plans)['gcode_path']).write_text('; sliced again\n')


def _move(plans, button):
    _write(Path(_plate(plans)['job_json']), printer_id=OTHER)


def _next_copy(plans, button):
    plan = json.loads((plans / 'trio.json').read_text())
    plan['parts'][1].update(quantity=2, completed_quantity=1)
    (plans / 'trio.json').write_text(json.dumps(plan))


def _unbound(plans, button):
    """A button saved by a version that recorded no binding."""
    alerts = pab._load()
    for key in print_next.APPROVAL_KEYS:
        del alerts[button.rsplit(':', 1)[1]][key]
    pab._save(alerts)


@pytest.mark.parametrize('change', [_slice_again, _move, _next_copy, _unbound])
def test_a_saved_confirm_button_starts_only_what_it_was_shown_for(tmp_path, monkeypatch, change):
    starts = []
    on_interaction, picker, plans = plate_clicks(tmp_path, monkeypatch, starts)
    button = _confirm_button(on_interaction, picker)
    change(plans, button)
    go = Interaction(button)
    asyncio.run(on_interaction(go))
    assert starts == []
    assert 'Nothing started' in go.out[0][1] and '/print-next trio plate2' in go.out[0][1]


def test_a_spool_change_button_starts_only_what_it_was_shown_for(tmp_path, monkeypatch):
    from tests.runtime.test_print_next import SWAPPED
    starts = []
    on_interaction, picker, plans = plate_clicks(tmp_path, monkeypatch, starts, (False, SWAPPED))
    go = Interaction(_confirm_button(on_interaction, picker))
    asyncio.run(on_interaction(go))
    assert starts == ['plate2']
    _slice_again(plans, None)
    spool = Interaction(go.out[-1][2].items[0].custom_id)
    asyncio.run(on_interaction(spool))
    assert starts == ['plate2'] and 'Nothing started' in spool.out[0][1]


def test_the_empty_bed_offer_binds_its_button_when_it_is_posted(tmp_path, monkeypatch):
    starts, bodies = [], []
    on_interaction, _picker, plans = plate_clicks(tmp_path, monkeypatch, starts)

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False
    monkeypatch.setattr(pab.urllib.request, 'urlopen',
                        lambda request, timeout: bodies.append(json.loads(request.data)) or Response())

    def offer():
        assert pab.post_plate_confirm('token', 'c', 'Bed looks clear.', 'trio', 'plate2')
        return next(b['custom_id'] for row in bodies[-1]['components'] for b in row['components']
                    if ':go:' in b['custom_id'])
    stale = offer()
    _slice_again(plans, None)
    asyncio.run(on_interaction(Interaction(stale)))
    assert starts == []
    asyncio.run(on_interaction(Interaction(offer())))
    assert starts == ['plate2']
