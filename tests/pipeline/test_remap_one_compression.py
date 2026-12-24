"""The remap slice route compresses its package once and checks the file it wrote.

slice_route.export_per_part used to write a staged remapped package, read it
back, move its build items and write the package again, so a painted model was
compressed twice. It now moves the build items of the members remap_package
checked in memory, writes once, and compares what the file reads back with the
members every check read. The members, their order and their compression must
stay what the two writes gave.
"""
import re
import zipfile
from unittest.mock import patch

import pytest

from print_handy.core import color_geometry, package_remap, remap_integrity, slice_route
from tests.pipeline.test_feature_filament_remap_1155 import _painted_source
from tests.pipeline.test_remap_package_prusa_1155 import PRUSA_CASE
from tests.pipeline.test_slice_route_1279 import decisions, two_part_source

MODEL = "3D/3dmodel.model"


def _prusa_source(path):
    path.write_bytes(PRUSA_CASE.read_bytes())
    return path


def _off_center_source(path):
    """A painted project whose build items are turned and far off the bed."""
    _painted_source(path)
    with zipfile.ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    shifts = iter((b"-300.5 12.25 0", b"-200 70.125 0"))
    entries[MODEL], moved = re.subn(
        rb'<item\b[^>]*?(objectid="\d+")[^>]*?/>',
        lambda m: b'<item ' + m.group(1) + b' transform="0 1 0 -1 0 0 0 0 1 ' + next(shifts) + b'"/>', entries[MODEL])
    assert moved == 2
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path


SOURCES = {"unpainted": (two_part_source, {1: 3, 2: 1}), "painted": (_painted_source, {1: 3, 2: 1}),
           "prusa-painted": (_prusa_source, {1: 2, 2: 1}), "off-center": (_off_center_source, {1: 3, 2: 1})}


@pytest.fixture(params=sorted(SOURCES))
def job(request, tmp_path):
    """(source, target, decisions) of a job that takes the remap route."""
    make, picks = SOURCES[request.param]
    source = make(tmp_path / "s.3mf")
    (tmp_path / "out").mkdir()
    return source, tmp_path / "out" / "geometry.3mf", decisions(source, picks)


def _members(path):
    with zipfile.ZipFile(path) as archive:
        return [(info.filename, info.compress_type, archive.read(info)) for info in archive.infolist()]


def _two_writes(source, target, job_decisions):
    """The members the removed code wrote: a staged package, read back, moved and written again."""
    chosen = slice_route.plan(source, job_decisions)
    _tools, measured = color_geometry.export_color_geometry(source, None, job_decisions, ranges_carried=True)
    staged = target.with_name("staged.3mf")
    package_remap.remap_package(source, staged, chosen["filament_map"])
    with zipfile.ZipFile(staged) as archive:
        payload = {name: archive.read(name) for name in archive.namelist()}
    payload[MODEL] = slice_route._translate_build(payload, measured.get("translation_mm") or [0.0, 0.0, 0.0])
    if chosen["family"] == "prusa":
        payload["Metadata/Slic3r_PE_model.config"] = slice_route._prusa_objects_on_role_filament(payload)
    again = target.with_name("again.3mf")
    package_remap.write_package_atomically(again, payload, source=source)
    members = _members(again)
    staged.unlink()
    again.unlink()
    return members


def test_the_remap_route_compresses_each_member_once(job):
    source, target, job_decisions = job
    compressed = []
    real = zipfile.ZipFile.writestr

    def counted(self, name, data, *args, **kwargs):
        compressed.append(name)
        return real(self, name, data, *args, **kwargs)
    with patch.object(zipfile.ZipFile, "writestr", counted):
        _tools, geometry = slice_route.export_per_part(source, target, job_decisions)
    assert geometry["slice_route"]["route"] == "remap"
    assert compressed.count(MODEL) == 1
    assert sorted(compressed) == sorted(name for name, _kind, _data in _members(target))


def test_the_package_is_the_one_two_writes_gave(job):
    source, target, job_decisions = job
    expected = _two_writes(source, target, job_decisions)
    slice_route.export_per_part(source, target, job_decisions)
    assert _members(target) == expected
    assert [path.name for path in target.parent.iterdir()] == [target.name]


def test_the_final_file_is_synced_tested_and_read_back_before_it_replaces_the_target(job):
    source, target, job_decisions = job
    steps = []

    def noting(owner, name, step):
        real = getattr(owner, name)
        return patch.object(owner, name, lambda *a, **k: (steps.append(step), real(*a, **k))[1])
    with noting(remap_integrity, "verify_remapped_package", "integrity"), \
            noting(package_remap.os, "fsync", "fsync"), noting(zipfile.ZipFile, "testzip", "testzip"), \
            noting(zipfile.ZipFile, "read", "read"), noting(package_remap.os, "replace", "replace"):
        slice_route.export_per_part(source, target, job_decisions)
    members = len(_members(target))
    after = steps[steps.index("integrity") + 1:]
    assert after == ["fsync", "testzip"] + ["read"] * members + ["replace"]


@pytest.mark.parametrize("existing", [None, b"existing destination sentinel"])
def test_a_file_that_does_not_read_back_as_checked_is_refused_and_leaves_nothing(job, existing):
    """A sound zip holding other bytes than the checked ones: its CRC test alone cannot tell."""
    source, target, job_decisions = job
    if existing is not None:
        target.write_bytes(existing)
    real = zipfile.ZipFile.writestr

    def altered(self, name, data, *args, **kwargs):
        return real(self, name, data.replace(b"<vertices>", b"<vertices >", 1) if name == MODEL else data,
                    *args, **kwargs)
    with patch.object(zipfile.ZipFile, "writestr", altered):
        with pytest.raises(RuntimeError, match="staged 3MF package failed its integrity check"):
            slice_route.export_per_part(source, target, job_decisions)
    assert [path.name for path in target.parent.iterdir()] == ([] if existing is None else [target.name])
    assert existing is None or target.read_bytes() == existing


def test_a_damaged_file_is_refused_and_leaves_nothing(job):
    source, target, job_decisions = job
    with patch.object(zipfile.ZipFile, "testzip", lambda self: MODEL):
        with pytest.raises(RuntimeError, match="staged 3MF package failed its integrity check"):
            slice_route.export_per_part(source, target, job_decisions)
    assert list(target.parent.iterdir()) == []


def test_remap_package_without_a_target_returns_the_checked_members_and_writes_nothing(tmp_path):
    source = two_part_source(tmp_path / "s.3mf")
    before, files = source.read_bytes(), sorted(tmp_path.rglob("*.*"))
    report = package_remap.remap_package(source, None, {1: 2, 2: 1})
    assert sorted(tmp_path.rglob("*.*")) == files and source.read_bytes() == before
    written = package_remap.remap_package(source, tmp_path / "out.3mf", {1: 2, 2: 1})
    members = [(name, data) for name, _kind, data in _members(tmp_path / "out.3mf")]
    assert list(report.pop("payload").items()) == members
    assert written.pop("converted_sha256") and report == written
    with patch.object(package_remap, "remap_extruder_metadata",
                      lambda data, mapping, *, member: data.replace(b'value="1"', b'value="7"')):
        with pytest.raises(RuntimeError, match="still names extruder 7"):
            package_remap.remap_package(source, None, {1: 2, 2: 1})
