"""A reminder about a photo or document: the facts on it are kept, checked against the words read off it, and said, both when it's set and on the day."""
from datetime import datetime, timedelta

from orbit import readback, store
from tests.test_loop import IST, T0, World, at, aws, outputs, reply, text, tool, woken_id  # noqa: F401 (aws is a fixture)

BILL = "BSES Rajdhani Power Ltd\nAmount payable: Rs 2,840\nDue date: 28 Dec 2026\nCA number: 150123456"
TICKET = "PNR: 451-2876390\nTrain 12952\nDate of journey: 19/12/2026\nDeparture: 16:55\nCoach B4, seat 32"
FACTS = "BSES bill, Rs 2,840, due 28 Dec 2026, CA number 150123456"
DAY = datetime(2026, 12, 26, 10, tzinfo=IST)
ROW = store.file_id("me", {"id": "f"})  # the row of the photo share() sends


def job(details=None, **kw):
    return tool("create_job", what="pay the bses bill", tell_by=at(DAY), first_wake=at(DAY), fallback_text="your electricity bill is due soon",
                **({"details": details} if details else {}), **kw)


def world(steps, on_wake=()):
    """Plays the model's answers in order: `steps` for their request, `on_wake` for the timer turn. w.shown is every context it saw."""
    steps, on_wake = list(steps), list(on_wake)
    def policy(w, ctx, started, system):
        w.shown.append(ctx)
        step = (on_wake if woken_id(ctx) else steps).pop(0)
        return step(woken_id(ctx)) if callable(step) else step
    w = World(policy)
    w.shown = []
    w.deps.fetch, w.deps.read = lambda meta: b"png", lambda uid, meta, data: BILL
    return w


def share(w, **more):
    w.inbox.append({"id": "bill", "type": "message", "uid": "me", "text": "[sent a photo] remind me to pay this 2 days before its due",
                    "file": {"id": "f", "name": "bill.png", "kind": "photo", "mime": "image/png", **more}})
    w.drain()


def test_numbers_are_the_same_however_they_are_written():
    for ok in ("₹2840.00, due 28/12/2026", "Rs 2840 due 28th December", "28-Dec-26, CA 1501 23456", "२,८४०", "Dec 28, 2026"):
        assert readback.unfound(ok, BILL) == [], ok
    for bad, wrong in (("Rs 2,480, due 28 Dec 2026", ["2,480"]), ("due 26 Dec", ["26 Dec"]), ("28 Dec 2027", ["28 Dec 2027"]), ("CA 15012345", ["15012345"])):
        assert readback.unfound(bad, BILL) == wrong
    assert readback.unfound("PNR 4512876390, 19 Dec, 4:55 pm, B4 seat 32", TICKET) == [] and readback.unfound("4:55 am, seat 23", TICKET) == ["4:55 am", "23"]
    assert readback.keep_found("BSES, Rs 2,480, due 28 Dec 2026", BILL) == "BSES, due 28 Dec 2026"


def test_what_a_text_leaves_out():
    now, train = T0.astimezone(IST), "PNR 4512876390, 19 Dec 2026, 16:55"
    assert readback.unsaid(FACTS, "bses bill, ₹2,840, due 28 dec. i'll remind you on 26 dec", now) == []
    assert readback.unsaid(FACTS, "cool, 26 dec it is", now) == ["Rs 2,840", "28 Dec 2026"]
    assert readback.unsaid(FACTS, "2840, due monday", DAY) == ["28 Dec 2026"]          # a confirmation gives the date itself
    assert readback.unsaid(FACTS, "2840, due monday", DAY, reminding=True) == []
    assert readback.unsaid(FACTS, "2840, due tomorrow 28 dec", DAY, reminding=True) == ["28 Dec 2026 (in 2 days)"]  # it's the 26th
    assert readback.unsaid(FACTS, "bill time", DAY, reminding=True) == ["Rs 2,840", "28 Dec 2026 (in 2 days)"]
    assert readback.unsaid(FACTS, "2840 still to pay", DAY + timedelta(days=5), reminding=True) == []  # past, so no longer worth saying
    assert readback.unsaid(train, "19 dec ko 1:55 pe bata dunga", now) == ["16:55"]
    assert readback.unsaid(train, "aaj 4:55 baje train hai", datetime(2026, 12, 19, 13, 55, tzinfo=IST), reminding=True) == []
    assert readback.unsaid(train + ", fare Rs 3,155 paid", "train 19 dec, 4:55pm", now) == []


def test_facts_left_in_the_description_are_taken_from_there():
    what = "19 dec 2026 ko 16:55 ki train, 3 ghante pehle yani 13:55 pe yaad dilana, fare Rs 3155"
    assert readback.fill("PNR 451-2876390", what, TICKET) == "PNR 451-2876390, 19 dec 2026, 16:55"  # 13:55 was worked out, it isn't on the ticket
    assert readback.fill(FACTS, "pay Rs 2,840 by 28 dec", BILL) == FACTS
    assert readback.fill("bses 2840, due 28 dec", "pay it", BILL) == "bses Rs 2,840, due 28 dec"
    assert readback.amounts("bses, amount 2840, due 28 dec") == ["2840"] and readback.amounts("seat 32, fare Rs 3,155 (paid), 312 units") == []
    assert readback.fill("bses bill", "pay 2840 by 28 dec", BILL) == "bses bill, Rs 2,840, 28 dec"


