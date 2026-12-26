"""One phone call for them, made by Sarvam's voice agent: Orbit asks someone something and tells them what was said.

They see who is called, the opening line, what is asked, what may be told and what may be agreed to; their yes places one call. A row
is written before the request goes out, so a call is counted and followed up even if this process dies halfway, and it's never placed twice.
From then on the clock looks up how it went (asked for rather than sent to us: Sarvam's webhook gives only an English version of what they
said, and isn't signed) and hands one call_done event to the chat queue.

The agent itself (its voice, its instructions, its longest call) is set up by hand in Sarvam's dashboard: docs/call-agent.md. SARVAM_CALLS says which one to use:
{"org", "workspace", "app_id", "app_version", "connection_id", "number"}. SARVAM_CALLS_KEY is the key made in the Voice Agents settings: the one for
speech and chat (SARVAM_API_KEY) gets a 401 there. Without both of them every card is refused with that reason."""
import difflib
import json
import logging
import math
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import actions, guard, store

API = "https://apps.sarvam.ai/api"
INDIA = ZoneInfo("Asia/Kolkata")  # the person called is there, wherever the owner is
OPEN, CLOSE = 9, 21
PER_DAY, PER_MONTH, PER_NUMBER = 3, 15, 2  # PER_NUMBER: a day, to one number
GIVE_UP = timedelta(minutes=30)
ROOM = 8000  # characters of a transcript passed on; a few minutes of talk is about half of that
LOCAL = "owner"  # orbit.local's person. Everyone on Telegram is a number, so nobody there can be this
INR_PER_USD = 83  # ponytail: a fixed rate, and the price is before GST; Sarvam's dashboard has the real bill
OUTCOMES = {"no_answer": "no_answer", "busy": "no_answer", "failed": "failed"}
OPENING = {  # the greetings of docs/call-agent.md, which were rehearsed with the rest of its script
    "english": "Hi {to_name}, this is Orbit, an AI assistant calling for {for_name}. This call is recorded. Is now an okay time for a quick minute?",
    "hindi": "नमस्ते {to_name} जी, मैं Orbit हूँ, एक AI assistant. {for_name} की तरफ़ से call है, और यह call record हो रही है. क्या अभी एक मिनट बात हो सकती है?"}
_open = urllib.request.urlopen  # the one way out: tests and evals put evals/fake_calls.py here
log = logging.getLogger("orbit")


def _now():
    return datetime.now(timezone.utc)


def _conf():
    """The settings, or None when they aren't all there."""
    try:
        conf = json.loads(os.environ["SARVAM_CALLS"])
        return {**{k: str(conf[k]) for k in ("org", "workspace", "app_id", "connection_id", "number")}, "app_version": int(conf["app_version"])}
    except (KeyError, ValueError, TypeError):
        return None


def number(text):
    """An Indian mobile or landline as +91 and ten digits. ValueError, for the model, for anything else."""
    text = str(text).strip()
    digits = re.sub(r"[ ().\-]", "", text)
    if not re.fullmatch(r"\+?[0-9]+", digits):
        raise ValueError("'phone' needs one phone number in digits. If they didn't give you one, ask them")
    if re.match(r"(\+|00)(?!91)", digits):
        raise ValueError("that's a number outside India. You can only call Indian numbers: tell them")
    digits = digits.lstrip("+0")
    if len(digits) >= 12 and digits.startswith("91"):
        digits = digits[2:].lstrip("0")
    if re.match(r"18[06]0|1861|1[46]0", digits):
        raise ValueError("that's a toll-free, helpline or telemarketing line, which you don't call: tell them")
    if len(digits) != 10:
        raise ValueError("that isn't a full Indian number: it needs ten digits, with the city code for a landline. "
                         "Short and emergency numbers can't be called. Ask them for the right one")
    return "+91" + digits


