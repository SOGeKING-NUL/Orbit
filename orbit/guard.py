"""What must never be stored, and what must not leave without a yes. Checked by code, not by the model."""
import re
from urllib.parse import urlsplit

CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)"
                  # over two lines only in groups of four: a customer number with an amount under it is no card
                  r"|(?<!\d)(?<!\d[ -])\d{4}(?:[ -]\d{4}){0,2}[ \t]*\n[ \t]*\d{4}(?:[ -]\d{4}){0,2}(?![ -]?\d)")
# How the cards in use start, by length. A phone's IMEI passes the same check digit, and so does one in ten order numbers
BRAND = re.compile(r"(?:4\d{3}|5\d{3}|6\d{3}|2[2-7]\d\d|35\d\d|8[12]\d\d)\d{12}|3[47]\d{13}|3[0689]\d{12}|4\d{12}|(?:4|5[0678]|6)\d{17,18}")
OTP = r"(?:\botp\b|\bone[- ]time (?:password|code|pin)\b|\b(?:verification|login|security) code\b|ओ\.? ?टी\.? ?पी|सत्यापन (?:कोड|संख्या)|वेरिफिकेशन कोड|वन[- ]?टाइम (?:पासवर्ड|पिन|कोड))"
CODE = r"(?<!\d)(?!1800|1860)\d{4,8}(?!\d)"  # not the start of a toll-free number: "never share your OTP" stands next to those
SECRETS = [  # stripped on arrival, before the model, the history or a log sees them
    ("cvv", re.compile(r"\b(?:cvv|cvc)\b\W{0,5}\d{3,4}\b", re.I)),
    ("one-time code", re.compile(rf"{OTP}[^\n]{{0,120}}?(?:\bis|\bhai|है):? ?{CODE}"  # first, for "OTP for your payment of Rs 2840 is 482913"
                                 rf"|{OTP}(?:[^\w\n]{{0,5}}|[^\d\n.!?।]{{0,25}})(?:\n\W{{0,5}})?{CODE}"
                                 rf"|{CODE}[^\d\n.!?।]{{0,15}}(?:\b(?:is|hai|as|aa?pk[aie])\b|है|आपका|आपकी|आपके)[^\d\n.!?।]{{0,25}}{OTP}"
                                 rf"|{CODE}[^\d\n]{{0,15}}\bis (?:your|the) (?:otp|one[- ]time|verification)", re.I)),
    ("pin", re.compile(r"(?:\b(?:upi |atm |m)?pin\b(?! ?code)|पिन(?! ?कोड))(?: no\.?| number)?(?:[^\w\n]{0,5}|[^\d\n.!?।]{0,15})(?:\n\W{0,5})?(?<!\d)(?!1800|1860)\d{4,6}(?!\d)", re.I)),
    ("password", re.compile(r"\b(?:password|passcode|pwd)\b\s*(?:is|:|=)\s*(?!(?:your|the|a|an|first|last|not|same)\b)\S+", re.I)),
]
# "New Delhi, PIN 110017" on a bill is an address. ponytail: known by the words in front of it
POSTAL = re.compile(r"\b(?:nagar|road|rd|street|marg|sector|colony|block|floor|flat|plot|vihar|enclave|phase|dist|district|delhi|mumbai|pune|"
                    r"bengaluru|bangalore|kolkata|chennai|hyderabad|ahmedabad|gurugram|gurgaon|noida|jaipur|lucknow|haryana|punjab|rajasthan|gujarat|bihar|"
                    r"maharashtra|karnataka|kerala|telangana|odisha|goa|assam|tamil nadu|(?:uttar|madhya|andhra|himachal) pradesh|west bengal)\b"
                    r"|दिल्ली|नगर|मार्ग|रोड|ज़?िला", re.I)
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
        for end in range(len(m[0]), 12, -1):  # what's written behind it, "4111 ... 1111 12/27", must not hide it
            digits = re.sub(r"\D", "", m[0][:end])
            if not m[0][end:end + 1].isdigit() and BRAND.fullmatch(digits) and _luhn(digits):
                found.append("card number")
                return "[card number removed]" + m[0][end:]
        return m[0]

    text = CARD.sub(card, text)
    for kind, pattern in SECRETS:
        def strip(m):
            before = m.string[:m.start()].rstrip().rsplit("\n", 1)[-1]  # the same line, or the one above when "PIN" starts its own
            if kind == "pin" and re.match(r"(?:pin|पिन)\W", m[0], re.I) and re.search(r"(?<!\d)[1-8]\d{5}$", m[0]) and POSTAL.search(before) \
                    and not re.search(r"\b(?:bank|card|atm|upi)\b", before, re.I):
                return m[0]
            found.append(kind)
            return f"[{kind} removed]"
        text = pattern.sub(strip, text)
    return text, list(dict.fromkeys(found))


