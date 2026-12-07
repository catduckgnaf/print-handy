"""The local roast engine (#1002, test layers 2 and 3).

Bank precedence (status first), eligibility (a line needing an unknown fact
is never drawn), title scrubbing, shuffle bag + history window, one roast
per print, failure injection, the year-long repeat simulation, and the
no-LLM proofs: nothing in the roast path may reach a model or the network.
"""
import ast
import json
import random
from pathlib import Path

import pytest

from print_handy.core import roast

ROOT = Path(__file__).resolve().parents[2]


def ctx(title="Benchy", **facts):
    return roast.build_context(title, **facts)


# ---------------------------------------------------------------- context

def test_unknown_facts_are_absent_never_invented():
    c = ctx("Widget", duration_s=None, grams=0, copies=1, times=1, material="", finish_hour=None)
    assert {k for k in c if not k.startswith("_")} == {"title"}


def test_title_is_scrubbed_before_it_reaches_a_template():
    dirty = "@everyone **Big** [Dragon](https://evil.example/x) #tag\n<@123> v2_final.gcode"
    clean = roast.scrub_title(dirty)
    for bad in ("@", "*", "[", "]", "(", ")", "http", "#", "<", "\n", ".gcode"):
        assert bad not in clean, (bad, clean)
    assert "Big" in clean and len(clean) <= roast.TITLE_MAX_CHARS
    assert roast.scrub_title("   ") == ""
    assert roast.scrub_title("a" * 300) == ""  # one 300-char word: no safe title, no roast


def test_contract_rejects_long_multi_sentence_quoted_and_hashtag_lines():
    assert roast.contract_problem(" ".join(["word"] * 21) + ".") == "over 20 words"
    assert roast.contract_problem("One thing. Another thing.") == "more than one sentence"
    assert roast.contract_problem('A "quoted" line.') == "quotes"
    assert roast.contract_problem("So #blessed.") == "hashtag"
    assert roast.contract_problem("Print #57 did fine.") is None  # a print number is not a hashtag
    assert roast.contract_problem("Fine line.", ["fine"]) == "blocklisted word 'fine'"


# ---------------------------------------------------------------- precedence

def _pool_names(c, status="completed"):
    return [name for name, _ in roast.candidate_pools(c, status)]


def test_status_outranks_everything():
    c = ctx("Benchy", duration_s=10 * 3600, grams=300, times=4, finish_hour=3)
    assert _pool_names(c, "failed")[-1] == "failed"
    assert _pool_names(c, "cancelled") == ["cancelled"]
    assert _pool_names(c, "spaghetti") == ["spaghetti"]
    assert _pool_names(c, "nonsense") == []


def test_completed_order_is_facts_then_title_then_generic():
    # Fact banks (context, history, color) outrank the title reaction:
    # title entries fill from the title alone, so a bare keyword match
    # must not beat a line built from a real fact of the print.
    c = ctx("Benchy", duration_s=10 * 3600, grams=300, times=4, finish_hour=3)
    assert _pool_names(c) == ["overnight", "long_print", "heavy_filament",
                              "repeat_print", "title:benchy", "generic"]
    assert _pool_names(ctx("Widget", duration_s=600)) == ["short_print", "generic"]
    assert _pool_names(ctx("Widget")) == ["generic"]
    # The title reaction still outranks generic when no fact pool applies.
    assert _pool_names(ctx("Remote Holder")) == ["title:holder", "generic"]
    assert _pool_names(ctx("Remote Holder", color="Black")) == [
        "color:black", "title:holder", "generic"]


def test_a_title_keyword_match_alone_never_beats_a_fact_line():
    # "Remote Holder" matches the holder title pool, but with a known
    # color every draw must come from the color bank, not the title pool.
    corpus = roast.load_corpus()
    c = ctx("Remote Holder", color="Black", material="PLA")
    color_lines = {roast.render(t, c) for _id, t in corpus["color_roasts"]["black"]}
    color_lines.discard(None)
    assert color_lines
    for seed in range(30):
        line = roast.roast(c, rng=random.Random(seed))
        assert line in color_lines, line
    # With no facts at all, the same title still draws its reaction.
    bare = ctx("Remote Holder")
    title_lines = {roast.render(t, bare) for _id, t in corpus["title_reactions"]["holder"]}
    title_lines.discard(None)
    for seed in range(30):
        assert roast.roast(bare, rng=random.Random(seed)) in title_lines


