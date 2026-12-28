"""The facts on something they shared, kept with the reminder: are they really on it, and does a text say the ones that matter?
Checked by code: the model takes them from words software read off a picture, and either of the two can get a digit wrong."""
import re
from datetime import date, timedelta

MONTHS = ("jan|जन", "feb|फर|फ़र", "mar|मार्च", "apr|अप्रै", "may|मई", "jun|जून", "jul|जुला", "aug|अग", "sep|सित", "oct|अक", "nov|नव", "dec|दिस")
NAME = (r"(?P<m>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
        r"|(?:" + "|".join(m.split("|", 1)[1] for m in MONTHS) + r")[\u0900-\u097F]*)(?![a-z])")
YEAR = r"(?:[\s,./'’-]{0,3}(?P<y>20\d\d|(?<=[-./'’])\d\d)(?![\d:]))?"  # two digits only when joined to the date: "28-Dec-26", not "28 dec 10am"
DATES = [re.compile(p, re.I) for p in (
    r"(?<![\d.])(?P<y>20\d\d)-(?P<m>\d\d)-(?P<d>\d\d)(?!\d)",
    r"(?<![\d./-])(?P<d>\d{1,2})[/.-](?P<m>\d{1,2})[/.-](?P<y>20\d\d|\d\d)(?![\d/-])",
    r"(?<![\d.,])(?P<d>\d{1,2})(?:st|nd|rd|th)?(?: of)?[\s./-]*" + NAME + YEAR,
    NAME + r"[\s./-]*(?P<d>\d{1,2})(?:st|nd|rd|th)?(?![\d:])" + YEAR)]
TIME = re.compile(r"(?<![\d:,./])(?:(?P<h>\d{1,2})(?:[:.](?P<mi>\d\d))?\s*(?P<ap>[ap])\.?m\b"
                  r"|(?P<h2>[01]?\d|2[0-3]):(?P<mi2>[0-5]\d)(?::\d\d)?(?!\d)|(?P<h3>[01]\d|2[0-3])[:.]?(?P<mi3>[0-5]\d)(?=\s*h(?:ou)?rs?\b))", re.I)
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
PAID = re.compile(r"\bfare\b|(?<!be )\bpaid\b(?! by)", re.I)
GROUPED = re.compile(r"(?<!\d)\d+(?:[ -]\d+)+(?!\d)")  # a booking number may be written in groups on one side only
MONEY = re.compile(r"(?:\brs\.?|₹|\binr|[$€£])\s*\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?\s*(?:rs\b|rupees|/-)|(?<!\d)\d{1,3}(?:,\d{2,3})+(?:\.\d+)?(?!\d)"
                   r"|(?:(?<=amount )|(?<=amount is )|(?<=bill of ))\d[\d,]*(?:\.\d+)?", re.I)


def digits(text):
    return re.sub(r"\d", lambda m: str(int(m[0])), text)  # an electricity bill may have ०-९


def plain(number):
    """2,840 and 2840.00 are the same amount."""
    n = number.replace(",", "")
    return (n.rstrip("0").rstrip(".") if "." in n else n).lstrip("0") or "0"


def read(text):
    """(dates, times, what's left of the text). A date is (day, month, year or None, as written); a time is (minutes of the day it can mean, as
    written): 4:55 is two of them until something says am or pm. ponytail: month names only in English and Hindi."""
    dates, times = [], []

    def a_date(m):
        d, y = int(m["d"]), int(m["y"] or 0)
        mo = int(m["m"]) if m["m"].isdigit() else next(i for i, names in enumerate(MONTHS, 1) if re.match(names, m["m"], re.I))
        d, mo = (mo, d) if mo > 12 else (d, mo)  # 12/28/2026. Otherwise the day comes first, as it does in India
        try:
            date(2024, mo, d)
        except ValueError:
            return m[0]
        dates.append((d, mo, y + 2000 if 0 < y < 100 else y or None, m[0].strip()))
        return " " * len(m[0])

    def a_time(m):
        h, mi = int(m["h"] or m["h2"] or m["h3"]), int(m["mi"] or m["mi2"] or m["mi3"] or 0)
        if m["ap"]:
            h = h % 12 + 12 * (m["ap"].lower() == "p")
        both = not m["ap"] and 0 < h <= 12
        times.append(({h * 60 + mi, (h * 60 + mi + 720) % 1440} if both else {h * 60 + mi}, m[0].strip()))
        return " " * len(m[0])

    text = digits(text)
    for pattern in DATES:
        text = pattern.sub(a_date, text)
    return dates, times, TIME.sub(a_time, text)


