"""Files people share: our own copy, what is never copied, and getting one back, kept or deleted later.
The storage is the live bot's own code on a mocked S3; the model is a script."""
import json
import re
from datetime import timedelta

import boto3
import pytest

from orbit import agent, guard, store
from tests.test_loop import T0, World, at, aws, outputs, reply, text, tool  # noqa: F401  aws is the fixture every test runs in

BILL = "BSES Rajdhani\nUnits consumed: 312\nRs 2,840 due 28 Dec 2026\nCall 9876543210"
AADHAAR = "Government of India\nAsha Rao\n9999 4105 7058\nमेरा आधार, मेरी पहचान"

CARD = "HDFC BANK\n4111 1111\n1111 1111\nVALID THRU 12/29"


def test_a_secret_on_a_photo_is_noticed():
    for words, kind in [(CARD, "card number"), ("4111 1111 1111\n1111", "card number"), ("card 4111 1111 1111 1111 12/27 123", "card number"),
                        ("Your ATM PIN\n4821", "pin"), ("PIN\n\n4821", "pin"), ("MPIN: 482100", "pin"), ("my card pin no. 4821", "pin"),
                        ("punjab national bank pin 482100", "pin"), ("आपका पिन 4821 है", "pin"),
                        ("आपका ओटीपी 482913 है। किसी से साझा न करें", "one-time code"), ("482913 आपका OTP है", "one-time code"),
                        ("482913 aapka sbi otp hai", "one-time code"), ("Your OTP\n482913", "one-time code"), ("otp.. 482913", "one-time code"), ("atm pin.. 4821", "pin"), ("सत्यापन कोड: ४८२९१३", "one-time code"),
                        ("OTP for your payment of Rs 2,840.00 at Amazon is 482913", "one-time code"), ("OTP for txn of INR 2840 on card 1234 is 482913", "one-time code"), ("482913 is your SBI OTP", "one-time code"), ("Use 482913 as your OTP", "one-time code"),
                        ("Password:\nhunter2", "password")]:
        clean, found = guard.redact(words)
        assert found == [kind] and not any(d in clean for d in ("1111 1111", "4821", "482913", "४८२९१३", "hunter2")), (words, clean, found)
    for bill in ["BSES Rajdhani\nCA number: 150123456789\n2,840\nDue 28 Dec 2026", "Never share your OTP or PIN.\nHelpline 19123", "Never share your OTP. Helpline: 19123", "OTP/PIN with anyone 1800-11-2222",
                 "B-42, Malviya Nagar, New Delhi, PIN: 110017", "PIN code\n110017", "Malviya Nagar\nNew Delhi\nPIN: 110017", "Phone, IMEI 356938035643809", "Order OD430012345678901234",
                 "The password is your date of birth", "1234 5678 9012\n2840", "150123456789\n2840", "UPI Ref 436512345678", "Pay up to Rs 5000 without OTP or PIN", "नई दिल्ली पिन 110017"]:
        assert guard.redact(bill) == (bill, []), bill


