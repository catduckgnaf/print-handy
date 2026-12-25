"""The assembly review a multi-part design passes before intake (#2230 section 6, F1 to F4).

Every test here drives the production entry point: one design message
through ``design_dispatch``, a rendered turn, and Slice it. The design
model is a scripted fake and the renderer an injected runner that writes
small generated box meshes from the source's own parameters (or copies a
part of the repository's #998 Mac mini reference corpus); intake is a
recording fake, so a test sees exactly what would have been handed over.
No OpenSCAD, network, chat platform, slicer or printer is used. The run
into the real prepared intake is in
tests/pipeline/test_design_assembly_review_pipeline_2230.py.
"""
import asyncio
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace as S
from unittest import mock

import pytest

from print_handy.core import assembly_check, design, prepared_intake, printer_state
from print_handy.core import prompts as core_prompts
from print_handy.runtime import _config

from tests.handler_namespace import plugin

CORPUS = Path(__file__).parent / "corpus" / "design" / "mac_mini_rack_issue_998"
LIMITS = design.ASSEMBLY_REVIEW_LIMITS


def multi(parts, *, assembly=(), rack=None, corpus=None, title="Test assembly"):
    """A multi-part design file: ``parts`` is [(name, (w, d, h))]; ``assembly``
    the text after each ``// Assembly N:``; ``corpus`` {part number: file}."""
    lines = [f"// Part: {title}", "// Size: 200 x 100 x 20 mm",
             "// Parts: " + ", ".join(name for name, _dims in parts)]
    for index, text in assembly:
        lines.append(f"// Assembly {index}: {text}")
    if rack is not None:
        lines.append(f"// Rack units: {rack}")
    for index, name in (corpus or {}).items():
        lines.append(f"// corpus {index} = {name}")
    lines.append("part = 0; // 0 = all parts side by side, N = part N alone")
    for index, (_name, (w, d, h)) in enumerate(parts, 1):
        lines += [f"w{index} = {w}; // width", f"d{index} = {d}; // depth",
                  f"h{index} = {h}; // height"]
    for index in range(1, len(parts) + 1):
        lines.append(f"if (part == 0 || part == {index}) cube([w{index}, d{index}, h{index}]);")
    return "\n".join(lines) + "\n"


SINGLE = ("// Part: Test plate\n// Size: 40 x 20 x 3 mm\n"
          "w1 = 40; // width\nd1 = 20; // depth\nh1 = 3; // thickness\ncube([w1, d1, h1]);\n")


def _box(dx, dy, dz, ox=0.0):
    v = [(ox, 0, 0), (ox + dx, 0, 0), (ox + dx, dy, 0), (ox, dy, 0),
         (ox, 0, dz), (ox + dx, 0, dz), (ox + dx, dy, dz), (ox, dy, dz)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7)]
    return [[v[a], v[b], v[c]] for a, b, c in faces]


def runner(cmd, **kwargs):
    """A fake openscad: part = N writes box N alone at the origin (or copies
    the corpus file named for it); part = 0 writes every box in a row."""
    import re
    from print_handy.core.geometry_layout import write_binary_stl
    scad = Path(cmd[-1]).read_text(encoding="utf-8")
    out = Path(cmd[cmd.index("-o") + 1])
    p = design.scad_params(scad)
    corpus = {int(n): name for n, name in re.findall(r"// corpus (\d+) = (\S+)", scad)}
    part = int(p.get("part", 0))
    if part in corpus:
        shutil.copyfile(CORPUS / corpus[part], out)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    count = sum(1 for key in p if key.startswith("w"))
    tris, x = [], 0.0
    for n in range(1, count + 1):
        if part in (0, n):
            tris += _box(p[f"w{n}"], p[f"d{n}"], p[f"h{n}"], ox=x if part == 0 else 0.0)
        x += p[f"w{n}"] + 10
    write_binary_stl(tris, out)
    return subprocess.CompletedProcess(cmd, 0, "", "")


class FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id=None, content=None, metadata=None):
        self.sent.append(content)

    async def send_clarify(self, **kwargs):
        return S(success=True)


@pytest.fixture
def design_env(tmp_path):
    cfg = {"bot": {"mode": "standalone"},
           "design": {"enabled": True, "chat_url": "", "model": "", "api_key_env": "",
                      "timeout_s": 180, "repair_attempts": 0},
           "llm": {"chat_url": "", "model": "", "api_key_env": "LLM_API_KEY", "timeout_s": 20},
           "paths": {"cache": tmp_path / "cache", "state_home": tmp_path},
           "printer": {"bed_mm": [220, 220], "max_print_height_mm": 220},
           "discord": {"question_timeout_s": 5}}
    previous = _config.cfg()
    _config.set_override(cfg)
    real_init = design.DesignEngine.__init__

    def init(self, *args, **kwargs):
        kwargs.setdefault("runner", runner)
        kwargs.setdefault("preview", lambda stl: None)
        real_init(self, *args, **kwargs)

    with mock.patch.object(design.DesignEngine, "__init__", init):
        yield cfg
    _config.set_override(previous)


def slice_it(reply, *, before_slice=None, routed=None, review=None, state_load=None):
    """One design message, one rendered turn, Slice it. Returns an object with
    what the chat was told (``sent``), what intake was handed (``handed``, one
    event or none), the dispatch result and the checker calls. ``state_load``
    stands in for reading the printer's hardware record."""
    adapter = FakeAdapter()
    handed = []

    async def fake_prepare(event, adapter_, state, root, **kw):
        handed.append(event)
        return {"action": "skip", "reason": "intake handled"}

    def answer(*_args, **_kwargs):
        if before_slice is not None:
            before_slice()
        return design.SLICE_LABEL

    source = S(platform=S(value="discord"), is_bot=False,
               user_id="42", chat_id="c", thread_id=None)
    event = S(source=source, text="/print-design a thing in several parts", internal=False,
              message_id="m1", metadata={})
    gateway = S(_is_user_authorized_for_source=lambda s: True,
                _delivery_adapter_for=lambda s: adapter,
                _session_key_for_source=lambda s: "session-key")
    spy = mock.Mock(wraps=assembly_check.review) if review is None else mock.Mock(
        side_effect=review)
    with mock.patch.object(plugin, "_design_transport",
                           return_value=(lambda messages: reply, "http")), \
            mock.patch.object(core_prompts, "gateway", return_value=core_prompts), \
            mock.patch.object(core_prompts, "wait_for_response", side_effect=answer), \
            mock.patch.object(plugin, "_routed_printer_id", return_value=routed), \
            mock.patch.object(plugin, "_undecided_printer_ids", return_value=None), \
            mock.patch.object(prepared_intake, "prepare_link", side_effect=fake_prepare), \
            mock.patch.object(printer_state, "load",
                              state_load or mock.Mock(return_value=S())), \
            mock.patch.object(assembly_check, "review", spy):
        out = asyncio.run(plugin.design_dispatch(event, gateway))
    assert len(handed) <= 1
    root = design.sessions_root(_config.cfg()["paths"]["cache"])
    folder = next(p for p in root.iterdir() if p.is_dir())
    return S(sent=[m or "" for m in adapter.sent], text="\n".join(m or "" for m in adapter.sent),
             handed=handed[0] if handed else None, out=out, review=spy, folder=folder,
             session=design.load_session(root, folder.name))


def assert_blocked(run, *needles):
    """Nothing reached intake, the chat was told why, and the design waits."""
    assert run.handed is None
    assert run.out == {"action": "skip", "reason": "design assembly review failed"}
    for needle in needles:
        assert needle in run.text
    assert "The design was not handed to intake. Nothing was sliced or started." in run.text
    assert "Handing the" not in run.text
    assert LIMITS in run.text
    assert run.session["status"] == "awaiting_revision"


def handed_names(run):
    assert run.handed is not None, run.text
    assert run.out == {"action": "skip", "reason": "intake handled"}
    return [Path(p).name for p in run.handed.media_urls]


