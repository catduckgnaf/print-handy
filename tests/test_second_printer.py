"""Second printer setup: inherited settings, routing, activation, slot intake.

No printer is contacted. Stock is never reduced.
"""
import os

import pytest
import yaml

from print_handy import roster_write, second_printer, settings
from print_handy.bot import routing

HOME = settings.HOME

NEW = {"id": "bench-u1", "model": "snapmaker.u1", "name": "Bench U1",
       "moonraker_url": "http://192.0.2.15:7125"}


def _write(tmp_path, text, name="local.yaml"):
    path = tmp_path / name
    path.write_text(text)
    return path


def _add(path, entry, **kw):
    kw.setdefault("environ", {})
    kw.setdefault("home", HOME)
    kw.setdefault("timestamp", "20261203-120000")
    return roster_write.add_printer(entry, config_path=path, **kw)


def test_user_file_legacy_moonraker_is_moved_onto_the_roster(tmp_path):
    local = _write(tmp_path, 'discord:\n  chat_id: "111"\n  approval_user_id: "999"\n')
    user = _write(tmp_path, "printer:\n  model: flashforge.ad5x\n  name: Garage AD5X\n"
                  "services:\n  moonraker_url: http://192.0.2.10:7125\n"
                  "  spoolman_url: http://spoolman:8000\n", name="user.yaml")
    before_local = local.read_text()
    env = {"PRINT_HANDY_USER_CONFIG": str(user)}
    preview = second_printer.plan(NEW, config_path=local, home=HOME, environ=env, choice="shared")
    assert preview["ok"] is True
    assert preview["applied"] is False
    assert local.read_text() == before_local
    assert "[services] moonraker_url" in preview["message"]
    assert "192.0.2.10" in preview["message"]  # the endpoint, in the before/after rows
    assert "asks which printer" in preview["message"]
    result = _add(local, NEW, environ=env)
    assert result["converted"] is True
    assert result["printer_ids"] == ["garage-ad5x", "bench-u1"]
    assert result["stripped_keys"] == ["[printer] model", "[printer] name", "[services] moonraker_url"]
    parsed_user = yaml.safe_load(user.read_text())
    assert "moonraker_url" not in (parsed_user.get("services") or {})
    assert parsed_user["services"]["spoolman_url"] == "http://spoolman:8000"
    assert "printer" not in parsed_user
    data = settings.load(home=HOME, local=local, environ=env)
    assert data["printers"][0]["moonraker_url"] == "http://192.0.2.10:7125"
    assert data["printers"][1]["moonraker_url"] == "http://192.0.2.15:7125"
    assert data["discord"]["approval_user_id"] == "999"
    assert "chat_id" not in yaml.safe_load(local.read_text())["printers"][1]
    claims = routing.channel_claims(data, "discord")
    assert claims["111"] == ["garage-ad5x", "bench-u1"]


def test_read_only_user_file_names_the_layer_and_writes_nothing(tmp_path, monkeypatch):
    local = _write(tmp_path, 'discord:\n  chat_id: "111"\n')
    user = _write(tmp_path, "services:\n  moonraker_url: http://192.0.2.10:7125\n"
                  "printer:\n  model: flashforge.ad5x\n  name: Garage AD5X\n",
                  name="user.yaml")
    os.chmod(user, 0o444)
    real_access = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: False if path == user and mode == os.W_OK
                        else real_access(path, mode))
    before_local, before_user = local.read_text(), user.read_text()
    env = {"PRINT_HANDY_USER_CONFIG": str(user)}
    with pytest.raises(roster_write.RosterWriteError) as err:
        _add(local, NEW, environ=env)
    assert err.value.outcome == "read_only"
    text = str(err.value)
    assert "user settings file" in text and "[services] moonraker_url" in text
    assert "192.0.2.10" not in text
    assert local.read_text() == before_local
    assert user.read_text() == before_user


def test_failed_restore_reports_backup_instead_of_claiming_no_changes(tmp_path, monkeypatch):
    local = _write(tmp_path, "original")
    user = _write(tmp_path, "original user", name="user.yaml")
    def fail_write(*args, **kwargs):
        raise OSError("write failed")
    copyfile = roster_write.shutil.copyfile
    def fail_restore(src, dst):
        if dst == local:
            raise OSError("restore failed")
        return copyfile(src, dst)
    monkeypatch.setattr(roster_write.setup_wizard, "_atomic_write", fail_write)
    monkeypatch.setattr(roster_write.shutil, "copyfile", fail_restore)
    with pytest.raises(roster_write.RosterWriteError) as err:
        roster_write._commit(local, {}, user, {}, "20261203-120000")
    assert err.value.outcome == "restore_failed"
    assert "backup" in str(err.value)
    assert "Nothing was changed" not in str(err.value)


def test_environment_refusal_names_the_variable_and_not_its_value(tmp_path):
    local = _write(tmp_path, "printer:\n  model: flashforge.ad5x\n  name: Garage AD5X\n"
                   "services:\n  moonraker_url: http://192.0.2.10:7125\n")
    secret = "http://192.0.2.99:7125"
    env = {"PRINT_HANDY__SERVICES__MOONRAKER_URL": secret}
    with pytest.raises(roster_write.RosterWriteError) as err:
        _add(local, NEW, environ=env)
    assert err.value.outcome == "environment"
    assert "PRINT_HANDY__SERVICES__MOONRAKER_URL" in str(err.value)
    assert secret not in str(err.value)
    assert err.value.outcome != "read_only"
    assert local.read_text().startswith("printer:")


