#!/usr/bin/env python3
"""Tracker evidence: every ticked box in an issue body cites a test that exists; stdlib only.

CONTRIBUTING.md ("Evidence for a met criterion") asks that a ticked acceptance
box cite the test that proves it, by path (``tests/test_x.py::test_y``), or
carry an ``evidence:`` note naming what proves it. contribution-policy checks
that for pull requests; nothing checked the boxes ticked on tracker issues, and
an audit of one found ticked items with no citable test and a cited test that
did not prove the feature.

For every ticked box this reports a box with no ``tests/...py::name`` citation
and no ``evidence:`` note, a cited test file that is not in the tree, and a
cited test name that the file does not define. Names are looked up with
``ast`` (``test_y``, ``TestX::test_y``, a method inherited from a class in the
same file); test code is never imported or run. A bare file path with no test
name is not a citation, but a missing file is still reported.

A definition counts only where it certainly runs when the module or class body
does; one behind a branch that may be skipped (an ``if`` on a non-constant, a
loop that may not iterate, an ``except`` handler) is reported as not defined.

What it cannot check: whether the module imports at all (any statement that
raises at import stops pytest collecting the whole file, which only running it
shows; CI does), whether the cited test goes through the production entry
point, or whether it proves the item at all. That stays review work.

    gh issue view 1771 --json body > issue.json
    check_tracker_evidence.py --metadata issue.json   # JSON {body}, as gh prints it
    check_tracker_evidence.py body.md                 # the body as Markdown ("-" or none: stdin)

Exits 1 when there is a problem (0 with ``--report-only``) and 2 when the body
cannot be read, even with ``--report-only``, so a broken run never reads as clean.
"""
import argparse
import ast
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_contribution import (  # noqa: E402  (same claim and evidence rules as contribution-policy)
    _BOX,
    _EVIDENCE,
    _TICKED,
    FORM_CHECKBOX_SECTIONS,
)

# A cited test: tests/<path>.py, then optionally ::Name[::name...] and a
# parametrize id in brackets, which pytest accepts and the lookup ignores.
CITATION = re.compile(r"(?<![\w/.-])(tests/[\w./-]+?\.py)\b(?:::(\w+(?:::\w+)*))?")
_HEADING = re.compile(r"^#{1,6} +(.+?)\s*$")
# A code fence line (CommonMark): up to three spaces, then three or more backticks or tildes.
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _blank(match):
    """Replace a comment with its newlines, so line numbers still match the body."""
    return "\n" * match.group(0).count("\n")


def _blank_fences(lines):
    """Blank every line of each fenced code block, so line numbers still match the body.

    A fence closes only on a line of its own character at least as long as the
    opener, and one left open runs to the end of the body, as GitHub renders it.
    """
    opener = None
    for number, line in enumerate(lines):
        found = _FENCE.match(line)
        if opener is None:
            # A backtick fence's info string cannot hold a backtick; that is inline code.
            if found and not (found.group(1)[0] == "`" and "`" in found.group(2)):
                opener = found.group(1)
                lines[number] = ""
            continue
        if found and found.group(1)[0] == opener[0] and len(found.group(1)) >= len(opener) \
                and not found.group(2).strip():
            opener = None
        lines[number] = ""
    return lines


def ticked_items(body):
    """(line number, section heading, item text) for each ticked box outside the form answer fields."""
    text = re.sub(r"<!--.*?-->", _blank, body or "", flags=re.S)
    items, unticked, heading = [], 0, ""
    for number, line in enumerate(_blank_fences(text.splitlines()), start=1):
        found = _HEADING.match(line)
        if found:
            heading = found.group(1)
            continue
        if heading.casefold() in FORM_CHECKBOX_SECTIONS:
            continue
        ticked = _TICKED.match(line)
        if ticked:
            items.append((number, heading, ticked.group(1).strip()))
        elif _BOX.match(line):
            unticked += 1
    return items, unticked