BASE = ("base plate", (60, 40, 10))
ARM = ("top arm", (50, 40, 10))


# ------------------------------------------------ F1: the flow calls the checker

def test_slice_it_reviews_the_final_exports_with_the_real_bed_and_the_manifest(design_env):
    reply = multi([BASE, ARM], assembly=[(1, "role=structural; translate=[0, 0, 0]"),
                                        (2, "role=structural; translate=[100, 0, 0]; "
                                            "rotate=[0, 0, 90]")])
    run = slice_it(reply)
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl"]
    run.review.assert_called_once()
    (paths,), kwargs = run.review.call_args
    # The files reviewed are the files handed over: the handoff's own exports.
    assert [str(p) for p in paths] == run.handed.media_urls
    assert all(Path(p).parent.name == "handoff-turn-1" for p in paths)
    assert tuple(kwargs["bed_mm"]) == (220.0, 220.0, 220.0)
    assert kwargs["rack_units"] is None
    project = kwargs["project"]
    assert project["schema"] == "project_v1" and project["source_kind"] == "ai_design"
    assert [(c["name"], c["role"], c["assembly_transform"]) for c in project["components"]] == [
        ("base-plate.stl", "structural", {"translate_mm": [0.0, 0.0, 0.0],
                                           "rotate_deg": [0.0, 0.0, 0.0]}),
        ("top-arm.stl", "structural", {"translate_mm": [100.0, 0.0, 0.0],
                                        "rotate_deg": [0.0, 0.0, 90.0]})]
    # The same declarations ride to intake on the design record.
    rows = run.handed.metadata["design_handoff"]["parts"]
    assert [row["role"] for row in rows] == ["structural", "structural"]
    assert rows[1]["assembly_transform"]["translate_mm"] == [100.0, 0.0, 0.0]


def test_the_review_uses_the_bed_of_the_printer_the_design_is_routed_to(design_env):
    """A part that fits the default 220 mm bed is refused for a routed printer
    with a 100 mm bed: the bed reviewed is the target printer's."""
    from print_handy import settings
    small = dict(design_env, printer={"bed_mm": [100.0, 100.0], "max_print_height_mm": 100.0})
    reply = multi([("base plate", (150, 40, 10)), ARM])
    assert handed_names(slice_it(reply)) == ["base-plate.stl", "top-arm.stl"]
    shutil.rmtree(design.sessions_root(design_env["paths"]["cache"]))
    with mock.patch.object(settings, "view_for", return_value=small) as view:
        run = slice_it(reply, routed="small-printer")
    assert view.call_args.args[0] == "small-printer"
    assert tuple(run.review.call_args.kwargs["bed_mm"]) == (100.0, 100.0, 100.0)
    assert_blocked(run, "FAIL [base-plate.stl]: 150 x 40 mm does not fit a 100 x 100 mm bed")


def test_the_handoff_follows_the_checkers_verdict_and_stops_when_it_cannot_run(design_env):
    """The handoff's verdict is the checker's: with the checker reporting a
    failure for parts that are in fact fine, nothing reaches intake; with the
    checker unable to run, nothing reaches intake either."""
    reply = multi([BASE, ARM])
    verdict = [assembly_check.Finding("fail", "assembly_collision", "the checker said no",
                                      "top-arm.stl")]
    run = slice_it(reply, review=lambda *a, **k: verdict)
    run.review.assert_called_once()
    assert_blocked(run, "FAIL [top-arm.stl]: the checker said no")

    shutil.rmtree(run.folder)

    def broken(*_a, **_k):
        raise RuntimeError("checker unavailable")
    run = slice_it(reply, review=broken)
    assert run.handed is None
    assert run.out == {"action": "skip", "reason": "design assembly review could not run"}
    assert "could not be run, so it was not handed to intake" in run.text
    assert run.session["status"] == "awaiting_revision"


# ------------------------------------------------ F2: fails block, the rest is said

