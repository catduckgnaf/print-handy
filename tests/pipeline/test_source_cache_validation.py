"""Archive cache validation, including malformed JSON fields and filesystem failures."""
import json
import os
from pathlib import Path

import pytest

from print_handy.core import makerworld_profiles
from print_handy.jobs import sources


MODEL = '123'
PROFILE = 456
URL = 'https://makerworld.com/en/models/123-test#profileId-456'
DESIGN = 'https://api.bambulab.com/v1/design-service/design/123'


@pytest.fixture
def archive(tmp_path, monkeypatch):
    root = tmp_path / 'archive'
    root.mkdir()
    monkeypatch.setattr(sources, 'ARCHIVE', root)
    return root


def _job(archive, name, **fields):
    path = archive / name / 'JOB.json'
    path.parent.mkdir()
    path.write_text(json.dumps({
        'site': 'makerworld', 'model_id': MODEL, 'title': 'Cached',
        'sources': [{'instance_id': PROFILE, 'title': 'Profile'}],
        'selected_source': {'instance_id': PROFILE}, **fields,
    }))
    return path


@pytest.fixture
def network(monkeypatch):
    calls = []

    def request(url, **kwargs):
        calls.append(url)
        return {'title': 'Live', 'instances': [
            {'id': PROFILE, 'title': 'Live profile'},
        ]}

    monkeypatch.setattr(sources, 'maker_headers', lambda: {})
    monkeypatch.setattr(sources, 'request_json', request)
    return calls


@pytest.mark.parametrize('bad', [
    {'path': 'source.3mf'}, ['source.3mf'], 1, 1.5, True, False, None, '',
    'invalid\x00path', 'x' * 5000,
])
@pytest.mark.parametrize('nested', [False, True], ids=['primary', 'multi-file'])
def test_malformed_paths_fall_back(archive, network, bad, nested):
    if nested:
        _job(archive, 'bad', downloaded_file=None, selected_sources=[
            {'instance_id': PROFILE, 'downloaded_file': bad},
        ])
    else:
        _job(archive, 'bad', downloaded_file=bad)
    assert sources._cached_maker_source(PROFILE) is None
    assert sources.maker_inventory(URL)['title'] == 'Live'
    assert network == [DESIGN]


@pytest.mark.parametrize('bad', [42, 1.5, True, {}, 'not a list', [None, 1, []]])
def test_malformed_secondary_selection_does_not_abort_lookup(archive, network, bad):
    _job(archive, 'bad', selected_source=None, selected_sources=bad)
    assert sources.maker_inventory(URL)['title'] == 'Live'
    assert network == [DESIGN]


@pytest.mark.parametrize('error', [PermissionError, FileNotFoundError, OSError])
def test_unstatable_cache_file_is_a_miss(archive, network, monkeypatch, error):
    cached = archive.parent / 'source.3mf'
    cached.write_bytes(b'cached')
    _job(archive, 'bad', downloaded_file=str(cached))
    original = Path.stat

    def failing_stat(self, *args, **kwargs):
        if self == cached:
            raise error('cache file unavailable')
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', failing_stat)
    assert sources.maker_inventory(URL)['title'] == 'Live'
    assert network == [DESIGN]


def test_shared_cache_skips_bad_rows_and_uses_newest_valid_file(archive, monkeypatch):
    # Exercise the shared helper with a non-MakerWorld provider and multi-file jobs.
    older = archive.parent / 'older.3mf'
    newer = archive.parent / 'newer.3mf'
    for path, timestamp in [(older, 1000), (newer, 2000)]:
        path.write_bytes(b'cached')
        os.utime(path, (timestamp, timestamp))
    _job(archive, 'older', site='printables', selected_source={'id': 'file'},
         downloaded_file=str(older), selected_sources=42)
    _job(archive, 'newer', site='printables', selected_source={'id': 'file'},
         downloaded_file={'bad': 'path'}, selected_sources=[
             None, {'id': 'other', 'downloaded_file': ['invalid']},
             {'id': 'file', 'downloaded_file': str(newer)},
         ])
    _job(archive, 'wrong-model', site='printables', model_id='other',
         selected_source={'id': 'file'}, downloaded_file=str(newer))
    original = Path.stat
    seen = []

    def single_stat(self, *args, **kwargs):
        if self in (older, newer):
            assert self not in seen, 'cache candidate was statted again during ranking'
            seen.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', single_stat)
    assert sources._cached_source('printables', 'id', 'file', MODEL) == newer
    assert set(seen) == {older, newer}


@pytest.mark.parametrize('fields', [
    {'compatibility': ['invalid']},
    {'other_compatibility': 42},
    {'other_compatibility': [None]},
    {'plates': True},
    {'plates': ['invalid']},
    {'filaments': {'bad': 'value'}},
    {'source_parts': [None]},
    {'materials': [42]},
    {'instance_id': True},
    {'instance_id': {'bad': 'id'}},
])
def test_invalid_inventory_rows_fall_back_after_valid_source_preflight(archive, network, fields):
    cached = archive.parent / 'source.3mf'
    cached.write_bytes(b'cached')
    _job(archive, 'bad', downloaded_file=str(cached),
         sources=[{'instance_id': PROFILE, **fields}])
    assert sources._cached_maker_source(PROFILE) == cached
    assert sources.maker_inventory(URL)['title'] == 'Live'
    assert network == [DESIGN]


def test_invalid_newer_inventory_does_not_hide_older_valid_cache(archive, network):
    cached = archive.parent / 'source.3mf'
    cached.write_bytes(b'cached')
    valid = _job(archive, 'valid', downloaded_file=str(cached), selected_sources=True)
    invalid = _job(archive, 'invalid', downloaded_file=str(cached),
                   title='Invalid', sources=[{'instance_id': PROFILE, 'compatibility': 42}])
    os.utime(valid, (1000, 1000))
    os.utime(invalid, (2000, 2000))
    assert sources.maker_inventory(URL)['title'] == 'Cached'
    assert network == []


def test_cached_profile_ranks_rebuilt_without_mixed_json_types(archive, network):
    cached = archive.parent / 'source.3mf'
    cached.write_bytes(b'cached')
    _job(archive, 'valid', downloaded_file=str(cached), sources=[
        {'instance_id': PROFILE, 'compatibility': {'devProductName': 'A1 mini', 'nozzleDiameter': 0.4},
         'recommended_profile': {'rank': [0, 0, 0, 'A1 mini']}, 'bambu_profiles': []},
        {'instance_id': 789, 'compatibility': {'devProductName': 'P1S', 'nozzleDiameter': 0.4}},
        {'instance_id': 790, 'recommended_profile': 'invalid derived metadata'},
    ])
    rows = sources.maker_inventory(URL.split('#')[0])['sources']
    assert makerworld_profiles.choose(rows)['instance_id'] == PROFILE
    assert makerworld_profiles.choose(rows, str(789))['instance_id'] == 789
    assert isinstance(rows[0]['recommended_profile']['rank'], tuple)
    assert rows[2]['recommended_profile'] is None
    assert network == []


def test_duplicate_profile_ids_are_not_replayed(archive, network):
    cached = archive.parent / 'source.3mf'
    cached.write_bytes(b'cached')
    _job(archive, 'bad', downloaded_file=str(cached),
         sources=[{'instance_id': PROFILE}, {'instance_id': str(PROFILE)}])
    assert sources.maker_inventory(URL)['title'] == 'Live'
    assert network == [DESIGN]
