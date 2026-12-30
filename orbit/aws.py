"""Lambda entry points. Secrets come from SSM at cold start; nothing secret is in env vars or Terraform state."""
import base64
import dataclasses
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager

import boto3

from botocore.config import Config
from datetime import datetime, timezone
from functools import cache

from . import agent, calls, clock, gmail, store, web
from .sarvam import Sarvam, aloud, form, read_file
from .sarvam import speak as say_it

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger("orbit")
_sqs = boto3.client("sqs")

_ssm = boto3.client("ssm")
SHARED = ("monid_api_key", "sarvam_api_key", "sarvam_calls", "sarvam_calls_key")  # the original bot's too; the rest is this bot's own
for _name, _var in (("monid_api_key", "MONID_API_KEY"), ("telegram_bot_token", "TELEGRAM_BOT_TOKEN"),
                    ("telegram_webhook_secret", "TELEGRAM_WEBHOOK_SECRET"), ("telegram_pair_code", "TELEGRAM_PAIR_CODE"),
                    ("sarvam_api_key", "SARVAM_API_KEY"), ("public_url", "PUBLIC_URL"), ("admin_key", "ADMIN_KEY"),
                    ("google_client_id", "GOOGLE_CLIENT_ID"), ("google_client_secret", "GOOGLE_CLIENT_SECRET"),
                    ("sarvam_calls", "SARVAM_CALLS"), ("sarvam_calls_key", "SARVAM_CALLS_KEY")):
    if _var not in os.environ:
        try:
            os.environ[_var] = _ssm.get_parameter(Name=f"/orbit{'' if _name in SHARED else '-sarvam'}/{_name}", WithDecryption=True)["Parameter"]["Value"]
        except _ssm.exceptions.ParameterNotFound:
            if _name in ("monid_api_key", "sarvam_api_key"):  # nothing works without these
                raise


def enqueue(ev):
    if ev["type"] == "research":
        _sqs.send_message(QueueUrl=os.environ["RESEARCH_QUEUE"], MessageBody=json.dumps(ev))
    else:  # FIFO, one group per user: their events run one at a time, in order
        _sqs.send_message(QueueUrl=os.environ["CHAT_QUEUE"], MessageBody=json.dumps(ev), MessageGroupId=ev["uid"],
                          MessageDeduplicationId=hashlib.sha256(ev["id"].encode()).hexdigest())


def tg(method, timeout=15, **params):
    req = urllib.request.Request(f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}",
                                 data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)["result"]


def tg_file(method, field, name, mime, data, **params):
    body, kind = form(params, name, mime, data, field=field)
    req = urllib.request.Request(f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}", data=body, headers={"Content-Type": kind})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)["result"]


def hint(uid, method, **params):
    """A small sign on their phone (a reaction, "typing"): worth a short wait, and never worth failing for."""
    try:
        tg(method, timeout=2, chat_id=int(uid), **params)
    except Exception:
        log.warning("%s failed", method)


def send(uid, text, choices=None):
    if not uid.lstrip("-").isdigit():  # test users, not Telegram chats: their texts are the only ones written to the log
        log.info("to %s: %s%s", uid, text, "".join(f" [{label}]" for label, _ in choices or []))
        return "log-" + uuid.uuid4().hex
    log.info("to %s: %d characters", uid, len(text))
    try:
        if choices:  # Telegram's version of a card: one message with the choices as buttons under it
            buttons = [[{"text": label, "callback_data": data} for label, data in choices]]
            return str(say(int(uid), text, reply_markup={"inline_keyboard": buttons})["message_id"])
        return post(uid, text)
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
        log.warning("%s has blocked the bot", uid)  # counted as sent, or the clock would try again every minute for good
        return "blocked"


def post(uid, text):
    parts = [p.strip() for p in text.split("\n\n") if p.strip()] or [text]  # a blank line means a separate text, like people send
    if agent.long(text):  # a plan is one message, unless Telegram's 4096 characters make it two
        whole, parts = parts, []
        for p in whole:
            if parts and len(parts[-1]) + len(p) < 3900:
                parts[-1] += "\n\n" + p
            else:
                parts.append(p)
    # ponytail: if a later part fails, the clock's retry sends the earlier parts again; track sent parts if that ever shows up
    return str([say(int(uid), p) for p in parts][-1]["message_id"])


