"""Pages opened in a browser, on the webhook's public address: a payment page, and the owner's cost page (/admin)."""
import base64
import hmac
import html
import json
import os
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, urlencode

import boto3

from . import agent, monid, store

TAG = "orbit-sarvam"  # everything in infra/main.tf is tagged project=<this>
CSS = """body{font:16px/1.45 system-ui,sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#1d2433;background:#fafaf7}
h1{font-size:22px}h2{font-size:17px;margin-top:28px}table{border-collapse:collapse;width:100%}td,th{padding:6px 8px;border-bottom:1px solid #e4e4de;text-align:left}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}.bar{background:#3b6fd8;height:10px;border-radius:3px}.muted{color:#6b7280;font-size:14px}
.big{font-size:34px;font-weight:600}.card{background:#fff;border:1px solid #e4e4de;border-radius:10px;padding:16px;margin:12px 0}
.btn{display:inline-block;margin:4px 6px 4px 0;padding:10px 14px;border-radius:8px;background:#1d2433;color:#fff;text-decoration:none;border:0;font:inherit}
.btn.alt{background:#e9ecf3;color:#1d2433}.warn{color:#b45309}code{background:#eef0f4;padding:2px 6px;border-radius:5px}"""


def reply(code, body, **headers):
    return {"statusCode": code, "body": body, "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                                                          "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer", **headers}}


def page(title, body):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>{body}</body></html>")


# The pages Google's sign-in screen links to. Keep them true to what the code does.
PUBLIC = {
    "": ("Orbit", """<h1>Orbit</h1><p>Orbit is a personal assistant you text on Telegram. It answers questions, keeps reminders and lists,
finds things for you, and, only after you say yes, does things for you, like sending an email from your own Gmail.</p>
<p>It's a small private pilot: you can only use it with an invite from its owner.</p>"""),
    "/privacy": ("Orbit privacy policy", """<h1>Privacy policy</h1><p class="muted">Last updated 28 December 2026</p>
<h2>What Orbit keeps</h2><p>Your messages and its replies, the facts and reminders it saves for you, lists, photos and documents you send (see below),
calendar links you give it, and, if you connect Gmail, a key that lets it send email for you. It's all stored
on Amazon Web Services in Mumbai, encrypted at rest. During the pilot the owner can read the chats to fix problems.</p>
<h2>Photos and documents</h2><p>Every photo or document you send goes to Sarvam, which reads the words on it for Orbit. Sarvam's documentation says
it keeps uploads and results for 45 days by default. Orbit also keeps its own copy, the file and those words, in Mumbai for 90 days, so you can ask about it
later. Tell Orbit to keep a file and it stays until you say delete. Tell it to delete one and the file and its words are gone from Orbit at once. The chat app
still has the file you sent, until you delete it there. What Orbit wrote to you about a file stays in your chat history, and a one-line description of it,
without phone, account or ID numbers, can stay in Orbit's database backups for up to 35 days.</p>
<p>Orbit doesn't store a file when the words on it show a card number, a PIN, a password or a one-time code, even if you ask. An identity document (Aadhaar, PAN card,
passport, driving licence or voter ID) is stored only if you ask for that when you send it. Software recognises these by the words on them, so it can miss one
that is hard to read: tell Orbit to delete anything you don't want kept.</p>
<h2>Who else sees it</h2><p>To answer you, Orbit sends parts of your messages to: Sarvam, which runs the AI model, turns voice notes
into text and reads photos and documents; Monid, for web lookups (only what the search needs, and it asks you before a detail it saved about you goes out); Telegram, which carries the chat;
and Google, to read a calendar you share, send email you've approved, and check for replies to it if you allowed that. Nothing is sold, and nothing is used for ads.</p>
<h2>Gmail</h2><p>If you connect Gmail, Orbit asks Google for permission to send email (gmail.send). It shows you every email word for word
and sends it only after your yes. A second permission, to read your email (gmail.readonly), is asked for only if you send /replies. Google grants it for your whole mailbox,
but Orbit uses it only to open the conversations that emails it sent for you started, for 14 days after each one, so it can tell you when someone
replies. For an email it sent before you allowed this, it first finds that email in your Sent mail. The text of a reply goes to the AI model
to word that message, and it is kept in your chat as Orbit's message to you. Orbit opens no other mail, and doesn't change or delete anything. The key is used for nothing else and is never shared.
Orbit's use and transfer of information received from Google APIs adheres to the
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services User Data Policy</a>, including the Limited Use requirements.</p>
<h2>Your choices</h2><p>You can take Gmail access back any time at <a href="https://myaccount.google.com/permissions">myaccount.google.com/permissions</a>.
To have everything Orbit keeps about you deleted, tell the person who invited you, and the owner deletes it.</p>"""),
    "/terms": ("Orbit terms", """<h1>Terms</h1><p>Orbit is a free pilot, offered as is. It can get things wrong: check anything important,
like a payment or an email, before you approve it. Nothing happens for real without your yes. The owner may end the pilot
or remove anyone from it at any time. Using it means you're fine with the <a href="/privacy">privacy policy</a>.</p>"""),
}


def route(event):
    """The page for this request, or None when it's Telegram's."""
    path = event.get("rawPath") or "/"
    if path.rstrip("/") in PUBLIC and (event.get("requestContext") or {}).get("http", {}).get("method") == "GET":  # Telegram POSTs to /
        title, body = PUBLIC[path.rstrip("/")]
        return reply(200, page(title, body + '<p class="muted"><a href="/">Orbit</a> · <a href="/privacy">Privacy</a> · <a href="/terms">Terms</a></p>'))
    if path.startswith("/pay/"):
        return pay(path[5:])
    if path.rstrip("/") == "/admin":
        return admin(event)
    return None


# ---- the payment page: everything filled in, they approve in their own UPI app ----

def pay(token):
    item = store.table().get_item(Key={"pk": f"PAY#{token}", "sk": "PAY"}).get("Item") if re.fullmatch(r"[a-z]{26}", token) else None
    if not item or item["expires"] < datetime.now(timezone.utc).timestamp():
        return reply(404, page("link expired", "<h1>This payment link has expired</h1><p>Ask for a new one.</p>"))
    import segno
    upi, payee, amount, note = item["upi"], item["payee"], f"{float(item['amount']):.2f}", item.get("note") or ""
    q = urlencode({"pa": upi, "pn": payee, "am": amount, "cu": "INR", **({"tn": note} if note else {})}, quote_via=quote)
    qr = segno.make(f"upi://pay?{q}", error="m")
    e = html.escape
    apps = [("Open UPI app", f"upi://pay?{q}"), ("Google Pay", f"gpay://upi/pay?{q}"), ("PhonePe", f"phonepe://pay?{q}"), ("Paytm", f"paytmmp://pay?{q}")]
    warn = (f'<div class="card" style="border-color:#dc2626;background:#fef2f2"><b>Careful:</b> this is not the UPI ID saved for {e(payee)} '
            f'(<code>{e(item["changed"])}</code>). If someone messaged you a "new" UPI ID, call them before you pay.</div>' if item.get("changed") else
            '<div class="card" style="border-color:#d97706;background:#fffbeb">First time paying this UPI ID through Orbit. '
            'Check the name your UPI app shows before you approve.</div>' if item.get("new", True) else "")
    body = f"""<h1>Pay ₹{e(amount.removesuffix('.00'))}</h1>{warn}
<div class="card"><div class="muted">to</div><div class="big" style="font-size:24px">{e(payee)}</div>
<p>UPI ID <code id="upi">{e(upi)}</code> <button class="btn alt" onclick="navigator.clipboard.writeText(document.getElementById('upi').textContent);this.textContent='copied'">copy</button></p>
{f'<p class="muted">note: {e(note)}</p>' if note else ''}<p class="warn">Check the name your UPI app shows before you approve.</p></div>
<div class="card"><p><b>Scan this</b> in any UPI app. On this phone: save it, then use "scan from gallery".</p>
{qr.svg_inline(scale=6, border=2)}<p><a class="btn" download="pay-{e(payee)}.png" href="{qr.png_data_uri(scale=8, border=2)}">Save QR</a></p></div>
<div class="card"><p class="muted">Or try opening an app directly. Many apps refuse links to a personal UPI ID; the QR and the UPI ID always work.</p>
{''.join(f'<a class="btn alt" href="{e(u)}">{n}</a>' for n, u in apps)}</div>"""
    return reply(200, page(f"Pay {payee}", body))


# ---- the owner's page: what everything costs, and whether anything is stuck ----

SIGNED_IN = 30 * 86400  # seconds a sign-in lasts


def ticket(key, until):
    """The sign-in cookie. Its end time is signed too, so a copied cookie stops working then; a new password ends them all at once."""
    return f"admin={until}.{hmac.new(key.encode(), f'orbit admin {until}'.encode(), 'sha256').hexdigest()}"


def signed_in(cookies, key, now):
    for c in cookies or []:
        until = c.removeprefix("admin=").split(".")[0]
        if hmac.compare_digest(c.encode(), ticket(key, until).encode()) and int(until) > now.timestamp():  # the signature first: until is whatever they sent
            return True
    return False


def admin(event):
    key, now = (os.environ.get("ADMIN_KEY") or "").strip(), datetime.now(timezone.utc)
    # a form and a cookie: Lambda renames WWW-Authenticate, so a browser never shows its own password box here
    if key and (event.get("requestContext") or {}).get("http", {}).get("method") == "POST":
        body = event.get("body") or ""
        body = base64.b64decode(body).decode(errors="replace") if event.get("isBase64Encoded") else body
        if hmac.compare_digest(parse_qs(body).get("key", [""])[0].strip().encode(), key.encode()):
            return {**reply(303, "", Location="/admin"),
                    "cookies": [f"{ticket(key, int(now.timestamp()) + SIGNED_IN)}; Path=/admin; Max-Age={SIGNED_IN}; HttpOnly; Secure; SameSite=Strict"]}
    sent = (event.get("headers") or {}).get("authorization", "")
    try:
        password = base64.b64decode(sent.removeprefix("Basic ")).decode().split(":", 1)[1] if sent.startswith("Basic ") else ""
    except Exception:
        password = ""
    if not key or not (signed_in(event.get("cookies"), key, now) or hmac.compare_digest(password.encode(), key.encode())):
        return reply(401, page("orbit admin", '<h1>orbit admin</h1><form method="post" action="/admin"><input type="password" name="key" '
                               'aria-label="password" placeholder="password" autocomplete="current-password" required autofocus '
                               'style="font:inherit;padding:9px 12px;width:min(100%,360px);box-sizing:border-box"> <button class="btn">sign in</button></form>'))
    refresh = "refresh=1" in (event.get("rawQueryString") or "")
    with ThreadPoolExecutor(4) as pool:
        aws_f, monid_f, q_f = (pool.submit(f) for f in (lambda: aws_cost(now, refresh), monid_balance, queues))
        aws, wallet, stuck = aws_f.result(), monid_f.result(), q_f.result()
    return reply(200, page("orbit admin", render(now, store.costs((now - timedelta(days=29)).strftime("%Y-%m-%d")), aws, wallet, stuck)))


def usd(x):
    return f"${x:,.4f}" if x < 1 else f"${x:,.2f}"


def render(now, rows, aws, wallet, stuck):
    e, month = html.escape, now.strftime("%Y-%m")
    mtd = [r for r in rows if r["day"].startswith(month)]
    by_service, by_user, by_day = {}, {}, {}
    for r in mtd:
        s = by_service.setdefault(r["service"], [0.0, 0])
        s[0] += r["usd"]
        s[1] += r["calls"]
        by_user[r["uid"]] = by_user.get(r["uid"], 0) + r["usd"]
    for r in rows:
        by_day.setdefault(r["day"], {}).setdefault(r["service"], 0)
        by_day[r["day"]][r["service"]] += r["usd"]
    ours = isinstance(aws, dict) and not aws.get("whole")  # or it's the whole account's, or unknown: then it's no part of the total
    aws_total = aws.get("total", 0) if ours else 0
    total = sum(v[0] for v in by_service.values()) + aws_total
    spent = store.spend_month(now)
    model = agent.within_cap(agent.CHAT_MODEL, now)
    owner = (store.table().get_item(Key={"pk": "CONFIG", "sk": "telegram_owner"}).get("Item") or {}).get("uid")
    names = {m["sk"]: m["name"] for m in store.members()} | {owner: "owner"}
    jobs = len(store._query(IndexName="by_time", KeyConditionExpression=store.Key("gsi_pk").eq("DUE")))
    top = max([sum(d.values()) for d in by_day.values()] + [1e-9])

    out = [f"<h1>orbit · {now:%B %Y}</h1>",
           f'<div class="card"><div class="muted">this month so far, {"all services" if ours else "without AWS"}</div><div class="big">{usd(total)}</div>'
           f'<div class="muted">model cap {usd(spent)} of {usd(agent.MONTHLY_USD_CAP)} · replies now on {e(model)} · {jobs} jobs waiting · '
           f'{"<span class=warn>" + e(stuck) + "</span>" if stuck != "none" else "nothing stuck in the queues"}</div></div>',
           "<h2>By service, this month</h2><table><tr><th>service</th><th class=n>calls</th><th class=n>cost</th></tr>"]
    out += [f"<tr><td>{e(s)}</td><td class=n>{c}</td><td class=n>{usd(u)}</td></tr>" for s, (u, c) in sorted(by_service.items(), key=lambda kv: -kv[1][0])]
    out.append(f"<tr><td>AWS{' (Lambda, DynamoDB, SQS…)' if ours else ', the whole account: not only this bot, so not in the total' if isinstance(aws, dict) else ''}</td>"
               f"<td class=n>–</td><td class=n>{usd(aws['total']) if isinstance(aws, dict) else e(str(aws))}</td></tr></table>")
    if isinstance(aws, dict):
        about = (f"Only what AWS counts under the tag project={TAG}, of {usd(aws.get('account', 0))} for the whole account. Days before the tag was "
                 "switched on are missing, unless AWS was asked to backfill them." if ours else
                 "AWS hasn't reported this bot's own share for this month yet. That starts up to 24 hours after the tag “project” is switched on "
                 "under Cost allocation tags in AWS Billing.")
        out.append(f'<p class="muted">{about} By service: ' + (" · ".join(f"{e(k)} {usd(v)}" for k, v in aws.get("services", {}).items()) or "nothing yet")
                   + f' (as of {e(aws.get("at", "?"))}, <a href="?refresh=1">refresh</a>: a $0.01 Cost Explorer call, at most one an hour)</p>')
    out.append("<h2>Balances at the providers</h2><table>")
    out.append(f"<tr><td>Monid wallet (lookups)</td><td>{e(wallet)}</td></tr>"
               "<tr><td>Sarvam (model, voice notes)</td><td class=muted>no balance API: see indus.sarvam.ai</td></tr></table>")
    out.append("<h2>By person, this month</h2><table><tr><th>who</th><th class=n>cost</th></tr>")
    out += [f"<tr><td>{e(names.get(u, u))}</td><td class=n>{usd(v)}</td></tr>" for u, v in sorted(by_user.items(), key=lambda kv: -kv[1])]
    out.append("</table><h2>Last 30 days</h2><table><tr><th>day</th><th></th><th class=n>cost</th><th>biggest</th></tr>")
    for d in sorted(by_day, reverse=True):
        t = sum(by_day[d].values())
        big = max(by_day[d].items(), key=lambda kv: kv[1])[0]
        out.append(f'<tr><td>{d}</td><td style="width:45%"><div class="bar" style="width:{100 * t / top:.1f}%"></div></td>'
                   f"<td class=n>{usd(t)}</td><td class=muted>{e(big)}</td></tr>")
    out.append('</table><p class="muted">Model costs are worked out from token counts at list prices; Monid costs are what each run reported; '
               "Sarvam is estimated from voice-note length. Days are UTC.</p>")
    return "\n".join(out)


def aws_cost(now, refresh=False):
    """Month to date from Cost Explorer: this bot's own cost, or the whole account's ("whole") while AWS has nothing under this bot's tag:
    the tag "project" isn't active for billing, or has no data yet, which look the same here.
    Kept for 12 hours, and for one even on a refresh (a reload repeats it): every call costs $0.01."""
    cached = store.table().get_item(Key={"pk": "CONFIG", "sk": "aws_cost"}).get("Item")
    if cached and cached.get("month") == now.strftime("%Y-%m") and now.timestamp() - float(cached["ts"]) < (1 if refresh else 12) * 3600:
        data = json.loads(cached["data"])
        if "whole" in data:  # without it, an older version kept it, which didn't know whose cost it was
            return data
    try:
        r = boto3.client("ce", region_name="us-east-1").get_cost_and_usage(
            TimePeriod={"Start": now.strftime("%Y-%m-01"), "End": (now + timedelta(days=1)).strftime("%Y-%m-%d")},
            Granularity="MONTHLY", Metrics=["UnblendedCost"], GroupBy=[{"Type": "TAG", "Key": "project"}, {"Type": "DIMENSION", "Key": "SERVICE"}])
    except Exception as ex:
        return f"unavailable ({type(ex).__name__})"
    rows = [(*g["Keys"], float(g["Metrics"]["UnblendedCost"]["Amount"])) for p in r["ResultsByTime"] for g in p["Groups"]]
    whole, services = not any(tag == f"project${TAG}" for tag, _, _ in rows), {}
    for tag, name, cost in rows:
        if cost >= 0.0001 and (whole or tag == f"project${TAG}"):
            name = name.replace("Amazon ", "").replace("AWS ", "")
            services[name] = services.get(name, 0) + cost
    data = {"whole": whole, "total": sum(services.values()), "account": sum(cost for _, _, cost in rows if cost >= 0.0001),
            "services": dict(sorted(services.items(), key=lambda kv: -kv[1])), "at": f"{now:%d %b %H:%M} UTC"}
    store.table().put_item(Item={"pk": "CONFIG", "sk": "aws_cost", "month": now.strftime("%Y-%m"), "ts": str(now.timestamp()), "data": json.dumps(data)})
    return data


def monid_balance():
    try:
        b = float(monid.balance()["balance"]["value"])
        return f"{usd(b)} left" + (" — top up soon" if b < 1 else "")
    except Exception as ex:
        return f"couldn't check ({type(ex).__name__})"


def queues():
    """Events that failed three times sit in a dead-letter queue: anything there needs a look."""
    sqs, out = boto3.client("sqs"), []
    for name in ("CHAT_DLQ", "RESEARCH_DLQ"):
        url = os.environ.get(name)
        if url:
            try:
                n = int(sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]["ApproximateNumberOfMessages"])
                if n:
                    out.append(f"{n} failed in {name.lower().replace('_', ' ')}")
            except Exception:
                out.append(f"couldn't check {name.lower()}")
    return ", ".join(out) or "none"
