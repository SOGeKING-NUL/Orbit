"""Look-up tools. Read-only: they never change jobs or message anyone.
Results are trimmed here, before the model sees them (a raw hotel search is ~700 KB)."""
import json
import math
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from . import monid, prompts

TZ = ZoneInfo(prompts.TZ)

SCHEMAS = [
    {"name": "find_places",
     "description": "Google Maps search: cafes, restaurants, shops, clinics, anything with a location. "
                    "Gives rating, review count, hours, address, phone, distance and a maps link.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "What to look for, e.g. 'cafe with snacks'."},
         "near": {"type": "string", "description": "A landmark or area to search around, e.g. 'Safdarjung Tomb, Delhi'."},
         "open_now": {"type": "boolean", "description": "Only places open right now."}},
         "required": ["query"]}},
    {"name": "place_reviews",
     "description": "Recent Google reviews and common review topics for one place from find_places. "
                    "Use it to check what a place actually serves, or whether it is really where the map says.",
     "input_schema": {"type": "object", "properties": {"place_id": {"type": "string"}}, "required": ["place_id"]}},
    {"name": "search_web",
     "description": "Web search. Returns titles, links and snippets.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "read_page",
     "description": "Read a web page as text. Use it to confirm dates, prices and deadlines from the source.",
     "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "instagram_posts",
     "description": "Recent Instagram posts, newest first, with the date and full caption (price, sold or not). Give a hashtag to find "
                    "small sellers and makers, or an account to see what that seller has up right now.",
     "input_schema": {"type": "object", "properties": {
         "hashtag": {"type": "string", "description": "One hashtag without #, e.g. 'vintageseikoindia'."},
         "account": {"type": "string", "description": "A username, e.g. 'vintagewatcholic.in'."},
         "max_age_days": {"type": "integer", "description": "Skip older posts. Default 45."}}}},
    {"name": "find_tool",
     "description": "Search a catalog of extra read-only data tools, for what the other lookups don't cover: weather, air quality, "
                    "train or flight status, stock prices, a particular site's data. Gives the best few with their inputs and price.",
     "input_schema": {"type": "object", "properties": {"need": {"type": "string", "description": "What data you need, e.g. 'air quality in a city'."}},
                      "required": ["need"]}},
    {"name": "use_tool",
     "description": "Run one tool that find_tool gave you, with inputs that follow its schema.",
     "input_schema": {"type": "object", "properties": {
         "provider": {"type": "string"}, "endpoint": {"type": "string"},
         "query": {"type": "object", "description": "Its queryParams, if it has any."},
         "body": {"type": "object", "description": "Its body, if it has one."},
         "path": {"type": "object", "description": "Its pathParams, if it has any."}},
         "required": ["provider", "endpoint"]}},
    {"name": "marketplace",
     "description": "Second-hand listings on Facebook Marketplace near a city, still available, with price and date. "
                    "Open a listing's link with read_page for its description and condition.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Short, e.g. 'seiko 5 automatic'."},
         "city": {"type": "string", "description": "A city, never a country, e.g. 'Delhi'."},
         "max_price": {"type": "integer", "description": "In the local currency."}},
         "required": ["query", "city"]}},
]
SLOW = {"instagram_posts", "marketplace"}  # research only: a chat that browses listings itself runs out of time
QUICK = [t for t in SCHEMAS if t["name"] not in SLOW]


def _maps(query):
    return monid.run("litescrape", "/google/maps", query={"type": "search", "gl": "in", "hl": "en", **query})


def _metres(a, b):
    x = math.radians(b[1] - a[1]) * math.cos(math.radians(a[0]))
    return round(6371000 * math.hypot(x, math.radians(b[0] - a[0])))


