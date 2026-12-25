"""Email from their own Gmail. /gmail gives them a Google sign-in link; Google sends them back to /gmail on our address with a
code, which becomes a refresh token kept in their own row. Sending needs gmail.send. Reading (gmail.readonly, which Google grants
for the whole mailbox) is asked for only by the link /replies gives. It has its own link so that Google refusing an
unverified app that permission can't stop anyone connecting to send.

Every email sent leaves a row with the id of the conversation it started. With reading allowed, the clock opens that conversation
for WATCH_DAYS and a reply is passed on; no other mail is opened. Without it the row is kept off, and allowing reading turns it on.

The OAuth client comes from SSM (google_client_id, google_client_secret). No client set up: /gmail says so and nothing breaks."""
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from . import actions, guard, store

API = "https://gmail.googleapis.com/gmail/v1/users/me"
SEND = "https://www.googleapis.com/auth/gmail.send"
READ = "https://www.googleapis.com/auth/gmail.readonly"
ADDRESS = re.compile(r"[^@\s,<>]+@[^@\s,<>]+\.[a-z]{2,}", re.I)
LINK_MINUTES = 15
WATCH_DAYS = 14
log = logging.getLogger("orbit")
FIRST_LOOK = timedelta(minutes=2)    # a bounce or an auto-reply comes back within seconds
CHECK_EVERY = timedelta(minutes=15)  # ponytail: polled from the clock; Gmail push (users.watch + Pub/Sub) if many threads are watched
MAX_TOLD = 20  # replies passed on from one conversation before it's left alone: a mailing list or a ticket system would go on for ever
# what the model is told after a send, so it never promises a reply it can't see
WATCHED = (f". Replies to it are watched for {WATCH_DAYS} days: one that comes is shown to you, and you tell them then. "
           "So close any job you made to ask them whether a reply came")
UNWATCHED = (". You won't see a reply to it, because they didn't let you read their mail. If they asked to be told about a reply, say now that "
             "you can't see one, and that sending /replies and allowing it turns that on, for this email too. "
             "If they didn't ask, don't bring it up")
LOST = ("google has stopped letting me into your gmail. that happens when the password changes or the permission is removed. "
        "i can't send email for you or see replies until you send /replies and allow it again")
BLOCKS = {"p", "div", "br", "tr", "li", "table", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}


class Revoked(actions.NotDone):
    """Google no longer accepts their sign-in: a changed password, a removed permission, six months unused. Theirs to fix, with /gmail."""


def _redirect():
    return os.environ["PUBLIC_URL"].rstrip("/") + "/gmail"


def _sign(text):
    return hmac.new(os.environ["TELEGRAM_WEBHOOK_SECRET"].encode(), text.encode(), hashlib.sha256).hexdigest()[:32]


def link(uid, read=False):
    """The sign-in link for one person. The state says who it's for, until when and whether reading was asked for, signed, so nobody
    can attach their Google to someone else. read: also ask for the box that lets replies be watched."""
    if not os.environ.get("GOOGLE_CLIENT_ID"):
        return None
    state = f"{uid}.{int(time.time()) + LINK_MINUTES * 60}.{'r' if read else 's'}"
    q = {"client_id": os.environ["GOOGLE_CLIENT_ID"], "redirect_uri": _redirect(), "response_type": "code",
         "scope": f"openid email {SEND}" + (f" {READ}" if read else ""),
         "access_type": "offline", "prompt": "consent", "state": f"{state}.{_sign(state)}"}
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(q)


def _post(url, data=None, token=None, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/json" if body is not None else "application/x-www-form-urlencoded",
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def _get(url, token, timeout=10):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}), timeout=timeout) as r:
        return json.loads(r.read())


def _client():
    return {"client_id": os.environ["GOOGLE_CLIENT_ID"], "client_secret": os.environ["GOOGLE_CLIENT_SECRET"]}


