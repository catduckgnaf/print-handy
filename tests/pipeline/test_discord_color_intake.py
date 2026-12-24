import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace as S
import pytest
from print_handy.core import source_colors, model_job
from print_handy.jobs import filament as jobs_filament
from print_handy.core.discord_color_intake import collect
from .test_color_intake import source, state

class Adapter:
    def __init__(self, picks):
        self.picks = iter(picks)
        self.questions = []
        self.sent = []
    async def send_clarify(self, **kwargs):
        self.questions.append(kwargs)
        answer = kwargs['choices'][next(self.picks)]
        import tools.clarify_gateway as cm
        cm.resolve_gateway_clarify(kwargs['clarify_id'], answer)
        return S(success=True)
    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return S(success=True)

Transport = Adapter

def test_canonical_part_rows_save_distinct_slot_mapping(tmp_path):
    async def run():
        p = source(tmp_path)
        jp = tmp_path / 'JOB.json'
        jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                                  'color_manifest': source_colors.inventory(p)}))
        # #1473: both author colors match loaded spools (white -> slot 1,
        # black -> slot 3), so the proposed mapping is offered first and one
        # tap accepts it; the saved mapping is still distinct per part.
        adapter = Adapter([0])
        result = await collect(jp, state(), adapter, 'offline', 'colors-offline', timeout=1)
        saved = json.loads(jp.read_text())['color_decisions']
        keys = list(saved['choices'])
        assert [saved['choices'][key]['slot'] for key in keys] == [1, 3]
        assert result['decisions'] == saved
        assert len(adapter.questions) == 1
        assert 'Use these colors' in adapter.questions[0]['choices']
        assert all('source filament' not in q['question'] for q in adapter.questions)
    asyncio.run(run())

def test_build_slot_labels_formats_cleanly_and_handles_duplicates():
    selections = [
        {'slot': 1, 'color': 'white', 'material': 'PLA'},
        {'slot': 2, 'color': 'pink', 'material': 'PLA'},
        {'slot': 3, 'color': 'black', 'material': 'PLA'},
        {'slot': 4, 'color': 'dark green', 'material': 'PLA'},
    ]
    labels = model_job.build_slot_labels(selections)
    assert labels == ['White PLA', 'Pink PLA', 'Black PLA', 'Dark Green PLA']
    assert model_job.build_slot_labels([{'slot': 2, 'color': 'Pink PLA', 'material': 'pla'}]) == ['Pink PLA']

    dup_selections = [
        {'slot': 1, 'color': 'black', 'material': 'PLA'},
        {'slot': 2, 'color': 'pink', 'material': 'PLA'},
        {'slot': 3, 'color': 'black', 'material': 'PLA'},
        {'slot': 4, 'color': 'dark green', 'material': 'PLA'},
    ]
    dup_labels = model_job.build_slot_labels(dup_selections)
    assert dup_labels == ['Black PLA (Slot 1)', 'Pink PLA', 'Black PLA (Slot 3)', 'Dark Green PLA']


def test_format_color_title_preserves_materials_and_capitalizes_words():
    assert model_job.format_color_title('white') == 'White'
    assert model_job.format_color_title('dark green') == 'Dark Green'
    assert model_job.format_color_title('shiny silk rainbow') == 'Shiny Silk Rainbow'


def test_all_stencils_same_color_uses_existing_single_color_collect_api(tmp_path):

    async def run():
        p = source(tmp_path)
        jp = tmp_path / 'JOB.json'
        jp.write_text(json.dumps({'downloaded_file': str(p), 'color_manifest': source_colors.inventory(p)}))
        adapter = Adapter([1, 0])  # one-color mode, then the selected configured slot
        result = await collect(jp, state(), adapter, 'offline', 'colors-all-stencils-one', timeout=1)
        saved = json.loads(jp.read_text())['color_decisions']
        source_colors.validate_decisions(source_colors.inventory(p), saved, state(), jobs_filament.resolve_filament_selection)
        assert result['mode'] == 'single_color'
        assert result['slots'] == [1]
        assert saved['mode'] == 'single_color'
        assert saved['selection']['slot'] == 1
        assert len(adapter.questions) == 2
        assert adapter.questions[0]['choices'] == [
            'Preserve colors per stencil/source region', 'All stencils same color', 'Cancel']
        assert adapter.questions[1]['question'] == 'Choose the one color for all stencils'
    asyncio.run(run())


