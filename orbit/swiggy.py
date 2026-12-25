"""Food from their own Swiggy account, through Swiggy's MCP server (JSON-RPC over HTTPS, no session to keep).
It can look and fill the cart. It can't order: TOOLS is every Swiggy tool this code will call, and none of them places or pays.

Local only for now. Swiggy signs people in for an app on http://localhost without approval, and for a hosted one only once its
address is approved, so aws.py doesn't load this and the live bot doesn't have it.

  AWS_PROFILE=personal uv run python -m orbit.swiggy              sign in, then check that a read works
  AWS_PROFILE=personal uv run python -m orbit.swiggy disconnect
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import monid, store, tools

BASE = "https://mcp.swiggy.com"
PORT = 8771
TOOLS = {"get_addresses", "search_restaurants", "search_menu", "get_restaurant_menu", "get_food_cart", "update_food_cart", "flush_food_cart"}
NOT_ORDERED = "Nothing is ordered. This is only their Swiggy cart: they check it, place it and pay in the Swiggy app."


class NotConnected(RuntimeError):
    def __init__(self, why=""):
        super().__init__("their Swiggy isn't connected, or its sign-in has ended. Tell them that in a few words, and that it's connected from the "
                         "computer Orbit runs on. Don't guess restaurants, dishes or prices instead" + (f" (Swiggy said: {why})" if why else ""))


def _http(path, body, token=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream", **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read() or b"{}")


def _why(e):
    try:
        return e.read().decode("utf-8", "replace")[:300]
    except Exception:
        return ""


# ---- signing in ----------------------------------------------------------------

def account(uid):
    row = store.table().get_item(Key={"pk": f"U#{uid}", "sk": "SWIGGY"}, ConsistentRead=True).get("Item")
    return row if row and row.get("access") else None


def _keep(uid, got, row):
    now = datetime.now(timezone.utc)
    row = {**row, "pk": f"U#{uid}", "sk": "SWIGGY", "access": got["access_token"], "refresh": got.get("refresh_token") or "",
           "at": store.iso(now), "until": store.iso(now + timedelta(seconds=int(got.get("expires_in") or 432000)))}
    store.table().put_item(Item=row)
    return row


def connect(uid, browse=webbrowser.open, wait=300):
    """Swiggy's own page asks for their phone and OTP; we only get the code it sends back to this computer."""
    redirect = f"http://localhost:{PORT}/callback"
    client = _http("/auth/register", {"client_name": "Orbit", "redirect_uris": [redirect], "response_types": ["code"],
                                      "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none"})["client_id"]
    verifier, state, got = secrets.token_urlsafe(48), secrets.token_urlsafe(24), {}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

    class Back(BaseHTTPRequestHandler):
        timeout = 5  # a browser may open a connection and say nothing

        def do_GET(self):
            at, q = urlsplit(self.path), dict(parse_qsl(urlsplit(self.path).query))
            ours = at.path == "/callback" and hmac.compare_digest(q.get("state", "").encode(), state.encode())
            if ours:
                got.update(q)
            self.send_response(200 if ours else 404)
            self.end_headers()
            self.wfile.write(b"You can close this and go back to the terminal." if ours else b"")

        def log_message(self, *_):  # the address has the code in it
            pass

    with HTTPServer(("localhost", PORT), Back) as server:
        server.timeout = 1
        browse(f"{BASE}/auth/authorize?" + urlencode({"response_type": "code", "client_id": client, "redirect_uri": redirect, "state": state,
                                                      "code_challenge": challenge, "code_challenge_method": "S256", "scope": "mcp:tools"}))
        end = time.monotonic() + wait
        while not got and time.monotonic() < end:
            server.handle_request()
    if not got.get("code"):
        raise RuntimeError(got.get("error_description") or got.get("error") or "nobody signed in within five minutes")
    return _keep(uid, _http("/auth/token", {"grant_type": "authorization_code", "code": got["code"], "code_verifier": verifier,
                                            "redirect_uri": redirect, "client_id": client}), {"client": client})


def disconnect(uid):
    row = account(uid)
    if row:
        store.table().delete_item(Key={"pk": f"U#{uid}", "sk": "SWIGGY"})
        _http("/auth/logout", {}, row["access"])


