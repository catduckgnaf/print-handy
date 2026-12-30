"""A: one-click 'slice and print' (the bed-clear confirmation) through the real prepare_link flow.

Buttons are answered via the real clarify gateway. Slicing is stubbed (offline, no Orca); the start goes
through the real print_next.start gates with a stub print-now executable and a temp claim dir.
"""
import asyncio
import hashlib
import json
import stat
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace as S

import pytest

from print_handy.core import model_job  # noqa: E402
from print_handy.gcode import artifact as gcode_artifact
from print_handy.jobs import audit as jobs_audit
from print_handy.jobs import common as jobs_common
from print_handy.jobs import prompts as jobs_prompts
from print_handy.jobs import slice as jobs_slice
from print_handy.jobs import sources as jobs_sources
from print_handy.jobs import store as jobs_store
from print_handy.core import prepared_intake  # noqa: E402
from print_handy.intake import fit_flow as intake_fit_flow
from print_handy.intake import questions as intake_questions
from print_handy.intake import worker as intake_worker
from print_handy.core.background_slice import slice_binding  # noqa: E402
from print_handy.core.slice_recipe import RECIPE_VERSION, binding_sha256  # noqa: E402
from .helpers import external  # noqa: E402
print_next = external("print_next")
from .test_color_intake import source, state  # noqa: E402
from tests.bound_names import setattr_bound


class Adapter:
    def __init__(self, picks):
        self.picks = iter(picks)
        self.questions = []
        self.sent = []
        self.log = []  # plain posts plus single-button (Stop) status prompts, in order

    async def send_clarify(self, **kw):
        self.questions.append(kw)
        if len(kw.get('choices') or []) == 1:
            getattr(self, 'log', []).append(kw['question'])
        if getattr(self, 'expire_once', False):
            self.expire_once = False
            return S(success=True)
        answer = kw['choices'][next(self.picks)]
        import tools.clarify_gateway as cm
        cm.resolve_gateway_clarify(kw['clarify_id'], answer)
        return S(success=True)

    # Exactly the production DiscordAdapter.send signature: a stray text= raises TypeError.
    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        getattr(self, 'log', []).append(content)
        return S(success=True)


class _Kept:
    """Slice paths that are still on disk. A discarded early slice drops out of the list."""

    def __init__(self, raw):
        self.raw = raw

    def _live(self):
        return [p for p in self.raw if Path(p).exists()]

    def __len__(self):
        return len(self._live())

    def __getitem__(self, item):
        return self._live()[item]

    def __iter__(self):
        return iter(self._live())

    def __eq__(self, other):
        return self._live() == other

    def __bool__(self):
        return bool(self._live())

    def append(self, item):
        self.raw.append(item)

    def extend(self, items):
        self.raw.extend(items)


@pytest.fixture
def env(tmp_path, monkeypatch):
    src = source(tmp_path)
    _orig_with_stop = prepared_intake._with_stop

    # Make the background slice deterministic (2.2.5 review): it is held until the intake
    # reaches its "Waiting for the background slice" step, so `early.running()` is always true
    # there and the lifecycle tests' exact message counts never depend on thread timing.
    from print_handy.core import background_slice
    _orig_init = background_slice.BackgroundSlice.__init__

    def _held_init(self):
        _orig_init(self)
        self.release.clear()
    monkeypatch.setattr(background_slice.BackgroundSlice, '__init__', _held_init)
    _orig_ask = intake_questions._ask

    async def _ask_without_release(*args, on_shown=None, **kw):
        if isinstance(getattr(on_shown, '__self__', None), asyncio.Event):
            on_shown = None  # the question being shown must not start the slice
        return await _orig_ask(*args, on_shown=on_shown, **kw)
    setattr_bound(monkeypatch, intake_questions, '_ask', _ask_without_release)

    async def _logged_with_stop(adapter, source_, key, metadata, text, work, **kw):
        if text and text.startswith('Waiting for the background slice'):
            for runner in background_slice._RUNNERS.values():
                runner.release.set()
        # The Stop status prompt counts as a posted message. A quiet step
        # (#1793 review) posts only when it outlasts its quiet window, and
        # this harness's steps finish at once, so it posts nothing here.
        if (kw.get('allow_stop') and not kw.get('quiet_s') and text
                and isinstance(getattr(adapter, 'log', None), list) and hasattr(adapter, 'picks')):
            adapter.log.append(text)
        return await _orig_with_stop(adapter, source_, key, metadata, text, work, **kw)
    monkeypatch.setattr(prepared_intake, '_with_stop', _logged_with_stop)
    folder_root = tmp_path / 'archive'
    setattr_bound(monkeypatch, jobs_common, 'ARCHIVE', folder_root)
    from print_handy.runtime import _config as runtime_config
    monkeypatch.setattr(runtime_config, 'cache_dir', lambda: tmp_path / 'cache')
    monkeypatch.setattr(jobs_sources, 'printables_inventory', lambda url: {
        'site': 'printables', 'slug': 'ghost', 'title': 'Ghost Stand',
        'sources': [{'name': 'ghost.3mf', 'instance_id': 1}]})
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(src, dest))
    setattr_bound(monkeypatch, jobs_audit, 'audit', lambda path: {'plates': 1})
    # This fixture's synthetic 3MF intentionally lacks triangles; these intake tests
    # exercise approvals/lifecycle, so model a separately verified one-copy fit.
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st: 1)
    sliced = []
    kept = _Kept(sliced)
    recipes = []

    def fake_slice(job_path, recipe_sha256=None):
        recipes.append(recipe_sha256)
        gcode = Path(job_path).parent / 'sliced' / 'plate_1.gcode'
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text('; estimated printing time (normal mode) = 1h 0m 0s\nG1 X1\n')
        data = json.loads(Path(job_path).read_text())
        data['derived_plates'] = [{'gcode': str(gcode), 'plate_id': 1, 'slot': 1}]
        jobs_store.write_job(Path(job_path).parent, data)
        try:
            return [gcode]
        finally:
            if gcode.exists():  # a discarded early slice removes it before this returns
                sliced.append(str(gcode))
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fake_slice)
    stub = tmp_path / 'print-now-stub'
    stub.write_text('#!/bin/sh\necho "started $2"\n')
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    starts = []
    real = print_next.start

    async def start(target):
        starts.append(target)
        return await real(target, model_job=stub, idle_check=lambda: None, timeout=1,
                          claims_dir=tmp_path / 'claims')
    monkeypatch.setattr(print_next, 'start', start)
    monkeypatch.setattr(prepared_intake.print_summary, 'find_job',
                        lambda filename, *args: (json.loads(Path(filename).parents[1].joinpath('JOB.json').read_text()),
                                          {'gcode': str(Path(filename)), 'plate': 1, 'parts': ['Ghost Stand'],
                                           'slot': 1, 'color': 'white', 'material': 'PLA',
                                           'filament_g': None, 'seconds': 3600}))
    return S(root=tmp_path / 'receipts', sliced=kept, starts=starts, tmp=tmp_path, recipes=recipes)


def _copy(src, dest):
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / 'ghost.3mf'
    out.write_bytes(Path(src).read_bytes())
    return out


def run_flow(env, picks, mid='m1'):
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id=mid,
              text='https://www.printables.com/model/1-ghost')
    adapter = Adapter(picks)
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    return adapter, result, receipt


def final_choices(adapter):
    return adapter.questions[-1]['choices'] if adapter.questions[-1]['choices'][0].startswith('Slice') else None


def test_resource_refusal_precedes_audit_and_color_prompts(env, monkeypatch):
    from print_handy.core import intake_resources
    monkeypatch.setattr(intake_resources, 'MAX_TRIANGLES', 0)

    def unexpected_audit(path):
        pytest.fail('oversized source reached audit')

    setattr_bound(monkeypatch, jobs_audit, 'audit', unexpected_audit)
    adapter, result, receipt = run_flow(env, [])
    assert result['action'] == 'skip'
    assert receipt['status'] == 'FAILED'
    assert 'ghost.3mf' in receipt['error']
    assert 'triangle count at least 1' in receipt['error']
    assert any('ghost.3mf' in text and 'triangle count at least 1' in text
               for text in adapter.sent)
    assert not any('modeling app' in text or 'Simplify the mesh' in text
                   for text in adapter.sent)
    assert adapter.questions == []
    assert not env.sliced and not env.starts
    assert not receipt['sliced'] and not receipt['uploaded'] and not receipt['started']


def test_fit_choice_rows_are_four_or_fewer_and_never_offer_preview():
    rows = intake_fit_flow.fit_choice_rows({'scales': [0.98, 0.75, 0.5], 'rotations': [],
                                            'full_size_split': True})
    assert [row['label'] for row in rows] == ['Split plates at 100%', 'Shrink to 98%', 'Cancel']
    assert len(rows) <= 4
    packed = intake_fit_flow.fit_choice_rows({'split_plan': {'plates': [['a'], ['b']]},
                                              'scales': [0.98], 'rotations': []})
    assert packed[0]['label'] == '100% · split 2 plates' and packed[0]['plates'] == [['a'], ['b']]
    assert intake_fit_flow._fit_choice_reply('split', packed) == 0
    assert len(packed) <= 4
    assert intake_fit_flow._fit_choice_reply('100%', rows) == 0
    assert intake_fit_flow._fit_choice_reply('split', rows) == 0
    assert intake_fit_flow._fit_choice_reply('98%', rows) == 1
    assert intake_fit_flow._fit_choice_reply('98', rows) == 1
    assert intake_fit_flow._fit_choice_reply('cancel', rows) == 2
    with pytest.raises(ValueError, match='not available'):
        intake_fit_flow._fit_choice_reply('100%', rows[1:])


def test_one_click_slice_and_print_needs_no_typed_approval(env):
    # picks: one color for everything, slot 1, then choice 1 "Slice and print now"
    adapter, result, receipt = run_flow(env, [2, 0, 0])
    last = adapter.questions[-1]['choices']
    assert last[0] == 'Slice and print now'
    # The question says once that a print button is the bed-clear confirmation.
    assert prepared_intake.BED_CLEAR_NOTE in adapter.questions[-1]['question']
    assert last[1:] == ['Slice and Download', 'Scale the model',
                        'Cancel print request']
    assert 'does not authorize printing' not in adapter.questions[-1]['question']
    assert len(env.sliced) == 1 and len(env.starts) == 1
    assert receipt['status'] == 'STARTED' and receipt['started'] is True
    approval = receipt['bed_clear_approval']
    assert approval['via'] == 'button' and approval['gcode'] == env.sliced[0]
    assert approval['gcode_sha256'] == env.starts[0]['gcode_sha256']
    assert approval['job_json'].endswith('JOB.json')
    assert not any('Approved' in q['question'] for q in adapter.questions)
    # The confirmed recipe is the one the worker was asked to slice, and it is the job's current recipe.
    job = json.loads(Path(approval['job_json']).read_text())
    current = binding_sha256(slice_binding(job, gcode_artifact.file_sha256(job['downloaded_file'])))
    assert env.recipes == [current]
    assert receipt['slice_approval']['recipe_version'] == RECIPE_VERSION
    assert receipt['slice_approval']['recipe_sha256'] == current


def test_slice_only_posts_start_button_bound_to_exact_plate(env):
    # #1443: the slice-only question is the delivery menu; its Start button is
    # the same per-job bed-clear button, bound to the exact plate.
    from print_handy.core import delivery
    adapter, result, receipt = run_flow(env, [2, 0, 1, 0])  # slice only, then START button
    assert adapter.questions[-1]['choices'] == [print_next.START_LABEL, 'Send the files here', delivery.DONE_LABEL]
    assert len(env.starts) == 1 and receipt['status'] == 'STARTED'


def test_slice_only_then_done_never_starts(env):
    adapter, result, receipt = run_flow(env, [2, 0, 1, 2])  # slice only, then Done on the delivery menu
    assert env.starts == [] and receipt['status'] == 'SLICED_NOT_STARTED' and receipt['started'] is False


def test_stop_during_live_start_reaps_child_and_reports_uncertain_outcome(env, monkeypatch, tmp_path):
    # The pipeline conftest provides the in-memory clarify gateway stand-in.
    started = tmp_path / 'print_now_started'
    late = tmp_path / 'print_now_late'
    stub = env.tmp / 'print-now-stub'
    stub.write_text(
        f'#!{sys.executable}\n'
        'import signal, time\n'
        'from pathlib import Path\n'
        'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
        f'Path({str(started)!r}).write_text("running")\n'
        'time.sleep(30)\n'
        f'Path({str(late)!r}).write_text("continued")\n'
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(print_next, 'STOP_GRACE_S', 0.1)
    real_spawn = asyncio.create_subprocess_exec
    spawned = []

    async def capture_spawn(*args, **kwargs):
        proc = await real_spawn(*args, **kwargs)
        if args and args[0] == str(stub):
            spawned.append(proc)
        return proc
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', capture_spawn)

    class InteractiveAdapter(Adapter):
        def __init__(self, answers):
            self.answers = iter(answers)
            self.questions = []
            self.sent = []

        async def send_clarify(self, **kw):
            self.questions.append(kw)
            answer = kw['choices'][next(self.answers)]
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw['clarify_id'], answer)
            return S(success=True)

    class StopMessage:
        id = '42'

        def __init__(self):
            self.edits = []

        async def edit(self, **kwargs):
            if kwargs.get('content'):
                self.edits.append(kwargs['content'])

    press_tasks = []
    launch_messages = []

    async def stop_sender(_source, text, clarify_id):
        import tools.clarify_gateway as cm

        msg = StopMessage()
        if text.startswith('Preparing to start'):
            launch_messages.append(msg)

        async def press_after_spawn():
            for _ in range(500):
                if started.exists():
                    cm.resolve_gateway_clarify(clarify_id, prepared_intake.STOP_LABEL)
                    return
                await asyncio.sleep(0.01)
            raise AssertionError('print-now subprocess did not start')

        press_tasks.append(asyncio.create_task(press_after_spawn()))
        return msg

    monkeypatch.setattr(prepared_intake, 'STOP_SENDER', stop_sender)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='stop-live-start', text='https://www.printables.com/model/1-ghost')
    adapter = InteractiveAdapter([2, 0, 0])

    async def run():
        result = await prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=3)
        await asyncio.gather(*press_tasks)
        await asyncio.sleep(0.1)
        return result

    result = asyncio.run(run())
    assert result['reason'] == 'start outcome uncertain after cancellation'
    assert started.exists() and not late.exists()
    assert len(spawned) == 1 and spawned[0].returncode is not None
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert receipt['status'] == 'START_UNCERTAIN'
    assert receipt['sliced'] is True and receipt['uploaded'] is None and receipt['started'] is None
    assert len(list((env.tmp / 'claims').glob('*.json'))) == 1
    claim = json.loads(next((env.tmp / 'claims').glob('*.json')).read_text())
    assert claim['outcome'] == 'uncertain_cancelled'
    launch, = launch_messages
    assert 'UNCERTAIN:' in launch.edits[-1] and 'Not retrying' in launch.edits[-1]
    assert not any('Nothing sliced, uploaded or started.' in line for line in adapter.sent)


def test_cancel_choice_discards_the_early_slice_and_never_starts(env):
    adapter, result, receipt = run_flow(env, [2, 0, 3])
    # Issue 63 starts the slice while the confirm question is up. Cancel throws it away.
    assert env.starts == [] and receipt['status'] == 'CANCELLED'
    assert not any(env.root.parent.glob('archive/*/sliced/*.gcode'))


def test_scale_bigger_repeats_the_ready_question_and_slices_at_the_new_size(env, monkeypatch):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st, **kw: 1)
    # color, slot, Scale the model, Bigger, 5%, then Slice and print now.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 0, 1, 0])
    ready = [q for q in adapter.questions if q['question'].startswith('Ready to slice')]
    assert len(ready) == 2
    assert 'Scaled to 105% of the authored size.' in ready[1]['question']
    direction = [q for q in adapter.questions if q['question'] == 'Scale the model bigger or smaller?']
    assert direction and direction[0]['choices'] == ['Bigger', 'Smaller', 'Cancel scaling']
    amount = [q for q in adapter.questions if q['question'] == 'How much bigger?']
    assert amount and amount[0]['choices'] == ['1%', '5%', '10%', 'Cancel scaling']
    assert len(env.sliced) == 1 and len(env.starts) == 1
    assert receipt['status'] == 'STARTED' and receipt['scale'] == 1.05
    job = json.loads(Path(receipt['bed_clear_approval']['job_json']).read_text())
    assert job['scale'] == 1.05
    # The slice that was kept is the one bound to the scaled recipe.
    current = binding_sha256(slice_binding(job, gcode_artifact.file_sha256(job['downloaded_file'])))
    assert env.recipes[-1] == current


def test_scale_smaller_stacks_on_the_previous_scale(env, monkeypatch):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st, **kw: 1)
    # Scale smaller by 10% (to 90%), then scale bigger by 10% (to 99%), then Cancel.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 1, 2, 2, 0, 2, 3])
    ready = [q for q in adapter.questions if q['question'].startswith('Ready to slice')]
    assert len(ready) == 3
    assert 'Scaled to 90% of the authored size.' in ready[1]['question']
    assert 'Scaled to 99% of the authored size.' in ready[2]['question']
    assert receipt['status'] == 'CANCELLED' and receipt['scale'] == 0.99
    assert env.starts == []


def test_scale_that_does_not_fit_the_bed_is_refused_and_nothing_is_scaled(env, monkeypatch):
    from print_handy.core import orca_adapter
    real = orca_adapter.orca_plate_capacity
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, **kw: 0 if float(kw.get('scale') or 1.0) > 1.0 else real(path, st))
    # Scale bigger by 10% is refused; the repeated question is answered with Cancel.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 0, 2, 3])
    assert any('110% does not fit' in text and 'stays at 100%' in text for text in adapter.sent)
    assert receipt['status'] == 'CANCELLED' and 'scale' not in receipt
    assert env.starts == [] and env.sliced == []


def _capacity_up_to(limit):
    return lambda path, st, **kw: 1 if float(kw.get('scale') or 1.0) <= limit else 0


def test_scale_past_the_bed_offers_the_biggest_size_that_fits_and_scales_to_it(env, monkeypatch):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', _capacity_up_to(1.04))
    # Scale bigger by 10% does not fit; take the offered biggest fit (104%),
    # then Slice and print now on the repeated question.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 0, 2, 0, 0])
    offer = [q for q in adapter.questions if 'biggest size that fits' in q['question']]
    assert offer and '110% does not fit' in offer[0]['question']
    assert offer[0]['choices'] == ['Scale to 104%', 'Keep 100%', 'Cancel scaling']
    ready = [q for q in adapter.questions if q['question'].startswith('Ready to slice')]
    assert 'Scaled to 104% of the authored size.' in ready[-1]['question']
    assert receipt['status'] == 'STARTED' and receipt['scale'] == 1.04
    job = json.loads(Path(receipt['bed_clear_approval']['job_json']).read_text())
    assert job['scale'] == 1.04
    assert len(env.starts) == 1


def test_scale_fit_search_probe_failure_names_the_slicer_failure(env, monkeypatch):
    """When the biggest-fit search cannot run its probes, the operator is
    told the slicer check failed (#1151): the direct probe of the requested
    size ran and refused it, but every probe inside the search raises, so
    no biggest fitting size is offered or implied either way."""
    from print_handy.core import orca_adapter

    def capacity(path, st, **kw):
        scale = float(kw.get('scale') or 1.0)
        if scale == 1.1:  # the requested size itself: probed, does not fit
            return 0
        if 1.0 < scale < 1.1:  # every probe inside the biggest-fit search fails
            raise RuntimeError('Orca fit probe failed')
        return 1

    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', capacity)
    # Scale bigger by 10%; the repeated Ready question is answered with Cancel.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 0, 2, 3])
    assert any('could not work out the biggest size that fits because the slicer check failed' in text
               and 'stays at 100%' in text for text in adapter.sent)
    assert not any('biggest size that fits is' in q['question'] for q in adapter.questions)
    assert receipt['status'] == 'CANCELLED' and 'scale' not in receipt
    assert env.starts == [] and env.sliced == []


def test_declining_the_biggest_fit_offer_keeps_the_current_size(env, monkeypatch):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', _capacity_up_to(1.04))
    # Scale bigger by 10% does not fit; keep 100% at the offer, then Cancel.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 0, 2, 1, 3])
    offer = [q for q in adapter.questions if 'biggest size that fits' in q['question']]
    assert offer and offer[0]['choices'][0] == 'Scale to 104%'
    assert receipt['status'] == 'CANCELLED' and 'scale' not in receipt
    assert env.starts == [] and env.sliced == []


def test_a_failed_biggest_fit_search_is_reported_not_called_a_no_fit(env, monkeypatch):
    from print_handy.core import orca_adapter

    def capacity(path, st, **kw):
        scale = float(kw.get('scale') or 1.0)
        if abs(scale - 1.1) < 1e-9:
            return 0  # the asked-for 110% is refused normally
        if abs(scale - 1.0) < 1e-9:
            return 1  # the current size fits; only the search probes fail
        raise RuntimeError('orca aborted')  # every search probe fails

    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', capacity)
    # Scale bigger by 10% is refused and the search fails; Cancel at the repeated question.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 0, 2, 3])
    assert any('110% does not fit' in text and 'stays at 100%' in text
               and 'could not work out the biggest size that fits' in text for text in adapter.sent)
    assert not [q for q in adapter.questions if 'biggest size that fits' in q['question']]
    assert receipt['status'] == 'CANCELLED' and 'scale' not in receipt
    assert env.starts == [] and env.sliced == []


def test_scale_prompts_can_be_backed_out_without_changing_anything(env):
    # Scale the model, back out of the amount question, back out of the
    # direction question on a second try, then Cancel the print request.
    adapter, result, receipt = run_flow(env, [2, 0, 2, 0, 3, 2, 2, 3])
    ready = [q for q in adapter.questions if q['question'].startswith('Ready to slice')]
    assert len(ready) == 3
    assert not any('Scaled to' in q['question'] for q in ready)
    assert receipt['status'] == 'CANCELLED' and 'scale' not in receipt
    assert env.starts == []