def test_legacy_prompts_preserve_existing_valid_round_trip(tmp_path):
    async def run():
        p = source(tmp_path)
        jp = tmp_path / 'JOB.json'
        jp.write_text(json.dumps({'downloaded_file': str(p), 'color_manifest': source_colors.inventory(p)}))
        adapter = Adapter([0, 0, 0, 1, 0])
        result = await collect(jp, state(), adapter, 'offline', 'colors-legacy', timeout=1)
        source_colors.validate_decisions(source_colors.inventory(p), result['decisions'], state(), jobs_filament.resolve_filament_selection)
        assert result['mode'] == 'per_part'
        assert len(adapter.questions) == 5
    asyncio.run(run())

def test_existing_decisions_are_not_reasked_or_replayed(tmp_path):
    async def run():
        p = source(tmp_path)
        manifest = source_colors.inventory(p)
        selection = {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10}
        decisions = {'source_sha256': manifest['source_sha256'], 'mode': 'single_color', 'selection': selection}
        jp = tmp_path / 'JOB.json'
        jp.write_text(json.dumps({'downloaded_file': str(p), 'color_manifest': manifest, 'color_decisions': decisions}))
        adapter = Adapter([])
        with pytest.raises(ValueError, match='already exist'):
            await collect(jp, state(), adapter, 'offline', 'colors-replay', timeout=1)
        assert not adapter.questions
        assert json.loads(jp.read_text())['color_decisions'] == decisions
    asyncio.run(run())

def test_source_change_during_callback_refused(tmp_path):
    async def run():
        p = source(tmp_path)
        jp = tmp_path / 'JOB.json'
        jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                                  'color_manifest': source_colors.inventory(p)}))
        class MutatingAdapter(Adapter):
            async def send_clarify(self, **kwargs):
                result = await super().send_clarify(**kwargs)
                p.write_bytes(p.read_bytes() + b'changed')
                return result
        with pytest.raises(ValueError, match='source changed'):
            await collect(jp, state(), MutatingAdapter([0, 0, 0]), 'offline', 'colors-changed', timeout=1)
        assert 'color_decisions' not in json.loads(jp.read_text())
    asyncio.run(run())


def test_cancel_on_first_question_saves_nothing(tmp_path):
    async def run():
        p = source(tmp_path)
        jp = tmp_path / 'JOB.json'
        jp.write_text(json.dumps({'downloaded_file': str(p), 'color_manifest': source_colors.inventory(p)}))
        before = jp.read_text()
        adapter = Adapter([2])  # the Cancel button appended after the two color choices
        from print_handy.core.link_intake import PromptCancelled
        with pytest.raises(PromptCancelled):
            await collect(jp, state(), adapter, 'offline', 'colors-cancel', timeout=1)
        assert jp.read_text() == before
        assert adapter.questions[0]['choices'][-1] == 'Cancel'
    asyncio.run(run())