def say(chat, part, **extra):
    try:
        return tg("sendMessage", chat_id=chat, text=linked(part[:4000]), parse_mode="HTML", link_preview_options={"is_disabled": True}, **extra)
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        return tg("sendMessage", chat_id=chat, text=part[:4096], **extra)  # Telegram refused the formatting: the words still have to arrive


LINK = re.compile(r"\[([^\]\n]{1,60})\]\((https?://[^\s)]+)\)|(https?://[^\s<>\"']{50,})")


def linked(text):
    """Telegram's form of the text: [a few words](address) becomes a link under those words, and a long bare address
    hides behind its site's name; everything else is plain."""
    out, last = "", 0
    for m in LINK.finditer(text):
        url = m[2] or m[3].rstrip(".,)")
        words = m[1] or re.sub(r"^www\.", "", urllib.parse.urlsplit(url).netloc)
        out += html.escape(text[last:m.start()], quote=False) + f'<a href="{html.escape(url)}">{html.escape(words, quote=False)}</a>'
        last = m.start() + (len(m[0]) if m[2] else len(url))
    return out + html.escape(text[last:], quote=False)


OWNER = {"pk": "CONFIG", "sk": "telegram_owner"}
BURST = 8  # seconds: texts closer together than this are answered as one


def command(uid, text, name, now, event_id):
    """The owner's own commands, answered by code. None: an ordinary text."""
    word, _, rest = text.partition(" ")
    who = " ".join(rest.lower().split())[:30]
    if word == "/invite":
        if not who:
            return "who's it for? write it like /invite aman"
        if any(m["name"] == who for m in store.members()):
            return f"there's already a {who} here, give this one another name"
        code = store.add_invite(who, name, now)
        return f"send {who} this link. it only works once, and it's good for a week\n\nhttps://t.me/{tg('getMe')['username']}?start={code}"
    if word == "/people":
        here = [f"{m['name']} is in since {store.parse(m['at']):%d %b}" for m in store.members()]
        late = [f"{i['name']} hasn't joined yet" if i["expires"] > now.timestamp() else f"{i['name']}'s link ran out" for i in store.open_invites()]
        return "\n".join(here + late) or "nobody yet. add someone with /invite and their name"
    if word == "/remove":
        row = next((m for m in store.members() if m["name"] == who), None)
        if not row:
            return f"no {who or 'name'} here, /people shows who is"
        store.remove_member(row)
        return f"{who} is out, nothing more goes to them"
    if word == "/test":  # shows the owner a button on their own phone
        try:
            agent.offer(DEPS, uid, "test", {}, event_id)
        except store.Duplicate:
            pass
        return ""


def join(uid, text, now, event_id):
    """Someone new. A live code lets them in; a used or old one gets a word, and anything else gets no answer at all."""
    code = text.removeprefix("/start").strip()
    invite = store.get_invite(code) if re.fullmatch(r"[a-z]{12}", code) else None
    if not invite:
        return log.warning("ignored a message from chat %s", uid)
    hello = agent.welcome(uid, invite["by"], now)
    if store.redeem(invite, uid, hello, event_id, now):
        agent.deliver(DEPS, hello[1])
    else:
        tg("sendMessage", chat_id=int(uid), text=f"that link's not working anymore, ask {invite['by']} for a new one")


def tap(q):
    """A button under a card. The app's part ends here: the queue gets the same event any chat app would send."""
    chat = (q.get("message") or {}).get("chat") or {}
    uid, (answer, _, token) = str(chat.get("id")), (q.get("data") or "").partition(":")
    ours = chat.get("type") == "private" and str(q["from"]["id"]) == uid and allowed(uid)
    row = store.get_act(uid, token) if ours and token else None
    note = "that one's old now, ask me again"
    if row and answer in ("yes", "no") and agent.actions.state(row, datetime.now(timezone.utc)) == "open":
        enqueue({"id": f"act#{token}", "type": "tap", "uid": uid, "token": token, "answer": answer})  # one id for both buttons: the first tap wins
        note = "on it" if answer == "yes" else "ok, left it"
    elif row and row["status"] in ("running", "done"):
        note = "already done"
    for method, params in (("answerCallbackQuery", {"callback_query_id": q["id"], "text": note}),
                           ("editMessageReplyMarkup", {"chat_id": chat.get("id"), "message_id": (q.get("message") or {}).get("message_id")}),
                           *([("sendChatAction", {"chat_id": chat.get("id"), "action": "typing"})] if note == "on it" else [])):
        try:
            tg(method, **params)
        except Exception:
            log.warning("%s failed", method)