def test_scale_typed_replies_resolve_direction_and_percent():
    assert intake_fit_flow._scale_direction_reply('bigger') == 0
    assert intake_fit_flow._scale_direction_reply('make it smaller') == 1
    assert intake_fit_flow._scale_direction_reply('cancel') == 2
    assert intake_fit_flow._scale_direction_reply('whatever') is None
    assert intake_fit_flow._scale_percent_reply('1') == 0
    assert intake_fit_flow._scale_percent_reply('5%') == 1
    assert intake_fit_flow._scale_percent_reply('10') == 2
    assert intake_fit_flow._scale_percent_reply('back') == 3
    assert intake_fit_flow._scale_percent_reply('7') is None
    assert intake_fit_flow._scale_fit_offer_reply('scale to the biggest') == 0
    assert intake_fit_flow._scale_fit_offer_reply('yes') == 0
    assert intake_fit_flow._scale_fit_offer_reply('keep 100%') == 1
    assert intake_fit_flow._scale_fit_offer_reply('no') == 1
    assert intake_fit_flow._scale_fit_offer_reply('do not scale') == 1
    assert intake_fit_flow._scale_fit_offer_reply("don't scale") == 1
    assert intake_fit_flow._scale_fit_offer_reply('no, keep the current scale') == 1
    assert intake_fit_flow._scale_fit_offer_reply('cancel') == 2
    assert intake_fit_flow._scale_fit_offer_reply('whatever') is None


def test_expired_slice_confirmation_discards_the_background_slice(env):
    """P2-23: the background slice starts while the slice confirmation is on
    screen; when that question expires the intake has failed, and the slice
    must be discarded with it — not left on disk for a later flow to find."""
    class ExpiringAdapter(Adapter):
        async def send_clarify(self, **kw):
            if kw['question'].startswith('Ready to slice'):
                return S(success=True)  # never resolved: the question expires
            return await super().send_clarify(**kw)

    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='m1',
              text='https://www.printables.com/model/1-ghost')
    adapter = ExpiringAdapter([2, 0, 1])  # color answers, then Cancel on the Resume prompt
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert result['action'] == 'skip'
    assert env.starts == [] and env.sliced == []
    assert not any(env.root.parent.glob('archive/*/sliced/*.gcode'))


def test_failed_intake_discards_the_background_slice(env, monkeypatch):
    """P2-23: a generic intake failure after the background slice ran (here:
    the sliced file has no job record) discards the slice too, exactly as the
    operator-cancelled path already did. A start that raises is not such a
    failure: the printer may have the file (#2230,
    test_start_job_states_2230.py)."""
    monkeypatch.setattr(external('discord_print_summary'), 'find_job', lambda gcode: (None, None))
    adapter, result, receipt = run_flow(env, [2, 0, 0])
    assert result == {'action': 'skip', 'reason': 'source-first intake failed closed'}
    assert receipt['status'] == 'FAILED'
    assert env.starts == [] and env.sliced == []
    assert not any(env.root.parent.glob('archive/*/sliced/*.gcode'))


def test_stop_during_the_background_slice_wait_cancels_the_intake(env, monkeypatch):
    """P2-58: while the intake waits for a still-running background slice,
    the wait carries the Stop flow — pressing Stop cancels the intake
    instead of being swallowed by take()'s absorbed cancellation."""
    import time as _time

    def slow_slice(job_path, recipe_sha256=None):
        _time.sleep(1.0)
        gcode = Path(job_path).parent / 'sliced' / 'plate_1.gcode'
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text('G1 X1\n')
        return [gcode]

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', slow_slice)

    class StopAdapter:
        """No picks/clicks attributes: _with_stop must run its real flow."""

        def __init__(self, picks):
            self._picks = iter(picks)
            self.questions = []
            self.sent = []

        async def send_clarify(self, **kw):
            self.questions.append(kw)
            import tools.clarify_gateway as cm
            if list(kw.get('choices') or []) == [prepared_intake.STOP_LABEL]:
                answer = (prepared_intake.STOP_LABEL
                          if kw['question'].startswith('Waiting for the background slice')
                          else cm.CANCELLED)
            else:
                answer = kw['choices'][next(self._picks)]
            cm.resolve_gateway_clarify(kw['clarify_id'], answer)
            return S(success=True)

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            self.sent.append(content)
            return S(success=True)

    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='m-stop58', text='https://www.printables.com/model/1-ghost')
    adapter = StopAdapter([2, 0, 0])
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=5))
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    # Stop the intake during the background-slice wait after clearance's Stop prompt.
    assert any(q['question'].startswith('Checking support clearance.') for q in adapter.questions)
    assert any(q['question'].startswith('Waiting for the background slice') for q in adapter.questions)
    assert result == {'action': 'skip', 'reason': 'cancelled by operator'}
    assert receipt['status'] == 'CANCELLED'
    assert env.starts == []


def test_direct_link_failure_posts_the_known_cause(env, monkeypatch):
    """P2-270: a direct-link failure the diagnostics allowlist recognises
    (here HTTP 404) must post the known-cause wording (#683), not the older
    branch that shadowed it and repeated the raw error text only."""
    def refused(url):
        raise jobs_sources.DirectLinkError(
            'The host for that link answered with HTTP 404, so the file was '
            'not downloaded. Check the link is public and the file is still '
            'there, then send it again.')

    setattr_bound(monkeypatch, jobs_sources, 'inventory_for_url', refused)
    adapter, result, receipt = run_flow(env, [])
    assert result == {'action': 'skip', 'reason': 'source-first intake failed closed'}
    assert receipt['status'] == 'FAILED'
    post = adapter.sent[-1]
    assert 'answered with HTTP 404' in post
    assert 'Nothing was downloaded or sliced.' in post  # the known-cause post's framing
    assert 'PH_' in post  # the classified marker only known_post/plain_post posts carry


def test_expired_question_offers_one_resume_and_keeps_the_saved_intake(env):
    # A's held question expires while B is printing in this channel. The
    # recovery prompt must identify only A and leave B's active stage alone.
    from print_handy.core import running_jobs
    job_b = {'title': 'Active Job B', 'stage': 'uploading', 'timer': 'B-stage-timer'}
    adapter = Adapter([0, 1, 0, 0, 3])
    adapter.expire_once = True
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='m1',
              text='https://www.printables.com/model/1-ghost')
    original_lookup = running_jobs.lookup_for_source
    try:
        running_jobs.lookup_for_source = lambda source: job_b
        result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    finally:
        running_jobs.lookup_for_source = original_lookup
    questions = adapter.questions
    resume = next(q for q in questions if 'expired' in q['question'].lower())
    assert resume['choices'] == ['Resume', 'Cancel']
    assert 'Ghost' in resume['question']
    assert any('color' in q['question'].lower() for q in questions)
    assert result['action'] == 'skip'
    assert env.sliced == [] and env.starts == []
    assert any('Nothing was sliced' in line for line in adapter.sent)
    assert job_b == {'title': 'Active Job B', 'stage': 'uploading', 'timer': 'B-stage-timer'}
    assert not any('Active Job B' in q['question'] for q in questions)


@pytest.mark.parametrize('resume_outcome', ['expired', 'cancelled'])
def test_unanswered_or_cancelled_resume_closes_the_intake(env, monkeypatch, resume_outcome):
    calls = []

    async def expire_then_close(*args, **kwargs):
        calls.append(args[3])
        if len(calls) == 1 or resume_outcome == 'expired':
            raise prepared_intake.IntakeExpired('no answer')
        raise prepared_intake.IntakeCancelled('cancelled')

    setattr_bound(monkeypatch, intake_questions, '_ask', expire_then_close)
    adapter, result, receipt = run_flow(env, [])
    assert len(calls) == 2 and 'expired' in calls[1].lower()
    assert receipt['status'] == ('FAILED' if resume_outcome == 'expired' else 'CANCELLED')
    assert receipt['sliced'] is False and receipt['uploaded'] is False and receipt['started'] is False
    assert env.sliced == [] and env.starts == []
    assert result == {'action': 'skip', 'reason': 'resume cancelled or expired'}
    assert adapter.sent[-1] == 'Ghost Stand: intake closed. Nothing was sliced, uploaded or started.'


def test_resume_continues_the_saved_intake_instead_of_stopping_at_the_marker(env):
    # First color question expires. Resume must ask the next saved question
    # (the color choice), not stop after the action marker.
    # Picks: Resume, Change colors (#1473), two part colors, then cancel the print request.
    adapter = Adapter([0, 1, 0, 0, 3])
    adapter.expire_once = True
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='m1',
              text='https://www.printables.com/model/1-ghost')
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    questions = [q['question'] for q in adapter.questions]
    assert any('expired' in q.lower() for q in questions)
    assert any('color' in q.lower() for q in questions), questions
    assert result['action'] == 'skip'
    assert env.starts == [] and env.sliced == []


def test_changed_gcode_after_slice_is_refused_by_existing_gate(env, monkeypatch):
    real_slice = jobs_slice.slice_job

    def tamper(job_path, **kwargs):
        out = real_slice(job_path, **kwargs)
        starts_target = Path(out[0])
        # change the bytes after the sha is taken by prepare_link? simulate via start wrapper below
        return out
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', tamper)
    original = print_next.start

    async def tampered(target):
        Path(target['gcode']).write_text('; tampered\n')
        return await original(target)
    monkeypatch.setattr(print_next, 'start', tampered)
    adapter, result, receipt = run_flow(env, [2, 0, 0])
    assert receipt['status'] == 'START_REFUSED' and receipt['started'] is False
    assert any(m.startswith("Didn't start:") for m in adapter.sent)


def test_failed_slice_retry_needs_fresh_approval_and_start_button(env, monkeypatch):
    real_slice = jobs_slice.slice_job
    calls = []

    def fail_once(job_path, *args, **kwargs):
        calls.append(str(job_path))
        if len(calls) == 1:
            raise RuntimeError('synthetic slice failure')
        return real_slice(job_path, *args, **kwargs)

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fail_once)
    adapter, result, receipt = run_flow(env, [2, 0, 0, 0, 0], mid='retry-approved')

    retry = [q for q in adapter.questions if q['choices'][0] == 'Retry slice once (no print)']
    # #1443: after the retry the fresh start button sits on the slice-only delivery menu.
    from print_handy.core import delivery
    starts = [q for q in adapter.questions
              if q['choices'] == [print_next.START_LABEL, 'Send the files here', delivery.DONE_LABEL]]
    assert len(calls) == 2 and len(retry) == 1 and len(starts) == 1
    assert receipt['slice_attempt'] == receipt['slice_approval']['attempt'] == 2
    assert receipt['status'] == 'STARTED' and receipt['started'] is True
    assert len(env.starts) == 1
    assert receipt['bed_clear_approval']['gcode'] == env.starts[0]['gcode']


def test_cancelled_slice_retry_cannot_be_replayed(env, monkeypatch):
    calls = []

    def always_fail(job_path, *args, **kwargs):
        calls.append(str(job_path))
        raise RuntimeError('synthetic slice failure')

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', always_fail)
    adapter, _result, receipt = run_flow(env, [2, 0, 0, 1], mid='retry-cancelled')
    assert len(calls) == 1 and env.starts == []
    assert receipt['status'] == 'CANCELLED' and receipt['sliced'] is False
    assert 'slice_approval' not in receipt

    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='retry-cancelled', text='https://www.printables.com/model/1-ghost')
    result = asyncio.run(prepared_intake.prepare_link(event, Adapter([]), state(), env.root, timeout=1))
    assert result['reason'] == 'duplicate model-link event'
    assert len(calls) == 1 and env.starts == []


REAL_AWAITING = ('START REQUEST ACCEPTED {"file": "ghost_plate_1_abc.gcode", "printing_confirmed": false}\n'
                 'START SUBMITTED; AWAITING CONFIRMATION {"started": false, "accepted": true, "phase": "preparing", '
                 '"file": "ghost_plate_1_abc.gcode", "message": "submitted, awaiting confirmation"}')


async def _test_unknown_start(target, env):
    env.starts.append(target)
    return True, 'MAPPED START READBACK {"phase":"preparing_or_unresolved","outcome":"unknown","file":"ghost.gcode"}'


def test_uncertain_subprocess_exit_is_not_a_refusal(env, monkeypatch):
    async def start(target):
        env.starts.append(target)
        return False, 'UNCERTAIN: print-now timed out. The plate may already have started. Not retrying.'
    monkeypatch.setattr(print_next, 'start', start)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='uncertain-process')
    assert receipt['status'] == 'START_PENDING'
    assert receipt['started'] is None


def test_uncertain_submission_is_not_a_started_print_or_refusal(env, monkeypatch):
    async def start(target):
        return await _test_unknown_start(target, env)
    monkeypatch.setattr(print_next, 'start', start)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='uncertain-submission')
    assert receipt['status'] == 'START_PENDING'
    assert receipt['started'] is None
    assert len(env.starts) == 1
    assert 'has not confirmed it yet' in adapter.sent[-1]
    assert 'Do not send it again' in adapter.sent[-1]
    assert "Didn't start" not in adapter.sent[-1]


# Representative tails of a start request whose response was lost, one per adapter
# family's transport. The 2026-10-30 AD5X incident (Moonraker SET_ZCOLOR held open
# through warmup) was reported as "Didn't start" while the printer began printing.
LOST_START_TAILS = {
    'moonraker (klipper, flashforge zmod, creality, elegoo, qidi, sovol, anycubic)':
        'Traceback (most recent call last):\n  File "/app/print_handy/core/model_job.py", line 5936, '
        'in print_mapped_native\nTimeoutError: timed out',
    'prusa (PrusaLink)': "requests.exceptions.ReadTimeout: HTTPConnectionPool(host='prusa', port=80): Read timed out.",
    'octoprint': 'urllib.error.URLError: <urlopen error timed out>',
    'bambulab (MQTT)': 'TimeoutError: print command publish was not acknowledged',
    'elegoo_sdcp': 'TimeoutError: SDCP start acknowledgement not received within 15 s',
    'flashforge_stock (HTTP)': 'socket.timeout: timed out',
    'sovol_marlin (serial)': 'serial.serialutil.SerialTimeoutException: Write timeout',
}


@pytest.mark.parametrize('family', sorted(LOST_START_TAILS))
def test_lost_start_response_is_pending_for_every_printer_family(env, monkeypatch, family):
    async def start(target):
        env.starts.append(target)
        return False, LOST_START_TAILS[family]
    monkeypatch.setattr(print_next, 'start', start)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='lost-' + family.split()[0])
    assert receipt['status'] == 'START_PENDING' and receipt['started'] is None
    assert len(env.starts) == 1  # never resubmitted
    assert "Didn't start" not in adapter.sent[-1]
    assert 'Do not send it again' in adapter.sent[-1]


def test_explicit_preupload_refusal_is_still_a_refusal(env, monkeypatch):
    async def start(target):
        env.starts.append(target)
        return False, 'REFUSED: idle guard failed: print.state is printing. Nothing uploaded or started.'
    monkeypatch.setattr(print_next, 'start', start)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='explicit-refusal')
    assert receipt['status'] == 'START_REFUSED' and receipt['started'] is False


def test_failed_upload_post_names_the_upload_stage_and_unknown_state(env, monkeypatch):
    # #817: the production flow, not just plain_start_failure, must not say "probably still heating".
    async def start(target):
        env.starts.append(target)
        return False, 'The file could not be uploaded to the printer, so nothing started. Detail: boom'
    monkeypatch.setattr(print_next, 'start', start)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='upload-failure')
    final = adapter.sent[-1]
    assert receipt['status'] == 'START_PENDING'
    assert 'Stage: upload.' in final and 'may already have the file' in final
    assert 'probably still heating' not in final
    assert receipt['failure']['stage'] == 'upload' and receipt['failure']['submitted'] == 'unknown'


def test_unconfirmed_start_post_names_the_launch_stage(env, monkeypatch):
    async def start(target):
        return False, 'UNCERTAIN: print-now timed out. The plate may already have started. Not retrying.'
    monkeypatch.setattr(print_next, 'start', start)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='launch-unknown')
    assert 'has not confirmed it yet' in adapter.sent[-1]
    assert receipt['failure']['stage'] == 'launch' and receipt['failure']['submitted'] == 'unknown'


@pytest.mark.parametrize('outcome', ['confirmed', 'unreachable', 'stop'])
def test_discord_launch_edits_one_stop_message_through_terminal_result(env, monkeypatch, outcome):
    from print_handy.core import prompts

    class FakeDiscord(Adapter):
        def __init__(self):
            self.answers = iter([2, 0, 0])
            self.sent, self.log, self.questions = [], [], []

        async def send_clarify(self, **kw):
            self.questions.append(kw)
            prompts.resolve_gateway_clarify(kw['clarify_id'], kw['choices'][next(self.answers)])
            return S(success=True)

    launch_messages = []
    phase_seen = asyncio.Event()

    class Message:
        def __init__(self, text, cid):
            self.id = '42'
            self.cid = cid
            self.edits = [text]
            self.changed = asyncio.Event()

        async def edit(self, *, content=None, **kw):
            if content is not None:
                self.edits.append(content)
                self.changed.set()
                if 'Printer is preparing the print…' in content:
                    phase_seen.set()

    async def stop_sender(_source, text, cid):
        msg = Message(text, cid)
        if text.startswith('Preparing to start'):
            launch_messages.append(msg)
        return msg

    async def start(target):
        env.starts.append(target)
        if outcome == 'unreachable':
            return False, 'REFUSED: printer is offline/unreachable. Nothing uploaded or started.'
        msg, = launch_messages
        path = Path(target['gcode']).parents[1] / 'JOB.json'
        for stage, label in [('upload_begin', 'Uploading to the printer…'),
                             ('upload_verified', 'Upload verified; waiting for the printer to respond…'),
                             ('start_submitted', 'Waiting for the printer to confirm the start…'),
                             ('preparation_seen', 'Printer is preparing the print…')]:
            jobs_store._timing(path, stage)
            while not msg.edits[-1].startswith(label):
                msg.changed.clear()
                await asyncio.wait_for(msg.changed.wait(), 3)
        if outcome == 'stop':
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return False, 'UNCERTAIN: Stop was requested after launch. Check the printer before retrying.'
        return True, 'START READBACK {"phase":"executing","outcome":"printing","started":true}'

    monkeypatch.setattr(print_next, 'start', start)
    monkeypatch.setattr(prepared_intake, 'STOP_SENDER', stop_sender)
    # Another test may have loaded the Discord handlers, which install their
    # Retry editor module-wide; this test covers the prompt without one.
    monkeypatch.setattr(prepared_intake, 'REFUSAL_EDITOR', None)
    monkeypatch.setattr(prepared_intake, 'STEP_PROGRESS_TICK_S', 0.01)
    adapter = FakeDiscord()
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='dis-stage',
              text='https://www.printables.com/model/1-ghost')

    async def run():
        flow = asyncio.create_task(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=3))
        if outcome == 'stop':
            await asyncio.wait_for(phase_seen.wait(), 5)
            prompts.resolve_gateway_clarify(launch_messages[0].cid, prepared_intake.STOP_LABEL)
        await asyncio.wait_for(flow, 6)
        msg, = launch_messages
        count = len(msg.edits)
        await asyncio.sleep(0.05)
        assert len(msg.edits) == count

    asyncio.run(run())
    msg, = launch_messages
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert len(env.starts) == 1
    assert not any(text.startswith('Print started') for text in adapter.sent)
    if outcome == 'confirmed':
        assert receipt['status'] == 'STARTED'
        assert msg.edits[-1].startswith('Print started')
        assert sum(text.startswith('Print started') for text in msg.edits) == 1
    elif outcome == 'unreachable':
        assert receipt['status'] == 'START_REFUSED'
        # No Retry editor in this test, so the edited prompt has no button and says how to retry.
        assert 'printer is unreachable' in msg.edits[-1] and 'press Retry' not in msg.edits[-1]
        assert 'send the model link or file again to retry' in msg.edits[-1]
        assert not any('Uploading to' in text for text in msg.edits)
    else:
        assert receipt['status'] == 'START_UNCERTAIN' and receipt['started'] is None
        assert msg.edits[-1].startswith('UNCERTAIN:')


def test_named_conflict_reports_exact_next_action_without_ai(env, monkeypatch):
    from print_handy.core import ai_fix, slice_failure, worker_errors

    def conflict(*args, **kwargs):
        error = slice_failure.SliceFailure('private engine log', kind='conflict', slicer='OrcaSlicer',
                                           conflict_objects=('BLACK BODY', 'BRONZE DETAILS', '<@123>', '/tmp/private'))
        raise worker_errors.decode(json.loads(json.dumps(worker_errors.encode(error))))

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', conflict)
    monkeypatch.setattr(ai_fix, 'intake_fix_offered', lambda: True)
    adapter, _, receipt = run_flow(env, [2, 0, 0])
    assert receipt['status'] == 'SLICE_FAILED' and not env.starts
    cause, action = receipt['failure']['cause'], receipt['failure']['recovery']
    assert cause == 'OrcaSlicer detected conflicting toolpaths on the plate: “BLACK BODY”, “BRONZE DETAILS”.'
    assert action == 'Separate or reposition the overlapping parts, then slice again.'
    post, = [text for text in adapter.sent if cause in text]
    assert action in post and 'nothing was uploaded or started' in post
    assert '<@123>' not in post and '/tmp/private' not in post and 'private engine log' not in post
    assert not any(ai_fix.FIX_LABEL in q['choices'] for q in adapter.questions)


def test_confirmed_refusal_post_names_the_launch_stage_in_the_flow(env, monkeypatch):
    async def start(target):
        env.starts.append(target)
        return False, 'REFUSED: idle guard failed: print.state is printing. Nothing uploaded or started.'
    monkeypatch.setattr(print_next, 'start', start)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='refusal-stage')
    posts = adapter.sent + [q['question'] for q in adapter.questions]
    assert any(m.startswith("Didn't start") for m in posts), posts
    assert receipt['failure']['stage'] == 'launch' and receipt['failure']['submitted'] == 'nothing'


