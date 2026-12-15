"""Ticked tracker boxes cite a test that exists in the tree, or an evidence: note."""
import contextlib
import importlib.util
import io
import json
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_tracker_evidence.py"
_spec = importlib.util.spec_from_file_location("tracker_evidence", SCRIPT)
assert _spec is not None and _spec.loader is not None
tracker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tracker)

# Importing this file would stop the run: the checker must only parse it.
SAMPLE = textwrap.dedent("""\
    raise SystemExit("test code was imported")


    def test_route():
        pass


    class RouteTests:
        def test_page(self):
            pass


    class PhoneRouteTests(RouteTests):
        pass


    if True:
        async def test_stream():
            pass
    """)

CLEAN = textwrap.dedent("""\
    ### Acceptance criteria
    - [x] Route answers. (done: #1; `tests/test_sample.py::test_route`)
    - [x] Page renders. tests/test_sample.py::RouteTests::test_page
    - [x] Phone page renders. tests/test_sample.py::PhoneRouteTests::test_page[375]
    - [x] Stream opens. tests/test_sample.py::test_stream
    - [x] Real-device pass. evidence: live check in #1082
    - [ ] Not done yet, no citation needed.
    ### Before submitting
    - [x] I searched existing issues.
    """)


class TrackerEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_sample.py").write_text(SAMPLE, encoding="utf-8")

    def check(self, body):
        return tracker.check(self.root, body)

    def test_a_clean_body_has_no_problems(self):
        lines, counts = self.check(CLEAN)
        self.assertEqual([], lines)
        # The form's own checkbox answer is not a tracker item.
        self.assertEqual({"ticked": 5, "cited": 5, "flagged": 0, "problems": 0, "unticked": 1}, counts)

    def test_a_ticked_box_with_no_citation_is_reported(self):
        body = "## Phase 1\n- [x] Fixture starts with one call. (done: #1783)\n"
        lines, counts = self.check(body)
        self.assertEqual(1, len(lines))
        self.assertTrue(lines[0].startswith("line 2 (Phase 1): no citation: 'Fixture starts"), lines)
        self.assertEqual((1, 0, 1), (counts["ticked"], counts["cited"], counts["problems"]))

    def test_a_bare_test_file_is_not_a_citation(self):
        lines, counts = self.check("- [x] Tokens exist. (done: #2004; `tests/test_sample.py` guards them)\n")
        self.assertEqual(1, len(lines))
        self.assertIn("no citation (names tests/test_sample.py but no test in it)", lines[0])
        self.assertEqual(0, counts["cited"])

    def test_a_cited_file_missing_from_the_tree_is_reported(self):
        lines, counts = self.check("- [x] Audit runs. tests/test_gone.py::test_audit\n")
        self.assertEqual(["line 1: cites tests/test_gone.py, which is not in this tree."], lines)
        self.assertEqual(1, counts["cited"])

    def test_a_cited_file_outside_the_tree_is_reported(self):
        lines, _ = self.check("- [x] Escapes. tests/../../test_sample.py::test_route\n")
        self.assertEqual(["line 1: cites tests/../../test_sample.py, which is not in this tree."], lines)

    def test_a_cited_name_the_file_does_not_define_is_reported(self):
        body = ("- [x] Missing. tests/test_sample.py::test_missing\n"
                "- [x] Wrong class. tests/test_sample.py::OtherTests::test_page\n"
                "- [x] Not a class. tests/test_sample.py::test_route::test_page\n")
        lines, counts = self.check(body)
        self.assertEqual([
            "line 1: cites tests/test_sample.py::test_missing, which tests/test_sample.py does not define.",
            "line 2: cites tests/test_sample.py::OtherTests::test_page, which tests/test_sample.py does not define.",
            "line 3: cites tests/test_sample.py::test_route::test_page, which tests/test_sample.py does not define.",
        ], lines)
        self.assertEqual(3, counts["cited"])

    def test_a_method_cited_without_its_class_names_the_pytest_id(self):
        lines, _ = self.check("- [x] Page. tests/test_sample.py::test_page\n")
        self.assertEqual(1, len(lines))
        # Two classes define it (one by inheritance), so no single id is suggested.
        self.assertTrue(lines[0].endswith("which tests/test_sample.py does not define."), lines)
        (self.root / "tests" / "test_one.py").write_text("class OneTests:\n    def test_x(self):\n        pass\n",
                                                          encoding="utf-8")
        lines, _ = self.check("- [x] X. tests/test_one.py::test_x\n")
        self.assertEqual(["line 1: cites tests/test_one.py::test_x, which tests/test_one.py does not define "
                          "(pytest's id is tests/test_one.py::OneTests::test_x)."], lines)

    def test_definitions_inside_module_level_blocks_that_run_are_found(self):
        # #2059: pytest collects what a module-level for over a non-empty literal, a for or
        # while else, and a try body or its finally define. The file is parsed, never imported.
        (self.root / "tests" / "test_loops.py").write_text(textwrap.dedent("""\
            raise SystemExit("test code was imported")
            for size in (1,):
                def test_in_for():
                    pass
            else:
                def test_in_for_else():
                    pass
            for size in (1,):
                continue
            else:
                def test_in_for_else_after_continue():
                    pass
            for size in (1,):
                def test_before_break():
                    pass
                break
            for size in (1,):
                def test_before_continue():
                    pass
                continue
            for size in (1,):
                def test_before_cond_break():
                    pass
                if size:
                    break
            for size in (1,):
                with open(__file__) as _fh:
                    def test_in_with_before_break():
                        pass
                    break
            for size in (1,):
                try:
                    def test_in_try_before_break():
                        pass
                    break
                finally:
                    def test_in_finally_after_break():
                        pass
            for size in (1,):
                if False:
                    break
                def test_after_dead_break():
                    pass
            for size in (1,):
                try:
                    pass
                except Exception:
                    break
                def test_after_dead_except_break():
                    pass
            for size in (1,):
                try:
                    def _helper():
                        pass
                except Exception:
                    break
                def test_after_bare_def_except_break():
                    pass
            while False:
                pass
            else:
                def test_in_while_else():
                    pass
            try:
                def test_in_try():
                    pass
            finally:
                def test_in_finally():
                    pass
            try:
                def test_before_raise_in_caught_try():
                    pass
                1 / 0
            except ZeroDivisionError:
                pass
            def test_after_caught_try():
                pass
            try:
                1 / 0
                def test_in_try_finally_without_except():
                    pass
            finally:
                pass
            for size in (1,):
                if False:
                    break
            else:
                def test_in_for_else_after_dead_if_false_break():
                    pass
            for size in (1,):
                if True:
                    pass
                else:
                    break
            else:
                def test_in_for_else_after_dead_if_true_else_break():
                    pass
            for size in (1,):
                continue
                break
            else:
                def test_in_for_else_after_continue_before_break():
                    pass
            for size in ():
                break
            else:
                def test_in_empty_for_else_with_break():
                    pass
            try:
                for size in (1,):
                    def test_in_name_target_for_in_caught_try():
                        pass
            except TypeError:
                pass
            """), encoding="utf-8")
        body = ("- [x] For. tests/test_loops.py::test_in_for\n"
                "- [x] For else. tests/test_loops.py::test_in_for_else\n"
                "- [x] For else after continue. tests/test_loops.py::test_in_for_else_after_continue\n"
                "- [x] Before break. tests/test_loops.py::test_before_break\n"
                "- [x] Before continue. tests/test_loops.py::test_before_continue\n"
                "- [x] Before cond break. tests/test_loops.py::test_before_cond_break\n"
                "- [x] In with before break. tests/test_loops.py::test_in_with_before_break\n"
                "- [x] In try before break. tests/test_loops.py::test_in_try_before_break\n"
                "- [x] In finally after break. tests/test_loops.py::test_in_finally_after_break\n"
                "- [x] After dead break. tests/test_loops.py::test_after_dead_break\n"
                "- [x] After dead except break. tests/test_loops.py::test_after_dead_except_break\n"
                "- [x] After bare def except break. tests/test_loops.py::test_after_bare_def_except_break\n"
                "- [x] While else. tests/test_loops.py::test_in_while_else\n"
                "- [x] Try. tests/test_loops.py::test_in_try\n"
                "- [x] Finally. tests/test_loops.py::test_in_finally\n"
                "- [x] Before raise in caught try. tests/test_loops.py::test_before_raise_in_caught_try\n"
                "- [x] After caught try. tests/test_loops.py::test_after_caught_try\n"
                "- [x] Try finally without except. tests/test_loops.py::test_in_try_finally_without_except\n"
                "- [x] For else dead if False break. tests/test_loops.py::test_in_for_else_after_dead_if_false_break\n"
                "- [x] For else dead if True else break. tests/test_loops.py::test_in_for_else_after_dead_if_true_else_break\n"
                "- [x] For else continue before break. tests/test_loops.py::test_in_for_else_after_continue_before_break\n"
                "- [x] Empty for else with break. tests/test_loops.py::test_in_empty_for_else_with_break\n"
                "- [x] Name target for in caught try. tests/test_loops.py::test_in_name_target_for_in_caught_try\n")
        lines, counts = self.check(body)
        self.assertEqual([], lines)
        self.assertEqual(23, counts["cited"])

    def test_tests_under_an_if_that_is_not_a_literal_constant_are_not_collectable(self):
        # #2084 review: if 1 == 2 never runs its body, and any non-literal condition may
        # go either way, so neither branch counts; a literal if True / if False still does.
        (self.root / "tests" / "test_ifs.py").write_text(textwrap.dedent("""\
            import sys
            if 1 == 2:
                def test_in_if_one_equals_two():
                    pass
            if sys.platform == "linux":
                def test_in_if_platform():
                    pass
            else:
                def test_in_else_platform():
                    pass
            if False:
                pass
            else:
                def test_in_else_of_if_false():
                    pass
            """), encoding="utf-8")
        missing = ("test_in_if_one_equals_two", "test_in_if_platform", "test_in_else_platform")
        body = "".join(f"- [x] Case. tests/test_ifs.py::{name}\n" for name in missing)
        body += "- [x] Else of if False. tests/test_ifs.py::test_in_else_of_if_false\n"
        lines, counts = self.check(body)
        self.assertEqual(len(missing), len(lines), lines)
        for line, name in zip(lines, missing, strict=True):
            self.assertIn(f"cites tests/test_ifs.py::{name}, which", line)

    def test_definitions_that_cannot_raise_in_a_caught_try_are_collectable(self):
        # #2092 review: a def whose defaults are literal constants, a plain class whose
        # body cannot raise, and a for that unpacks literal tuples of the right length
        # all run inside a try with a handler, and so does what follows them; nested
        # literal tuples are literal constants for a module-level for too.
        (self.root / "tests" / "test_safe_in_try.py").write_text(textwrap.dedent("""\
            try:
                def test_constant_default(x=1, *, y=(2, "a"), z=None):
                    pass
                class TestPlain:
                    \"\"\"Docstring.\"\"\"
                    def test_method(self, size=3):
                        pass
                for a, b in ((1, 2), (3, 4)):
                    def test_in_unpacking_for_in_caught_try():
                        pass
                else:
                    def test_in_unpacking_for_else_in_caught_try():
                        pass
                def test_after_the_safe_statements():
                    pass
            except ImportError:
                pass
            for a, b in ((1, 2),):
                def test_in_unpacking_for_at_module_level():
                    pass
            """), encoding="utf-8")
        names = ("test_constant_default", "TestPlain::test_method",
                 "test_in_unpacking_for_in_caught_try", "test_in_unpacking_for_else_in_caught_try",
                 "test_after_the_safe_statements", "test_in_unpacking_for_at_module_level")
        body = "".join(f"- [x] Case. tests/test_safe_in_try.py::{name}\n" for name in names)
        lines, counts = self.check(body)
        self.assertEqual([], lines)
        self.assertEqual(len(names), counts["cited"])

    def test_definitions_that_may_raise_in_a_caught_try_stay_uncollectable(self):
        # The #2092 widening stays narrow: a computed default, a class with a base or a
        # body that may raise, and a for whose items do not unpack to its target may each
        # raise into the handler and skip what follows.
        (self.root / "tests" / "test_unsafe_in_try.py").write_text(textwrap.dedent("""\
            SIZES = (1,)
            try:
                def test_computed_default(x=SIZES):
                    pass
            except NameError:
                pass
            try:
                class TestWithBase(object):
                    def test_method(self):
                        pass
            except NameError:
                pass
            try:
                class TestRaisingBody:
                    value = 1 / 0
                    def test_method(self):
                        pass
            except ZeroDivisionError:
                pass
            try:
                for a, b in ((1, 2, 3),):
                    def test_in_short_target_for():
                        pass
            except ValueError:
                pass
            try:
                for a, *b in ((1, 2),):
                    def test_in_starred_target_for():
                        pass
            except ValueError:
                pass
            try:
                for a, b in ([1, 2],):
                    def test_in_list_item_for():
                        pass
            except ValueError:
                pass
            """), encoding="utf-8")
        names = ("test_computed_default", "TestWithBase::test_method", "TestRaisingBody::test_method",
                 "test_in_short_target_for", "test_in_starred_target_for", "test_in_list_item_for")
        body = "".join(f"- [x] Case. tests/test_unsafe_in_try.py::{name}\n" for name in names)
        lines, counts = self.check(body)
        self.assertEqual(len(names), len(lines), lines)
        for line, name in zip(lines, names, strict=True):
            self.assertIn(f"cites tests/test_unsafe_in_try.py::{name}, which", line)

    def test_tests_in_a_try_handler_or_else_are_not_collectable(self):
        # #2084 review: whether except, except* or a try's else runs depends on what raises,
        # which a static scan cannot know: try: pass never enters a handler, try: def
        # helper() cannot raise either, and an import may or may not fail.
        (self.root / "tests" / "test_handlers.py").write_text(textwrap.dedent("""\
            try:
                pass
            except* ValueError:
                def test_in_except_star_after_pass():
                    pass
            try:
                def helper():
                    pass
            except ValueError:
                def test_in_except_after_def():
                    pass
            try:
                import optional_dependency
            except ImportError:
                def test_in_except_after_import():
                    pass
            else:
                def test_in_try_else():
                    pass
            try:
                1 / 0
                def test_after_raise_in_caught_try():
                    pass
            except ZeroDivisionError:
                pass
            try:
                try:
                    1 / 0
                    def test_in_nested_try_finally_under_except():
                        pass
                finally:
                    pass
            except ZeroDivisionError:
                pass
            def decorator(fn):
                return fn
            try:
                @decorator
                def test_decorated_in_caught_try():
                    pass
            except Exception:
                pass
            try:
                for a, b in (1,):
                    def test_in_unpacking_for_in_caught_try():
                        pass
                else:
                    def test_in_unpacking_for_else_in_caught_try():
                        pass
            except TypeError:
                pass
            class _Target:
                attr = None
            obj = _Target()
            try:
                for obj.attr in (1,):
                    def test_in_attr_target_for_in_caught_try():
                        pass
            except Exception:
                pass
            """), encoding="utf-8")
        names = ("test_in_except_star_after_pass", "test_in_except_after_def",
                 "test_in_except_after_import", "test_in_try_else",
                 "test_after_raise_in_caught_try", "test_in_nested_try_finally_under_except",
                 "test_decorated_in_caught_try", "test_in_unpacking_for_in_caught_try",
                 "test_in_unpacking_for_else_in_caught_try", "test_in_attr_target_for_in_caught_try")
        body = "".join(f"- [x] Case. tests/test_handlers.py::{name}\n" for name in names)
        lines, counts = self.check(body)
        self.assertEqual(len(names), len(lines), lines)
        for line, name in zip(lines, names, strict=True):
            self.assertIn(f"cites tests/test_handlers.py::{name}, which", line)

    def test_definitions_that_may_never_run_are_not_collectable(self):
        # #2084 review: a while body, a for over a name or an empty literal, an if False
        # body, and the else of a loop that can break (or a while True) may never run at
        # import, so they define nothing pytest can collect.
        (self.root / "tests" / "test_maybe.py").write_text(textwrap.dedent("""\
            SIZES = ()
            while False:
                class LoopTests:
                    def test_in_while(self):
                        pass
            for size in SIZES:
                def test_in_for_name():
                    pass
            for size in ():
                def test_in_for_empty():
                    pass
            if False:
                def test_in_if_false():
                    pass
            for size in (1,):
                if size:
                    break
            else:
                def test_in_for_else_after_break():
                    pass
            while True:
                break
            else:
                def test_in_while_true_else():
                    pass
            while (1,):
                pass
            else:
                def test_in_while_tuple_else():
                    pass
            while SIZES:
                pass
            else:
                def test_in_while_name_else():
                    pass
            for item in (*(),):
                def test_in_for_starred_tuple():
                    pass
            for item in [*SIZES]:
                def test_in_for_starred_list():
                    pass
            for key in {**{}}:
                def test_in_for_double_starred_dict():
                    pass
            for item in (1 / 0,):
                def test_in_for_raising_element():
                    pass
            for item in [SIZES]:
                def test_in_for_name_element():
                    pass
            for item in (1 / 0,):
                pass
            else:
                def test_in_else_of_raising_for():
                    pass
            for item in SIZES:
                pass
            else:
                def test_in_else_of_for_over_name():
                    pass
            for item in (1,):
                continue
                def test_after_continue():
                    pass
            for item in (1,):
                break
                def test_after_break():
                    pass
            for item in (1,):
                if item:
                    break
                def test_after_cond_break():
                    pass
            for item in (1,):
                if item:
                    continue
                def test_after_cond_continue():
                    pass
            for item in (1,):
                with open(__file__) as _fh:
                    break
                    def test_in_with_after_break():
                        pass
                def test_after_with_break():
                    pass
            for item in (1,):
                try:
                    import optional_dependency
                except ImportError:
                    break
                def test_after_except_break():
                    pass
            for item in (1,):
                try:
                    break
                finally:
                    break
                def test_after_finally_break():
                    pass
            for item in (1,):
                for inner in (1,):
                    pass
                else:
                    break
                def test_after_nested_else_break():
                    pass
            for item in (1,):
                if True:
                    break
            else:
                def test_in_for_else_after_if_true_break():
                    pass
            """), encoding="utf-8")
        names = ("LoopTests::test_in_while", "test_in_for_name", "test_in_for_empty", "test_in_if_false",
                 "test_in_for_else_after_break", "test_in_while_true_else", "test_in_while_tuple_else",
                 "test_in_while_name_else", "test_in_for_starred_tuple", "test_in_for_starred_list",
                 "test_in_for_double_starred_dict", "test_in_for_raising_element",
                 "test_in_for_name_element", "test_in_else_of_raising_for", "test_in_else_of_for_over_name",
                 "test_after_continue", "test_after_break", "test_after_cond_break",
                 "test_after_cond_continue", "test_in_with_after_break", "test_after_with_break",
                 "test_after_except_break", "test_after_finally_break", "test_after_nested_else_break",
                 "test_in_for_else_after_if_true_break")
        body = "".join(f"- [x] Case. tests/test_maybe.py::{name}\n" for name in names)
        lines, counts = self.check(body)
        self.assertEqual(len(names), len(lines), lines)
        for line, name in zip(lines, names, strict=True):
            self.assertIn(f"cites tests/test_maybe.py::{name}, which", line)

    def test_comments_and_code_fences_are_skipped_and_line_numbers_kept(self):
        body = "<!--\n- [x] hidden\n-->\n```\n- [x] example\n```\n- [x] Visible.\n"
        lines, counts = self.check(body)
        self.assertEqual(1, counts["ticked"])
        self.assertTrue(lines[0].startswith("line 7: no citation"), lines)

    def test_tilde_fences_are_skipped_and_line_numbers_kept(self):
        lines, counts = self.check("~~~\n- [x] example\n~~~\n- [x] Visible.\n")
        self.assertEqual(1, counts["ticked"])
        self.assertTrue(lines[0].startswith("line 4: no citation"), lines)

    def test_a_fence_closes_only_with_its_own_character_at_its_length_or_longer(self):
        # The one real item in each body is "Visible."; every other box is inside a fence.
        bodies = (
            ("a longer fence holds a shorter one",
             "````md\n```\n- [x] inner\n```\n- [x] still inside\n````\n- [x] Visible.\n", 7),
            ("a shorter close does not end it", "~~~~\n~~~\n- [x] inside\n~~~~~\n- [x] Visible.\n", 5),
            ("the other character does not end it", "```\n~~~\n- [x] inside\n```\n- [x] Visible.\n", 5),
            ("indented up to three spaces, closed with trailing spaces",
             "   ~~~ text\r\n- [x] inside\r\n  ~~~  \r\n- [x] Visible.\r\n", 4),
            ("an unclosed fence runs to the end", "- [x] Visible.\n```\n- [x] example\n", 1),
        )
        for name, body, line in bodies:
            with self.subTest(name):
                items, _ = tracker.ticked_items(body)
                self.assertEqual([(line, "", "Visible.")], items)

    def run_main(self, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            status = tracker.main([*argv, "--root", str(self.root)])
        return status, out.getvalue(), err.getvalue()

    def test_exit_status_summary_and_inputs(self):
        bad = "- [x] Uncited.\n- [ ] Open.\n"
        status, out, _ = self.run_main([], stdin=bad)
        self.assertEqual(1, status)
        self.assertIn("Tracker evidence: 1 ticked, 0 cited, 1 problem(s) on 1 ticked item(s); 1 unticked.", out)
        self.assertEqual(0, self.run_main(["--report-only"], stdin=bad)[0])
        self.assertEqual(0, self.run_main(["-"], stdin=CLEAN)[0])
        body_file = self.root / "body.md"
        body_file.write_text(bad, encoding="utf-8")
        self.assertEqual(1, self.run_main([str(body_file)])[0])
        metadata = self.root / "issue.json"
        metadata.write_text(json.dumps({"body": CLEAN}), encoding="utf-8")
        status, out, _ = self.run_main(["--metadata", str(metadata)])
        self.assertEqual(0, status)
        self.assertIn("5 ticked, 5 cited, 0 problem(s)", out)
        self.assertEqual(1, self.run_main(["--metadata", "-"], stdin=json.dumps({"body": bad}))[0])

    def test_an_unreadable_body_exits_2_even_when_report_only(self):
        # A broken gh call in a workflow must not read as a clean tracker.
        for argv, stdin in ((["--metadata", "-"], "not json"), (["--metadata", "-"], "{}"),
                            ([str(self.root / "missing.md")], ""), (["--report-only", "--metadata", "-"], "[]")):
            status, out, err = self.run_main(argv, stdin=stdin)
            self.assertEqual(2, status, argv)
            self.assertIn("could not read the issue body", err)
            self.assertEqual("", out)


if __name__ == "__main__":
    unittest.main()