def test_a_clean_review_is_posted_with_what_was_not_checked_and_its_limits(design_env):
    run = slice_it(multi([BASE, ARM], assembly=[(1, "translate=[0, 0, 0]"),
                                               (2, "translate=[100, 0, 0]")]))
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl"]
    message = next(m for m in run.sent if "Assembly review" in m)
    assert "Assembly review of the 2 exported parts against 220 x 220 x 220 mm:" in message
    assert "0 failure(s), 0 warning(s). Not checked: fastener fit, load, heat, slicer toolpaths." \
        in message
    assert LIMITS in message
    assert "Handing the 2 parts of the design to the normal intake as one project" in message
    # A clean geometry review claims nothing it did not measure.
    low = message.casefold()
    for claim in ("strong enough to", "will print", "safe to print", "verified", "guarantee"):
        assert claim not in low
    assert "does not show the parts are strong enough, safe under heat, clear in the slicer " \
           "or sure to print" in message


def test_a_warning_is_shown_and_does_not_block(design_env):
    """A 214 mm part on a 220 mm bed fits with 3 mm per side: unproven, said, handed over."""
    run = slice_it(multi([("center tray", (214, 214, 10)), ARM]))
    assert handed_names(run) == ["center-tray.stl", "top-arm.stl"]
    assert "WARN [center-tray.stl]: fits with only 3 mm per side; unproven until a real slice" \
        in run.text
    assert "0 failure(s), 1 warning(s)." in run.text


def test_a_part_too_big_for_the_bed_blocks_the_handoff(design_env):
    run = slice_it(multi([("long beam", (300, 40, 10)), ARM]))
    assert_blocked(run, "FAIL [long-beam.stl]: 300 x 40 mm does not fit a 220 x 220 mm bed "
                        "in either flat orientation")


def test_an_unconfigured_build_height_is_a_named_warning_not_a_pass(design_env):
    design_env["printer"].pop("max_print_height_mm")
    run = slice_it(multi([BASE, ARM]))
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl"]
    assert "220 x 220 mm bed (height unknown)" in run.text
    assert "WARN: the printer's build height is not configured, so part height was not checked" \
        in run.text


# ------------------------------------------------ F3: the cases, end to end

def test_a_part_file_that_went_missing_blocks_the_handoff(design_env):
    def lose():
        root = design.sessions_root(design_env["paths"]["cache"])
        next(root.glob("*/turn-1.part2.stl")).unlink()
    run = slice_it(multi([BASE, ARM]), before_slice=lose)
    assert run.handed is None
    assert run.out == {"action": "skip", "reason": "design intake handoff failed"}
    assert "part 2 (top arm) of this design is no longer on disk" in run.text
    assert "Nothing was sliced or started." in run.text


def test_a_part_file_that_is_not_an_stl_blocks_the_handoff(design_env):
    def corrupt():
        root = design.sessions_root(design_env["paths"]["cache"])
        next(root.glob("*/turn-1.part2.stl")).write_bytes(b"this is not a mesh " * 20)
    run = slice_it(multi([BASE, ARM]), before_slice=corrupt)
    run.review.assert_called_once()
    assert_blocked(run, "FAIL [top-arm.stl]: the exported STL is missing or could not be read "
                        "as a mesh, so nothing about this part was checked")
    # The readable part was still measured, and no part count was guessed.
    assert "structural printable part(s)" not in run.text


def test_interpenetrating_parts_block_the_handoff(design_env):
    run = slice_it(multi([BASE, ARM], assembly=[(1, "translate=[0, 0, 0]"),
                                               (2, "translate=[30, 0, 0]")]))
    assert_blocked(run, "FAIL [base-plate.stl|top-arm.stl]: the placed parts interpenetrate: "
                        "their placed volumes overlap")


def test_parts_in_face_contact_are_not_a_collision(design_env):
    """The arm sits flush on top of the base: shared face, no shared volume."""
    run = slice_it(multi([BASE, ARM], assembly=[(1, "translate=[0, 0, 0]"),
                                               (2, "translate=[0, 0, 10]")]))
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl"]
    assert "0 failure(s), 0 warning(s). Not checked: fastener fit, load, heat, slicer " \
           "toolpaths." in run.text
    assert "interpenetrate" not in run.text