def test_intake_recognizes_real_print_now_output():
    assert print_next.still_preparing(REAL_AWAITING)
    assert print_next.still_preparing('START ACCEPTED; PREPARATION STILL RUNNING {"started": false}')
    assert not print_next.still_preparing('START OK {"started": true}')
    assert print_next.started_file(REAL_AWAITING) == 'ghost_plate_1_abc.gcode'


def test_start_still_preparing_posts_one_waiting_status_without_roast_and_records_its_id(env, monkeypatch, tmp_path):
    """A warming start reports waiting, not printing. The listener edits that
    same message once the print starts; no roast is generated during warmup."""
    monkeypatch.setattr(print_next, 'START_MESSAGES', tmp_path / 'start_messages.json')
    mel = external('moonraker_event_listener')
    roast_calls = []

    def fake_roast(title, summary=''):
        roast_calls.append((title, summary))
        return 'Roast that must not appear yet'
    monkeypatch.setattr(mel, 'generate_roast', fake_roast)

    async def preparing(target):
        env.starts.append(target)
        return True, REAL_AWAITING
    monkeypatch.setattr(print_next, 'start', preparing)

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True, message_id=f'm{len(self.sent)}')
    monkeypatch.setattr(Adapter, 'send', send)
    adapter, result, receipt = run_flow(env, [2, 0, 0])
    assert receipt['status'] == 'STARTED' and len(env.starts) == 1
    starts = [m for m in adapter.sent if m.startswith('Start accepted, waiting for the printer:')]
    assert len(starts) == 1 and not any(m.startswith('Print started') for m in adapter.sent)
    assert 'Roast that must not appear yet' not in starts[0] and roast_calls == []
    assert print_next.take_start_message('ghost_plate_1_abc.gcode') == f'm{len(adapter.sent)}'


def test_start_already_printing_posts_no_roast_and_records_nothing(env, monkeypatch, tmp_path):
    """The one roast per print rides the completion post (#874), so an
    already-printing start posts its announcement without one."""
    monkeypatch.setattr(print_next, 'START_MESSAGES', tmp_path / 'start_messages.json')
    mel = external('moonraker_event_listener')
    roast_calls = []

    def fake_roast(title, summary=''):
        roast_calls.append((title, summary))
        return 'One roast for the Ghost Stand'
    monkeypatch.setattr(mel, 'generate_roast', fake_roast)

    async def printing(target):
        env.starts.append(target)
        return True, 'PRINT STARTED {"started": true, "file": "ghost_plate_1_abc.gcode"}'
    monkeypatch.setattr(print_next, 'start', printing)

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True, message_id=f'm{len(self.sent)}')
    monkeypatch.setattr(Adapter, 'send', send)
    adapter, result, receipt = run_flow(env, [2, 0, 0])
    assert receipt['status'] == 'STARTED' and len(env.starts) == 1
    starts = [m for m in adapter.sent if m.startswith('Print started')]
    assert len(starts) == 1 and "One roast for the Ghost Stand" not in starts[0]
    assert roast_calls == []
    assert print_next.take_start_message('ghost_plate_1_abc.gcode') is None


def test_warming_start_on_telegram_posts_no_roast_and_records_no_edit(env, monkeypatch, tmp_path):
    """P2-144: only Discord posts can be edited by the listener, so a warming
    Telegram start records no message id. It still carries no roast: the one
    roast per print rides the completion post (#874)."""
    monkeypatch.setattr(print_next, 'START_MESSAGES', tmp_path / 'start_messages.json')
    mel = external('moonraker_event_listener')
    roast_calls = []

    def fake_roast(title, summary=''):
        roast_calls.append((title, summary))
        return 'One roast for the Ghost Stand'
    monkeypatch.setattr(mel, 'generate_roast', fake_roast)

    async def preparing(target):
        env.starts.append(target)
        return True, REAL_AWAITING
    monkeypatch.setattr(print_next, 'start', preparing)

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return S(success=True, message_id=f'm{len(self.sent)}')
    monkeypatch.setattr(Adapter, 'send', send)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u',
                       platform=S(value='telegram')),
              message_id='m1', text='https://www.printables.com/model/1-ghost')
    adapter = Adapter([2, 0, 0])
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert receipt['status'] == 'STARTED' and len(env.starts) == 1
    starts = [m for m in adapter.sent if m.startswith('Start sent:')]
    assert len(starts) == 1 and "One roast for the Ghost Stand" not in starts[0]
    assert 'has not reported printing' in starts[0]
    assert not any(m.startswith('Print started') for m in adapter.sent)
    assert roast_calls == []
    assert print_next.take_start_message('ghost_plate_1_abc.gcode') is None


def test_warming_discord_start_without_remote_never_claims_printing(env, monkeypatch, tmp_path):
    monkeypatch.setattr(print_next, 'START_MESSAGES', tmp_path / 'start_messages.json')

    async def preparing(target):
        return True, REAL_AWAITING
    monkeypatch.setattr(print_next, 'start', preparing)
    monkeypatch.setattr(print_next, 'started_file', lambda _tail: None)
    adapter, _result, _receipt = run_flow(env, [2, 0, 0])
    assert any(m.startswith('Start sent:') and 'has not reported printing' in m for m in adapter.sent)
    assert not any(m.startswith('Print started') for m in adapter.sent)
    assert not print_next.START_MESSAGES.exists()


def test_start_refused_posts_no_roast(env, monkeypatch, tmp_path):
    """#374: refusals and failed starts never invoke the roast generator."""
    monkeypatch.setattr(print_next, 'START_MESSAGES', tmp_path / 'start_messages.json')
    mel = external('moonraker_event_listener')
    roast_calls = []

    def fake_roast(title, summary=''):
        roast_calls.append((title, summary))
        return 'Roast that must not appear'
    monkeypatch.setattr(mel, 'generate_roast', fake_roast)

    async def refused(target):
        env.starts.append(target)
        return False, 'REFUSED: printer is busy with another job. Nothing uploaded or started.'
    monkeypatch.setattr(print_next, 'start', refused)
    adapter, result, receipt = run_flow(env, [2, 0, 0])
    assert receipt['status'] == 'START_REFUSED' and receipt['started'] is False
    assert roast_calls == []
    assert not any('Roast that must not appear' in m for m in adapter.sent)


def _free_running_slice(env, monkeypatch, start_lines, hold):
    """Let the first slice run while the intake waits for it, as in production; ``hold`` keeps it running."""
    from print_handy.core import background_slice
    held_init = background_slice.BackgroundSlice.__init__

    def running_init(self):
        held_init(self)
        self.release.set()
    monkeypatch.setattr(background_slice.BackgroundSlice, '__init__', running_init)
    fake_slice = jobs_slice.slice_job

    def slice_job(*args, **kwargs):
        assert hold.wait(20), 'the intake never reached its slicing wait'
        result = fake_slice(*args, **kwargs)
        result[0].write_text(start_lines + result[0].read_text())
        return result
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', slice_job)


def test_preheat_offer_comes_with_the_slicing_wait_and_ready_shows_the_target_temperatures(env, monkeypatch):
    """2026-12-30: "Is the bed clear" stood above the color question, before anything was chosen.

    Exercise prepare_link, not just the offer helper. The scripted adapter does
    not send a heater command; the offer helper's separate tests cover its
    button, retirement, and handoff behavior with a fake Moonraker.
    """
    import threading
    hold = threading.Event()
    _free_running_slice(env, monkeypatch, 'M140 S60\nM104 T0 S140\nG28\nM109 S220\n', hold)
    started = []
    original_offer = prepared_intake._offer_preheat

    def track_offer(adapter, *args):
        started.append((len(adapter.questions), args[4].get('color_decisions')))
        hold.set()
        return original_offer(adapter, *args)

    monkeypatch.setattr(prepared_intake, '_offer_preheat', track_offer)
    adapter, _result, receipt = run_flow(env, [2, 0, 0], mid='preheat-timing')
    assert receipt['status'] == 'STARTED'
    questions = [q['question'] for q in adapter.questions]
    colors = [i for i, q in enumerate(questions) if 'color' in q.lower() and not q.startswith('Ready to slice')]
    ready = next(i for i, q in enumerate(questions) if q.startswith('Ready to slice'))
    # Exactly one offer, after every color answer and before the Ready question, with the colors known.
    (asked, decisions), = started
    assert colors and max(colors) < asked == ready
    assert decisions
    # The confirmation that starts the print names what it heats to, right above the bed-clear line.
    target = 'Target temperatures: nozzle 220 °C, bed 60 °C'
    assert questions[ready].endswith(f'\n{target}.\n{prepared_intake.BED_CLEAR_NOTE}')
    preparing = next(msg for msg in adapter.log if msg.startswith('Preparing to start'))
    assert target in preparing and '140' not in preparing


def test_preparation_metadata_mismatch_never_blocks_start(env, monkeypatch):
    """A Discord summary defect must not veto the exact already-approved print."""
    async def preparing(target):
        env.starts.append(target)
        return True, REAL_AWAITING
    monkeypatch.setattr(print_next, 'start', preparing)
    monkeypatch.setattr(prepared_intake.print_summary, 'format_preparation',
                        lambda *_args, **_kw: 'Print preparing: stale metadata unavailable')
    adapter, _result, receipt = run_flow(env, [2, 0, 0])
    assert receipt['status'] == 'STARTED' and len(env.starts) == 1
    assert any(msg.startswith('Preparing to start') and '#unknown' not in msg for msg in adapter.log)


def test_preparation_names_the_bound_plate_and_bed_temperature_source(env, monkeypatch):
    from print_handy.core import build_plate

    async def preparing(target):
        env.starts.append(target)
        return True, REAL_AWAITING

    monkeypatch.setattr(print_next, 'start', preparing)
    monkeypatch.setattr(build_plate, 'plate_for', lambda _pid: 'textured_pei')
    monkeypatch.setattr(prepared_intake.print_summary, 'find_job', lambda _path: (
        {'title': 'Test model', 'provenance': {'build_plate': 'cryogrip_glacier',
         'temperature_resolution': {'sources': {'bed': 'BIQU CryoGrip Pro Glacier plate'}}}}, {}))
    adapter, _result, receipt = run_flow(env, [2, 0, 0], mid='plate-source')
    assert receipt['status'] == 'STARTED' and len(env.starts) == 1
    prep = next(msg for msg in adapter.log if msg.startswith('Preparing to start'))
    assert 'Build plate: BIQU CryoGrip Pro Glacier' in prep
    assert 'Bed temperature source: BIQU CryoGrip Pro Glacier plate' in prep
    assert 'textured PEI' not in prep


def test_preparing_line_never_shows_the_jobs_first_number_as_this_starts(env, monkeypatch):
    """#1017: JOB.json keeps the job's FIRST print number, and this start mints
    its own at print-now. A job printed before is named as a reprint of its
    newest earlier print (from the launch registry); a fresh job shows none."""
    from print_handy.runtime import print_control

    async def preparing(target):
        env.starts.append(target)
        return True, REAL_AWAITING
    monkeypatch.setattr(print_next, 'start', preparing)
    monkeypatch.setattr(print_control, 'latest_number_for_job', lambda _path: 7)
    adapter, _result, receipt = run_flow(env, [2, 0, 0], mid='again')
    assert receipt['status'] == 'STARTED'
    prep = [msg for msg in adapter.log if msg.startswith('Preparing to start')]
    assert prep and 'A reprint of print #7; it gets its own new print number' in prep[0]
    assert 'Print #7' not in prep[0]


def test_preparing_line_for_a_fresh_job_names_no_number(env, monkeypatch):
    from print_handy.runtime import print_control

    async def preparing(target):
        env.starts.append(target)
        return True, REAL_AWAITING
    monkeypatch.setattr(print_next, 'start', preparing)
    monkeypatch.setattr(print_control, 'latest_number_for_job', lambda _path: None)
    adapter, _result, _receipt = run_flow(env, [2, 0, 0], mid='fresh')
    prep = [msg for msg in adapter.log if msg.startswith('Preparing to start')]
    assert prep and '#' not in prep[0].splitlines()[0]


def test_a_cancel_typed_just_before_the_start_step_never_starts(env, monkeypatch):
    """A cancel typed after slicing, while the start message is still being
    built, was answered "Nothing was uploaded or started": nothing may start."""
    from print_handy.core import running_jobs
    from print_handy.runtime import print_control

    def cancel_now(_path):
        jobs = [job for group in running_jobs._JOBS.values() for job in group]
        assert len(jobs) == 1 and jobs[0].cancellable
        jobs[0].request_cancel()
        return None
    monkeypatch.setattr(print_control, 'latest_number_for_job', cancel_now)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='late-cancel')
    assert env.starts == []
    assert result == {'action': 'skip', 'reason': 'cancelled by operator'}
    assert receipt['status'] == 'CANCELLED'
    assert receipt['uploaded'] is False and receipt['started'] is False
    assert any('Nothing was' in text and 'uploaded or started' in text for text in adapter.sent)


def test_duplicate_event_does_not_start_twice(env):
    run_flow(env, [2, 0, 0], mid='dup')
    adapter = Adapter([])
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='dup',
              text='https://www.printables.com/model/1-ghost')
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert result['reason'] == 'duplicate model-link event' and len(env.starts) == 1


def test_message_identity_is_a_sha256_not_the_raw_discord_snowflake(env, monkeypatch):
    """A Discord snowflake stays event metadata, never a --intake-id value."""
    mid = '1000000000000000001'
    expected = jobs_store.intake_id_from_message(
        S(chat_id='c1', thread_id=None), mid)
    assert len(expected) == 64 and expected == expected.lower()
    assert expected != mid
    monkeypatch.setattr(jobs_sources, 'printables_inventory', lambda url: {
        'site': 'printables', 'slug': 'identity', 'title': 'Identity',
        'sources': [{'name': 'identity.3mf', 'instance_id': 1}]})
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id=mid, text='https://www.printables.com/model/1-identity')
    result = asyncio.run(prepared_intake.prepare_link(event, Adapter([2, 0, 1]), state(), env.root, timeout=1))
    assert result['action'] == 'skip'
    receipt = json.loads((env.root / f'{expected}.json').read_text())
    assert receipt['intake_id'] == expected
    assert receipt['intake_id'] != mid


# ---- Phase 1.7: concise AD5X preview before color selection (offline, display only) ----
AD5X_ROW = {'name': 'ghost.3mf', 'instance_id': 1, 'site_printer': 'Flashforge Adventurer 5X', 'plates': [
    {'name': 'p1', 'prediction_s': 3600, 'weight_g': 12.4}, {'name': 'p2', 'prediction_s': 1800, 'weight_g': 7.2}]}


def run_preview(env, monkeypatch, summary, row, picks=(3,), send_fails=False):
    monkeypatch.setattr(jobs_sources, 'printables_inventory', lambda url: {
        'site': 'printables', 'slug': 'ghost', 'title': 'Ghost Stand', 'summary': summary, 'sources': [row]})
    log = []

    class Ordered(Adapter):
        async def send_clarify(self, **kw):
            log.append(('ask', kw['question']))
            return await super().send_clarify(**kw)

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            log.append(('send', content))
            if send_fails and content.startswith('That looks like'):
                raise RuntimeError('discord down')
            return await super().send(chat_id, content, reply_to, metadata)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='pv1',
              text='https://www.printables.com/model/1-ghost')
    adapter = Ordered([1, 0, *picks])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    return log, adapter


def test_intake_spool_projection_uses_total_once_for_a_single_color_job():
    job = {'color_decisions': {'mode': 'single_color', 'selection':
           {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10}}}
    manifest = {'filament_stats': {'total_g': 18.5, 'extruders': {1: {'g': 11}, 2: {'g': 7.5}}}}
    assert jobs_prompts.intake_spool_projection(job, {10: 250}, manifest) == [{
        'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10,
        'estimated_used_g': 18.5, 'remaining_g': 250.0, 'projected_remaining_g': 231.5}]


def test_intake_spool_projection_groups_multicolor_choices_by_spool():
    white = {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10}
    black = {'slot': 3, 'color': 'black', 'material': 'PLA', 'spoolman_id': 12}
    job = {'color_decisions': {'mode': 'per_part', 'choices': {
        'part:1': white, 'filament:1': white, 'filament:2': black}}}
    manifest = {'filament_stats': {'total_g': 13, 'extruders': {1: {'g': 5}, 2: {'g': 8}}}}
    assert jobs_prompts.intake_spool_projection(job, {10: 50, 12: 30}, manifest) == [
        {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10,
         'estimated_used_g': 5.0, 'remaining_g': 50.0, 'projected_remaining_g': 45.0},
        {'slot': 3, 'color': 'black', 'material': 'PLA', 'spoolman_id': 12,
         'estimated_used_g': 8.0, 'remaining_g': 30.0, 'projected_remaining_g': 22.0}]


def test_intake_spool_projection_scales_by_copies_and_flags_shortfall():
    job = {'color_decisions': {'mode': 'single_color', 'selection':
           {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10}}}
    manifest = {'filament_stats': {'total_g': 40}}
    rows = jobs_prompts.intake_spool_projection(job, {10: 100}, manifest, copies=3)
    assert rows[0]['estimated_used_g'] == 120.0 and rows[0]['projected_remaining_g'] == -20.0
    assert jobs_prompts.format_spool_projection(rows) == (
        'Slot 1 white PLA: needs about 120 g; spool has 100 g, short by about 20 g.')


def test_intake_spool_weights_prefers_spoolman_then_slot_record_never_guesses():
    st = {'filament_slots': {'1': {'spoolman_id': 10, 'remaining_grams': 500},
                        '3': {'spoolman_id': 12}}}
    assert jobs_prompts.intake_spool_weights(st, [10, 12]) == {10: 500.0}
    assert jobs_prompts.intake_spool_weights(st, [10, 12], lambda sid: {'remaining_weight': 321.5}) == {
        10: 321.5, 12: 321.5}

    def down(sid):
        raise OSError('spoolman down')
    fallback = jobs_prompts.intake_spool_weights(st, [10, 12], down)
    assert fallback == {10: 500.0}
    # The fallback must carry the failure with it (#839 Codex): production
    # intake_spool_weights never raises, so a caller that only sees the
    # weights cannot tell a live check from the cached slot record.
    assert fallback.fetch_failed is True
    assert jobs_prompts.intake_spool_weights(
        st, [10], lambda sid: {'remaining_weight': 321.5}).fetch_failed is False
    assert jobs_prompts.intake_spool_weights(st, [10]).fetch_failed is False
    rows = jobs_prompts.intake_spool_projection(
        {'color_decisions': {'mode': 'single_color', 'selection': {'slot': 3, 'color': 'black',
                                                                    'material': 'PLA', 'spoolman_id': 12}}},
        {}, {'filament_stats': {'total_g': 9}})
    assert jobs_prompts.format_spool_projection(rows) == 'Slot 3 black PLA: needs about 9 g; spool weight unknown.'


def test_color_save_prompt_shows_spool_projection_and_estimate_before_print_choice(env, monkeypatch):
    from print_handy.core import source_colors
    real = source_colors.inventory
    monkeypatch.setattr(source_colors, 'inventory',
                        lambda path: {**real(path), 'filament_stats': {'total_g': 25, 'total_m': 8, 'extruders': {}}})
    st = state()
    st['filament_slots']['1']['remaining_grams'] = 200
    adapter = Adapter([2, 0, 3])  # one color, slot 1, cancel the print request
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='spool1',
              text='https://www.printables.com/model/1-ghost')
    asyncio.run(prepared_intake.prepare_link(event, adapter, st, env.root, timeout=1))
    saved = [q['question'] for q in adapter.questions if q['choices'] and q['choices'][0].startswith('Slice and print')]
    assert len(saved) == 1
    assert saved[0].startswith('Ready to slice · Final print color: White PLA (slot 1)')
    assert 'Slot 1 white PLA: needs about 25 g; spool has 200 g, about 175 g left after.' in saved[0]
    assert 'AD5X' not in saved[0]
    assert env.starts == []


def test_preview_precedes_first_color_prompt_with_validated_estimate(env, monkeypatch):
    log, adapter = run_preview(env, monkeypatch, 'A sturdy stand for a ghost figure. Print upright. https://x.io/a.3mf', AD5X_ROW)
    assert 'estimated print time about 1h 30m' in log[0][1]
    assert '1h 35m total' in log[0][1]
    assert '20 g of filament before color selection.' in log[0][1]
    assert [k for k, _ in log].index('ask') > 0
    assert 'http' not in log[0][1] and '.3mf' not in log[0][1]
    assert sum(1 for k, t in log if k == 'send' and t.startswith('That looks like')) == 1
    assert env.sliced == [] and env.starts == []  # preview never slices, uploads or starts


@pytest.mark.parametrize('extra', [
    {}, {'site_printer': 'Bambu X1C'},
    {'plates': [{'prediction_s': 3600, 'weight_g': None}]},
    {'plates': [{'prediction_s': 'soon', 'weight_g': 5}]},
    {'plates': [{'prediction_s': 3600, 'weight_g': 5}, {'prediction_s': 60}]},
    {'plates': [{'prediction_s': True, 'weight_g': 5}]},
])
def test_preview_omits_estimate_when_incomplete_but_keeps_description(env, monkeypatch, extra):
    row = {**AD5X_ROW, **extra}
    if extra == {}:
        row = {'name': 'ghost.3mf', 'instance_id': 1}
    log, _ = run_preview(env, monkeypatch, 'A sturdy stand.', row)
    tail = ('Model page estimate: about 1h 30m and 20 g of filament over 2 plates.' if extra.get('site_printer')
            else 'The model page gives no time or filament estimate; I will report both after slicing.')
    assert log[0] == ('send', 'That looks like Ghost Stand, A sturdy stand. I will use the selected file: ghost. ' + tail)


def test_preview_of_an_uploaded_file_mentions_no_model_page():
    """Nov 2026 channel: an uploaded file said "The model page gives no time or
    filament estimate"; an upload has no model page."""
    job = {'site': 'upload', 'title': 'Pixel_Patina_V10_Two_Color_One_File'}
    row = {'name': 'Pixel_Patina_V10_Two_Color_One_File.3mf', 'title': 'Pixel_Patina_V10_Two_Color_One_File'}
    text = prepared_intake.preview_sentence(job, row)
    assert 'model page' not in text
    assert text.endswith('I will report time and filament after slicing.')