def allowed(uid):
    owner = store.table().get_item(Key=OWNER).get("Item") or {}
    return uid == owner.get("uid") or store.member(uid)


def webhook(event, _ctx):
    """Telegram, through the Lambda's URL. Only the paired owner and the people they invited get through; replies go out through
    the queue like any turn. The same address serves the payment pages and the owner's cost page."""
    if (event.get("rawPath") or "").rstrip("/") == "/gmail":  # Google sending them back after /gmail
        body, uid, email = gmail.page_for(event.get("queryStringParameters") or {})
        if uid:
            row, watch = gmail.account(uid) or {}, ""
            if row.get("read"):
                sent = ", ".join(dict.fromkeys(w["to"] for w in store.watches(uid)))  # what it sent for them in the last two weeks
                watch = ", and tell you when someone replies to one i sent" + (f". watching now: the ones to {sent}" if sent else "")
            elif row.get("missed"):
                watch = (". the box for seeing your email wasn't ticked, so i can't tell you about replies. "
                         "send /replies again and tick both if you want that")
            tg("sendMessage", chat_id=int(uid), text=f"gmail's connected ({email}). i'll always show you an email and wait for your yes before it goes{watch}")
        return web.reply(200, web.page("Orbit", body))
    if (shown := web.route(event)) is not None:
        return shown
    if (event.get("headers") or {}).get("x-telegram-bot-api-secret-token") != os.environ["TELEGRAM_WEBHOOK_SECRET"]:
        return {"statusCode": 401}
    body = event.get("body") or "{}"
    update = json.loads(base64.b64decode(body) if event.get("isBase64Encoded") else body)
    if update.get("callback_query"):
        tap(update["callback_query"])
        return {"statusCode": 200}
    msg, now, event_id = update.get("message") or {}, datetime.now(timezone.utc), f"tg-{update['update_id']}"
    if (msg.get("chat") or {}).get("type") != "private":
        return {"statusCode": 200}
    uid, text = str(msg["chat"]["id"]), msg.get("text") or msg.get("caption")
    owner = store.table().get_item(Key=OWNER).get("Item")
    if not owner:  # the first chat to open the pairing link becomes the owner, for good
        if text == f"/start {os.environ['TELEGRAM_PAIR_CODE']}":
            store.table().put_item(Item={**OWNER, "uid": uid}, ConditionExpression="attribute_not_exists(pk)")
            tg("sendMessage", chat_id=int(uid), text="all set, what do you need")
        return {"statusCode": 200}
    if uid != owner["uid"] and not store.member(uid):
        join(uid, text or "", now, event_id)
        return {"statusCode": 200}
    if (text or "").split()[:1] in (["/gmail"], ["/replies"]):
        # /replies also asks to read their mail. One word, because Telegram makes a command tappable and a tap on "/gmail replies" sent
        # only "/gmail". Plain /gmail asks too for someone who already allowed that: connecting again keeps it
        read = (text.split()[0] == "/replies" or any(w.lower().startswith(("repl", "read")) for w in text.split()[1:])
                or bool((gmail.account(uid) or {}).get("read")))
        url = gmail.link(uid, read)
        unverified = f"\n\ngoogle will say it hasn't verified the app yet: tap Advanced, then Go to\n\n{url}"
        tg("sendMessage", chat_id=int(uid), link_preview_options={"is_disabled": True},
           text="email isn't set up on my side yet" if not url else
           "tap this and tick both boxes, the one to send email and the one to see your email, then Continue. i only open replies to emails "
           "i sent for you, and nothing goes without your yes" + unverified if read else
           "tap this, tick the 'Send email on your behalf' box, then Continue. it can only send, it can't read your mail, and nothing goes "
           "without your yes" + unverified + "\n\nwant me to tell you when someone replies to an email i sent? send /replies instead")
        return {"statusCode": 200}
    if uid == owner["uid"] and text and (answer := command(uid, text, (msg.get("from") or {}).get("first_name", "a friend").lower(), now, event_id)) is not None:
        if answer:
            tg("sendMessage", chat_id=int(uid), text=answer, link_preview_options={"is_disabled": True})
        return {"statusCode": 200}
    if (msg.get("contact") or {}).get("phone_number"):  # someone from their phone book: how a number is given on a phone, so it reads as typed
        c = msg["contact"]
        # a Telegram user's number starts with its country code, and may come without the +: 6591234567 would pass for an Indian mobile
        plus = "+" if c.get("user_id") and not c["phone_number"].startswith("+") else ""
        text = f"[shared a contact] {' '.join(filter(None, (c.get('first_name'), c.get('last_name'))))}: {plus}{c['phone_number']}"
    if (text or "").startswith("/start"):  # Telegram's own start button, or an invite they don't need
        text = "hi"
    if text:  # a calendar's secret address is kept before the text goes on the queue, where a failed turn would leave it
        text = agent.keep_calendar(uid, text, now)
    ev = {"id": event_id, "type": "message", "uid": uid, "n": update["update_id"], "at": time.time(),
          "text": text or "[they sent something that isn't text, which you can't open]"}
    file = attachment(msg)
    if file:  # the worker fetches it; a later turn can too, since the event and the stored text carry where it is
        ok = file["mime"] in READABLE and file.get("size", 0) <= FILE_LIMIT
        ev["text"] = ((f"[sent a photo]" if file["kind"] == "photo" else f"[sent a document: {file['name']}]") if ok
                      else f"[sent a file you can't open: {file['name']}]") + (f" {text}" if text else "")
        if ok:
            ev["file"] = file
    voice = msg.get("voice") or msg.get("audio")
    if voice and not text:  # the worker turns it into text; this hook has to answer Telegram fast
        ev.update(text="[a voice note]", voice=voice["file_id"], seconds=voice.get("duration", 0),
                  mime=voice.get("mime_type", "audio/ogg"))
    if msg.get("message_id"):
        ev["message_id"] = msg["message_id"]
    enqueue(ev)
    store.table().put_item(Item={"pk": "INBOX", "sk": uid, "n": ev["n"]})  # their newest text, after it's safely queued
    if msg.get("message_id"):  # "seen", at once. A reaction and not a text: a stored text would count as the answer (messages() and answered() in agent.py)
        hint(uid, "setMessageReaction", message_id=msg["message_id"], reaction=[{"type": "emoji", "emoji": "👀"}])
    hint(uid, "sendChatAction", action="typing")
    return {"statusCode": 200}