def _token(uid, renew=False):
    """A token lasts 5 days, and 30 once renewed, but an expired one can't be renewed: so it's renewed whenever it's a day old."""
    row, now = account(uid), datetime.now(timezone.utc)
    if not row:
        raise NotConnected()
    if not renew and now - store.parse(row["at"]) < timedelta(days=1):
        return row["access"]
    try:
        return _keep(uid, _http("/auth/token", {"grant_type": "refresh_token", "refresh_token": row["refresh"], "client_id": row["client"]}), row)["access"]
    except (OSError, KeyError) as e:  # refused, unreachable or timed out
        if renew or store.parse(row["until"]) <= now:
            raise NotConnected() from e
        return row["access"]


# ---- calling a tool ------------------------------------------------------------

def _call(uid, name, **args):
    if name not in TOOLS:
        raise ValueError(f"{name} isn't one of the Swiggy tools Orbit may use")
    why = ""
    for renew in (False, True):  # a second go only when the sign-in was refused; a cart change isn't repeated blindly
        try:
            token = _token(uid, renew)
        except NotConnected as e:
            raise NotConnected(why) from e
        try:
            out = _http("/food", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, token)
        except urllib.error.HTTPError as e:
            why = _why(e)
            if e.code in (401, 419) and not renew:
                continue
            raise RuntimeError("Swiggy is busy, try again in a minute" if e.code == 429 else f"Swiggy refused it ({e.code}): {why}") from e
        except OSError as e:
            raise RuntimeError("Swiggy didn't answer in time") from e
        fault = out.get("error")
        if fault and fault.get("code") == -32001 and not renew:
            why = fault.get("message", "")
            continue
        if fault:
            raise RuntimeError(f"Swiggy refused it: {fault.get('message')}")
        return _data(out.get("result") or {})


def _data(result):
    """The data of a tool's answer, or its error raised. Swiggy puts it in structuredContent; the text next to it is for people."""
    got = result.get("structuredContent") or {}
    if result.get("isError") or got.get("success") is False:
        fault = got.get("error") or {}
        said = next((b.get("text") for b in result.get("content") or [] if b.get("type") == "text"), "")
        raise RuntimeError("Swiggy said: " + str((fault.get("message") if isinstance(fault, dict) else fault) or said or "it didn't work")[:300])
    if "success" in got and isinstance(got.get("data"), dict):  # its docs show the data bare, and also inside this envelope
        got = {**got, **got["data"]}
    if not got:
        raise RuntimeError("Swiggy's answer couldn't be read")
    return got


def _some(**kv):
    return {k: v for k, v in kv.items() if v not in (None, "", [], {})}


# ---- what the model can do ------------------------------------------------------

def _labels(found):
    """{label: id}. The model gets "home" or "work", never the street or the phone number saved with it. Several with one label are
    numbered by id, because Swiggy re-ranks its list; which number is where is shown only in the terminal, by main()."""
    names = [str(a.get("addressTag") or a.get("addressCategory") or "other").strip().lower() for a in found]
    out = {}
    for name, a in sorted(zip(names, found), key=lambda x: str(x[1]["id"])):
        out[name if names.count(name) == 1 else f"{name} {sum(k.startswith(name + ' ') for k in out) + 1}"] = a["id"]
    return out


def _address(uid, wanted=None):
    row = account(uid)
    if not row:
        raise NotConnected()
    if row.get("address_id") and not wanted:
        return row["address_id"], row["address"]
    found = _labels(_call(uid, "get_addresses").get("addresses") or [])  # ponytail: the first ten, ranked by Swiggy; page through if someone has more
    if not found:
        raise ValueError("they have no address saved in Swiggy. They add one in the Swiggy app first")
    wanted = (wanted or "").strip().lower()
    hits = [wanted] if wanted in found else [k for k in found if wanted in k]
    if len(hits) != 1:
        raise ValueError(f"ask them which of their Swiggy addresses it's for: {'; '.join(hits or found)}. Then call this again with that as address")
    store.table().update_item(Key={"pk": f"U#{uid}", "sk": "SWIGGY"}, UpdateExpression="SET address_id = :i, address = :a",
                              ExpressionAttributeValues={":i": found[hits[0]], ":a": hits[0]})
    return found[hits[0]], hits[0]