def test_phase2_precedence_pools():
    # Reprint-failed completed print outranks title reaction
    c_reprint = ctx("Benchy", prev_fails=2)
    assert _pool_names(c_reprint)[:2] == ["reprint_failed:completed", "title:benchy"]

    # History previous print comes after context banks and before color
    c_hist = ctx("Widget", duration_s=600, last_title="Benchy", color="Galaxy Black")
    assert _pool_names(c_hist) == ["short_print", "history:previous_print", "color:black", "generic"]

    # Color streak comes before color family
    c_streak = ctx("Widget", color="Crimson", color_streak=3)
    assert _pool_names(c_streak) == ["color:streak", "color:red", "generic"]

    # Failed prints with history facts: reprint_failed:failed and history:fail_streak
    c_fail = ctx("Benchy", prev_fails=1, fail_streak=2)
    assert _pool_names(c_fail, "failed") == ["reprint_failed:failed", "history:fail_streak", "failure-title:benchy", "failed"]


def test_title_keywords_match_through_the_shared_fuzzy_layer():
    assert _pool_names(ctx("Benchi test"))[0] == "title:benchy"       # one-edit typo
    assert _pool_names(ctx("Dragn pack"))[0] == "title:dragon"
    assert _pool_names(ctx("Brakcet set"))[0] == "title:bracket"     # transposition
    # Two edits away stays unmatched by the bounded pass: the shared fuzzy
    # policy is not loosened for roasts. A curated TYPO_FORMS entry is how
    # a two-edit form gets in — "benchie" has one since #1017 batch 2, so
    # it matches, while an uncurated two-edit form still does not.
    assert _pool_names(ctx("Benchie test"))[0] == "title:benchy"
    assert _pool_names(ctx("Benchee test")) == ["generic"]
    assert _pool_names(ctx("Boncho test")) == ["generic"]
    assert _pool_names(ctx("Big DRAGONS set"))[0] == "title:dragon"   # case + plural
    assert _pool_names(ctx("Phone Stand v3"))[0] == "title:phone stand"
    assert _pool_names(ctx("Boxer puppy")) == ["generic"]          # "box" is a short word: exact only


def test_dictionary_alias_resolution():
    assert _pool_names(ctx("3D calibration boat"))[0] == "title:benchy"
    assert _pool_names(ctx("tugboat"))[0] == "title:benchy"
    assert _pool_names(ctx("flexi rex"))[0] == "title:rex"
    assert _pool_names(ctx("Benchie test"))[0] == "title:benchy"


def _renders_and_framed(texts, c, pool_name):
    """Every line a draw from these texts may ship: the plain renders plus
    their framed forms (#1017 batch 2 framing is presentation, same entry)."""
    corpus = roast.load_corpus()
    out = set()
    for text in texts:
        line = roast.render(text, c)
        if line is None:
            continue
        out.add(line)
        out.update(roast.framing_options(line, pool_name, c, corpus))
    return out


def test_a_failed_benchy_never_gets_success_language():
    c = ctx("Benchy", grams=40, material="PLA")
    texts = {t for _id, t in roast.load_corpus()["banks"]["failed"]}
    allowed = _renders_and_framed(texts, c, "failed")
    allowed.update(t for _, t in roast.load_corpus()["failure_title_reactions"]["benchy"])
    for seed in range(20):
        line = roast.roast(c, status="failed", rng=random.Random(seed))
        assert line in allowed


def test_a_template_needing_an_unknown_fact_is_never_drawn():
    corpus = roast.load_corpus()
    lines = {roast.roast(ctx("Widget"), rng=random.Random(seed)) for seed in range(300)}
    texts = {t for _id, t in corpus["banks"]["generic"] + corpus["banks"].get("dark_humor", [])
             + corpus["banks"].get("phase1", []) + corpus["banks"].get("irc_voice", []) + corpus["banks"].get("feed_voice", [])
             + corpus["banks"]["one_liners"]}
    assert lines <= _renders_and_framed(texts, ctx("Widget"), "generic")


