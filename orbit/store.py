"""DynamoDB access. One table: a user's jobs and messages sit under pk U#<uid>.

A sparse index (by_time) holds active jobs (gsi_pk DUE, sorted by wake_at),
messages not yet delivered (gsi_pk OUTBOX), sent emails watched for a reply
(gsi_pk WATCH, sorted by the next look) and phone calls not over yet (gsi_pk CALL),
so the clock never scans.
"""
import hashlib
import json
import os
import secrets
import string
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

TABLE = os.environ.get("ORBIT_TABLE", "orbit-sarvam")
ISO = "%Y-%m-%dT%H:%M:%SZ"
_ser, _de = TypeSerializer(), TypeDeserializer()
_res = None


def iso(dt):
    return dt.astimezone(timezone.utc).strftime(ISO)


def parse(s):
    return datetime.strptime(s, ISO).replace(tzinfo=timezone.utc)


def table():
    global _res
    if _res is None:
        _res = boto3.resource("dynamodb").Table(TABLE)
    return _res


def reset():  # tests swap in a mocked AWS
    global _res
    _res = None


def create_table():
    """For tests and local runs; Terraform owns the real table."""
    boto3.client("dynamodb").create_table(
        TableName=TABLE,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("pk", "sk", "gsi_pk", "gsi_sk")],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[{
            "IndexName": "by_time",
            "KeySchema": [{"AttributeName": "gsi_pk", "KeyType": "HASH"}, {"AttributeName": "gsi_sk", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
    )


def _query(**kw):
    out = []
    while True:
        page = table().query(**kw)
        out += page["Items"]
        if "LastEvaluatedKey" not in page:
            return out
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


# ---- jobs -------------------------------------------------------------------

def job_item(job):
    item = {k: v for k, v in job.items() if not k.startswith("_") and k not in ("gsi_pk", "gsi_sk")}
    item.update(pk=f"U#{job['uid']}", sk=f"JOB#{job['id']}", kind="job")
    if job["status"] == "active":
        item.update(gsi_pk="DUE", gsi_sk=job["wake_at"])
    return item


def get_job(uid, job_id):
    return table().get_item(Key={"pk": f"U#{uid}", "sk": f"JOB#{job_id}"}).get("Item")


def active_jobs(uid):
    return _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with("JOB#"),
                  FilterExpression=Attr("status").eq("active"))


def due_jobs(now):
    return _query(IndexName="by_time", KeyConditionExpression=Key("gsi_pk").eq("DUE") & Key("gsi_sk").lte(iso(now)))


def claim_wake(job, now, retry=False):
    """Hand this wake out once. Returns the claim stamp, or None if it was already taken."""
    stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    try:
        table().update_item(
            Key={"pk": job["pk"], "sk": job["sk"]},
            UpdateExpression="SET claimed_wake = :w, claimed_at = :t" + (" ADD attempts :one" if retry else ""),
            ConditionExpression="#s = :active AND wake_at = :w AND (attribute_not_exists(claimed_wake)"
                                " OR claimed_wake <> :w OR claimed_at = :old)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":w": job["wake_at"], ":t": stamp, ":active": "active",
                                       ":old": job.get("claimed_at", "-"), **({":one": 1} if retry else {})},
        )
        return stamp
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return None


# ---- sent emails watched for a reply ------------------------------------------
# One row per conversation an email of Orbit's started, kept for everyone so the conversation is known by its id.
# status: "active" (in the index, opened by the clock), "off" (kept but not opened: they haven't let it read their mail,
# or that stopped; allowing it turns the row on) or "closed" (over). Rows are never deleted: the Lambdas may not.

def watch_item(uid, thread, to, subject, now, until, look_at=None):
    """look_at: when the clock first opens it. None: kept, and off. `told` (ids of replies passed on) and `looked` come later."""
    item = {"pk": f"U#{uid}", "sk": f"WATCH#{thread}", "kind": "watch", "uid": uid, "thread": thread, "to": to, "subject": subject,
            "status": "active" if look_at else "off", "at": iso(now), "until": iso(until)}
    return {**item, "gsi_pk": "WATCH", "gsi_sk": iso(look_at)} if look_at else item


def watches(uid, status="active"):
    """Their watches in one state, or all of them with None. Read consistently: the turn right after a send must see it."""
    kw = {"FilterExpression": Attr("status").eq(status)} if status else {}
    return _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with("WATCH#"), ConsistentRead=True, **kw)


