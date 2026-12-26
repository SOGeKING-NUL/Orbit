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
PHONE = re.compile(r"(?<!\d)(?:\+?91[ -]?|0)?[6-9]\d{4}[ -]?\d{5}(?!\d)")  # a mobile
# A landline counts only with its 0 or +91 in front: ten bare digits are as likely an order id. The area code takes 2 to 4 of the ten
# digits and the number the rest, so a date (01-12-2026) or an amount never fits
LANDLINE = re.compile(r"(?<![\w./])(?<!\d-)\(?(?:0|\+91[ -]?\(?0?)(?:[1-8]\d\)?[ -]{0,2}[2-7]\d{3}[ -]?\d{4}|[1-8]\d{2}\)?[ -]{0,2}[2-7]\d{2}[ -]?\d{4}"
                      r"|[1-8]\d{3}\)?[ -]{0,2}[2-7]\d(?:\d[ -]?\d{3}|[ -]?\d{4}))(?!\d)")
PRIVATE = [  # may go into an outside lookup only after they say yes to that exact value
    ("email address", re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")),
    ("UPI ID", re.compile(r"\b[\w.-]{2,}@[a-z]{2,}\b(?!\.)", re.I)),
    ("PAN", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("phone number", PHONE),
    ("phone number", LANDLINE),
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


GAP = r"[ ().-]{0,2}"  # what people put between the digits of a number


def _written(ten, text):
    """Where a number whose ten digits fit that pattern stands in the text, with whatever is written in front of it. Not one behind another
    country's code ("+65 6123 4567" is ten digits too), a stretch of a longer number, or a UPI ID."""
    return [m[0] for m in re.finditer(rf"(?<!\d)(?:(?:(?:\+|00){GAP})?91{GAP})?(?:0{GAP})?{ten}(?![\d@])", text)
            if not re.search(rf"(?:\+|(?<!\d)00)\d{{0,3}}{GAP}$", text[:m.start()])]


def has_phone(phone, text):
    """That phone number is in the text, however either was spaced or prefixed."""
    ten = re.sub(r"\D", "", str(phone))[-10:]
    return len(ten) == 10 and bool(_written(GAP.join(ten), text))


def phones(text):
    """The numbers in the text that could be called, in any grouping ("987-654-3210"): wider than PHONE, for judging where one came from.
    A landline only with its 0 or +91, like LANDLINE."""
    return _written(rf"[6-9](?:{GAP}\d){{9}}", text) + [m[0] for m in LANDLINE.finditer(text)]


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