def test_missing_transforms_are_said_to_be_unchecked(design_env):
    run = slice_it(multi([BASE, ARM]))
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl"]
    assert ("Not checked: assembly transforms and collisions (no part declares an assembly "
            "placement), fastener fit, load, heat, slicer toolpaths.") in run.text
    rows = run.handed.metadata["design_handoff"]["parts"]
    assert all("assembly_transform" not in row and "role" not in row for row in rows)


def test_a_placement_for_only_some_parts_is_a_warning_naming_the_rest(design_env):
    run = slice_it(multi([BASE, ARM, ("side clip", (20, 20, 10))],
                         assembly=[(1, "translate=[0, 0, 0]"), (2, "translate=[100, 0, 0]")]))
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl", "side-clip.stl"]
    assert "WARN: only some parts declare an assembly placement" in run.text
    assert ("Assembly transforms and collisions were checked only for the placed parts; the "
            "rest have no declared placement.") in run.text


@pytest.mark.parametrize("height,blocked", [(88.5, True), (88.0, False)])
def test_a_declared_rack_ear_is_held_to_the_panel_clearance(design_env, height, blocked):
    """88.5 mm is under the 2U pitch (88.9) but over the 88.106 mm a 2U panel may occupy."""
    reply = multi([("center tray", (100, 100, 10)), ("left ear", (40, 60, height)),
                   ("right ear", (40, 60, height))],
                  assembly=[(2, "role=rack_ear"), (3, "role=rack_ear")], rack=2)
    run = slice_it(reply)
    assert run.review.call_args.kwargs["rack_units"] == 2
    if blocked:
        assert_blocked(run, "FAIL [left-ear.stl]: 88.5 mm is under the 2U pitch (88.9 mm) but "
                            "over the 88.106 mm a 2U panel may occupy",
                       "FAIL [right-ear.stl]:")
    else:
        assert handed_names(run) == ["center-tray.stl", "left-ear.stl", "right-ear.stl"]
        assert "0 failure(s)" in run.text


def test_a_rack_ear_declared_without_a_rack_size_is_a_warning(design_env):
    run = slice_it(multi([("center tray", (100, 100, 10)), ("side ear", (40, 60, 88.5))],
                         assembly=[(2, "role=rack_ear")]))
    assert handed_names(run) == ["center-tray.stl", "side-ear.stl"]
    assert ("WARN [side-ear.stl]: declared a rack ear, but no rack size was supplied, so its "
            "panel clearance was not checked") in run.text


def test_reference_geometry_is_reviewed_but_never_handed_over(design_env):
    reply = multi([BASE, ARM, ("mac mini", (30, 30, 30)), ("fit coupon", (20, 20, 5))],
                  assembly=[(3, "role=reference"), (4, "role=coupon")])
    run = slice_it(reply)
    # The coupon is a printed part; the reference body is not.
    assert handed_names(run) == ["base-plate.stl", "top-arm.stl", "fit-coupon.stl"]
    assert [row["file"] for row in run.handed.metadata["design_handoff"]["parts"]] == [
        "base-plate.stl", "top-arm.stl", "fit-coupon.stl"]
    assert "Reference geometry, reviewed but not handed over for printing: mac-mini.stl." \
        in run.text
    assert "Handing the 3 parts of the design" in run.text
    assert len(run.review.call_args.args[0]) == 4  # all four were reviewed


@pytest.mark.parametrize("second,assembly", [
    (("fit coupon", (20, 20, 5)), [(2, "role=coupon")]),
    (("mac mini", (30, 30, 30)), [(2, "role=reference")]),
    (("test coupon", (20, 20, 5)), []),  # undeclared: the name says coupon
])
def test_coupons_and_reference_parts_do_not_make_a_multi_part_design(design_env, second,
                                                                     assembly):
    run = slice_it(multi([BASE, second], assembly=assembly))
    assert_blocked(run, "FAIL: 1 structural printable part(s); the request needs at least 2")