READABLE = {"image/jpeg", "image/png", "image/tiff", "application/pdf",  # what Sarvam's Document AI takes
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
FILE_LIMIT = 10_000_000


def attachment(msg):
    """The photo or document on a Telegram message: where it is, not its bytes."""
    if msg.get("photo"):  # Telegram offers several sizes; the largest under 4 MB reads best
        best = max(msg["photo"], key=lambda p: p.get("file_size", 0) if p.get("file_size", 0) <= 4_000_000 else -1)
        return {"id": best["file_id"], "mime": "image/jpeg", "name": "photo.jpg", "kind": "photo"}
    doc = msg.get("document")
    return doc and {"id": doc["file_id"], "mime": doc.get("mime_type", ""), "name": doc.get("file_name", "file"), "kind": "document",
                    "size": doc.get("file_size", 0)}


def download(file_id, limit=FILE_LIMIT):
    path = tg("getFile", file_id=file_id)["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{path}", timeout=30) as resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file too large")
    return data, path


def fetch(meta):
    try:
        return download(meta["id"])[0]
    except Exception:
        log.exception("couldn't fetch a file they sent")


def read(uid, meta, data):
    try:
        words, pages = read_file(meta["name"], meta["mime"], data)
    except Exception:
        log.exception("couldn't read a file they sent")
        return None
    try:
        store.add_cost(datetime.now(timezone.utc), "sarvam", pages * SARVAM_USD_PER_PAGE, uid)
    except Exception:
        log.exception("couldn't log a file's cost")
    return words


CAPTION = 900  # Telegram takes 1024 characters under a voice note; a longer reply stays text, and would be a minute of talk


def speak(uid, text):
    """The reply as a voice note with its words under it. None when that didn't work, for any reason: it goes out as text then."""
    if len(text) > CAPTION:
        return None
    try:
        words, language, resp = aloud(text)
        audio = say_it(words, language)
        if not uid.lstrip("-").isdigit():  # test users, as in send()
            log.info("voice note to %s: %d bytes, %s: %s", uid, len(audio), language, words)
            sent = "log-" + uuid.uuid4().hex
        else:
            sent = str(tg_file("sendVoice", "voice", "orbit.ogg", "audio/ogg", audio, chat_id=uid, caption=linked(text), parse_mode="HTML")["message_id"])
    except Exception:
        log.exception("couldn't send a voice note, so it goes as text")
        return None
    try:
        now = datetime.now(timezone.utc)
        store.add_cost(now, "sarvam", len(words) * SARVAM_USD_PER_CHAR, uid)
        agent.record_spend(now, "sarvam-105b", resp, uid)
    except Exception:
        log.exception("couldn't log a voice note's cost")
    return sent


def send_file(uid, meta, data=None):
    if not uid.lstrip("-").isdigit():
        return log.info("file to %s: %s", uid, meta.get("name"))
    kind = "photo" if meta["kind"] == "photo" else "document"
    if data:
        try:
            return tg_file("send" + kind.capitalize(), kind, meta["name"], meta["mime"], data, chat_id=uid)
        except Exception:
            log.exception("couldn't send our own copy of a file, so it goes by Telegram's id")
    tg("send" + kind.capitalize(), chat_id=int(uid), **{kind: meta["id"]})


# ---- our own storage for files: a private bucket only the chat Lambda may touch ----

@cache
def s3():  # made on first use, so the webhook starts without it. It gives up soon: a turn may be waiting for the answer
    return boto3.client("s3", config=Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2}))


