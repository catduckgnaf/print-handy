"""The source extent is read once per source content (#2171).

``coverage_reuse.source_extent_for`` keeps ``support_clearance.source_extent``'s
answer on the intake's slice runner with the SHA-256 of the bytes it was read
from. The preview coverage ("With supports") and the coverage step after the
press share it; any change to the source's bytes reads it again.
"""
import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from print_handy.core import background_slice, coverage_reuse, support_clearance

EXTENT = {'bounds': [0.0, 0.0, 30.0, 20.0], 'height': 10.0, 'part_count': 1}


@pytest.fixture
def reads(monkeypatch):
    seen = []

    def extent(path):
        seen.append(str(path))
        return {**EXTENT, 'bounds': list(EXTENT['bounds'])}
    monkeypatch.setattr(support_clearance, 'source_extent', extent)
    return seen


async def _heavy(func, *args, **kwargs):
    return await asyncio.to_thread(func, *args, **kwargs)


def _get(holder, source):
    return asyncio.run(coverage_reuse.source_extent_for(holder, source, _heavy))


def test_a_second_ask_for_the_same_bytes_does_not_read_again(tmp_path, reads):
    source = tmp_path / 'model.3mf'
    source.write_bytes(b'model bytes')
    holder = SimpleNamespace()
    assert _get(holder, source) == (EXTENT, False)
    assert holder.source_extent_held == (hashlib.sha256(b'model bytes').hexdigest(), EXTENT)
    assert _get(holder, str(source)) == (EXTENT, True)
    assert _get(holder, source) == (EXTENT, True)
    assert reads == [str(source)]


def test_the_same_bytes_at_another_path_reuse_the_extent(tmp_path, reads):
    first, second = tmp_path / 'a.3mf', tmp_path / 'b.3mf'
    first.write_bytes(b'same')
    second.write_bytes(b'same')
    holder = SimpleNamespace()
    _get(holder, first)
    assert _get(holder, second) == (EXTENT, True)
    assert reads == [str(first)]


def test_a_changed_source_is_read_again(tmp_path, reads):
    source = tmp_path / 'model.3mf'
    source.write_bytes(b'before')
    holder = SimpleNamespace()
    _get(holder, source)
    source.write_bytes(b'after')
    assert _get(holder, source) == (EXTENT, False)
    assert holder.source_extent_held[0] == hashlib.sha256(b'after').hexdigest()
    assert reads == [str(source), str(source)]


def test_a_source_that_changes_while_it_is_read_is_not_kept(tmp_path, monkeypatch):
    source = tmp_path / 'model.3mf'
    source.write_bytes(b'before')

    def extent(path):
        source.write_bytes(b'rewritten during the read')
        return dict(EXTENT)
    monkeypatch.setattr(support_clearance, 'source_extent', extent)
    holder = SimpleNamespace()
    assert _get(holder, source) == (EXTENT, False)
    assert getattr(holder, 'source_extent_held', None) is None


def test_the_kept_extent_cannot_be_changed_through_a_returned_copy(tmp_path, reads):
    source = tmp_path / 'model.3mf'
    source.write_bytes(b'model bytes')
    holder = SimpleNamespace()
    first, _ = _get(holder, source)
    first['bounds'][0] = 999.0
    second, reused = _get(holder, source)
    second['height'] = None
    assert reused and _get(holder, source) == (EXTENT, True)


def test_an_unhashable_source_is_read_as_before(tmp_path, monkeypatch):
    def extent(path):
        raise FileNotFoundError(path)
    monkeypatch.setattr(support_clearance, 'source_extent', extent)
    holder = SimpleNamespace()
    with pytest.raises(FileNotFoundError):
        _get(holder, tmp_path / 'missing.3mf')
    assert getattr(holder, 'source_extent_held', None) is None


def test_a_failed_read_keeps_nothing_and_no_holder_is_fine(tmp_path, monkeypatch, reads):
    source = tmp_path / 'model.3mf'
    source.write_bytes(b'model bytes')
    assert _get(None, source) == (EXTENT, False)
    assert _get(None, source) == (EXTENT, False)
    assert len(reads) == 2
    monkeypatch.setattr(support_clearance, 'source_extent', lambda path: None)
    holder = SimpleNamespace()
    assert _get(holder, source) == (None, False)
    assert getattr(holder, 'source_extent_held', None) is None


@pytest.mark.parametrize('held', [None, (), ('sha',), ('sha', None), ('sha', [1, 2]), ['sha', EXTENT], 'sha'])
def test_a_malformed_held_value_is_never_an_extent(held):
    assert coverage_reuse.held_extent(held, 'sha') is None


def test_held_extent_needs_the_exact_hash():
    assert coverage_reuse.held_extent(('sha', EXTENT), 'sha') == EXTENT
    assert coverage_reuse.held_extent(('sha', EXTENT), 'other') is None
    assert coverage_reuse.held_extent(('sha', EXTENT), None) is None
    assert coverage_reuse.held_extent((None, EXTENT), None) is None


def test_the_slice_runner_starts_with_no_extent():
    assert background_slice.BackgroundSlice().source_extent_held is None
