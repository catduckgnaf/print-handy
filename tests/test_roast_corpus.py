"""Corpus gates for the local roast database (#1002, test layer 1).

Every corpus change must keep these green, the way the fuzzy vocabulary
tables are pinned: no duplicates or near-duplicates, known slots only,
every line fills cleanly and meets the contract with a fully populated
print, blocklist clean, and no bank quietly shrinks.
"""
import difflib
import json
import re
from collections import Counter
from importlib import resources

import pytest

from print_handy.core import roast

FULL = roast.build_context("Benchy", duration_s=14 * 3600 + 22 * 60, material="PLA",
                           color="Galaxy Black", grams=212, printer="AD5X", copies=4,
                           print_number=57, times=5, finish_hour=3,
                           last_title="Calibration Cube", prev_fails=2,
                           fail_streak=3, color_streak=4, top_color="Black")
# A long but legal title: every line must still fit with it, or be skipped at draw time.
LONG = roast.build_context("Articulated Crystal Dragon Large", duration_s=14 * 3600,
                           material="PETG", color="Silk Gold", grams=480, printer="AD5X",
                           copies=2, print_number=1234, times=12, finish_hour=4,
                           last_title="Voron Stealthburner Toolhead Beta", prev_fails=2,
                           fail_streak=3, color_streak=4, top_color="Gold")
MIN_BANK_SIZES = {
    "generic": 220, "one_liners": 120, "long_print": 55, "overnight": 45,
    "short_print": 45, "heavy_filament": 45, "repeat_print": 55,
    "failed": 80, "cancelled": 60, "spaghetti": 95, "dark_humor": 100,
    "marathon": 25, "light_filament": 25, "multi_copy": 25,
    "phase1": 300, "irc_voice": 200, "feed_voice": 300
}


def _all_entries():
    corpus = roast.load_corpus()
    out = [(bank, text) for bank, rows in corpus["banks"].items() for _id, text in rows]
    out += [(f"title:{k}", text) for k, rows in corpus["title_reactions"].items() for _id, text in rows]
    out += [(f"failure-title:{k}", text) for k, rows in corpus.get("failure_title_reactions", {}).items() for _id, text in rows]
    out += [(f"color:{k}", text) for k, rows in corpus.get("color_roasts", {}).items() for _id, text in rows]
    out += [(f"reprint_failed:{k}", text) for k, rows in corpus.get("reprint_failed", {}).items() for _id, text in rows]
    out += [(f"history:{k}", text) for k, rows in corpus.get("history_callbacks", {}).items() for _id, text in rows]
    out += [(f"material:{k}", text) for k, rows in corpus.get("material_roasts", {}).items() for _id, text in rows]
    out += [(f"milestone:{k}", text) for k, rows in corpus.get("milestone", {}).items() for _id, text in rows]
    return out


def test_every_bank_file_is_valid_json_with_provenance():
    folder = resources.files("print_handy").joinpath("data", "roasts")
    names = sorted(p.name for p in folder.iterdir() if p.name.endswith(".json"))
    # Directory-driven (#1002 Phase 4): every bank file in the folder is
    # iterated and gated below (and by the stable-id gate), so a new bank
    # file is covered automatically — the shipped set is the floor, not a
    # fixed count a contribution would have to edit. Loading a brand-new
    # bank into a draw pool is still an engine change (roast.TEMPLATE_BANKS
    # and the keyed loaders in core/roast.py); adding entries to an
    # existing bank needs no code at all and every gate here applies.
    shipped = {"blocklist.json", "cancelled.json", "color_roasts.json",
               "dark_humor.json", "dictionary.json", "failed.json",
               "fragments.json", "generic.json", "heavy_filament.json",
               "history_callbacks.json", "light_filament.json", "long_print.json",
               "marathon.json", "material_roasts.json", "milestone.json",
               "multi_copy.json", "one_liners.json",
               "overnight.json", "repeat_print.json", "reprint_failed.json",
               "short_print.json", "spaghetti.json", "title_reactions.json"}
    assert shipped <= set(names), shipped - set(names)
    for name in names:
        payload = json.loads(folder.joinpath(name).read_text(encoding="utf-8"))
        assert payload["_about"] and payload["_phase"] and payload["_license"], name
        assert payload.get("entries") or payload.get("categories"), name


