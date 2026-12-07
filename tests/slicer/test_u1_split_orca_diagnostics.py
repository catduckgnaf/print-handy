"""Failure evidence for the opt-in synthetic real Orca regression."""

import pytest

from print_handy.core import orca_adapter
from tests.slicer.test_u1_split_real import _show_slicer_logs_on_failure


def test_synthetic_orca_failure_exposes_retained_logs_and_reraises(tmp_path, monkeypatch, capsys):
    (tmp_path / "orca.log").write_text("specific Orca rejection")
    (tmp_path / "bambu.log").write_text("fallback rejection")
    monkeypatch.setattr(orca_adapter, "_keep_failure_logs", lambda folder: tmp_path)
    with pytest.raises(RuntimeError, match="slice failed"):
        with _show_slicer_logs_on_failure(monkeypatch):
            orca_adapter._keep_failure_logs(tmp_path)
            raise RuntimeError("slice failed")
    output = capsys.readouterr().out
    assert "specific Orca rejection" in output
    assert "fallback rejection" in output


def test_synthetic_orca_success_does_not_expose_logs(tmp_path, monkeypatch, capsys):
    (tmp_path / "orca.log").write_text("not printed")
    monkeypatch.setattr(orca_adapter, "_keep_failure_logs", lambda folder: tmp_path)
    with _show_slicer_logs_on_failure(monkeypatch):
        orca_adapter._keep_failure_logs(tmp_path)
    assert capsys.readouterr().out == ""