def test_discord_flow_rechecks_the_source_by_hash_not_a_full_inventory(tmp_path, monkeypatch):
    # #1155: the post-selection "has the source changed" check needs only the
    # file hash; a full inventory() there re-decoded every painted triangle.
    p = source(tmp_path)
    jp = tmp_path / 'JOB.json'
    jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                              'color_manifest': source_colors.inventory(p)}))
    real = source_colors.inventory
    calls = []

    def counting(path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(source_colors, 'inventory', counting)
    asyncio.run(collect(jp, state(), Adapter([0, 1, 0, 0]), 'offline', 'colors-hash-only', timeout=1))
    # One read to build the questions, one inside intake_color_choices (the
    # canonical validator); none for the source-changed check.
    assert len(calls) == 2


def _count_inventory_passes(monkeypatch):
    """Count the real inventory passes: each one resolves the build's parts once."""
    real = source_colors.component_parts
    passes = []

    def counting(archive):
        passes.append(archive.filename)
        return real(archive)

    monkeypatch.setattr(source_colors, 'component_parts', counting)
    return passes


def test_discord_flow_inventories_the_source_once(tmp_path, monkeypatch):
    # #1155 paint pass cost: the question build and intake_color_choices each
    # ran a full inventory (every painted triangle decoded again). One flow
    # now shares one inventory of the source by its content hash.
    p = source(tmp_path)
    jp = tmp_path / 'JOB.json'
    jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                              'color_manifest': source_colors.inventory(p)}))
    passes = _count_inventory_passes(monkeypatch)
    result = asyncio.run(collect(jp, state(), Adapter([0, 1, 0, 0]), 'offline', 'colors-once', timeout=1))
    assert result['status'] == 'COLOR_CHOICES_SAVED'
    assert passes == [str(p)]
    # Nothing outlives the flow: a later call inventories again.
    source_colors.inventory(p)
    assert len(passes) == 2


def test_discord_flow_reinventories_a_source_changed_during_selection(tmp_path, monkeypatch):
    # The shared inventory is keyed by content, so a changed source is never
    # served the old manifest: it is inventoried again and refused.
    p = source(tmp_path)
    jp = tmp_path / 'JOB.json'
    jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                              'color_manifest': source_colors.inventory(p)}))
    with source_colors.inventory_scope():
        first = source_colors.inventory(p)
        first['parts'].clear()  # a caller's copy is its own
        assert source_colors.inventory(p)['parts']
        passes = _count_inventory_passes(monkeypatch)
        p.write_bytes(p.read_bytes() + b'changed')
        source_colors.inventory(p)
    assert passes == [str(p)]


def test_discord_flow_refuses_a_source_changed_during_selection(tmp_path):
    p = source(tmp_path)
    jp = tmp_path / 'JOB.json'
    jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                              'color_manifest': source_colors.inventory(p)}))

    class Changing(Adapter):
        async def send_clarify(self, **kwargs):
            if len(self.questions) == 0:
                with open(p, 'ab') as handle:
                    handle.write(b'\0')
            return await super().send_clarify(**kwargs)

    with pytest.raises(ValueError, match='source changed during Discord selection'):
        asyncio.run(collect(jp, state(), Changing([0, 1, 0, 0]), 'offline', 'colors-changed', timeout=1))
    assert 'color_decisions' not in json.loads(jp.read_text())


def _colors_job(folder, painted=False):
    p = source(folder, painted)
    jp = folder / 'JOB.json'
    jp.write_text(json.dumps({'downloaded_file': str(p), 'color_schema': 'part_slots_v1',
                              'color_manifest': source_colors.inventory(p)}))
    return jp


def _record_threads(monkeypatch, seen, *targets):
    """Record which thread runs each named function."""
    def recorder(name, real):
        def recorded(*args, **kwargs):
            seen.append((name, threading.get_ident()))
            return real(*args, **kwargs)
        return recorded

    for owner, name in targets:
        monkeypatch.setattr(owner, name, recorder(name, getattr(owner, name)))


