"""#1473: the Discord batch color question.

One message carries one select menu per color group, five rows to a
message; the next groups spill to a second message. A message stays live
until every select on it is answered, and only then is it edited to show
the picks. Each select resolves its own registry prompt with the chosen
label, which is what the waiting intake collects.
"""
import asyncio
from types import SimpleNamespace as S

from print_handy.bot.adapter import StandaloneAdapter
from print_handy.core import prompts

CHAT = "123456789012345678"


def run(coro):
    return asyncio.run(coro)


class _Message:
    def __init__(self, channel, mid):
        self.channel = channel
        self.id = mid
        self.edits = []

    async def edit(self, content=None, view=None, **_kw):
        self.edits.append({"content": content, "view": view})
        return self


class _Channel:
    id = int(CHAT)

    def __init__(self):
        self.sent = []
        self._next = 1000

    async def send(self, content=None, view=None, **_kw):
        self._next += 1
        message = _Message(self, self._next)
        self.sent.append({"content": content, "view": view, "message": message})
        return message


class _Client:
    def __init__(self, channel):
        self.channel = channel

    def get_channel(self, _chat_id):
        return self.channel


class _Response:
    def __init__(self, interaction):
        self.interaction = interaction

    async def defer(self):
        self.interaction.deferred = True

    async def send_message(self, content, ephemeral=False):
        self.interaction.replies.append(content)


class _Interaction:
    def __init__(self, custom_id, value):
        self.data = {"custom_id": custom_id, "values": [value]}
        self.user = S(id="1", display_name="Op")
        self.channel_id = int(CHAT)
        self.message = None
        self.deferred = False
        self.replies = []
        self.edited = []
        self.response = _Response(self)
        self.followup = S(send=self._followup)

    async def _followup(self, content, ephemeral=False):
        self.replies.append(content)

    async def edit_original_response(self, content=None, view=None, **_kw):
        self.edited.append({"content": content, "view": view})


def _groups(count):
    groups = []
    for i in range(count):
        cid = f"batchcid{i:02d}00000000000000000000"[:32]
        labels = ["Black PLA+", "Bronze PLA+"]
        prompts.register(cid, "batch-test", "Choose colors", labels)
        groups.append({"label": f"Part group {i + 1}", "choices": labels, "clarify_id": cid})
    return groups


def test_color_question_and_answer_buttons_show_square_and_keep_hex():
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        question = "Choose one color: Blue (`#008BDA`)"
        labels = ["Blue (`#008BDA`)", "Black (`#000000`)"]
        result = await adapter.send_clarify(CHAT, question, labels, "color-test", "flow")
        assert result.success
        entry = channel.sent[-1]
        assert "one color: 🟦 Blue (`#008BDA`)" in entry["content"]
        assert [str(item.emoji) for item in entry["view"].children] == ["🟦", "⬛"]
        assert "#008BDA" in entry["view"].children[0].label
        assert "#000000" in entry["view"].children[1].label
    run(flow())


def test_phone_friendly_intake_labels_keep_spool_identity_and_use_two_button_rows():
    """#2199: spool buttons lead with color and material; short ones pair up, a long one has its row."""
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        labels = [
            "Olive Green, PLA · #21 · 800 g left",
            "Rose Red Blue Green, Silk PLA · #22 · 600 g left",
            "Black PLA · #23 · grams unknown",
            "Coffee, PLA+ · #24 · 500 g left",
        ]
        cid = "spoolmobile" + "0" * 21
        prompts.register(cid, "flow", "Choose a spool for this color", labels)
        result = await adapter.send_clarify(CHAT, "Choose a spool for this color", labels, cid, "flow")
        assert result.success
        buttons = channel.sent[-1]["view"].children
        assert [button.label for button in buttons] == [
            "Olive Green PLA", "Rose Red Blue Green Silk PLA", "Black PLA", "Coffee PLA+",
        ]
        assert [button.row for button in buttons] == [0, 1, 2, 2]
        assert adapter._prompts[cid]["choices"] == labels
    run(flow())


def test_spools_that_read_alike_keep_their_numbers():
    """Two spools of one color and material must not look like the same button (#2199 review)."""
    from print_handy.bot.adapter import _phone_button_labels

    assert _phone_button_labels([
        "Olive Green, PLA · #21 · 800 g left",
        "Olive Green, PLA · #22 · 600 g left",
        "Matte White · PLA+ · #23 · 1000 g left",
    ]) == ["Olive Green PLA #21", "Olive Green PLA #22", "Matte White PLA+"]
    # A plain choice with the same words as a spool's short label: the spool keeps its number.
    assert _phone_button_labels(["Black PLA · #23 · grams unknown", "Black PLA"]) == ["Black PLA #23", "Black PLA"]


