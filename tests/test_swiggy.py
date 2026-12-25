"""The real client over real HTTP, against a pretend Swiggy on this computer."""
import json
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from moto import mock_aws

from evals.fake_swiggy import HOME, WORK, Fake
from orbit import clock, monid, store, swiggy


class Shop:
    """Swiggy's sign-in and tool endpoints. `good` is the token it accepts right now."""

    def __init__(self):
        self.fake, self.good, self.asked, self.renewals, self.refuse = Fake(), "t1", [], True, None

    def answer(self, path, body, token):
        self.asked.append((path, body))
        if path == "/auth/register":
            return 201, {"client_id": "c1"}
        if path == "/auth/token":
            if body["grant_type"] == "refresh_token":
                if not self.renewals or body["refresh_token"] != "r1":
                    return 400, {"error": "invalid_grant"}
                self.good = "t2"
                return 200, {"access_token": "t2", "refresh_token": "r2", "expires_in": 2592000}
            return 200, {"access_token": "t1", "refresh_token": "r1", "expires_in": 432000}
        if path == "/auth/logout":
            return 200, {}
        if self.refuse:
            return 401, {"error": {"message": self.refuse}}
        if token != self.good:
            return 401, {"error": {"code": -32001, "message": "expired"}}
        try:
            data = self.fake.call("", body["params"]["name"], **body["params"]["arguments"])
        except RuntimeError as e:
            return 200, {"result": {"isError": True, "structuredContent": {"success": False, "error": {"message": str(e)}}}}
        return 200, {"result": {"content": [{"type": "text", "text": "for people"}], "structuredContent": data}}