def test_color_questions_are_prepared_off_the_event_loop(tmp_path, monkeypatch):
    # A painted source took seconds to inventory on the event loop, and every chat waited for it.
    # Only the reads before a question are covered: the save stays on the loop on purpose.
    jp = _colors_job(tmp_path)
    seen, before_question = [], []
    _record_threads(monkeypatch, seen,
                    (source_colors, 'inventory'), (source_colors, 'canonical_prompts'),
                    (source_colors, 'color_groups'), (source_colors, 'validate_decisions'),
                    (source_colors, 'remembered_color_mapping'), (source_colors, 'propose_mapping'))

    class Asked(Adapter):
        async def send_clarify(self, **kwargs):
            if not self.questions:
                before_question.extend(seen)
            return await super().send_clarify(**kwargs)

    first = asyncio.run(collect(jp, state(), Asked([0]), 'offline', 'colors-loop', timeout=1))
    assert first['status'] == 'COLOR_CHOICES_SAVED'
    assert {name for name, _ in before_question} == {
        'inventory', 'canonical_prompts', 'color_groups', 'remembered_color_mapping', 'propose_mapping'}
    on_loop = sorted({name for name, ident in before_question if ident == threading.get_ident()})
    assert on_loop == [], on_loop
    seen.clear()
    before_question.clear()
    # The second run changes the saved choices: it validates them first.
    second = asyncio.run(collect(jp, state(), Asked([1, 0]), 'offline', 'colors-loop', timeout=1))
    assert second['status'] == 'COLOR_CHOICES_SAVED'
    assert {name for name, _ in before_question} == {
        'inventory', 'canonical_prompts', 'validate_decisions', 'color_groups'}
    on_loop = sorted({name for name, ident in before_question if ident == threading.get_ident()})
    assert on_loop == [], on_loop


def test_a_job_write_while_the_questions_are_prepared_is_kept(tmp_path, monkeypatch):
    # Changing saved colors writes the job read before the first question back. Other handlers can
    # run during that read now, and what they write must not be lost.
    jp = _colors_job(tmp_path)
    asyncio.run(collect(jp, state(), Adapter([0]), 'offline', 'colors-first', timeout=1))
    real = source_colors.color_groups

    def written_meanwhile(*args, **kwargs):
        job = json.loads(jp.read_text())
        jp.write_text(json.dumps({**job, 'note': 'from another handler'}))
        return real(*args, **kwargs)

    monkeypatch.setattr(source_colors, 'color_groups', written_meanwhile)
    result = asyncio.run(collect(jp, state(), Adapter([1, 0]), 'offline', 'colors-change', timeout=1))
    assert result['slots'] == [3, 1]
    saved = json.loads(jp.read_text())
    assert saved['note'] == 'from another handler'
    assert saved['color_decisions'] == result['decisions']


@pytest.mark.parametrize('picks, shell, eyes', [
    ([0], 1, 3),           # the proposal: white part -> white spool, black part -> black spool
    ([1, 1, 0], 3, 1),     # picked against the proposal: the answers count, not the author's colors
    ([1, 0, 1], 1, 3),
    ([1, 1, 1], 3, 3),
])
def test_color_command_saves_each_answer_to_its_own_part(tmp_path, picks, shell, eyes):
    # A wrong slot mapping prints in the wrong color. The questions, the choices and their order,
    # and the slot saved for each part are written out here, not derived from the code under test.
    jp = _colors_job(tmp_path)
    adapter = Adapter(picks)
    result = asyncio.run(collect(jp, state(), adapter, 'offline', 'colors-mapping', timeout=1))
    spools = ['White PLA', 'Black PLA', 'Cancel']
    asked = [(q['question'], q['choices']) for q in adapter.questions]
    assert asked[0][1] == ['Use these colors', 'Change colors', 'One color for everything', 'Cancel']
    assert [choices for _, choices in asked[1:]] == [spools] * (len(picks) - 1)
    if len(picks) > 1:
        assert 'Shell' in asked[1][0] and 'Eyes' in asked[2][0]
    selection = {1: {'slot': 1, 'color': 'white', 'material': 'PLA', 'spoolman_id': 10},
                 3: {'slot': 3, 'color': 'black', 'material': 'PLA', 'spoolman_id': 12}}
    saved = json.loads(jp.read_text())
    keys = {row['key']: row['question'] for row in saved['color_prompts']}
    by_part = {next(part for part in ('Shell', 'Eyes') if part in keys[key]): value
               for key, value in saved['color_decisions']['choices'].items()}
    assert by_part == {'Shell': selection[shell], 'Eyes': selection[eyes]}
    assert result['slots'] == [shell, eyes]
    assert result['decisions'] == saved['color_decisions']
