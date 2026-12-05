"""Regression coverage for failure after the roster has been saved."""
from pathlib import Path

import pytest

from print_handy import roster_write, second_printer, settings
from print_handy.webui import printers_page


@pytest.fixture
def saved_roster(tmp_path, monkeypatch):
    target = tmp_path / "local.yaml"
    user = tmp_path / "user.yaml"
    backup = tmp_path / "local.bak"
    user_backup = tmp_path / "user.bak"
    target.write_bytes(b"new roster")
    user.write_bytes(b"new user")
    backup.write_bytes(b"old roster")
    user_backup.write_bytes(b"old user")
    result = {"path": target, "backup": backup, "user_path": user,
              "user_backup": user_backup, "printer_ids": ["old", "new"]}
    monkeypatch.setattr(printers_page, "_routed_entry", lambda *a: ({"id": "new", "name": "New"}, None))
    monkeypatch.setattr(roster_write, "add_printer", lambda *a, **kw: result)
    return result


def test_marker_write_failure_restores_both_files_and_previous_marker(saved_roster, monkeypatch):
    marker = second_printer.activation_path(saved_roster["path"])
    marker.write_bytes(b"previous marker")
    def fail_replace(*args):
        raise OSError("marker rename failed")
    monkeypatch.setattr("os.replace", fail_replace)
    ok, message = printers_page.add({"routing": ["shared"]}, [{"id": "old"}])
    assert not ok
    assert "restored" in message.lower()
    assert saved_roster["path"].read_bytes() == b"old roster"
    assert saved_roster["user_path"].read_bytes() == b"old user"
    assert marker.read_bytes() == b"previous marker"
    assert sorted(p.name for p in marker.parent.iterdir()) == sorted(
        ["local.yaml", "user.yaml", "local.bak", "user.bak", marker.name])


def test_real_roster_write_is_rolled_back_when_recording_fails(tmp_path, monkeypatch):
    local = tmp_path / "local.yaml"
    user = tmp_path / "user.yaml"
    local.write_text("printer:\n  model: flashforge.ad5x\n  name: Garage AD5X\n"
                     "services:\n  moonraker_url: http://192.0.2.10:7125\n")
    user.write_text("services:\n  moonraker_url: http://192.0.2.10:7125\n")
    before_local, before_user = local.read_bytes(), user.read_bytes()
    environ = {"PRINT_HANDY_CONFIG": str(local), "PRINT_HANDY_USER_CONFIG": str(user)}
    roster = settings.printers(settings.load(local=local, environ=environ))
    def fail_record(*args, **kwargs):
        assert local.read_bytes() != before_local
        assert user.read_bytes() != before_user
        raise OSError("cannot record activation")
    monkeypatch.setattr(second_printer, "record_activation", fail_record)
    ok, message = printers_page.add(
        {"name": ["Bench AD5X"], "model": ["flashforge.ad5x"],
         "address": ["http://192.0.2.11:7125"], "routing": ["shared"]},
        roster, environ=environ)
    assert not ok and "restored" in message.lower()
    assert local.read_bytes() == before_local
    assert user.read_bytes() == before_user
    assert not second_printer.activation_path(local).exists()


def test_rollback_failure_is_reported_and_other_file_is_attempted(saved_roster, monkeypatch):
    monkeypatch.setattr(second_printer, "record_activation", lambda *a, **kw: (_ for _ in ()).throw(OSError("marker failed")))
    copyfile = second_printer.shutil.copyfile
    def failing_copy(src, dest):
        if Path(dest) == saved_roster["path"]:
            raise OSError("restore denied")
        return copyfile(src, dest)
    monkeypatch.setattr(second_printer.shutil, "copyfile", failing_copy)
    ok, message = printers_page.add({"routing": ["shared"]}, [{"id": "old"}])
    assert not ok
    assert "could not" in message.lower() or "failed" in message.lower()
    assert saved_roster["backup"].name in message
    assert saved_roster["path"].read_bytes() == b"new roster"
    assert saved_roster["user_path"].read_bytes() == b"old user"