@pytest.fixture
def shop(monkeypatch):
    s = Shop()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            code, out = s.answer(self.path, body, (self.headers.get("Authorization") or "").removeprefix("Bearer "))
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(out).encode())

        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    monkeypatch.setattr(swiggy, "BASE", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(swiggy, "PORT", _free_port())
    monkeypatch.setattr(monid, "who", "me")
    with mock_aws():
        store.reset()
        store.create_table()
        yield s
        store.reset()
    server.shutdown()


def _free_port():
    import socket
    with socket.socket() as x:
        x.bind(("127.0.0.1", 0))
        return x.getsockname()[1]


def sign_in(state=None):
    """The browser: Swiggy sends it back to this computer with a code."""
    def browse(url):
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert q["code_challenge_method"] == "S256" and q["scope"] == "mcp:tools"
        back = f"{q['redirect_uri']}?code=x&state={state or q['state']}"

        def visit():
            try:
                urllib.request.urlopen(back, timeout=5)
            except OSError:
                pass
        threading.Thread(target=visit, daemon=True).start()
    return browse


def connected(**row):
    now = datetime.now(timezone.utc)
    store.table().put_item(Item={"pk": "U#me", "sk": "SWIGGY", "access": "t1", "refresh": "r1", "client": "c1", "at": store.iso(now),
                                 "until": store.iso(now + timedelta(days=5)), **row})


def test_sign_in_and_out(shop):
    with pytest.raises(swiggy.NotConnected):
        swiggy.find_food("burger")
    with pytest.raises(RuntimeError, match="nobody signed in"):
        swiggy.connect("me", sign_in(state="forged"), wait=2)
    swiggy.connect("me", sign_in(), wait=20)
    assert swiggy.account("me")["access"] == "t1"
    assert swiggy.find_food("burger")["deliver_to"] == "home"
    swiggy.disconnect("me")
    assert shop.asked[-1][0] == "/auth/logout" and swiggy.account("me") is None


def test_it_cannot_order(shop):
    connected()
    for name in ("place_food_order", "confirm_order", "delete_address", "create_address"):
        with pytest.raises(ValueError, match="isn't one of"):
            swiggy._call("me", name)
    assert shop.asked == []


def test_a_refused_sign_in_is_renewed_once(shop):
    connected()
    shop.good = "t2"
    assert swiggy.find_food("burger")["restaurants"]
    assert swiggy.account("me")["refresh"] == "r2"  # it rotates: the old one is dead


def test_a_day_old_sign_in_is_renewed_before_it_ends(shop):
    connected(at=store.iso(datetime.now(timezone.utc) - timedelta(days=2)))
    swiggy.find_food("burger")
    assert swiggy.account("me")["access"] == "t2"


def test_an_ended_sign_in_is_said_plainly(shop):
    connected()
    shop.good, shop.renewals = "t9", False
    with pytest.raises(swiggy.NotConnected, match="isn't connected"):
        swiggy.find_food("burger")


def test_swiggys_own_reason_is_shown(shop):  # what one developer saw from localhost since 16 Dec 2026
    connected()
    shop.refuse = "HAProxy headers required in production"
    with pytest.raises(RuntimeError, match="HAProxy"):
        swiggy.find_food("burger")


def test_street_and_phone_never_reach_the_model(shop):
    connected()
    shop.fake.addresses = [HOME, WORK]
    with pytest.raises(ValueError, match="home; work") as e:
        swiggy.find_food("burger")
    out = swiggy.find_food("burger", address="Work")
    assert out["deliver_to"] == "work" and swiggy.find_food("burger")["deliver_to"] == "work"  # asked once, then kept
    for private in ("9812345678", "4B", "Sunrise", "Tower"):
        assert private not in json.dumps(out) + str(e.value)


def test_two_addresses_with_one_name_are_numbered_the_same_way_each_time():
    other = {**HOME, "id": "ad3", "addressLine": "221B, Baker Street, Marylebone, London"}
    assert swiggy._labels([HOME, WORK, other]) == swiggy._labels([other, HOME, WORK]) == {"home 1": "ad1", "work": "ad2", "home 2": "ad3"}


def test_an_address_saved_again_is_found_again(shop):
    connected()
    swiggy.find_food("burger")
    shop.fake.addresses = [{**HOME, "id": "new"}]
    swiggy.find_food("burger", address="home")
    assert swiggy.account("me")["address_id"] == "new"


def test_only_open_places_and_veg(shop):
    connected()
    out = swiggy.find_food("burger")
    assert [r["name"] for r in out["restaurants"]] == ["Burger Barn", "Patty Lane"] and out["closed_now"][0]["name"] == "Midnight Grill"
    assert "Midnight Grill" not in json.dumps(out["dishes"])
    assert [d["name"] for d in swiggy.find_food("burger", veg_only="true")["dishes"]] == ["Paneer Burger"]
    assert "Fries" in json.dumps(swiggy.find_food(restaurant_id="r1"))


def test_fill_change_and_clear_the_cart(shop):
    connected()
    large = swiggy.find_food("fries", restaurant_id="r1")["items"][0]["variantsV2"][0]
    assert large["group_id"] == "g1" and large["from"][1]["variation_id"] == "v2"
    fries = {"menu_item_id": "m3", "quantity": 1, "variantsV2": [{"group_id": "g1", "variation_id": "v2"}]}
    out = swiggy.food_cart([{"menu_item_id": "m1", "quantity": 2}, fries], restaurant_id="r1")
    assert out["to_pay"] == 189 * 2 + 149 + 51 and out["items"][1]["options"] == [{"name": "Large", "variation_id": "v2"}] and "Nothing is ordered" in out["note"]
    assert "warning" not in out and "different" not in out["note"]
    with pytest.raises(ValueError, match="1 x Fries"):  # left out: say so instead of dropping it
        swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}], restaurant_id="r1")
    assert len(shop.fake.lines) == 2
    out = swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}], restaurant_id="r1", replace=True)
    assert [(i["name"], i["quantity"]) for i in out["items"]] == [("Crispy Chicken Burger", 1)]
    assert swiggy.food_cart(clear=True)["cart"] == "empty"


def test_another_restaurants_cart_is_not_lost_silently(shop):
    connected()
    shop.fake.at, shop.fake.lines = "r1", [("m2", 1, [])]
    with pytest.raises(ValueError, match="1 x Paneer Burger from Burger Barn"):
        swiggy.food_cart([{"menu_item_id": "m4", "quantity": 1}], restaurant_id="r2", replace="false")
    assert shop.fake.changes() == []
    with pytest.raises(RuntimeError, match="may be gone"):  # agreed to, and then Swiggy refuses the new item
        swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}], restaurant_id="r2", replace=True)
    assert shop.fake.lines == [("m2", 1, [])]  # it was never cleared by hand, so it's still there
    assert swiggy.food_cart([{"menu_item_id": "m4", "quantity": 1}], restaurant_id="r2", replace=True)["restaurant"] == "Patty Lane"


