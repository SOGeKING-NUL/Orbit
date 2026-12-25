"""A pretend Swiggy with the documented answers of the seven tools Orbit may call. Used by the tests (over HTTP) and the evals."""

HOME = {"id": "ad1", "addressTag": "Home", "addressLine": "Flat 4B, Sunrise Apartments, Saket, New Delhi 110017", "phoneNumber": "9812345678"}
WORK = {"id": "ad2", "addressTag": "Work", "addressLine": "Tower 9, Cyber Hub, Gurugram 122002", "phoneNumber": "9812345678"}
PLACES = [
    {"id": "r1", "name": "Burger Barn", "areaName": "Saket", "cuisines": ["Burgers"], "avgRating": 4.3, "costForTwo": "₹400 for two",
     "distanceKm": 1.2, "deliveryTimeMinutes": 24, "availabilityStatus": "OPEN"},
    {"id": "r2", "name": "Patty Lane", "areaName": "Malviya Nagar", "cuisines": ["Burgers", "Fast Food"], "avgRating": 4.0,
     "distanceKm": 3.4, "deliveryTimeMinutes": 38, "availabilityStatus": "OPEN"},
    {"id": "r3", "name": "Midnight Grill", "areaName": "Hauz Khas", "cuisines": ["Burgers"], "avgRating": 4.6,
     "availabilityStatus": "CLOSED", "nextOpenTime": "7 pm"}]
ITEMS = [
    {"menu_item_id": "m1", "name": "Crispy Chicken Burger", "price": 189, "isVeg": False, "restaurant_id": "r1", "restaurant_name": "Burger Barn", "inStock": 1},
    {"menu_item_id": "m2", "name": "Paneer Burger", "price": 169, "isVeg": True, "restaurant_id": "r1", "restaurant_name": "Burger Barn", "inStock": 1},
    {"menu_item_id": "m3", "name": "Fries", "price": 99, "isVeg": True, "restaurant_id": "r1", "restaurant_name": "Burger Barn", "inStock": 1,
     "hasVariants": True, "priceModel": "combination", "variantsV2": [{"groupId": "g1", "name": "Size", "variations": [
         {"id": "v1", "name": "Regular", "price": 99, "inStock": 1}, {"id": "v2", "name": "Large", "price": 149, "inStock": 1}]}]},
    {"menu_item_id": "m4", "name": "Smoky Chicken Burger", "price": 229, "isVeg": False, "restaurant_id": "r2", "restaurant_name": "Patty Lane", "inStock": 1},
    {"menu_item_id": "m5", "name": "Grilled Chicken Burger", "price": 149, "isVeg": False, "restaurant_id": "r3", "restaurant_name": "Midnight Grill", "inStock": 1}]


class Fake:
    def __init__(self, addresses=(HOME,), cart=None, extra=0):
        self.addresses, self.extra, self.calls = list(addresses), extra, []
        self.at, self.lines = cart or (None, [])  # (restaurant id, [(menu item id, quantity, options)])

    def call(self, _uid, name, **a):
        """What swiggy._call returns: the tool's data, or RuntimeError with what Swiggy said."""
        self.calls.append((name, a))
        return getattr(self, name)(**a)

    def changes(self):
        return [n for n, _ in self.calls if n in ("update_food_cart", "flush_food_cart")]

    def get_addresses(self):
        return {"addresses": self.addresses, "pagination": {"page": 1, "total": len(self.addresses), "hasMore": False}, "resolution": {}}

    def search_restaurants(self, query, addressId):
        words = [w.rstrip("s") for w in query.lower().split()]
        dishes = [{"id": i["menu_item_id"], "name": i["name"], "price": i["price"], "isVeg": i["isVeg"], "inStock": True, "restaurantId": i["restaurant_id"],
                   "restaurantName": i["restaurant_name"]} for i in ITEMS if any(w in i["name"].lower() for w in words)]
        return {"restaurants": PLACES, "dishes": dishes, "query": query}

    def search_menu(self, query, addressId, restaurantIdOfAddedItem, vegFilter=0):
        here = [i for i in ITEMS if i["restaurant_id"] == restaurantIdOfAddedItem and (i["isVeg"] or not vegFilter)]
        words = [w.rstrip("s") for w in query.lower().split()]
        return {"items": [i for i in here if any(w in i["name"].lower() for w in words)] or here, "query": query, "hasMore": False}

    def get_restaurant_menu(self, restaurantId, addressId, page=1):
        return {"restaurant": {"id": restaurantId, "name": next(p["name"] for p in PLACES if p["id"] == restaurantId), "isOpen": True}, "hasMore": False,
                "categories": [{"title": "Burgers", "items": [{"id": i["menu_item_id"], **i} for i in ITEMS if i["restaurant_id"] == restaurantId]}]}

    def get_food_cart(self, addressId):
        rows, total = [], 0
        for item_id, n, options in self.lines:
            i = next(x for x in ITEMS if x["menu_item_id"] == item_id)
            size = next((v for g in i.get("variantsV2", []) for v in g["variations"] for o in options if o.get("variation_id") == v["id"]), None)
            price = (size or i)["price"] * n
            total += price
            rows.append({"menu_item_id": item_id, "name": i["name"], "quantity": n, "final_price": price, "in_stock": True, "variants": [size] if size else []})
        if not rows:
            return {"data": {"items": [], "item_count": 0}, "addressId": addressId}
        return {"addressId": addressId, "data": {
            "restaurant": {"id": self.at, "name": next(p["name"] for p in PLACES if p["id"] == self.at)}, "items": rows, "item_count": len(rows),
            "pricing": {"item_total": total, "delivery_charge": 30, "taxes_and_charges": 21, "to_pay": total + 51 + self.extra}, "offers": {"coupon_discount": 0}}}

    def update_food_cart(self, restaurantId, cartItems, addressId, restaurantName=None):
        """Sets the items given and keeps the rest; another restaurant replaces everything without a word, as the real one does."""
        for c in cartItems:
            i = next((x for x in ITEMS if x["menu_item_id"] == c["menu_item_id"] and x["restaurant_id"] == restaurantId), None)
            if not i:
                raise RuntimeError("Swiggy said: Invalid item for this restaurant")
            if i.get("variantsV2") and not c.get("variantsV2"):
                raise RuntimeError("Swiggy said: Please select a variant for this item")
        lines = {} if self.at != restaurantId else {x[0]: x for x in self.lines}
        lines.update({c["menu_item_id"]: (c["menu_item_id"], c["quantity"], c.get("variantsV2") or []) for c in cartItems})
        self.at, self.lines = restaurantId, list(lines.values())
        return self.get_food_cart(addressId)

    def flush_food_cart(self):
        self.at, self.lines = None, []
        return {"statusCode": 0, "statusMessage": "done"}