def test_fact_roasts_rotate_across_equally_true_categories(tmp_path):
    # A long, heavy print used to draw only from long_print every time.
    # Title and generic lines must still wait while a factual bank can draw.
    state = tmp_path / "roast.json"
    facts = ctx("Widget", duration_s=8 * 3600, grams=240, material="PLA")
    rng = random.Random(7)
    lines = [roast.roast(facts, state_path=state, rng=rng) for _ in range(20)]
    history = json.loads(state.read_text())["pool_history"]
    assert all(lines)
    assert "long_print" in history and "heavy_filament" in history
    assert "generic" not in history
    assert abs(history.count("long_print") - history.count("heavy_filament")) <= 1


# ---------------------------------------------------------------- selection

def test_seeded_draws_are_deterministic(tmp_path):
    a = [roast.roast(ctx(), state_path=tmp_path / "a.json", rng=random.Random(7)) for _ in range(5)]
    b = [roast.roast(ctx(), state_path=tmp_path / "b.json", rng=random.Random(7)) for _ in range(5)]
    assert a == b and all(a)


def _eligible(c):
    corpus = roast.load_corpus()
    entries = (corpus["banks"]["generic"]
               + corpus["banks"].get("dark_humor", [])
               + corpus["banks"].get("phase1", []) + corpus["banks"].get("irc_voice", []) + corpus["banks"].get("feed_voice", [])
               + corpus["banks"]["one_liners"])
    return {line for _id, t in entries
            if (line := roast.render(t, c)) and roast.contract_problem(line, corpus["blocklist"]) is None}


