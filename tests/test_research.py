"""Research that is still running when the next text arrives: replaced, left alone, crashed, delivered twice."""
import re
from datetime import timedelta

from orbit import agent, store
from tests.test_loop import T0, World, at, aws, reply, text, tool, woken_id  # noqa: F401  aws is the fixture every test runs in


class Lab(World):
    """Research waits in `lab` until run() lets it finish, so texts can arrive while it runs."""

    def __init__(self, policy):
        super().__init__(policy)
        self.lab, self.looked = [], []
        self.deps.enqueue = lambda ev: (self.lab if ev["type"] == "research" else self.inbox).append(ev)

    def run(self, n=0, told=True):
        """One run to its end. told=False: its result is in the inbox, and nobody has read it yet."""
        agent.handle(self.deps, self.lab.pop(n))
        if told:
            self.drain()


def policy(turns):
    """turns: {a word in their text: what the model does with it}. Research finds "<its question>!", and a result is passed on as it is."""
    def run(w, ctx, started, system):
        if "research step" in system:
            question = re.search(r"\n\n(.*)\nThey live in", ctx)[1]
            w.looked.append(question)
            return reply(text(question + "!"))
        if found := re.search(r"<research_result.*\n(.*)\n", ctx):
            return reply(text(found[1]))
        if started and "nothing started" not in w.last:
            return reply(text("on it"))
        latest = ctx.split("They just")[-1]
        return next(do for word, do in turns.items() if word in latest)(w, ctx)
    return run


def spy(w):
    """w.last: what the last tool call answered; w.ctx: the context of the last turn."""
    inner, w.last, w.ctx = w.policy, "", ""

    def run(w_, ctx, started, system):
        if "<now>" in ctx:
            w.ctx = ctx
        return inner(w_, ctx, started, system)
    w.policy = run
    model = w.deps.model

    def seeing(messages, **kw):
        last = messages[-1]["content"]
        w.last = str(last[0].get("content")) if isinstance(last, list) and last[0].get("type") == "tool_result" else ""
        return model(messages=messages, **kw)
    w.deps.model = seeing
    return w


def running(ctx):
    return re.findall(r"^- (r_\w+), started", ctx, re.M)


def ask(question, **kw):
    return lambda w, ctx: reply(tool("deep_research", question=question, **kw))


def instead(question, **kw):
    return lambda w, ctx: reply(tool("deep_research", question=question, replaces=running(ctx)[0], **kw))


MARATHON = {"marathon": ask("marathon plan"), "half": instead("half marathon plan"), "arm": ask("monitor arm"), "thanks": lambda w, ctx: reply(text("on it"))}


def sent(w):
    return [s for _, s in w.phone]


def test_a_replaced_run_stops_and_only_the_new_one_is_told():
    w = spy(Lab(policy(MARATHON)))
    w.say("make me a marathon plan")
    w.now += timedelta(seconds=40)
    w.say("start with a half")
    assert '"marathon plan"' in w.ctx and "started Tue 15 Dec 2026, 3:30 PM" in w.ctx
    w.run(), w.run()
    assert w.looked == ["half marathon plan"]                # the old one didn't look anything up any more
    assert sent(w) == ["on it", "on it", "half marathon plan!"]
    w.say("thanks")
    assert "<researching>" not in w.ctx                      # told is over


def test_a_run_replaced_between_two_steps_stops_there(monkeypatch):
    monkeypatch.setitem(agent.tools.RUN, "search_web", lambda query: w.say("start with a half") or "a page")  # their text arrives while it looks
    turns = policy(MARATHON)

    def slow(w, ctx, started, system):
        if "research step" in system and "\nThey live in" in ctx and "half" not in ctx:
            w.looked.append("step")
            return reply(tool("search_web", query="marathon"))
        return turns(w, ctx, started, system)
    w = spy(Lab(slow))
    w.say("make me a marathon plan")
    w.run()
    assert w.looked == ["step"] and len(w.lab) == 1 and not w.inbox
    w.run()
    assert sent(w) == ["on it", "on it", "half marathon plan!"]


def test_a_result_nobody_has_told_yet_is_dropped_when_replaced():
    w = spy(Lab(policy(MARATHON)))
    w.say("make me a marathon plan")
    w.run(told=False)
    late = w.inbox.pop()                                      # finished, and queued right behind their next text
    w.say("start with a half")
    w.inbox.append(late), w.drain()
    w.run()
    assert late["type"] == "research_done" and w.looked == ["marathon plan", "half marathon plan"]
    assert sent(w) == ["on it", "on it", "half marathon plan!"]