def _fields(a):
    """What the model filled in, one line each, so no field can pass for another line of the card. The card and the call both use this."""
    f = {k: " ".join(str(a.get(k) or "").split()) for k in ("to_name", "for_name", "ask", "can_say", "may_agree")}
    f.update({k: f[k].title() for k in ("to_name", "for_name") if f[k].islower()})  # they text "vishal"; it's a name on the card and in the greeting
    for k, what in (("to_name", "who is called"), ("for_name", "their own first name; ask them if you don't know it"), ("ask", "what to find out or get done")):
        if not f[k]:
            raise ValueError(f"'{k}' is missing: {what}")
    for k, most in (("to_name", 40), ("for_name", 40), ("ask", 600), ("can_say", 600), ("may_agree", 300)):
        if len(f[k]) > most:
            raise ValueError(f"'{k}' is too long: {most} characters at most")
    language = str(a.get("language") or "hindi").strip().lower()
    if language not in OPENING:
        raise ValueError("'language' is hindi or english")
    # an empty one is sent as a word, or the agent would fall back to a default of its own that nobody was shown
    return {**f, "can_say": f["can_say"] or "nothing", "may_agree": f["may_agree"] or "nothing", "language": language, "phone": number(a.get("phone") or "")}


def opening(f):
    name = re.sub(r"(?i)(?<=\S)[ -]?\b(?:ji|जी)$", "", f["to_name"]) if f["language"] == "hindi" else f["to_name"]  # the line has its own जी
    return OPENING[f["language"]].format(to_name=name, for_name=f["for_name"])


def card(a):
    f = _fields(a)
    more = {"can_say": ", except why i'm calling", "may_agree": ", i'll say i'll check and get back to them"}
    extra = {k: v if f[k] == "nothing" else "" for k, v in more.items()}
    ten = f["phone"][3:]
    shown = f"+91 {ten[:5]} {ten[5:]}" if ten[0] in "6789" else f"+91 {ten}"  # a landline's city code can be any length: not split
    return (f"i'll call {f['to_name']} on {shown}, in {f['language'].title()}\n\n"
            f"i open with: {opening(f)}\n\ni ask: {f['ask']}\n\ni can tell them: {f['can_say']}{extra['can_say']}\n\n"
            f"i can agree to: {f['may_agree']}{extra['may_agree']}\n\ncall now?"), "call now"


def _body(conf, f):
    """The whole request. Every word in it is on the card; the rest is ids from the settings.
    The docs don't say what an unknown variable does, so the agent must have all six of these, by these names."""
    return {"app_config": {"app_id": conf["app_id"], "app_version": conf["app_version"],
                           "connection_config": {"connection_id": conf["connection_id"], "agent_phone_number": conf["number"]},
                           "agent_variables": {k: f[k] for k in ("to_name", "for_name", "ask", "can_say", "may_agree", "language")},
                           "app_overrides": {"initial_bot_message": opening(f), "initial_language_name": f["language"].title()}},
            "user_config": {"user_phone_number": f["phone"]}}


def _http(url, body=None):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body, ensure_ascii=False).encode(),
                                 headers={"X-API-Key": os.environ["SARVAM_CALLS_KEY"].strip(), "Content-Type": "application/json"})
    with _open(req, timeout=20 if body else 10) as r:
        return json.loads(r.read())


def _blocked(rows, now, phone=None):
    """Why no call can go out now (to this number, if one is given), or None. Every call counts unless it surely never went."""
    local = now.astimezone(INDIA)
    if not OPEN <= local.hour < CLOSE:
        return ("calls go out only between 9 am and 9 pm India time. Tell them, and offer to set a job for when that starts, "
                "which shows them the call then")
    rows = [(r, store.parse(r["at"]).astimezone(INDIA)) for r in rows if r["status"] != "refused"]
    today = [r for r, at in rows if at.date() == local.date()]
    if phone and any(r["status"] == "active" and r["phone"] == phone for r, _ in rows):
        return "an earlier call to that number hasn't finished yet. Its result will be shown to you: wait for it"
    if phone and sum(r["phone"] == phone for r in today) >= PER_NUMBER:
        return f"that number was already called {PER_NUMBER} times today, which is the most. It can be tried again tomorrow"
    if len(today) >= PER_DAY:
        return f"{PER_DAY} calls were made today already, which is the most. It can be done tomorrow"
    if sum((at.year, at.month) == (local.year, local.month) for _, at in rows) >= PER_MONTH:
        return f"{PER_MONTH} calls were made this month already, which is the most until next month"