def due_watches(now):
    return _query(IndexName="by_time", KeyConditionExpression=Key("gsi_pk").eq("WATCH") & Key("gsi_sk").lte(iso(now)))


def update_watch(w, expression, was="active", **values):
    """Change a watch that is still in the state we think it is. False when it isn't, or is gone: an update must never bring a row back half-made."""
    try:
        table().update_item(Key={"pk": w["pk"], "sk": w["sk"]}, UpdateExpression=expression, ConditionExpression="#s = :was",
                            ExpressionAttributeNames={"#s": "status"},
                            ExpressionAttributeValues={":was": was, **{f":{k}": v for k, v in values.items()}})
        return True
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return False


def start_watch(item):
    """Save a watch. If that conversation is there already (a second email in it), it keeps the replies it has told and the later end."""
    old = table().get_item(Key={"pk": item["pk"], "sk": item["sk"]}, ConsistentRead=True).get("Item")
    if old:
        item = {**item, "until": max(old["until"], item["until"]), **({"told": old["told"]} if old.get("told") else {})}
    table().put_item(Item=item)


def stop_watch(w, status, was="active"):
    """Out of the index: "off" until they allow reading again, or "closed" for good."""
    return update_watch(w, "SET #s = :to REMOVE gsi_pk, gsi_sk", was=was, to=status)


def resume_watch(w, look_at):
    return update_watch(w, "SET #s = :on, gsi_pk = :idx, gsi_sk = :look", was="off", on="active", idx="WATCH", look=iso(look_at))


# ---- phone calls it made ------------------------------------------------------
# One row per call, numbered, kept for good: the limits are counted from them. All under one key, whoever asked: only the owner may call, and
# in the local chat they go by another uid. ponytail: a key per person once friends may call. status: "active" (may be ringing, in the index),
# "ended", or "refused" (it surely never went, so it doesn't count). They move with update_watch and stop_watch, which fit any row like this.

def calls():
    """Every call, oldest first. Read consistently: the limits depend on it."""
    return _query(KeyConditionExpression=Key("pk").eq("CALLS"), ConsistentRead=True)


def start_call(uid, n, now, about):
    """Write the n-th call down. None: that number is taken, so another call started since they were counted."""
    item = {"pk": "CALLS", "sk": f"CALL#{n:06d}", "kind": "call", "uid": uid, **about, "status": "active", "at": iso(now),
            "gsi_pk": "CALL", "gsi_sk": iso(now)}
    try:
        table().put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
        return item
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return None


def open_calls():
    return _query(IndexName="by_time", KeyConditionExpression=Key("gsi_pk").eq("CALL"))


# ---- messages ---------------------------------------------------------------

def message_item(uid, role, text, now, seq=0, job_id=None, file=None, card=None, aloud=False):
    at = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    item = {"pk": f"U#{uid}", "sk": f"MSG#{at}#{seq}{uuid.uuid4().hex[:6]}", "kind": "msg",
            "uid": uid, "role": role, "text": text, "at": iso(now)}
    if job_id:
        item["job_id"] = job_id
    if file:  # where the channel keeps a photo or document they sent, so a later turn can still open it
        item["file"] = file
    if aloud:  # goes out as a voice note, with the words under it
        item["aloud"] = True
    if card:  # an action waiting for their yes: the chat app shows the two choices its own way
        item.update(card=card["token"], choices=[[card["button"], f"yes:{card['token']}"], ["leave it", f"no:{card['token']}"]])
    if role == "assistant":  # outbox until a channel returns a message id
        item.update(status="pending", gsi_pk="OUTBOX", gsi_sk=item["at"])
    return item


def recent_messages(uid, n=16):
    page = table().query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with("MSG#"),
                         ScanIndexForward=False, Limit=n)
    return page["Items"][::-1]


def pending_outbox(before):
    return _query(IndexName="by_time", KeyConditionExpression=Key("gsi_pk").eq("OUTBOX") & Key("gsi_sk").lte(iso(before)))


def mark_sent(msg, channel_msg_id):
    table().update_item(Key={"pk": msg["pk"], "sk": msg["sk"]},
                        UpdateExpression="SET #s = :sent, channel_msg_id = :id, sent_at = :t REMOVE gsi_pk, gsi_sk",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":sent": "sent", ":id": str(channel_msg_id), ":t": Decimal(str(round(time.time(), 3)))})


