"""Secrets are stripped on arrival; personal details are spotted before a lookup leaves."""
from orbit import guard


def test_secrets_are_removed():
    for text, kind in [("my card is 4111 1111 1111 1111 cvv 123", "card number"), ("otp is 482913 for hdfc", "one-time code"),
                       ("482913 is your OTP, do not share", "one-time code"), ("atm pin 4821", "pin"), ("upi pin is 482100", "pin"),
                       ("wifi password: hunter2", "password")]:
        clean, found = guard.redact(text)
        assert kind in found and not any(d in clean for d in ("4111", "4829", "4821", "hunter2")), (text, clean)
    for harmless in ["pin code 110017", "order 1234 5678 9012 3456 0000", "remind me at 4:30", "reset my netflix password", "paid 18500 rent"]:
        assert guard.redact(harmless) == (harmless, []), harmless


def test_personal_details_are_spotted():
    hit = lambda text, **kw: [k for k, _ in guard.private(text, **kw)]
    assert hit("call 9876543210 or +91 98765 43210") == ["phone number", "phone number"]
    assert hit("pay aman@okhdfc, mail a.b@gmail.com, pan ABCDE1234F") == ["email address", "UPI ID", "PAN"]
    assert hit("aadhaar 1234 5678 9012") == ["Aadhaar number"] and hit("account 123456789012345") == ["account or ID number"]
    assert hit("plumber near B-42 Second Floor, Malviya Nagar", also=[("address", "B-42, second floor, Malviya Nagar")]) == ["address"]
    assert hit("vegetarian dosa place in indiranagar under 400 open till 11") == []


def test_only_given_or_plain_addresses_open():
    known = 'results: [{"link": "https://shop.example/item?id=42&ref=abc"}] and they said see www.irctc.co.in/nget'
    assert guard.url_ok("https://shop.example/item?id=42&ref=abc", known) and guard.url_ok("irctc.co.in/nget/", known)
    assert guard.url_ok("https://punemarathon.example/register", known)            # plain: no query, short path
    assert not guard.url_ok("http://collector.example/log?d=mom+has+diabetes", known)
    assert not guard.url_ok("https://x.example/a/b/c/d/e", known) and not guard.url_ok("https://x.example/" + "a" * 60, known)