def ready(uid):
    if not _conf() or not os.environ.get("SARVAM_CALLS_KEY"):
        return "calling isn't set up yet, so you can't phone anyone. Tell them that, and offer to write a message they can send instead"
    if uid != LOCAL and uid != (store.table().get_item(Key={"pk": "CONFIG", "sk": "telegram_owner"}).get("Item") or {}).get("uid"):
        return "only the owner can have calls made for now, so you can't phone anyone for this person. Tell them that"
    return _blocked(store.calls(), _now())


def _reserve(uid, f, now):
    """Take a place under the limits and write the call down, in one step. The rows are numbered and the next number can be written only
    once, so of two yeses at the same moment the second one counts again, with the first one in the count."""
    for _ in range(5):
        rows = store.calls()
        if why := _blocked(rows, now, f["phone"]):
            raise actions.NotDone(why)
        n = int(rows[-1]["sk"].split("#")[1]) + 1 if rows else 1
        if row := store.start_call(uid, n, now, {**{k: f[k] for k in ("to_name", "phone", "ask", "may_agree")}, "opening": opening(f)}):
            return row
    raise actions.NotDone("other calls were starting at the same moment. They can try again")


def _never_went(e):
    """Why this surely wasn't placed, or None if it may have been. The docs name only 200 and 422 for placing a call: any other 4xx is
    taken as refused before dialling, and a 408, a 5xx or a silence as maybe ringing."""
    if isinstance(e, urllib.error.HTTPError):
        if 400 <= e.code < 500 and e.code != 408:
            try:
                why = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                why = ""
            return f"the calling service refused it ({e.code}): {why}. The fault is on your side, not theirs"
    elif isinstance(e, urllib.error.URLError) and isinstance(e.reason, (socket.gaierror, ConnectionRefusedError)):
        return "couldn't reach the calling service. They can try again later"


def run(uid, a):
    if why := ready(uid):  # shown before, but the evening or another call may have come since
        raise actions.NotDone(why)
    conf, f = _conf(), _fields(a)
    row = _reserve(uid, f, _now())
    try:
        attempt = _http(f"{API}/outbounds/v1/orgs/{conf['org']}/workspaces/{conf['workspace']}/outbounds", _body(conf, f))["attempt_id"]
        if not attempt:
            raise ValueError("an answer without an attempt id")  # it says nothing either way, like no answer at all
    except Exception as e:
        if not (why := _never_went(e)):
            raise  # it may be ringing. The row stays, so it counts, blocks a second call, and ends as "unknown"
        store.stop_watch(row, "refused")
        raise actions.NotDone(why)
    try:  # it's placed: a row that can't be saved must not make it look unsure
        store.update_watch(row, "SET attempt = :a", a=attempt)
    except Exception:
        log.exception("call placed, but couldn't keep its id")
        return f"the call to {f['to_name']} was placed, but you may not be able to see how it went"
    return (f"the call to {f['to_name']} is going out now. Nothing is known yet: when it ends, what they said is shown to you and you tell them then. "
            "Say only that you're calling. Don't guess the answer, and don't make a job for it")


# ---- how it went -----------------------------------------------------------------