# Compound statements whose bodies certainly run when the module or class body runs,
# so pytest collects what they define: a with body, a try body and its finally, the
# branch an if on a literal constant takes, a for body over a non-empty literal up to
# any break or continue, and the else of a for that cannot break or of a while on a
# falsy literal (while False). Anything that may not run is not counted as collectable:
# either branch of an if on any other condition (``if 1 == 2``, ``if sys.platform == ...``),
# a while body or any other while's else (``while (1,)``), a for over anything else, a
# try's except/except*/else branches (they depend on what raises), any definition after
# a potentially raising statement in a try body covered by an except handler, any
# definition after a reachable break or continue in a loop body, and async with/for
# (invalid at module or class level) (#2059, #2084 review, #2092 review).
_BLOCKS = (ast.With,)
_LITERALS = (ast.Tuple, ast.List, ast.Set, ast.Dict, ast.Constant)


def _constant_element(node):
    """A constant, or a tuple literal of such elements (``(1, "a")``, ``((1, 2), 3)``):
    building one cannot raise, and it is hashable, so it can also be a set item or dict key."""
    if isinstance(node, ast.Constant):
        return True
    return isinstance(node, ast.Tuple) and all(_constant_element(element) for element in node.elts)


def _constant_items(it):
    """The number of items a literal iterable of constants yields, or None when it is not one.

    Only a literal whose every element (every dict key and value) is itself a constant, or a
    tuple literal of constants, is known: anything else may expand to nothing (``(*(),)``)
    or raise while it is built (``(1 / 0,)``), and then neither the loop body nor its else
    is known to run."""
    if isinstance(it, ast.Constant):
        return len(it.value) if isinstance(it.value, (str, bytes)) else None
    if isinstance(it, ast.Dict):
        elements = [*it.keys, *it.values]
    elif isinstance(it, _LITERALS):
        elements = list(it.elts)
    else:
        return None
    if not all(_constant_element(element) for element in elements):
        return None
    return len(it.keys) if isinstance(it, ast.Dict) else len(elements)