def test_preview_names_a_selected_profile_without_a_description(env, monkeypatch):
    row = {'name': 'ghost.3mf', 'title': 'Fine 0.16 mm profile', 'instance_id': 1}
    log, _ = run_preview(env, monkeypatch, '', row)
    assert log[0] == ('send', 'That looks like Ghost Stand. I will use the selected file: Fine 0.16 mm profile. The model page gives no time or filament estimate; I will report both after slicing.')


def test_preview_hides_an_opaque_download_filename(env, monkeypatch):
    row = {'name': 'model_7f3c1a8e.3mf', 'instance_id': 1}
    log, _ = run_preview(env, monkeypatch, '', row)
    assert log[0][0] == 'ask'


def test_no_preview_when_nothing_to_say_and_color_flow_unchanged(env, monkeypatch):
    log, adapter = run_preview(env, monkeypatch, '', {'name': 'ghost.3mf', 'instance_id': 1})
    assert log[0][0] == 'ask' and not any(t.startswith('That looks like') for _, t in log)


def test_preview_delivery_failure_never_blocks_color_selection(env, monkeypatch):
    log, adapter = run_preview(env, monkeypatch, 'A sturdy stand.', AD5X_ROW, send_fails=True)
    assert [k for k, _ in log].count('ask') == 3 and env.starts == []


def test_preview_does_no_printer_or_network_io(env, monkeypatch):
    import socket
    import subprocess
    monkeypatch.setattr(socket, 'socket', lambda *a, **k: pytest.fail('network I/O'))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('subprocess'))
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **k: pytest.fail('subprocess'))
    assert prepared_intake.preview_sentence({'title': 'T', 'summary': 'Nice.'}, AD5X_ROW).startswith('That looks like T, Nice.')


@pytest.mark.parametrize('text', [
    'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581 how long would this take?',
    'How many fit? https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581',
])
def test_model_question_link_is_still_recognized(text):
    from print_handy.core.link_intake import model_link
    assert model_link(text) == 'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581'


def test_linked_maker_profile_and_authored_plate_reach_slice(env, monkeypatch):
    """Synthetic MakerWorld replay: both URL profile and explicit plate stay scoped."""
    url = 'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581'
    rows = [
        {'instance_id': 3848581, 'title': 'Linked profile'},
        {'instance_id': 3873478, 'title': 'Other profile'},
    ]
    monkeypatch.setattr(jobs_sources, 'maker_inventory', lambda _url: {
        'site': 'makerworld', 'slug': 'frame', 'title': 'Frame', 'sources': rows})
    selected = []

    def download(job, chosen, dest):
        selected.append(chosen['instance_id'])
        return _copy(env.tmp / 'source.3mf', dest)

    monkeypatch.setattr(jobs_sources, 'maker_download', download)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='profile-plate', text=url + ' print plate 1')
    # Select Slice and Download, then Done. This reaches the slice stub without starting a print.
    adapter = Adapter([2, 0, 1, 2])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert selected == [3848581]
    assert not any('print profiles' in q['question'] for q in adapter.questions)
    job_path = next((env.tmp / 'archive').glob('*/JOB.json'))
    job = json.loads(job_path.read_text())
    assert job['selected_source']['instance_id'] == 3848581
    assert job['selected_plates'] == ['1']
    assert len(env.sliced) == 1
    assert job['derived_plates']
    assert env.starts == []



def test_stubbed_maker_inventory_profile_and_plate_reach_slice_offline(env, monkeypatch):
    """Stubbed inventory replay preserves linked profile and authored plate intent."""
    url = 'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581'
    rows = [
        {'instance_id': 3848581, 'title': 'Linked profile'},
        {'instance_id': 3873478, 'title': 'Other profile'},
    ]
    monkeypatch.setattr(jobs_sources, 'maker_inventory', lambda _url: {
        'site': 'makerworld', 'slug': 'frame', 'title': 'Frame', 'sources': rows})
    # Inventory is stubbed above; this proves profile and plate propagation,
    # not zero network calls for the real inventory lookup.
    cached = env.tmp / 'cached' / 'source.3mf'
    cached.parent.mkdir(parents=True)
    cached.write_bytes(source(env.tmp).read_bytes())
    prior = env.tmp / 'archive' / 'prior' / 'JOB.json'
    prior.parent.mkdir(parents=True)
    prior.write_text(json.dumps({
        'site': 'makerworld', 'selected_source': {'instance_id': 3848581},
        'downloaded_file': str(cached),
    }))
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='cached-profile-plate', text=url + ' print plate 1')
    adapter = Adapter([2, 0, 1, 2])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    job_path = max((env.tmp / 'archive').glob('*/JOB.json'), key=lambda p: p.stat().st_mtime_ns)
    job = json.loads(job_path.read_text())
    assert job['selected_source']['instance_id'] == 3848581
    assert job['selected_plates'] == ['1']
    assert not any('print profiles' in q['question'] for q in adapter.questions)
    assert len(env.sliced) == 1 and env.starts == []


def test_cached_maker_download_reuses_archived_file_without_network(env, monkeypatch):
    """Cached MakerWorld source reuse avoids network download calls (inventory caching is #1957)."""
    cached = env.tmp / 'cached' / 'source.3mf'
    cached.parent.mkdir(parents=True)
    expected = source(env.tmp).read_bytes()
    cached.write_bytes(expected)
    prior = env.tmp / 'archive' / 'prior' / 'JOB.json'
    prior.parent.mkdir(parents=True)
    prior.write_text(json.dumps({
        'site': 'makerworld',
        'selected_source': {'instance_id': 3848581},
        'downloaded_file': str(cached),
    }))
    monkeypatch.setattr(jobs_sources, 'request_json',
                        lambda *a, **kw: pytest.fail('cached MakerWorld download must not request JSON'))
    monkeypatch.setattr(jobs_sources, 'download',
                        lambda *a, **kw: pytest.fail('cached MakerWorld download must not fetch file'))
    reused = jobs_sources.maker_download(
        {'site': 'makerworld'}, {'instance_id': 3848581}, env.tmp / 'reused'
    )
    assert reused.is_file()
    assert reused.read_bytes() == expected


def test_cached_maker_inventory_and_source_replay_zero_network_calls(env, monkeypatch):
    """Real maker_inventory + maker_download via prepare_link make zero network calls on valid cache."""
    url = 'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581'
    rows = [
        {'instance_id': 3848581, 'title': 'Linked profile'},
        {'instance_id': 3873478, 'title': 'Other profile'},
    ]
    cached = env.tmp / 'cached' / 'source.3mf'
    cached.parent.mkdir(parents=True)
    cached.write_bytes(source(env.tmp).read_bytes())
    prior = env.tmp / 'archive' / 'prior' / 'JOB.json'
    prior.parent.mkdir(parents=True)
    prior.write_text(json.dumps({
        'site': 'makerworld',
        'model_id': '3382409',
        'slug': 'frame',
        'title': 'Frame',
        'sources': rows,
        'selected_source': {'instance_id': 3848581, 'title': 'Linked profile'},
        'downloaded_file': str(cached),
    }))
    # Malformed paths and nested selections must not hide the valid cache.
    for index, fields in enumerate([
        {'downloaded_file': {'path': str(cached)}},
        {'downloaded_file': [str(cached)]},
        {'downloaded_file': True},
        {'downloaded_file': 'bad\\x00path'},
        {'downloaded_file': str(cached), 'selected_source': [], 'selected_sources': 7},
        {'downloaded_file': None, 'selected_sources': [
            None, 42, {'instance_id': 3848581, 'downloaded_file': {'bad': 'path'}},
        ]},
    ]):
        invalid = env.tmp / 'archive' / f'bad-fields-{index}' / 'JOB.json'
        invalid.parent.mkdir(parents=True)
        invalid.write_text(json.dumps({
            'site': 'makerworld', 'model_id': '3382409',
            'selected_source': {'instance_id': 3848581},
            'sources': rows, **fields,
        }))
    # Non-object archive documents must not prevent replay of a usable entry.
    for index, value in enumerate([[], 'not a job', None, 42, 3.5, True]):
        invalid = env.tmp / 'archive' / f'invalid-{index}' / 'JOB.json'
        invalid.parent.mkdir(parents=True)
        invalid.write_text(json.dumps(value))
    network_calls = []

    def spy_request_json(*args, **kwargs):
        network_calls.append((args, kwargs))
        raise AssertionError('cached MakerWorld replay must not call request_json')

    monkeypatch.setattr(jobs_sources, 'request_json', spy_request_json)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='cached-inventory-plate', text=url + ' print plate 1')
    adapter = Adapter([2, 0, 1, 2])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert network_calls == []
    job_path = max((env.tmp / 'archive').glob('*/JOB.json'), key=lambda p: p.stat().st_mtime_ns)
    job = json.loads(job_path.read_text())
    assert job['selected_source']['instance_id'] == 3848581
    assert job['selected_plates'] == ['1']
    assert not any('print profiles' in q['question'] for q in adapter.questions)
    assert len(env.sliced) == 1 and env.starts == []


@pytest.mark.parametrize('value', [[], 'not a job', None, 42, 3.5, True])
def test_maker_inventory_falls_back_for_non_object_archive(env, monkeypatch, value):
    """Valid JSON of the wrong top-level type must not abort a profile-linked lookup."""
    invalid = env.tmp / 'archive' / 'invalid' / 'JOB.json'
    invalid.parent.mkdir(parents=True)
    invalid.write_text(json.dumps(value))
    monkeypatch.setattr(jobs_sources, 'maker_headers', lambda: {'Authorization': 'Bearer test'})
    network_calls = []

    def fake_request_json(req_url, **_kwargs):
        network_calls.append(req_url)
        return {'title': 'Live Frame', 'instances': []}

    monkeypatch.setattr(jobs_sources, 'request_json', fake_request_json)
    url = 'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581'
    inv = jobs_sources.maker_inventory(url)
    assert inv['title'] == 'Live Frame'
    assert inv['model_id'] == '3382409'
    assert network_calls == ['https://api.bambulab.com/v1/design-service/design/3382409']


def test_maker_inventory_falls_back_to_network_when_cache_unusable(env, monkeypatch):
    """Corrupt, incomplete, stale, or uncached-profile cache entries safely fall back to network."""
    base_url = 'https://makerworld.com/en/models/3382409-miniature-baroque-frame'
    monkeypatch.setattr(jobs_sources, 'maker_headers', lambda: {'Authorization': 'Bearer test'})
    network_calls = []

    def fake_request_json(req_url, **_kwargs):
        network_calls.append(req_url)
        return {
            'title': 'Live Frame',
            'slug': 'live-frame',
            'instances': [
                {'id': 3848581, 'title': 'Linked profile', 'extention': {'modelInfo': {'plates': [{}], 'compatibility': {}}}},
                {'id': 3873478, 'title': 'Other profile', 'extention': {'modelInfo': {'plates': [{}], 'compatibility': {}}}},
            ],
        }

    monkeypatch.setattr(jobs_sources, 'request_json', fake_request_json)
    archive = env.tmp / 'archive'

    # 1. Corrupt JOB.json
    (archive / 'corrupt').mkdir(parents=True)
    (archive / 'corrupt' / 'JOB.json').write_text('{not-json')
    inv = jobs_sources.maker_inventory(base_url + '#profileId-3848581')
    assert len(network_calls) == 1 and inv['title'] == 'Live Frame'

    # 2. Missing downloaded_file
    (archive / 'missing-file').mkdir(parents=True)
    (archive / 'missing-file' / 'JOB.json').write_text(json.dumps({
        'site': 'makerworld', 'model_id': '3382409',
        'sources': [{'instance_id': 3848581, 'title': 'Linked'}],
        'selected_source': {'instance_id': 3848581},
        'downloaded_file': str(env.tmp / 'does-not-exist.3mf'),
    }))
    inv = jobs_sources.maker_inventory(base_url + '#profileId-3848581')
    assert len(network_calls) == 2

    # 3. Empty downloaded_file and missing sources
    empty_file = env.tmp / 'empty.3mf'
    empty_file.write_bytes(b'')
    (archive / 'empty-file').mkdir(parents=True)
    (archive / 'empty-file' / 'JOB.json').write_text(json.dumps({
        'site': 'makerworld', 'model_id': '3382409',
        'sources': [{'instance_id': 3848581, 'title': 'Linked'}],
        'selected_source': {'instance_id': 3848581},
        'downloaded_file': str(empty_file),
    }))
    (archive / 'no-sources').mkdir(parents=True)
    (archive / 'no-sources' / 'JOB.json').write_text(json.dumps({
        'site': 'makerworld', 'model_id': '3382409',
        'selected_source': {'instance_id': 3848581},
        'downloaded_file': str(empty_file),
    }))
    inv = jobs_sources.maker_inventory(base_url + '#profileId-3848581')
    assert len(network_calls) == 3

    # 4. Valid cache for 3848581, but URL asks for uncached profileId-3873478
    valid_file = env.tmp / 'valid.3mf'
    valid_file.write_bytes(b'3mf-bytes')
    (archive / 'valid-3848581').mkdir(parents=True)
    (archive / 'valid-3848581' / 'JOB.json').write_text(json.dumps({
        'site': 'makerworld', 'model_id': '3382409',
        'sources': [
            {'instance_id': 3848581, 'title': 'Linked'},
            {'instance_id': 3873478, 'title': 'Other'},
        ],
        'selected_source': {'instance_id': 3848581},
        'downloaded_file': str(valid_file),
    }))
    inv = jobs_sources.maker_inventory(base_url + '#profileId-3873478')
    assert len(network_calls) == 4 and inv['title'] == 'Live Frame'


def test_unavailable_linked_maker_profile_refuses_without_fallback(env, monkeypatch):
    url = 'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-9999999'
    rows = [{'instance_id': 3848581, 'title': 'Available profile'}]
    monkeypatch.setattr(jobs_sources, 'maker_inventory', lambda _url: {
        'site': 'makerworld', 'slug': 'frame', 'title': 'Frame', 'sources': rows})
    downloads = []
    monkeypatch.setattr(jobs_sources, 'maker_download',
                        lambda *args: downloads.append(args) or pytest.fail('must not download fallback'))
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='missing-profile', text=url)
    adapter = Adapter([])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert downloads == []
    assert env.starts == [] and not env.sliced
    assert not any('print profiles' in q['question'] for q in adapter.questions)
    assert not list((env.tmp / 'archive').glob('*/JOB.json'))


def test_linked_maker_profile_is_selected_automatically(env, monkeypatch):
    url = 'https://makerworld.com/en/models/3382409-miniature-baroque-frame#profileId-3848581'
    rows = [
        {'instance_id': 3848581, 'title': '0.2 mm layer'},
        {'instance_id': 3873478, 'title': 'Optimized parameters'},
    ]
    monkeypatch.setattr(jobs_sources, 'maker_inventory', lambda _url: {
        'site': 'makerworld', 'slug': 'frame', 'title': 'Frame', 'sources': rows})
    selected = []

    def download(job, chosen, dest):
        selected.append(chosen['instance_id'])
        return _copy(env.tmp / 'source.3mf', dest)

    monkeypatch.setattr(jobs_sources, 'maker_download', download)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='profiles', text=url)
    # Contract (2026-10-12): the URL profileId is used directly; no profile button.
    # one color, slot 1, then cancel. The early slice starts during the question and is discarded.
    adapter = Adapter([2, 0, 3])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert not any('print profiles' in q['question'] for q in adapter.questions)
    assert selected == [3848581]
    assert env.starts == [] and not any(env.root.parent.glob('archive/*/sliced/*.gcode'))


def test_quantity_buttons_choose_midpoint_and_answer_duration(env, monkeypatch):
    from print_handy.core import orca_adapter
    assert orca_adapter.quantity_buttons(0) == [1]
    assert orca_adapter.quantity_buttons(4) == [1, 2, 4]
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st: 3)
    calls = []

    def fake_slice(job_path, copies=None, recipe_sha256=None):
        calls.append(copies)
        gcode = Path(job_path).parent / 'sliced' / 'plate_1.gcode'
        gcode.parent.mkdir(parents=True, exist_ok=True)
        gcode.write_text('; estimated printing time (normal mode) = 2h 11m 12s\nG1 X1\n')
        data = json.loads(Path(job_path).read_text())
        # The real single plate path: Orca clones the copies and records how many.
        data['gcode'] = str(gcode)
        data['sliced_copies'] = {'gcode': str(gcode), 'copies': copies or 1}
        jobs_store.write_job(Path(job_path).parent, data)
        return [gcode]

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fake_slice)
    monkeypatch.setattr(prepared_intake, '_preview_estimate', lambda _row: None)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='duration', text='https://www.printables.com/model/1-ghost how long would this take?')
    # one color, slot 1, choose 2 copies, slice only, then decline start
    adapter = Adapter([2, 0, 1, 1, 1])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    quantity = next(q for q in adapter.questions if 'copies' in q['question'].lower())
    assert quantity['choices'] == ['One copy', 'Two copies', 'Max (3 copies)', 'Cancel']
    assert not any(q['question'].startswith('Confirm: slice exactly 2 copies') for q in adapter.questions)
    final = next(q for q in adapter.questions if q['choices'] and q['choices'][0].startswith('Slice and print'))
    assert '2 copies' in final['question'] and final['choices'][0].startswith('Slice and print')
    assert calls == [2]
    assert any('2 copies' in text and '~2h 11m printing' in text and '+~5 min warmup' in text
               for text in adapter.sent)
    assert env.starts == []


def test_typed_quantity_uses_value_not_button_position(env, monkeypatch):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st: 6)
    calls = []

    def fake_slice(job_path, copies=None, recipe_sha256=None):
        calls.append(copies)
        return []

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fake_slice)
    monkeypatch.setattr(prepared_intake, '_preview_estimate', lambda _row: None)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='typed-quantity', text='https://www.printables.com/model/1-ghost')

    class TypedQuantity(Adapter):
        async def send_clarify(self, **kw):
            self.questions.append(kw)
            import tools.clarify_gateway as cm
            from print_handy.core import link_intake
            if 'How many copies' in kw['question']:
                assert 'will not fit' in link_intake.typed_reply(event.source, '9')
                assert link_intake.typed_reply(event.source, '4') == ''
            else:
                cm.resolve_gateway_clarify(kw['clarify_id'], kw['choices'][next(self.picks)])
            return S(success=True)

    # one color, slot 1, (typed 4 copies), slice only, then decline start
    adapter = TypedQuantity([2, 0, 1, 1])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert calls == [4]
    quantity = next(q for q in adapter.questions if 'How many copies' in q['question'])
    assert quantity['choices'] == ['One copy', 'Two copies', 'Max (6 copies)', 'Cancel']


def test_capacity_zero_full_size_split_saves_separate_mode_before_slice(env, monkeypatch):
    from print_handy.core import orca_adapter
    from .test_plate_merge import _source
    path = env.tmp / 'two-large-parts.3mf'
    _source(path, {'1': (150, 150, 10), '2': (150, 150, 10)}, [['1', '2']])
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(path, dest))
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.98, 0.75, 0.5], 'rotations': []})

    def fake_split_slice(job_path, copies=None, recipe_sha256=None):
        job_path = Path(job_path)
        data = json.loads(job_path.read_text())
        gcodes, rows = [], []
        for index, keys in enumerate(data['full_size_split_plan']['plates'], 1):
            gcode = job_path.parent / 'sliced' / f'plate_{index}.gcode'
            gcode.parent.mkdir(parents=True, exist_ok=True)
            gcode.write_text(f'; plate {index} at 100%\\nG1 X1\\n')
            gcodes.append(gcode)
            rows.append({'gcode': str(gcode), 'plate_id': index, 'slot': 1, 'part_keys': keys})
        data['derived_plates'] = rows
        jobs_store.write_job(Path(job_path).parent, data)
        env.sliced.extend(map(str, gcodes))
        return gcodes

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fake_split_slice)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='too-large', text='https://www.printables.com/model/1-ghost')
    adapter = Adapter([1, 0, 0, 1, 2])  # ..., slice only, then Cancel in the plate picker
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    scale_prompt = next(q for q in adapter.questions if 'does not fit the' in q['question'])
    assert scale_prompt['choices'][0] == '100% · split 2 plates'
    assert 'Plate 1: Part 1 150×150 mm.' in scale_prompt['question']
    assert 'Plate 2: Part 2 150×150 mm.' in scale_prompt['question']
    job_data = json.loads(next(env.root.parent.glob('archive/*/JOB.json')).read_text())
    assert job_data['scale'] == 1.0
    assert job_data['plate_mode'] == 'separate'
    assert job_data['full_size_split_plan']['plates'] == [['1:1'], ['2:1']]
    assert result['reason'] == 'operator did not start the sliced plate'
    assert len(env.sliced) == 2 and env.starts == []
    plan_id = job_data['multipart_plan']['plan_id']
    plan = print_next.load_plan(plan_id)
    assert [part['plate'] for part in plan['parts']] == [1, 2]
    assert [part['status'] for part in plan['parts']] == ['planned', 'planned']
    assert [part['part_keys'] for part in job_data['derived_plates']] == [['1:1'], ['2:1']]


