"""The Klipper batch check (rig/vklipper): how it judges a run, and the CI job around it.

The check itself needs Docker and runs in ci.yml's klipper-accepts-gcode job. Here its verdict is tested
on what Klipper really leaves behind, and the job is held to the promises its comment makes.
"""
import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("vklipper_batch_check", ROOT / "rig" / "vklipper" / "batch_check.py")
batch_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(batch_check)

FINISHED = "Configured MCU 'mcu' (500 moves)\nExiting (print time 176.060s)\n"


@pytest.mark.parametrize("returncode,log,stderr,accepted,reason", [
    (0, FINISHED, "", True, "(print time 176.060s)"),
    # Klipper exits 0 on a macro it does not have: only the log tells
    (0, 'Unknown command:"NO_SUCH_MACRO"\n' + FINISHED, "", False, "unknown command NO_SUCH_MACRO"),
    # Snapmaker's fork puts a time stamp in front of its log lines
    (0, '12-24 18:22:01.120:Unknown command:"T9"\n12-24 18:22:01.130:Exiting (print time 1.0s)\n', "", False,
     "unknown command T9"),
    # The first error is the cause, the rest follow from it
    (255, FINISHED, "GCODE ERROR: Must home Z axis first: 5.000 5.000 0.490 [0.000]\nGCODE ERROR: Move out of range\n",
     False, "Must home Z axis first: 5.000 5.000 0.490 [0.000] (and 1 more errors)"),
    (255, "Config error\nTraceback (most recent call last):\n  File \"x\"\nconfigparser.Error: bad option\n"
          "Exiting (print time 0.0s)\n", "", False, "exit 255: configparser.Error: bad option"),
    # A run that ended early without an error is not a pass
    (0, "Starting Klippy...\n", "", False, "exit 0: Starting Klippy..."),
])
def test_verdict(returncode, log, stderr, accepted, reason):
    assert batch_check.verdict(returncode, log, stderr, allowed=set()) == (accepted, reason)


def test_an_allowed_unknown_command_passes():
    log = 'Unknown command:"SET_TIME_LAPSE_CAMERA"\n' + FINISHED
    assert batch_check.verdict(0, log, "", allowed={"SET_TIME_LAPSE_CAMERA"})[0] is True


def job():
    workflow = yaml.load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    return workflow["jobs"]["klipper-accepts-gcode"]


def test_the_job_reports_without_blocking_a_release():
    # docker-publish needs a green CI run; this job builds from outside repositories
    assert job()["continue-on-error"] == "true"


def test_the_check_proves_itself_before_it_judges_our_gcode():
    runs = [step.get("run", "") for step in job()["steps"]]
    order = [next(i for i, run in enumerate(runs) if text in run)
             for text in ("slice_samples.py", "build u1 ad5x", "ci.sh selftest", "ci.sh samples")]
    assert order == sorted(order)


def test_every_outside_source_of_the_images_is_pinned():
    dockerfile = (ROOT / "rig" / "vklipper" / "Dockerfile").read_text(encoding="utf-8")
    fetched = [line.split("fetch ", 1)[1].split()[1] for line in dockerfile.splitlines()
               if line.startswith(("RUN fetch ", " && fetch "))]
    assert len(fetched) == 5
    assert all(len(commit) == 40 and set(commit) <= set("0123456789abcdef") for commit in fetched)
    assert "virtual-klipper-printer@sha256:" in dockerfile
