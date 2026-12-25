import base64
import io
import json
import time
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from email import message_from_bytes

import boto3
import pytest
from moto import mock_aws

from orbit import actions, agent, store


@pytest.fixture
def g(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    for k, v in {"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "cs", "PUBLIC_URL": "https://x.on.aws/", "TELEGRAM_WEBHOOK_SECRET": "s"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        store.reset()
        store.create_table()
        from orbit import gmail
        yield gmail


def jwt(claims):
    return "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"


def test_connect_then_send(g, monkeypatch):
    calls = []

    def post(url, data=None, token=None, body=None):
        calls.append((url, data, token, body))
        if data and data["grant_type"] == "authorization_code":
            return {"scope": "openid email https://www.googleapis.com/auth/gmail.send", "refresh_token": "r1", "id_token": jwt({"email": "me@gmail.com"})}
        if data:
            return {"access_token": "a1"}
        return {"id": "m1"}
    monkeypatch.setattr(g, "_post", post)

    assert "their gmail isn't connected" in g.ready("42")
    with pytest.raises(ValueError, match="gmail isn't connected"):
        agent.card("42", "send_email", {"to": "a@b.in", "subject": "hi", "body": "yo"}, datetime.now(timezone.utc))

    state = urllib.parse.parse_qs(urllib.parse.urlparse(g.link("42")).query)["state"][0]
    with pytest.raises(ValueError, match="isn't one of ours"):
        g.callback({"state": state.replace("42.", "43."), "code": "c"})
    assert g.callback({"state": state, "code": "c"}) == ("42", "me@gmail.com")
    assert g.ready("42") is None

    with pytest.raises(ValueError, match="full email addresses"):
        g.card({"to": "aman", "subject": "s", "body": "b"})
    text, button = g.card({"to": "aman@x.in", "subject": "charger", "body": "bring it"})
    assert button == "send it" and "to aman@x.in" in text and "bring it" in text

    assert "from me@gmail.com" in g.send("42", {"to": "aman@x.in", "subject": "charger", "body": "bring it"})
    url, _, token, body = calls[-1]
    sent = message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
    assert url.endswith("/users/me/messages/send") and token == "a1"
    assert (sent["From"], sent["To"], sent["Subject"]) == ("me@gmail.com", "aman@x.in", "charger")


def test_old_link_refused(g):
    state = f"42.{int(time.time()) - 1}.s"
    with pytest.raises(ValueError, match="ran out"):
        g.callback({"state": f"{state}.{g._sign(state)}", "code": "c"})


def test_registered(g):
    assert "send_email" in actions.RUN and any(s["name"] == "send_email" for s in actions.SCHEMAS)


def test_box_left_unticked(g, monkeypatch):
    monkeypatch.setattr(g, "_post", lambda *a, **k: {"scope": "openid email", "refresh_token": "r", "id_token": jwt({"email": "me@gmail.com"})})
    state = urllib.parse.parse_qs(urllib.parse.urlparse(g.link("42")).query)["state"][0]
    with pytest.raises(ValueError, match="box wasn't ticked"):
        g.callback({"state": state, "code": "c"})
    assert g.ready("42")  # still not connected


def state(g, read=False):
    return urllib.parse.parse_qs(urllib.parse.urlparse(g.link("42", read)).query)["state"][0]


def grant(g, monkeypatch, *scopes):
    """What Google answers when they come back from its screen having ticked these boxes."""
    monkeypatch.setattr(g, "_post", lambda *a, **k: {"scope": " ".join(("openid", "email") + scopes), "refresh_token": "r", "access_token": "a1",
                                                     "id_token": jwt({"email": "me@gmail.com"})})


def test_read_box_is_optional(g, monkeypatch):
    assert g.READ not in urllib.parse.unquote(g.link("42")) and g.READ in urllib.parse.unquote(g.link("42", read=True))  # its own link
    for asked, scopes, read, missed in ((False, (g.SEND,), False, False), (True, (g.SEND, g.READ), True, False), (True, (g.SEND,), False, True)):
        grant(g, monkeypatch, *scopes)
        assert g.callback({"state": state(g, asked), "code": "c"}) == ("42", "me@gmail.com")
        row = g.account("42")
        assert (row["read"], row["missed"]) == (read, missed)
    assert "wasn't ticked" in g.page_for({"state": state(g, True), "code": "c"})[0]   # asked to read and left the box: said, not passed over
    with pytest.raises(ValueError, match="isn't one of ours"):                        # whether reading was asked for is signed too
        g.callback({"state": state(g).replace(".s.", ".r."), "code": "c"})


def b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode()


def mail(mid, text=None, page=None, labels=("INBOX",), files=(), when=0, sender="HR <hr@x.in>"):
    parts = ([{"mimeType": "text/html", "body": {"data": b64(page)}}] if page else []) \
        + ([{"mimeType": "text/plain", "body": {"data": b64(text)}}] if text else []) \
        + [{"mimeType": "application/pdf", "filename": f, "body": {"attachmentId": "a"}} for f in files]
    return {"id": mid, "labelIds": list(labels), "internalDate": str(when), "snippet": "the short preview",
            "payload": {"mimeType": "multipart/mixed", "parts": parts,
                        "headers": [{"name": "From", "value": sender}, {"name": "Date", "value": "Thu, 24 Dec 2026 18:30:00 +0530"}]}}


def http_error(code, body=b""):
    return urllib.error.HTTPError("https://x", code, "no", {}, io.BytesIO(body))


def working(g, monkeypatch):
    """Google gives a token and takes the email: it starts conversation t1."""
    monkeypatch.setattr(g, "_post", lambda url, data=None, token=None, body=None: {"access_token": "a1"} if data else {"id": "m1", "threadId": "t1"})


EMAIL = {"to": "hr@x.in", "subject": "TDS", "body": "hi"}


@pytest.fixture
def w(g, monkeypatch):
    """Gmail connected with reading allowed, one email sent, and a pretend mailbox: w.thread is what Google answers."""
    from types import SimpleNamespace
    w = SimpleNamespace(clock=[datetime.now(timezone.utc)], out=[], opened=[], fail=None, thread={"messages": [mail("m1", labels=("SENT",))]})
    w.deps = SimpleNamespace(now=lambda: w.clock[0], enqueue=w.out.append)

    def get(url, token, timeout=10):
        w.opened.append(url)
        if w.fail:
            raise w.fail
        return w.thread

    def later(minutes=16, days=0):
        w.clock[0] += timedelta(minutes=minutes, days=days)
        g.check_watches(w.deps)
    working(g, monkeypatch)
    monkeypatch.setattr(g, "_get", get)
    # in the cloud the Lambdas may delete only who may text it, never a person's rows; the pretend database would let them
    real = store.table().delete_item
    monkeypatch.setattr(store.table(), "delete_item", raising=False,
                        value=lambda **k: real(**k) if k["Key"]["pk"] in ("MEMBER", "INVITE") else pytest.fail("tried to delete a person's row"))
    store.table().put_item(Item={"pk": "U#42", "sk": "GMAIL", "refresh": "r1", "email": "me@gmail.com", "read": True})
    w.said = g.send("42", EMAIL)
    w.later, w.row = later, lambda: store.table().get_item(Key={"pk": "U#42", "sk": "WATCH#t1"}).get("Item")
    return w


def test_without_reading_the_conversation_is_kept_and_turned_on_later(g, monkeypatch):
    working(g, monkeypatch)
    store.table().put_item(Item={"pk": "U#42", "sk": "GMAIL", "refresh": "r1", "email": "me@gmail.com", "read": False})
    said = g.send("42", EMAIL)
    assert "watched" not in said and "/replies" in said
    [kept] = store.watches("42", "off")
    assert kept["thread"] == "t1" and "gsi_pk" not in kept and store.watches("42") == []
    assert store.due_watches(datetime.now(timezone.utc) + timedelta(days=60)) == []   # nothing for the clock to open
    monkeypatch.setattr(g, "_get", lambda *a, **k: pytest.fail("looked in their mail for it"))
    grant(g, monkeypatch, g.SEND, g.READ)
    g.callback({"state": state(g, True), "code": "c"})                               # they send /replies and allow it
    [on] = store.watches("42")
    assert on["thread"] == "t1" and on["gsi_pk"] == "WATCH" and store.watches("42", "off") == []


def test_each_reply_is_told_once(g, w):
    assert "watched for 14 days" in w.said and w.row()["status"] == "active"
    g.check_watches(w.deps)
    assert not w.opened                                                        # the first look is two minutes after sending
    w.later(3)
    assert w.opened[-1].endswith("/threads/t1?format=full") and w.out == []    # only their own email is in it so far
    assert w.row()["looked"] == store.iso(w.clock[0]) and "told" not in w.row()
    w.thread["messages"] += [mail("m3", labels=("SENT",), when=3),             # what they answered themselves isn't a reply
                             mail("m2", "We will file it by 31 Jan.\r\n\r\nOn Thu, 24 Dec 2026 at 18:00, Me <me@gmail.com> wrote:\r\n> hi", when=2)]
    for _ in range(3):
        w.later()
    assert [e["id"] for e in w.out] == ["reply#42#m2"] and (w.out[0]["type"], w.out[0]["uid"]) == ("email_reply", "42")
    assert (w.out[0]["to"], w.out[0]["subject"]) == ("hr@x.in", "TDS")
    assert "HR <hr@x.in>" in w.out[0]["reply"] and "file it by 31 Jan" in w.out[0]["reply"]
    w.thread["messages"].append(mail("m4", "Form 16A attached. Your verification code is 482913", files=["Form16A.pdf"], when=4))
    w.later()
    assert [e["id"] for e in w.out] == ["reply#42#m2", "reply#42#m4"]          # the next reply is told too, without the first
    assert "Form16A.pdf" in w.out[1]["reply"] and "31 Jan" not in w.out[1]["reply"] and "482913" not in w.out[1]["reply"]
    store.update_watch(w.row(), "ADD told :ids", ids={"m4"})                    # counted twice by two ticks at once: still one
    assert w.row()["told"] == {"m2", "m4"}


def test_watch_ends_closed_and_stays(g, w):
    w.later(3)
    n = len(w.opened)
    w.later(days=g.WATCH_DAYS)
    w.later()
    row = w.row()
    assert len(w.opened) == n and row["status"] == "closed" and "gsi_pk" not in row and row["to"] == "hr@x.in"
    assert store.watches("42") == [] and store.due_watches(w.clock[0] + timedelta(days=60)) == []


def test_deleted_conversation_ends_it_and_reading_taken_back_turns_it_off(g, w, monkeypatch):
    w.fail = http_error(404)
    w.later(3)
    assert w.row()["status"] == "closed"
    w.fail = None
    assert "watched for 14 days" in g.send("42", EMAIL) and w.row()["status"] == "active"   # a second email in the same conversation
    store.table().put_item(Item={"pk": "U#42", "sk": "GMAIL", "refresh": "r2", "email": "me@gmail.com", "read": False})
    n = len(w.opened)
    w.later(3)
    assert w.row()["status"] == "off" and len(w.opened) == n                   # connected again without the box: nothing is opened
    grant(g, monkeypatch, g.SEND, g.READ)
    g.callback({"state": state(g, True), "code": "c"})
    assert w.row()["status"] == "active" and len(w.opened) == n                # allowed again: on by its id, with no search


def test_a_bad_moment_at_google_is_tried_again(g, w, monkeypatch):
    w.thread["messages"].append(mail("m2", "ok", when=2))
    w.fail = http_error(500)
    w.later(3)
    g.check_watches(w.deps)
    assert w.out == [] and len(w.opened) == 1 and w.row()["status"] == "active"   # it waits its turn, not every minute
    w.fail = None
    with monkeypatch.context() as m:                                           # our own client secret is wrong: not theirs to fix
        m.setattr(g, "_post", lambda *a, **k: (_ for _ in ()).throw(http_error(401, b'{"error": "invalid_client"}')))
        w.later()
        with pytest.raises(actions.NotDone, match="on your side"):
            g.send("42", EMAIL)
    assert w.out == [] and w.row()["status"] == "active" and not g.account("42").get("dead") and store.recent_messages("42") == []
    w.later()
    assert [e["id"] for e in w.out] == ["reply#42#m2"]


def test_when_google_stops_accepting_the_sign_in_they_hear_it_once(g, w, monkeypatch):
    w.thread["messages"].append(mail("m2", "ok", when=2))
    refused = lambda *a, **k: (_ for _ in ()).throw(http_error(400, b'{"error": "invalid_grant", "error_description": "Token has been expired or revoked."}'))
    monkeypatch.setattr(g, "_post", refused)                                   # they changed their password
    w.later(3)
    assert w.out == [] and w.row()["status"] == "off" and g.account("42")["dead"] is True
    assert [m["text"] for m in store.recent_messages("42")] == [g.LOST]        # told once, by code: the clock's outbox delivers it
    w.later()
    w.later()
    assert len(store.recent_messages("42")) == 1 and not w.opened              # and nothing is tried again
    assert "stopped accepting" in g.ready("42")
    with pytest.raises(g.Revoked):
        g.send("42", EMAIL)
    grant(g, monkeypatch, g.SEND, g.READ)                                      # they send /replies and allow it again
    g.callback({"state": state(g, True), "code": "c"})
    assert not g.account("42").get("dead") and w.row()["status"] == "active" and g.ready("42") is None
    working(g, monkeypatch)
    w.later(3)
    assert [e["id"] for e in w.out] == ["reply#42#m2"]                         # the reply that came meanwhile is told


def test_a_watch_that_is_gone_is_not_brought_back(g, w, monkeypatch):
    stale = w.row()
    monkeypatch.undo()                                                         # the owner clears someone's data by hand
    store.table().delete_item(Key={"pk": "U#42", "sk": "WATCH#t1"})
    out = []
    g.check(type("D", (), {"enqueue": out.append})(), stale, datetime.now(timezone.utc) + timedelta(minutes=5))
    assert not store.table().get_item(Key={"pk": "U#42", "sk": "WATCH#t1"}).get("Item") and out == []


def test_too_much_at_once_keeps_the_newest_and_a_busy_conversation_is_left_alone(g, w):
    w.thread["messages"] += [mail(f"r{n}", f"reply {n} " + "x" * 5000, when=10 + n) for n in range(5)]
    w.later(3)
    text = w.out[0]["reply"]
    assert "reply 4" in text and "reply 3" in text and "reply 2" not in text and "3 earlier replies are left out" in text
    assert w.row()["told"] == {f"r{n}" for n in range(5)}                      # left out, but not told again later
    w.thread["messages"] += [mail(f"s{n}", "more", when=100 + n) for n in range(g.MAX_TOLD)]
    w.later()
    assert "isn't watched any more" in w.out[-1]["reply"] and w.row()["status"] == "closed"
    w.thread["messages"].append(mail("z", "and more", when=999))
    w.later()
    assert len(w.out) == 2                                                     # a mailing list can't text them all month


def test_a_removed_person_is_not_watched(g, w):
    store.table().put_item(Item={"pk": "MEMBER", "sk": "42", "name": "aman"})
    store.table().put_item(Item=store.watch_item("42", "t2", "x@x.in", "kept off", w.clock[0], w.clock[0] + timedelta(days=14)))
    store.remove_member({"sk": "42"})
    assert store.watches("42") == [] and store.watches("42", "off") == [] and len(store.watches("42", "closed")) == 2
    w.thread["messages"].append(mail("m2", "ok", when=2))
    w.later(3)
    assert w.out == [] and not w.opened


def test_how_a_reply_is_read(g):
    html_only = g._reply(mail("m2", page="<html><head><style>p{color:red}</style></head><body><p>Hi Utsav,</p>"
                                         "<p>TAN is <b>DELA12345B</b>.<br>Thanks &amp; regards</p><table><tr><td>a</td><td>b</td></tr></table></body></html>"))
    assert "Hi Utsav," in html_only and "\nTAN is DELA12345B.\nThanks & regards" in html_only and "color:red" not in html_only and "<p>" not in html_only
    assert "a b" in html_only and g._unhtml("1 < 2 and <b>so on") == "1 < 2 and so on"
    both = g._reply(mail("m2", "the plain words", page="<p>the page</p>", files=["Form16A.pdf", "image001.png"]))
    assert "the plain words" in both and "the page" not in both and "Form16A.pdf, image001.png" in both
    assert "the short preview" in g._reply(mail("m2"))                         # nothing readable: Gmail's preview
    assert "someone" in g._reply({"id": "m9"})                                 # and a message with nothing in it doesn't break the look
    assert "[cut here" in g._reply(mail("m2", "x" * 7000)) and "[cut here" not in g._reply(mail("m2", "x" * 100))
    notes = {"mimeType": "text/plain", "filename": "notes.txt", "body": {"data": b64("an attached file")}}
    assert g._words({"mimeType": "multipart/mixed", "parts": [notes]}, "text/plain") == ""   # an attached .txt isn't the body
    for n in range(1, 9):                                                      # Google's base64 comes with or without its padding
        for data in (b64("x" * n), b64("x" * n).rstrip("=")):
            assert g._words({"mimeType": "text/plain", "body": {"data": data}}, "text/plain") == "x" * n
    started = time.monotonic()                                                 # tags that never close: what stalled the first version
    for nasty in ("<style " * 40000, "<" * 300000, "<p" * 100000, "<style>" + "<" * 200000):
        g._reply(mail("m2", page=nasty))
    assert time.monotonic() - started < 3
    bad = {"id": "m5", "payload": {"headers": "not a list"}, "snippet": "still said"}   # one we can't read doesn't hide the other
    assert "still said" in g._batch([bad, mail("m6", "the good one")]) and "the good one" in g._batch([bad, mail("m6", "the good one")])


def test_an_email_sent_before_ids_were_kept_is_found_exactly(g, monkeypatch):
    now, asked, subject = datetime.now(timezone.utc), [], 'TDS "details" (Nov 2026)'
    def card(to, subject, days_ago, status="done", name="send_email"):
        row = store.act_item("42", name, {"to": to, "subject": subject, "body": "b"}, "text", "send it", to, now - timedelta(days=days_ago))
        store.table().put_item(Item={**row, "status": status})
    card("hr@x.in", subject, 1)
    card("old@x.in", "long ago", 20)                                           # past the two weeks
    card("never@x.in", "not sent", 1, status="open")                           # shown, never approved
    card("x", "a test", 1, name="test")                                        # not an email
    found = {"m9": ("t3", f"Re: {subject}", 9), "t8": ("t8", subject, 8), "t7": ("t7", subject, 7)}  # an answer in someone's thread, then two of ours

    def get(url, token, timeout=10):
        asked.append(urllib.parse.unquote(url))
        if "/messages?" in url:
            return {"messages": [{"id": mid, "threadId": thread} for mid, (thread, _, _) in found.items()]}
        _, said, when = found[url.split("/messages/")[1].split("?")[0]]
        return {"internalDate": str(when), "payload": {"headers": [{"name": "Subject", "value": said}, {"name": "To", "value": "HR <HR@x.in>"}]}}
    monkeypatch.setattr(g, "_get", get)
    grant(g, monkeypatch, g.SEND, g.READ)
    connect = lambda: g.callback({"state": state(g, True), "code": "c"})
    connect()
    assert sum("/messages?" in a for a in asked) == 1 and 'in:sent to:hr@x.in subject:"TDS  details  (Nov 2026)" after:' in asked[0]
    [watch] = store.watches("42")
    assert (watch["thread"], watch["to"], watch["subject"]) == ("t7", "hr@x.in", subject)   # the same words in a "Re:" don't count; the first of ours does
    assert store.parse(watch["until"]) < now + timedelta(days=g.WATCH_DAYS)                # two weeks from when it was sent, not from now
    store.update_watch(watch, "ADD told :ids", ids={"m9"})
    n = len(asked)
    connect()                                                                  # connecting again doesn't search again, or forget what was told
    assert len(asked) == n and store.watches("42")[0]["told"] == {"m9"}
    store.stop_watch(store.watches("42")[0], "off")                            # they took reading back for a while
    connect()
    [watch] = store.watches("42")
    assert watch["told"] == {"m9"} and watch["gsi_pk"] == "WATCH" and len(asked) == n and store.due_watches(now + timedelta(minutes=5)) != []

    monkeypatch.setattr(g, "_get", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    card("slow@x.in", "google is slow today", 0)
    assert connect() == ("42", "me@gmail.com") and g.account("42")["read"] is True   # connected all the same
