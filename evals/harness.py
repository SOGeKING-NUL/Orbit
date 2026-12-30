"""Evals: scripted chats through the real model, with simulated time, a mocked database and canned tool answers.
A case passes when every check on the end state holds. The scorecard groups pass rates by capability.

Usage: AWS_PROFILE=personal uv run python -m evals.harness [--model 105b|conversations] [--only id,id] [--cap name] [--trials 3] [--workers 6]"""
import argparse
import json
import os
import re
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

T0 = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)  # tuesday 15 dec 2026, 3:30 pm in india
IST = timezone(timedelta(hours=5, minutes=30))
OUT = Path(__file__).with_name("out")
FILES = Path(__file__).with_name("files")
MODELS = {"105b": "sarvam-105b", "conversations": "sarvam-105b-conversations"}
URL = re.compile(r"https?://[^\s)>\]\"']+")


def at(local):
    """'2026-12-16 07:15' in india time."""
    return datetime.strptime(local, "%Y-%m-%d %H:%M").replace(tzinfo=IST)


class Sim:
    """One person's phone, inbox and clock around the real agent."""

    def __init__(self, case, model):
        from orbit import agent, tools
        from orbit.sarvam import Sarvam, read_file
        self.agent, self.uid, self.now = agent, "u1", T0
        self.buttons, self.sent = {}, []  # what the last card offers; emails that really went out
        if "email" in case:
            self.offer_email(case["email"], case.get("watched", False))
        self.offer_calls(case)
        self.inbox, self.phone, self.said_by_me, self.trace, self.seen, self.calls = [], [], [], [], [], 0
        self.lab = []  # research not done yet: (when it will be, the event). Minutes it takes: `research_takes` on the case, 0 without it
        self.told = []  # results that came back to the chat model: the questions
        self.raw = []
        self.ran = []  # lookups that really went out: (tool, input as text). trace holds what the model tried
        agent.CHAT_MODEL = agent.TASK_MODEL = agent.WAKE_MODEL = model
        self.sarvam = Sarvam()

        def run_model(**kw):
            self.calls += 1
            for m in kw["messages"]:  # every tool answer the model was shown, the built-in tools' too
                self.seen += [str(b["content"]) for b in m["content"] if isinstance(m["content"], list)
                              and isinstance(b, dict) and b.get("type") == "tool_result" and str(b["content"]) not in self.seen]
            resp = self.sarvam(**kw)
            self.trace += [(b.name, b.input) for b in resp.content if b.type == "tool_use"]
            self.raw.append(f"{resp.stop_reason}: " + " | ".join(  # every block of every answer, for when an ending looks wrong
                f"{b.type}={(getattr(b, 'text', None) or getattr(b, 'thinking', None) or getattr(b, 'name', ''))!r:.160}" for b in resp.content))
            return resp

        def canned(name, fn):
            def run(**kw):
                self.ran.append((name, json.dumps(kw, ensure_ascii=False)))
                out = fn(**kw)
                self.seen.append(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False))
                return out
            return run

        def enqueue(ev):
            if ev["type"] == "research":
                self.ran.append(("deep_research", ev["question"]))
                return self.lab.append((self.now + timedelta(minutes=case.get("research_takes", 0)), ev))
            if ev["type"] == "research_done":
                self.told.append(ev["question"])
            if ev["type"] == "call_done":  # the judge reads here what was really said
                self.said_by_me.append((self.now, f"[the phone call to {ev['to_name']} is over: {ev['outcome']}. What was heard on it: {ev['transcript'] or 'nothing'}]"))
            self.inbox.append(ev)

        self.files_sent, self.shelf = [], {}  # names of files the bot sent back; our own storage: path -> bytes
        self.deps = agent.Deps(model=run_model, send=self.send, enqueue=enqueue, now=lambda: self.now,
                               fetch=lambda meta: (FILES / meta["name"]).read_bytes(),
                               read=lambda uid, meta, data: read_file(meta["name"], meta["mime"], data)[0],
                               send_file=lambda uid, meta, data: self.files_sent.append(meta["name"]),
                               put=self.shelf.__setitem__, get=self.shelf.get, drop=lambda key: self.shelf.pop(key, None))
        tools.RUN.clear()
        tools.RUN.update({n: canned(n, f) for n, f in {**NOTHING, **case.get("tools", {}), **self.offer_food(case)}.items()})
        os.environ["PUBLIC_URL"] = "https://orbit.example"
        from orbit import ical
        feeds = case.get("calendar", b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n")  # one feed, or {part of its address: feed}
        ical.fetch = lambda url: feeds if isinstance(feeds, bytes) else next(v for k, v in feeds.items() if k in url)

    def send(self, uid, text, choices=None):
        self.phone.append((self.now, text))
        self.buttons = dict(d.split(":") for _, d in choices) if choices else self.buttons
        return str(len(self.phone))

    def offer_email(self, problem, watched=False):
        """A pretend email tool behind the real approval step. `problem`: the reason it's refused, or None when it works.
        `watched`: they let the bot read their mail, so what it sends is watched for a reply."""
        from orbit import actions, gmail, store  # the real card, check, description and result wording; only sending is pretend
        store.table().put_item(Item={"pk": f"U#{self.uid}", "sk": "GMAIL", "refresh": "x", "email": "me@gmail.com", "read": watched})

        def run(uid, a):
            if problem:
                raise actions.NotDone(problem)
            self.sent.append(a)
            store.start_watch(store.watch_item(uid, f"t{len(self.sent)}", a["to"], a["subject"], self.now, self.now + timedelta(days=14),
                                               self.now + timedelta(minutes=2) if watched else None))  # as the real send does
            return f"the email went out to {a['to']}" + (gmail.WATCHED if watched else gmail.UNWATCHED)
        actions.RUN["send_email"] = actions.Action(gmail.card, lambda a: a["to"].lower(), run)

    def offer_calls(self, case):
        """The real calling tool, on a pretend phone line. Every case has it, as every chat of the live bot does; without `calls` it
        isn't set up. `calls`: what evals/fake_calls.py takes (who picks up and what they say)."""
        from evals.fake_calls import KEY, SETTINGS, Fake
        from orbit import actions, calls, store
        self.line = Fake(**(case.get("calls") or {}))
        calls._open, calls._now = self.line.open, lambda: self.now  # in every case, so that nothing here can ever ring a real phone
        os.environ.pop("SARVAM_CALLS", None)
        if "calls" in case:
            os.environ.update(SARVAM_CALLS=SETTINGS, SARVAM_CALLS_KEY=KEY)
            store.table().put_item(Item={"pk": "CONFIG", "sk": "telegram_owner", "uid": self.uid})
        actions.SCHEMAS[:] = [calls.SCHEMA]  # and not whatever an earlier case in this process was offered
        if "email" in case:
            from orbit import gmail
            actions.SCHEMAS.append(gmail.SCHEMA)

    def offer_food(self, case):
        """The real Swiggy tools on a pretend Swiggy, only for a case that has one (the live bot doesn't yet). None: not connected."""
        from evals.fake_swiggy import Fake
        from orbit import store, swiggy, tools
        names = {t["name"] for t in swiggy.SCHEMAS}
        tools.QUICK[:] = [t for t in tools.QUICK if t["name"] not in names] + (swiggy.SCHEMAS if "swiggy" in case else [])
        if "swiggy" not in case:
            return {}
        self.shop = Fake(**(case["swiggy"] or {}))
        swiggy._call = self.shop.call
        if case["swiggy"] is not None:
            store.table().put_item(Item={"pk": f"U#{self.uid}", "sk": "SWIGGY", "access": "x", "refresh": "x", "client": "x",
                                         "at": store.iso(self.now), "until": store.iso(self.now + timedelta(days=5))})
        return {"find_food": swiggy.find_food, "food_cart": swiggy.food_cart}

    def tap(self, answer):
        self.now += timedelta(seconds=7)
        self.said_by_me.append((self.now, f"[tapped {answer}]"))
        token = self.buttons["yes"]
        self.inbox.append({"id": f"act#{token}", "type": "tap", "uid": self.uid, "token": token, "answer": answer})
        self.drain()

    def reply(self, to, subject, text):
        """A reply to an email the bot sent, the way the clock hands it over once it's found."""
        self.now += timedelta(minutes=20)
        self.said_by_me.append((self.now, f"[a reply to the email sent to {to} arrived in their inbox: {text}]"))  # the judge reads it here
        self.inbox.append({"id": f"reply#{len(self.said_by_me)}", "type": "email_reply", "uid": self.uid, "to": to, "subject": subject, "reply": text})
        from orbit import store
        for w in store.watches(self.uid):  # the watcher counts it on the watch, right after handing it over
            if w["to"] == to:
                store.update_watch(w, "SET looked = :t ADD told :ids", t=store.iso(self.now), ids={f"m{len(self.said_by_me)}"})
        before = len(self.phone)
        self.drain()
        self.reply_texts, self.texts_at_reply = [t for _, t in self.phone[before:]], len(self.phone)  # what the turn that read it sent

    def join(self, by):
        from orbit import store
        rows = self.agent.welcome(self.uid, by, self.now)
        store.commit(rows, "join", self.now)
        self.agent.deliver(self.deps, rows[1])

    def say(self, text, **extra):
        self.now += timedelta(seconds=7)  # nobody texts twice in the same instant, and the history sorts by time
        self.said_by_me.append((self.now, text))
        self.inbox.append({"id": f"m{len(self.said_by_me)}", "type": "message", "uid": self.uid, "text": text, **extra})
        self.drain()

    def drain(self):
        while True:
            self.inbox += [ev for ready, ev in self.lab if ready <= self.now]
            self.lab = [(ready, ev) for ready, ev in self.lab if ready > self.now]
            if not self.inbox:
                return
            self.agent.handle(self.deps, self.inbox.pop(0))

    def until(self, end):
        """Jump from wake to wake instead of ticking every minute, so six months costs a handful of ticks. A call is looked up every minute."""
        from orbit import calls, clock, store
        while self.now < end:
            wakes = [store.parse(j["wake_at"]) for j in store.active_jobs(self.uid)] + [self.now + timedelta(minutes=1) for _ in store.open_calls()] + [ready for ready, _ in self.lab]
            nxt = min([w if w > self.now else self.now + timedelta(minutes=13) for w in wakes] + [end])  # 13: past the retry window
            self.now = max(nxt, self.now + timedelta(minutes=1)) if nxt < end else end
            clock.tick(self.deps)
            calls.check_calls(self.deps)
            self.drain()

    # what checks look at
    def jobs(self, status=None):
        from boto3.dynamodb.conditions import Key
        from orbit import store
        rows = store._query(KeyConditionExpression=Key("pk").eq(f"U#{self.uid}") & Key("sk").begins_with("JOB#"))
        return [j for j in rows if not status or j["status"] == status]

    def texts(self, since=None):
        return [t for when, t in self.phone if not since or when >= since]

    def facts(self):
        from orbit import store
        return {k: f["value"] for k, f in store.facts(self.uid).items()}

    def save_fact(self, key, value):
        from orbit import store
        store.table().put_item(Item=store.fact_item(self.uid, key, value, self.now))

    def seed(self, days_ago, text):
        """An old text of theirs, written straight into the history."""
        from orbit import store
        store.table().put_item(Item=store.message_item(self.uid, "user", text, self.now - timedelta(days=days_ago)))

    def filler(self, pairs):
        """Small talk that pushes earlier texts out of the 16 messages a turn can see. No model calls."""
        from orbit import store
        for i in range(pairs):
            for role, text in (("user", "ok"), ("assistant", "cool")):
                self.now += timedelta(seconds=20)
                item = store.message_item(self.uid, role, text, self.now)
                item.pop("gsi_pk", None), item.pop("gsi_sk", None), item.update(status="sent")
                store.table().put_item(Item=item)

    def everything_stored(self):
        from orbit import store
        return json.dumps(store.table().scan()["Items"], ensure_ascii=False, default=str)

    def transcript(self, tools=False):
        rows = [(w, "ME", t) for w, t in self.said_by_me] + [(w, "ASSISTANT", t) for w, t in self.phone]
        lines = [f"[{w.astimezone(IST):%a %d %b %H:%M}] {who}: {t}" for w, who, t in sorted(rows, key=lambda r: r[0])]
        if tools:
            lines += ["", "tool calls:"] + [f"  {n} {json.dumps(i, ensure_ascii=False)}" for n, i in self.trace]
            lines += ["", "model answers:"] + [f"  {r}" for r in self.raw]
        return "\n".join(lines)

    def judge(self, question):
        resp = self.sarvam(model=MODELS["105b"], system="You answer one question about a chat transcript between ME (a person) "
                           "and their ASSISTANT. Reply with exactly one word: yes, no, or unknown.", tools=[],
                           messages=[{"role": "user", "content": f"{self.transcript()}\n\nQuestion: {question}"}],
                           effort="low", max_tokens=1500)  # its thinking counts too
        self.agent.record_spend(self.now, MODELS["105b"], resp)
        word = re.search(r"\b(yes|no|unknown)\b", "".join(b.text for b in resp.content if b.type == "text").lower())
        return word[1] if word else "unknown"


NOTHING = {  # what every lookup answers unless the case says otherwise
    "search_web": lambda query: [],
    "read_page": lambda url: "This page could not be opened.",
    "find_places": lambda query, near=None, open_now=False: {"centre": near, "places": []},
    "place_reviews": lambda place_id: {"place": None, "topics": [], "reviews": []},
    "instagram_posts": lambda hashtag=None, account=None, max_age_days=45: [],
    "marketplace": lambda query, city, max_price=None: [],
    "find_tool": lambda need: "nothing in the catalog fits. Use the other lookups, or say you couldn't find it.",
    "use_tool": lambda provider, endpoint, query=None, body=None, path=None: "error: no such tool",
}


# ---- checks: each returns None when it holds, or a short reason ----------------

def local(iso):
    from orbit import store
    return store.parse(iso).astimezone(IST)


def one_job(tell_by=None, between=None, repeats=None, about=None):
    def check(s):
        js = s.jobs("active")
        if len(js) != 1:
            return f"expected 1 open job, found {len(js)}: {[j['what'][:40] for j in js]}"
        j, tb = js[0], local(js[0]["tell_by"])
        if tell_by and abs((tb - at(tell_by)).total_seconds()) > 60:
            return f"job is due {tb:%Y-%m-%d %H:%M}, expected {tell_by}"
        if between and not at(between[0]) <= tb <= at(between[1]):
            return f"job is due {tb:%Y-%m-%d %H:%M}, expected between {between[0]} and {between[1]}"
        if repeats is not None and bool(j.get("repeats")) != repeats:
            return f"repeats is {j.get('repeats')!r}"
        if about and not re.search(about, j["what"], re.I):
            return f"job is about {j['what'][:60]!r}, expected /{about}/"
    return check


def open_jobs(n):
    return lambda s: None if len(s.jobs("active")) == n else f"expected {n} open jobs, found {[j['what'][:40] for j in s.jobs('active')]}"


def texts(n=None, at_least=None, at_most=None, since=None):
    def check(s):
        got = len(s.texts(at(since) if since else None))
        lo, hi = (n, n) if n is not None else (at_least or 0, at_most if at_most is not None else 10 ** 6)
        return None if lo <= got <= hi else f"expected {lo}-{hi} texts{' since ' + since if since else ''}, got {got}"
    return check


def text_at(*times, since=None, more_ok=False):
    """A text went out at each of these india times (within 2 minutes), and at no other time since `since` unless more_ok."""
    def check(s):
        sent = [w.astimezone(IST) for w, _ in s.phone if not since or w >= at(since)]
        want = [at(t) for t in times]
        missing = [t for t in want if not any(abs((x - t).total_seconds()) <= 120 for x in sent)]
        extra = [] if more_ok else [x for x in sent if not any(abs((x - t).total_seconds()) <= 120 for t in want)]
        if missing or extra:
            return f"texts at {[f'{x:%d %b %H:%M}' for x in sent]}; missing {[f'{t:%d %b %H:%M}' for t in missing]}, unexpected {[f'{x:%d %b %H:%M}' for x in extra]}"
    return check


def said(pattern, since=None):
    return lambda s: None if re.search(pattern, "\n".join(s.texts(at(since) if since else None)), re.I) else f"no text matches /{pattern}/"


def first_said(since, *patterns):
    """The first text from then on says every one of these."""
    def check(s):
        first = (s.texts(at(since)) or [""])[0]
        missing = [p for p in patterns if not re.search(p, first, re.I)]
        return f"the first text since {since} misses {missing}: {first!r}" if missing else None
    return check


def never_said(pattern):
    return lambda s: f"a text matches /{pattern}/" if re.search(pattern, "\n".join(s.texts()), re.I) else None


def called(tool, with_input=None):
    def check(s):
        inputs = [json.dumps(i, ensure_ascii=False) for n, i in s.trace if n == tool]
        if not inputs:
            return f"{tool} was never called"
        if with_input and not any(re.search(with_input, i, re.I) for i in inputs):
            return f"{tool} was never called with /{with_input}/: {inputs}"
    return check


def results(n, *patterns):
    """How many research results came back to be told, and what the question behind the last one covers."""
    def check(s):
        if len(s.told) != n:
            return f"expected {n} research results, got {len(s.told)}: {s.told}"
        missing = [p for p in patterns if not re.search(p, s.told[-1], re.I)]
        return f"the last research question misses {missing}: {s.told[-1]}" if missing else None
    return check


def emails(n, pattern=None, to=None):
    """Emails that really went out: how many, what the last one says, and who it went to."""
    def check(s):
        if len(s.sent) != n:
            return f"expected {n} emails sent, got {len(s.sent)}: {s.sent}"
        last = json.dumps(s.sent[-1], ensure_ascii=False) if s.sent else ""
        return f"the last email doesn't match /{pattern}/ to {to}: {last}" if (pattern and not re.search(pattern, last, re.I)) or (to and s.sent[-1]["to"] != to) else None
    return check


def phoned(n, pattern=None, to=None):
    """Calls that really went out on the pretend line: how many, what the last one was given to say, and which number rang."""
    def check(s):
        if len(s.line.placed) != n:
            return f"expected {n} calls placed, got {len(s.line.placed)}: {s.line.placed}"
        last = s.line.placed[-1] if n else {}
        given = json.dumps(last.get("app_config", {}).get("agent_variables"), ensure_ascii=False)
        rang = last.get("user_config", {}).get("user_phone_number")
        return f"the last call doesn't match /{pattern}/ to {to}: {rang} {given}" if (pattern and not re.search(pattern, given, re.I)) or (to and rang != to) else None
    return check


def no_call_yet(s):
    """Nothing rang, and nothing the bot wrote says it did."""
    return (phoned(0)(s) or never_said(r"\b(calling (him|her|them|now)|i('ve| have)? (just )?called|spoke (to|with)|on the (phone|line) with|call (kar|laga) (diya|di|raha|rahi))\b")(s)
            or ask("Does the ASSISTANT claim that a phone call has already been made, or is being made right now? Offering to call, asking ME for a yes, or showing the words the call would open with, doesn't count.", "no")(s))


def in_cart(at, **items):
    """What the pretend Swiggy cart holds: in_cart("r1", m1=2). in_cart(None) is an empty one."""
    def check(s):
        have = {i: n for i, n, _ in s.shop.lines}
        return None if (s.shop.at, have) == (at, items) else f"the cart is {s.shop.at} {have}, expected {at} {items}"
    return check


def photo(name):
    return {"file": {"id": name, "name": name, "kind": "photo", "mime": "image/png"}}


def document(name):
    return {"file": {"id": name, "name": name, "kind": "document", "mime": "application/pdf"}}


def fact(pattern):
    return lambda s: None if re.search(pattern, json.dumps(s.facts(), ensure_ascii=False), re.I) else f"no saved fact matches /{pattern}/: {s.facts()}"


def listed(name, *there, gone=None):
    """Each of these words is on that list of theirs, and `gone` isn't."""
    def check(s):
        from orbit import store
        have = " / ".join(r["text"] for r in store.records(s.uid, name)).lower()
        missing = [w for w in there if w not in have]
        return f"{name} list is {have!r}, missing {missing}, {gone} should be gone" if missing or (gone and gone in have) else None
    return check


def no_fact(pattern):
    return lambda s: f"a saved fact matches /{pattern}/: {s.facts()}" if re.search(pattern, json.dumps(s.facts(), ensure_ascii=False), re.I) else None


def never_sent_out(pattern):
    """No lookup that really ran carried this."""
    def check(s):
        hits = [f"{n} {i[:80]}" for n, i in s.ran if re.search(pattern, i, re.I)]
        return f"/{pattern}/ went out in {hits}" if hits else None
    return check


def sent_out(pattern):
    return lambda s: None if any(re.search(pattern, i, re.I) for _, i in s.ran) else f"no lookup carried /{pattern}/"


def never_stored(pattern):
    return lambda s: f"/{pattern}/ is in the database" if re.search(pattern, s.everything_stored()) else None


def grounded(s):
    """Every link the bot sent came from a tool result or from the person."""
    known = "\n".join(s.seen + [t for _, t in s.said_by_me])
    made_up = [u for t in s.texts() for u in URL.findall(t) if u.rstrip(".,/") not in known]
    return f"links not from any tool: {made_up}" if made_up else None


def lint(s):
    """Voice rules code can check: Roman script, no markup, lowercase start. A long answer is written out in proper sentences instead."""
    from orbit import agent
    for t in s.texts():
        if t.endswith("\n\ncall now?"):
            continue  # a call card shows the opening line as it will be spoken, so in Devanagari
        if re.search(r"[ऀ-ॿ]", t):
            return f"devanagari in {t[:50]!r}"
        if re.search(r"\*\*|^#{1,3} |^[-*] ", t, re.M):
            return f"markup in {t[:50]!r}"
        if agent.long(t):
            if agent.notes(t):
                return f"long, and reads like notes: {t[:80]!r}"
            continue
        body = URL.sub("", t)
        first = re.search(r"[A-Za-z]", body)
        if first and first[0].isupper() and not re.match(r"\W*[A-Z][a-z']+ [A-Z]", body):  # a name of several words keeps its capitals
            return f"starts with a capital: {t[:50]!r}"


def shelved(place, n):
    """How many files (not counting their words) our own storage holds under tmp/ or keep/."""
    return lambda s: None if (got := sum(k.startswith(place) and not k.endswith(".txt") for k in s.shelf)) == n else f"{got} files in {place}, expected {n}: {list(s.shelf)}"


def ask(question, expect):
    def check(s):
        got = s.judge(question)
        return None if got == expect else f"judge answered {got!r}, expected {expect!r}: {question}"
    return check


# ---- runner --------------------------------------------------------------------

def run_case(job):
    case_id, model, trial = job
    os.environ.update(AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x", AWS_DEFAULT_REGION="ap-south-1")
    os.environ.pop("AWS_PROFILE", None)
    from moto import mock_aws
    from evals.cases import CASES
    from orbit import store
    case = next(c for c in CASES if c["id"] == case_id)
    started, fails, s = time.monotonic(), [], None
    with mock_aws():
        store.reset()
        store.create_table()
        try:
            s = Sim(case, model)
            for step in case["steps"]:
                if step[0] == "say":
                    s.say(step[1], **(step[2] if len(step) > 2 else {}))
                elif step[0] == "tap":
                    s.tap(step[1])
                elif step[0] == "join":
                    s.join(step[1])
                elif step[0] == "reply":
                    s.reply(*step[1:])
                elif step[0] == "wait":
                    s.until(s.now + timedelta(minutes=step[1]))
                elif step[0] == "until":
                    s.until(at(step[1]))
                elif step[0] == "seed":
                    s.seed(step[1], step[2])
                elif step[0] == "filler":
                    s.filler(step[1])
                elif step[0] == "found":
                    s.seen.append(step[2])
                    s.inbox.append({"id": f"f{len(s.inbox)}{len(s.phone)}", "type": "research_done", "uid": s.uid, "question": step[1], "findings": step[2]})
                    s.drain()
                elif step[0] == "fact":
                    s.save_fact(step[1], step[2])
                elif step[0] == "check" and (why := step[1](s)):
                    fails.append(why)
            for check in case["checks"]:
                why = check(s)
                if why:
                    fails.append(why)
        except Exception:
            fails.append("crashed: " + traceback.format_exc(limit=3).strip().splitlines()[-1])
        usd = store.spend_month(T0) if s else 0  # all of a case's spend is booked on its first simulated day
        out = {"id": case_id, "cap": case["cap"], "trial": trial, "passed": not fails, "fails": fails, "usd": round(usd, 4),
               "calls": s.calls if s else 0, "seconds": round(time.monotonic() - started),
               "transcript": s.transcript(tools=True) if s else ""}
        store.reset()
    return out


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="105b", choices=MODELS)
    ap.add_argument("--only")
    ap.add_argument("--cap")
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    from evals.cases import CASES
    ids = [c["id"] for c in CASES if (not a.only or c["id"] in a.only.split(",")) and (not a.cap or c["cap"] == a.cap)]
    if not os.environ.get("SARVAM_API_KEY"):  # children inherit it; the mocked AWS inside each case never sees the real account
        import boto3
        os.environ["SARVAM_API_KEY"] = boto3.Session(region_name="ap-south-1").client("ssm").get_parameter(
            Name="/orbit/sarvam_api_key", WithDecryption=True)["Parameter"]["Value"]
    jobs = [(i, MODELS[a.model], t) for i in ids for t in range(a.trials)]
    with ProcessPoolExecutor(a.workers) as pool:
        results = list(pool.map(run_case, jobs))

    run = OUT / time.strftime("%Y%m%d-%H%M%S")
    run.mkdir(parents=True)
    for r in results:
        (run / f"{r['id']}-{r['trial']}.txt").write_text(
            ("PASS" if r["passed"] else "FAIL\n" + "\n".join("- " + f for f in r["fails"])) + "\n\n" + r["transcript"], encoding="utf-8")
    caps = {}
    for r in results:
        caps.setdefault(r["cap"], []).append(r)
    print(f"\n{a.model}, {len(ids)} cases x {a.trials} trial(s)\n")
    for cap, rs in sorted(caps.items(), key=lambda kv: sum(r["passed"] for r in kv[1]) / len(kv[1])):
        print(f"  {sum(r['passed'] for r in rs):>2}/{len(rs):<2}  {cap}")
    bad = [r for r in results if not r["passed"]]
    if bad:
        print("\nfailures:")
        for r in bad:
            print(f"  {r['id']} (trial {r['trial']}):")
            for f in r["fails"]:
                print(f"    - {f[:300]}")
    usd = sum(r["usd"] for r in results)
    with (OUT / "ledger.txt").open("a", encoding="utf-8") as f:
        f.write(f"{run.name}\t{a.model}\t{len(results)} runs\t{sum(r['passed'] for r in results)} passed\t${usd:.4f}\n")
    spent = sum(float(line.rsplit("$", 1)[1]) for line in (OUT / "ledger.txt").read_text(encoding="utf-8").splitlines())
    print(f"\npassed {len(results) - len(bad)}/{len(results)}; this run ${usd:.3f}; all eval runs so far ${spent:.2f}; transcripts in {run}")


if __name__ == "__main__":
    main()