def test_duplicate_id_is_a_different_outcome(tmp_path):
    local = _write(tmp_path, "printers:\n  - id: bench-u1\n    name: Bench U1\n"
                   "    model: snapmaker.u1\n    moonraker_url: http://192.0.2.15:7125\n")
    with pytest.raises(roster_write.RosterWriteError) as err:
        _add(local, NEW)
    assert err.value.outcome == "duplicate_id"
    assert err.value.outcome not in {"read_only", "environment"}


def test_dedicated_channel_is_explicit_and_does_not_rewrite_the_first(tmp_path):
    local = _write(tmp_path, 'discord:\n  chat_id: "111"\n  approval_user_id: "999"\n'
                   "printers:\n  - id: garage-ad5x\n    name: Garage AD5X\n"
                   "    model: flashforge.ad5x\n    moonraker_url: http://192.0.2.10:7125\n")
    entry, refusal = second_printer.route_entry(
        NEW, "dedicated", "222", home_channel="111", claimed=())
    assert refusal is None and entry["chat_id"] == "222"
    taken, why = second_printer.route_entry(NEW, "dedicated", "111", home_channel="111")
    assert taken is None and "already claimed" in why and "No channel was created" in why
    result = _add(local, entry)
    parsed = yaml.safe_load(local.read_text())
    assert parsed["discord"]["approval_user_id"] == "999"
    assert parsed["printers"][0].get("chat_id") in (None, "")
    assert parsed["printers"][1]["chat_id"] == "222"
    data = settings.load(home=HOME, local=local, environ={})
    assert routing.channel_claims(data, "discord")["222"] == ["bench-u1"]
    assert "garage-ad5x" in routing.channel_claims(data, "discord")["111"]
    assert "asks which printer" not in second_printer.routing_effect("dedicated", result["after"])


def test_failed_activation_restores_roster_and_routing(tmp_path):
    local = _write(tmp_path, 'discord:\n  chat_id: "111"\n'
                   "printer:\n  model: flashforge.ad5x\n  name: Garage AD5X\n"
                   "services:\n  moonraker_url: http://192.0.2.10:7125\n")
    user = _write(tmp_path, "services:\n  spoolman_url: http://spoolman:8000\n"
                  "  moonraker_url: http://192.0.2.10:7125\n", name="user.yaml")
    # The connection the operator runs is in the user file; the local file also
    # carries it. Stripping both must come back on restore.
    env = {"PRINT_HANDY_USER_CONFIG": str(user)}
    before_local, before_user = local.read_bytes(), user.read_bytes()
    result = _add(local, NEW, environ=env)
    record = second_printer.record_activation(
        result, before_ids=["garage-ad5x"], choice="shared")
    assert second_printer.phase(record, connected_ids=["garage-ad5x"]) == "saved_restart_required"
    assert second_printer.phase(record, connected_ids=result["printer_ids"]) == "ready"
    record["restart_requested"] = True
    record["checked"] = True
    assert second_printer.phase(record, connected_ids=["garage-ad5x"]) == "action_needed"
    restored = second_printer.fail_activation(local)
    assert local.read_bytes() == before_local
    assert user.read_bytes() == before_user
    assert "garage-ad5x" not in restored["before_ids"] or restored["before_ids"] == ["garage-ad5x"]
    assert not (tmp_path / "printer-activation.json").exists()


def test_pre_restart_report_does_not_need_a_printer():
    report = second_printer.pre_restart_report(
        [{"id": "garage-ad5x"}, {"id": "bench-u1"}],
        health={"garage-ad5x": "idle"},
        jobs={"garage-ad5x": "plate 2"},
        prompts={"bench-u1": "which printer"})
    text = second_printer.pre_restart_text(report)
    assert "garage-ad5x: health idle; active job plate 2" in text
    assert "bench-u1: health not checked; active job none; open prompt which printer" in text
    assert "firmware update" in text


def test_slot_intake_never_infers_or_decrements_and_spoolman_outage_does_not_block():
    known = [{"id": "21", "material": "PLA", "colors": ["black"], "weight_g": 800,
              "printer_id": "garage-ad5x", "slot": "1", "label": "black"}]
    skipped = second_printer.slot_intake(
        [{"printer_id": "bench-u1", "slot": "1", "label": "black"}], known=known)
    assert skipped["changes"] == [] and skipped["decremented"] is False
    conflict = second_printer.slot_intake(
        [{"printer_id": "bench-u1", "slot": "2", "choice": "existing", "spool_id": "21"}],
        known=known)
    assert conflict["ok"] is False
    assert any("garage-ad5x" in item for item in conflict["conflicts"])
    assert conflict["shown"][0]["material"] == "PLA"
    assert conflict["shown"][0]["weight_g"] == 800
    replace = second_printer.slot_intake(
        [{"printer_id": "bench-u1", "slot": "1", "choice": "existing", "spool_id": "21"}],
        known=[{"id": "21", "material": "PLA", "colors": ["black"], "weight_g": 800}],
        bindings={("bench-u1", "1"): "9"})
    assert replace["needs_confirmation"] and replace["changes"] == []
    confirmed = second_printer.slot_intake(
        [{"printer_id": "bench-u1", "slot": "1", "choice": "existing",
          "spool_id": "21", "confirmed": True}],
        known=[{"id": "21", "material": "PLA", "colors": ["black"], "weight_g": 800}],
        bindings={("bench-u1", "1"): "9"})
    assert confirmed["ok"] is True and confirmed["decremented"] is False
    outage = second_printer.slot_intake(
        [{"printer_id": "bench-u1", "slot": "1", "choice": "unknown"}], spoolman_ok=False)
    assert outage["blocked_registration"] is False
    assert outage["warning"] and "not blocked" in outage["warning"]
    assert outage["decremented"] is False
    assert outage["changes"] == []