def find_places(query, near=None, open_now=False):
    q, centre = {"q": query}, None
    if near:
        out = _maps({"q": near})
        hit = out.get("place_results") or (out.get("local_results") or [{}])[0]
        g = hit.get("gps_coordinates")
        if g:
            centre = (g["latitude"], g["longitude"])
            q.update(ll=f"@{centre[0]},{centre[1]},1500m", nearby=True)
        else:
            q["q"] = f"{query} near {near}"
    if str(open_now).lower() == "true":  # the model sometimes sends "false" as text
        q["open_state"] = "now"
    rows, out = [], _maps(q)
    for p in out.get("local_results") or [r for r in [out.get("place_results")] if r]:  # one exact match comes back on its own
        g = p.get("gps_coordinates")
        rows.append({
            "name": p.get("title"), "place_id": p.get("place_id"), "type": p.get("type"),
            "rating": p.get("rating"), "reviews": p.get("reviews"), "price": p.get("price"),
            "hours": p.get("hours") or p.get("open_state"), "address": p.get("address"),
            "phone": str(p.get("phone") or p.get("phone_number") or "") or None,
            "distance_m": _metres(centre, (g["latitude"], g["longitude"])) if centre and g else None,
            "maps": f"https://www.google.com/maps/search/?api=1&query={quote(p.get('title') or '')}"
                    f"&query_place_id={p.get('place_id')}",
        })
    if centre:
        rows.sort(key=lambda r: r["distance_m"] if r["distance_m"] is not None else 1e9)
    return {"centre": near if centre else None, "note": "distance_m is straight-line", "places": rows[:8]}


def place_reviews(place_id):
    out = monid.run("litescrape", "/google/reviews", query={"place_id": place_id, "num": 8, "gl": "in"})
    return {
        "place": out.get("place_info"),
        "topics": [f"{t['keyword']} ({t['mentions']})" for t in out.get("topics") or []],
        "reviews": [{"rating": r.get("rating"), "when": r.get("date"), "text": (r.get("snippet") or "")[:400]}
                    for r in out.get("reviews") or []],
    }


def search_web(query):
    out = monid.run("search1api", "/search", body={"query": query, "max_results": 10})
    rows = [{k: r.get(k) for k in ("title", "link", "snippet")} for r in out.get("results") or []]
    for r in rows:
        if when := instagram_date(r["link"] or ""):
            r["posted"] = ago(when)
    return rows


# ---- things for sale: the age of a post decides whether it's worth mentioning, so code works it out ----

B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def instagram_date(url):
    """An Instagram post's link holds its id, and the id holds the time it was posted."""
    m = re.search(r"instagram\.com/(?:[\w.]+/)?(?:p|reel|tv)/([\w-]{11})(?![\w-])", url)
    if not m:
        return None
    n = 0
    for c in m[1]:
        n = n * 64 + B64.index(c)
    return datetime.fromtimestamp(((n >> 23) + 1314220021721) / 1000, timezone.utc)


def ago(when):
    when, now = when.astimezone(TZ), datetime.now(TZ)
    days = (now.date() - when.date()).days
    return f"{when:%d %b %Y}, " + ("today" if days < 1 else f"{days} day{'s' * (days > 1)} ago")


def instagram_posts(hashtag=None, account=None, max_age_days=45):
    if account:
        out = monid.run("anyapi", "/instagram.user_posts", body={"username": account.strip("@ ")})
    elif hashtag:
        out = monid.run("anyapi", "/instagram.hashtag_recent_posts", body={"hashtag": hashtag.strip("# ").replace(" ", "")})
    else:
        raise ValueError("give a hashtag or an account")
    since, rows, older = datetime.now(timezone.utc) - timedelta(days=int(max_age_days)), [], 0
    for p in _posts(out, "posts"):
        when = datetime.fromtimestamp(p["createdUtc"], timezone.utc) if p.get("createdUtc") else None
        if not when or when < since:
            older += 1
            continue
        text = " ".join(unicodedata.normalize("NFKC", p.get("caption") or "").split())  # sellers write in fancy letters
        rows.append({"posted": ago(when), "account": p.get("username"), "url": p.get("url"),
                     "says_sold": bool(re.search(r"\bsold\b", text, re.I)), "caption": text[:500]})
    return {"posts": rows[:20], "older_posts_skipped": older}


