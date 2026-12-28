"""What people see before the answer: a 👀 and "typing" that never get in its way, one line when it's slow, and no "saved" about something that wasn't."""
import json
import time
from datetime import timedelta

import pytest

from orbit import agent, store
from tests.test_loop import T0, World, at, aws, reply, text, tool  # noqa: F401  aws is the fixture every test runs in

EYES = [{"type": "emoji", "emoji": "👀"}]


class Bot:
    """The Lambdas with a pretend Telegram, for one owner whose chat is 5."""

    def __init__(self, lambdas, monkeypatch):
        self.aws, self.asked, self.queue, self.down = lambdas, [], [], set()  # asked: what Telegram was asked to do, in order; down: what fails there
        monkeypatch.setattr(lambdas, "tg", self.tg)
        monkeypatch.setattr(lambdas, "enqueue", self.queue.append)
        monkeypatch.setattr(lambdas, "BURST", 0)
        monkeypatch.setattr(lambdas, "TYPING", 0.01)
        self.think = lambda model: monkeypatch.setattr(lambdas.DEPS, "model", model)
        self.think(lambda **_: reply(text("on the 5th")))

    def tg(self, method, timeout=15, **p):
        self.asked.append((method, p, timeout))
        if method in self.down:
            raise TimeoutError
        return {"message_id": 7}

    def says(self, t, n=1):
        return self.aws.webhook({"headers": {"x-telegram-bot-api-secret-token": "x"}, "body": json.dumps(
            {"update_id": n, "message": {"message_id": 100 + n, "chat": {"id": 5, "type": "private"}, "text": t}})}, None)

    def work(self, ev, tries=1):
        self.aws.worker({"Records": [{"body": json.dumps(ev), "attributes": {"ApproximateReceiveCount": str(tries)}}]}, None)

    def texts(self):
        return [p["text"] for m, p, _ in self.asked if m == "sendMessage"]

    def eyes(self):
        return [(p["message_id"], p["reaction"]) for m, p, _ in self.asked if m == "setMessageReaction"]

    def typed(self):
        return sum(m == "sendChatAction" for m, *_ in self.asked)