def _options(i):
    """An item's sizes and add-ons, with the ids the cart needs. Swiggy has two formats for sizes and wants back the one it gave."""
    out = {}
    if i.get("variantsV2"):
        out["variantsV2"] = [{"group_id": g["groupId"], "pick": g.get("name"), "from": [
            _some(variation_id=v["id"], name=v.get("name"), price=v.get("price"), goes_with=v.get("dependsOn"))
            for v in g.get("variations") or [] if v.get("inStock", 1)]} for g in i["variantsV2"]]
    elif i.get("variations"):
        out["variants"] = [_some(group_id=v.get("groupId"), variation_id=v.get("id"), name=v.get("name"), price=v.get("price"))
                           for v in i["variations"] if v.get("inStock", 1)]
    if out and i.get("priceModel") == "combination":
        out["option_price_is"] = "the full price, not an extra"
    if i.get("addons"):
        out["addons"] = [_some(group_id=g["groupId"], pick=g.get("groupName"), at_least=g.get("minAddons"), at_most=g.get("maxAddons"), **{
            "from": [_some(choice_id=c["id"], name=c.get("name"), price=c.get("price")) for c in (g.get("choices") or [])[:8]]}) for g in i["addons"][:4]]
    return out


def find_food(query=None, restaurant_id=None, veg_only=False, page=1, address=None):
    uid = monid.who
    where, label = _address(uid, address)
    veg_only = str(veg_only).lower() == "true"
    if restaurant_id and query:
        got = _call(uid, "search_menu", query=query, addressId=where, restaurantIdOfAddedItem=str(restaurant_id), vegFilter=int(veg_only))
        return {"deliver_to": label, "items": [_some(
            menu_item_id=i.get("menu_item_id"), name=i.get("name"), price=i.get("price"), veg=i.get("isVeg"), rating=i.get("rating"),
            bestseller=i.get("isBestseller"), restaurant=i.get("restaurant_name"), restaurant_id=i.get("restaurant_id"), **_options(i))
            for i in got.get("items") or [] if i.get("inStock", 1)][:8]}
    if restaurant_id:
        got = _call(uid, "get_restaurant_menu", restaurantId=str(restaurant_id), addressId=where, page=int(page))
        sections = [(" / ".join(x["title"] for x in ([c] if s is c else [c, s]) if x.get("title")) or "other", s)
                    for c in got.get("categories") or [] for s in (c.get("subcategories") or [c])]
        return {"deliver_to": label, "restaurant": (got.get("restaurant") or {}).get("name"), "open": (got.get("restaurant") or {}).get("isOpen"),
                "more_pages": bool(got.get("hasMore")), "note": "to put one in the cart, first call this with its name as query, for its options",
                "menu": {title: [_some(name=i.get("name"), price=i.get("price"), veg=i.get("isVeg"), bestseller=i.get("isBestseller"))
                                                   for i in s.get("items") or [] if i.get("inStock", 1) and (i.get("isVeg") or not veg_only)] for title, s in sections}}
    if not query:
        raise ValueError("say what to look for, or give a restaurant_id to see its menu")
    got = _call(uid, "search_restaurants", query=query, addressId=where)
    places = got.get("restaurants") or []
    shut = {p.get("id") for p in places if p.get("availabilityStatus", "OPEN") != "OPEN"}
    return {"deliver_to": label, "restaurants": [_some(
        restaurant_id=p.get("id"), name=p.get("name"), area=p.get("areaName"), cuisines=(p.get("cuisines") or [])[:3], rating=p.get("avgRating"),
        for_two=p.get("costForTwo"), km=p.get("distanceKm"), minutes=p.get("deliveryTimeMinutes"), offer=p.get("offer"), all_veg=p.get("veg"))
        for p in places if p.get("id") not in shut][:8], "dishes": [_some(
            name=d.get("name"), price=d.get("price"), veg=d.get("isVeg"), restaurant=d.get("restaurantName"), restaurant_id=d.get("restaurantId"),
            minutes=d.get("deliveryTimeMinutes"))
            for d in got.get("dishes") or [] if d.get("inStock", True) and d.get("restaurantId") not in shut and (d.get("isVeg") or not veg_only)][:10],
        "closed_now": [_some(name=p.get("name"), opens=p.get("nextOpenTime")) for p in places if p.get("id") in shut][:3]}


def _cart(uid, where):
    """The cart as it is now. An answer that can't be read is an error, never an empty cart: what's in there could be lost."""
    try:
        got = _call(uid, "get_food_cart", addressId=where)
    except RuntimeError as e:
        if re.search(r"\bcart is empty|\bempty cart", str(e), re.I):
            return {}
        raise
    if not isinstance(got.get("data"), dict):
        raise RuntimeError("couldn't read what's in their Swiggy cart, so don't say what's in it")
    return got["data"]