@pytest.mark.parametrize("bank,minimum", sorted(MIN_BANK_SIZES.items()))
def test_banks_never_shrink_below_the_seed(bank, minimum):
    assert len(roast.load_corpus()["banks"][bank]) >= minimum


def test_title_reactions_and_fragments_keep_the_seed():
    corpus = roast.load_corpus()
    assert len(corpus["title_reactions"]) >= 140  # 127 at the seed's last phase, 147 after #1651
    assert all(len(rows) >= 3 for rows in corpus["title_reactions"].values())
    assert sum(len(rows) for rows in corpus["title_reactions"].values()) >= 600
    assert len(corpus.get("color_roasts", {})) >= 20
    assert all(len(rows) >= 5 for rows in corpus["color_roasts"].values())
    assert sum(len(rows) for rows in corpus["color_roasts"].values()) >= 120
    assert len(corpus.get("reprint_failed", {}).get("completed", [])) >= 40
    assert len(corpus.get("reprint_failed", {}).get("failed", [])) >= 40
    assert len(corpus.get("history_callbacks", {}).get("previous_print", [])) >= 40
    assert len(corpus.get("history_callbacks", {}).get("fail_streak", [])) >= 30
    # Expansion banks (#1651): material families and milestone pools.
    assert set(corpus.get("material_roasts", {})) == set(roast.MATERIAL_FAMILIES)
    assert all(len(rows) >= 5 for rows in corpus["material_roasts"].values())
    assert len(corpus.get("milestone", {}).get("first", [])) >= 12
    assert len(corpus.get("milestone", {}).get("milestone", [])) >= 14
    assert {k: len(v) for k, v in corpus["fragments"].items()} == {
        "comparisons": 62, "compliments": 62, "openers": 62, "verdicts": 62}
    assert all(len(v) >= 60 for v in corpus["fragments"].values())
    assert roast.dictionary_size() >= 520
    assert roast.corpus_size() >= 1500


def test_culled_weak_title_lines_stay_gone():
    """The 2026-11-08 cull: ungrammatical, fact-free title lines removed or
    repaired after catduck's complaint about the custom-cradle line. The
    broken shapes stay gone; the repaired lines ship in their fixed form."""
    texts = [text for _bank, text in _all_entries()]
    joined = "\n".join(texts)
    assert "custom cradle" not in joined  # dangling "resting on the desk fine"
    assert "purge purge" not in joined    # duplicated word, chute pool
    assert "at a moment notice" not in joined  # missing possessive, whistle pool
    assert "dig into scalp" not in joined      # missing possessive, crown pool
    corpus = roast.load_corpus()
    holder_ids = {eid for eid, _t in corpus["title_reactions"]["holder"]}
    assert "title-holder-title-is-a-custom-cradle" not in holder_ids
    assert len(corpus["title_reactions"]["holder"]) >= 3  # the pool itself stays


def test_no_exact_duplicates_anywhere():
    seen = {}
    corpus = roast.load_corpus()
    texts = _all_entries() + [(f"fragment:{k}", t) for k, rows in corpus["fragments"].items() for t in rows]
    for bank, text in texts:
        key = re.sub(r"\s+", " ", text.strip().casefold())
        assert key not in seen, f"{text!r} in {bank} and {seen[key]}"
        seen[key] = bank


def test_no_near_duplicates_across_all_banks():
    entries = _all_entries()
    # Sorted by length so the pairwise loop can stop early: a pair whose
    # lengths fail the ratio bound (2*min <= 0.88*(a+b)) can never be a
    # near-duplicate, and once a sorted length passes that bound for the
    # shorter entry, every later one does too.
    folded = sorted(((bank, text, text.casefold()) for bank, text in entries),
                    key=lambda row: len(row[2]))
    # Character-multiset intersection is SequenceMatcher.quick_ratio. Doing
    # that bound without a matcher keeps this gate inside the 120s test
    # limit as the corpus grows. The verdict is still difflib ratio().
    counts = [Counter(folded_text) for _bank, _text, folded_text in folded]
    for i, (bank_a, text_a, a) in enumerate(folded):
        count_a = counts[i]
        for j in range(i + 1, len(folded)):
            bank_b, text_b, b = folded[j]
            total = len(a) + len(b)
            if 2 * len(a) <= 0.88 * total:
                break
            if 2 * sum((count_a & counts[j]).values()) <= 0.88 * total:
                continue
            assert difflib.SequenceMatcher(None, a, b).ratio() <= 0.88, (
                f"{text_a!r} ({bank_a}) ~ {text_b!r} ({bank_b})")