def test_capacity_zero_full_size_split_names_the_reorientation_and_its_supports(env, monkeypatch):
    # #221 R1: the split offer names the reorientation and its recorded
    # supports; choosing the split is the approval of those supports.
    from print_handy.core import orca_adapter
    from .test_split_fit import _frame_source
    path = env.tmp / 'frame-and-box.3mf'
    _frame_source(path)
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(path, dest))
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.98, 0.75, 0.5], 'rotations': []})

    def fake_split_slice(job_path, copies=None, recipe_sha256=None):
        job_path = Path(job_path)
        data = json.loads(job_path.read_text())
        gcodes, rows = [], []
        for index, keys in enumerate(data['full_size_split_plan']['plates'], 1):
            gcode = job_path.parent / 'sliced' / f'plate_{index}.gcode'
            gcode.parent.mkdir(parents=True, exist_ok=True)
            gcode.write_text(f'; plate {index} at 100%\nG1 X1\n')
            gcodes.append(gcode)
            rows.append({'gcode': str(gcode), 'plate_id': index, 'slot': 1, 'part_keys': keys})
        data['derived_plates'] = rows
        jobs_store.write_job(Path(job_path).parent, data)
        env.sliced.extend(map(str, gcodes))
        return gcodes

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fake_split_slice)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='too-large-reorient', text='https://www.printables.com/model/1-ghost')
    adapter = Adapter([1, 0, 0, 1, 2])  # ..., slice only, then Cancel in the plate picker
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    scale_prompt = next(q for q in adapter.questions if 'does not fit the' in q['question'])
    assert scale_prompt['choices'][0] == '100% · split 2 plates'
    # #1380: the label ends with why the part was tipped.
    assert 'mm (reoriented: Rotate 90° on Y, needs supports; too ' in scale_prompt['question']
    assert 'Plate 1: Part 1 ' in scale_prompt['question']
    assert 'Plate 2: Part 2 ' in scale_prompt['question']
    job_data = json.loads(next(env.root.parent.glob('archive/*/JOB.json')).read_text())
    assert job_data['full_size_split_plan']['plates'] == [['1:1'], ['2:1']]
    record = job_data['full_size_split_plan']['reorientation_by_object']['1']
    assert record['axis'] == '-X' and record['supports'] is True
    assert result['reason'] == 'operator did not start the sliced plate'
    assert len(env.sliced) == 2 and env.starts == []


def test_capacity_zero_full_size_split_names_a_diagonal_reorientation_turn(env, monkeypatch):
    # #221 diagonal: the split offer names the actual bed turn of a
    # diagonal reorientation — the #76 Stand, reoriented at 45 degrees —
    # never a rounded or cardinal-ized angle.
    from print_handy.core import orca_adapter
    from .test_split_fit import _box_tris, _solid_source
    path = env.tmp / 'stand-and-base.3mf'
    _solid_source(path, {'1': _box_tris(0, 130, 0, 230, 0, 30),
                         '2': _box_tris(0, 195, 0, 200, 0, 119.8)}, [['1'], ['2']])
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(path, dest))
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.98, 0.75, 0.5], 'rotations': []})

    def fake_split_slice(job_path, copies=None, recipe_sha256=None):
        job_path = Path(job_path)
        data = json.loads(job_path.read_text())
        gcodes, rows = [], []
        for index, keys in enumerate(data['full_size_split_plan']['plates'], 1):
            gcode = job_path.parent / 'sliced' / f'plate_{index}.gcode'
            gcode.parent.mkdir(parents=True, exist_ok=True)
            gcode.write_text(f'; plate {index} at 100%\nG1 X1\n')
            gcodes.append(gcode)
            rows.append({'gcode': str(gcode), 'plate_id': index, 'slot': 1, 'part_keys': keys})
        data['derived_plates'] = rows
        jobs_store.write_job(Path(job_path).parent, data)
        env.sliced.extend(map(str, gcodes))
        return gcodes

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fake_split_slice)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='too-large-stand', text='https://www.printables.com/model/1-ghost')
    adapter = Adapter([1, 0, 0, 1, 2])  # ..., slice only, then Cancel in the plate picker
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    scale_prompt = next(q for q in adapter.questions if 'does not fit the' in q['question'])
    assert scale_prompt['choices'][0] == '100% · split 2 plates'
    assert ('mm (reoriented: Rotate 90° on Y, turned 45° on the bed; too big for the bed lying as designed'
            in scale_prompt['question'])
    assert 'Plate 1: Part 1 ' in scale_prompt['question']
    assert 'Plate 2: Part 2 ' in scale_prompt['question']
    job_data = json.loads(next(env.root.parent.glob('archive/*/JOB.json')).read_text())
    record = job_data['full_size_split_plan']['reorientation_by_object']['1']
    assert record['yaw_deg'] == 45.0 and record['supports'] is False
    assert result['reason'] == 'operator did not start the sliced plate'
    assert len(env.sliced) == 2 and env.starts == []


def test_capacity_zero_offers_rotation_alternative(env, monkeypatch):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 and not kw.get('rotation') else 1)
    rot = {'axis': '+Y', 'name': 'Rotate 90° on X', 'scale': 1.0, 'dims_mm': [126.5, 209.8, 219.8],
           'dims_full_mm': [128.4, 213.0, 223.1], 'rotation': [1, 0, 0, 0, 0, -1, 0, 1, 0],
           'supports': True, 'brim': True, 'label': 'Rotate 90° on X, full size (needs supports + brim)'}
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.89, 0.75, 0.5], 'rotations': [rot]})
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='too-large-rot', text='https://www.printables.com/model/1-ghost')
    # One color (2 on the #1473 offer), slot 1, pick choice 0 (the rotated alternative), slice only, Done (no start).
    adapter = Adapter([2, 0, 0, 1, 2])
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    scale_prompt = next(q for q in adapter.questions if 'does not fit the' in q['question'])
    assert scale_prompt['choices'][0] == '100% + supports'
    assert 'needs supports' in scale_prompt['question']
    job_data = json.loads(next(env.root.parent.glob('archive/*/JOB.json')).read_text())
    assert job_data.get('scale', 1.0) == 1.0
    assert job_data['orientation']['axis'] == '+Y'
    assert job_data['orientation']['brim'] is True
    assert result['reason'] == 'operator did not start the sliced plate'


def test_capacity_zero_cancel_stops_without_slice(env, monkeypatch):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st, **kw: 0)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.98, 0.75, 0.5], 'rotations': []})
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='too-large-cancel', text='https://www.printables.com/model/1-ghost')
    adapter = Adapter([2, 0, 1])  # shrink, slot, then Cancel
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert result['reason'] == 'cancelled oversized model'
    assert any('Print cancelled' in text for text in adapter.sent)
    assert env.sliced == [] and env.starts == []


def _per_part_oversized(env, monkeypatch, honored, answers):
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st, **kw: 0 if not kw else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.882, 0.5], 'rotations': [
                            {'label': 'Rotate 90° on Y, 94.4%', 'scale': 0.944, 'axis': '+Y'}]})
    seen = []

    def per_part(path, decisions, options, bed):
        seen.append((decisions['mode'], bed, options))
        return {**options, 'scales': [s for s in options['scales'] if s in honored], 'rotations': []}
    monkeypatch.setattr(jobs_slice, 'per_part_fit_options', per_part)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='per-part-too-large', text='https://www.printables.com/model/1-ghost')
    adapter = Adapter(answers)
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    return adapter, result, seen


def test_per_part_offers_only_fits_every_slot_plate_honors(env, monkeypatch):
    # Per-part mode, both parts on the first slot, then pick the first fit row.
    adapter, result, seen = _per_part_oversized(env, monkeypatch, {0.5}, [1, 0, 0, 0])
    assert seen and seen[0][0] == 'per_part'
    fit_question = next(q for q in adapter.questions if 'does not fit the' in q['question'])
    assert not any('88' in c or '94' in c for c in fit_question['choices'])
    assert any('50%' in c for c in fit_question['choices'])
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert receipt['fit_options'] == {'scales': [0.5], 'rotations': []}
    assert receipt['scale'] == 0.5
    assert env.starts == []


def test_per_part_with_no_honored_fit_explains_single_color_resend(env, monkeypatch):
    adapter, result, _ = _per_part_oversized(env, monkeypatch, set(), [0, 0, 0, 0])
    assert adapter.questions[-1]['choices'] == ['Do not print (Cancel)']
    assert 'none of the resize options work with these per-part colors' in adapter.questions[-1]['question']
    assert 'Cancel, then resend the link and choose single color to resize it.' in adapter.questions[-1]['question']
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert receipt['fit_options'] == {'scales': [], 'rotations': []}
    assert result['reason'] == 'cancelled oversized model'
    assert env.sliced == [] and env.starts == []


def _many_profiles(env, monkeypatch, answers):
    url = 'https://makerworld.com/en/models/386963-build-plate-cleaner#profileId-287445'
    rows = [{'instance_id': 287440 + i, 'title': f'Profile {i}'} for i in range(1, 8)]
    monkeypatch.setattr(jobs_sources, 'maker_inventory', lambda _url: {
        'site': 'makerworld', 'slug': 'cleaner', 'title': 'Cleaner', 'sources': rows})
    selected = []

    def download(job, chosen, dest):
        selected.append(chosen['instance_id'])
        return _copy(env.tmp / 'source.3mf', dest)
    monkeypatch.setattr(jobs_sources, 'maker_download', download)

    class Typed(Adapter):
        async def send_clarify(self, **kw):
            self.questions.append(kw)
            first = not hasattr(self, 'done')
            self.done = True
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw['clarify_id'], answers if first else kw['choices'][next(self.picks)])
            return S(success=True)
    adapter = Typed([1, 0, 3])
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='many', text=url)
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    return adapter, result, selected


def test_url_profile_id_wins_even_with_many_profiles(env, monkeypatch):
    # Contract (2026-10-12): a profileId fragment selects that exact profile automatically.
    adapter, _, selected = _many_profiles(env, monkeypatch, '6')
    assert not any('print profiles' in q['question'] for q in adapter.questions)
    assert selected == [287445]


def test_many_profiles_without_fragment_still_require_a_button(env, monkeypatch):
    url = 'https://makerworld.com/en/models/386963-build-plate-cleaner'
    rows = [{'instance_id': 287440 + i, 'title': f'Profile {i}'} for i in range(1, 8)]
    monkeypatch.setattr(jobs_sources, 'maker_inventory', lambda _url: {
        'site': 'makerworld', 'slug': 'cleaner', 'title': 'Cleaner', 'sources': rows})
    selected = []
    monkeypatch.setattr(jobs_sources, 'maker_download',
                        lambda job, chosen, dest: selected.append(chosen['instance_id']) or _copy(env.tmp / 'source.3mf', dest))
    adapter = Adapter([7])  # last button is Cancel
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='many2', text=url)
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert 'print profiles' in adapter.questions[0]['question']
    assert selected == [] and env.sliced == [] and env.starts == []


# --- multipart intake freeze: source inspection must be off-loop, and the part count must be announced ---

def _slow_inventory_flow(env, monkeypatch, audit_manifest=None, answers=(1, 0, 1, 3)):
    """Run a multipart (Shell/Eyes) intake with a slow inventory; return what ran where."""
    import threading
    from print_handy.core import source_colors
    real_inventory = source_colors.inventory
    seen = {'threads': [], 'ticks': 0}

    def slow_inventory(path):
        seen['threads'].append(threading.current_thread())
        import time
        time.sleep(0.3)
        return real_inventory(path)
    monkeypatch.setattr(source_colors, 'inventory', slow_inventory)
    if audit_manifest is not None:
        setattr_bound(monkeypatch, jobs_audit, 'audit', lambda path: {'plates': 1, 'color_manifest': audit_manifest(path)})

    order = []

    class Ordered(Adapter):
        async def send_clarify(self, **kw):
            order.append(('ask', kw['question']))
            return await super().send_clarify(**kw)

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            order.append(('say', content))
            return await super().send(chat_id, content, reply_to, metadata)

    async def main():
        async def ticker():
            while True:
                seen['ticks'] += 1
                await asyncio.sleep(0.01)
        task = asyncio.create_task(ticker())
        event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
                  message_id=__import__('uuid').uuid4().hex, text='https://www.printables.com/model/1-ghost')
        adapter = Ordered(answers)  # #1473: Change colors, Shell->slot1, Eyes->slot2, cancel
        try:
            await prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1)
        finally:
            task.cancel()
        return adapter
    adapter = asyncio.run(main())
    return adapter, order, seen, real_inventory


def test_multipart_inspection_runs_off_event_loop_and_loop_stays_responsive(env, monkeypatch):
    import threading
    adapter, order, seen, _ = _slow_inventory_flow(env, monkeypatch)
    assert seen['threads'], 'inventory was never invoked'
    assert all(t is not threading.main_thread() for t in seen['threads'])
    assert seen['ticks'] >= 10  # a 0.3 s blocking call on the loop would leave ~1 tick
    # The flow stops at the confirm question, so the early slice is discarded and nothing starts.
    assert env.starts == [] and not any(env.root.parent.glob('archive/*/sliced/*.gcode'))


def test_multipart_first_prompt_offers_the_proposed_mapping(env, monkeypatch):
    adapter, order, _, _ = _slow_inventory_flow(env, monkeypatch)
    assert order[0][0] == 'ask'  # no separate message precedes the prompt
    first = adapter.questions[0]
    # #1473: both author colors match loaded spools, so the first prompt is
    # the proposed mapping, not a mode question.
    assert 'Shell: designer color: White' in first['question']
    assert 'Eyes: designer color: Black' in first['question']
    assert 'suggested slot' in first['question']
    assert first['choices'][:3] == ['Use these colors', 'Change colors', 'One color for everything']
    assert len(first['choices']) == 4
    assert first['choices'][-1] == 'Cancel'
    # Choosing Change continues to the per-part prompts instead of stalling.
    assert adapter.questions[1]['question'].startswith('Choose the color/material for Shell, author made it White')
    assert adapter.questions[2]['question'].startswith('Choose the color/material for Eyes, author made it Black')


def test_multipart_author_suggested_selected_roles_reach_slice_without_start(env, monkeypatch):
    """Production entry replay keeps author palette, suggestion and chosen spool distinct."""
    adapter, _, _, _ = _slow_inventory_flow(env, monkeypatch, answers=(1, 0, 1, 0, 1))
    assert adapter.questions[0]['choices'][0] == 'Use these colors'
    assert adapter.questions[1]['question'].startswith('Choose the color/material for Shell, author made it White')
    assert adapter.questions[2]['question'].startswith('Choose the color/material for Eyes, author made it Black')
    final = adapter.questions[-1]
    assert final['choices'][1] == 'Slice and Download'
    job_path = next(env.tmp.glob('archive/*/JOB.json'))
    job = json.loads(job_path.read_text())
    assert len(env.sliced) == 1 and len(env.starts) == 1
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert receipt['status'] == 'STARTED'
    assert receipt['bed_clear_approval']['via'] == 'button'
    approved = receipt['bed_clear_approval']
    assert approved['gcode'] == env.sliced[0]
    assert approved['gcode_sha256'] == hashlib.sha256(Path(env.sliced[0]).read_bytes()).hexdigest()
    assert approved['gcode_sha256'] == env.starts[0]['gcode_sha256']
    # The production approval summarizes the authored palette and chosen mapping.
    assert 'Shell: designer color: White' in final['question']
    assert 'Eyes: designer color: Black' in final['question']
    decisions = job['color_decisions']
    assert decisions['mode'] == 'per_part'
    parts = {part['name']: f"part:{part['key']}" for part in job['color_manifest']['parts']}
    assert decisions['choices'][parts['Shell']]['color'].lower() == "white"
    assert decisions['choices'][parts['Eyes']]['color'].lower() == "black"


def test_audit_manifest_reused_only_when_bound_to_current_source_bytes(env, monkeypatch):
    from print_handy.core import source_colors
    real = source_colors.inventory  # captured before the helper patches it
    # Matching hash: the audit's manifest is reused, so no second inspection happens.
    _, _, seen, _ = _slow_inventory_flow(env, monkeypatch, audit_manifest=real)
    assert seen['threads'] == []
    # Stale hash: the audit manifest is ignored and the file is re-inspected (off-loop).
    for f in env.root.glob('*.json'):
        f.unlink()
    _, _, seen, _ = _slow_inventory_flow(env, monkeypatch, audit_manifest=lambda p: {**real(p), 'source_sha256': 'stale'})
    assert len(seen['threads']) == 1


def test_dropped_3mf_runs_same_intake_without_any_site(env, monkeypatch):
    def boom(*a, **k):
        raise AssertionError('no site may be contacted for a dropped file')
    for name in ('maker_inventory', 'maker_download', 'printables_inventory', 'printables_download'):
        setattr_bound(monkeypatch, jobs_sources, name, boom)
    src = next(Path(jobs_common.ARCHIVE).parent.rglob('*.3mf'), None) or env.tmp / 'x'
    drop = env.tmp / 'doc_0123456789ab_Can Holder.3mf'
    drop.write_bytes(Path(src).read_bytes() if Path(src).is_file() else b'')
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='m9',
              text='', media_urls=[str(drop)])
    assert prepared_intake.model_files(event) == [drop]
    adapter = Adapter([2, 0, 0])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    job = json.loads(Path(receipt['job_json']).read_text())
    assert receipt['url'] == 'upload:Can Holder.3mf' and job['site'] == 'upload'
    assert Path(job['downloaded_file']).name == 'Can Holder.3mf'
    assert receipt['status'] == 'STARTED' and len(env.starts) == 1


def test_upload_title_reads_3mf_designer_title(tmp_path):
    import zipfile
    f = tmp_path / 'CanHolder3MF.3mf'
    with zipfile.ZipFile(f, 'w') as z:
        z.writestr('3D/3dmodel.model', '<model><metadata name="Title">Slim 12oz Can Holder, Bubbl&#8217;r</metadata></model>')
    assert prepared_intake.upload_title(f) == 'Slim 12oz Can Holder, Bubbl\u2019r'
    stl = tmp_path / 'x.stl'
    stl.write_bytes(b'solid x')
    assert prepared_intake.upload_title(stl) is None


@pytest.mark.parametrize('text,hit', [
    ('print the previous print in black', True), ('reprint that', True), ('print it again in white', True),
    ('print the last one', True), ('print another', True), ('how is the print going', False),
    ('reprint https://www.printables.com/model/1-ghost', False)])
def test_reprint_request_detection(text, hit):
    assert prepared_intake.reprint_request(text) is hit


def test_reprint_offers_last_model_and_never_downloads(env, monkeypatch):
    run_flow(env, [2, 0, 0], mid='first')
    def boom(*a, **k):
        raise AssertionError('reprint must not contact any site')
    for name in ('maker_inventory', 'maker_download', 'printables_inventory', 'printables_download'):
        setattr_bound(monkeypatch, jobs_sources, name, boom)
    prev = prepared_intake.newest_archived_job()
    assert prev and prev['title'] == 'Ghost Stand'
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='again',
              text='print the previous print in black')
    adapter = Adapter([0, 2, 0, 0])  # yes reprint, slot 2, slice and print
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1, reuse=prev))
    assert adapter.questions[0]['question'].startswith('Did you mean Ghost Stand')
    receipt = json.loads((env.root / (prepared_intake.hashlib.sha256(json.dumps(
        ['c1', '', 'again']).encode()).hexdigest() + '.json')).read_text())
    job = json.loads(Path(receipt['job_json']).read_text())
    assert receipt['url'].startswith('reprint:') and job['reused_from'] == prev['intake_id']
    assert Path(job['downloaded_file']).read_bytes() == Path(prev['downloaded_file']).read_bytes()
    assert len(env.starts) == 2


def test_reprint_after_restart_explains_interrupted_slice_and_asks_again(env):
    run_flow(env, [2, 0, 0], mid='first')
    prev = prepared_intake.newest_archived_job()
    folder = Path(prev['downloaded_file']).parents[1]
    # Left by a Print Handy process that stopped mid-slice.
    (folder / 'WORKER.json').write_text(json.dumps({'state': 'running', 'step': 'slicing', 'started_at': 1.0,
                                                     'worker_pid': 1, 'owner': 'previous-run'}))
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='again',
              text='print the previous print in black')
    adapter = Adapter([0, 2, 0, 0])  # yes reprint, slot 2, slice and print
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1, reuse=prev))
    first = adapter.questions[0]['question']
    assert 'interrupted during slicing' in first and 'asked again' in first
    assert not (folder / 'WORKER.json').exists()  # explained once
    # The new intake asked for its own color and bed-clear choices before starting.
    assert len(adapter.questions) >= 3 and len(env.starts) == 2


def test_declined_reprint_does_nothing(env):
    run_flow(env, [2, 0, 0], mid='first')
    prev = prepared_intake.newest_archived_job()
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='no',
              text='reprint that')
    adapter = Adapter([1])
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1, reuse=prev))
    assert result['reason'] == 'reprint declined' and len(env.sliced) == 1 and len(env.starts) == 1
    assert 'Nothing was sliced or started' in adapter.sent[-1]


# Issue 979 Step 5: a follow-up-born intake names its target before anything else ----

def _followup_receipt(env, mid):
    import hashlib
    name = hashlib.sha256(json.dumps(['c1', '', mid]).encode()).hexdigest() + '.json'
    return json.loads((env.root / name).read_text())


def test_followup_intake_names_its_target_before_color_questions(env):
    # The intake exists because the dispatcher prepended a remembered link to
    # "print it" — the user never typed the link in this message. The Ghost
    # Stand job is a bare title (no summary/estimate), the case where the
    # best-effort preview names nothing, so the naming question is the gate.
    # The dispatcher's follow-up prepend is already in the text, exactly as
    # model_link_dispatch hands it over; confirm_target is what marks it.
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='followup',
              text='https://www.printables.com/model/1-ghost print it')
    adapter = Adapter([0, 2, 0, 0])  # yes at the naming gate, then the normal flow's picks
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1,
                                                      confirm_target=True))
    assert adapter.questions[0]['question'].startswith('Print Ghost Stand?')
    assert len(adapter.questions) >= 4  # the color and start questions still follow
    assert len(env.sliced) == 1 and len(env.starts) == 1
    assert _followup_receipt(env, 'followup')['status'] == 'STARTED'


def test_followup_intake_declined_at_the_naming_gate_starts_nothing(env):
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='followup-no',
              text='https://www.printables.com/model/1-ghost print it')
    adapter = Adapter([1])  # No at the naming question
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1,
                                                      confirm_target=True))
    assert result['reason'] == 'followup target declined'
    assert len(adapter.questions) == 1 and not env.sliced and not env.starts
    assert _followup_receipt(env, 'followup-no')['status'] == 'DECLINED_FOLLOWUP'