def test_history_window_prevents_repeats_until_every_eligible_line_is_used(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    rng = random.Random(1)
    eligible = _eligible(ctx("Widget"))
    monkeypatch.setattr(roast, "HISTORY_WINDOW", len(eligible) + 10)
    lines = [roast.roast(ctx("Widget"), state_path=state, rng=rng) for _ in range(len(eligible))]
    history = json.loads(state.read_text())["history"]
    # Every eligible entry once, no repeat. History holds entry ids: a shipped
    # line may be a framed form of its entry, so ids are what is compared.
    assert all(lines) and len(set(history)) == len(eligible)
    # Past that, the least recently used entry comes back first, never nothing.
    back = roast.roast(ctx("Widget"), state_path=state, rng=rng)
    assert back and json.loads(state.read_text())["history"][-1] == history[0]


def test_one_roast_per_print_even_on_replay(tmp_path):
    state = tmp_path / "state.json"
    first = roast.roast(ctx(), key="job@100", state_path=state, rng=random.Random(3))
    history = json.loads(state.read_text())["history"]
    for _ in range(5):
        assert roast.roast(ctx(), key="job@100", state_path=state, rng=random.Random(99)) == first
    assert json.loads(state.read_text())["history"] == history  # the bag did not advance


@pytest.mark.parametrize("payload", ["{broken", "[]", json.dumps({"bags": "x", "history": 5})])
def test_a_broken_state_file_still_roasts(tmp_path, payload):
    state = tmp_path / "state.json"
    state.write_text(payload)
    assert roast.roast(ctx(), state_path=state, rng=random.Random(1))


def test_failures_return_empty_never_raise(monkeypatch):
    monkeypatch.setattr(roast, "load_corpus", lambda: (_ for _ in ()).throw(roast.CorpusError("gone")))
    assert roast.roast(ctx()) == ""


def test_color_roasts_family_matching_and_synonyms():
    assert roast.color_family_keys("Midnight Black") == ["black"]
    assert roast.color_family_keys("Charcoal Grey") == ["gray"]
    assert roast.color_family_keys("Crimson Red") == ["red"]
    assert roast.color_family_keys("Cyan") == ["blue"]
    assert roast.color_family_keys("Lime Green") == ["green"]
    assert roast.color_family_keys("Translucent Clear") == ["clear"]


def test_scrub_last_title():
    assert roast.scrub_last_title("Benchy v2_final.gcode") == "Benchy v2 final"
    assert roast.scrub_last_title("@everyone **Secret** print") == "Secret print"
    assert roast.scrub_last_title("a" * 100) == ""


def test_a_year_at_three_roasts_a_day_has_no_exact_repeat_inside_the_window(tmp_path):
    """The headline acceptance simulation: 3/day for 365 days of ordinary
    completed prints. No line repeats within the history window, and when
    eligible lines run out the engine reuses the least recently used one
    rather than failing (bounded work, measured here)."""
    state = tmp_path / "state.json"
    rng = random.Random(20261107)
    titles = ["Widget", "Benchy", "Cable Clip", "Drawer Organizer", "Hook", "Vase", "Bracket"]
    out = []
    for day in range(365):
        for n in range(3):
            c = ctx(titles[(day * 3 + n) % len(titles)], duration_s=rng.choice([900, 3600, 7200, 30000]),
                    material="PLA", color="Black", grams=rng.choice([12, 60, 220]),
                    printer="AD5X", finish_hour=rng.choice([2, 10, 15, 21]))
            out.append(roast.roast(c, state_path=state, rng=rng))
    assert all(out)
    window = 150
    for i in range(len(out)):
        assert out[i] not in out[max(0, i - window):i], (i, out[i])


# ---------------------------------------------------------------- no-LLM proofs

ROAST_MODULES = ["print_handy/core/roast.py", "print_handy/runtime/roast_chat.py"]
FORBIDDEN_IMPORTS = {"urllib", "http", "socket", "requests", "httpx", "aiohttp", "ssl",
                     "print_handy.ai_routes", "ai_routes", "print_handy.core.design"}


@pytest.mark.parametrize("path", ROAST_MODULES)
def test_roast_modules_import_no_network_or_model_client(path):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" if module else alias.name for alias in node.names)
    hits = {n for n in names for bad in FORBIDDEN_IMPORTS
            if n == bad or n.startswith(bad + ".") or n.split(".")[-1] == bad}
    assert not hits, hits
    source = (ROOT / path).read_text(encoding="utf-8")
    assert "API_KEY" not in source and "os.environ" not in source


def test_generate_roast_has_no_model_call():
    source = (ROOT / "print_handy/runtime/moonraker_event_listener.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "generate_roast")
    body = ast.get_source_segment(source, fn)
    for bad in ("ai_routes", "urlopen", "CLIPROXY", "roast_model", "chat_url"):
        assert bad not in body, bad


# ------------------------------------------------- stable ids and families (#1017 batch 2)

def test_entries_carry_stable_ids_and_families():
    corpus = roast.load_corpus()
    ids = [eid for rows in corpus["banks"].values() for eid, _t in rows]
    ids += [eid for rows in corpus["title_reactions"].values() for eid, _t in rows]
    assert len(ids) == len(set(ids)), "ids are unique across the corpus"
    assert all(corpus["families"][eid] for eid in ids), "every entry names a family"
    # No drawable id is a content hash any more: the phase-1 shape was
    # "bank:<10 hex chars>", and an id in that shape would still reset
    # when its line is edited.
    import re as _re
    assert not any(_re.fullmatch(r".+:[0-9a-f]{10}", eid) for eid in ids)


def test_parse_entry_keeps_the_phase1_shape_working():
    legacy_id, legacy_family, text = roast.parse_entry("generic", "A legacy line.")
    assert legacy_id == roast.entry_id("generic", "A legacy line.")
    assert legacy_family == legacy_id and text == "A legacy line."
    eid, family, text = roast.parse_entry(
        "generic", {"id": "generic-a-line", "family": "generic-fam", "text": "A stored line."})
    assert (eid, family, text) == ("generic-a-line", "generic-fam", "A stored line.")
    eid, family, _t = roast.parse_entry("generic", {"id": "generic-b", "text": "No family."})
    assert family == eid, "a missing family defaults to the entry itself"
    with pytest.raises(roast.CorpusError):
        roast.parse_entry("generic", {"text": "No id at all."})


def test_phase1_roast_history_uses_current_ids_without_a_global_alias_registry(tmp_path):
    corpus = roast.load_corpus()
    eid, text = corpus["banks"]["generic"][0]
    legacy = roast.entry_id("generic", text)
    unknown = "generic:fffffffffff"
    assert "aliases" not in corpus and legacy != eid
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "version": 1, "corpus": "phase-1-digest",
        "bags": {"generic": [legacy]},
        "history": [legacy, unknown],
        "chosen": {"job@1": {"line": "A stored line.", "id": legacy, "at": 1}},
    }), encoding="utf-8")
    normalized = roast._normalized(roast._load_state(state), corpus)
    assert normalized["history"] == [eid, unknown]
    assert normalized["bags"] == {"generic": [eid]}
    assert normalized["chosen"]["job@1"]["id"] == eid
    assert normalized["chosen"]["job@1"]["line"] == "A stored line."


