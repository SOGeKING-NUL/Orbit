"""The AWS line on /admin: this bot's own cost once AWS can tell it apart, and until then a figure that says it's the whole account's."""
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
