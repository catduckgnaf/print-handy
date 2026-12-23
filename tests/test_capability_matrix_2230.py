"""docs/CAPABILITY-MATRIX.md is generated, and every claim in it still has its evidence (#2230)."""
import ast
import importlib.util
from pathlib import Path

import pytest

from print_handy import printers
from print_handy.printers.base import COLOR_SYSTEMS
from tests import roster_2230 as rosters
from tests.printers import test_backends_2230 as backends

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("capability_matrix", ROOT / "scripts" / "capability_matrix.py")
matrix = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(matrix)


def test_the_page_is_what_the_generator_writes():
    assert matrix.PAGE.read_text(encoding="utf-8") == matrix.render(), \
        "docs/CAPABILITY-MATRIX.md is stale: run python scripts/capability_matrix.py"


def test_the_rows_are_the_registry_and_the_rosters_the_tests_run():
    assert set(matrix.MODELS) == set(printers.VENDORS)
    assert matrix.MODELS == backends.MODELS
    assert set(matrix.ARCHITECTURES) == set(COLOR_SYSTEMS)
    assert matrix.ROSTERS == tuple(rosters.ROSTERS)


@pytest.mark.parametrize("test_id", matrix.cited_tests())
def test_every_cited_test_exists(test_id):
    path, _, name = test_id.partition("::")
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    names = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert name in names, f"{test_id} is cited in the capability matrix and does not exist"


@pytest.mark.parametrize("page,text", matrix.physical_quotes())
def test_every_physical_claim_is_still_recorded(page, text):
    assert text in (ROOT / "docs" / page).read_text(encoding="utf-8")


def test_a_refused_cell_is_one_the_code_refuses():
    """The six non-Moonraker packages refuse the Moonraker-only operations; Moonraker ones refuse none."""
    for vendor in matrix.MODELS:
        cells = {name: matrix.cell(vendor, name, command) for name, command, _tests in matrix.OPERATIONS}
        refused = {name for name, value in cells.items() if value == matrix.REFUSED}
        moonraker = printers.VENDORS[vendor].connection == "moonraker"
        assert ("Emergency stop and restarts" in refused) is not moonraker
        assert not refused & {"Read status", "Upload and start", "Pause, resume, cancel"}


def test_only_recorded_machines_are_called_physically_verified():
    page = matrix.PAGE.read_text(encoding="utf-8")
    rows = [line for line in page.splitlines() if line.startswith("| `") and matrix.PHYSICAL in line]
    assert [row.split("|")[1].strip() for row in rows] == ["`bambulab`"]
    assert f"{matrix.PHYSICAL} (A1)" in rows[0]