def put(key, data):
    s3().put_object(Bucket=os.environ["FILES_BUCKET"], Key=key, Body=data)


def get(key):
    try:
        return s3().get_object(Bucket=os.environ["FILES_BUCKET"], Key=key)["Body"].read()
    except Exception as e:  # a missing file reads as "access denied": the Lambda may not list what's there
        log.warning("no stored file to read: %s", e)


def drop(key):  # no error when there is nothing under it
    s3().delete_object(Bucket=os.environ["FILES_BUCKET"], Key=key)


DEPS = agent.Deps(model=Sarvam(), send=send, enqueue=enqueue, fetch=fetch, read=read, send_file=send_file, speak=speak, put=put, get=get, drop=drop)


SARVAM = "https://api.sarvam.ai/speech-to-text"
SARVAM_USD_PER_MIN = 0.006  # ponytail: list price (about 30 rupees an hour); check dashboard.sarvam.ai if the bill disagrees
SARVAM_USD_PER_CHAR = 2 / 1000 / 83  # 2 rupees for 1,000 characters spoken by bulbul:v4-flash
SARVAM_USD_PER_PAGE = 0.006  # half a rupee a page of a photo or document
STT = {"model": "saaras:v4", "mode": "codemix", "language_code": "unknown"}  # codemix: Hindi in Devanagari, English in Latin


def sarvam(path, body=None, method="POST"):
    headers = {"api-subscription-key": os.environ["SARVAM_API_KEY"]}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(SARVAM + path, data=b"" if body is None else json.dumps(body).encode(), method=method, headers=headers)
    return json.load(urllib.request.urlopen(req, timeout=30))


def transcribe_short(audio, name, mime):
    """Up to 30 s: one request, the answer in the response."""
    body, kind = form(STT, name, mime, audio)
    req = urllib.request.Request(SARVAM, data=body, headers={"api-subscription-key": os.environ["SARVAM_API_KEY"], "Content-Type": kind})
    return json.load(urllib.request.urlopen(req, timeout=30))["transcript"]


def transcribe_long(audio, name, mime, wait=5, tries=60):
    """Over 30 s: a batch job, the same steps Sarvam's own SDK takes (create, upload, start, poll, download)."""
    job = sarvam("/job/v1", {"job_parameters": STT})["job_id"]
    url = sarvam("/job/v1/upload-files", {"job_id": job, "files": [name]})["upload_urls"][name]["file_url"]
    urllib.request.urlopen(urllib.request.Request(url, data=audio, method="PUT", headers={"Content-Type": mime}), timeout=60)
    sarvam(f"/job/v1/{job}/start")
    for _ in range(tries):  # 5 min at most; the chat worker can wait 10
        time.sleep(wait)
        status = sarvam(f"/job/v1/{job}/status", method="GET")
        if status["job_state"] in ("Completed", "PartiallyCompleted", "Failed"):
            break
    done = [d["outputs"][0]["file_name"] for d in status.get("job_details") or [] if d.get("state") == "Success" and d.get("outputs")]
    if not done:
        raise RuntimeError(f"sarvam job {job} ended {status['job_state']}: {status.get('error_message')}")
    link = sarvam("/job/v1/download-files", {"job_id": job, "files": done[:1]})["download_urls"][done[0]]["file_url"]
    return json.load(urllib.request.urlopen(link, timeout=30))["transcript"]


