"""#2234: release notices for the Snapmaker U1's Extended Firmware (paxx12).

The feed entry and the builder's reading of paxx12 tags, the default
notice list, the version comparison against what a U1 reports, and the
alerter end to end: one notice for a newer release, none for an equal or
older one, none for a U1 on stock firmware, and never an apply offer.
Offline: GitHub and the printer are scripted.
"""
import asyncio
import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from print_handy import firmware_alerts as fa
from print_handy import firmware_feed, settings
from print_handy.bot import firmware_alert
from print_handy.webui.catalog import field_by_id

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "build_firmware_feed_paxx12", ROOT / "scripts" / "build_firmware_feed.py")
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
REPO = "paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware"
# What a live U1 on a develop build reported (/printer/info software_version).
DEVELOP = "2.1.2-paxx12-develop-258e4ac"


def _release(tag, *, pre=False, when="2026-10-25T14:47:44Z", title=None, assets=()):
    return {"tag_name": tag, "prerelease": pre, "draft": False, "published_at": when,
            "html_url": f"https://github.com/{REPO}/releases/tag/{tag}",
            "name": tag if title is None else title,
            "assets": [{"name": name, "updated_at": at} for name, at in assets]}


ROLLING_ASSETS = (
    ("U1_extended-afc_2.2.0-paxx12-develop-7a94b56_upgrade.bin", "2026-12-17T14:18:17Z"),
    ("U1_extended_2.2.0-paxx12-develop-7a94b56_upgrade.bin", "2026-12-17T14:17:55Z"),
)


# The shape of upstream's release list on 2026-12-20, newest first.
UPSTREAM = [
    _release("rolling", pre=True, when="2026-09-09T16:46:25Z",
             title="Rolling: v2.2.0-paxx12-develop-7a94b56", assets=ROLLING_ASSETS),
    _release("v2.1.2-paxx12-25", pre=True, when="2026-12-14T20:39:20Z"),
    _release("v2.0.0-paxx12-24", when="2026-10-25T14:47:44Z"),
    _release("v2.0.0-paxx12-23", pre=True, when="2026-10-19T09:16:47Z"),
    _release("v1.6.0-paxx12-22", when="2026-09-07T19:31:04Z"),
]


class FakeGitHub:
    def __init__(self, releases):
        self.releases = releases

    def request(self, method, path, payload=None):
        assert method == "GET" and payload is None
        return self.releases.get("/".join(path.split("/")[2:4]))


def _shipped():
    sources = build.parse_sources((ROOT / build.SOURCES_FILE).read_text(encoding="utf-8"))
    return next(s for s in sources if s["id"] == "paxx12")


def _built(releases=UPSTREAM):
    feed = build.build_feed([_shipped()], {}, FakeGitHub({REPO: releases}),
                            now=NOW, log=lambda _m: None)
    return firmware_feed.parse(feed)


# ---------------------------------------------------------------- the feed entry

def test_feed_entry_follows_the_paxx12_repository_for_the_u1():
    source = _shipped()
    assert source["repo"] == REPO
    assert source["kind"] == "firmware" and source["feed"] == "releases"
    assert source["scheme"] == "paxx12" and source["channel"] == "stable"
    assert source["models"] == ["snapmaker.u1"]
    # The notice says how to update with the project's own procedure, linked,
    # and that Print Handy never installs it.
    assert "https://snapmakeru1-extended-firmware.pages.dev/install" in source["update"]
    assert "never installs" in source["update"]
    [row] = _built().for_model("snapmaker.u1")
    assert row.id == "paxx12"


def test_builder_reads_paxx12_tags_and_skips_the_rolling_build():
    [row] = _built().firmware
    assert row.latest.version == "2.0.0-paxx12-24"
    assert row.latest_stable.version == "2.0.0-paxx12-24"
    assert row.latest_prerelease.version == "2.1.2-paxx12-25"
    # Upstream's testing builds carry no track word: alpha tier.
    assert row.latest_prerelease.track == "alpha"
    key = lambda tag: build.parse_version(tag, "paxx12")[1]  # noqa: E731
    assert key("v2.0.0-paxx12-23") < key("v2.0.0-paxx12-24") < key("v2.1.2-paxx12-25")
    assert build.parse_version("rolling", "paxx12") is None
    # Without the scheme the generic parser cannot read the tag at all.
    assert build.parse_version("v2.1.2-paxx12-25") is None