def marketplace(query, city, max_price=None):
    if city.strip().lower() in ("india", "all india"):  # a country lands on its middle (nagpur), far from them
        raise ValueError("give a city, e.g. where they live")
    hit = _maps({"q": city})
    g = (hit.get("place_results") or (hit.get("local_results") or [{}])[0]).get("gps_coordinates")
    if not g:
        raise ValueError(f"couldn't place {city} on the map")
    out = monid.run("anyapi", "/facebook.marketplace", body={
        "query": query, "lat": str(g["latitude"]), "lng": str(g["longitude"]), "dateListed": "last_30_days",
        **({"priceMax": int(max_price)} if max_price else {})})
    rows = [{"posted": ago(datetime.fromtimestamp(p["createdUtc"], timezone.utc)) if p.get("createdUtc") else None,
             "title": p.get("title"), "price": p.get("priceFormatted"), "city": p.get("city"), "url": p.get("url")}
            for p in _posts(out, "listings") if not (p.get("isSold") or p.get("isPending"))][:20]
    return {"note": "all still up and not marked sold", "listings": rows}


def _posts(out, key):
    return ((out.get("output") or out).get("data") or {}).get(key) or []


def _listing(item_id):
    p = monid.run("scrapecreators", "/facebook-marketplace/item", query={"id": item_id})
    made = p.get("creation_time")
    return {"title": p.get("title"), "price": (p.get("price") or {}).get("formatted_amount_zeros_stripped"),
            "posted": ago(datetime.fromisoformat(made)) if made else None, "availability": p.get("availability_text"),
            "where": p.get("location_text"), "description": (p.get("description") or "")[:1500],
            "details": [f"{a.get('attribute_name')}: {a.get('label') or a.get('value')}" for a in p.get("attributes") or []]}


SIGN_UP = re.compile(r"\[[^\]]*\b(?:register|registration|sign ?up|book|buy|tickets?|apply|enrol)\b[^\]]*\]\((https?://[^)\s]+)\)", re.I)


def read_page(url):
    url = url if "://" in url else "https://" + url
    if item := re.search(r"facebook\.com/marketplace/item/(\d+)", url):
        return _listing(item[1])
    out = monid.run("context.dev", "/web/scrape/markdown", query={"url": url, "useMainContentOnly": True})
    text = out.get("markdown") or ""
    links = [u for u in dict.fromkeys(SIGN_UP.findall(text)) if u.rstrip("/") != url.rstrip("/")][:2]
    # models tend to stop at the homepage or FAQ; the date is usually one click further
    hint = f"\n[sign-up page: {' '.join(links)} - deadlines and prices are usually shown there; open it before saying there's no date]" if links else ""
    if not links and urlsplit(url).path.strip("/") and re.search(r"regist|ticket|enrol|last date|deadline", text, re.I):
        hint = f"\n[no sign-up link on this page; the homepage https://{urlsplit(url).netloc}/ usually has it]"
    return text[:8000] + ("\n[cut]" if len(text) > 8000 else "") + hint


# ---- the catalog: any read-only tool on Monid, within a price per call and a monthly budget ----

CALL_USD, MONTH_USD = 0.05, 2.0
ACTION = re.compile(  # whole words, so 'address', 'posts', 'settings' and 'share price' still read as read-only
    r"\b(?:creat\w*|delet\w*|remov\w*|updat\w*|send\w*|sent|tweet\w*|publish\w*|deploy\w*|book(?:s|ing)?|order(?:s|ing)?|buy\w*|"
    r"pay|pays|paying|payments?|purchas\w*|cancel\w*|(?:un)?subscrib\w*|upload\w*|signed|write|writes|edit\w*|set|put|insert\w*|"
    r"add|adds|adding|transfer\w*|withdraw\w*|deposit\w*|charge|charging|recharg\w*|repl(?:y|ies)|comment|like|follow|invit\w*|notif\w*|"
    r"messag(?:e|es|ing)|e-?mail\w*|sms|call|calls|launch\w*|execut\w*|machines?|wallets?|top ?up|submit\w*|register\w*|sign ?up|log ?in|"
    r"disput\w*|refund\w*|webhooks?|cart|checkout|mv|rename\w*|rm|mkdir|resend\w*|on behalf|"
    r"post(?:s|ing)? (?:a|an|to)|(?:re)?start(?:s|ing)? (?:a|an|the|it)|stop(?:s|ping)? (?:a|an|the|it)|move(?:s)? (?:a|the|files?))\b", re.I)