def test_known_slots_only():
    for bank, text in _all_entries():
        assert set(re.findall(r"\{(\w+)\}", text)) <= set(roast.SLOTS), (bank, text)


@pytest.mark.parametrize("ctx", [FULL, LONG], ids=["benchy", "long-title"])
def test_every_entry_fills_and_meets_the_contract(ctx):
    corpus = roast.load_corpus()
    failures = []
    for bank, text in _all_entries():
        line = roast.render(text, ctx)
        problem = "unrenderable" if line is None else roast.contract_problem(line, corpus["blocklist"])
        if problem:
            failures.append((bank, problem, text))
    if ctx is FULL:
        assert failures == []
    else:
        # A longer title may push a few lines over 20 words; those are skipped
        # at draw time, never trimmed. The corpus keeps them rare.
        assert len(failures) <= len(_all_entries()) // 10, failures[:10]


def test_blocklist_clean_and_no_quotes_or_hashtags_in_entries():
    corpus = roast.load_corpus()
    for bank, text in _all_entries():
        low = text.casefold()
        for word in corpus["blocklist"]:
            assert not re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", low), (bank, text, word)
        assert '"' not in text and not re.search(r"#\w", text), (bank, text)


def test_one_liners_need_no_facts():
    for _id, text in roast.load_corpus()["banks"]["one_liners"]:
        assert not re.findall(r"\{(\w+)\}", text), text


def test_status_banks_never_use_success_words():
    # Claims that the print went well; "short of success" style lines are fine.
    success = re.compile(r"\b(?:succeeded|nailed it|flawless|perfect print|turned out great|came out great)\b", re.I)
    corpus = roast.load_corpus()
    for bank in ("failed", "cancelled", "spaghetti"):
        for _id, text in corpus["banks"][bank]:
            assert not success.search(text), (bank, text)
    for key, rows in corpus.get("failure_title_reactions", {}).items():
        for _id, text in rows:
            assert not success.search(text), (key, text)


# Completed-print banks added to the generic pool. A phrase here describes a
# file that never opened, a job that never started, or plastic that ran out.
# Status banks may say those things. These banks may not, because a finished
# print can draw them. The older generic line about a spool that "died for
# novelty" stays out of this list: that print finished.
_COMPLETED_POOL_BANKS = ("phase1", "irc_voice", "feed_voice")
_COMPLETED_OUTCOME_PHRASES = (
    "ran out", "run out", "spool died", "roll quit", "spool quit",
    "unreadable", "won't open", "would not open", "would open", "failed to open",
    "never became plastic", "out of filament", "plastic ran out", "filament ghost",
    "empty spool", "air printed", "bare nozzle", "no plastic", "unfinished",
    "corrupt", "non-manifold", "broken normal", "missing texture",
    "version mismatch", "password prompt", "before a single wall",
    "before it began", "before the hotend", "nozzle cold", "left the spool",
    "double click", "never printed", "did not print", "didn't print",
    "missing cap", "lost its roof", "strand snapped", "finished hungry",
    "spool abandoned", "empty filament", "plastic vanished", "short on top",
    "bald spot", "hollow crown", "uncapped", "doomed", "starved",
    "repair attempt", "preheated evening", "kept every motor perfectly idle",
    "exactly zero printable joy",
)


def test_completed_pool_banks_do_not_describe_a_failed_outcome():
    corpus = roast.load_corpus()
    for bank in _COMPLETED_POOL_BANKS:
        for _id, text in corpus["banks"][bank]:
            low = text.casefold()
            for phrase in _COMPLETED_OUTCOME_PHRASES:
                assert phrase not in low, (bank, _id, phrase, text)