def test_builder_records_the_rolling_develop_build_as_its_own_field():
    [row] = _built().firmware
    # From the release title; dated by the newest file, not the first build.
    assert row.latest_develop.version == "2.2.0-paxx12-develop-7a94b56"
    assert row.latest_develop.tag == "rolling"
    assert row.latest_develop.published_at == "2026-12-17T14:18:17Z"
    assert row.latest_develop.url == f"https://github.com/{REPO}/releases/tag/rolling"
    # A title without the build falls back to the file names.
    untitled = [_release("rolling", pre=True, title="Rolling", assets=ROLLING_ASSETS),
                *UPSTREAM[1:]]
    assert _built(untitled).firmware[0].latest_develop.version == \
        "2.2.0-paxx12-develop-7a94b56"
    # No rolling release: the key is published empty.
    assert _built(UPSTREAM[1:]).firmware[0].latest_develop is None
    # Every other line keeps exactly its old keys (test_firmware_feed pins
    # them); an older reader ignores the new one.
    other = build.build_feed([{**_shipped(), "id": "x", "scheme": None}], {},
                             FakeGitHub({REPO: [_release("v1.0.0")]}), now=NOW,
                             log=lambda _m: None)
    assert "latest_develop" not in other["firmware"][0]


@pytest.mark.parametrize("extra, problem", [
    ("scheme='nope'\n", "scheme must be one of"),
    ("scheme='paxx12'\ntag_prefix='x/'\n", "no tag_prefix"),
])
def test_scheme_sources_fail_closed(extra, problem):
    text = ("[[firmware]]\nid='a'\nkind='firmware'\nname='n'\nrepo='o/r'\nfeed='releases'\n"
            "channel='stable'\nupdate='u'\n" + extra)
    with pytest.raises(build.FeedError, match=problem):
        build.parse_sources(text)


def test_default_notice_list_includes_paxx12():
    assert "paxx12" in settings.FIRMWARE_NOTICE_DEFAULT
    assert "paxx12" in firmware_alert.notice_firmwares({})
    assert "paxx12" in field_by_id("firmware.notice_firmwares").choices
    # An explicit list is the owner's: without paxx12 there is no U1 notice.
    assert "paxx12" not in firmware_alert.notice_firmwares(
        {"firmware": {"notice_firmwares": ["zmod"]}})


# ---------------------------------------------------------------- versions

def test_paxx12_version_parsing():
    assert fa.paxx12_version(DEVELOP) == ((2, 1, 2, 0), None)
    assert fa.paxx12_version("2.1.2-paxx12-25") == ((2, 1, 2, 0), 25)
    assert fa.paxx12_version("v2.0.0-paxx12-24") == ((2, 0, 0, 0), 24)
    # git describe of a release build with commits on top
    assert fa.paxx12_version("0.9.0-paxx12-1-gabcdef0") == ((0, 9, 0, 0), 1)
    # Snapmaker's stock firmware is not paxx12.
    assert fa.paxx12_version("2.1.2") is None
    assert fa.paxx12_version("") is None and fa.paxx12_version(None) is None


@pytest.mark.parametrize("release, installed, newer", [
    # A develop build of 2.1.2 is not told about a 2.1.2 release: it may be ahead.
    ("2.1.2-paxx12-25", DEVELOP, False),
    ("2.0.0-paxx12-24", DEVELOP, False),
    ("2.2.0-paxx12-26", DEVELOP, True),
    ("2.1.2-paxx12-25", "2.0.0-paxx12-24", True),
    ("2.0.0-paxx12-24", "2.0.0-paxx12-23", True),
    ("2.1.2-paxx12-25", "2.1.2-paxx12-25", False),
    ("2.0.0-paxx12-24", "2.1.2-paxx12-25", False),
    ("2.1.2-paxx12-25", "2.1.2", False),
])
def test_paxx12_is_newer(release, installed, newer):
    assert fa.paxx12_is_newer(release, installed) is newer