def check_calls(deps, only=None):
    """From the clock: every call that hasn't ended is looked up, and a finished one goes to the model to tell them.
    only: one person's, for a local chat on the live table. The live clock leaves that person's calls to it."""
    now = deps.now()
    for row in store.open_calls():
        if row["uid"] != only if only else row["uid"] == LOCAL:
            continue
        try:
            check(deps, row, now)
        except Exception:  # the next minute tries again
            log.exception("couldn't finish %s", row["sk"])


def check(deps, row, now):
    # an earlier look may know how it ended, but not the words
    outcome, said, seconds, odd = row.get("outcome"), None, int(row.get("seconds") or 0), False
    if row.get("attempt"):  # ponytail: a call whose id never came back isn't searched for, it just ends as unknown
        try:
            if (found := _look(row, now))[0]:
                outcome, turns, seconds = found
                if turns is not None:
                    odd, said = bool(turns) and _opened_wrong(row, turns), _words(turns)
        except Exception:
            log.exception("couldn't look up %s", row["sk"])
    if (outcome is None or said is None) and now < store.parse(row["at"]) + GIVE_UP:
        if outcome and not row.get("outcome"):  # kept, so a last look that breaks can't turn an answered call into an unknown one
            store.update_watch(row, "SET outcome = :o, seconds = :s", o=outcome, s=seconds)
        return
    deps.enqueue({"id": f"call#{row['uid']}#{row.get('attempt') or row['sk']}", "type": "call_done", "uid": row["uid"], "to_name": row["to_name"],
                  "phone": row["phone"], "ask": row["ask"], "may_agree": row["may_agree"], "outcome": outcome or "unknown", "transcript": said or "",
                  "seconds": seconds, "opened_wrong": odd})
    if store.stop_watch(row, "ended"):  # after the hand-off: a repeat is the same event. Only one look ends it, so it's paid for once
        store.add_cost(now, "sarvam calls", rupees(seconds) / INR_PER_USD, row["uid"])


def rupees(seconds):
    """Pay as you go: 3.50 a started minute, and 0.20 a started half minute for the line. Unanswered calls are free, a voicemail isn't."""
    return math.ceil(seconds / 60) * 3.5 + math.ceil(seconds / 30) * 0.2


def _look(row, now):
    """(outcome, the talk turn by turn, seconds). Outcome None: not over yet. Turns None: they talked, but the words aren't there yet."""
    conf = _conf()

    def get(kind, field, value, **more):
        # the docs don't say which of a call's times the dates apply to, so they're wide; "now" in them also gets past Sarvam's 60 s cache
        q = {"start_datetime": (store.parse(row["at"]) - timedelta(hours=1)).isoformat(), "end_datetime": (now + timedelta(hours=1)).isoformat(),
             "filter_conditions": json.dumps([{"field": field, "operator": "equals", "value": value}]), **more}
        items = _http(f"{API}/analytics/v1/{conf['org']}/{conf['workspace']}/{conf['app_id']}/{kind}?{urllib.parse.urlencode(q)}").get("items") or []
        return [i for i in items if i.get(field) == value]  # never someone else's call, whatever the filter did
    tries = get("attempts", "attempt_id", row["attempt"])
    if not tries:
        return None, None, 0
    it = next((i for i in tries if i.get("connectivity_status") == "connected"), tries[0])
    if not _over(it):
        return None, None, 0
    connected, seconds = it.get("connectivity_status") == "connected", math.ceil(it.get("duration_in_seconds") or 0)
    if it.get("ended_by") == "VOICEMAIL":  # a machine picked up: charged, but nobody answered
        return "no_answer", [], seconds
    if not connected:
        return OUTCOMES[it["connectivity_status"]], [], 0
    try:
        talks = get("interactions", "interaction_id", it["interaction_id"], include_transcript="true") if it.get("interaction_id") else []
    except Exception:  # it was answered all the same
        log.exception("couldn't fetch the words of %s", row["sk"])
        talks = []
    return "answered", talks and talks[0].get("original_transcript") or None, seconds