def unfound(details, source):
    """The dates, times and numbers in the details that the source doesn't have, in any way of writing them."""
    source, (dates, times, rest) = digits(source), read(details)
    on_dates, on_times, _ = read(source)
    known = {plain(n) for n in NUMBER.findall(source)} | {re.sub(r"\D", "", run) for run in GROUPED.findall(source)}
    out = [w for d, mo, y, w in dates if w.lower() not in source.lower()
           and not any((d, mo) == (d2, mo2) and (not y or not y2 or y == y2) for d2, mo2, y2, _ in on_dates)]
    out += [w for mins, w in times if not any(mins & m for m, _ in on_times)]
    rest = GROUPED.sub(lambda m: " " if re.sub(r"\D", "", m[0]) in known else m[0], rest)
    return out + [n.rstrip(",") for n in NUMBER.findall(rest) if plain(n) not in known]


def amounts(text):
    """Amounts of money, as written. One that's paid already, like a ticket's fare, isn't what they need to hear."""
    text = digits(text)
    return [m[0].strip().rstrip(",") for m in MONEY.finditer(text) if not PAID.search(text[max(0, m.start() - 12):m.end() + 8])]


def keep_found(details, source):
    """The details without the parts that say something the source doesn't."""
    return ", ".join(p for p in re.split(r"[,;]\s+", details) if p.strip() and not unfound(p, source))


def fill(details, what, source):
    """The details, plus an amount, date or time that only the job's own description has, if it's really on the source: told to put them all
    in the details, sarvam-105b still splits them between the two. A bare "2840" gets the source's "Rs 2,840", so that it counts as an amount."""
    on_it = {plain(NUMBER.search(a)[0]): a for a in amounts(source)}
    details, what = (t if amounts(t) else NUMBER.sub(lambda m: on_it.get(plain(m[0]), m[0].rstrip(",")) + "," * m[0].endswith(","), t) for t in (details, what))
    (dates, times, _), (dates2, times2, _) = read(details), read(what)
    extra = [] if amounts(details) else amounts(what)[:1]
    extra += [w for has, more in ((dates, dates2), (times, times2)) if not has for *_, w in more]
    return ", ".join(filter(None, [details, *(w for w in extra if not unfound(w, source))]))


def unsaid(details, text, now, reminding=False):
    """What the text leaves out of the amount, the date and the time in the details, each as written there. One of each is enough: a bill has
    its own date next to the due date. `now` is their local time. A reminder may say "tomorrow" or "monday" for the date, and has no use for
    one that's past; a confirmation gives the date itself, so that they can compare it with what they sent."""
    dates, times, _ = read(details)
    said_dates, said_times, rest = read(text)
    said, today, out = {plain(n) for n in NUMBER.findall(rest)}, now.date(), []
    money = amounts(details)
    if money and not any(abs(float(plain(NUMBER.search(a)[0])) - float(n)) < 1 for a in money for n in said):
        out.append(money[0])

    def away(d, mo, y):  # days from today; without a year, the nearest one
        return min(((date(yr, mo, 1) + timedelta(days=d - 1) - today).days for yr in ([y] if y else range(today.year - 1, today.year + 2))), key=abs)

    def says(d, mo, y):
        n, due = away(d, mo, y), re.search(r"\bdue (today|tomorrow)\b", text, re.I)
        if reminding and due and n != ("today", "tomorrow").index(due[1].lower()):  # on the 26th it wrote "due tomorrow 28 dec"
            return False
        words = {0: "today|tonight|aaj", 1: "tomorrow|tmrw|kal", 2: "day after|parso"}.get(n, "(?!)")
        words += rf"|{n} (?:days?|din)|{today + timedelta(days=n):%A}" if 0 < n < 7 else ""
        return (any((d, mo) == s[:2] for s in said_dates) or re.search(rf"\b{d}(?:st|nd|rd|th)\b|\b(?:due|on|by|before|till|the) {d}\b(?![:.,]\d)|\b{d} (?:ko|tak|tar)", text, re.I)
                or reminding and re.search(rf"\b(?:{words})\b", text, re.I))

    ahead = [d for d in dates if away(*d[:3]) >= 0] if reminding else dates
    if reminding and dates and not ahead:
        return out
    minute = now.hour * 60 + now.minute
    if times and not (reminding and any(abs(m - minute) <= 15 for mins, _ in times for m in mins)) and not any(
            mins & s for mins, _ in times for s, _ in said_times) and not any(m % 60 == 0 and plain(str(m // 60 % 12 or 12)) in said for mins, _ in times for m in mins):
        out.append(times[0][1])
    if ahead and not any(says(*d[:3]) for d in ahead) and not (reminding and times and any(away(*d[:3]) == 0 for d in ahead)):
        soon = {0: " (today)", 1: " (tomorrow)"}
        out.append(" or ".join(w + (soon.get(n, f" (in {n} days)") if reminding else "") for *d, w in ahead for n in [away(*d)]))
    return out