def test_installed_version_comes_from_printer_info():
    calls = []

    def transport(method, path):
        calls.append((method, path))
        return {"result": {"software_version": DEVELOP, "hostname": "u1"}}

    assert fa.installed_versions(transport) == {"paxx12": DEVELOP}
    assert calls == [("GET", "/printer/info")]
    assert fa.installed_versions(lambda m, p: {"result": {"software_version": "2.1.2"}}) == {}
    assert fa.installed_versions(lambda m, p: {"result": {}}) == {}


# ---------------------------------------------------------------- notices

def _feed(stable="2.2.0-paxx12-26", pre=None, develop=None):
    entry = {"id": "paxx12", "kind": "firmware", "name": "Snapmaker U1 Extended Firmware (paxx12)",
             "repo": REPO, "channel": "stable", "models": ["snapmaker.u1"],
             "update": _shipped()["update"],
             "latest": {"version": stable, "published_at": "2026-12-30T00:00:00Z",
                        "url": f"https://github.com/{REPO}/releases/tag/v{stable}"},
             "latest_stable": {"version": stable, "published_at": "2026-12-30T00:00:00Z"}}
    if pre:
        entry["latest_prerelease"] = {"version": pre, "published_at": "2027-01-05T00:00:00Z",
                                      "url": f"https://github.com/{REPO}/releases/tag/v{pre}",
                                      "track": "alpha"}
    if develop:
        entry["latest_develop"] = {"version": develop, "tag": "rolling",
                                   "published_at": "2027-01-06T00:00:00Z",
                                   "url": f"https://github.com/{REPO}/releases/tag/rolling"}
    return firmware_feed.parse({"schema": 1, "firmware": [entry]})


def test_a_newer_release_is_one_notice_even_at_first_sight():
    rows = _feed().for_model("snapmaker.u1")
    [notice], seen = fa.feed_notices(rows, {}, installed={"paxx12": DEVELOP})
    assert notice.version == "2.2.0-paxx12-26" and notice.installed == DEVELOP
    assert seen["paxx12"]["version"] == "2.2.0-paxx12-26"
    # Once per version.
    assert fa.feed_notices(rows, {fa.FEED_SEEN: seen}, installed={"paxx12": DEVELOP})[0] == []


def test_an_equal_or_older_release_and_an_unread_printer_get_none():
    rows = _feed("2.1.2-paxx12-25").for_model("snapmaker.u1")
    for installed in ("2.1.2-paxx12-25", "2.2.0-paxx12-26", DEVELOP):
        notices, _seen = fa.feed_notices(rows, {}, installed={"paxx12": installed})
        assert notices == [], installed
    # Stock firmware, or a printer that was not read: nothing sent, nothing recorded.
    assert fa.feed_notices(rows, {}, installed={}) == ([], {})


def test_a_testing_prerelease_needs_an_alpha_subscription():
    rows = _feed("2.0.0-paxx12-24", pre="2.1.2-paxx12-25").for_model("snapmaker.u1")
    state = {fa.FEED_SEEN: {"paxx12": {"version": "2.0.0-paxx12-24",
                                       "published_at": "2026-12-30T00:00:00Z"}}}
    installed = {"paxx12": "2.0.0-paxx12-24"}
    assert fa.feed_notices(rows, state, installed=installed)[0] == []
    [notice], _ = fa.feed_notices(rows, state, installed=installed, channel="alpha")
    assert notice.version == "2.1.2-paxx12-25" and notice.track == "alpha"


# ---------------------------------------------------------------- the alerter, end to end

class _Adapter:
    supports_buttons = True

    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, **extra):
        self.sent.append((chat_id, content, extra))
        return SimpleNamespace(success=True)