def callback(query):
    """Google's redirect. Returns (uid, their address) once it's kept, or raises ValueError with what to show them."""
    if query.get("error"):
        raise ValueError("you didn't allow it, so nothing changed")
    uid, ends, asked, sig = ((query.get("state") or "").split(".") + [""] * 4)[:4]
    if not (uid and ends.isdigit() and asked in ("r", "s") and hmac.compare_digest(sig, _sign(f"{uid}.{ends}.{asked}"))):
        raise ValueError("this link isn't one of ours")
    if int(ends) < time.time():
        raise ValueError("this link ran out. send /gmail again for a new one")
    got = _post("https://oauth2.googleapis.com/token", {**_client(), "code": query.get("code", ""), "redirect_uri": _redirect(),
                                                        "grant_type": "authorization_code"})
    log.info("gmail sign-in for %s: scopes %s, refresh token %s", uid, got.get("scope"), bool(got.get("refresh_token")))
    if "gmail.send" not in got.get("scope", ""):  # Google's screen shows it as a box that starts unticked
        raise ValueError("the 'Send email on your behalf' box wasn't ticked, so I can't send. send /gmail again and tick that box before Continue")
    if not got.get("refresh_token"):
        raise ValueError("google didn't give a lasting sign-in. remove this app at myaccount.google.com/permissions, then send /gmail again")
    # ponytail: the id_token comes straight from Google over TLS, so its claims are read without checking the signature
    claims = json.loads(base64.urlsafe_b64decode(got["id_token"].split(".")[1] + "=="))
    read, now = READ in got.get("scope", "").split(), datetime.now(timezone.utc)
    store.table().put_item(Item={"pk": f"U#{uid}", "sk": "GMAIL", "refresh": got["refresh_token"], "email": claims.get("email", ""),
                                 "read": read, "missed": asked == "r" and not read, "at": store.iso(now)})  # missed: asked to read, box left unticked
    if read and got.get("access_token"):
        try:  # they're connected either way; this only widens what's watched
            adopt(uid, got["access_token"], now)
        except Exception:
            log.exception("connected, but couldn't pick up the emails already sent")
    return uid, claims.get("email", "")


def account(uid):
    return store.table().get_item(Key={"pk": f"U#{uid}", "sk": "GMAIL"}, ConsistentRead=True).get("Item")  # read right after it's written


def ready(uid):
    row = account(uid)
    if not row or row.get("dead"):
        return (("google has stopped accepting their gmail sign-in" if row else "their gmail isn't connected")
                + ", so you can't show them an email yet. Tell them to send /gmail and allow it, "
                  "then ask you again. Don't write the email out for them to copy instead unless they ask")


def card(a):
    to = [t.strip() for t in re.split(r"[,;\s]+", a["to"]) if t.strip()]
    if not to or len(to) > 5 or not all(ADDRESS.fullmatch(t) for t in to):
        raise ValueError("'to' needs one to five full email addresses they gave you, like name@gmail.com. If you don't have one, ask them")
    if not a.get("subject", "").strip() or not a.get("body", "").strip():
        raise ValueError("it needs a subject and a body")
    return f"to {', '.join(to)}\nsubject: {a['subject'].strip()}\n\n{a['body'].strip()}\n\nsend it?", "send it"


def _token(row):
    try:
        return _post("https://oauth2.googleapis.com/token", {**_client(), "refresh_token": row["refresh"], "grant_type": "refresh_token"})["access_token"]
    except urllib.error.HTTPError as e:
        if e.code not in (400, 401):
            raise
        try:
            why = e.read().decode("utf-8", "replace")
        except Exception:
            why = ""
        if "invalid_grant" in why:  # they took the permission back, changed their password, or six months unused
            raise Revoked("google stopped letting me send from their gmail. They need to send /gmail and allow it again")
        # anything else is ours (a wrong client secret, say): never tell them to connect again for that
        raise actions.NotDone("couldn't sign in to their gmail just now, so it did not go. The fault is on your side, not theirs: they can try again later")