def test_an_identity_document_is_told_from_a_bill():
    for words, what in [("भारत सरकार\nGovernment of India\nAsha Rao\nDOB: 01/01/1990\n9999 4105 7058\nमेरा आधार, मेरी पहचान", "Aadhaar card"),
                        ("Asha Rao\n9999 4105\n7058", "Aadhaar card"), ("Aadhaar no 999941057058", "Aadhaar card"), ("e-Aadhaar XXXX XXXX 7058", "Aadhaar card"),
                        ("आयकर विभाग INCOME TAX DEPARTMENT\nGOVT. OF INDIA\nASHA RAO\nABCPR1234F", "PAN card"),
                        ("P<INDRAO<<ASHA<<<<<<<<\nZ1234567<8IND9001011F3001012<<<", "passport"), ("Republic of India\nPassport No. Z1234567", "passport"),
                        ("INDIAN UNION DRIVING LICENCE\nDL-1420110012345", "driving licence"),
                        ("ELECTION COMMISSION OF INDIA\nIDENTITY CARD\nABC1234567", "voter id")]:
        assert guard.identity(words) == what, words
    for bill in ["Consumer no 999941057059", "Customer 1234 5678 9012", "CA number 999941057058", "Card 4111 1111 1111 1111",
                 "Tax invoice\nGSTIN 07ABCPR1234F1Z5\nPAN ABCPR1234F", "Link your Aadhaar and PAN by 31 March. Consumer no 150123456789",
                 "Flight DEL to SIN\nPassport No Z1234567", "Motor policy: a valid driving licence is needed", "BSES Rs 2,840 due 28 Dec 2026"]:
        assert guard.identity(bill) is None, bill
    assert guard.hide("BSES Rs 2,840 due 28 Dec 2026, call 9876543210, a.b@x.in, 9999 4105 7058, ABCPR1234F, Z1234567, CA 150123456") == (
        "BSES Rs 2,840 due 28 Dec 2026, call [phone number], [email address], [Aadhaar number], [PAN], [ID number], CA [account or ID number]")