def test_a_mirrored_pair_that_does_not_match_blocks_the_handoff(design_env):
    run = slice_it(multi([("left arm", (50, 40, 10)), ("right arm", (50, 40, 12))]))
    assert_blocked(run, "FAIL [left-arm.stl|right-arm.stl]: left-arm.stl and right-arm.stl "
                        "differ in extents")


def test_a_matching_mirrored_pair_is_handed_over(design_env):
    run = slice_it(multi([("left arm", (50, 40, 10)), ("right arm", (50, 40, 10))]))
    assert handed_names(run) == ["left-arm.stl", "right-arm.stl"]
    assert "0 failure(s)" in run.text


def test_a_blocked_design_waits_for_the_change_that_fixes_it(design_env):
    """After a refused handoff the owner's next message is a design change,
    not a new intake: the session is found again and is not finished."""
    run = slice_it(multi([("left arm", (50, 40, 10)), ("right arm", (50, 40, 12))]))
    assert_blocked(run)
    root = design.sessions_root(design_env["paths"]["cache"])
    owner = run.session["owner_key"]
    waiting = design.find_session_for_owner(root, owner)
    assert waiting is not None and waiting["id"] == run.session["id"]


# ------------------------------------------------ the declarations themselves

@pytest.mark.parametrize("line,needle", [
    ("// Assembly 2: role=bracket", "has role 'bracket'; a role is one of structural, coupon, "
                                    "reference, rack_ear"),
    ("// Assembly 2: translate=[1, 2]", "translate needs three numbers like [0, 0, 10]"),
    ("// Assembly 5: role=coupon", "names part 5, but the Parts line declares parts 1 to 2"),
    ("// Assembly 2: scale=[2, 2, 2]", "may only set role=, translate= and rotate="),
    ("// Assembly 2: role=coupon\n// Assembly 2: role=reference", "has two '// Assembly 2:' "
                                                                  "lines"),
    ("// Rack units: lots", "must appear once and give a whole number of rack units"),
    # A declaration the strict form does not match is refused, never skipped.
    ("// Assembly one: translate=[0, 0, 0]", "is not a readable assembly line"),
    ("// Assembly 2 translate=[0, 0, 0]", "is not a readable assembly line"),
    ("// Assembly: role=structural", "is not a readable assembly line"),
    ("// assembly #2: rotate=[0, 0, 90]", "is not a readable assembly line"),
    ("// Assembly one: translate [0, 0, 10]", "is not a readable assembly line"),
    ("// Assembly 2 - role structural", "is not a readable assembly line"),
    ("// Assembly 2; rotate: [0, 0, 90]", "is not a readable assembly line"),
    ("// Rack units 2", "must appear once and give a whole number of rack units"),
    ("// Rack size: 2U", "must appear once and give a whole number of rack units"),
    ("// rack-unit = 2", "must appear once and give a whole number of rack units"),
])
def test_a_malformed_assembly_declaration_goes_back_to_the_model(tmp_path, line, needle):
    good = multi([BASE, ARM])
    bad = good.replace("part = 0;", line + "\npart = 0;", 1)
    calls = []

    def complete(messages):
        calls.append(messages)
        return bad if len(calls) == 1 else good

    engine = design.DesignEngine(
        tmp_path / "cache", complete, runner=runner, preview=lambda stl: None,
        cfg={"design": {"repair_attempts": 1}, "printer": {"bed_mm": [220, 220]}})
    session = engine.start_session("o", "c", "a bracket")
    result = asyncio.run(engine.run_turn(session, "a bracket"))
    assert len(calls) == 2 and needle in calls[1][1]["content"]
    assert len(result["parts"]) == 2