# ---- events and commits -----------------------------------------------------

def seen(event_id):
    return "Item" in table().get_item(Key={"pk": f"EVT#{event_id}", "sk": "EVT"})


class Duplicate(Exception):
    pass


def marker(event_id, now):
    """The row that says an event is over with: if it ever comes (again), it's dropped."""
    return {"pk": f"EVT#{event_id}", "sk": "EVT", "ttl": int(now.timestamp()) + 14 * 86400}


def commit(items, event_id, now, also=()):
    """Write a turn's results and its event marker in one transaction. `also`: ready-made writes with their own conditions.
    Raises Duplicate if the event was already committed."""
    client = boto3.client("dynamodb")
    puts = [{"Put": {"TableName": TABLE, "Item": _typed(marker(event_id, now)), "ConditionExpression": "attribute_not_exists(pk)"}}]
    puts += [{"Put": {"TableName": TABLE, "Item": _typed(i)}} for i in items] + list(also)
    assert len(puts) <= 100, "turn touched too many items"
    try:
        client.transact_write_items(TransactItems=puts)
    except client.exceptions.TransactionCanceledException as e:
        reasons = e.response.get("CancellationReasons") or [{}]
        if reasons[0].get("Code") == "ConditionalCheckFailed":
            raise Duplicate(event_id) from e
        raise


def _typed(item):
    return {k: _ser.serialize(v) for k, v in item.items()}


def plain(item):  # low-level client items -> python
    return {k: _de.deserialize(v) for k, v in item.items()}


# ---- research that is running ---------------------------------------------------
# A row says what was started. It carries no state: a run is over once the event that brings its result is marked, whether that
# event was told, failed, or was marked beforehand because a newer question replaced the run.

def result_id(uid, rid):
    """The id of the event that brings a run's result."""
    return f"done#research#{uid}#{rid}"


def research_item(uid, rid, question, job_id, now):
    return {"pk": f"U#{uid}", "sk": f"RESEARCH#{iso(now)}#{rid}", "kind": "research", "uid": uid, "id": rid, "question": question,
            "job_id": job_id, "at": iso(now), "ttl": int(now.timestamp()) + 86400}


def running_research(uid, since):
    """Started since then and not over, oldest first. Read consistently: the next text can be right behind the one that started it."""
    rows = _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").between(f"RESEARCH#{iso(since)}", "RESEARCH#~"), ConsistentRead=True)
    return [r for r in rows if not seen(result_id(uid, r["id"]))]


# ---- what it knows: facts, lists, old messages ----------------------------------

def fact_item(uid, key, value, now, prev=None):
    """A keyed fact. Saving the key again replaces it; an empty value is a forgotten fact."""
    item = {"pk": f"U#{uid}", "sk": f"FACT#{key}", "kind": "fact", "uid": uid, "key": key, "value": value, "at": iso(now)}
    if prev:
        item["prev"] = prev
    return item


def facts(uid):
    rows = _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with("FACT#"))
    return {r["key"]: r for r in rows if r.get("value")}


def record_item(uid, name, text, now, n, amount=None, when=None):
    """One line of a named list (notes, spending, shopping). `when` is the day it belongs to, if not today."""
    at = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rid = uuid.uuid4().hex[:5]  # in the key too: two lines saved in the same instant must not overwrite each other
    item = {"pk": f"U#{uid}", "sk": f"REC#{name}#{at}#{n}{rid}", "kind": "rec", "uid": uid, "list": name, "id": rid,
            "text": text, "day": when or now.strftime("%Y-%m-%d")}
    if amount is not None:
        item["amount"] = Decimal(str(amount))
    return item


def records(uid, name):
    rows = _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with(f"REC#{name}#"))
    return [r for r in rows if not r.get("gone")]


# ---- files they shared ----------------------------------------------------------
# The row says what a file is. The file itself and the words read off it are in our own storage under file_keys(), never in this table:
# its backups would hold deleted words for another 35 days.

FILE_DAYS = 90  # and then it's gone, unless kept. The storage's own rule for tmp/ (infra/main.tf) says the same


def file_id(uid, meta):
    """From the chat app's id on the event, so a retry, or a later turn that reads the same photo again, stores nothing twice."""
    return "f_" + hashlib.sha256(f"{uid}#{meta['id']}".encode()).hexdigest()[:8]