def test_two_unrelated_researches_both_arrive():
    w = spy(Lab(policy(MARATHON)))
    w.say("make me a marathon plan")
    w.say("find me a monitor arm")
    assert len(w.lab) == 2 and "nothing started" not in w.last
    w.say("thanks")
    assert len(running(w.ctx)) == 2 and len(w.lab) == 2
    w.run(1), w.run()
    assert sent(w) == ["on it", "on it", "on it", "monitor arm!", "marathon plan!"]


def test_a_second_research_is_questioned_once_and_can_then_take_over():
    """Live failure: "start with a half" a minute later got them two marathon plans. sarvam-105b forgets optional fields."""
    asked = []

    def half(w, ctx):
        asked.append(w.last)
        return (instead if w.last else ask)("half marathon plan")(w, ctx)
    w = spy(Lab(policy({**MARATHON, "half": half})))
    w.say("make me a marathon plan")
    w.say("start with a half")
    assert len(asked) == 2 and '"marathon plan"' in asked[1] and "replaces" in asked[1]
    w.run(), w.run()
    assert sent(w) == ["on it", "on it", "half marathon plan!"]


def test_repeating_a_detail_that_is_already_being_looked_up_needs_no_new_yes():
    w = spy(Lab(policy({"spam": ask("is 9123456780 a spam number"), "2026": instead("is 9123456780 a spam number in 2026")})))
    w.say("is 9123456780 a spam number?")
    w.say("just 2026")
    w.run(), w.run()
    assert sent(w) == ["on it", "on it", "is 9123456780 a spam number in 2026!"]


def test_a_question_that_only_looks_the_same_still_gets_its_own_run():
    w = spy(Lab(policy({"phone": ask("best phone under 20000 rupees in delhi"), "laptop": ask("best laptop under 60000 rupees in delhi")})))
    w.say("find me a phone under 20k")
    w.say("a laptop under 60k too")                           # asked once whether it's about the running one, then it starts
    w.run(), w.run()
    assert sent(w) == ["on it", "on it", "best phone under 20000 rupees in delhi!", "best laptop under 60000 rupees in delhi!"]


def test_a_question_that_was_asked_about_is_not_forgotten():
    """Eval failure: a trip put into the same question as the running monitor arm was asked about, and the model then only said "both are running"."""
    def trip(w, ctx):
        if "No research was started" in ctx:
            return reply(tool("deep_research", question="jaipur trip in january"))
        return reply(text("both are running")) if w.last else reply(tool("deep_research", question="monitor arm, and a jaipur trip in january"))
    w = spy(Lab(policy({**MARATHON, "trip": trip})))
    w.say("find me a monitor arm")
    w.say("also plan a trip to jaipur")
    w.run(), w.run()
    assert sent(w) == ["on it", "on it", "monitor arm!", "jaipur trip in january!"]


def test_what_is_being_looked_up_already_never_starts_again():
    """Eval failure: on "take your time" the model started both running researches again, side by side, then one of them in its own place."""
    tries, said = [("monitor arm", {}), ("marathon plan", {}), ("Marathon plan.", {"replaces": 0})], []

    def slowly(w, ctx):
        said.append(w.last)
        if not tries:
            return reply(text("no rush"))
        question, kw = tries.pop(0)
        return reply(tool("deep_research", question=question, **{k: running(ctx)[n] for k, n in kw.items()}))
    w = spy(Lab(policy({**MARATHON, "time": slowly})))
    w.say("make me a marathon plan")
    w.say("find me a monitor arm")
    w.say("take your time")
    assert len(w.lab) == 2 and all(s.startswith("error: nothing started: r_") for s in said[1:]) and len(said) == 4
    w.run(), w.run()
    assert sent(w) == ["on it", "on it", "no rush", "marathon plan!", "monitor arm!"]


def test_a_crashed_run_is_not_running_for_ever():
    w = spy(Lab(policy(MARATHON)))
    w.say("make me a marathon plan")
    w.lab.clear()                                             # its worker died, both times
    w.now += timedelta(minutes=20)
    w.say("thanks")
    assert len(running(w.ctx)) == 1                           # the second try can still bring something
    w.now += timedelta(minutes=5)
    w.say("make me a marathon plan again")
    assert not running(w.ctx)
    w.run()
    assert sent(w)[-1] == "marathon plan!"


def test_a_failed_turn_about_the_result_ends_the_run_too():
    w = spy(Lab(policy(MARATHON)))
    w.say("make me a marathon plan")
    w.run(told=False)
    good, w.policy = w.policy, lambda *a: reply()             # the model has nothing to say about the result
    w.drain()
    w.policy = good
    w.say("thanks")
    assert agent.SORRY in sent(w) and not running(w.ctx)