def send(uid, a):
    row = account(uid)
    if not row:
        raise actions.NotDone("their gmail isn't connected any more")
    try:
        token = _token(row)
    except Revoked:
        lost(uid, datetime.now(timezone.utc), tell=False)  # this send's outcome tells them
        raise
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = row["email"], a["to"], a["subject"].strip()
    msg.set_content(a["body"].strip())
    try:
        sent = _post(f"{API}/messages/send", token=token, body={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()})
    except urllib.error.HTTPError as e:
        if e.code == 400:  # gmail refused it before sending: a bad address, usually
            raise actions.NotDone("gmail refused it: " + e.read().decode()[:200])
        raise
    reading, watching = bool(row.get("read")), False
    if sent.get("threadId"):
        try:  # it went out: a row that can't be saved must not make the send look unsure
            now = datetime.now(timezone.utc)
            store.start_watch(store.watch_item(uid, sent["threadId"], a["to"], a["subject"].strip(), now, now + timedelta(days=WATCH_DAYS),
                                               now + FIRST_LOOK if reading else None))
            watching = reading
        except Exception:
            log.exception("sent, but couldn't keep the conversation's id")
    return f"the email went out to {a['to']} from {row['email']}" + (
        WATCHED if watching else UNWATCHED if not reading else ". You won't see a reply to it: watching for one didn't start")


# ---- replies to what Orbit sent ------------------------------------------------

def lost(uid, now, tell=True):
    """Google no longer accepts their sign-in. Nothing is looked at any more, every turn is told so (the row says dead), and they
    hear it once: without this the watcher would fail quietly for two weeks while the model went on saying "no reply yet"."""
    try:
        store.table().update_item(Key={"pk": f"U#{uid}", "sk": "GMAIL"}, ConditionExpression="attribute_exists(pk)",
                                  UpdateExpression="SET dead = :t", ExpressionAttributeValues={":t": True})
    except store.table().meta.client.exceptions.ConditionalCheckFailedException:
        return
    for w in store.watches(uid):
        store.stop_watch(w, "off")  # kept: allowing it again turns them back on
    if tell:
        try:  # needs no model; the clock's outbox delivers it within a minute or two
            store.commit([store.message_item(uid, "assistant", LOST, now, seq=1)], f"gmail-lost#{uid}#{store.iso(now)[:10]}", now)
        except store.Duplicate:
            pass


def adopt(uid, token, now):
    """They just allowed reading. Conversations kept while it was off are turned on by their id. An email sent before those ids were
    kept (before 25 Dec 2026) is looked for once in their Sent mail, and taken only if its recipient and whole subject are the same."""
    rows = store.watches(uid, None)
    for w in rows:
        if w["status"] == "off" and store.parse(w["until"]) > now:
            store.resume_watch(w, now + FIRST_LOOK)
    known, started = {(w["to"], w["subject"]) for w in rows}, time.monotonic()
    late = lambda: time.monotonic() - started > 6  # their browser is waiting on this page, and the Lambda behind it has 15 seconds
    # ponytail: delete this loop after 8 Jan 2027; by then every email inside the two weeks has its row
    for act in store.done_acts(uid, "send_email", now - timedelta(days=WATCH_DAYS)):
        a, shown = json.loads(act["args"]), store.parse(act["at"])
        to, subject = re.split(r"[,;\s]+", a["to"].strip())[0], a["subject"].strip()
        if (a["to"], subject) in known or late():
            continue
        q = f'in:sent to:{to} subject:"{subject.replace(chr(34), " ")}" after:{int(shown.timestamp()) - 60}'  # sent after it was shown
        found, mine = _get(f"{API}/messages?maxResults=3&q={urllib.parse.quote(q)}", token, timeout=4).get("messages") or [], []
        for m in found:  # the search matches words, so "Re: December payslip" would pass for "payslip": the headers decide
            if late():
                break
            got = _get(f"{API}/messages/{m['id']}?format=metadata&metadataHeaders=Subject&metadataHeaders=To", token, timeout=4)
            h = {x["name"].lower(): x["value"] for x in (got.get("payload") or {}).get("headers") or []}
            if h.get("subject", "").strip() == subject and to.lower() in h.get("to", "").lower():
                mine.append((m["id"] != m["threadId"], int(got.get("internalDate") or 0), m["threadId"]))
        if mine:  # one that started its conversation, and of those the first sent after the card
            store.start_watch(store.watch_item(uid, min(mine)[2], a["to"], subject, shown, shown + timedelta(days=WATCH_DAYS), now + FIRST_LOOK))
            known.add((a["to"], subject))