def file_item(uid, meta, description, day, now):
    """`file` is what the chat app needs to send it back, in case our own copy never got stored."""
    ident = file_id(uid, meta)
    return {"pk": f"U#{uid}", "sk": f"FILE#{ident}", "kind": "file", "uid": uid, "id": ident, "at": iso(now), "day": day, "description": description,
            "file": {k: meta.get(k, "") for k in ("id", "name", "kind", "mime")}, "kept": False, "ttl": int(now.timestamp()) + FILE_DAYS * 86400}


def file_keys(row, kept=None):
    """Where the file and its words are stored: (the file, the words)."""
    key = f"{'keep' if (row['kept'] if kept is None else kept) else 'tmp'}/{row['uid']}/{row['id']}"
    return key, key + ".txt"


def files(uid, now):
    """Newest first. Rows from before we had our own storage have no `kept`: they were saved on request, and only the chat app has those files."""
    rows = [{"kept": True, "at": r["day"], **r} for r in _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with("FILE#"), ConsistentRead=True)
            if not r.get("gone")]
    return sorted((r for r in rows if r["kept"] or r["ttl"] > now.timestamp()), key=lambda r: r["at"], reverse=True)


def gone_file(row, now):
    """What's left of a deleted one: nothing about it, for a day. Blanked, because the Lambdas may not delete a person's rows."""
    return {**{k: row[k] for k in ("pk", "sk", "kind", "uid", "id")}, "gone": True, "ttl": int(now.timestamp()) + 86400}


def search(uid, words, limit=15):
    """Old messages and jobs that contain every word. ponytail: reads all of one person's rows; add an index past ~10k."""
    words = [w for w in words.lower().split() if w]
    rows = _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").between("JOB#", "MSG#~"))
    out = []
    for r in rows:
        text = r.get("text") or " ".join([r.get("what", ""), r.get("details", ""), *r.get("notes", []), r.get("closed_reason", "")])
        if all(w in text.lower() for w in words):
            who = {"user": "they said", "assistant": "you said"}.get(r.get("role"), f"job, {r.get('status')}")
            out.append((r.get("at") or r.get("created_at", ""), f"{(r.get('at') or r.get('created_at', ''))[:10]} {who}: {text[:300]}"))
    return [line for _, line in sorted(out)[-limit:]]


# ---- spend ------------------------------------------------------------------

def add_spend(now, usd):
    table().update_item(Key={"pk": "SPEND", "sk": now.strftime("%Y-%m-%d")}, UpdateExpression="ADD usd :x",
                        ExpressionAttributeValues={":x": Decimal(str(round(usd, 6)))})


def spend_month(now):
    """Spend is kept per day; the cap is on the month's total."""
    days = _query(KeyConditionExpression=Key("pk").eq("SPEND") & Key("sk").begins_with(now.strftime("%Y-%m")))
    return sum(float(d.get("usd", 0)) for d in days)


def add_cost(now, service, usd, uid="-"):
    """Every paid call, by day, service and person: what the admin page adds up."""
    table().update_item(Key={"pk": "COST", "sk": f"{now:%Y-%m-%d}#{service}#{uid or '-'}"}, UpdateExpression="ADD usd :x, calls :one",
                        ExpressionAttributeValues={":x": Decimal(str(round(usd, 6))), ":one": 1})


def costs(since_day):
    """Cost rows from that day (YYYY-MM-DD) on: day, service, uid, usd, calls."""
    rows = _query(KeyConditionExpression=Key("pk").eq("COST") & Key("sk").gte(since_day))
    return [dict(zip(("day", "service", "uid"), r["sk"].split("#", 2)), usd=float(r["usd"]), calls=int(r["calls"])) for r in rows]


def cost_month(now, service):
    return sum(r["usd"] for r in costs(now.strftime("%Y-%m-01")) if r["service"] == service and r["day"].startswith(now.strftime("%Y-%m")))


# ---- things it prepared: payment pages, their calendar link ------------------

def pay_item(uid, token, payee, upi, amount, note, now, days=14, new=True, changed=None):
    """A payment page's contents. new / changed (the UPI ID saved before) make the page itself warn them, whatever the reply said."""
    return {"pk": f"PAY#{token}", "sk": "PAY", "kind": "pay", "uid": uid, "payee": payee, "upi": upi, "amount": Decimal(str(amount)),
            "note": note, "at": iso(now), "new": new, "changed": changed or "",
            "expires": int(now.timestamp()) + days * 86400, "ttl": int(now.timestamp()) + days * 86400}