def _over(it):
    """The docs don't say whether a call is listed while it rings or runs, or with what status. So a connected one counts as over only once
    it has an end, and a status we don't know counts as not over: it's looked at again until GIVE_UP."""
    if it.get("connectivity_status") == "connected" or it.get("ended_by") == "VOICEMAIL":
        return bool(it.get("end_datetime")) or it.get("ended_by") not in (None, "", "NO_END_REASON")
    return it.get("connectivity_status") in OUTCOMES


def _opened_wrong(row, turns):
    """The agent opened with something else than the line on the card, which says it's an AI and that the call is recorded. Seen on a real call:
    Sarvam's own greeting was spoken in place of the owner's. ponytail: by likeness, so a line cut short by the other person counts too."""
    spoken = next((str(t.get("text") or "") for t in turns if t.get("role") == "agent"), "")
    a, b = (re.sub(r"\W+", "", t.lower()) for t in (row["opening"], spoken))
    wrong = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() < 0.6
    if wrong:
        log.warning("%s opened with other words than the card's", row["sk"])
    return wrong


def _words(turns):
    """The talk in the language it was in, one line a turn, so nothing they say can pass for a line of Orbit's. Too long: the start is dropped."""
    text = guard.redact("\n".join(f"{'orbit' if t.get('role') == 'agent' else 'them'}: {' '.join(str(t.get('text') or '').split())}" for t in turns))[0]
    return text if len(text) <= ROOM else "[the start is left out here for length]\n" + text[-ROOM:].split("\n", 1)[-1]


SCHEMA = {"name": "call_person", "description": actions.ASKS_FIRST + (
    "Phones one person or business in India for them, to ask something or get something done, and an AI voice does the talking. "
    "It knows only what you write here, so make it complete by itself: names instead of he or my, dates with the day. "
    "Put in only what they told you. What isn't in can_say it can't tell, and what isn't in may_agree it can't accept. "
    "The opening line is added for you: it says it's an AI calling for them and that the call is recorded. "
    "Use a number they gave you or you saved, never one you guessed; for a shop or an office one you looked up is fine. No number: ask. "
    f"Calls go out from 9 am to 9 pm India time, {PER_DAY} a day at most. For a call at a later time, set a timer and call this when it's due. "
    "One yes is one call: if nobody picks up, tell them and let them decide. "
    "What was said is shown to you when the call ends, and you tell them then; until then you know nothing about it."),
    "input_schema": {"type": "object", "properties": {
        "to_name": {"type": "string", "description": "Who is called, the way you'd greet them: Vishal, Sharma ji."},
        "phone": {"type": "string", "description": "Their Indian mobile or landline number, a landline with its city code."},
        "for_name": {"type": "string", "description": "The first name of the person texting you, also when it's about someone else, like their dad. Ask if you don't know it."},
        "ask": {"type": "string", "description": "What to find out or get done, in a sentence or two. The caller reads it with nobody to ask, so names, never "
                                                 "he, my or your: 'whether Vishal is done with Kabir's physics assignment, and if not, when he will be'."},
        "can_say": {"type": "string", "description": "Facts it may share if asked. Leave out when there are none."},
        "may_agree": {"type": "string", "description": "What it may accept on the call, like 'any time between 6 and 9 pm on Friday 2 Jan'. Only what they said is "
                                                       "fine with them, and only here: what's in ask or can_say is said out loud. Leave out when they didn't say: it "
                                                       "then says it will check and get back."},
        "language": {"type": "string", "enum": ["hindi", "english"], "description": "Leave out for hindi. english only when you know the person called prefers it "
                                                                                  "or has no Hindi, never because you are texted in it."}},
        "required": ["to_name", "phone", "for_name", "ask"]}}


actions.RUN["call_person"] = actions.Action(card, lambda a: number(a["phone"]), run, ready)
actions.SCHEMAS.append(SCHEMA)