def check_watches(deps):
    """From the clock: each watched conversation that's due is opened, and a new reply goes to the model to tell them."""
    now = deps.now()
    for w in store.due_watches(now):
        try:
            check(deps, w, now)
        except Exception:  # Google hiccuped: the next look tries again
            log.exception("couldn't check %s for replies", w["sk"])


def check(deps, w, now):
    row = account(w["uid"])
    if now > store.parse(w["until"]):
        return store.stop_watch(w, "closed")  # ponytail: ends without a word; say "no reply came" here if they'd rather hear it
    if not row or not row.get("read") or row.get("dead"):  # they connected again without the read box
        return store.stop_watch(w, "off")
    if not store.update_watch(w, "SET gsi_sk = :n", n=store.iso(now + CHECK_EVERY)):  # before the look, so one that fails waits its turn
        return
    try:
        thread = _get(f"{API}/threads/{w['thread']}?format=full", _token(row))
    except Revoked:
        return lost(w["uid"], now)
    except urllib.error.HTTPError as e:
        if e.code == 404:  # they deleted the conversation
            return store.stop_watch(w, "closed")
        raise
    # Orbit's email started this conversation, so everything in it that they didn't send is a reply (a bounce too)
    told = set(w.get("told") or ())
    new = sorted((m for m in thread.get("messages") or [] if m["id"] not in told and not {"SENT", "DRAFT"} & set(m.get("labelIds") or [])),
                 key=lambda m: int(m.get("internalDate") or 0))
    if not new:
        return store.update_watch(w, "SET looked = :t", t=store.iso(now))
    ids = {m["id"] for m in new}
    full = len(told | ids) >= MAX_TOLD
    text = _batch(new) + (f"\n\n[That makes {len(told | ids)} replies in this conversation, so it isn't watched any more. Tell them that too.]"
                          if full else "")
    deps.enqueue({"id": f"reply#{w['uid']}#{new[-1]['id']}", "type": "email_reply", "uid": w["uid"], "to": w["to"], "subject": w["subject"],
                  "reply": guard.redact(text)[0]})
    store.update_watch(w, "SET looked = :t ADD told :ids", t=store.iso(now), ids=ids)  # after the hand-off: a repeat is the same event
    if full:
        store.stop_watch(w, "closed")


def _batch(new, room=12000):
    """The new messages as one text, oldest first. When there's too much it's the oldest that are left out, and the text says so."""
    kept = []
    for m in reversed(new):
        try:
            text = _reply(m)
        except Exception:  # one message we can't read mustn't hide the others
            log.exception("couldn't read a reply")
            text = "from someone:\n" + html.unescape(m.get("snippet") or "a message that couldn't be read")
        if kept and len(text) > room:
            break
        kept.insert(0, text[:room])
        room -= len(text)
    left = len(new) - len(kept)
    return (f"[{left} earlier repl{'y is' if left == 1 else 'ies are'} left out here for length. Say so: they're in Gmail.]\n\n" if left else "") + "\n\n".join(kept)


def _parts(part):
    yield part
    for p in part.get("parts") or []:
        yield from _parts(p)


def _words(payload, mime):
    """The first part of this type that isn't an attached file, as text."""
    for p in _parts(payload):
        data = (p.get("body") or {}).get("data")
        if p.get("mimeType") == mime and data and not p.get("filename"):
            # Gmail hands the text back as UTF-8 whatever charset the part names (seen in practice, not in Google's docs)
            return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")[:200_000]
    return ""


