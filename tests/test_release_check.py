"""Tests for the release check (scripts/check_release.py).

The check exists because of named past failures (docs/history/RELEASE-CHECKLIST.md,
audit rows A2/A10/A12/A13): notes assembled from memory missed merged PRs,
and release notes were never spelling-scanned because they are not a PR
diff. These tests pin the fail-closed behavior on fixture checkouts.
"""

import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_release.py"
sys.path.insert(0, str(ROOT / "scripts"))
import check_release  # noqa: E402


class SubjectParsing(unittest.TestCase):
    def test_trailing_squash_numbers_only(self):
        subjects = [
            "feat: thing (#123)",
            "fix: other (#45) ",
            "docs: mentions #999 in the middle",
            "chore: no number at all",
            "merge: (#123) duplicate",
        ]
        self.assertEqual(
            check_release.pr_numbers_from_subjects(subjects), [45, 123])

    def test_internal_section_bounds(self):
        text = ("# Unreleased\n\n- x\n\n# Version 1.2.3\n\n- a #10\n\n"
                "# Version 1.2.2\n\n- b #20\n")
        section = check_release.internal_section(text, "1.2.3")
        self.assertIn("#10", section)
        self.assertNotIn("#20", section)
        self.assertIsNone(check_release.internal_section(text, "9.9.9"))


class ReleaseCheckBehaviour(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.root = base / "repo"
        (self.root / "print_handy").mkdir(parents=True)
        (self.root / "docs" / "history").mkdir(parents=True)
        self.write_tree(version="1.2.3", internal_has_section=True)
        self.notes = base / "notes.md"
        self.notes.write_text("Covers #10 and #20, in color.\n")
        self.range_file = base / "range.txt"
        self.range_file.write_text("feat: a (#10)\nfix: b (#20)\n")

    def tearDown(self):
        self.tmp.cleanup()

    def write_tree(self, version, internal_has_section):
        (self.root / "print_handy" / "__init__.py").write_text(
            f'__version__ = "{version}"\n')
        (self.root / "README.md").write_text(
            f"Current release: **{version}**\n")
        section = (f"# Version {version}\n\n- a #10\n- b #20\n"
                   if internal_has_section else "# Unreleased\n\n- x\n")
        (self.root / "docs" / "history" / "INTERNAL_RELEASE_NOTES.md").write_text(
            "# Print Handy Internal Release Notes\n\n" + section)

    def run_cli(self, *extra):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--version", "1.2.3",
             "--notes", str(self.notes), "--root", str(self.root),
             "--internal-notes",
             str(self.root / "docs" / "history" / "INTERNAL_RELEASE_NOTES.md"),
             "--range-file", str(self.range_file), *extra],
            capture_output=True, text=True)

    def test_complete_release_passes(self):
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_missing_pr_in_notes_fails_closed(self):
        self.notes.write_text("Covers #10 only.\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("#20", result.stdout)

    def test_missing_internal_section_fails_closed(self):
        self.write_tree(version="1.2.3", internal_has_section=False)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("no '# Version 1.2.3' section", result.stdout)

    def test_version_mismatch_fails_closed(self):
        self.write_tree(version="1.2.2", internal_has_section=True)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("__version__ is 1.2.2", result.stdout)
        self.assertIn("Current release is 1.2.2", result.stdout)

    def test_stale_download_tag_in_readme_fails_closed(self):
        """The quickstart fetched docker-compose.yml and .env.example from 2.3.5 until 2.3.8."""
        readme = self.root / "README.md"
        base = "https://raw.githubusercontent.com/catduckgnaf/print-handy"
        current = readme.read_text()
        readme.write_text(
            current + f"curl -fLO {base}/1.2.3/docker-compose.yml\n"
            f"![shot]({base}/main/assets/shot.png)\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        readme.write_text(
            current + f"curl -fLO {base}/1.2.3/docker-compose.yml\n"
            f"curl -fL {base}/1.2.0/.env.example -o .env\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("a download URL fetches from tag 1.2.0", result.stdout)
        self.assertNotIn("from tag 1.2.3", result.stdout)

    def test_british_spelling_in_notes_fails_closed(self):
        self.notes.write_text("Covers #10 and #20, in colour.\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("color", result.stdout)

    def test_fill_writes_the_coverage_line_and_then_passes(self):
        """2.3.6: the bump PR first failed with 99 range PRs missing from hand-copied notes."""
        self.notes.write_text("# Draft\n\nCovers #10.\n\n## References\n\n- links\n")
        internal = self.root / "docs" / "history" / "INTERNAL_RELEASE_NOTES.md"
        internal.write_text("# Notes\n\n# Version 1.2.3\n\n- a #10\n\n# Version 1.2.2\n\n- old #5\n")
        self.assertEqual(self.run_cli().returncode, 1)
        result = self.run_cli("--fill")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = "Merged PRs covered by this release range: #10, #20."
        notes = self.notes.read_text()
        self.assertIn(line + "\n\n## References", notes)
        self.assertIn("coverage line of the draft notes", result.stdout)
        self.assertIn("#20", result.stdout.split("coverage line of the draft")[1])
        text = internal.read_text()
        self.assertIn("- a #10\n\n" + line + "\n\n# Version 1.2.2\n\n- old #5\n", text)
        # Rerunning is a no-op, and a stale line is rewritten in place, not duplicated.
        self.assertEqual(self.run_cli("--fill").returncode, 0)
        self.assertEqual(self.notes.read_text(), notes)
        self.assertEqual(internal.read_text(), text)
        self.range_file.write_text("feat: a (#10)\nfix: b (#20)\nfix: c (#30)\n")
        self.assertEqual(self.run_cli("--fill").returncode, 0)
        self.assertEqual(self.notes.read_text().count("covered by this release range"), 1)
        self.assertIn("#10, #20, #30.", internal.read_text())

    def test_fill_never_invents_a_missing_internal_section(self):
        self.write_tree(version="1.2.3", internal_has_section=False)
        result = self.run_cli("--fill")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no '# Version 1.2.3' section", result.stdout)
        internal = self.root / "docs" / "history" / "INTERNAL_RELEASE_NOTES.md"
        self.assertNotIn("covered by this release range", internal.read_text())

    def test_empty_range_fails_closed(self):
        self.range_file.write_text("no numbers here\n")
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("empty ancestry range", result.stdout)


if __name__ == "__main__":
    unittest.main()
