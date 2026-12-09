"""Offline Discord-like approval through the real U1 split slice boundary."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as S

from print_handy import settings
from print_handy.core import model_job, orca_adapter, prepared_intake
from print_handy.jobs import slice as jobs_slice, sources as jobs_sources
from tests.bound_names import setattr_bound
from tests.pipeline.test_generic_runtime import use_model
from tests.pipeline.test_plate_merge import STATE, _closed_box, _source
from tests.pipeline.test_prepared_intake import Adapter, _copy, env as env, state as state

REAL_SLICE = jobs_slice.slice_job


def test_discord_approval_runs_real_u1_split_slice(env, monkeypatch):
    adapter_u1 = use_model(monkeypatch, 'snapmaker.u1')
    view = settings.load(local=False, environ={'PRINT_HANDY__PRINTER__MODEL': 'snapmaker.u1'})
    entry = {'id': 'test-u1', 'model': 'snapmaker.u1', 'name': 'Snapmaker U1',
             'bed_mm': [270, 270], 'max_print_height_mm': 270}
    monkeypatch.setattr(settings, 'by_id', lambda printer_id: entry)
    monkeypatch.setattr(settings, 'view_for', lambda printer_id: view)
    st = json.loads(STATE.read_text())
    st.update(bed_mm=[270, 270], max_print_height_mm=270)
    monkeypatch.setattr(model_job.printer_state, 'load', lambda *a, **kw: st)
    path = env.tmp / 'source.3mf'
    _source(path, {str(i): (100, 100, 12) for i in range(1, 8)},
            [[str(i) for i in range(1, 8)]], mesh_factory=_closed_box)
    monkeypatch.setattr(jobs_sources, 'printables_download', lambda job, chosen, dest: _copy(path, dest))
    monkeypatch.setattr(orca_adapter, 'orca_plate_capacity',
                        lambda path, st, scale=1.0, copy_limit=16, **kw: 0 if scale == 1.0 else 1)
    monkeypatch.setattr(orca_adapter, 'fit_options', lambda path, st: {'scales': [0.5], 'rotations': []})
    monkeypatch.setattr(jobs_slice, 'finalize_multicolor', lambda *a, **kw: None)
    monkeypatch.setattr(jobs_slice, 'verify_gcode_offline', lambda *a, **kw: {'ok': True})
    calls = []
    def fake_orca(src, folder, printer_state, brim=None, **kwargs):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        slot = kwargs['color_decisions']['selection']['slot']
        output = folder / 'plate_1.gcode'
        output.write_text(f'; estimated printing time (normal mode) = 1h 0m 0s\nT{slot - 1}\nG1 X1 Y1 Z0.2\n')
        calls.append(kwargs)
        return output, {'tool_mapping': {str(slot - 1): slot}}, []
    monkeypatch.setattr(orca_adapter, 'slice_model', fake_orca)
    recipes = []
    def threaded_slice(*args, **kwargs):
        recipes.append(kwargs.get('recipe_sha256'))
        return REAL_SLICE(*args, **kwargs)
    setattr_bound(monkeypatch, jobs_slice, 'slice_job', threaded_slice)

    class DiscordAdapter(Adapter):
        name = 'discord'
        async def send_clarify(self, **kw):
            self.questions.append(kw)
            choices = kw['choices']
            if 'does not fit the' in kw['question']:
                answer = next(c for c in choices if 'split' in c.lower())
            elif 'One color for everything' in choices:
                answer = 'One color for everything'
            elif 'Slice and Download' in choices:
                answer = 'Slice and Download'
            elif kw['question'] == 'Which plate prints first?':
                answer = next(c for c in choices if 'cancel' in c.lower())
            else:
                answer = choices[0]
            import tools.clarify_gateway as cm
            cm.resolve_gateway_clarify(kw['clarify_id'], answer)
            return S(success=True)

    adapter = DiscordAdapter([])
    event = S(source=S(chat_id='c1', thread_id=None, user_id='u'), message_id='offline-u1',
              text='https://www.printables.com/model/1-ghost')
    result = asyncio.run(prepared_intake.prepare_link(event, adapter, st, env.root, timeout=2, printer_id='test-u1'))
    saved = json.loads(next(env.root.parent.glob('archive/*/JOB.json')).read_text())
    assert len(calls) == 2, (result, adapter.questions, adapter.sent, saved)
    assert all(call['adapter'].key == adapter_u1.key for call in calls)
    assert all(call['color_decisions']['mode'] == 'single_color' for call in calls)
    assert [len(call['object_ids']) for call in calls] == [4, 3]
    assert saved['full_size_split_plan']['plates'] == [['1:1', '2:1', '3:1', '4:1'], ['5:1', '6:1', '7:1']]
    assert len(saved['derived_plates']) == 2
    assert saved['gcode_verified'] is True
    receipt = json.loads(next(env.root.glob('*.json')).read_text())
    assert recipes == [receipt['slice_approval']['recipe_sha256']]
    assert recipes[0] == saved['artifact_binding']['recipe_sha256']
    assert env.starts == []