def _unhtml(page):
    """The words of an HTML email, in one pass. Regexes over tags are quadratic on tags that never close, which a sender could use to
    stall the clock; this takes the same time whatever they send."""
    first, *rest = page.split("<")
    out, skip = [first], ""
    for s in rest:
        tag, closed, text = s.partition(">")
        name = (re.match(r"/?\s*([a-z][a-z0-9]*)", tag.strip().lower()) or [None, ""])[1] if closed else ""
        if skip:  # inside <style>, <script> or <head>: nothing counts until it closes
            if name == skip and tag.lstrip().startswith("/"):
                skip = ""
                out.append(text)
        elif not closed:
            out.append("<" + s)  # a "<" that opens nothing is just a character
        elif name in ("script", "style", "head") and not tag.lstrip().startswith("/"):
            skip = name
        else:
            out.append(("\n" if name in BLOCKS else " " if name in ("td", "th") else "") + text)
    return html.unescape("".join(out))


def _reply(m):
    """One message as the model reads it: who, when, its words, what's attached. Plain text if it has any, else its HTML without the tags.
    Quoted history stays in: the model is told to skip it, and an answer written between quoted lines would be lost by cutting."""
    payload = m.get("payload") or {}
    h = {x["name"].lower(): x["value"] for x in payload.get("headers") or []}
    body = _words(payload, "text/plain")
    if not body.strip():
        body = _unhtml(_words(payload, "text/html"))
    body = re.sub(r"\n\s*\n+", "\n\n", re.sub(r" *\n *", "\n", re.sub(r"[ \t\r\xa0]+", " ", body))).strip() or html.unescape(m.get("snippet") or "")
    files = [p["filename"] for p in _parts(payload) if p.get("filename")]
    return (f"from {h.get('from', 'someone')}, {h.get('date', 'date unknown')}:\n{body[:6000]}"
            + ("\n[cut here: it goes on, in Gmail]" if len(body) > 6000 else "")
            + (f"\n[attached, and not opened: {', '.join(files)}]" if files else ""))


SCHEMA = {"name": "send_email", "description": actions.ASKS_FIRST + (
    "Sends an email from their own Gmail, in their name. Write it the way they'd write it themselves and sign it with their name if you know it. "
    "Put in only what they asked for: no plans, dates or promises they didn't mention. If a line they gave you could mean two things, ask first. "
    "For an email at a later time, set a timer and call this when it's due. "
    "Replies: whether you'll see one depends on a box they ticked or left when they connected Gmail, and you learn which only from the result "
    f"after it's sent. Watched: a reply is shown to you within a quarter of an hour of coming, for {WATCH_DAYS} days, and you tell them then. "
    "Not watched: you can't see their mail at all, so never say you'll tell them when a reply comes, and a job can only ask them whether one came."),
    "input_schema": {"type": "object", "properties": {
        "to": {"type": "string", "description": "Email addresses they gave you or you saved, comma separated."},
        "subject": {"type": "string"}, "body": {"type": "string"}}, "required": ["to", "subject", "body"]}}


def page_for(query):
    """What the browser shows after Google sends them back, and who to tell (or None)."""
    try:
        uid, email = callback(query)
        row = account(uid) or {}
        more = (" It will also tell you when someone replies to an email it sent." if row.get("read") else
                " The box for seeing your email wasn't ticked, so it can't tell you about replies. Send /replies again and tick both if you want that."
                if row.get("missed") else "")
        return f"<h1>Done</h1><p>Orbit can now send email from {html.escape(email)} after you say yes.{more} You can close this.</p>", uid, email
    except ValueError as e:
        return f"<h1>Not connected</h1><p>{html.escape(str(e))}</p>", None, None
    except urllib.error.HTTPError:  # an old or reused code
        return "<h1>Not connected</h1><p>google didn't accept that. send /gmail again for a new link</p>", None, None


actions.RUN["send_email"] = actions.Action(card, lambda a: a["to"].lower(), send, ready)
actions.SCHEMAS.append(SCHEMA)