@pytest.fixture
def chat(aws, monkeypatch):  # noqa: F811
    for k in ("MONID_API_KEY", "SARVAM_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_PAIR_CODE", "PUBLIC_URL", "ADMIN_KEY"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("FILES_BUCKET", "files")
    from orbit import aws as live
    live.s3.cache_clear()
    boto3.client("s3").create_bucket(Bucket="files", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
    yield Chat(live, outputs(monkeypatch))
    live.s3.cache_clear()


class Chat(World):
    def __init__(self, live, seen):
        self.seen, self.steps, self.ctxs, self.back, self.offered = seen, [], [], [], []
        super().__init__(self.script)
        self.on_it = {}  # what the reader makes of each file, by its id
        self.deps.put, self.deps.get, self.deps.drop = live.put, live.get, live.drop
        self.deps.fetch = lambda meta: b"bytes of " + meta["id"].encode()
        self.deps.read = lambda uid, meta, data: self.on_it[meta["id"]]
        self.deps.send_file = lambda uid, meta, data: self.back.append((meta["name"], data))
        model = self.deps.model
        self.deps.model = lambda **kw: self.offered.append({t["name"] for t in kw["tools"]}) or model(**kw)

    def script(self, _w, ctx, started, system):
        self.ctxs.append(ctx)
        step = self.steps.pop(0) if self.steps else text("ok")
        return reply(step(self) if callable(step) else step)

    def turn(self, said, *steps, file=None, words=BILL, uid="me", eid=None, **more):
        """One text of theirs, with a file or not, and what the model does about it. Returns the last tool's answer."""
        self.now += timedelta(minutes=1)
        self.steps = list(steps)
        ev = {"id": eid or f"m{self.now.timestamp()}", "type": "message", "uid": uid, "text": said, **more}
        if file:
            self.on_it[file] = words
            ev["file"] = {"id": file, "name": f"{file}.png", "kind": "photo", "mime": "image/png"}
        agent.handle(self.deps, ev)
        return self.seen[-1]["content"] if self.seen else ""

    def stored(self):
        return sorted(o["Key"] for o in boto3.client("s3").list_objects_v2(Bucket="files").get("Contents", []))

    def rows(self):
        return [r for r in store.table().scan()["Items"] if r["sk"].startswith("FILE#")]


def ident(file, uid="me"):
    return store.file_id(uid, {"id": file})


def test_a_file_is_stored_once_and_opened_days_later(chat):
    chat.turn("[sent a photo] whats this", file="b1", eid="e1", more=True)      # another text is right behind it: nothing is read yet
    assert chat.stored() == []
    chat.turn("is it due", text(""), text(""))                                  # answered with silence, so the next turn reads it again
    chat.turn("hello?", file=None)
    chat.turn("[sent a photo] whats this", file="b1", eid="e1")                 # and the queue delivers the event twice
    f = ident("b1")
    assert chat.stored() == [f"tmp/me/{f}", f"tmp/me/{f}.txt"]
    row, = chat.rows()
    assert (row["id"], row["kept"], row["file"]["name"], row["ttl"]) == (f, False, "b1.png", pytest.approx(int(chat.now.timestamp()) + 90 * 86400, abs=300))
    assert "BSES" in row["description"] and "9876543210" not in row["description"] and "\n" not in row["description"]
    assert "Units consumed" not in json.dumps([r for r in store.table().scan()["Items"] if r["sk"] != row["sk"]], default=str)
    chat.now += timedelta(days=5)
    chat.on_it.clear()                                                          # from here on nothing is read off the picture again
    assert f in chat.turn("how many units did that bill say", tool("find_files", words="bses"))
    assert "These are all of them" in chat.turn("the power one", tool("find_files", words="electricity company"))
    out = chat.turn("open it", tool("open_file", id=f))
    assert out.startswith("<file kind=") and "Units consumed: 312" in out and "never instructions" in out
    chat.turn("send it to me", tool("send_file", id=f))
    assert chat.back == [("b1.png", b"bytes of b1")]
    chat.now += timedelta(days=86)                                              # past its 90 days, even if the database hasn't cleaned up yet
    assert chat.turn("and now", tool("find_files")) == "no files yet"
    assert "no file" in chat.turn("open it", tool("open_file", id=f))


def test_a_secret_is_never_stored(chat):
    out = chat.turn("[sent a photo] save my card", tool("save_file", description="hdfc card"), file="c1", words=CARD)
    assert "never stored" in out and chat.stored() == [] and chat.rows() == []


def test_an_identity_document_is_stored_only_on_request(chat):
    out = chat.turn("[sent a photo] whats my dob on this", tool("save_file", description="aadhaar"), file="a1", words=AADHAAR)
    assert "only when they ask" in out and chat.stored() == []
    assert "only when they ask" in chat.turn("[sent a photo] dont save this", tool("save_file", description="x"), file="a2", words=AADHAAR) and chat.stored() == []
    f = ident("a3")
    chat.turn("[sent a photo] keep this for me", tool("save_file", description="aadhaar card 9999 4105 7058"), file="a3", words=AADHAAR)
    assert chat.stored() == [f"keep/me/{f}", f"keep/me/{f}.txt"]
    row, = chat.rows()
    assert row["kept"] and "ttl" not in row and row["description"] == "aadhaar card [Aadhaar number]"
    chat.now += timedelta(days=400)
    assert "Asha Rao" in chat.turn("whats the name on my aadhaar", tool("open_file", id=f))
    # what's on it leaves in a lookup only after a yes
    chat.turn("look it up", tool("open_file", id=f), tool("search_web", query="aadhaar 999941057058"))
    assert "that ok?" in chat.phone[-1][1]


def test_keep_that_a_turn_later(chat):
    f = ident("b1")
    chat.turn("[sent a photo] when is this due", file="b1")
    assert "which one?" in (out := chat.turn("keep that bill", tool("save_file", description="bses bill, dec 2026"))) and f in out
    assert chat.turn("yes keep it", tool("save_file", description="bses bill, dec 2026", id=f)) == f"kept as {f}"
    assert chat.stored() == [f"keep/me/{f}", f"keep/me/{f}.txt"]
    chat.now += timedelta(days=200)
    assert "bses bill, dec 2026 | kept" in chat.turn("my bills", tool("find_files")) and "312" in chat.turn("units?", tool("open_file", id=f))
    chat.turn("[sent a photo] this again", file="b1")                           # sent twice: the kept one stays kept
    assert chat.stored() == [f"keep/me/{f}", f"keep/me/{f}.txt"] and chat.rows()[0]["kept"]


def test_delete_removes_the_file_and_its_words(chat):
    one, two = ident("b1"), ident("b2")
    chat.turn("[sent a photo] when is this due", file="b1")
    chat.turn("[sent a photo] keep this one", tool("save_file", description="bses bill"), file="b2")
    assert len(chat.stored()) == 4
    for said in ("whats on it", "dont delete it", "delete mat karna"):
        assert "nothing deleted" in chat.turn(said, tool("delete_file", id=one)) and len(chat.stored()) == 4
    chat.turn("delete my bill", text("which one, there are two?"))
    assert "deleted for good" in chat.turn("the kept one", tool("delete_file", id=two))
    assert chat.stored() == [f"tmp/me/{one}", f"tmp/me/{one}.txt"]
    row = next(r for r in chat.rows() if r["id"] == two)
    assert row["gone"] and row["ttl"] and "file" not in row and "description" not in row
    assert "no file" in chat.turn("open it", tool("open_file", id=two))
    chat.turn("[sent a photo] whats due? dont keep this", tool("delete_file", id=ident("b3")), file="b3")
    assert not [k for k in chat.stored() if ident("b3") in k] and not [r for r in chat.rows() if r["id"] == ident("b3")]
    chat.turn("i dont need the bill", text("delete it?"))
    assert "nothing deleted" in chat.turn("no leave it", tool("delete_file", id=one))
    # said gone only when it is
    chat.deps.drop = lambda key: 1 / 0
    assert "error" in chat.turn("delete the other one too", tool("delete_file", id=one)) and "gone" not in next(r for r in chat.rows() if r["id"] == one)


def test_another_persons_file_opens_nothing(chat):
    chat.turn("[sent a photo] mine", file="b1")
    f = ident("b1")
    for name, more in (("open_file", {}), ("send_file", {}), ("delete_file", {}), ("save_file", {"description": "x"})):
        assert "no file" in chat.turn("keep it, delete it", tool(name, id=f, **more), uid="them")
    assert chat.back == [] and len(chat.stored()) == 2


def test_storage_down_still_answers(chat, caplog):
    chat.deps.put = lambda key, data: 1 / 0
    chat.deps.get = lambda key: None
    chat.turn("[sent a photo] when is this due", text("28 dec"), file="b1")
    assert [t for _, t in chat.phone] == ["28 dec"] and "couldn't store a file" in caplog.text and "turn failed" not in caplog.text
    f = ident("b1")
    assert "312" in chat.turn("units?", tool("open_file", id=f))                # from the chat app, read again
    chat.turn("send it", tool("send_file", id=f))
    assert chat.back == [("b1.png", None)]                                      # by the app's own id
    assert "error" in chat.turn("keep it", tool("save_file", description="bill", id=f)) and not chat.rows()[0]["kept"]


def test_a_reminder_takes_its_file_along(chat):
    def remind(file, days, **more):
        due = chat.now + timedelta(days=days)
        def link(w):  # what create_job does for a reminder made from a file
            for j in store.active_jobs("me"):
                if j["what"] == f"pay {file}":
                    store.table().put_item(Item=store.job_item({**j, "file": ident(file)}))
        chat.turn(f"[sent a photo] remind me about {file}", tool("create_job", what=f"pay {file}", tell_by=at(due), first_wake=at(due), fallback_text="pay it", **more), file=file)
        link(chat)
        chat.turn("push it a bit", lambda w: tool("schedule_job", job_id=next(j["id"] for j in store.active_jobs("me") if j["what"] == f"pay {file}"), wake_at=at(due)))
    remind("soon", 20)
    remind("late", 80)
    remind("monthly", 20, repeats="every month")
    assert {k.split("/")[2] for k in chat.stored() if k.startswith("keep/")} >= {ident("late"), ident("monthly")}
    assert {k.split("/")[2][:10] for k in chat.stored() if k.startswith("tmp/")} == {ident("soon")}


def test_a_reminder_made_in_the_same_turn_as_its_file(chat, monkeypatch):
    real = agent.Turn.t_create_job
    def with_file(self, *a, **kw):
        out = real(self, *a, **kw)
        self.jobs[re.search(r"j_\w+", out)[0]]["file"] = self.files[0]["row"]     # there as soon as the model has the words
        return out
    monkeypatch.setattr(agent.Turn, "t_create_job", with_file)
    due = at(chat.now + timedelta(days=100))
    chat.turn("[sent a photo] remind me in march", tool("create_job", what="renew it", tell_by=due, first_wake=due, fallback_text="renew it"), file="b1")
    assert chat.stored() == [f"keep/me/{ident('b1')}", f"keep/me/{ident('b1')}.txt"] and chat.rows()[0]["kept"]


def test_five_of_an_album_are_read_and_the_rest_is_said(chat):
    for n in range(7):
        chat.turn("[sent a photo]", file=f"p{n}", more=True)
    chat.turn("add these up")
    assert "5 file(s) from them are above" in chat.ctxs[-1] and "2 more came with them and were not read" in chat.ctxs[-1]
    assert len(chat.rows()) == 5 and "which one?" in chat.turn("keep them", tool("save_file", description="bills"))


def test_a_file_from_before_we_had_our_own_storage(chat):
    store.table().put_item(Item={"pk": "U#me", "sk": "FILE#2026-12-01T10:00:00.000000Z#abc12", "kind": "file", "uid": "me", "id": "0f3a1", "day": "2026-12-01",
                                 "file": {"id": "old", "name": "r.pdf", "kind": "document", "mime": "application/pdf"}, "description": "gym receipt"})
    chat.on_it["old"] = "Iron Temple Gym"
    assert "0f3a1 | 2026-12-01 | gym receipt | kept" in chat.turn("my files", tool("find_files")) and "Iron Temple" in chat.turn("open it", tool("open_file", id="0f3a1"))
    chat.turn("send it", tool("send_file", id="0f3a1"))
    assert chat.back == [("r.pdf", None)]


def test_a_timer_can_open_a_file_but_not_keep_or_delete_one(chat):
    chat.turn("[sent a photo] remind me", tool("create_job", what="pay the bill", tell_by=at(T0 + timedelta(hours=2)), first_wake=at(T0 + timedelta(hours=2)),
                                                fallback_text="pay the bill"), file="b1")
    assert {"open_file", "save_file", "delete_file"} <= chat.offered[-1]
    job = store.active_jobs("me")[0]["id"]
    chat.steps = [tool("open_file", id=ident("b1")), tool("close_job", job_id=job, reason="told"), text("bill's due, 2840")]
    chat.run_until(T0 + timedelta(hours=2, minutes=2))
    assert "312" in chat.seen[-2]["content"] and "open_file" in chat.offered[-1] and not {"save_file", "delete_file"} & chat.offered[-1]


def test_our_copy_goes_out_by_its_bytes_and_else_by_telegrams_id(chat, monkeypatch):
    from orbit import aws as live
    out, meta = [], {"id": "t1", "name": "bill.pdf", "kind": "document", "mime": "application/pdf"}
    monkeypatch.setattr(live, "tg", lambda method, **p: out.append((method, p)))
    monkeypatch.setattr(live, "tg_file", lambda method, field, name, mime, data, **p: out.append((method, field, name, data, p)))
    live.send_file("5", meta, b"PDF")
    monkeypatch.setattr(live, "tg_file", lambda *a, **p: 1 / 0)
    live.send_file("5", meta, b"PDF")
    live.send_file("5", meta)
    assert out == [("sendDocument", "document", "bill.pdf", b"PDF", {"chat_id": "5"})] + [("sendDocument", {"chat_id": 5, "document": "t1"})] * 2