def test_family_window_passes_over_a_recent_family(tmp_path):
    # A fake corpus of two same-family lines and one other line, drawn
    # through the engine's own draw: after the family is drawn once, the
    # next draws take the other family's line, never the sibling.
    corpus = roast.load_corpus()
    entries = [("fam-a", "Alpha {title}."), ("fam-b", "Beta {title}."), ("other", "Gamma {title}.")]
    families = {"fam-a": "fam", "fam-b": "fam", "other": "other"}
    state = roast._normalized({}, corpus)
    state["history"] = ["fam-a"]
    picked = roast._draw("generic", entries, ctx("Widget"), state,
                         random.Random(0), corpus["blocklist"], families=families)
    assert picked[0] == "other"


# ---------------------------------------------------------------- framing

def test_framing_options_respect_pool_and_contract():
    corpus = roast.load_corpus()
    c = ctx("Benchy", grams=40, material="PLA")
    generic = roast.framing_options("Benchy has docked at last.", "generic", c, corpus)
    assert generic, "a generic line can be framed"
    assert all(roast.framed_problem(option, corpus["blocklist"]) is None for option in generic)
    assert all(option.startswith(("In ", "Breaking", "Dear", "Live", "Once", "With", "Attention",
                                  "History", "From", "The", "In", "As", "Roll", "Dateline", "It",
                                  "Picture", "Behold", "Benchy has docked at last,"))
               for option in generic)
    failed = roast.framing_options("Benchy ended as a modern art piece.", "failed", c, corpus)
    assert failed and all(option.startswith("Benchy ended as a modern art piece. ") for option in failed)
    assert roast.framing_options("Benchy took all night.", "overnight", c, corpus) == []
    assert roast.framed_problem("One. Two. Three.") == "more than two sentences"
    assert roast.framed_problem('A "quoted" frame.') == "quotes"


def test_framed_draws_still_count_as_the_base_entry(tmp_path):
    # Over many seeded draws, framed lines appear, every shipped line is a
    # plain or framed form of an eligible entry, and the year simulation's
    # no-repeat rule (history holds entry ids) is untouched by framing.
    corpus = roast.load_corpus()
    texts = {t for _id, t in corpus["banks"]["generic"] + corpus["banks"].get("dark_humor", [])
             + corpus["banks"].get("phase1", []) + corpus["banks"].get("irc_voice", []) + corpus["banks"].get("feed_voice", [])
             + corpus["banks"]["one_liners"]}
    allowed = _renders_and_framed(texts, ctx("Widget"), "generic")
    lines = {roast.roast(ctx("Widget"), rng=random.Random(seed)) for seed in range(300)}
    assert lines <= allowed
    assert any(line not in {roast.render(t, ctx("Widget")) for t in texts} for line in lines), \
        "framing actually happens over 300 seeded draws"


# ------------------------------------------------------- expansion (#1651)

def test_material_family_matching_and_specificity():
    assert roast.material_family_keys("PLA") == ["pla"]
    assert roast.material_family_keys("PLA Plus") == ["pla"]
    assert roast.material_family_keys("PETG") == ["petg"]
    assert roast.material_family_keys("TPU 95A") == ["tpu"]
    assert roast.material_family_keys("PLA CF") == ["carbon"]       # filler outranks base
    assert roast.material_family_keys("Carbon Fiber PETG") == ["carbon"]
    assert roast.material_family_keys("Wood PLA") == ["wood"]
    assert roast.material_family_keys("Polycarbonate") == ["pc"]
    assert roast.material_family_keys("") == []
    assert roast.material_family_keys("Unobtainium") == []