def _render(question, labels, cid):
    """The Discord rows ``send_clarify`` posts: [[(button text, style), ...], ...], and its adapter."""
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        prompts.register(cid, "flow", question, labels)
        result = await adapter.send_clarify(CHAT, question, labels, cid, "flow")
        assert result.success
        rows = channel.sent[-1]["view"].to_components()
        return [[(b["label"], int(b["style"])) for b in row["components"]] for row in rows], adapter
    return run(flow())


BLUE, GRAY = 1, 2


def test_color_plan_buttons_sit_in_even_rows_with_one_blue_button():
    """The reported screen (2026-12-30): four buttons, each on a line of its own, three of them blue."""
    choices = ["Choose colors (all 5 smalls share one color)", "One color for everything",
               "Choose every part individually", "Cancel"]
    rows, adapter = _render("Choose colors for these parts or one color for everything?", choices, "plan-rows")
    assert rows == [[("Choose colors", BLUE), ("One color for all", GRAY)],
                    [("Pick part by part", GRAY), ("Cancel", GRAY)]]
    assert adapter._prompts["plan-rows"]["choices"] == choices  # a press still means the whole choice


def test_ready_buttons_fit_a_phone_row_and_lead_with_the_recommended_one():
    rows, _ = _render("Ready to slice", ["Slice and print now", "Slice and Download", "Scale the model",
                                         "Cancel print request"], "ready-rows")
    assert rows == [[("Print now", BLUE), ("Slice and Download", GRAY)],
                    [("Scale the model", GRAY), ("Cancel print", GRAY)]]
    rows, _ = _render("Ready to slice", ["Slice and print without supports",
                                         "Slice and print with supports (not recommended)",
                                         "Slice and Download", "Scale the model", "Cancel print request"], "ready-sup")
    assert rows[0] == [("Print without supports", BLUE)]
    assert rows[1] == [("Print with supports (not recommended)", GRAY)]


def test_no_button_is_blue_when_the_choices_are_equals_or_the_first_takes_a_risk():
    spools = ["Black, PLA · #23 · 800 g left", "Coffee, PLA+ · #24 · 500 g left", "Cancel"]
    for question, choices in (("Choose a spool for this color", spools),
                              ("Is the bed clear?", ["Print it as-is (yolo)", "Cancel"]),
                              ("The gap is too small", ["Slice anyway (accept the risk)", "Reorient", "Cancel"]),
                              ("Cancel this print?", ["Keep printing", "Stop"])):
        rows, _ = _render(question, choices, f"equals-{len(question)}")
        assert {style for row in rows for _label, style in row} == {GRAY}, question


def test_every_discord_row_stays_inside_the_phone_width():
    """No row may hold more than a phone shows whole, unless one long label has the row to itself (#2199)."""
    from print_handy.bot import adapter as discord_adapter

    for labels in (["1 copy", "2 copies", "3 copies", "4 copies", "Other", "Cancel"],
                   ["Yes, print it", "No, cancel"],
                   ["Olive Green PLA", "Matte White PLA+", "Black PLA", "Coffee PLA+", "Cancel"],
                   ["x" * 60, "short", "y" * 40, "Cancel"]):
        for emojis in (None, ["🟩"] * len(labels)):
            rows = discord_adapter._discord_rows(labels, emojis)
            assert rows == sorted(rows) and max(rows) < discord_adapter.DISCORD_ROWS
            for row in set(rows):
                held = [label for label, at in zip(labels, rows, strict=True) if at == row]
                each = discord_adapter._BUTTON_PADDING + (discord_adapter._EMOJI_WIDTH if emojis else 0)
                assert len(held) == 1 or (sum(map(len, held)) + each * len(held) <= discord_adapter.PHONE_ROW_WIDTH
                                          and len(held) <= 5)


def test_a_short_button_text_typed_as_an_answer_picks_its_choice():
    from print_handy.core.button_labels import short_label
    from print_handy.core.link_intake import _typed_choice

    choices = ["Choose colors (all 5 smalls share one color)", "One color for everything",
               "Choose every part individually"]
    assert [_typed_choice(short_label(choice), choices) for choice in choices] == [0, 1, 2]
    assert _typed_choice("one color  FOR ALL", choices) == 1
    # Two choices that read alike are never guessed between.
    assert _typed_choice("Choose colors", [choices[0], "Choose colors for these parts"]) is None


def test_long_choices_without_a_short_form_stay_whole_on_their_own_rows():
    """Labels that are not spools are never cut; a long one gets a Discord row of its own."""
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        plan = ["Pause at each color change (swap filament by hand)", "Use these and pick the rest", "Cancel"]
        cases = [
            ("Choose a color plan", plan, [[label] for label in plan]),
        ]
        for i, (question, labels, expected) in enumerate(cases):
            result = await adapter.send_clarify(CHAT, question, labels, f"plan-ready-{i}", "flow")
            assert result.success
            rows = channel.sent[-1]["view"].to_components()
            assert [[button["label"] for button in row["components"]] for row in rows] == expected
    run(flow())