def _picked(line):
    """The sizes and add-ons chosen on a cart line, as {field, group and id} the way food_cart takes them."""
    return [_some(name=o.get("name"), group_id=o.get("group_id") or o.get("groupId"), **{
        field: str(o.get(field) or o.get("variationId") or o.get("id"))})
        for field, chosen in (("variation_id", (line.get("variants") or []) + (line.get("variantsV2") or [])), ("choice_id", line.get("addons") or []))
        for o in chosen]


def _count(lines):
    """{(item, what was picked on it): how many}, so a large and a regular are two different things."""
    out = {}
    for i in lines or []:
        key = str(i["menu_item_id"]), frozenset(o.get("variation_id") or o.get("choice_id") for o in _picked(i))
        out[key] = out.get(key, 0) + int(i.get("quantity") or 1)
    return out


def _show(cart, label, note="", problem=None):
    if not cart.get("items"):
        return {"deliver_to": label, "cart": "empty", "note": note or NOT_ORDERED}
    p, off = cart.get("pricing") or {}, (cart.get("offers") or {}).get("coupon_discount") or 0
    parts = sum(p.get(k) or 0 for k in ("item_total", "delivery_charge", "taxes_and_charges")) - off
    gap = round((p.get("to_pay") or 0) - parts)
    return _some(deliver_to=label, restaurant=(cart.get("restaurant") or {}).get("name"), items=[_some(
        menu_item_id=str(i.get("menu_item_id")), name=i.get("name"), quantity=i.get("quantity"), price=i.get("final_price"),
        options=_picked(i),
        out_of_stock=True if i.get("in_stock") is False else None) for i in cart["items"]],
        items_cost=p.get("item_total"), delivery=p.get("delivery_charge"), taxes_and_fees=p.get("taxes_and_charges"), discount=off or None, to_pay=p.get("to_pay"),
        # seen by others on real carts: Swiggy's total was hundreds of rupees above its own parts, with no field saying why
        warning=f"to_pay is {gap} rupees more than the parts Swiggy lists, and it doesn't say why. Tell them, so they check it in the app" if gap > 2 else None,
        problem=problem or cart.get("modifier_issue"), note=(note + " " if note else "") + NOT_ORDERED)


def food_cart(items=None, restaurant_id=None, restaurant=None, replace=False, clear=False, address=None):
    uid = monid.who
    where, label = _address(uid, address)
    replace, clear = (str(x).lower() == "true" for x in (replace, clear))
    if clear:
        _call(uid, "flush_food_cart")
        return _show(_cart(uid, where), label)
    cart = _cart(uid, where)
    if not items:
        return _show(cart, label)
    if not restaurant_id:
        raise ValueError("give the restaurant_id the items came with")
    for i in items:
        if not i.get("menu_item_id") or not 1 <= int(i.get("quantity", 1)) <= 20:
            raise ValueError("each item needs the menu_item_id find_food gave you, and a quantity from 1 to 20")
        if i.get("variants") and i.get("variantsV2"):
            raise ValueError("an item takes variants or variantsV2, whichever find_food showed for it, never both")
    # what's in there may be something they put in themselves, in the app: it goes only if they said so
    now, want, inside = _count(cart.get("items")), _count(items), cart.get("restaurant") or {}
    elsewhere = bool(now) and str(inside.get("id")) != str(restaurant_id)  # no id given: can't be sure it's the same place, so it counts as another
    names = {str(i["menu_item_id"]): i.get("name") for i in cart.get("items") or []}
    lost = [(n - (0 if elsewhere else want.get(k, 0)), names[k[0]]) for k, n in now.items() if elsewhere or n > want.get(k, 0)]
    if lost and not replace:
        raise ValueError(f"nothing changed: this would remove {', '.join(f'{n} x {name}' for n, name in lost)}"
                         f"{' from ' + inside['name'] if elsewhere and inside.get('name') else ''}, already in their cart. "
                         + ("A cart holds one restaurant. " if elsewhere else "To keep it, include it in items with the same options and quantity. ")
                         + "If they didn't ask for it to go, ask them; if they did, call again with replace true")
    flushed = bool(lost) and not elsewhere  # another restaurant's cart is replaced by Swiggy itself, so a refusal leaves it as it was
    try:
        if flushed:
            _call(uid, "flush_food_cart")
        put = _call(uid, "update_food_cart", restaurantId=str(restaurant_id), addressId=where, cartItems=[{
            **_some(**{k: i.get(k) for k in ("variants", "variantsV2", "addons")}), "menu_item_id": str(i["menu_item_id"]), "quantity": int(i.get("quantity", 1))}
            for i in items], **_some(restaurantName=restaurant))
    except (RuntimeError, ValueError) as e:
        raise RuntimeError(f"{e}. {'What was in the cart before may be gone. ' if lost else ''}Look at the cart again before saying what's in it") from e
    after = _cart(uid, where)
    return _show(after, label, "" if _count(after.get("items")) == want else "This isn't quite what you asked for: go by what's listed here.",
                 (put.get("data") or {}).get("modifier_issue"))  # only this answer says that an option was refused