def calendar_urls(uid):
    row = table().get_item(Key={"pk": f"U#{uid}", "sk": "CALENDAR"}).get("Item") or {}
    return list(row.get("urls") or ([row["url"]] if row.get("url") else []))


# ---- actions waiting for a yes ------------------------------------------------

def letters(n):
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(n))


def act_item(uid, name, args, text, button, key, now, hours=24):
    """One action as it was shown to them. `args` is what runs, so what they read is what happens."""
    token = letters(26)
    return {"pk": f"U#{uid}", "sk": f"ACT#{token}", "kind": "act", "uid": uid, "token": token, "name": name, "args": json.dumps(args),
            "text": text, "button": button, "key": f"{name}:{key}", "status": "open", "at": iso(now), "expires": int(now.timestamp()) + hours * 3600}


def done_acts(uid, name, since):
    """The cards of one kind that really ran for them since then, newest first."""
    rows = _query(KeyConditionExpression=Key("pk").eq(f"U#{uid}") & Key("sk").begins_with("ACT#"),
                  FilterExpression=Attr("name").eq(name) & Attr("status").eq("done") & Attr("at").gte(iso(since)))
    return sorted(rows, key=lambda r: r["at"], reverse=True)


def get_act(uid, token):
    return table().get_item(Key={"pk": f"U#{uid}", "sk": f"ACT#{token}"}, ConsistentRead=True).get("Item")


def move_act(row, status, by=None, result=None, was="open"):
    """Move a card on, only if it's still where we think it is. False: something else got there first."""
    try:
        table().update_item(Key={"pk": row["pk"], "sk": row["sk"]}, ConditionExpression="#s = :was",
                            UpdateExpression="SET #s = :new, #b = :by, #r = :result",
                            ExpressionAttributeNames={"#s": "status", "#b": "by", "#r": "result"},
                            ExpressionAttributeValues={":was": was, ":new": status, ":by": by or "", ":result": result or ""})
        return True
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return False


# ---- people: who may text it, and the one-use codes that let them in ----------

INVITE_DAYS = 7


def members():
    return _query(KeyConditionExpression=Key("pk").eq("MEMBER"))


def member(uid):
    return table().get_item(Key={"pk": "MEMBER", "sk": uid}).get("Item")


def open_invites():
    return _query(KeyConditionExpression=Key("pk").eq("INVITE"), FilterExpression=Attr("used_by").not_exists())


def add_invite(name, by, now):
    """A code that lets one person in, once. A new one for the same name cancels the old one."""
    for old in open_invites():
        if old["name"] == name:
            table().delete_item(Key={"pk": "INVITE", "sk": old["sk"]})
    code, ends = letters(12), int(now.timestamp()) + INVITE_DAYS * 86400
    table().put_item(Item={"pk": "INVITE", "sk": code, "name": name, "by": by, "expires": ends, "ttl": ends + 30 * 86400})
    return code


def get_invite(code):
    return table().get_item(Key={"pk": "INVITE", "sk": code}).get("Item")


def redeem(invite, uid, items, event_id, now):
    """Use the code, let them in and save the hello, all or nothing. False: used or expired."""
    use = {"Update": {"TableName": TABLE, "Key": _typed({"pk": "INVITE", "sk": invite["sk"]}), "UpdateExpression": "SET used_by = :u",
                      "ConditionExpression": "attribute_exists(pk) AND attribute_not_exists(used_by) AND expires > :now",
                      "ExpressionAttributeValues": _typed({":u": uid, ":now": int(now.timestamp())})}}
    try:
        commit([{"pk": "MEMBER", "sk": uid, "name": invite["name"], "at": iso(now)}, *items], event_id, now, also=[use])
        return True
    except ClientError as e:
        if any(r.get("Code") == "ConditionalCheckFailed" for r in e.response.get("CancellationReasons") or []):
            return False
        raise


def remove_member(row):
    """They can't text it any more, and nothing already planned goes out to them. What it knows about them stays."""
    for job in active_jobs(row["sk"]):
        table().put_item(Item=job_item({**job, "status": "closed", "closed_reason": "removed by the owner"}))
    for was in ("active", "off"):  # or their mail would still be opened, and replies texted to them
        for w in watches(row["sk"], was):
            stop_watch(w, "closed", was)
    table().delete_item(Key={"pk": "MEMBER", "sk": row["sk"]})