def test_followup_naming_gate_goes_to_a_person_even_under_yolo(env):
    """Yolo vouches for a file the operator named; a remembered link nobody
    named in this message still gets the naming question from a person
    (#979 review), and declining it starts nothing."""
    from print_handy.core import yolo
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='followup-yolo', text='https://www.printables.com/model/1-ghost print it')
    adapter = Adapter([1])  # a person says No at the naming question
    token = yolo.ACTIVE.set(True)
    try:
        result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root,
                                                          timeout=1, confirm_target=True))
    finally:
        yolo.ACTIVE.reset(token)
    assert result['reason'] == 'followup target declined'
    assert len(adapter.questions) == 1
    assert adapter.questions[0]['question'].startswith('Print Ghost Stand?')
    assert any('Yolo does not answer this one' in str(m) for m in adapter.sent)
    assert not env.sliced and not env.starts



# Issue 16: plate choice and one bed-clear confirmation per plate -------------------------

def _split_env(env, monkeypatch, tag):
    """Two-plate full-size split with distinct per-plate durations."""
    from print_handy.core import orca_adapter
    from .test_plate_merge import _source
    path = env.tmp / f'{tag}.3mf'
    _source(path, {'1': (150, 150, 10), '2': (150, 150, 10)}, [['1', '2']])
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(path, dest))
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.98, 0.75, 0.5], 'rotations': []})

    def fake_split_slice(job_path, copies=None, recipe_sha256=None):
        job_path = Path(job_path)
        data = json.loads(job_path.read_text())
        gcodes, rows = [], []
        for index, keys in enumerate(data['full_size_split_plan']['plates'], 1):
            gcode = job_path.parent / 'sliced' / f'plate_{index}.gcode'
            gcode.parent.mkdir(parents=True, exist_ok=True)
            gcode.write_text(f'; estimated printing time (normal mode) = {index}h 0m 0s\nG1 X1\n')
            gcodes.append(gcode)
            rows.append({'gcode': str(gcode), 'plate_id': index, 'slot': 1, 'part_keys': keys})
        data['derived_plates'] = rows
        jobs_store.write_job(Path(job_path).parent, data)
        env.sliced.extend(map(str, gcodes))
        return gcodes
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fake_split_slice)
    monkeypatch.setattr(prepared_intake.print_summary, 'find_job',
                        lambda filename, *a: (json.loads(Path(filename).parents[1].joinpath('JOB.json').read_text()),
                                              {'gcode': str(filename), 'plate': int(Path(filename).stem[-1]),
                                               'parts': [f'Part {Path(filename).stem[-1]}'], 'slot': 1,
                                               'color': 'white', 'material': 'PLA',
                                               'filament_g': None, 'seconds': 3600 * int(Path(filename).stem[-1])}))
    return S(source=S(chat_id='c1', thread_id=None, user_id='u'),
             message_id=tag, text='https://www.printables.com/model/1-ghost')


def _plate_prompts(adapter):
    return [q for q in adapter.questions if q['question'] == 'Which plate prints first?']


def test_split_print_now_picker_choice_honored_and_bed_asked_once(env, monkeypatch):
    event = _split_env(env, monkeypatch, 'pick-second')
    adapter = Adapter([1, 0, 0, 0, 1])  # color, slot, 100% split, Slice and print now, picker -> plate 2
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    picker = _plate_prompts(adapter)
    assert len(picker) == 1
    assert picker[0]['choices'][0] == 'Plate 1: Part 1 · white PLA · ~1h 0m'
    assert picker[0]['choices'][1] == 'Plate 2: Part 2 · white PLA · ~2h 0m'
    assert picker[0]['choices'][2] == 'Cancel'
    assert len(env.starts) == 1 and env.starts[0]['part_id'] == 'plate2'
    assert Path(env.starts[0]['gcode']).name == 'plate_2.gcode'
    # The only bed-clear confirmation is the single "Slice and print now" choice,
    # on the one question that says pressing it confirms the bed is clear.
    assert not any(print_next.START_LABEL in q['choices'] for q in adapter.questions)
    assert sum('Slice and print now' in q['choices'] for q in adapter.questions) == 1
    assert sum(prepared_intake.BED_CLEAR_NOTE in q['question'] for q in adapter.questions) == 1
    assert not any('/print-next' in m for m in adapter.sent)


def test_split_print_now_first_plate_default_order(env, monkeypatch):
    event = _split_env(env, monkeypatch, 'pick-first')
    adapter = Adapter([1, 0, 0, 0, 0])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert [t['part_id'] for t in env.starts] == ['plate1']


def test_split_slice_only_starts_nothing_until_pick_and_one_confirm(env, monkeypatch):
    event = _split_env(env, monkeypatch, 'slice-only-split')
    adapter = Adapter([1, 0, 0, 1, 1, 2])  # slice only, plate 2, then Done at the single confirm
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert env.starts == [] and result['reason'] == 'operator did not start the sliced plate'
    # #1443: the single confirm is the slice-only delivery menu; its question still names the plate.
    from print_handy.core import delivery
    confirms = [q for q in adapter.questions
                if q['choices'] == [print_next.START_LABEL, 'Send the files here', delivery.DONE_LABEL]]
    assert len(confirms) == 1 and 'plate 2 of 2' in confirms[0]['question']
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert receipt['status'] == 'SLICED_NOT_STARTED' and receipt['first_plate'] == 'plate2'


def test_split_slice_only_picker_cancel_starts_nothing(env, monkeypatch):
    event = _split_env(env, monkeypatch, 'slice-only-cancel')
    adapter = Adapter([1, 0, 0, 1, 2])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    assert env.starts == []
    assert not any(q['choices'] == [print_next.START_LABEL, print_next.CANCEL_LABEL] for q in adapter.questions)


def test_single_plate_has_no_picker(env):
    adapter, _result, _receipt = run_flow(env, [2, 0, 0])
    assert _plate_prompts(adapter) == [] and len(env.starts) == 1


@pytest.mark.parametrize('job, expected', [
    ({}, True),
    ({'audit': {'plates': 1}, 'color_decisions': {'mode': 'single_color'}}, True),
    ({'audit': {'plates': 2}}, False),
    ({'color_decisions': {'mode': 'per_part'}}, False),
    ({'plate_mode': 'separate'}, False),
    ({'full_size_split_plan': {'plates': [['a'], ['b']]}}, False),
])
def test_copies_supported_only_for_single_plate_jobs(job, expected):
    assert jobs_slice.copies_supported(job) is expected


def test_per_part_job_is_never_offered_copies(env, monkeypatch):
    """#37: only the single plate path clones copies, so per-part intake must not ask for a count."""
    from print_handy.core import orca_adapter
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda path, st, **kw: 3)
    # Per-part mode, both parts on the first slot, slice only, then decline start.
    adapter, result, receipt = run_flow(env, [0, 0, 0, 1, 1], mid='per-part-copies')
    assert not any('How many copies' in q['question'] for q in adapter.questions)
    assert any(text.startswith('Printing one copy.') for text in adapter.sent)
    assert receipt['copies'] == 1


def test_stop_during_a_long_step_cancels_it_and_leaves_nothing_running():
    """#61: Stop on a progress message cancels the running step and raises Stopped."""
    import threading
    from tools import clarify_gateway as cm

    class Live:
        def __init__(self):
            self.cid = None

        async def send_clarify(self, **kw):
            self.cid = kw['clarify_id']
            return S(success=True)

        async def send(self, **kw):
            self.status = kw['content']
            return S(success=True)

    started = threading.Event()
    finished = threading.Event()

    async def slow():
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            finished.set()

    adapter = Live()

    async def run():
        task = asyncio.ensure_future(prepared_intake._with_stop(
            adapter, S(chat_id='stop-mid-step'), 'stop-mid-step', None,
            'Uploading to the printer. Press Stop to cancel before it starts.', slow(), allow_stop=True))
        for _ in range(200):
            if started.is_set() and adapter.cid:
                break
            await asyncio.sleep(0.01)
        assert adapter.cid, 'the Stop button was never registered'
        assert cm.resolve_gateway_clarify(adapter.cid, prepared_intake.STOP_LABEL)
        with pytest.raises(prepared_intake.Stopped):
            await task

    asyncio.run(run())
    assert started.is_set()
    assert finished.wait(2), 'the cancelled step was still running'


def test_status_only_work_returns_without_registering_a_stop_prompt():
    """Status-only fit work must not create an interactive Stop prompt."""
    import time as _time

    class Live:
        def __init__(self):
            self.cid = None
            self.status = None

        async def send_clarify(self, **kw):
            self.cid = kw['clarify_id']
            return S(success=True)

        async def send(self, **kw):
            self.status = kw['content']
            return S(success=True)

    async def quick():
        await asyncio.sleep(0.01)
        return {'fits': True, 'copies': 1}

    adapter = Live()

    async def run():
        return await asyncio.wait_for(prepared_intake._with_stop(
            adapter, S(chat_id='no-press'), 'no-press', None,
            'Checking whether it fits the bed. Press Stop to cancel.', quick()), 5)

    started = _time.monotonic()
    assert asyncio.run(run()) == {'fits': True, 'copies': 1}
    assert adapter.cid is None, 'status-only work must not register a Stop prompt'
    assert adapter.status == 'Checking whether it fits the bed.'
    assert _time.monotonic() - started < 5


def test_work_error_surfaces_without_a_stop_press():
    """A failing step must raise its own error promptly, not hang behind the Stop button."""
    class Live:
        async def send_clarify(self, **kw):
            return S(success=True)

    async def boom():
        raise ValueError('model is larger than the bed')

    async def run():
        return await asyncio.wait_for(prepared_intake._with_stop(
            Live(), S(chat_id='no-press-err'), 'no-press-err', None, 'Checking. Press Stop to cancel.', boom()), 5)

    with pytest.raises(ValueError, match='larger than the bed'):
        asyncio.run(run())


def _box_stl(path, width, depth, height):
    vertices = [(0, 0, 0), (width, 0, 0), (width, depth, 0), (0, depth, 0),
                (0, 0, height), (width, 0, height), (width, depth, height), (0, depth, height)]
    faces = [(0, 1, 2), (0, 2, 3), (4, 6, 5), (4, 7, 6),
             (0, 4, 5), (0, 5, 1), (1, 5, 6), (1, 6, 2),
             (2, 6, 7), (2, 7, 3), (3, 7, 4), (3, 4, 0)]
    path.write_text('solid box\n' + ''.join(
        'facet normal 0 0 0\nouter loop\n' + ''.join(
            f'vertex {vertices[index][0]} {vertices[index][1]} {vertices[index][2]}\n' for index in face)
        + 'endloop\nendfacet\n' for face in faces) + 'endsolid box\n')


def _run_small_stl_upload(env, monkeypatch, unit_pick):
    setattr_bound(monkeypatch, jobs_audit, 'audit', lambda path: {
        'plates': 1, 'size_x': '5', 'size_y': '2', 'size_z': '2'})
    drop = env.tmp / 'pin.stl'
    _box_stl(drop, 5, 2, 2)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='m-unit', text='', media_urls=[str(drop)])
    # picks: unit answer, filament slot, slice only, then Done on the delivery menu
    adapter = Adapter([unit_pick, 0, 1, 2])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    job = json.loads(Path(receipt['job_json']).read_text())
    return adapter, receipt, job


def test_small_stl_upload_asks_units_and_mm_answer_stays_authored_size(env, monkeypatch):
    adapter, receipt, job = _run_small_stl_upload(env, monkeypatch, 0)
    assert 'do not record units' in adapter.questions[0]['question']
    assert adapter.questions[0]['choices'][0].startswith('Millimeters')
    assert job['unit_decision']['units'] == 'mm'
    assert job['unit_decision']['source_sha256'] == gcode_artifact.file_sha256(job['downloaded_file'])
    assert job['unit_provenance']['source'] == 'user_confirmation'
    assert receipt['unit_decision']['units'] == 'mm'
    assert 'auto_scale' not in job and 'scale' not in job
    assert env.starts == [] and receipt['status'] == 'SLICED_NOT_STARTED'


def test_small_stl_upload_inch_answer_records_25_4_provenance(env, monkeypatch):
    adapter, receipt, job = _run_small_stl_upload(env, monkeypatch, 1)
    assert job['unit_decision']['units'] == 'inch'
    assert job['unit_provenance'] == {'units': 'inch', 'source': 'user_confirmation',
                                      'original_mm': [5.0, 2.0, 2.0], 'factor': 25.4}
    assert receipt['unit_decision']['units'] == 'inch'


def test_preview_names_the_selected_printer_not_a_hard_coded_model(monkeypatch):
    # #273: the summary said "The AD5X figure after slicing" on a Bambu A1.
    job = {'title': 'Cavaletti', 'summary': 'A stackable cavaletti.', 'printer_model': 'bambulab.a1'}
    text = prepared_intake.preview_sentence(job, {**AD5X_ROW, 'site_printer': 'P2S'})
    assert 'figure after slicing' not in text
    assert 'AD5X' not in text



def test_deterministic_slice_refusal_explains_and_offers_the_one_tap_fix(env, monkeypatch):
    # Live 2026-10-29: an unconfirmed slot refused the slice, chat said only
    # "did not work ... PB_SLICING_UNKNOWN" and the blind retry failed the same way.
    from print_handy.core import slice_refusal
    real_slice = jobs_slice.slice_job
    calls, fixes = [], []

    def refuse_once(job_path, *args, **kwargs):
        calls.append(str(job_path))
        if len(calls) == 1:
            raise slice_refusal.unconfirmed_slot_color(
                1, {'spoolman_id': 16, 'material': 'PLA', 'name': 'Matte white PLA', 'hex': 'FFFFFF'},
                'selected IFS slot 1 is unverified or its material/spool mapping differs')
        return real_slice(job_path, *args, **kwargs)

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', refuse_once)
    monkeypatch.setattr(slice_refusal, 'apply_fix', lambda fix, **kw: fixes.append(fix) or 'ok')
    adapter, result, receipt = run_flow(env, [2, 0, 0, 0, 0], mid='refusal-fixed')
    asked = [q for q in adapter.questions if 'never confirmed' in q['question']]
    assert len(asked) == 1
    question = asked[0]['question']
    assert 'Slot 1 (Matte white PLA)' in question and 'Is Matte white PLA loaded in slot 1?' in question
    assert 'PH_SLICING_CONFIGURATION' in question and 'UNKNOWN' not in question
    assert asked[0]['choices'] == ['Yes, slot 1 has it: slice', 'No, cancel']
    assert fixes == [{'kind': 'confirm_slot_color', 'slot': '1', 'hex': 'FFFFFF'}]
    assert len(calls) == 2 and receipt['status'] == 'STARTED'


def test_slice_refusal_without_a_safe_fix_says_why_and_offers_no_blind_retry(env, monkeypatch):
    from print_handy.core import slice_refusal
    calls = []

    def refuse(job_path, *args, **kwargs):
        calls.append(str(job_path))
        raise slice_refusal.unconfirmed_slot_color(2, {'material': 'PLA'}, 'IFS slot color/material mapping is unverified')

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', refuse)
    adapter, result, receipt = run_flow(env, [2, 0, 0], mid='refusal-plain')
    assert len(calls) == 1
    assert not [q for q in adapter.questions if q['choices'][0] == 'Retry slice once (no print)']
    said = '\n'.join(adapter.sent)
    assert 'Slot 2 (PLA) has no spool recorded' in said and 'PH_SLICING_CONFIGURATION' in said
    assert result['action'] == 'skip' and env.starts == []


def test_slice_refusal_crosses_the_worker_boundary_as_data():
    from print_handy.core import slice_refusal
    original = slice_refusal.unconfirmed_slot_color(
        3, {'spoolman_id': 4, 'material': 'PETG', 'name': 'Galaxy PETG'}, 'technical')
    back = slice_refusal.from_dict(json.loads(json.dumps(original.as_dict())))
    assert str(back) == 'technical' and back.plain == original.plain and back.fix == original.fix
    assert '#9E9E9E' in back.plain  # an unreadable name says the neutral default out loud


def test_failed_first_slice_does_not_show_doomed_ready_prompt(env, monkeypatch):
    from print_handy.core.slice_failure import SliceFailure

    def fail(*args, **kwargs):
        raise SliceFailure('SECRET timeout', kind='timeout', slicer='OrcaSlicer')

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fail)
    from print_handy.core import background_slice
    held_init = background_slice.BackgroundSlice.__init__

    def released_init(runner):
        held_init(runner)
        runner.release.set()

    monkeypatch.setattr(background_slice.BackgroundSlice, '__init__', released_init)
    adapter, result, receipt = run_flow(env, [2, 0, 0, 0], mid='failed-first-slice-no-ready')
    assert not any(q['question'].startswith('Ready to slice') for q in adapter.questions)
    assert result['action'] == 'skip'
    assert receipt['status'] == 'SLICE_FAILED'
    assert 'slice_approval' not in receipt
    assert 'time limit' in '\\n'.join(adapter.sent)
    assert env.starts == []


@pytest.mark.parametrize('copies', [1, 2])
@pytest.mark.parametrize('worker_roundtrip', [False, True])
@pytest.mark.parametrize('kind,phrase,retryable', [
    ('engine', 'OrcaSlicer failed or produced no usable G-code', False),
    ('guard', 'safety check rejected', False),
    ('layout', 'copies could not be placed', False),
    ('recipe', 'settings changed', False),
    ('timeout', 'time limit', True),
    ('pid', 'process limit', False),
    ('unknown', 'could not identify the cause', True),
])
def test_slice_failure_journey_reports_cause_and_remedy(env, monkeypatch, copies, worker_roundtrip,
                                                      kind, phrase, retryable):
    from print_handy.core import orca_adapter, slice_failure, worker_errors
    from print_handy.core.resources import ResourceLimitError
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', lambda *a, **k: 7)
    calls = []
    error = (ResourceLimitError('container is at its process limit SECRET') if kind == 'pid' else
             RuntimeError('SECRET unknown') if kind == 'unknown' else
             slice_failure.SliceFailure('Pre-slice guard blocked: nozzle temperature too high', kind=kind)
             if kind == 'guard' else
             slice_failure.SliceFailure('SECRET raw detail', kind=kind, slicer='OrcaSlicer'))

    def fail(job_path, copies=None, **kwargs):
        calls.append(copies or 1)
        # A partial artifact must not survive any of these failure paths.
        folder = Path(job_path).parent / 'sliced'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'partial.gcode').write_text('unusable')
        raise (worker_errors.decode(json.loads(json.dumps(worker_errors.encode(error))))
               if worker_roundtrip else error)

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fail)
    # One color, slot, quantity, Slice and print now; cancel the optional retry.
    # A spare Cancel also lets this test fail on the released handler's actual
    # generic message, rather than failing because its blind retry exhausted picks.
    adapter, result, receipt = run_flow(env, [2, 0, copies - 1, 0, 1],
                                      mid=f'failure-{kind}-{copies}-{worker_roundtrip}')
    posts = '\n'.join(adapter.sent + [q['question'] for q in adapter.questions])
    assert phrase in posts and 'SECRET' not in posts
    remedy = {'pid': '--pids-limit', 'recipe': 'Prepare the saved model again',
              'layout': 'fewer copies', 'guard': 'do not bypass',
              'engine': '/print-handy bundle', 'timeout': '/print-handy bundle',
              'unknown': '/print-handy bundle'}[kind]
    assert remedy in posts
    assert (kind == 'guard') == ('nozzle temperature too high' in posts)
    retry_questions = [q for q in adapter.questions if q['choices'][0] == 'Retry slice once (no print)']
    assert bool(retry_questions) is retryable
    assert calls == [copies] and env.starts == []
    assert receipt['uploaded'] is False and receipt['started'] is False
    assert receipt['slice_error'] == str(error)
    assert 'slice_approval' not in receipt and 'gcodes' not in receipt
    assert not list((env.tmp / 'archive').rglob('partial.gcode'))


def test_second_slice_failure_keeps_reference_and_diagnostics_step(env, monkeypatch):
    from print_handy.core.slice_failure import SliceFailure
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise SliceFailure('SECRET timeout', kind='timeout', slicer='OrcaSlicer')

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fail)
    adapter, result, receipt = run_flow(env, [2, 0, 0, 0], mid='retry-fails-helpfully')
    final = adapter.sent[-1]
    assert 'The one retry also failed' in final and 'time limit' in final
    assert '/print-handy bundle' in final and 'PH_SLICING_TRANSIENT' in final
    assert 'SECRET' not in final and 'retry the slice once' not in final
    assert len(calls) == 2 and env.starts == []
    assert receipt['status'] == 'SLICE_FAILED' and 'slice_approval' not in receipt