def test_expansion_pools_are_reachable_under_their_gates():
    # Material bank: a known material with no other facts draws material lines.
    assert _pool_names(ctx("Widget", material="PETG")) == ["material:petg", "generic"]
    # Milestone banks: print #1, a round number, and a plain number.
    assert _pool_names(ctx("Widget", print_number=1)) == ["milestone:first", "generic"]
    assert _pool_names(ctx("Widget", print_number=100)) == ["milestone:milestone", "generic"]
    assert _pool_names(ctx("Widget", print_number=2000)) == ["milestone:milestone", "generic"]
    assert _pool_names(ctx("Widget", print_number=57)) == ["generic"]
    # Multi-copy bank needs three or more copies; the slot alone exists from two.
    assert _pool_names(ctx("Widget", copies=4)) == ["multi_copy", "generic"]
    assert _pool_names(ctx("Widget", copies=2)) == ["generic"]
    # Light bank at and under 25 g; heavy still owns the top.
    assert _pool_names(ctx("Widget", grams=9)) == ["light_filament", "generic"]
    assert _pool_names(ctx("Widget", grams=25)) == ["light_filament", "generic"]
    assert _pool_names(ctx("Widget", grams=26)) == ["generic"]
    # Marathon at 24 h or more, ahead of long_print.
    assert _pool_names(ctx("Widget", duration_s=26 * 3600)) == ["marathon", "long_print", "generic"]
    assert _pool_names(ctx("Widget", duration_s=23 * 3600)) == ["long_print", "generic"]
    # Status posts never see the new completed-print pools.
    assert _pool_names(ctx("Widget", material="PETG", print_number=1, copies=4), "failed") == ["failed"]


def test_expansion_draws_come_from_the_new_banks():
    corpus = roast.load_corpus()
    cases = [
        (ctx("Widget", material="PETG"), {roast.render(t, ctx("Widget", material="PETG"))
                                          for _i, t in corpus["material_roasts"]["petg"]}),
        (ctx("Widget", print_number=1), {roast.render(t, ctx("Widget", print_number=1))
                                         for _i, t in corpus["milestone"]["first"]}),
        (ctx("Widget", grams=9), {roast.render(t, ctx("Widget", grams=9))
                                  for _i, t in corpus["banks"]["light_filament"]}),
        (ctx("Widget", copies=4), {roast.render(t, ctx("Widget", copies=4))
                                   for _i, t in corpus["banks"]["multi_copy"]}),
    ]
    for c, lines in cases:
        lines.discard(None)
        assert lines
        for seed in range(20):
            assert roast.roast(c, rng=random.Random(seed)) in lines


def test_new_title_keywords_react():
    for title, key in (("Tree Frog", "frog"), ("Robot Cat", "cat"), ("Ghost Ship", "ghost"),
                       ("Rocket Whale", "whale"), ("Castle Owl", "owl")):
        assert f"title:{key}" in _pool_names(ctx(title)), title


def test_new_title_keywords_stay_off_one_edit_english_words():
    # Each title word is a real word one edit from a new keyword (#1651);
    # the new keywords match as written or plural, never by typo correction.
    for title, key in (("Socket Organizer", "rocket"), ("Pocket Clip", "rocket"),
                       ("Rocker Switch Cover", "rocket"), ("Horse Statue", "house"),
                       ("Host Adapter", "ghost"), ("Whole Wheat", "whale"),
                       ("Rabbet Jig", "rabbit"), ("Castile Soap Dish", "castle")):
        assert f"title:{key}" not in _pool_names(ctx(title)), title
    assert "title:rocket" in _pool_names(ctx("Rocket Stove"))
    assert "title:rabbit" in _pool_names(ctx("Two Rabbits"))


def test_failure_title_jokes_are_separate_and_specific():
    c = ctx("Curiosity Rover")
    assert _pool_names(c, "failed")[0] == "failure-title:curiosity rover"
    assert not any(n.startswith("failure-title:") for n in _pool_names(c))
    assert not any(n.startswith("failure-title:") for n in _pool_names(c, "spaghetti"))
    corpus = roast.load_corpus()
    texts = {t for _, t in corpus["failure_title_reactions"]["curiosity rover"]}
    assert roast.roast(c, status="failed", rng=random.Random(1)) in texts