def _cannot_raise(statements):
    """True when every statement is statically known to execute without raising."""
    for node in statements:
        if isinstance(node, (ast.Pass, ast.Break, ast.Continue)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            # A default that is a literal constant is built without raising (#2092 review);
            # a decorator or any other default is arbitrary code evaluated before the name
            # is bound.
            defaults = [*args.defaults, *(default for default in args.kw_defaults if default is not None)]
            if (node.decorator_list or node.returns or getattr(node, "type_params", None)
                    or not all(_constant_element(default) for default in defaults)):
                return False
            all_args = [*args.posonlyargs, *args.args, *args.kwonlyargs,
                        *(arg for arg in (args.vararg, args.kwarg) if arg is not None)]
            if any(arg.annotation is not None for arg in all_args):
                return False
            continue
        if isinstance(node, ast.ClassDef):
            # A plain class (no base, keyword, decorator or type parameter, so the metaclass
            # is type) whose body cannot raise is created without raising (#2092 review).
            if (node.bases or node.keywords or node.decorator_list or getattr(node, "type_params", None)
                    or not _cannot_raise(node.body)):
                return False
            continue
        return False
    return True


def _unpacks_cleanly(target, items):
    """True when assigning each item of the literal ``items`` to ``target`` cannot raise:
    a plain name, or a tuple/list of plain names when every item is a tuple literal of
    exactly that many elements (``for a, b in ((1, 2),)``)."""
    if isinstance(target, ast.Name):
        return True
    if not isinstance(target, (ast.Tuple, ast.List)) or not all(isinstance(t, ast.Name) for t in target.elts):
        return False
    elements = [*items.keys] if isinstance(items, ast.Dict) else getattr(items, "elts", None)
    return bool(elements) and all(isinstance(element, ast.Tuple) and len(element.elts) == len(target.elts)
                                  for element in elements)


def _leaves_early(statements, exits=(ast.Break, ast.Continue)):
    """True when a loop body can leave through one of ``exits`` (by default a break or a
    continue, which skip the body's later definitions) not inside a nested loop or def."""
    for node in statements:
        if isinstance(node, exits):
            return True
        if isinstance(node, (ast.Break, ast.Continue)):
            # An earlier unconditional exit makes later statements in this block unreachable.
            return False
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.FunctionDef,
                             ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            # A nested loop's break or continue acts on that loop; its else acts on this one.
            if isinstance(node, (ast.For, ast.AsyncFor, ast.While)) and _leaves_early(node.orelse, exits):
                return True
            continue
        if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
            taken = node.body if node.test.value else node.orelse
            if _leaves_early(taken, exits):
                return True
            continue
        for field in ("body", "orelse", "finalbody"):
            if _leaves_early(getattr(node, field, None) or [], exits):
                return True
        if not isinstance(node, _TRIES) or not _cannot_raise(node.body):
            for handler in getattr(node, "handlers", None) or []:
                if _leaves_early(handler.body, exits):
                    return True
        for case in getattr(node, "cases", None) or []:
            if _leaves_early(case.body, exits):
                return True
    return False


def _else_runs(loop):
    """A loop's else runs only when the loop ends without break. A for gets there when its
    iterable is a literal of constants (so building it cannot raise) and its body cannot
    break; a while only when its condition is a falsy literal constant (while False /
    while 0), since any other condition may never turn false (while (1,))."""
    if isinstance(loop, ast.While):
        return isinstance(loop.test, ast.Constant) and not loop.test.value
    # Only a break skips the else: a continue still lets the loop run out (#2092 review).
    items = _constant_items(loop.iter)
    return items is not None and (items == 0 or not _leaves_early(loop.body, (ast.Break,)))


_TRIES = tuple(getattr(ast, kind) for kind in ("Try", "TryStar") if hasattr(ast, kind))


def _collect(statements, stop_on_loop_exit=False, stop_on_raise=False):
    """Functions and classes certainly reached in order, plus ``(loop_exited, may_raise)``."""
    found = {}
    for node in statements:
        if stop_on_loop_exit and isinstance(node, (ast.Break, ast.Continue)):
            return found, True, False
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stop_on_raise and not _cannot_raise([node]):
                return found, False, True
            found[node.name] = node
        elif isinstance(node, ast.ClassDef):
            if stop_on_raise and not _cannot_raise([node]):
                return found, False, True
            found[node.name] = node
        elif isinstance(node, ast.If):
            # Only a literal constant decides the branch statically (if True / if False);
            # any other condition may go either way, so neither branch counts.
            if isinstance(node.test, ast.Constant):
                branch_found, branch_exits, branch_raises = _collect(
                    node.body if node.test.value else node.orelse, stop_on_loop_exit, stop_on_raise)
                found.update(branch_found)
                if branch_exits or (stop_on_raise and branch_raises):
                    return found, branch_exits, branch_raises
            else:
                if stop_on_loop_exit and (_leaves_early(node.body) or _leaves_early(node.orelse)):
                    return found, True, True
                if stop_on_raise:
                    return found, False, True
        elif isinstance(node, _TRIES):
            # A try's body and finally run; its except, except* and else branches run only
            # depending on whether something raises, which a static scan cannot know, so
            # what they define is not counted as collectable (#2084 review). When a handler
            # can catch an exception, definitions after a potentially raising statement in
            # the try body may be skipped while the module still finishes importing.
            caught_here = bool(node.handlers)
            body_found, body_exits, body_raises = _collect(
                node.body, stop_on_loop_exit, stop_on_raise or caught_here)
            found.update(body_found)
            final_found, final_exits, final_raises = _collect(
                node.finalbody, stop_on_loop_exit, stop_on_raise)
            found.update(final_found)
            handler_exits = not _cannot_raise(node.body) and any(
                _leaves_early(handler.body) for handler in node.handlers)
            loop_exited = stop_on_loop_exit and (
                body_exits or final_exits or _leaves_early(node.orelse) or handler_exits)
            try_raises = (
                final_raises
                or (not caught_here and body_raises)
                or (caught_here and not _cannot_raise(node.body)
                    and any(not _cannot_raise(handler.body) for handler in node.handlers))
                or not _cannot_raise(node.orelse)
            )
            if loop_exited or (stop_on_raise and try_raises):
                return found, loop_exited, try_raises
        elif isinstance(node, _BLOCKS):
            if stop_on_raise:
                return found, False, True
            body_found, body_exits, _ = _collect(node.body, stop_on_loop_exit, False)
            found.update(body_found)
            if body_exits:
                return found, True, False
        elif isinstance(node, ast.For):
            items = _constant_items(node.iter)
            body_raises = False
            if items:
                if stop_on_raise and not _unpacks_cleanly(node.target, node.iter):
                    # Unpacking or attribute/subscript target assignment can raise before the body runs.
                    return found, False, True
                # A nested loop's break/continue targets that loop; its else targets the outer one.
                body_found, _, body_raises = _collect(
                    node.body, stop_on_loop_exit=True, stop_on_raise=stop_on_raise)
                found.update(body_found)
            if stop_on_raise and (items is None or body_raises):
                return found, False, True
            if _else_runs(node):
                else_found, else_exits, else_raises = _collect(node.orelse, stop_on_loop_exit, stop_on_raise)
                found.update(else_found)
                if else_exits or (stop_on_raise and else_raises):
                    return found, else_exits, else_raises
            else:
                if stop_on_loop_exit and _leaves_early(node.orelse):
                    return found, True, True
                if stop_on_raise and not _cannot_raise(node.orelse):
                    return found, False, True
        elif isinstance(node, ast.While):
            if stop_on_raise and not (isinstance(node.test, ast.Constant) and not node.test.value):
                return found, False, True
            if _else_runs(node):
                else_found, else_exits, else_raises = _collect(node.orelse, stop_on_loop_exit, stop_on_raise)
                found.update(else_found)
                if else_exits or (stop_on_raise and else_raises):
                    return found, else_exits, else_raises
            else:
                if stop_on_loop_exit and _leaves_early(node.orelse):
                    return found, True, True
                if stop_on_raise and not _cannot_raise(node.orelse):
                    return found, False, True
        else:
            exits_here = stop_on_loop_exit and _leaves_early([node])
            raises_here = not _cannot_raise([node])
            if exits_here or (stop_on_raise and raises_here):
                return found, exits_here, raises_here
    return found, False, False


def _names(statements):
    """Functions and classes a block defines, looking only into blocks that run (see _BLOCKS)."""
    return _collect(statements)[0]


def _member(cls, name, module, seen=()):
    """A class attribute named name, from the class or a base class defined in the same file."""
    own = _names(cls.body)
    if name in own:
        return own[name]
    for base in cls.bases:
        parent = module.get(base.id) if isinstance(base, ast.Name) else None
        if isinstance(parent, ast.ClassDef) and parent.name not in seen:
            hit = _member(parent, name, module, (*seen, cls.name))
            if hit is not None:
                return hit
    return None


def defines(tree, dotted):
    """Whether a parsed test file defines dotted, a test node path such as ``TestX::test_y``."""
    module = _names(tree.body)
    parts = dotted.split("::")
    node = module.get(parts[0])
    for part in parts[1:]:
        if not isinstance(node, ast.ClassDef):
            return False
        node = _member(node, part, module)
    return node is not None


def owning_classes(tree, name):
    """Classes in the file that define name, for a hint when a method is cited without its class."""
    module = _names(tree.body)
    return [cls for cls, node in module.items()
            if isinstance(node, ast.ClassDef) and _member(node, name, module) is not None]


def parse_test_file(root, path):
    """The parsed file at root/path, or the problem to report when there is none to parse."""
    source = (root / path).resolve()
    if not source.is_relative_to(root) or not source.is_file():
        return f"cites {path}, which is not in this tree."
    try:
        return ast.parse(source.read_text(encoding="utf-8"), filename=path)
    except (OSError, SyntaxError, ValueError) as exc:
        return f"cites {path}, which cannot be parsed ({type(exc).__name__})."


def has_citation(item):
    return any(name for _, name in CITATION.findall(item)) or bool(_EVIDENCE.search(item))


def item_problems(root, item, trees):
    """The problems with one ticked item's citations; trees caches parse_test_file by path."""
    problems = []
    if not has_citation(item):
        shown = item if len(item) <= 90 else item[:87] + "..."
        files = list(dict.fromkeys(path for path, _ in CITATION.findall(item)))
        named = f" (names {', '.join(files)} but no test in it)" if files else ""
        problems.append(f"no citation{named}: {shown!r}. Name the test (tests/test_x.py::test_y), "
                        "or say 'evidence:' and what proves it.")
    for path, name in dict.fromkeys(CITATION.findall(item)):
        if path not in trees:
            trees[path] = parse_test_file(root, path)
        tree = trees[path]
        if isinstance(tree, str):
            if tree not in problems:
                problems.append(tree)
        elif name and not defines(tree, name):
            # pytest cannot run a method by its bare name, so the citation fails
            # either way; naming the class turns it into a fix the reader can make.
            owners = owning_classes(tree, name) if "::" not in name else []
            hint = f" (pytest's id is {path}::{owners[0]}::{name})" if len(owners) == 1 else ""
            problems.append(f"cites {path}::{name}, which {path} does not define{hint}.")
    return problems


def check(root, body):
    """(problem lines, summary counts) for a tracker issue body against the tree at root."""
    items, unticked = ticked_items(body)
    trees, lines = {}, []
    cited = flagged = 0
    for number, heading, item in items:
        cited += has_citation(item)
        problems = item_problems(root, item, trees)
        flagged += bool(problems)
        where = f"line {number}" + (f" ({heading[:60]})" if heading else "")
        lines += [f"{where}: {problem}" for problem in problems]
    counts = {"ticked": len(items), "cited": cited, "flagged": flagged,
              "problems": len(lines), "unticked": unticked}
    return lines, counts


def read_body(args):
    if args.metadata is not None:
        raw = sys.stdin.read() if args.metadata == "-" else Path(args.metadata).read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("body"), str):
            raise ValueError("expected a JSON object with a body string")
        return data["body"]
    if args.body in (None, "-"):
        return sys.stdin.read()
    return Path(args.body).read_text(encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("body", nargs="?", help="issue body as Markdown; '-' or omitted reads stdin")
    parser.add_argument("--metadata", help="JSON {body}, for example from gh issue view N --json body; '-' reads stdin")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root the citations resolve against")
    parser.add_argument("--report-only", action="store_true", help="print the report and exit 0 even with problems")
    args = parser.parse_args(argv)
    if args.metadata is not None and args.body is not None:
        parser.error("give the body as a file or --metadata, not both")
    try:
        body = read_body(args)
    except Exception as exc:  # noqa: BLE001 - an unreadable body must never read as "no problems"
        print(f"Tracker evidence: could not read the issue body ({type(exc).__name__}: {exc}).", file=sys.stderr)
        return 2
    lines, counts = check(args.root.resolve(), body)
    for line in lines:
        print(line)
    print(f"Tracker evidence: {counts['ticked']} ticked, {counts['cited']} cited, "
          f"{counts['problems']} problem(s) on {counts['flagged']} ticked item(s); "
          f"{counts['unticked']} unticked.")
    return 0 if args.report_only else int(bool(lines))


if __name__ == "__main__":
    raise SystemExit(main())