def test_the_facts_are_asked_for_kept_and_said_both_times(monkeypatch):
    seen = outputs(monkeypatch)
    w = world([reply(job()), reply(job(FACTS)), reply(text("done, 26 dec")), reply(text("bses bill, 2840, due 28 dec. i'll remind you on the 26th"))],
              [lambda j: reply(text("your bses bill needs paying"), tool("schedule_job", job_id=j, wake_at=at(DAY + timedelta(hours=9)))),
               reply(text("don't forget the bses bill")), reply(text("bses bill's due monday, 2840")),
               lambda j: reply(tool("close_job", job_id=j, reason="asked again")), reply(text("bill sorted?"))])
    share(w)
    assert "the `details` field is empty" in seen[0]["content"] and "or two, Rs 2,840, 28 Dec 2026, and when" in seen[1]["content"]
    assert "leaves out Rs 2,840 and 28 Dec 2026," in w.shown[-1]
    [j] = store.active_jobs("me")
    assert (j["details"], j["file"]) == (FACTS, ROW) and [t for _, t in w.phone] == ["bses bill, 2840, due 28 dec. i'll remind you on the 26th"]
    w.run_until(DAY + timedelta(hours=10), step=timedelta(minutes=30))
    # the text next to the tool call lacked them, and so did the one after it. The follow-up that evening needn't repeat them
    assert [t for _, t in w.phone[1:]] == ["bses bill's due monday, 2840", "bill sorted?"]
    assert any(f'On what they sent for it: "{FACTS}"' in c for c in w.shown)


def test_a_second_reminder_from_the_same_file_is_pointed_out(monkeypatch):
    seen = outputs(monkeypatch)
    w = world([reply(job(FACTS)), reply(job(FACTS)), reply(text("bses bill, 2840, due 28 dec. i'll remind you on 26 dec"))])
    share(w)
    first = seen[0]["content"].split(":")[0].removeprefix("saved ")
    assert "Only the reply is left" in seen[0]["content"] and f"{first} from this same request is still set too" in seen[1]["content"]


def test_a_corrected_misread_replaces_the_old_number():
    w = world([reply(job(FACTS)), reply(text("bses bill, 2840, due 28 dec. i'll remind you on 26 dec"))])
    share(w)
    [old] = store.active_jobs("me")
    new = tool("create_job", what="pay the bses bill of Rs 2,480, due 28 Dec 2026", tell_by=at(DAY), first_wake=at(DAY), fallback_text="bill")
    other = tool("create_job", what="call mom", tell_by=at(DAY), first_wake=at(DAY), fallback_text="call mom")
    steps = [reply(tool("close_job", job_id=old["id"], reason="wrong amount"), new, other), reply(text("got it, 2480"))]
    w.policy = lambda w, ctx, started, system: w.shown.append(ctx) or steps.pop(0)
    w.say("it's 2480, not 2840", eid="wrong")
    assert "close that job and create it again" in w.shown[-1] and w.phone[-1][1] == "got it, 2480"
    assert {j["what"][:4]: (j.get("details"), j.get("file")) for j in store.active_jobs("me")} == {
        "pay ": ("BSES bill, due 28 Dec 2026, Rs 2,480", ROW), "call": (None, None)}


def test_a_number_that_isnt_on_it_is_sent_back_then_left_out(monkeypatch):
    seen, wrong = outputs(monkeypatch), "BSES bill, Rs 2,480, due 28 Dec 2026, https://pay.example/x"
    w = world([reply(job(wrong)), reply(job(wrong)), reply(text("bses bill due 28 dec, i'll remind you on 26 dec"))])
    share(w)
    assert "nothing saved yet: 2,480 in details" in seen[0]["content"]
    [j] = store.active_jobs("me")
    assert j["details"] == "BSES bill, due 28 Dec 2026" and j["file"] == ROW


def test_a_job_that_isnt_about_the_file_and_one_without_a_file():
    w = world([reply(job("none")), reply(text("ok"))])
    share(w)
    assert [("details" in j) for j in store.active_jobs("me")] == [False] and w.phone[-1][1] == "ok"
    offered = []
    w = world([reply(job()), reply(text("cool"))])
    model = w.deps.model
    w.deps.model = lambda **kw: offered.append(next(t for t in kw["tools"] if t["name"] == "create_job")) or model(**kw)
    w.say("remind me on 26 dec to pay the 2840 bses bill, due the 28th", eid="typed")
    assert w.phone[-1][1] == "cool" and "details" not in offered[0]["input_schema"]["properties"]


def test_with_no_model_the_note_carries_the_facts():
    w = world([reply(job(FACTS)), reply(text("bses, 2840, due 28 dec, i'll remind you on 26 dec"))])
    share(w)
    w.deps.model = lambda **_: 1 / 0
    w.run_until(DAY + timedelta(hours=1), step=timedelta(minutes=30))
    assert w.phone[-1][1] == f"your electricity bill is due soon\n{FACTS}"