def _alerter(tmp_path, monkeypatch, feed, software_version):
    cfg = {"firmware": {"update_alerts": True},
           "printers": [{"id": "u1", "model": "snapmaker.u1", "name": "Studio U1"}]}
    monkeypatch.setattr(firmware_alert.settings, "printers", lambda c: c["printers"])
    monkeypatch.setattr(firmware_alert.settings, "printer_state_dir",
                        lambda pid, c: tmp_path / pid)
    monkeypatch.setattr(firmware_alert.routing, "chat_for_printer", lambda *a: "chat-1")
    monkeypatch.setattr(firmware_alert.routing, "printer_name", lambda c, pid: "Studio U1")
    monkeypatch.setattr(firmware_alert, "_delivered", lambda result: bool(result.success))
    core = SimpleNamespace(cfg=cfg, adapter=_Adapter(), platform_name="discord",
                           chat_id="chat-1", gateway=None)
    reads = []

    def transport(method, path, body=None, timeout=None):
        reads.append((method, path))
        assert method == "GET", "a notice never writes to the printer"
        return {"result": {"software_version": software_version}}

    clock = [1_800_000_000.0]
    alerter = firmware_alert.FirmwareAlerter(
        core, feed=lambda: feed, clock=lambda: clock[0], transport_for=lambda pid: transport)
    return alerter, core, clock, reads


def _run(alerter, clock):
    async def flow():
        assert alerter.tick_feed() == []
        clock[0] += 3 * 86400
        return [await task for task in alerter.tick_feed()]

    return asyncio.run(flow())


def test_u1_gets_exactly_one_notice_and_no_apply_offer(tmp_path, monkeypatch):
    alerter, core, clock, reads = _alerter(tmp_path, monkeypatch, _feed(), DEVELOP)
    [[notice]] = _run(alerter, clock)
    assert notice.firmware_id == "paxx12" and notice.version == "2.2.0-paxx12-26"
    [(chat, text, extra)] = core.adapter.sent
    assert chat == "chat-1" and extra == {}          # plain text, no buttons
    assert text.startswith("**New Snapmaker U1 Extended Firmware (paxx12) release "
                           "for Studio U1:** 2.2.0-paxx12-26.")
    assert f"This printer runs {DEVELOP}." in text
    assert "https://snapmakeru1-extended-firmware.pages.dev/install" in text
    assert reads == [("GET", "/printer/info")]
    # The U1 is not apply-eligible: the update-alert half never checks it.
    assert firmware_alert.alert_printers(core.cfg) == []
    assert alerter.tick() == []
    # The next check stays quiet.

    async def again():
        clock[0] += 3 * 86400
        return [await task for task in alerter.tick_feed()]

    assert asyncio.run(again()) == [[]]
    assert len(core.adapter.sent) == 1


@pytest.mark.parametrize("software_version", ["2.2.0-paxx12-26", "2.3.0-paxx12-30", "2.1.2"])
def test_u1_on_the_newest_an_older_feed_or_stock_firmware_gets_none(
        tmp_path, monkeypatch, software_version):
    alerter, core, clock, _reads = _alerter(tmp_path, monkeypatch, _feed(), software_version)
    assert _run(alerter, clock) == [[]]
    assert core.adapter.sent == []


# ---------------------------------------------------------------- develop builds

def test_develop_install_and_a_newer_rolling_commit_get_one_develop_notice(tmp_path, monkeypatch):
    # The stable release is on the same stock version (not news for a develop
    # build); the rolling build is a different commit: exactly one notice.
    feed = _feed("2.1.2-paxx12-25", develop="2.1.2-paxx12-develop-7a94b56")
    alerter, core, clock, _reads = _alerter(tmp_path, monkeypatch, feed, DEVELOP)
    [[notice]] = _run(alerter, clock)
    assert notice.develop and notice.seen_key == "paxx12:develop"
    assert notice.version == "2.1.2-paxx12-develop-7a94b56"
    [(_chat, text, extra)] = core.adapter.sent
    assert extra == {}
    assert text.startswith("**New Snapmaker U1 Extended Firmware (paxx12) develop build "
                           "for Studio U1:** 2.1.2-paxx12-develop-7a94b56.")
    assert "untested preview" in text and f"This printer runs {DEVELOP}." in text

    async def again():
        clock[0] += 3 * 86400
        return [await task for task in alerter.tick_feed()]

    # The same build is announced once.
    assert asyncio.run(again()) == [[]] and len(core.adapter.sent) == 1


