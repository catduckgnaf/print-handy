"""Plain-language spool questions read Spoolman off the event loop, once per question.

A fake Spoolman stands in for ``spool_sync.spoolman``. Where a test holds a
request open, the event loop itself has to let it go: a read made on the
loop can never be released and is recorded as expired. Nothing sleeps.
"""
import asyncio
import threading

import pytest

from corpus import fake_discord
from print_handy.bot import natural_language as nl, runtime, web
from print_handy.bot.router import Router
from print_handy.runtime import spool_sync

from . import test_matrix, test_telegram
from .test_web_chat import wait_for

RAW = [
    {"id": 1, "filament": {"name": "Purple", "material": "PLA",
                           "vendor": {"name": "Polymaker"}}, "remaining_weight": 800},
    {"id": 2, "filament": {"name": "Purple", "material": "PLA",
                           "vendor": {"name": "Generic"}}, "remaining_weight": 450},
    {"id": 3, "filament": {"name": "Purple", "material": "PLA",
                           "vendor": {"name": "Generic"}}, "remaining_weight": None},
    {"id": 7, "filament": {"name": "Black", "material": "PLA",
                           "vendor": {"name": "Generic"}}, "remaining_weight": 60,
     "extra": {"ph_slot": "ad5x:2"}},
]
QUESTION = "How much purple PLA do I have?"
UNKNOWN = "\nThat total is incomplete: 1 matching spool(s) have no recorded remaining weight."
ANSWER = "You have 1250 g of purple pla across 3 spool(s)." + UNKNOWN
SHELF = ("#1 Polymaker Purple PLA — 800 g (shelf)\n#2 Generic Purple PLA — 450 g (shelf)\n"
         "#3 Generic Purple PLA — weight unknown (shelf)")


class FakeSpoolman:
    def __init__(self):
        self.threads = []     # the thread each GET ran on
        self.failures = 0     # how many GETs fail before one works
        self.expired = 0      # held GETs the loop never released
        self._held = None

    def hold_first(self):
        """Keep the first GET open until release(); returns an asyncio.Event set when it starts."""
        self._held = (asyncio.get_running_loop(), asyncio.Event(), threading.Event())
        return self._held[1]

    def release(self):
        self._held[2].set()

    def __call__(self, method, path, body=None):
        assert (method, path, body) == ("GET", "/api/v1/spool?allow_archived=false", None)
        self.threads.append(threading.current_thread())
        if self._held and len(self.threads) == 1:
            loop, started, gate = self._held
            loop.call_soon_threadsafe(started.set)
            self.expired += not gate.wait(2)
        if len(self.threads) <= self.failures:
            raise spool_sync.SpoolError("Spoolman is unavailable")
        return RAW


@pytest.fixture
def spoolman(monkeypatch):
    fake = FakeSpoolman()
    monkeypatch.setattr(spool_sync, "spoolman", fake)
    monkeypatch.setattr(spool_sync, "load_state", lambda *a, **k: {})
    nl.CONTEXT.clear()
    yield fake
    nl.CONTEXT.clear()


@pytest.fixture
def bot(cfg, monkeypatch):
    """The BotCore every platform shares, with its replies recorded as (chat, text)."""
    discord = fake_discord.FakeDiscord(auto=False, chat_id=int(cfg["discord"]["chat_id"]),
                                       operator_id=int(cfg["discord"]["allowed_user_ids"]))
    core = runtime.BotCore(discord.client, cfg, router=Router())
    core.replies = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        core.replies.append((chat_id, content))

    monkeypatch.setattr(core.adapter, "send", send)
    return core


def ask(bot, text, chat="1", user="5"):
    return bot.process(runtime.make_event(runtime.make_source(user, chat), text, "9"))


async def started(event):
    await asyncio.wait_for(event.wait(), 10)


def test_another_chat_is_answered_while_spoolman_is_slow(bot, spoolman):
    async def scenario():
        held = spoolman.hold_first()
        question = asyncio.create_task(ask(bot, QUESTION))
        await started(held)
        await ask(bot, "hello there", chat="2")
        spoolman.release()
        await question

    asyncio.run(scenario())
    assert spoolman.expired == 0, "the Spoolman read held the event loop"
    assert [chat for chat, _text in bot.replies] == ["2", "1"]
    assert bot.replies[1] == ("1", ANSWER)


@pytest.mark.parametrize("question, answer", [
    (QUESTION, ANSWER),
    ("How many rolls of black PETG are left?", "You have no black petg spools recorded in Spoolman."),
    ("Show all Polymaker spools", "#1 Polymaker Purple PLA — 800 g (shelf)"),
    ("Which spools are on the shelf?", SHELF + UNKNOWN),
    ("Which spools are nearly empty?", "#7 Generic Black PLA — 60 g (slot 2)"),
    ("Which spools have missing weights?",
     "#3 Generic Purple PLA — weight unknown (shelf)\n"
     "None of the matching spools has a recorded remaining weight, so no total can be given."),
    ("Tell me about spool #7", "Spool #7 — Generic Black PLA — 60 g remaining — loaded in slot 2."),
    ("What is loaded?", "Loaded now:\n- Spool #7 — Generic Black PLA — 60 g remaining — loaded in slot 2."),
    ("How much white PLA is loaded?", "You have no white pla (loaded) spools recorded in Spoolman."),
    ("Do I have enough purple PLA for 200g?",
     "The known total is 1250 g against a 200.0 g slice, but some matching spools have unknown weights, "
     "so the total is incomplete."),
])
def test_one_question_reads_the_spool_list_once(bot, spoolman, question, answer):
    asyncio.run(ask(bot, question))
    assert bot.replies == [("1", answer)]  # the wording from before the change
    assert len(spoolman.threads) == 1