def test_bank_files_store_stable_ids_and_families():
    """#1017 batch 2: entries in the files are {id, family, text} objects.

    The id is stored, not derived from the text, so editing a line keeps
    its history; ids are unique across every bank and reaction keyword.
    """
    folder = resources.files("print_handy").joinpath("data", "roasts")
    seen = {}
    for name in sorted(p.name for p in folder.iterdir() if p.name.endswith(".json")):
        if name in ("fragments.json", "blocklist.json", "dictionary.json"):
            continue  # fragments, the blocklist and the term dictionary are not history-tracked entries
        payload = json.loads(folder.joinpath(name).read_text(encoding="utf-8"))
        groups = payload["entries"].values() if isinstance(payload["entries"], dict) \
            else [payload["entries"]]
        for group in groups:
            for entry in group:
                assert isinstance(entry, dict), (name, entry)
                assert entry["id"].strip() and entry["family"].strip() and entry["text"].strip(), \
                    (name, entry)
                assert entry["id"] not in seen, f"{entry['id']} in {name} and {seen[entry['id']]}"
                seen[entry["id"]] = name
    assert len(seen) == roast.corpus_size()


def test_seeded_sample_assemblies_pass_the_framed_contract():
    """Framed assemblies are gate material too (#1002 layer 1): a seeded
    sample of generic and status lines, framed every way the engine can,
    stays inside the framed contract and off the blocklist."""
    corpus = roast.load_corpus()
    rng = __import__("random").Random(20261107)
    checked = 0
    for bank in ("generic", "failed", "cancelled", "spaghetti"):
        rows = corpus["banks"][bank]
        for _id, text in rng.sample(rows, min(6, len(rows))):
            line = roast.render(text, FULL)
            if line is None:
                continue
            for framed in roast.framing_options(line, bank, FULL, corpus):
                assert roast.framed_problem(framed, corpus["blocklist"]) is None, framed
                checked += 1
    assert checked > 50, "the sample actually framed lines"


def test_dictionary_structure_and_categories():
    corpus = roast.load_corpus()
    cats = corpus.get("dictionary", {}).get("categories", {})
    assert len(cats) == 8
    expected = {"models", "slicer", "defects", "materials", "colors", "hardware", "habits", "commands"}
    assert set(cats.keys()) == expected
    for name, terms in cats.items():
        assert len(terms) >= 20, f"category {name} has too few terms"
        for t in terms:
            assert isinstance(t.get("term"), str) and t["term"].strip()
            assert t.get("category") == name
            tag = t.get("roast_tag")
            if tag:
                assert tag.lower() in corpus["title_reactions"], f"invalid roast_tag {tag} for {t['term']}"


def test_color_roasts_cover_all_color_families():
    corpus = roast.load_corpus()
    color_keys = set(corpus.get("color_roasts", {}).keys())
    assert set(roast.COLOR_FAMILIES).issubset(color_keys)
    assert "streak" in color_keys


def test_spaghetti_contains_pasta_jokes():
    corpus = roast.load_corpus()
    pasta_terms = re.compile(r"\b(?:pasta|spaghetti|marinara|noodles|fettuccine|ramen|linguine|parmesan|sauce)\b", re.I)
    spaghetti_lines = [text for _id, text in corpus["banks"]["spaghetti"]]
    pasta_hits = [t for t in spaghetti_lines if pasta_terms.search(t)]
    assert len(pasta_hits) >= 15, f"expected at least 15 pasta-themed jokes, got {len(pasta_hits)}"


def test_no_number_slot_carries_an_ordinal_suffix():
    # "{times}th" renders "2th" and "3th" (#1651): no slot takes a suffix.
    suffixed = re.compile(r"\{\w+\}(?:st|nd|rd|th)\b")
    bad = [text for _bank, text in _all_entries() if suffixed.search(text)]
    assert not bad, bad


@pytest.mark.parametrize("number", [1, 10, 25, 50, 75, 100, 250, 1000, 3000])
def test_milestone_lines_read_right_for_every_milestone_number(number):
    # {print_number} renders "#N", so "#100 prints in" reads wrong, and a
    # line naming one magnitude ("hundred") lies on #25 or #1000 (#1651).
    corpus = roast.load_corpus()
    pool = "first" if number == 1 else "milestone"
    c = roast.build_context("Widget", print_number=number)
    for _id, text in corpus["milestone"][pool]:
        line = roast.render(text, c)
        if line is None:
            continue
        assert not re.search(r"#\d+ prints\b", line), line
        assert not re.search(r"\b(?:hundred|thousand)", line, re.IGNORECASE), line