@pytest.fixture
def bot(aws, monkeypatch):  # noqa: F811
    for k in ("MONID_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_PAIR_CODE", "SARVAM_API_KEY", "PUBLIC_URL", "ADMIN_KEY",
              "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "SARVAM_CALLS", "SARVAM_CALLS_KEY"):
        monkeypatch.setenv(k, "x")
    from orbit import aws as lambdas
    store.table().put_item(Item={**lambdas.OWNER, "uid": "5"})
    return Bot(lambdas, monkeypatch)


def until(true):
    """Wait for the other thread, and not for a fixed time: this may run on a slow computer."""
    end = time.monotonic() + 20
    while not true() and time.monotonic() < end:
        time.sleep(0.005)
    return true()


def test_eyes_go_on_at_once_and_come_off_with_the_answer(bot):
    assert bot.says("when's rent due")["statusCode"] == 200
    assert bot.eyes() == [(101, EYES)] and all(t < 5 for *_, t in bot.asked)
    bot.work(bot.queue[0])
    assert bot.texts() == ["on the 5th"] and bot.eyes() == [(101, EYES), (101, [])]
    assert [m["text"] for m in store.recent_messages("5")] == ["when's rent due", "on the 5th"]  # nothing about it is in the chat's history


def test_eyes_that_fail_change_nothing(bot):
    bot.down = {"setMessageReaction", "sendChatAction"}
    assert bot.says("when's rent due")["statusCode"] == 200 and len(bot.queue) == 1
    bot.work(bot.queue[0])
    assert bot.texts() == ["on the 5th"]


def test_eyes_come_off_the_first_text_of_a_burst_and_after_a_crash(bot, monkeypatch):
    bot.says("kal 9 baje", 1), bot.says("dentist", 2)
    bot.work(bot.queue[0])
    assert bot.texts() == [] and bot.eyes()[-1] == (101, [])
    monkeypatch.setattr(bot.aws.agent, "handle", lambda deps, ev: 1 / 0)
    with pytest.raises(ZeroDivisionError):  # the queue tries it again
        bot.work(bot.queue[1])
    assert bot.eyes()[-1] == (102, [])


@pytest.mark.parametrize("theirs, line", [("find me a flat", "still on it, taking a bit longer"), ("mujhe flat dhund do", "abhi dekh raha hun, thoda time lagega")])
def test_a_slow_turn_says_so_once_and_before_the_answer(bot, monkeypatch, theirs, line):
    monkeypatch.setattr(bot.aws, "SLOW", 0.05)

    def slow(**_):
        assert until(lambda: line in bot.texts())
        n = bot.typed()
        assert until(lambda: bot.typed() > n + 3)  # typing goes on, and the line doesn't come again
        return reply(text("found one"))
    bot.think(slow)
    bot.says(theirs)
    bot.work(bot.queue[0])
    n = len(bot.asked)
    time.sleep(0.1)
    assert bot.texts() == [line, "found one"] and len(bot.asked) == n  # and nothing at all once it's over
    assert line not in [m["text"] for m in store.recent_messages("5")]
    sent = next(i for i, (m, p, _) in enumerate(bot.asked) if p.get("text") == "found one")
    assert "sendChatAction" not in [m for m, *_ in bot.asked[sent:]]


def test_no_slow_line_for_a_timer_or_a_second_try(bot, monkeypatch):
    monkeypatch.setattr(bot.aws, "SLOW", 0)
    monkeypatch.setattr(bot.aws.agent, "handle", lambda deps, ev: time.sleep(0.1))
    bot.work({"id": "w1", "type": "wake", "uid": "5", "job_id": "j", "wake_at": "x"})
    assert bot.asked == []
    bot.work({"id": "m1", "type": "message", "uid": "5", "text": "hi"}, tries=2)
    assert bot.texts() == [] and bot.typed()


# ---- never "saved" when it isn't ---------------------------------------------------

JOB = dict(what="call mom", tell_by=at(T0 + timedelta(hours=2)), first_wake=at(T0 + timedelta(hours=2)), fallback_text="call mom, it's time")


@pytest.mark.parametrize("theirs, claim, does", [
    ("remind me to call mom at 5:30pm", "reminder set", tool("create_job", **JOB)),
    ("kal mom ko call karna yaad dila dena", "theek hai, yaad dila dunga", tool("create_job", **JOB)),
    ("remind me to call mom at 5:30pm", "done", tool("create_job", **JOB)),
    ("i'm vegetarian btw", "noted", tool("remember", key="food.diet", value="vegetarian")),
    ("remember i'm vegetarian", "done, only veg from now on", tool("remember", key="food.diet", value="vegetarian")),
    ("add milk to my list", "milk added, anything else?", tool("add_to_list", list="shopping", text="milk"))])
def test_a_claim_with_nothing_behind_it_is_sent_back(theirs, claim, does):
    asked = []

    def policy(w, ctx, started, system):
        asked.append("in this turn" in ctx)
        return reply(text(claim)) if started or not asked[-1] else reply(does)
    w = World(policy)
    w.say(theirs)
    assert asked == [False, True, True] and len(w.phone) == 1  # said, sent back, done, then said again
    assert store.active_jobs("me") or store.facts("me") or store.records("me", "shopping")


def test_a_reminder_that_was_never_saved_is_never_claimed():
    w = World(lambda w, ctx, started, system: reply(text("reminder's set, i'll remind you at 5")))
    w.say("remind me to call mom at 5")
    assert [t for _, t in w.phone] == [agent.SORRY] and store.active_jobs("me") == []


def test_one_from_an_earlier_turn_may_be_named():
    said = []

    def policy(w, ctx, started, system):
        if "remind me to" in ctx.split("They just")[-1]:
            return reply(text("5:30 it is")) if started else reply(tool("create_job", **JOB))
        said.append(ctx)
        return reply(text("i'll remind you at 5:30"))
    w = World(policy)
    w.say("remind me to call mom at 5:30pm")
    w.say("thanks")
    assert [t for _, t in w.phone] == ["5:30 it is", "i'll remind you at 5:30"] and len(store.active_jobs("me")) == 1
    assert len(said) == 2 and "send your reply as it is" in said[1]


def test_a_tool_call_that_failed_is_no_save():
    def policy(w, ctx, started, system):
        w.tries = getattr(w, "tries", 0) + 1
        return reply(tool("create_job", **{**JOB, "tell_by": at(T0 - timedelta(days=1))})) if w.tries == 1 else \
            reply(tool("create_job", **JOB)) if "no reminder was saved" in ctx and not started else reply(text("reminder set"))
    w = World(policy)
    w.say("remind me to call mom at 5:30pm")
    assert len(store.active_jobs("me")) == 1 and w.tries == 4


@pytest.mark.parametrize("fine", ["you're all set for the trip", "i can remind you if you want", "want me to save it?", "it's already set for 6pm", "i'll remind you if you want",
                                  "nothing's saved yet", "you saved 500 on that", "they've added a new metro line", "set the oven to 180", "you can set a reminder on your phone",
                                  "that's changed a lot since then"])
def test_words_that_claim_nothing_go_straight_out(fine):
    calls = []
    w = World(lambda w, ctx, started, system: calls.append(1) or reply(text(fine)))
    w.say("hmm ok")
    assert [t for _, t in w.phone] == [fine] and len(calls) == 1


def test_taking_one_thing_off_shows_what_went_with_it():
    """Asked to drop the milk, it removed the line "milk, eggs and bread" and told them that the other two were still there."""
    store.table().put_item(Item=store.fact_item("me", "food.diet", "vegetarian, allergic to peanuts", T0))
    store.table().put_item(Item=store.record_item("me", "shopping", "milk, eggs and bread", T0, 0, None, "2026-12-15"))
    turn = agent.Turn(World(None).deps, {"id": "m1", "type": "message", "uid": "me", "text": "take the milk off"}, T0)
    assert "milk, eggs and bread" in turn.t_remove_from_list("shopping", store.records("me", "shopping")[0]["id"])
    assert "vegetarian, allergic to peanuts" in turn.t_forget("food.diet") and "food.diet" not in turn.facts