def test_deliveries_twice_do_no_harm():
    w = spy(Lab(policy(MARATHON)))
    w.say("make me a marathon plan", eid="a")
    w.say("start with a half", eid="b")
    w.say("start with a half", eid="b")
    assert len(w.lab) == 2
    first, second = w.lab
    w.lab += [dict(first), dict(second)]
    w.run(1, told=False)
    w.inbox.append(dict(w.inbox[0])), w.drain()               # the result comes twice as well
    while w.lab:
        w.run()
    assert w.looked == ["half marathon plan"]                 # not looked up again after it was told
    assert sent(w) == ["on it", "on it", "half marathon plan!"]


def test_a_job_keeps_its_next_look_when_its_research_is_replaced():
    next_look = T0 + timedelta(days=1)

    def watch(w, ctx, started, system):
        if jid := woken_id(ctx):
            return reply() if started or "end empty again" in ctx else reply(
                tool("deep_research", question="seiko 5 under 5000", job_id=jid), tool("schedule_job", job_id=jid, wake_at=at(next_look)))
        if "They just" in ctx and "keep an eye" in ctx.split("They just")[-1]:
            return reply(text("will do")) if started else reply(tool("create_job", what="watch for a seiko 5", tell_by=at(T0 + timedelta(days=4)),
                                                                     first_wake=at(T0 + timedelta(hours=2)), fallback_text="nothing yet for the seiko"))
        return turns(w, ctx, started, system)
    turns = policy({"6000": instead("seiko 5 under 6000")})   # the model leaves the job out
    w = spy(Lab(watch))
    w.say("keep an eye out for a seiko 5")
    w.run_until(T0 + timedelta(hours=2, minutes=1))
    job, = store.active_jobs("me")
    w.say("up to 6000 is fine")
    assert [r["job_id"] for r in w.lab] == [job["id"], job["id"]]
    w.run(), w.run()
    assert w.looked == ["seiko 5 under 6000"] and f"check for job {job['id']}" in w.ctx
    after, = store.active_jobs("me")
    assert after["wake_at"] == job["wake_at"] == store.iso(next_look)


def test_telling_one_result_does_not_start_the_other_one_again():
    """Eval failure: while it told them about the trip, the model looked the monitor arm up a second time, and once the trip too."""
    turns, said, offered = policy(MARATHON), [], {}

    def again(w, ctx, started, system):
        if "monitor arm!" in ctx:
            said.append(w.last)
            return reply(text("monitor arm!")) if w.last else reply(tool("deep_research", question="marathon plan", replaces=running(ctx)[0]))
        return turns(w, ctx, started, system)
    w = spy(Lab(again))
    model = w.deps.model

    def watching(messages, tools, **kw):
        out = model(messages=messages, tools=tools, **kw)
        if "research step" not in kw["system"]:
            offered["told" if "<research_result" in w.ctx else "asked"] = "deep_research" in {t["name"] for t in tools}
        return out
    w.deps.model = watching
    w.say("make me a marathon plan")
    w.say("find me a monitor arm")
    w.run(1)
    assert offered == {"asked": True, "told": False}           # and one it calls all the same is refused
    assert "nothing started:" in said[1] and len(running(w.ctx)) == 1 and len(w.lab) == 1  # shown the other one, not its own
    w.run()
    assert sent(w) == ["on it", "on it", "monitor arm!", "marathon plan!"]


def test_a_timer_looks_beside_a_running_research_without_being_asked():
    """Two watches can fire in the same minute: neither is held up, or may take over the other's look."""
    w = spy(Lab(policy(MARATHON)))
    w.say("make me a marathon plan")
    job = {"id": "j_1", "uid": "me", "what": "watch for a seiko 5", "status": "active", "tell_by": store.iso(T0 + timedelta(days=4)), "wake_at": store.iso(T0),
           "told": False, "texts_sent": 0, "max_texts": 3, "fallback_text": "x", "notes": [], "created_at": store.iso(T0)}
    store.table().put_item(Item=store.job_item(job))
    turn = agent.Turn(w.deps, {"id": "w", "type": "wake", "uid": "me", "job_id": "j_1", "wake_at": job["wake_at"]}, w.now)
    other, = turn.running
    assert turn.t_deep_research("seiko 5 under 5000", "j_1", other).startswith("started")
    assert [p["kind"] for p in turn.puts] == ["research"] and other in turn.running


def test_the_same_call_twice_in_one_turn_starts_one():
    twice = tool("deep_research", question="marathon plan")
    w = spy(Lab(policy({"marathon": lambda w, ctx: reply(text("on it")) if w.last else reply(twice, twice)})))
    w.say("make me a marathon plan")
    assert len(w.lab) == 1
