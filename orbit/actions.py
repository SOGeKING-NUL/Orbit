"""Things that really happen outside the chat: an email, an order. The model can only ask for one. Code shows the person
exactly what would happen, and it runs once, as shown, after their yes.

Nothing here knows about a chat app: a card is a text plus two choices, and each app shows those its own way."""
import re
from typing import Callable, NamedTuple


class NotDone(Exception):
    """Raise this from run() only when it surely didn't happen (refused, bad address). Any other error may have gone
    through, so they're told to check instead of being told it failed."""


class Action(NamedTuple):
    card: Callable  # (args) -> (everything that will happen, word for word; what the yes button says). ValueError: the model fixes its input
    key: Callable   # (args) -> what it's about, like the recipient: a new card about the same thing replaces the old one
    run: Callable   # (uid, args) -> what happened, in plain words
    ready: Callable = lambda uid: None  # (uid) -> why it can't be shown to them yet, for the model; None: it can


ASKS_FIRST = ("Acts for real, but only after their yes. Calling it shows them exactly what you filled in, with a button; nothing happens until they agree. "
              "To change something you already showed them, call it again with everything filled in. ")
SCHEMAS = []  # what the model is offered; each description starts with ASKS_FIRST
RUN = {  # gmail.py adds send_email when the Lambda loads it
    "test": Action(lambda a: ("this is a test. say yes and i'll text you back, nothing else happens\n\ndo it?", "do it"),
                   lambda a: "test", lambda uid, a: "the button test worked. it was only a test, nothing was sent anywhere"),
}

YES = set("yes yep yeah yup y ok okay k sure go send do haan han haa kar kardo krdo karo bhej bhejo bhejdo theek thik confirm confirmed "
          "approve approved 👍 ✅ हाँ हां ठीक भेज कर करो call phone कॉल फोन".split())
NO = set("no nope nah dont cancel stop nahi nahin mat leave never नहीं मत 👎".split())
FILLER = set("it this that ahead please pls now hai h de to him her them for ji bro cool great perfect looks good fine thats thanks thank you "
             "mind है दो usko unko ko laga lagao".split())
# the words that name one act: "call him" is no yes to an email that's waiting, nor "send it" to a call
ACTS = {"send": set("send bhej bhejo bhejdo भेज".split()), "call": set("call phone कॉल फोन".split())}
ONE = set("him her usko unko".split())  # said of one person: with two calls shown, it doesn't say which


def tokens(text):
    """The words of a quick answer, without case, punctuation or emoji skin tones. Every check below reads a text this one way."""
    return re.sub(r"\(voice note\) |[.,!…'’\"-]|[\U0001F3FB-\U0001F3FF\uFE0F]", "", text.strip().lower()).split()


def verdict(text):
    """'yes' or 'no' when the text is nothing but that. "ok but change the subject" is neither: the model reads it."""
    words = [w for w in tokens(text) if w in YES | NO or re.search(r"\w", w)]  # any other emoji says nothing either way
    if not words or len(words) > 8 or "?" in text:
        return None
    for answer, own, also in (("no", NO, FILLER | {"do", "karo", "kar"} | ACTS["send"] | ACTS["call"]), ("yes", YES, FILLER)):
        if any(w in own for w in words) and all(w in own | also for w in words):
            return answer


def names(text, button):
    """The text says the act itself, in the button's own verb or its Hindi: "send it", "bhej do"."""
    verb = button.split()[0]
    return bool(set(tokens(text)) & ACTS.get(verb, {verb}))


def names_another(text, button):
    """The text says a different act than the button does."""
    return any(names(text, verb) for verb in ACTS if verb != button.split()[0])


STATES = {"open": "waiting for their yes, nothing has happened", "expired": "too old now, it never happened", "running": "being done",
          "done": "done", "failed": "didn't go through", "unsure": "may or may not have gone through",
          "declined": "they said no, it never happened", "replaced": "replaced by a newer one, it never happened"}


def state(row, now):
    return "expired" if row["status"] == "open" and row["expires"] <= now.timestamp() else row["status"]


def outcome(row):
    """What the model is told about one approved card."""
    after = {"done": f"done: {row.get('result')}", "failed": f"it did NOT happen: {row.get('result')}",
             "unsure": "it broke partway, so it may or may not have happened. They should check before asking again"}
    return f"- {row['text']}\n  -> {after.get(row['status'], 'it did NOT happen: ' + STATES[row['status']])}"


def plain(rows):
    """The same news without the model, for when it's down."""
    say = {"done": "done", "failed": "that didn't go through", "unsure": "not sure that went through, check before trying again"}
    return "\n\n".join(dict.fromkeys("calling now, i'll tell you what they say" if (r["status"], r["name"]) == ("done", "call_person")
                                     else say.get(r["status"], "that one was too old, ask me again") for r in rows))
