"""#2283: a second slice of a split model never overwrites the first plan's progress.

``write_split_plan`` replaces the plan file of its plan id, and the id comes from the intake id
alone. What keeps a plan with progress safe is that one intake reaches the split step at most
once: its receipt is created exclusively, so the same chat message is refused as a duplicate, and
so is its job folder, which stops the intake even when the receipt is gone. An edit, a Resume or
a resend is a new intake with a new plan id and its own job folder.
These tests pin that through the real intake. Slicing and print-now are stand-ins (offline).
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.bot import edit_chat
from print_handy.core import orca_adapter, prepared_intake, printer_state
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.jobs import store as jobs_store
from print_handy.runtime import plan_distribution, print_records
from tests.bound_names import setattr_bound

from .test_color_intake import state
from .test_plate_merge import _source
from .test_prepared_intake import Adapter, _copy, env  # noqa: F401 (fixture)

PLATE_QUESTION = 'Which plate prints first?'
SOURCE = S(chat_id='c1', thread_id=None, user_id='u')


class Operator(Adapter):
    """Answers by what is asked: one color, the full-size split, slice and print, then ``plate``."""

    def __init__(self, plate='Cancel', at_plate_question=None):
        super().__init__([])
        self.plate, self.at_plate_question = plate, at_plate_question
        self.colors = iter([1, 0])  # one color for everything, then slot 1

    async def send_clarify(self, **kw):
        choices = kw['choices']
        if len(choices) == 1:  # a Stop button beside running work
            self.questions.append(kw)
            return S(success=True)
        if kw['question'].startswith(PLATE_QUESTION) and self.at_plate_question:
            act, self.at_plate_question = self.at_plate_question, None
            self.questions.append(kw)
            act()
            return S(success=True)  # left unanswered: the question expires
        self.picks = iter([self._pick(kw['question'], choices)])
        return await super().send_clarify(**kw)

    def _pick(self, question, choices):
        if question.startswith(PLATE_QUESTION):
            return next(i for i, label in enumerate(choices) if label.startswith(self.plate))
        for label in ('100% · split 2 plates', 'Slice and print now', 'Resume'):
            if label in choices:
                return choices.index(label)
        return next(self.colors)


@pytest.fixture
def split(env, tmp_path, monkeypatch):  # noqa: F811
    """The intake env with a model that needs two plates at 100%. Every slice makes different G-code."""
    env.root = tmp_path / 'model-link-intakes'
    env.plans = tmp_path / 'Plans'
    env.slices = []
    monkeypatch.setattr(print_records, 'PLANS_DIR', env.plans)
    path = tmp_path / 'two-large-parts.3mf'
    _source(path, {'1': (150, 150, 10), '2': (150, 150, 10)}, [['1', '2']])
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(path, dest))
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.98, 0.75, 0.5], 'rotations': []})

    def slice_split(job_path, copies=None, recipe_sha256=None):
        folder = Path(job_path).parent
        data = json.loads(Path(job_path).read_text())
        env.slices.append(str(job_path))
        rows = []
        for index, keys in enumerate(data['full_size_split_plan']['plates'], 1):
            gcode = folder / 'sliced' / f'plate_{index}.gcode'
            gcode.parent.mkdir(parents=True, exist_ok=True)
            gcode.write_text(f'; slice {len(env.slices)}, plate {index}\nG1 X1\n')
            rows.append({'gcode': str(gcode), 'plate_id': index, 'slot': 1, 'part_keys': keys})
        data['derived_plates'] = rows
        jobs_store.write_job(folder, data)
        return [Path(row['gcode']) for row in rows]

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', slice_split)
    return env


def _event(mid):
    return S(source=SOURCE, message_id=mid, text='https://www.printables.com/model/1-ghost')


def _intake(split, mid, operator):
    return asyncio.run(prepared_intake.prepare_link(_event(mid), operator, state(), split.root, timeout=1))


def _plans(split):
    return {path.stem: json.loads(path.read_text()) for path in split.plans.glob('*.json')}


def _only_plan(split):
    (plan,) = _plans(split).values()
    return plan


def _finish(plan, part):
    """The listener's completion of one plate, with the context print-now recorded for it."""
    print_records.update_multipart_plan({
        'multipart_plan_id': plan['plan_id'], 'part_id': part['id'], 'required_parts': plan['parts'],
        'success': True, 'gcode_file': part['gcode_file'],
        'started_at': '2026-12-20T10:00:00Z', 'completed_at': '2026-12-20T11:00:00Z'})


def _distribute(plan):
    """Keep a two-printer proposal on the plan, as ``distribution-plan --record`` does."""
    plates, _kind = plan_distribution.plan_plates(plan)
    rows = [{'plate_id': plate['id'], 'printer_id': f'printer-{n}', 'part_keys': plate['part_keys']}
            for n, plate in enumerate(plates, 1)]
    plan_distribution.record(plan['plan_id'], {
        'plates': plates, 'proposal': {'offered': True, 'assignments': rows, 'assignment_digest': 'd' * 64}})