PICKS = {"type": "array", "items": {"type": "object"}}
SCHEMAS = [
    {"name": "find_food", "description": "Food delivery from their own Swiggy account, with live prices and only what's open and in stock. With query alone: "
     "restaurants and dishes near them. With restaurant_id too: that dish there, with its sizes, add-ons and the ids food_cart needs. With restaurant_id "
     "alone: the menu. Use it for anything they'd have delivered to eat; find_places is for places to go to.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "A dish, cuisine or restaurant, e.g. 'chicken burger'."},
         "restaurant_id": {"type": "string"}, "veg_only": {"type": "boolean"}, "page": {"type": "integer", "description": "For a long menu."},
         "address": {"type": "string", "description": "Its label, like 'home'. Only to pick or change the delivery address, or when Swiggy says the address is wrong."}}}},
    {"name": "food_cart", "description": "Their real Swiggy cart, the same one they see in the app. With no input it shows it. With items it makes the cart hold "
     "exactly those, so include what should stay. It never orders or pays: they do that in the Swiggy app, so never say it's ordered. When you've "
     "filled it, say what's in it and the to_pay total. "
     "Sizes and required add-ons are theirs to pick: 'regular at 80 or large at 120?' is the whole text, and the cart comes after their answer.",
     "input_schema": {"type": "object", "properties": {
         "restaurant_id": {"type": "string"}, "restaurant": {"type": "string", "description": "Its name."},
         "items": {"type": "array", "items": {"type": "object", "properties": {
             "menu_item_id": {"type": "string"}, "quantity": {"type": "integer"},
             "variants": {**PICKS, "description": "Chosen sizes as {group_id, variation_id}, if find_food showed 'variants'."},
             "variantsV2": {**PICKS, "description": "The same, if it showed 'variantsV2'."},
             "addons": {**PICKS, "description": "Chosen add-ons as {group_id, choice_id}."}}, "required": ["menu_item_id", "quantity"]}},
         "replace": {"type": "boolean", "description": "True only once they've agreed to lose what's in the cart now."},
         "clear": {"type": "boolean", "description": "Empty the cart. Only when they ask."},
         "address": {"type": "string", "description": "Only to pick or change the delivery address."}}}},
]
tools.QUICK += SCHEMAS
tools.RUN.update(find_food=find_food, food_cart=food_cart)


def main():
    from .local import UID
    if "disconnect" in sys.argv[1:]:
        disconnect(UID)
        return print("disconnected")
    print("opening Swiggy's sign-in page in your browser")
    connect(UID)
    print("signed in. checking that a read works...")
    try:
        saved = _call(UID, "get_addresses").get("addresses") or []
    except RuntimeError as e:  # one developer reported that calls from localhost stopped working on 16 Dec 2026 (swiggy-mcp issue 166)
        sys.exit(f"signed in, but Swiggy won't answer: {e}")
    where = {a["id"]: a.get("addressLine") for a in saved}
    print("it works. your saved addresses, by the name the assistant uses:" if saved else "it works, but add an address in the Swiggy app first")
    for label, i in _labels(saved).items():
        print(f"  {label}: {where[i]}")
    if saved:
        try:
            print("your cart now:", ", ".join(f"{i.get('quantity')} x {i.get('name')}" for i in _cart(UID, saved[0]["id"]).get("items") or []) or "empty")
        except RuntimeError as e:
            print("the cart couldn't be read, so adding food won't work yet:", e)
    live = _http("/food", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, _token(UID)).get("result", {}).get("tools", [])
    print("missing on Swiggy's side:", ", ".join(sorted(TOOLS - {t["name"] for t in live})) or "nothing")
    # its docs don't spell out how a chosen size or add-on is sent, so the live schema is the only place to check it
    print("cart input:", json.dumps(next((t.get("inputSchema") for t in live if t["name"] == "update_food_cart"), None)))
    print("\nnow chat with it: AWS_PROFILE=personal uv run python -m orbit.local")


if __name__ == "__main__":
    main()