def test_retry_clears_the_first_failure_record_and_replaces_it_on_a_second_failure(env, monkeypatch):
    from print_handy.core.slice_failure import SliceFailure
    real_slice = jobs_slice.slice_job
    calls = []

    def once_then_ok(job_path, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise SliceFailure('x', kind='timeout', slicer='OrcaSlicer')
        return real_slice(job_path, *args, **kwargs)

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', once_then_ok)
    adapter, result, receipt = run_flow(env, [2, 0, 0, 0, 0], mid='retry-clears-failure')
    assert len(calls) == 2 and receipt['status'] == 'STARTED'
    assert 'failure' not in receipt and 'slice_error' not in receipt


def test_second_slice_failure_replaces_the_first_failure_record(env, monkeypatch):
    from print_handy.core.slice_failure import SliceFailure
    errors = [SliceFailure('x', kind='timeout', slicer='OrcaSlicer'),
              SliceFailure('x', kind='engine', slicer='OrcaSlicer', signature='model_unreadable')]

    def fail(*args, **kwargs):
        raise errors.pop(0)

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', fail)
    adapter, result, receipt = run_flow(env, [2, 0, 0, 0], mid='retry-replaces-failure')
    assert receipt['status'] == 'SLICE_FAILED'
    assert receipt['failure']['signature'] == 'model_unreadable' and receipt['failure']['stage'] == 'parse'


# --- multi-file models: file-list site files are parts of one model, printed together ---

UNO_FILES = ['UNO - cap-sign-1.stl', 'UNO - container-1.stl', 'UNO - uno-latch-1.stl', 'UNO - cap-nosign-1.stl']


@pytest.fixture
def ask_which_parts():
    """[discord] ask_which_parts on: the "Print all N / Choose files" question
    is asked again (by default every distinct part prints without it)."""
    from print_handy.runtime import _config
    saved = _config._override
    base = _config.cfg()
    _config.set_override(dict(base, discord=dict(base.get("discord") or {}, ask_which_parts=True)))
    yield
    _config.set_override(saved)


def _parts_model(env, monkeypatch, names, answers, typed=None, size=None):
    """A Printables model whose files are tiny STL boxes (or a 3MF); returns adapter, downloads, JOB.json."""
    from .test_model_parts import cube_stl
    monkeypatch.setattr(jobs_sources, 'printables_inventory', lambda url: {
        'site': 'printables', 'slug': 'uno-box', 'title': 'Rugged box for UNO game cards', 'model_id': 1875711,
        'sources': [{'id': 100 + i, 'name': n, 'kind': 'stls'} for i, n in enumerate(names)]})
    downloads = []

    def download(job, chosen, dest):
        downloads.append(chosen['name'])
        if chosen['name'].endswith('.3mf'):
            return _copy(env.tmp / 'source.3mf', dest)
        return cube_stl(Path(dest) / chosen['name'], size or (30 + 5 * len(downloads), 20, 10))
    monkeypatch.setattr(jobs_sources, 'printables_download', download)

    class Typed(Adapter):
        async def send_clarify(self, **kw):
            self.questions.append(kw)
            import tools.clarify_gateway as cm
            if typed and kw['question'].startswith('Which files should I print?'):
                cm.resolve_gateway_clarify(kw['clarify_id'], typed)
            else:
                cm.resolve_gateway_clarify(kw['clarify_id'], kw['choices'][next(self.picks)])
            return S(success=True)
    adapter = Typed(answers)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='uno',
              text='https://www.printables.com/model/1875711-rugged-box-for-uno-game-cards')
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    jobs = list((env.tmp / 'archive').glob('*/JOB.json'))
    return adapter, downloads, (json.loads(jobs[0].read_text()) if jobs else None)


def test_uno_link_prints_all_parts_and_asks_only_which_cap(env, monkeypatch):
    # no sign, then one color for everything, slot 1, then cancel at the final question.
    adapter, downloads, job = _parts_model(env, monkeypatch, UNO_FILES, [1, 1, 0, 3])
    first = adapter.questions[0]
    assert first['question'] == ('This model has 4 files that print together: container, latch and a cap in 2 '
                                 "versions. I'll put them on one job, one of each. Which cap?")
    assert first['choices'][:3] == ['sign', 'no sign', 'Choose files']
    assert not any('profile' in q['question'] for q in adapter.questions)
    assert sorted(downloads) == ['UNO - cap-nosign-1.stl', 'UNO - container-1.stl', 'UNO - uno-latch-1.stl']
    assert [r['name'] for r in job['selected_sources']] == ['UNO - container-1.stl', 'UNO - uno-latch-1.stl',
                                                           'UNO - cap-nosign-1.stl']
    assert all(Path(r['downloaded_file']).is_file() for r in job['selected_sources'])
    assert job['selected_source']['kind'] == 'parts'
    assert job['downloaded_file'].endswith('uno-box-parts.3mf') and Path(job['downloaded_file']).is_file()
    assert sorted(job['combined_objects']) == ['UNO - cap-nosign-1', 'UNO - container-1', 'UNO - uno-latch-1']
    assert len(job['color_manifest']['parts']) == 3
    assert any('Inspected 3 parts' in q['question'] for q in adapter.questions)
    assert any('I will print these files together: UNO - container-1, UNO - uno-latch-1 and UNO - cap-nosign-1.' in t
               for t in adapter.sent)


def test_parts_without_versions_offer_all_or_choose_files(env, monkeypatch, ask_which_parts):
    adapter, downloads, job = _parts_model(env, monkeypatch, ['arm_left.stl', 'arm_right.stl', 'base.stl'],
                                           [0, 1, 0, 3])
    assert adapter.questions[0]['choices'][:2] == ['Print all 3', 'Choose files']
    assert 'arm left, arm right and base' in adapter.questions[0]['question']
    # The files download in parallel (#2170), so the download calls may land
    # in any order; the job keeps the files in the model's order.
    assert sorted(downloads) == ['arm_left.stl', 'arm_right.stl', 'base.stl']
    assert [r['name'] for r in job['selected_sources']] == ['arm_left.stl', 'arm_right.stl', 'base.stl']


def _unit_questions(adapter):
    return [q for q in adapter.questions if 'do not record units' in q['question']]


def test_tiny_stl_parts_ask_inch_or_mm_once_for_the_set(env, monkeypatch, ask_which_parts):
    adapter, downloads, job = _parts_model(env, monkeypatch, ['arm_left.stl', 'arm_right.stl', 'base.stl'],
                                           [0, 1, 0, 0, 3], size=(3, 2, 1))
    asked = _unit_questions(adapter)
    assert len(asked) == 1 and 'One answer covers all the STL files' in asked[0]['question']
    assert asked[0]['choices'][:2] == ['Millimeters — print at 3 x 2 x 1 mm', 'Inches — print at 76.2 x 50.8 x 25.4 mm']
    assert job['unit_provenance']['units'] == 'inch' and job['unit_provenance']['factor'] == 25.4
    from .test_model_parts import _objects
    sizes = sorted(round(o['box'][1] - o['box'][0], 1) for o in _objects(job['downloaded_file']))
    assert sizes == [76.2, 76.2, 76.2]


def test_tiny_stl_parts_answered_millimeters_stay_small(env, monkeypatch):
    adapter, downloads, job = _parts_model(env, monkeypatch, ['arm_left.stl', 'arm_right.stl'],
                                           [0, 0, 0, 0, 3], size=(3, 2, 1))
    assert len(_unit_questions(adapter)) == 1 and job['unit_provenance']['units'] == 'mm'
    from .test_model_parts import _objects
    assert {round(o['box'][1] - o['box'][0], 1) for o in _objects(job['downloaded_file'])} == {3.0}


def test_normal_sized_stl_parts_do_not_ask_about_units(env, monkeypatch):
    adapter, downloads, job = _parts_model(env, monkeypatch, UNO_FILES, [1, 1, 0, 3])
    assert not _unit_questions(adapter) and 'unit_provenance' not in job


def test_choose_files_takes_typed_numbers(env, monkeypatch):
    adapter, downloads, job = _parts_model(env, monkeypatch, UNO_FILES, [2, 1, 0, 3], typed='2 3')
    assert adapter.questions[1]['question'].startswith('Which files should I print?')
    assert '4. UNO - cap-nosign-1.stl' in adapter.questions[1]['question']
    assert sorted(downloads) == ['UNO - container-1.stl', 'UNO - uno-latch-1.stl']  # parallel (#2170)
    assert [r['name'] for r in job['selected_sources']] == ['UNO - container-1.stl', 'UNO - uno-latch-1.stl']


def test_choose_files_one_button_is_the_old_single_file_path(env, monkeypatch):
    # Choose files, then the "2: UNO - container-1.stl" button: one download, no combined project.
    adapter, downloads, job = _parts_model(env, monkeypatch, UNO_FILES, [2, 1, 0, 3])
    assert downloads == ['UNO - container-1.stl']
    assert 'selected_sources' not in job
    assert job['selected_source']['name'] == 'UNO - container-1.stl'
    assert job['downloaded_file'].endswith('UNO - container-1.stl')


def test_one_3mf_among_stls_is_preferred(env, monkeypatch):
    adapter, downloads, job = _parts_model(env, monkeypatch, ['uno box.3mf', 'container.stl', 'lid.stl'], [0, 1, 0, 3])
    first = adapter.questions[0]
    assert first['question'].startswith('This model has a 3MF project, uno box.3mf, and 2 STL files.')
    assert first['choices'][:3] == ['Use uno box.3mf', 'Print the STL files', 'Choose files']
    assert downloads == ['uno box.3mf']
    assert 'selected_sources' not in job


def test_a_file_already_downloaded_for_an_earlier_parts_job_is_reused(tmp_path, monkeypatch):
    from .test_model_parts import cube_stl
    setattr_bound(monkeypatch, jobs_common, 'ARCHIVE', tmp_path)
    part = cube_stl(tmp_path / 'old' / 'source' / 'parts' / '2' / 'lid.stl')
    (tmp_path / 'old' / 'JOB.json').write_text(json.dumps({
        'site': 'printables', 'model_id': 7, 'selected_source': {'kind': 'parts', 'name': 'x-parts.3mf'},
        'downloaded_file': str(tmp_path / 'old' / 'source' / 'x-parts.3mf'),
        'selected_sources': [{'id': 5, 'name': 'lid.stl', 'downloaded_file': str(part)}]}))
    assert jobs_sources._cached_source('printables', 'id', 5, 7) == part
    assert jobs_sources._cached_source('printables', 'id', 6, 7) is None


def _slice_for_creator5_pro(monkeypatch, material=None):
    inner = jobs_slice.slice_job

    def slice_for_creator5_pro(job_path, recipe_sha256=None):
        out = inner(job_path, recipe_sha256=recipe_sha256)
        data = json.loads(Path(job_path).read_text())
        data['printer_model'] = 'flashforge.creator5_pro'
        if material:
            for pick in (data.get('color_decisions') or {}).get('choices', {}).values():
                pick['material'] = material
            if data.get('filament_selection'):
                data['filament_selection']['material'] = material
        jobs_store.write_job(Path(job_path).parent, data)
        return out

    setattr_bound(monkeypatch, jobs_slice, 'slice_job', slice_for_creator5_pro)


def test_start_question_carries_the_thermal_facts_of_the_sliced_printer(env, monkeypatch):
    # #720: the live intake shows the registry thermal facts with the estimate on the
    # start question when the material needs an enclosure; a job that names no
    # registered model shows none.
    _slice_for_creator5_pro(monkeypatch, material='ABS')
    adapter, result, receipt = run_flow(env, [2, 0, 1, 2])  # slice only, then Done on the delivery menu
    # #1443: the thermal facts ride the slice-only delivery menu's question (the
    # breakdown plus the start question), not the menu's "Anything else" repeat.
    start_question = next(q['question'] for q in adapter.questions
                          if 'Start this exact plate?' in q['question'])
    assert 'Thermal: enclosure enclosed' in start_question
    # #740: chamber control is verified for the Creator 5 Pro ZMod record.
    assert 'active control supported' in start_question
    assert env.starts == []


def test_start_question_has_no_thermal_lines_for_a_material_without_enclosure_needs(env, monkeypatch):
    # Nov 2026 channel: "Thermal: ... provenance ... mapping fan_generic fanM106"
    # on every PLA start question was debug output, not a decision.
    _slice_for_creator5_pro(monkeypatch)
    adapter, result, receipt = run_flow(env, [2, 0, 1, 1])
    assert 'Thermal:' not in adapter.questions[-1]['question']


def test_start_question_has_no_thermal_lines_without_a_registered_model(env):
    adapter, result, receipt = run_flow(env, [2, 0, 1, 1])
    assert 'Thermal:' not in adapter.questions[-1]['question']


# --- #839: oversize inch answer is a choice, not a cancel -------------------

def _run_oversize_stl_upload(env, monkeypatch, picks, fit_fraction=0.86):
    from print_handy.core import orca_adapter
    setattr_bound(monkeypatch, jobs_audit, 'audit', lambda path: {
        'plates': 1, 'size_x': '9', 'size_y': '9', 'size_z': '9'})
    monkeypatch.setattr(orca_adapter, 'largest_fitting_fraction',
                        lambda path, st, factor, **kw: fit_fraction)
    drop = env.tmp / 'block.stl'
    _box_stl(drop, 9, 9, 9)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='m-inch-big', text='', media_urls=[str(drop)])
    adapter = Adapter(picks)
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    job = json.loads(Path(receipt['job_json']).read_text())
    return adapter, result, receipt, job


def test_inch_fit_search_is_a_serialized_slicer_worker_step():
    # #839 Codex: the inch fit search runs Orca, so it must go through the
    # owned worker's SLICER lane like the other fit searches — inline it can
    # overlap another slice on the Flatpak Orca deployment and collide.
    from print_handy.core import heavy_worker
    entry = ('orca_adapter', 'largest_fitting_fraction')
    assert entry in intake_worker._OFFLOAD
    assert entry in intake_worker._SLICER_STEPS
    assert entry in heavy_worker.ALLOWED


def test_oversize_inch_answer_offers_mm_scale_and_cancel(env, monkeypatch):
    adapter, result, receipt, job = _run_oversize_stl_upload(env, monkeypatch, [1, 0, 0, 1, 2])
    question = adapter.questions[1]
    assert '228.6' in question['question'] and '220 x 220' in question['question']
    assert question['choices'] == ['Use mm instead', 'Scale to 86%', 'Cancel']
    # Picking mm re-records the decision; the job was never cancelled.
    assert job['unit_decision']['units'] == 'mm'
    assert 'scale' not in job
    assert receipt['status'] == 'SLICED_NOT_STARTED'


def test_oversize_inch_scale_choice_records_the_converted_scale(env, monkeypatch):
    adapter, result, receipt, job = _run_oversize_stl_upload(env, monkeypatch, [1, 1, 0, 1, 2])
    assert job['unit_decision']['units'] == 'inch'
    assert job['scale'] == round(25.4 * 0.86, 6)  # the fitted fraction of the inch size
    assert receipt['scale'] == job['scale']
    assert receipt['status'] == 'SLICED_NOT_STARTED'


def test_oversize_inch_cancel_is_the_only_cancelling_choice(env, monkeypatch):
    adapter, result, receipt, job = _run_oversize_stl_upload(env, monkeypatch, [1, 2])
    assert receipt['status'] == 'CANCELLED_OVERSIZED'
    assert result['reason'] == 'inch-confirmed model exceeds printer volume'
    assert any(m == 'Print cancelled. Nothing was sliced, uploaded, or started.' for m in adapter.sent)


def test_oversize_inch_without_a_fitting_scale_offers_no_scale_button(env, monkeypatch):
    adapter, result, receipt, job = _run_oversize_stl_upload(
        env, monkeypatch, [1, 1], fit_fraction=None)
    assert adapter.questions[1]['choices'] == ['Use mm instead', 'Cancel']
    assert receipt['status'] == 'CANCELLED_OVERSIZED'


# --- #839: fit failure wording and the spool projection warning -------------

def test_fit_failure_names_the_measured_extent_and_usable_area():
    job = {'title': 'Widget', 'selected_source': {'title': 'plate one'},
           'audit': {'mesh_audit': {'dimensions_mm': [250.0, 100.0, 20.0]}}}
    text = intake_fit_flow._fit_failure(job, 0)
    assert '(250 x 100 mm vs usable 204 x 204 mm)' in text


def test_fit_failure_without_measurements_keeps_the_plain_text():
    text = intake_fit_flow._fit_failure({'title': 'Widget', 'selected_source': {}}, 0)
    assert 'vs usable' not in text and 'calculated capacity is 0 copy' in text


def _patch_projection(monkeypatch, fetch_failed=False, *, usage=None, weights=None, projection=None,
                      formatted=None):
    # Production-shaped stubs on the real modules _spool_projection_text
    # reads (#839 Codex): intake_spool_weights does not raise when Spoolman
    # is down — it falls back to the cached weights and flags the failure.
    def cached_weights(state, ids, fetch):
        result = jobs_prompts.IntakeSpoolWeights({5: 250.0})
        result.fetch_failed = fetch_failed
        return result
    monkeypatch.setattr(jobs_prompts, 'filament_usage_by_selection',
                        usage or (lambda job, manifest: [({'spoolman_id': 5}, None)]))
    monkeypatch.setattr(jobs_prompts, 'intake_spool_weights', weights or cached_weights)
    monkeypatch.setattr(jobs_prompts, 'intake_spool_projection', projection or (lambda *a, **k: []))
    monkeypatch.setattr(jobs_prompts, 'format_spool_projection', formatted or (lambda *a, **k: 'projection'))
    monkeypatch.setattr(jobs_store, '_job_adapter', lambda job: S(multi_tool=False, tool_based=False))


def test_spool_projection_warns_when_the_weights_are_cached_not_live(monkeypatch):
    from print_handy.core import printer_state
    monkeypatch.setattr(printer_state, 'spoolman_url', lambda st=None: 'http://spoolman.test:8000')
    _patch_projection(monkeypatch, fetch_failed=True)
    text = asyncio.run(prepared_intake._spool_projection_text({}, {}, {}, 1))
    # The cached amounts are still shown, but named as cached — never
    # presented as a live check that found enough filament.
    assert text.startswith('projection')
    assert "Spoolman didn't answer" in text and 'last recorded' in text


def test_spool_projection_uses_larger_sliced_support_variant_for_single_spool(monkeypatch):
    from print_handy.core import printer_state
    from print_handy.runtime import discord_print_summary as dps
    monkeypatch.setattr(printer_state, 'spoolman_url', lambda st=None: '')
    monkeypatch.setattr(dps, 'plate_estimates', lambda job: [{'basis': 'sliced', 'filament_g': job['grams']}])
    manifest = {'filament_stats': {'total_g': 14.8, 'estimated': True}}
    selection = {'slot': 4, 'spoolman_id': 5, 'color': 'dark green', 'material': 'PLA'}

    def usage(job, current_manifest):
        return [(selection, current_manifest['filament_stats']['total_g'])]

    def projection(job, weights, current_manifest, copies=1):
        grams = usage(job, current_manifest)[0][1] * copies
        return [{'slot': 4, 'color': 'dark green', 'material': 'PLA', 'spoolman_id': 5,
                 'estimated_used_g': round(grams, 1), 'remaining_g': 165.4,
                 'projected_remaining_g': round(165.4 - grams, 1)}]

    _patch_projection(
        monkeypatch, usage=usage, weights=lambda *a: {5: 165.4}, projection=projection,
        formatted=lambda rows, **kw: f"Slot 4 dark green PLA: needs about {rows[0]['estimated_used_g']:g} g; spool has 165.4 g")
    text = asyncio.run(prepared_intake._spool_projection_text(
        {}, manifest, {}, 1, sliced_variants=({'grams': 26.67}, {'grams': 22.14})))
    assert 'needs about 26.7 g' in text
    assert '14.8 g' not in text


def test_spool_projection_says_when_it_is_still_the_pre_slice_estimate(monkeypatch):
    # No usable sliced figure (the slices have no grams yet): the line keeps
    # the model estimate and says so, never passing it off as the slice.
    from print_handy.core import printer_state
    from print_handy.runtime import discord_print_summary as dps
    monkeypatch.setattr(printer_state, 'spoolman_url', lambda st=None: '')
    monkeypatch.setattr(dps, 'plate_estimates', lambda job: [{'basis': 'unknown', 'filament_g': None}])
    manifest = {'filament_stats': {'total_g': 14.8, 'estimated': True}}
    selection = {'slot': 4, 'spoolman_id': 5, 'color': 'dark green', 'material': 'PLA'}
    rows = [{'slot': 4, 'color': 'dark green', 'material': 'PLA', 'spoolman_id': 5,
             'estimated_used_g': 14.8, 'remaining_g': 165.4, 'projected_remaining_g': 150.6}]
    _patch_projection(
        monkeypatch, usage=lambda job, m: [(selection, m['filament_stats']['total_g'])],
        weights=lambda *a: {5: 165.4}, projection=lambda job, w, m, copies=1: rows,
        formatted=lambda rows, **kw: 'Slot 4 dark green PLA: needs about 14.8 g')
    text = asyncio.run(prepared_intake._spool_projection_text(
        {}, manifest, {}, 1, sliced_variants=({'grams': None},)))
    assert 'needs about 14.8 g' in text
    assert 'model estimate from before slicing' in text


def test_spool_projection_stays_quiet_without_spoolman(monkeypatch):
    from print_handy.core import printer_state
    monkeypatch.setattr(printer_state, 'spoolman_url', lambda st=None: '')
    _patch_projection(monkeypatch)
    text = asyncio.run(prepared_intake._spool_projection_text({}, {}, {}, 1))
    assert text == 'projection'


def test_spool_projection_uses_the_real_job_modules_and_collects_shortages(monkeypatch):
    # #1835 review: the helpers once called projection functions on
    # model_job after they had moved to jobs.prompts/jobs.store; the
    # fail-soft except hid the AttributeError, so every ready card lost the
    # projection and #1373 shortages. No stubs here: the real functions run.
    from print_handy.core import material_accept, printer_state
    monkeypatch.setattr(printer_state, 'spoolman_url', lambda st=None: '')
    job = {'color_decisions': {'mode': 'single_color', 'selection':
           {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10}}}
    manifest = {'filament_stats': {'total_g': 40}}
    st = {'filament_slots': {'1': {'spoolman_id': 10, 'remaining_grams': 100}}}
    shortages = []
    text = asyncio.run(prepared_intake._spool_projection_text(job, manifest, st, 3, shortages=shortages))
    assert text == 'Slot 1 white PLA: needs about 120 g; spool has 100 g, short by about 20 g.'
    assert shortages == [(material_accept.key('filament', 1, 10), 120.0)]


def test_slice_refusal_fix_failure_names_the_slot_and_the_real_remedy(env, monkeypatch):
    # #839: apply_fix only writes the local slot record, so the old text's
    # "Set the spool with /spool" named the wrong remedy. The failure post
    # names the slot and the /spool form that records its spool.
    from print_handy.core import slice_refusal
    real_slice = jobs_slice.slice_job
    calls = []

    def refuse_once(job_path, *args, **kwargs):
        calls.append(str(job_path))
        if len(calls) == 1:
            raise slice_refusal.unconfirmed_slot_color(
                1, {'spoolman_id': 16, 'material': 'PLA', 'name': 'Matte white PLA', 'hex': 'FFFFFF'},
                'selected IFS slot 1 is unverified or its material/spool mapping differs')
        return real_slice(job_path, *args, **kwargs)

    def broken_fix(fix, **kw):
        raise OSError('state file is read-only')
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', refuse_once)
    monkeypatch.setattr(slice_refusal, 'apply_fix', broken_fix)
    adapter, result, receipt = run_flow(env, [2, 0, 0, 0], mid='refusal-fix-fails')
    assert result['reason'] == 'slice refusal fix failed'
    said = '\n'.join(adapter.sent)
    assert 'slot 1' in said and '`/spool change 1 <spool#>`' in said
    assert 'Set the spool with `/spool`' not in said
    assert env.starts == []