BLOCKED = {"sfs", "smolmachine"}  # Monid's own file store and machines: the owner's files and compute, never the bot's to touch
offered = set()  # (provider, endpoint) find_tool showed; use_tool runs only these. ponytail: per Lambda container, which runs one turn at a time


def _price(t):
    return float(((t.get("price") or {}).get("amount") or {}).get("value") or 0)


def _allowed(t):
    """Read-only and cheap. ponytail: judged from its name and description; Monid has no read-only flag to go by."""
    words = re.sub(r"([a-z])([A-Z])", r"\1 \2", f"{t.get('endpoint', '')} {t.get('description', '')} {t.get('summary', '')}")
    words = re.sub(r"[/_{}.-]+", " ", words)  # '/userCreate' and '/mobile/recharge' read as words
    price = t.get("price") or {}
    return (price.get("type") == "PER_CALL" and (price.get("amount") or {}).get("value") is not None and _price(t) <= CALL_USD
            and t.get("provider") not in BLOCKED and (t.get("method") or "GET").upper() in ("GET", "POST")
            and not ACTION.search(words) and (t.get("metrics") or {}).get("status") != "outage")


def _inputs(schema):
    """A tool's input schema, cut down to what the model needs: each field's type, whether it's required, a short description."""
    out = {}
    for part in ("queryParams", "body", "pathParams"):
        s = (schema or {}).get(part)
        if isinstance(s, dict) and s.get("properties"):
            req = set(s.get("required") or [])
            out[part] = {k: f"{v.get('type', 'any')}{' (required)' if k in req else ''}: {str(v.get('description', ''))[:100]}"
                         for k, v in list(s["properties"].items())[:12]}
    return out


def find_tool(need):
    found = [t for t in monid.discover(need, limit=12) if _allowed(t)][:3]
    offered.update((t["provider"], t["endpoint"]) for t in found)
    with ThreadPoolExecutor(3) as pool:
        details = list(pool.map(lambda t: monid.inspect(t["provider"], t["endpoint"]), found))
    if not found:
        return "nothing in the catalog fits. Use the other lookups, or say you couldn't find it."
    return [{"provider": t["provider"], "endpoint": t["endpoint"], "what": t.get("description"), "price_usd": _price(t),
             "inputs": _inputs(d.get("input"))} for t, d in zip(found, details)]


def use_tool(provider, endpoint, query=None, body=None, path=None):
    if (provider, endpoint) not in offered:
        raise ValueError("run only a tool find_tool gave you in this conversation; call find_tool first")
    t = monid.inspect(provider, endpoint)
    if not t or not _allowed({**t, "provider": provider}):
        raise ValueError("that tool isn't allowed: only read-only tools up to 5 cents a call")
    from . import store
    now = datetime.now(timezone.utc)
    if store.cost_month(now, "monid-catalog") + _price(t) > MONTH_USD:
        raise RuntimeError("this month's budget for extra tools is spent. Use the other lookups")
    try:
        out = monid.run(provider, endpoint, body=body, query=query, path=path, service="monid-catalog", timeout=40)
    except TimeoutError:  # the run goes on at Monid and is billed; book it so the monthly budget still holds
        store.add_cost(now, "monid-catalog", _price(t), monid.who)
        raise
    text = json.dumps(out, ensure_ascii=False, default=str)
    return text[:6000] + ("[cut]" if len(text) > 6000 else "")


RUN = {"find_tool": find_tool, "use_tool": use_tool, "find_places": find_places, "place_reviews": place_reviews, "search_web": search_web, "read_page": read_page,
       "instagram_posts": instagram_posts, "marketplace": marketplace}