# ---- identity documents: kept only when they ask ---------------------------------

AADHAAR = re.compile(r"(?<!\d)(?<!\d[ -])[2-9]\d{3}([ -]?)\d{4}\1\d{4}(?![ -]?\d)")
PAN = r"\b[A-Z]{3}[ABCFGHJLPT][A-Z]\d{4}[A-Z]\b"  # the one inside a GSTIN has digits right before it, so it never fits
DOCUMENT_NO = re.compile(r"\b(?:[A-Z]{2}[ -]?\d{2}[ -]?\d{4}[ -]?\d{7}|[A-Z]{1,3}\d{7})\b")  # driving licence, passport, voter id


def _verhoeff(digits):
    """The check digit of an Aadhaar number. One in ten other numbers passes too."""
    c = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d)
        for _ in range(i % 8):
            n = (1, 5, 7, 6, 2, 8, 3, 0, 9, 4)[n]
        c = ((c + n) % 5 if n < 5 else (c + n) % 5 + 5) if c < 5 else (c - n) % 5 + 5 if n < 5 else (c - n) % 5
    return c == 0


def identity(words):
    """The identity document these words were read off, or None. A bill that only mentions one isn't one.
    ponytail: judged by the words on Indian documents (and any passport's bottom lines). A wrong hit only means it isn't kept until they ask."""
    flat = " ".join(words.split())
    has = lambda pattern, flags=re.I: re.search(pattern, flat, flags)
    numbers = [m for m in AADHAAR.finditer(flat) if _verhoeff(re.sub(r"\D", "", m[0]))]
    if (any(m[1] for m in numbers) or has(r"unique identification authority|मेरा आधार|विशिष्ट पहचान")
            or has(r"aa?dhaa?r|आधार") and (numbers or has(r"[x*]{4}[ -]?[x*]{4}[ -]?\d{4}(?!\d)"))):
        return "Aadhaar card"
    if has(r"permanent account number card|स्थायी लेखा संख्या कार्ड") or (
            has(PAN, 0) and has(r"income tax department|आयकर विभाग") and has(r"gov(?:t|ernment)\.? of india|भारत सरकार")):
        return "PAN card"
    if has(r"\bP(?:<|&lt;)[A-Z]{3}", 0) or has(r"passport|पासपोर्ट") and has(r"republic of india|भारत गणराज्य"):
        return "passport"
    if has(r"driving licen[cs]e|ड्राइविंग लाइसेंस") and (has(r"\b[A-Z]{2}[ -]?\d{2}[ -]?\d{4}[ -]?\d{7}\b", 0)
                                                        or has(r"indian union|union of india|licen[cs]e to drive|transport department|परिवहन")):
        return "driving licence"
    if has(r"election commission of india|निर्वाचन आयोग") and has(r"identity card|elector|\bepic\b|पहचान पत्र"):
        return "voter id"


def hide(text):
    """The text without secrets or anyone's personal numbers: for the line that is kept about a file."""
    text = redact(text)[0]
    for kind, pattern in [*PRIVATE, ("ID number", DOCUMENT_NO)]:
        text = pattern.sub(f"[{kind}]", text)
    return text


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