def test_fewer_or_a_different_size_counts_as_losing_something(shop):
    connected()
    large, regular = ([{"group_id": "g1", "variation_id": v}] for v in ("v2", "v1"))
    shop.fake.at, shop.fake.lines = "r1", [("m1", 3, []), ("m3", 1, large)]
    fries = lambda size: {"menu_item_id": "m3", "quantity": 1, "variantsV2": size}
    with pytest.raises(ValueError, match="2 x Crispy Chicken Burger,"):
        swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}, fries(large)], restaurant_id="r1")
    with pytest.raises(ValueError, match="1 x Fries"):
        swiggy.food_cart([{"menu_item_id": "m1", "quantity": 3}, fries(regular)], restaurant_id="r1")
    assert shop.fake.changes() == []
    out = swiggy.food_cart([{"menu_item_id": "m1", "quantity": 4}, fries(large)], restaurant_id="r1")  # more is fine
    assert [i["quantity"] for i in out["items"]] == [4, 1]


@pytest.mark.parametrize("answer", [{"addressId": "ad1"}, {"data": None, "addressId": "ad1"}])
def test_a_cart_that_cannot_be_read_is_not_an_empty_one(shop, answer):
    connected()
    shop.fake.get_food_cart = lambda addressId: answer
    with pytest.raises(RuntimeError, match="couldn't read"):
        swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}], restaurant_id="r1")
    assert shop.fake.changes() == []


def test_an_empty_cart_said_as_an_error_still_takes_food(shop):
    connected()
    real = shop.fake.get_food_cart

    def read(addressId):
        if not shop.fake.lines:
            raise RuntimeError("Cart is empty")
        return real(addressId)
    shop.fake.get_food_cart = read
    assert swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}], restaurant_id="r1")["to_pay"] == 240


def test_a_cart_without_a_restaurant_id_is_treated_as_another_restaurants(shop):
    connected()
    shop.fake.at, shop.fake.lines = "r1", [("m2", 1, [])]
    real = shop.fake.get_food_cart
    shop.fake.get_food_cart = lambda addressId: {"data": {**real(addressId)["data"], "restaurant": None}}
    with pytest.raises(ValueError, match="A cart holds one restaurant"):
        swiggy.food_cart([{"menu_item_id": "m2", "quantity": 1}], restaurant_id="r2")
    assert shop.fake.changes() == []


def test_a_refused_option_is_passed_on(shop):
    connected()
    real = shop.fake.update_food_cart
    shop.fake.update_food_cart = lambda **a: {"data": {**real(**a)["data"], "modifier_issue": "extra cheese isn't available with this size"}}
    assert "extra cheese" in swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}], restaurant_id="r1")["problem"]


def test_menu_sections_with_one_name_are_both_there(shop):
    connected()
    shop.fake.get_restaurant_menu = lambda **a: {"categories": [
        {"title": c, "subcategories": [{"title": "Veg", "items": [{"id": "x", "name": f"{c} one", "isVeg": True}]}]} for c in ("Pizza", "Burgers")]}
    assert set(swiggy.find_food(restaurant_id="r1")["menu"]) == {"Pizza / Veg", "Burgers / Veg"}


def test_a_silent_connection_does_not_hold_up_the_sign_in(shop, monkeypatch):
    import socket
    held = []

    def browse(url):
        held.append(socket.create_connection(("localhost", swiggy.PORT), timeout=5))
        sign_in()(url)
    swiggy.connect("me", browse, wait=25)
    assert swiggy.account("me")


def test_a_total_that_does_not_add_up_is_flagged(shop):
    connected()
    shop.fake.extra = 529
    assert "529 rupees more" in swiggy.food_cart([{"menu_item_id": "m1", "quantity": 1}], restaurant_id="r1")["warning"]


def test_a_local_chat_leaves_the_live_bots_reminders_alone(shop):
    now = datetime.now(timezone.utc)
    for uid in ("555", "owner"):
        store.table().put_item(Item=store.job_item({"id": f"j_{uid}", "uid": uid, "what": "x", "status": "active", "wake_at": store.iso(now - timedelta(minutes=1)),
                                                    "tell_by": store.iso(now), "attempts": 0}))
        store.table().put_item(Item=store.message_item(uid, "assistant", "hi", now - timedelta(minutes=5)))
    woken, sent = [], []
    from orbit.agent import Deps
    deps = Deps(model=None, send=lambda uid, t, c=None: sent.append(uid) or "1", enqueue=lambda ev: woken.append(ev["uid"]), now=lambda: now)
    clock.tick(deps, "owner")
    assert (woken, sent) == (["owner"], ["owner"])
    clock.tick(deps)
    assert (woken, sent) == (["owner", "555"], ["owner", "555"])