def test_discord_long_choices_that_overflow_rows_use_a_select_and_keep_exact_answers():
    """A large intake picker must not fall back to crowding long buttons together."""
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        cid = "long-picker-overflow"
        question = "Choose a spool for this color"
        labels = [f"Deep Ocean Blue Shade {i}, Silk PLA · #{i} · 800 g left" for i in range(1, 5)]
        labels += ["Black PLA · #5 · 800 g left", "Choose another available spool"]
        prompts.register(cid, "flow", question, labels)
        result = await adapter.send_clarify(CHAT, question, labels, cid, "flow")
        assert result.success
        rows = channel.sent[-1]["view"].to_components()
        assert len(rows) == len(rows[0]["components"]) == 1
        select, = rows[0]["components"]
        assert [option["label"] for option in select["options"]] == [
            *(f"Deep Ocean Blue Shade {i} Silk PLA" for i in range(1, 5)),
            "Black PLA", "Choose another available spool",
        ]
        interaction = _Interaction(select["custom_id"], select["options"][1]["value"])
        assert await adapter.handle_click(interaction) is True
        assert prompts._prompts[cid].answer == labels[1]
        assert interaction.edited[-1]["view"] is None
    run(flow())


def test_discord_short_choices_that_overflow_two_per_row_still_use_buttons():
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        labels = [f"Choice {n}" for n in range(12)]
        result = await adapter.send_clarify(CHAT, "Choose one", labels, "short-picker-overflow", "flow")
        assert result.success
        rows = channel.sent[-1]["view"].to_components()
        assert [button["label"] for row in rows for button in row["components"]] == labels
    run(flow())

def test_six_groups_render_as_two_messages_five_rows_then_one():
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        groups = _groups(6)
        result = await adapter.send_clarify_batch(CHAT, "Choose colors for these parts:",
                                                  groups, "batch-test")
        assert result.success
        views = [entry for entry in channel.sent if entry["view"] is not None]
        assert len(views) == 2
        assert len(views[0]["view"].children) == 5
        assert len(views[1]["view"].children) == 1
        # Answer the second message's only select: it completes at once.
        select = views[1]["view"].children[0]
        interaction = _Interaction(select.custom_id, "Bronze PLA+")
        assert await adapter.handle_click(interaction) is True
        assert prompts._prompts[groups[5]["clarify_id"]].answer == "Bronze PLA+"
        assert len(interaction.edited) == 1
        assert "Part group 6: **Bronze PLA+**" in interaction.edited[0]["content"]
        # The first message stays untouched until all five of its selects answer.
        first_interactions = []
        for child in views[0]["view"].children:
            interaction = _Interaction(child.custom_id, "Black PLA+")
            first_interactions.append(interaction)
            assert await adapter.handle_click(interaction) is True
        assert all(not i.edited for i in first_interactions[:-1])
        final = first_interactions[-1]
        assert len(final.edited) == 1
        for i in range(5):
            cid = groups[i]["clarify_id"]
            assert prompts._prompts[cid].answer == "Black PLA+"
            assert f"Part group {i + 1}: **Black PLA+**" in final.edited[0]["content"]
    run(flow())


def test_batch_preserves_designer_hex_in_numbered_legend_without_extra_prompts():
    from print_handy.core.source_colors import canonical_prompts

    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        groups = _groups(2)
        manifest = {'painted': True, 'parts': [], 'filaments': [
            {'source_extruder': 1, 'color': '#F9E2B7FF', 'material': 'PLA'},
            {'source_extruder': 2, 'color': '#FF000080', 'material': 'PLA'},
        ]}
        for group, row in zip(groups, canonical_prompts(manifest), strict=True):
            group.update(label=row['label'], question=row['question'])
        result = await adapter.send_clarify_batch(CHAT, 'Choose colors:', groups, 'batch-test')
        assert result.success and len(channel.sent) == 1
        entry, = channel.sent
        assert 'Light Cream (`#F9E2B7FF`)' in entry['content']
        assert 'Red, 50% opacity (`#FF000080`)' in entry['content']
        assert [child.placeholder for child in entry['view'].children] == [
            '1. Painted region 1', '2. Painted region 2']
    run(flow())


def test_batch_prompt_is_not_stripped_while_sibling_selects_are_open():
    async def flow():
        channel = _Channel()
        adapter = StandaloneAdapter(_Client(channel), ["1"])
        groups = _groups(2)
        await adapter.send_clarify_batch(CHAT, "Choose:", groups, "batch-test")
        message = channel.sent[-1]["message"]
        await adapter.close_prompt(groups[0]["clarify_id"], "expired")
        assert message.edits == []  # the other select is still live on this message
        await adapter.close_prompt(groups[1]["clarify_id"], "expired")
        assert len(message.edits) == 1  # last close strips the message
    run(flow())