def hear(ev):
    """A Telegram voice note as text, through Sarvam's speech-to-text."""
    try:
        audio, path = download(ev["voice"], limit=25_000_000)
        mime = ev.get("mime", "audio/ogg")
        name = "voice.ogg" if mime == "audio/ogg" else path.rsplit("/", 1)[-1]
        said = (transcribe_short if ev.get("seconds", 0) <= 30 else transcribe_long)(audio, name, mime).strip()
    except Exception:
        log.exception("couldn't transcribe a voice note")
        return "[they sent a voice note you couldn't make out. Ask them to type it]"
    try:
        store.add_cost(datetime.now(timezone.utc), "sarvam", max(ev.get("seconds", 0), 1) / 60 * SARVAM_USD_PER_MIN, ev["uid"])
    except Exception:
        log.exception("couldn't log a voice note's cost")
    return f"(voice note) {said}" if said else "[they sent a voice note with nothing audible in it]"


TYPING = 4  # seconds between two "typing" signs: Telegram takes one down after 5
SLOW = 30  # seconds a message may take before they get one text saying that it's still being worked on


@contextmanager
def busy(ev, first):
    """While someone's message is worked on, they see "typing", and once it's SLOW one short text. It isn't stored: the next turn would read it
    as the answer. Gives the turn its deps: both signs stop for good the moment the answer goes out. first: not a second try at this event."""
    over, lock, began = threading.Event(), threading.Lock(), time.monotonic()

    def signs(tell):
        while True:
            with lock:
                if over.is_set():
                    return
                if tell and time.monotonic() - began >= SLOW:
                    tell, hindi = False, agent.HINDI.search(ev["text"]) or agent.DEVANAGARI.search(ev["text"])
                    hint(ev["uid"], "sendMessage", text="abhi dekh raha hun, thoda time lagega" if hindi else "still on it, taking a bit longer")
                hint(ev["uid"], "sendChatAction", action="record_voice" if ev.get("voice") else "typing")
            if over.wait(TYPING):
                return

    def stop():
        with lock:  # waits for a sign that's on its way, so none can land after the answer
            over.set()

    def answer(fn):
        return lambda *args: stop() or fn(*args)

    if ev["type"] == "message" or ev.get("answer") == "yes":  # nobody is waiting for a timer turn, and it may end in silence
        threading.Thread(target=signs, args=(first and ev["type"] == "message",), daemon=True).start()
    try:
        yield dataclasses.replace(DEPS, send=answer(DEPS.send), speak=answer(DEPS.speak))
    finally:
        stop()  # Lambda freezes a thread that's left running, and it would go on in the middle of someone else's message


def worker(event, _ctx):  # SQS, batch size 1, for both queues
    for record in event["Records"]:
        ev = json.loads(record["body"])
        try:
            with busy(ev, (record.get("attributes") or {}).get("ApproximateReceiveCount", "1") == "1") as deps:
                if ev.get("voice"):
                    ev["text"] = hear(ev)
                if ev.get("n"):  # from Telegram: give them a moment to send the rest
                    time.sleep(max(0, ev["at"] + BURST - time.time()))
                    ev["more"] = store.table().get_item(Key={"pk": "INBOX", "sk": ev["uid"]}).get("Item", {}).get("n", 0) > ev["n"]
                agent.handle(deps, ev)
        finally:
            if ev.get("message_id"):  # handled, so the 👀 comes off: an empty list removes a reaction
                hint(ev["uid"], "setMessageReaction", message_id=ev["message_id"], reaction=[])


def tick(_event, _ctx):  # EventBridge Scheduler, every minute
    clock.tick(DEPS)
    try:
        gmail.check_watches(DEPS)
    finally:  # one of them failing still shows as an error, but never stops the other
        calls.check_calls(DEPS)
