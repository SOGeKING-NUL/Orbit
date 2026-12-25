"""Their calendar, read from its secret iCal address (Google, Outlook or iCloud). Read only: nothing here can change it."""
import ipaddress
import re
import socket
import urllib.request
from datetime import datetime
from urllib.parse import urlsplit

URL = re.compile(r"(?:https?|webcal)://[^\s<>\"']+", re.I)
# Only the calendar services' own feed addresses count: any other .ics link (an invite, a fixture list) is just a link they sent
FEED = re.compile(r"^(?:https|webcal)://(?:calendar\.google\.com/calendar/ical/|outlook\.(?:live|office365)\.com/owa/calendar/"
                  r"|[\w-]+\.icloud\.com/published/)", re.I)


def find_all(text):
    """The calendar feed addresses in their text."""
    return list(dict.fromkeys(u.rstrip(".,)") for u in URL.findall(text or "") if FEED.search(u.rstrip(".,)"))))


def public(url):
    """Only a public https address may be fetched: a pasted link must not reach anything inside AWS."""
    host = urlsplit(url).hostname or ""
    if not url.lower().startswith("https://") or not host or any(
            not ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)):
        raise ValueError("a calendar link has to be a public https address")
    return url


class _Checked(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, public(newurl))  # a redirect is checked like the link


def fetch(url):
    url = public(re.sub(r"^webcal://", "https://", url, flags=re.I))
    with urllib.request.build_opener(_Checked).open(urllib.request.Request(url, headers={"User-Agent": "orbit-calendar"}), timeout=15) as r:
        return r.read(5_000_000)


def events(url, start, end, tz):
    """Events between start and end, repeating ones expanded, in their timezone. ponytail: fetched on every ask; cache if that's slow."""
    import icalendar
    import recurring_ical_events
    out = []
    for e in recurring_ical_events.of(icalendar.Calendar.from_ical(fetch(url))).between(start, end):
        s, f = e["DTSTART"].dt, e["DTEND"].dt if e.get("DTEND") else None
        timed = isinstance(s, datetime)
        if timed:
            s = s.astimezone(tz) if s.tzinfo else s.replace(tzinfo=tz)
            f = (f.astimezone(tz) if f.tzinfo else f.replace(tzinfo=tz)) if isinstance(f, datetime) else None
        else:
            s, f = datetime(s.year, s.month, s.day, tzinfo=tz), None
        out.append({"start": s, "end": f, "all_day": not timed, "title": str(e.get("SUMMARY") or "busy")[:120],
                    "where": str(e.get("LOCATION") or "")[:80]})
    return sorted(out, key=lambda r: (r["start"], not r["all_day"]))