def test_a_higher_stock_version_develop_build_is_news_and_its_successor_too():
    rows = _feed("2.1.2-paxx12-25", develop="2.2.0-paxx12-develop-7a94b56").for_model(
        "snapmaker.u1")
    [notice], seen = fa.feed_notices(rows, {}, installed={"paxx12": DEVELOP})
    assert notice.develop and seen["paxx12:develop"]["version"] == notice.version
    later = _feed("2.1.2-paxx12-25", develop="2.2.0-paxx12-develop-0123abc").for_model(
        "snapmaker.u1")
    [after], _ = fa.feed_notices(later, {fa.FEED_SEEN: seen}, installed={"paxx12": DEVELOP})
    assert after.version == "2.2.0-paxx12-develop-0123abc"


def test_the_installed_develop_commit_gets_no_develop_notice():
    rows = _feed("2.1.2-paxx12-25", develop="2.1.2-paxx12-develop-258e4ac").for_model(
        "snapmaker.u1")
    assert fa.feed_notices(rows, {}, installed={"paxx12": DEVELOP})[0] == []
    # An older stock version is not news either.
    older = _feed("2.0.0-paxx12-24", develop="2.0.0-paxx12-develop-7a94b56").for_model(
        "snapmaker.u1")
    assert fa.feed_notices(older, {}, installed={"paxx12": DEVELOP})[0] == []


@pytest.mark.parametrize("installed", ["2.0.0-paxx12-24", "2.1.2-paxx12-25"])
def test_a_release_install_never_gets_a_develop_notice(installed):
    rows = _feed("2.0.0-paxx12-24", develop="2.2.0-paxx12-develop-7a94b56").for_model(
        "snapmaker.u1")
    notices, seen = fa.feed_notices(rows, {}, installed={"paxx12": installed},
                                    channel="alpha")
    assert notices == [] and "paxx12:develop" not in seen


@pytest.mark.parametrize("build, installed, new", [
    ("2.2.0-paxx12-develop-7a94b56", DEVELOP, True),
    ("2.1.2-paxx12-develop-7a94b56", DEVELOP, True),
    ("2.1.2-paxx12-develop-258e4ac", DEVELOP, False),
    ("2.1.2-paxx12-develop-258e4acd1f", DEVELOP, False),   # same commit, longer hash
    ("2.0.0-paxx12-develop-7a94b56", DEVELOP, False),
    ("2.2.0-paxx12-develop-7a94b56", "2.1.2-paxx12-25", False),
    ("2.2.0-paxx12-26", DEVELOP, False),
])
def test_paxx12_develop_is_new(build, installed, new):
    assert fa.paxx12_develop_is_new(build, installed) is new


def test_a_release_held_back_as_not_newer_is_noticed_after_a_reflash_to_older():
    # Review of #2247: a release not noticed because the printer already ran it is not
    # recorded, so the same printer reflashed to an older build is still told about it.
    rows = _feed("2.2.0-paxx12-26").for_model("snapmaker.u1")
    notices, seen = fa.feed_notices(rows, {}, installed={"paxx12": "2.2.0-paxx12-26"})
    assert notices == [] and "paxx12" not in seen
    [notice], seen = fa.feed_notices(rows, {fa.FEED_SEEN: seen}, installed={"paxx12": "2.1.2-paxx12-25"})
    assert notice.version == "2.2.0-paxx12-26" and seen["paxx12"]["version"] == "2.2.0-paxx12-26"


def test_a_later_paxx12_build_on_the_same_stock_version_is_news_by_build_number():
    # Review of #2247: same-stock builds are ordered by build number, not by publish date.
    from types import SimpleNamespace as R
    seen = {"version": "2.0.0-paxx12-24", "published_at": "2027-02-01T00:00:00Z"}
    assert fa._is_newer(R(version="2.0.0-paxx12-25", published_at="2027-01-01T00:00:00Z"), seen)
    assert not fa._is_newer(R(version="2.0.0-paxx12-23", published_at="2027-03-01T00:00:00Z"), seen)
    rows = _feed("2.0.0-paxx12-25").for_model("snapmaker.u1")
    [notice], _seen = fa.feed_notices(rows, {fa.FEED_SEEN: {"paxx12": seen}},
                                      installed={"paxx12": "2.0.0-paxx12-24"})
    assert notice.version == "2.0.0-paxx12-25"
