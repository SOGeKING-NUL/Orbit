"""The AWS line on /admin: this bot's own cost once AWS can tell it apart, and until then a figure that says it's the whole account's."""
import base64
import json
from datetime import timedelta

import pytest

from orbit import store, web
from tests.test_loop import T0, aws  # noqa: F401  (aws: the pretend table, for every test here)


@pytest.fixture
def ce(monkeypatch):
    """A pretend Cost Explorer. ce.groups is what it answers, ce.asked what it was asked: every request costs $0.01."""
    class CE:
        groups, asked = [], []

        def get_cost_and_usage(self, **q):
            self.asked.append(q)
            if self.groups is None:
                raise TimeoutError
            return {"ResultsByTime": [{"Groups": [{"Keys": [tag, name], "Metrics": {"UnblendedCost": {"Amount": str(cost)}}} for tag, name, cost in self.groups]}]}
    fake, real = CE(), web.boto3.client
    fake.asked = []
    monkeypatch.setattr(web.boto3, "client", lambda name, **k: fake if name == "ce" else real(name, **k))
    return fake


def shown(aws):
    store.add_cost(T0, "sarvam-105b", 0.25, "me")
    return web.render(T0, store.costs("2026-12-01"), aws, "none", "none")


def test_while_the_tag_is_off_the_figure_is_the_whole_accounts(ce):
    ce.groups = [("project$", "Amazon DynamoDB", 1.5), ("project$", "AWS Lambda", 0.0)]  # what the real account answered on 28 Dec 2026
    cost = web.aws_cost(T0)
    assert cost["whole"] and cost["total"] == 1.5
    page = shown(cost)
    assert "the whole account: not only this bot" in page and "$1.50" in page
    assert "hasn't reported this bot's own share for this month yet" in page  # true with the tag off, and with it on but no data yet
    assert "without AWS" in page and '<div class="big">$0.2500</div>' in page  # not added to what the bot costs


def test_only_other_projects_have_the_tag(ce):
    ce.groups = [("project$", "AWS Lambda", 1.0), ("project$orbit", "AWS Lambda", 2.0)]
    cost = web.aws_cost(T0)
    assert cost["whole"] and cost["services"] == {"Lambda": 3.0}  # one service under two tags is added up


def test_once_the_tag_is_on_only_this_bots_cost_counts(ce):
    ce.groups = [("project$", "Amazon DynamoDB", 5.0), ("project$orbit", "AWS Lambda", 2.0), ("project$orbit-sarvam", "AWS Lambda", 0.5)]
    cost = web.aws_cost(T0)
    assert not cost["whole"] and cost["total"] == 0.5 and cost["services"] == {"Lambda": 0.5}
    page = shown(cost)
    assert "all services" in page and '<div class="big">$0.7500</div>' in page and "$7.50 for the whole account" in page


def test_a_real_zero_is_the_bots_own(ce):
    ce.groups = [("project$", "Amazon DynamoDB", 5.0), ("project$orbit-sarvam", "AWS Lambda", 0.0)]
    cost = web.aws_cost(T0)
    assert not cost["whole"] and cost["total"] == 0 and "of $5.00 for the whole account" in shown(cost)


def test_no_answer_from_aws_is_not_a_zero(ce):
    ce.groups = None
    page = shown(web.aws_cost(T0))
    assert "unavailable (TimeoutError)" in page and "without AWS" in page


def test_it_asks_aws_as_little_as_it_can(ce):
    ce.groups = [("project$", "AWS Lambda", 1.0)]
    for later, refresh, asked in ((0, False, 1), (11 * 60, False, 1), (11 * 60, True, 2), (11 * 60 + 59, True, 2), (12 * 60, True, 3), (24 * 60, False, 4)):
        web.aws_cost(T0 + timedelta(minutes=later), refresh)
        assert len(ce.asked) == asked, (later, refresh)


def test_a_figure_kept_by_the_old_version_is_asked_for_again(ce):
    store.table().put_item(Item={"pk": "CONFIG", "sk": "aws_cost", "month": "2026-12", "ts": str(T0.timestamp()),
                                 "data": json.dumps({"total": 9.0, "services": {"Lambda": 9.0}, "at": "x"})})
    ce.groups = [("project$", "AWS Lambda", 1.0)]
    assert web.aws_cost(T0)["whole"] and len(ce.asked) == 1


def test_admin_sign_in_form_and_cookie(monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", "s3c ret+&\n")  # a stray newline in the stored password mustn't lock the owner out
    for name in ("monid_balance", "queues", "aws_cost"):
        monkeypatch.setattr(web, name, lambda *a: "none")
    sent = lambda raw: web.route({"rawPath": "/admin", "body": base64.b64encode(raw).decode(), "isBase64Encoded": True,  # how Lambda passes a form on
                                  "requestContext": {"http": {"method": "POST"}}})
    seen = lambda *cookies: web.route({"rawPath": "/admin", "cookies": list(cookies)})["statusCode"]
    for bad in (b"key=wrong", b"key=", b"", b"key=%FF", b"\xff\xfe"):
        no = sent(bad)
        assert no["statusCode"] == 401 and "cookies" not in no and "wrong" not in no["body"]
    ok = sent(b"key=s3c+ret%2B%26")
    assert ok["statusCode"] == 303 and ok["headers"]["Location"] == "/admin" and "s3c" not in str(ok)
    cookie, *flags = ok["cookies"][0].split("; ")
    assert {"HttpOnly", "Secure", "SameSite=Strict", "Path=/admin"} <= set(flags)
    assert seen("other=1", cookie) == 200
    until, sig = cookie.removeprefix("admin=").split(".")
    for bad in ("admin=", "admin=made-up", f"admin={int(until) + 1}.{sig}", f"admin={'9' * 5000}.{sig}", f"admin={until}", f"x{cookie}"):
        assert seen(bad) == 401
    assert seen(web.ticket("s3c ret+&", 1)) == 401  # signed, but its 30 days are over
    monkeypatch.setenv("ADMIN_KEY", "new one")
    assert seen(cookie) == 401                       # a new password ends every sign-in
    monkeypatch.setenv("ADMIN_KEY", "")
    assert sent(b"key=")["statusCode"] == 401 and seen(web.ticket("", int(until))) == 401  # no password set: nobody gets in