def test_the_prompt_says_how_to_declare_the_assembly(tmp_path):
    calls = []

    def complete(messages):
        calls.append(messages)
        return SINGLE

    engine = design.DesignEngine(tmp_path / "cache", complete, runner=runner,
                                 preview=lambda stl: None,
                                 cfg={"printer": {"bed_mm": [220, 220]}})
    asyncio.run(engine.run_turn(engine.start_session("o", "c", "a plate"), "a plate"))
    system = calls[0][0]["content"]
    assert "// Assembly N: role=structural; translate=[x, y, z]; rotate=[rx, ry, rz]" in system
    assert "// Rack units: <U>" in system and "never guess a placement" in system


def test_a_comment_that_only_mentions_an_assembly_is_not_a_declaration():
    source = ("// Assembly notes: the arm slides onto the base\n"
              "// Assembly of two parts, glued\n"
              "// Assembly 1: role=structural; translate=[0, 0, 0]\n")
    declared = design.design_assembly(source, ["base", "arm"])
    assert list(declared["parts"]) == [1]
    racked = design.design_assembly("// Rack ears bolt to a 2U panel\n// Rack units: 2U\n", ["base", "arm"])
    assert racked["rack_units"] == 2


def test_assembly_lines_in_a_one_piece_design_declare_nothing():
    assert design.design_assembly("// Assembly 9: role=nonsense\n" + SINGLE, []) == {
        "rack_units": None, "parts": {}}


# ------------------------------------------------ F4: one-piece designs are untouched

def test_a_one_piece_design_is_not_reviewed_or_held_to_the_part_count(design_env):
    run = slice_it(SINGLE)
    assert run.out == {"action": "skip", "reason": "intake handled"}
    assert run.handed.media_urls == [str(run.folder / "turn-1.stl")]
    assert "design_handoff" not in run.handed.metadata
    run.review.assert_not_called()
    assert "Assembly review" not in run.text
    assert ("Handing the design to the normal intake — it asks the usual questions before "
            "anything is sliced.") in run.sent


# ------------------------------------------------ the #998 Mac mini reference parts

MAC_MINI = [("center tray", (214, 214, 12)), ("right arm", (172, 188, 88.5)),
            ("left arm", (172, 188, 88.5))]
MAC_MINI_CORPUS = {1: "01_CENTER_TRAY_214x214.stl", 2: "02_RIGHT_2U_ARM.stl",
                   3: "03_LEFT_2U_ARM.stl"}


def test_the_mac_mini_reference_design_is_refused_on_its_measured_defects(design_env):
    """The three real #998 parts, as a design's exports on a 220 mm bed: both
    88.5 mm ears are over the 2U panel clearance, and the 214 mm tray's 3 mm
    margin is a warning. Found from the geometry, through Slice it."""
    reply = multi(MAC_MINI, corpus=MAC_MINI_CORPUS, rack=2,
                  assembly=[(2, "role=rack_ear"), (3, "role=rack_ear")],
                  title="Mac mini 2U rack mount")
    run = slice_it(reply)
    assert_blocked(run, "FAIL [left-arm.stl]: 88.5 mm is under the 2U pitch (88.9 mm) but over "
                        "the 88.106 mm a 2U panel may occupy",
                   "FAIL [right-arm.stl]: 88.5 mm is under the 2U pitch",
                   "WARN [center-tray.stl]: fits with only 3 mm per side",
                   "2 failure(s), 1 warning(s).")
    shape = [c["role"] for c in run.review.call_args.kwargs["project"]["components"]
             if c.get("role")]
    assert shape == ["rack_ear", "rack_ear"]


def test_a_naive_full_span_beam_is_refused_on_a_220_mm_plate(design_env):
    """Joining the two arms into one beam across the 482.6 mm rack flange
    makes a two-part design that cannot be printed flat on a 220 mm bed."""
    reply = multi([MAC_MINI[0], ("rack beam", (482.6, 20, 40))],
                  corpus={1: MAC_MINI_CORPUS[1]}, rack=2, title="Mac mini rack mount, one beam")
    run = slice_it(reply)
    assert_blocked(run, "FAIL [rack-beam.stl]: 482.6 x 20 mm does not fit a 220 x 220 mm bed "
                        "in either flat orientation")