def test_nozzle_fix_failure_posts_the_repair_reason_not_the_question_again(env, monkeypatch):
    # #2117: when the one-tap nozzle fix is refused, the chat says why (the repair's own reason and
    # recovery), not the fix's question a second time.
    from print_handy.core import hardware_repair, slice_refusal
    real_slice = jobs_slice.slice_job
    calls = []

    def refuse_once(job_path, *args, **kwargs):
        calls.append(str(job_path))
        if len(calls) == 1:
            raise slice_refusal.missing_nozzle('no nozzle diameter', printer_label='Snapmaker U1',
                                               printer_id='snapmaker-u1', moonraker_url='http://u1.test:7125')
        return real_slice(job_path, *args, **kwargs)

    reason = ("the printer's tools report different nozzle sizes (extruder 0.4 mm, extruder1 0.6 mm); "
              "mixed sizes are not supported yet (#2118)")

    def refused_fix(fix, **kw):
        raise hardware_repair.RepairError(reason)
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', refuse_once)
    monkeypatch.setattr(slice_refusal, 'apply_fix', refused_fix)
    adapter, result, receipt = run_flow(env, [0, 0, 0, 0], mid='nozzle-fix-fails')
    assert result['reason'] == 'slice refusal fix failed'
    said = '\n'.join(adapter.sent)
    assert 'could not be read or recorded' in said and 'mixed sizes are not supported yet' in said
    assert 'Read the nozzle size from the printer and record it?' not in said.split('could not be read')[-1]
    assert env.starts == []


def test_before_start_hook_runs_before_the_start_choice(env):
    """#903 / Codex P1 on #908: an edit carried beside the link applies to the
    prepared job before any slice is armed or the start choice is offered."""
    seen = []

    async def hook(job_path, job):
        seen.append(Path(job_path).is_file())
        return {'action': 'skip', 'reason': 'edit took over'}

    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='hook',
              text='https://www.printables.com/model/1-ghost shrink this by 20%')
    adapter = Adapter([2, 0])
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1,
                                                      before_start=hook))
    assert seen == [True]
    assert result == {'action': 'skip', 'reason': 'edit took over'}
    assert not any(q['question'].startswith('Ready to slice') for q in adapter.questions)
    assert env.sliced == [] and env.starts == []
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert receipt['status'] == 'EDITED' and not receipt['started']


def test_before_start_hook_returning_none_continues_the_intake(env):
    async def hook(job_path, job):
        return None

    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='hook2',
              text='https://www.printables.com/model/1-ghost')
    adapter = Adapter([2, 0, 3])
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1,
                                             before_start=hook))
    assert any(q['question'].startswith('Ready to slice') for q in adapter.questions)


def test_resumed_job_fit_probe_forwards_resumed_transforms(env, monkeypatch):
    from print_handy.core import orca_adapter
    calls = []

    def fake_capacity(path, st, **kw):
        calls.append(kw)
        return 2

    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity', fake_capacity)
    import zipfile
    dummy_file = env.tmp / 'ghost.3mf'
    with zipfile.ZipFile(dummy_file, 'w') as z:
        z.writestr('[Content_Types].xml', '<Types/>')
        z.writestr('3D/3dmodel.model', '<model/>')
    from print_handy.gcode import artifact as gcode_artifact
    from print_handy.jobs import audit as jobs_audit
    sha = gcode_artifact.file_sha256(dummy_file)
    setattr_bound(monkeypatch, jobs_audit, 'audit', lambda p: {'plates': 1, 'color_manifest': {'source_sha256': gcode_artifact.file_sha256(p), 'plates': 1}})
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='res1',
              text='https://www.printables.com/model/1-ghost')
    resumed = {
        'site': 'printables',
        'downloaded_file': str(dummy_file),
        'title': 'Ghost',
        'slug': 'ghost',
        'intake_id': 'saved_iid',
        'resumed_from': 'saved_iid',
        'sources': [{'name': 'ghost.3mf', 'path': str(dummy_file)}],
        'selected_source': {'name': 'ghost.3mf', 'path': str(dummy_file)},
        'audit': {'size_x': 50, 'size_y': 50, 'size_z': 50, 'color_manifest': {'source_sha256': sha, 'plates': 1}},
        'scale': 0.8,
        'orientation': {'rotation': [0, 0, 45], 'supports': True},
        'copies': 4,
    }
    adapter = Adapter([3])  # Cancel at ready question
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1, reuse=resumed))
    assert any(c.get('scale') == 0.8 and c.get('rotation') == [0, 0, 45] and c.get('supports') is True and c.get('copy_limit') == 16 for c in calls)


# --- #1008: multi-file attachments must use the exact file-list site pathway ---

def _uploaded_parts(env, names, answers, *, typed=None):
    """Saved Discord attachments, no site/API round trip; return JOB.json and chat flow."""
    from .test_model_parts import cube_stl
    uploads = [cube_stl(env.tmp / f"doc_{i:012x}_{name}", (30 + i * 5, 20, 10))
               for i, name in enumerate(names, 1)]

    class Typed(Adapter):
        async def send_clarify(self, **kw):
            self.questions.append(kw)
            import tools.clarify_gateway as cm
            if typed and kw['question'].startswith('Which files should I print?'):
                cm.resolve_gateway_clarify(kw['clarify_id'], typed)
            else:
                cm.resolve_gateway_clarify(kw['clarify_id'], kw['choices'][next(self.picks)])
            return S(success=True)

    adapter = Typed(answers)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='multipart-upload', text='', media_urls=list(map(str, uploads)))
    assert prepared_intake.model_files(event) == uploads
    asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    files = list((env.tmp / 'archive').glob('*/JOB.json'))
    return adapter, (json.loads(files[0].read_text()) if files else None)


def test_multiple_stl_attachments_are_one_project_and_preserve_left_right(env, monkeypatch, ask_which_parts):
    # _choose_files + _fetch_parts + single-color prep are shared with links.
    def no_site(*a, **kw):
        raise AssertionError('a local multi-file upload must not contact a model website')
    monkeypatch.setattr(jobs_sources, 'printables_inventory', no_site)
    monkeypatch.setattr(jobs_sources, 'printables_download', no_site)
    adapter, job = _uploaded_parts(env, ['arm_left.stl', 'arm_right.stl', 'base.stl'],
                                   [0, 1, 0, 3])
    assert job['site'] == 'upload' and job['source_kind'] == 'upload_group'
    assert [x['name'] for x in job['selected_sources']] == [
        'arm_left.stl', 'arm_right.stl', 'base.stl']
    assert len(job['combined_objects']) == 3
    assert Path(job['downloaded_file']).is_file()
    assert all(Path(x['downloaded_file']).is_file() for x in job['selected_sources'])
    assert adapter.questions[0]['choices'][:2] == ['Print all 3', 'Choose files']
    assert 'arm left, arm right and base' in adapter.questions[0]['question']


def test_two_uploads_with_the_same_name_stay_two_parts(env, monkeypatch):
    """Two attachments that share a file name (Discord keeps both, under
    different cache prefixes) are two components, each copied to its own
    folder, never one overwriting the other."""
    def no_site(*a, **kw):
        raise AssertionError('a local multi-file upload must not contact a model website')
    monkeypatch.setattr(jobs_sources, 'printables_inventory', no_site)
    monkeypatch.setattr(jobs_sources, 'printables_download', no_site)
    adapter, job = _uploaded_parts(env, ['arm.stl', 'arm.stl', 'base.stl'], [0, 1, 0, 3])
    names = [x['name'] for x in job['selected_sources']]
    assert names.count('arm.stl') == 2 and 'base.stl' in names
    copies = [Path(x['downloaded_file']) for x in job['selected_sources']]
    assert len(set(copies)) == 3 and all(p.is_file() for p in copies)
    assert len(job['combined_objects']) == 3
    assert [c['name'] for c in job['project']['components']].count('arm.stl') == 2


def test_uploaded_file_alternatives_are_selected_without_dropping_required_parts(env):
    adapter, job = _uploaded_parts(env, UNO_FILES, [1, 1, 0, 3])
    assert sorted(x['name'] for x in job['selected_sources']) == sorted([
        'UNO - cap-nosign-1.stl', 'UNO - container-1.stl', 'UNO - uno-latch-1.stl'])
    assert adapter.questions[0]['choices'][:3] == ['sign', 'no sign', 'Choose files']
    assert len(job['combined_objects']) == 3


def test_uploaded_file_choose_subgroup_by_typed_numbers(env):
    adapter, job = _uploaded_parts(env, UNO_FILES, [2, 1, 0, 3], typed='2 3')
    assert [x['name'] for x in job['selected_sources']] == [
        'UNO - container-1.stl', 'UNO - uno-latch-1.stl']


def test_multi_upload_inventory_refuses_missing_or_nonmodel_files(tmp_path):
    file1 = tmp_path / ('doc_' + '0' * 12 + '_left.stl')
    file2 = tmp_path / ('doc_' + '1' * 12 + '_right.3mf')
    file1.write_bytes(b'placeholder')
    file2.write_bytes(b'placeholder')
    event = S(media_urls=[str(file1), str(file2), str(tmp_path/'missing.stl'),
                          str(tmp_path/'notes.txt')])
    assert prepared_intake.model_files(event) == [file1, file2]
    job = prepared_intake.upload_job_set([file1, file2])
    assert [r['name'] for r in job['sources']] == ['left.stl', 'right.3mf']
    assert [r['path'] for r in job['sources']] == [str(file1), str(file2)]
    with pytest.raises(ValueError, match='must be existing'):
        prepared_intake.upload_job_set([file1, tmp_path/'missing.stl'])
    with pytest.raises(ValueError, match='no printable'):
        prepared_intake.upload_job_set([])


def test_single_upload_retains_its_legacy_job_shape(tmp_path):
    one = tmp_path / ('doc_' + 'a'*12 + '_lid.stl')
    one.write_bytes(b'placeholder')
    event = S(media_urls=[str(one)])
    assert prepared_intake.model_files(event) == [one]
    assert prepared_intake.upload_job_set([one]) == prepared_intake.upload_job(one)


# --- #1204 items 2 and 3: a ZIP and a multi-message collection reach the same project builder ---

def _source_zip(path, members):
    import zipfile
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return path


def _run_upload_event(env, media, answers, metadata=None, message_id='zip-upload'):
    adapter = Adapter(answers)
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id=message_id, text='', media_urls=[str(p) for p in media],
              metadata=dict(metadata or {}))
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, state(), env.root, timeout=1))
    files = list((env.tmp / 'archive').glob('*/JOB.json'))
    return adapter, result, (json.loads(files[0].read_text()) if files else None)


def test_source_zip_reaches_the_project_builder_with_only_printable_parts(env, monkeypatch, ask_which_parts):
    """A designer ZIP (three STL parts, a STEP, a reference envelope, a PNG,
    a README and a script) is the multi-file upload flow: the same chooser,
    combiner and project manifest, with only the printable parts."""
    from .test_model_parts import cube_stl
    def no_site(*a, **kw):
        raise AssertionError('a local ZIP must not contact a model website')
    monkeypatch.setattr(jobs_sources, 'printables_inventory', no_site)
    stls = {name: cube_stl(env.tmp / 'src' / name, (30 + i * 5, 20, 10)).read_bytes()
            for i, name in enumerate(['arm_left.stl', 'arm_right.stl', 'base.stl'], 1)}
    members = {f'Rack/{name}': data for name, data in stls.items()}
    members.update({'Rack/REFERENCE_MAC_MINI_ENVELOPE_NOT_FOR_PRINTING.step': b'ISO-10303-21;',
                    'Rack/rack.step': b'ISO-10303-21;', 'Rack/render.png': b'\x89PNG',
                    'README.md': b'# Rack', 'tools/make.py': b'print(1)'})
    archive = _source_zip(env.tmp / ('doc_' + 'b' * 12 + '_Rack.zip'), members)
    adapter, _, job = _run_upload_event(env, [archive], [0, 1, 0, 3])
    assert job['site'] == 'upload' and job['source_kind'] == 'upload_archive'
    assert [x['name'] for x in job['selected_sources']] == ['arm_left.stl', 'arm_right.stl', 'base.stl']
    assert [x['archive_path'] for x in job['selected_sources']] == [
        'Rack/arm_left.stl', 'Rack/arm_right.stl', 'Rack/base.stl']
    assert job['project']['source_kind'] == 'uploaded_archive'
    assert [c['archive_path'] for c in job['project']['components']] == [
        'Rack/arm_left.stl', 'Rack/arm_right.stl', 'Rack/base.stl']
    ignored = {row['archive_path'] for row in job['source_archive']['ignored']}
    assert ignored == {'Rack/REFERENCE_MAC_MINI_ENVELOPE_NOT_FOR_PRINTING.step', 'Rack/rack.step',
                       'Rack/render.png', 'README.md', 'tools/make.py'}
    assert len(job['combined_objects']) == 3
    assert adapter.questions[0]['choices'][:2] == ['Print all 3', 'Choose files']
    assert any('left out 5' in m for m in adapter.sent)


def test_hostile_zip_is_refused_before_anything_is_sliced(env):
    archive = _source_zip(env.tmp / 'slip.zip', {'../evil.stl': b'solid x'})
    adapter, result, job = _run_upload_event(env, [archive], [])
    assert job is None and result['reason'] == 'source-first intake failed closed'
    assert adapter.questions == []
    assert any(m.startswith('That model could not be prepared. ') and 'outside the archive' in m
               and 'Nothing was sliced or started.' in m for m in adapter.sent)
    assert not (env.tmp / 'evil.stl').exists()


def test_collected_uploads_are_marked_as_one_collection_project(env, monkeypatch):
    """Files collected over several messages enter the same multi-file
    intake; the job and project record the collection."""
    from .test_model_parts import cube_stl
    paths = [cube_stl(env.tmp / 'col' / str(n) / name, (30 + n * 5, 20, 10))
             for n, name in enumerate(['arm.stl', 'arm.stl', 'base.stl'], 1)]
    collected = {'collection_id': 'f' * 32, 'files': [{'n': 1, 'name': 'arm.stl'}]}
    _, _, job = _run_upload_event(env, paths, [0, 1, 0, 3], metadata={'upload_collection': collected},
                                  message_id='collection-' + 'f' * 32)
    assert job['source_kind'] == 'upload_collection' and job['upload_collection'] == collected
    assert job['project']['source_kind'] == 'uploaded_collection'
    assert [c['name'] for c in job['project']['components']] == ['arm.stl', 'arm.stl', 'base.stl']


def test_stop_progress_reserves_before_quiet_work_starts(tmp_path, monkeypatch):
    watchers = []

    async def independent_watcher(*args, **kwargs):
        watchers.append(True)

    async def launch():
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return True, 'confirmed'

    monkeypatch.setattr(prepared_intake, '_watch_start_progress', independent_watcher)
    adapter = S()
    source = S(chat_id='c1')

    async def run():
        progress = {}
        return await prepared_intake._with_stop(
            adapter, source, 'quiet-launch-test', {}, 'Preparing to start',
            prepared_intake._with_start_progress(adapter, source, {}, tmp_path / 'JOB.json',
                                                  launch(), progress=progress),
            allow_stop=True, quiet_s=5, start_progress=progress)

    assert asyncio.run(run()) == (True, 'confirmed')
    assert watchers == []


def test_split_offer_names_each_part_size_once_and_the_bed_size():
    # The offer the clip set got was a wall of text: every part repeated
    # "(rearranged on its shared plate by its actual mesh shape)". Now each
    # part is named once with its planned size, and the lead gives the bed.
    manifest = {'parts': [{'key': f'{i}:1', 'object_id': i, 'name': name}
                          for i, name in enumerate(['Clip-200', 'Clip-180', 'Clip-160', 'Clip-140',
                                                    'Clip-120', 'Lid_rev5', 'Lock_rev2'], 1)]}
    plan = {'plates': [['1:1', '2:1', '3:1'], ['4:1', '5:1', '6:1', '7:1']],
            'yaw_by_object': {str(i): 49.5 for i in range(1, 7)},
            'shifts_by_plate': [{'1': [1, 2, 0], '2': [3, 4, 0], '3': [5, 6, 0]},
                                {'4': [1, 2, 0], '5': [3, 4, 0], '6': [5, 6, 0], '7': [7, 8, 0]}],
            'footprint_by_object': {'1': [242.2, 71.0], '2': [220.0, 71.0], '3': [200.0, 71.0],
                                    '4': [179.0, 71.0], '5': [158.0, 70.0], '6': [103.0, 51.0],
                                    '7': [28.0, 22.0]}}
    text = prepared_intake.split_offer_text('Coffee Clip', 'Snapmaker U1', [270, 270, 270], plan, manifest)
    assert text == ('Coffee Clip does not fit the Snapmaker U1 270×270 mm bed full size as one plate, '
                    'even rearranged. Full size works as 2 plates.\n'
                    'Plate 1: Clip-200 242×71 mm, Clip-180 220×71 mm, Clip-160 200×71 mm.\n'
                    'Plate 2: Clip-140 179×71 mm, Clip-120 158×70 mm, Lid_rev5 103×51 mm, '
                    'Lock_rev2 28×22 mm.')
    assert 'rearranged on its shared plate' not in text and 'turned' not in text
    # The corpus answers this question by these words; they stay.
    assert 'does not fit the' in text and 'full size as one plate' in text


def test_split_offer_keeps_the_approval_notes_compact():
    manifest = {'parts': [{'key': '1:1', 'object_id': 1, 'name': 'Stand'},
                          {'key': '2:1', 'object_id': 2, 'name': 'Base'}]}
    plan = {'plates': [['1:1'], ['2:1']],
            'placement_by_object': {'2': [18.0, 8.0]},
            'reorientation_by_object': {'1': {'axis': '-X', 'yaw_deg': 45.0, 'supports': True,
                                              'brim_recommended': False}},
            'turn_reason_by_object': {'1': 'too big lying as designed'},
            'footprint_by_object': {'1': [183.8, 183.8], '2': [150.0, 150.0]}}
    text = prepared_intake.split_offer_text('Stand', 'AD5X', [220, 220], plan, manifest)
    assert ('Plate 1: Stand 184×184 mm (reoriented: Rotate 90° on Y, turned 45° on the bed, '
            'needs supports; too big lying as designed).') in text
    assert 'Plate 2: Base 150×150 mm (placed clear of the bed exclusion).' in text
    assert text.startswith('Stand does not fit the AD5X 220×220 mm bed full size as one plate')


@pytest.mark.parametrize('mode', ['per_part', 'single_color'])
def test_u1_fit_offer_only_includes_sliceable_full_size_split(env, monkeypatch, mode):
    """Real intake must not offer a generic split that U1 slicing will refuse."""
    from print_handy.core import orca_adapter
    from .test_generic_runtime import use_model
    from .test_plate_merge import _closed_box, _source

    from print_handy import printers, settings
    adapter_u1 = use_model(monkeypatch, 'snapmaker.u1')
    u1_view = settings.load(local=False, environ={'PRINT_HANDY__PRINTER__MODEL': 'snapmaker.u1'})
    u1_entry = {'id': 'test-u1', 'model': 'snapmaker.u1', 'name': 'Snapmaker U1',
                'bed_mm': [270, 270], 'max_print_height_mm': 270}
    monkeypatch.setattr(settings, 'by_id', lambda printer_id: u1_entry)
    monkeypatch.setattr(settings, 'view_for', lambda printer_id: u1_view)
    assert adapter_u1.key == 'snapmaker.u1'
    assert jobs_store._job_adapter({'printer_id': 'test-u1'}).key == 'snapmaker.u1'
    path = env.tmp / 'u1-two-large-parts.3mf'
    _source(path, {'1': (150, 150, 10), '2': (150, 150, 10)}, [['1', '2']],
            mesh_factory=_closed_box)
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(path, dest))
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options',
                        lambda path, st: {'scales': [0.5], 'rotations': []})

    seen_modes = []
    original_filter = jobs_slice.per_part_fit_options

    def capture_per_part(path, decisions, options, bed):
        seen_modes.append(decisions['mode'])
        return original_filter(path, decisions, options, bed)

    monkeypatch.setattr(jobs_slice, 'per_part_fit_options', capture_per_part)

    class DiscordAdapter(Adapter):
        name = 'discord'

        async def send_clarify(self, **kw):
            self.questions.append(kw)
            choices = kw['choices']
            if 'does not fit the' in kw['question']:
                answer = (next((c for c in choices if 'split' in c.lower()), choices[-1])
                          if mode == 'single_color' else choices[-1])
            elif 'One color for everything' in choices:
                answer = ('Choose every part individually' if mode == 'per_part'
                          else 'One color for everything')
            elif any('cancel' in c.lower() for c in choices) and any('slice' in c.lower() for c in choices):
                answer = next(c for c in choices if 'cancel' in c.lower())
            else:
                answer = choices[0]
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw['clarify_id'], answer)
            return S(success=True)

    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'),
              message_id='u1-fit-' + mode, text='https://www.printables.com/model/1-ghost')
    adapter = DiscordAdapter([])
    result = asyncio.run(prepared_intake.prepare_link(
        event, adapter, dict(state(), bed_mm=[270, 270], max_print_height_mm=270), env.root,
        timeout=1, printer_id='test-u1'))
    assert seen_modes == (['per_part'] if mode == 'per_part' else [])
    fit = next(q for q in adapter.questions if 'does not fit the' in q['question'])
    split = [c for c in fit['choices'] if 'split' in c.lower()]
    if mode == 'single_color':
        assert split == ['100% · split 2 plates']
        job_data = json.loads(next(env.root.parent.glob('archive/*/JOB.json')).read_text())
        assert job_data['color_decisions']['mode'] == 'single_color'
        assert job_data['full_size_split_plan']['plates'] == [['1:1'], ['2:1']]
    else:
        assert split == []
        assert result['reason'] == 'cancelled oversized model'
    assert env.starts == []