def _files(split, *roots):
    """Every record under ``roots``: plans, start claims, jobs with their G-code, receipts."""
    return {str(path.relative_to(split.tmp)): path.read_bytes()
            for root in roots for path in sorted((split.tmp / root).rglob('*'))
            if path.is_file() and path.suffix in ('.json', '.gcode')}


def _with_progress(split, progress):
    """One split intake whose plan holds ``progress``. Returns that plan as it is on disk."""
    _intake(split, 'first', Operator(plate='Cancel' if progress == 'distributed' else 'Plate 1'))
    plan = _only_plan(split)
    assert [part['status'] for part in plan['parts']] == ['planned', 'planned']
    if progress == 'distributed':
        _distribute(plan)
    else:
        assert [(t['plan_id'], t['part_id']) for t in split.starts] == [(plan['plan_id'], 'plate1')]
        assert list((split.tmp / 'claims').iterdir()), 'the start left no claim'
    if progress == 'finished':
        _finish(plan, plan['parts'][0])
    plan = _only_plan(split)
    assert plan['parts'][0]['status'] == ('completed' if progress == 'finished' else 'planned')
    assert ('distribution' in plan) is (progress == 'distributed')
    return plan


PROGRESS = ('started', 'finished', 'distributed')


@pytest.mark.parametrize('progress', PROGRESS)
def test_the_same_message_cannot_slice_its_split_again(split, progress):
    _with_progress(split, progress)
    records = ('Plans', 'claims', 'archive', 'model-link-intakes')
    before, slices, starts = _files(split, *records), len(split.slices), len(split.starts)

    again = Operator()
    result = _intake(split, 'first', again)

    assert result == {'action': 'skip', 'reason': 'duplicate model-link event'}
    assert again.questions == [] and again.sent == []
    assert (len(split.slices), len(split.starts)) == (slices, starts)
    assert _files(split, *records) == before


@pytest.mark.parametrize('progress', PROGRESS)
def test_a_lost_receipt_still_does_not_let_the_split_be_sliced_again(split, progress):
    _with_progress(split, progress)
    records = ('Plans', 'claims', 'archive')
    before, slices, starts = _files(split, *records), len(split.slices), len(split.starts)
    (receipt,) = split.root.glob('*.json')
    receipt.unlink()

    result = _intake(split, 'first', Operator())

    assert result == {'action': 'skip', 'reason': 'source-first intake failed closed'}
    assert (len(split.slices), len(split.starts)) == (slices, starts)
    assert _files(split, *records) == before


@pytest.mark.parametrize('progress', PROGRESS)
@pytest.mark.parametrize('how', ['edit', 'resend'])
def test_slicing_the_model_again_makes_a_new_plan_and_keeps_the_first(split, monkeypatch, progress, how):
    first = _with_progress(split, progress)
    before = _files(split, 'Plans', 'claims')
    old_gcode = {part['gcode_path']: Path(part['gcode_path']).read_bytes() for part in first['parts']}

    if how == 'edit':
        # The chat edit's own re-entry: the saved job, sliced again for the edit's message.
        monkeypatch.setattr(printer_state, 'load', lambda *a, **k: state())
        host = S(_state_dir=lambda: split.tmp, _pkw=lambda pid: {}, _routed_printer_id=lambda *a: None)
        job = json.loads(Path(first['parts'][0]['job_json']).read_text())
        token = edit_chat._HOST.set(host)
        try:
            asyncio.run(edit_chat._edit_reenter(_event('second'), None, SOURCE, Operator(), job))
        finally:
            edit_chat._HOST.reset(token)
    else:
        _intake(split, 'second', Operator())

    plans = _plans(split)
    assert len(plans) == 2 and plans.pop(first['plan_id']) == first
    after = _files(split, 'Plans', 'claims')
    assert {name: after[name] for name in before} == before
    assert {path: Path(path).read_bytes() for path in old_gcode} == old_gcode
    (second,) = plans.values()
    assert [(p['status'], p['completed_quantity']) for p in second['parts']] == [('planned', 0)] * 2
    assert not {p['gcode_path'] for p in second['parts']} & set(old_gcode)
    new_job = json.loads(Path(second['parts'][0]['job_json']).read_text())
    assert new_job['multipart_plan']['plan_id'] == second['plan_id'] != first['plan_id']


def test_resume_after_an_expired_plate_question_keeps_a_plate_finished_meanwhile(split):
    """/print-next can print a plate while the intake still asks which one is first."""
    finished = []

    def finish_first_plate():
        plan = _only_plan(split)
        _finish(plan, plan['parts'][0])
        finished.append(_only_plan(split))

    operator = Operator(at_plate_question=finish_first_plate)
    _intake(split, 'first', operator)

    assert any(q['choices'] == ['Resume', 'Cancel'] for q in operator.questions)
    (first,) = finished
    assert first['parts'][0]['status'] == 'completed'
    plans = _plans(split)
    assert len(plans) == 2 and plans.pop(first['plan_id']) == first
    (second,) = plans.values()
    assert [part['status'] for part in second['parts']] == ['planned', 'planned']