def test_a_failed_first_read_is_tried_again_for_the_answer(bot, spoolman):
    spoolman.failures = 1
    asyncio.run(ask(bot, QUESTION))
    assert bot.replies == [("1", ANSWER)]
    assert len(spoolman.threads) == 2


def test_an_outage_still_says_unavailable(bot, spoolman):
    spoolman.failures = 2
    asyncio.run(ask(bot, QUESTION))
    assert bot.replies == [("1", "Spoolman is unavailable right now, so I can't give you a verified "
                                 "inventory number.")]
    assert threading.main_thread() not in spoolman.threads


def test_one_chat_is_answered_in_order_and_a_followup_waits_for_its_question(bot, spoolman):
    async def scenario():
        held = spoolman.hold_first()
        first = asyncio.create_task(ask(bot, QUESTION))
        await started(held)
        followup = asyncio.create_task(ask(bot, "Only Polymaker"))
        plain = asyncio.create_task(ask(bot, "hello there"))
        # A whole question from another chat is time enough to overtake.
        await ask(bot, "Tell me about spool #7", chat="2")
        spoolman.release()
        await asyncio.gather(first, followup, plain)

    asyncio.run(scenario())
    assert spoolman.expired == 0, "the Spoolman read held the event loop"
    assert [chat for chat, _text in bot.replies] == ["2", "1", "1", "1"]
    assert [text for _chat, text in bot.replies[1:]] == [
        ANSWER, "You have 800 g of polymaker purple pla across 1 spool(s).", bot.unmatched]


def test_a_cancelled_question_gives_up_its_chats_turn(bot, spoolman):
    async def scenario():
        held = spoolman.hold_first()
        first = asyncio.create_task(ask(bot, QUESTION))
        await started(held)
        second = asyncio.create_task(ask(bot, "Tell me about spool #7"))
        first.cancel()
        spoolman.release()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, 10)

    asyncio.run(scenario())
    assert spoolman.expired == 0, "the Spoolman read held the event loop"
    assert [text for _chat, text in bot.replies] == [
        "Spool #7 — Generic Black PLA — 60 g remaining — loaded in slot 2."]


def test_a_cancelled_question_keeps_its_chats_turn_until_its_read_has_ended(bot, spoolman):
    async def scenario():
        held = spoolman.hold_first()
        first = asyncio.create_task(ask(bot, QUESTION))
        await started(held)
        second = asyncio.create_task(ask(bot, "Tell me about spool #7"))
        first.cancel()
        # A whole question from another chat is time enough for the second one to start.
        await ask(bot, "Tell me about spool #7", chat="2")
        first.cancel()  # a second Stop does not cut the wait short either
        await ask(bot, "Tell me about spool #7", chat="3")
        assert not first.done(), "the cancelled question let go while its read was still running"
        assert len(spoolman.threads) == 3, "the next question in the chat started before that read ended"
        spoolman.release()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, 10)

    asyncio.run(scenario())
    assert spoolman.expired == 0, "the Spoolman read held the event loop"
    assert [chat for chat, _text in bot.replies] == ["2", "3", "1"]


# ---------------------------------------------------------------- each platform's own way in

def test_discord_reads_off_the_loop(cfg, spoolman):
    discord = fake_discord.FakeDiscord(auto=False, chat_id=int(cfg["discord"]["chat_id"]),
                                       operator_id=int(cfg["discord"]["allowed_user_ids"]))
    asyncio.run(runtime.BotCore(discord.client, cfg).handle_message(discord.message(QUESTION)))
    assert discord.sent == [ANSWER]
    assert threading.main_thread() not in spoolman.threads


def test_telegram_reads_off_the_loop(tmp_path, spoolman):
    stub = test_telegram.BotApiStub()
    client, _core = test_telegram.make_core(test_telegram.cfg.__wrapped__(tmp_path), stub)
    asyncio.run(client.handle_update({"update_id": 1, "message": {
        "message_id": 42, "from": {"id": int(test_telegram.USER), "is_bot": False},
        "chat": {"id": int(test_telegram.CHAT)}, "text": QUESTION}}))
    assert len(stub.payloads("sendMessage")) == 1
    assert "1250 g" in stub.payloads("sendMessage")[0]["text"]
    assert threading.main_thread() not in spoolman.threads


def test_matrix_reads_off_the_loop(tmp_path, spoolman):
    stub = test_matrix.HomeserverStub()
    client, _core = test_matrix.make_core(test_matrix.cfg.__wrapped__(tmp_path), stub, tmp_path)
    asyncio.run(client.handle_event(test_matrix.text_event(QUESTION), test_matrix.ROOM))
    assert len(stub.sent_bodies()) == 1 and "1250 g" in stub.sent_bodies()[0]
    assert threading.main_thread() not in spoolman.threads


def test_web_chat_reads_off_its_loop(cfg, spoolman):
    service = web.WebChatService(cfg)
    assert service.submit(QUESTION) is True
    assert wait_for(service, "message", "1250 g")["content"] == ANSWER
    assert spoolman.threads and "webui-chat" not in {thread.name for thread in spoolman.threads}
