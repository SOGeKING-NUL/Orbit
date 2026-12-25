"""What must never be stored, and what must not leave without a yes. Checked by code, not by the model."""
import re
from urllib.parse import urlsplit

CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
SECRETS = [  # stripped on arrival, before the model, the history or a log sees them
    ("cvv", re.compile(r"\b(?:cvv|cvc)\b\W{0,5}\d{3,4}\b", re.I)),
    ("one-time code", re.compile(r"\b(?:otp|one[- ]time (?:password|code|pin)|verification code)\b[^\d\n]{0,25}\d{4,8}\b"
                                 r"|\b\d{4,8}\b[^\d\n]{0,15}\bis (?:your|the) (?:otp|one[- ]time|verification)", re.I)),
    ("pin", re.compile(r"\b(?:upi |atm |m)?pin\b(?! ?code)[^\d\n]{0,15}\d{4,6}\b", re.I)),
    ("password", re.compile(r"\b(?:password|passcode|pwd)\b\s*(?:is|:|=)\s*\S+", re.I)),
]
PHONE = re.compile(r"(?<!\d)(?:\+?91[ -]?)?[6-9]\d{4}[ -]?\d{5}(?!\d)")
PRIVATE = [  # may go into an outside lookup only after they say yes to that exact value
    ("email address", re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")),
    ("UPI ID", re.compile(r"\b[\w.-]{2,}@[a-z]{2,}\b(?!\.)", re.I)),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("phone number", PHONE),
    ("Aadhaar number", re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)")),
    ("account or ID number", re.compile(r"(?<!\d)\d{9,18}(?!\d)")),
]


def _luhn(digits):
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def redact(text):
    """The text with secrets replaced by a marker, and the kinds that were found."""
    found = []

    def card(m):
        if not _luhn(re.sub(r"\D", "", m[0])):
            return m[0]
        found.append("card number")
        return "[card number removed]"

    text = CARD.sub(card, text)
    for kind, pattern in SECRETS:
        text, n = pattern.subn(f"[{kind} removed]", text)
        if n:
            found.append(kind)
    return text, found


def private(text, also=()):
    """Personal details in the text: (kind, value) pairs. `also` adds exact values, such as their saved address."""
    hits, taken = [], []
    for kind, pattern in PRIVATE:
        for m in pattern.finditer(text):
            if not any(a <= m.start() < b for a, b in taken):  # the first kind that matches a span names it
                hits.append((kind, m[0]))
                taken.append(m.span())
    squashed = re.sub(r"\W+", " ", text).lower()
    hits += [(kind, value) for kind, value in also if value and re.sub(r"\W+", " ", value).lower().strip() in squashed]
    return hits


def core(kind, value):
    """What to compare a detail by: a phone number is its last ten digits, whatever prefix or spacing it was written with."""
    return squash(value)[-10:] if kind == "phone number" else squash(value)


def squash(text):
    """Letters and digits only, so '98765 43210' and '9876543210' compare equal."""
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


def given(url, known):
    """The address appears, as it is, in something they, a search or a page said."""
    bare = re.sub(r"^https?://(www\.)?", "", url.strip().lower()).rstrip("/")
    return bool(bare) and bare in known.lower()


def url_ok(url, known):
    """An address may be opened if it was given, or if it is plain: no query and a short path.
    Anything else is one the model built, which is how data would be carried out."""
    parts = urlsplit(url if "://" in url else "https://" + url)
    path = [p for p in parts.path.split("/") if p]
    return given(url, known) or (not parts.query and not parts.fragment and len(path) <= 3 and all(len(p) <= 40 for p in path))
