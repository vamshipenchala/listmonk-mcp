"""bounce_breakdown: SES validation drops vs real bounces, read-only.

Fixtures mirror the production records seen in Dec 2026 (parsed SES
notification in `meta`), plus the other shapes the parser must survive.
"""

from __future__ import annotations

import json
import logging

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from listmonk_mcp import server


def ses_bounce(btype, subtype, email="x@example.com"):
    """An SES bounce notification, shaped like production's bounce.meta."""
    return {
        "notificationType": "Bounce",
        "mail": {"source": "support@destinyaiastrology.com", "destination": [email]},
        "bounce": {"bounceType": btype, "bounceSubType": subtype,
                   "bouncedRecipients": [{"emailAddress": email, "status": "5.1.1"}]},
    }


def ses_complaint(email="x@example.com", feedback="abuse"):
    return {"notificationType": "Complaint", "mail": {"destination": [email]},
            "complaint": {"complainedRecipients": [{"emailAddress": email}],
                          "complaintFeedbackType": feedback}}


def sns_envelope(inner):
    """Raw SNS HTTP notification: the SES event is a JSON string in Message."""
    return {"Type": "Notification", "MessageId": "m-1", "TopicArn": "arn:aws:sns:us-east-1:1:ses",
            "Message": json.dumps(inner)}


def rec(i, meta, typ="hard", email=None):
    return {"id": i, "type": typ, "source": "ses", "email": email or f"u{i}@example.com", "meta": meta}


class Fake:
    def __init__(self, bounces, campaigns=None):
        self.bounces = bounces
        self.campaigns = campaigns or {}
        self.calls = []

    def __call__(self, method, path, token=None, **kw):
        assert token is None and method == "GET", f"read-only tool made {method} {path}"
        params = kw.get("params") or {}
        self.calls.append((path, params))
        if path == "/api/bounces":
            recs = self.bounces.get(params["campaign_id"], [])
            per, page = params["per_page"], params["page"]
            return {"results": recs[(page - 1) * per: page * per], "total": len(recs),
                    "per_page": per, "page": page}
        if path.startswith("/api/campaigns/"):
            return self.campaigns[int(path.rsplit("/", 1)[1])]
        if path == "/api/campaigns":
            return {"results": list(self.campaigns.values())}
        raise AssertionError(path)


@pytest.fixture
def fake(monkeypatch):
    f = Fake({}, {15: {"id": 15, "name": "India", "sent": 1000, "started_at": "2026-12-04T04:30:04Z"}})
    monkeypatch.setattr(server, "_request", f)
    return f


def breakdown(**kw):
    return json.loads(server.bounce_breakdown(**kw))


# --- Parsing the meta shapes ----------------------------------------------------


def test_parsed_meta_as_seen_in_production():
    assert server._classify_bounce(rec(1, ses_bounce("Permanent", "General"))) == ("real_hard", "General")
    assert server._classify_bounce(rec(2, ses_bounce("Permanent", "EmailValidationSuppressed"))) \
        == ("ses_validation_suppressed", "EmailValidationSuppressed")


def test_raw_sns_string_meta():
    raw = json.dumps(sns_envelope(ses_bounce("Permanent", "EmailValidationSuppressed")))
    assert server._classify_bounce(rec(1, raw)) == ("ses_validation_suppressed", "EmailValidationSuppressed")


def test_sns_envelope_object_and_string_encoded_notification():
    assert server._classify_bounce(rec(1, sns_envelope(ses_bounce("Permanent", "NoEmail"))))[0] == "real_hard"
    assert server._classify_bounce(rec(2, json.dumps(ses_bounce("Transient", "MailboxFull")))) \
        == ("soft", "MailboxFull")


@pytest.mark.parametrize("meta", [None, {}, "", "not json {", {"foo": "bar"}, [1, 2], 42,
                                  {"Message": "also not json"}])
def test_missing_or_unreadable_meta_is_unparsed(meta):
    assert server._classify_bounce(rec(1, meta)) == ("unparsed", None)


def test_complaint_record():
    assert server._classify_bounce(rec(1, ses_complaint(), typ="complaint")) == ("complaints", "abuse")
    assert server._classify_bounce(rec(2, json.dumps(sns_envelope(ses_complaint(feedback=None)))))[0] \
        == "complaints"


def test_transient_record_is_soft_with_subtype():
    assert server._classify_bounce(rec(1, ses_bounce("Transient", "General"), typ="soft")) == ("soft", "General")


def test_undetermined_and_non_bounce_events():
    assert server._classify_bounce(rec(1, ses_bounce("Undetermined", "Undetermined")))[0] == "undetermined"
    assert server._classify_bounce(rec(2, {"notificationType": "Delivery", "delivery": {}}))[0] == "undetermined"


# --- The tool ---------------------------------------------------------------------


def mixed():
    return [
        rec(1, ses_bounce("Permanent", "General")),
        rec(2, ses_bounce("Permanent", "General")),
        rec(3, ses_bounce("Permanent", "NoEmail")),
        rec(4, ses_bounce("Permanent", "OnAccountSuppressionList")),
        rec(5, ses_bounce("Permanent", "EmailValidationSuppressed")),
        rec(6, json.dumps(sns_envelope(ses_bounce("Permanent", "EmailValidationSuppressed")))),
        rec(7, ses_bounce("Transient", "MailboxFull"), typ="soft"),
        rec(8, ses_bounce("Transient", "General"), typ="soft"),
        rec(9, ses_complaint(), typ="complaint"),
        rec(10, ses_bounce("Undetermined", "Undetermined")),
        rec(11, None),
        rec(12, "garbage"),
    ]


def test_breakdown_counts_rates_and_subtypes(fake):
    fake.bounces[15] = mixed()
    (c,) = breakdown(campaign_ids=[15])["campaigns"]
    assert (c["id"], c["name"], c["sent"]) == (15, "India", 1000)
    assert c["ses_validation_suppressed"] == 2
    assert c["real_hard"] == 4 and c["real_hard_by_subtype"] == {"General": 2, "NoEmail": 1,
                                                                 "OnAccountSuppressionList": 1}
    assert c["soft"] == 2 and c["soft_by_subtype"] == {"MailboxFull": 1, "General": 1}
    assert (c["complaints"], c["undetermined"], c["unparsed"]) == (1, 1, 2)
    assert c["real_bounce_rate"] == 0.6 and c["real_hard_rate"] == 0.4  # (4+2)/1000, 4/1000
    # Nothing silently dropped: every record lands in exactly one category.
    assert sum(c[k] for k in server.BOUNCE_CATEGORIES) == c["records"] == 12
    assert c["listmonk_types"] == {"hard": 9, "soft": 2, "complaint": 1}


def test_totals_reconcile_with_listmonk_labels(fake):
    fake.bounces[15] = [rec(i, ses_bounce("Permanent", "General")) for i in range(31)] + \
        [rec(100 + i, ses_bounce("Permanent", "EmailValidationSuppressed")) for i in range(2)] + \
        [rec(200 + i, ses_bounce("Transient", "MailboxFull"), typ="soft") for i in range(4)]
    (c,) = breakdown(campaign_ids=[15])["campaigns"]
    assert c["ses_validation_suppressed"] + c["real_hard"] == c["listmonk_types"]["hard"] == 33
    assert c["soft"] == c["listmonk_types"]["soft"] == 4


def test_pages_through_all_bounces(fake, monkeypatch):
    monkeypatch.setattr(server, "BOUNCE_PAGE", 5)
    fake.bounces[15] = [rec(i, ses_bounce("Permanent", "General")) for i in range(23)]
    (c,) = breakdown(campaign_ids=[15])["campaigns"]
    assert c["real_hard"] == 23 and "truncated" not in c
    pages = [p["page"] for path, p in fake.calls if path == "/api/bounces"]
    assert pages == [1, 2, 3, 4, 5]


def test_page_cap_is_reported_not_silent(fake, monkeypatch):
    monkeypatch.setattr(server, "BOUNCE_PAGE", 2)
    monkeypatch.setattr(server, "BOUNCE_MAX_PAGES", 2)
    fake.bounces[15] = [rec(i, ses_bounce("Permanent", "General")) for i in range(9)]
    (c,) = breakdown(campaign_ids=[15])["campaigns"]
    assert c["records"] == 4 and "truncated" in c


def test_addresses_are_opt_in_and_capped(fake, monkeypatch):
    fake.bounces[15] = mixed()
    (c,) = breakdown(campaign_ids=[15])["campaigns"]
    assert "addresses" not in c and "@" not in json.dumps(c)
    monkeypatch.setattr(server, "BOUNCE_ADDRESS_CAP", 1)
    out = breakdown(campaign_ids=[15], include_addresses=True)
    addr = out["campaigns"][0]["addresses"]
    assert addr["ses_validation_suppressed"] == ["u5@example.com"]  # capped at 1
    assert addr["unparsed"] == ["u11@example.com"]
    assert out["_note"].startswith("Untrusted")


def test_defaults_to_campaigns_started_in_the_last_days(fake, monkeypatch):
    class Now(server.datetime):
        @classmethod
        def now(cls, tz=None):
            return server.datetime(2026, 12, 5, tzinfo=tz)
    monkeypatch.setattr(server, "datetime", Now)
    fake.campaigns[3] = {"id": 3, "name": "Old", "sent": 10, "started_at": "2026-11-01T00:00:00Z"}
    fake.campaigns[4] = {"id": 4, "name": "Draft", "sent": 0, "started_at": None}
    out = breakdown()
    assert out["days"] == 7 and [c["id"] for c in out["campaigns"]] == [15]


def test_zero_sent_gives_no_rate(fake):
    fake.campaigns[15]["sent"] = 0
    fake.bounces[15] = [rec(1, ses_bounce("Permanent", "General"))]
    (c,) = breakdown(campaign_ids=[15])["campaigns"]
    assert "real_bounce_rate" not in c  # null is omitted, not a divide-by-zero


def test_too_many_campaigns_is_refused(fake):
    with pytest.raises(ToolError, match="20"):
        server.bounce_breakdown(campaign_ids=list(range(1, 22)))


def test_read_only(fake):
    fake.bounces[15] = mixed()
    server.bounce_breakdown(campaign_ids=[15], include_addresses=True)
    # Fake asserts GET-only with the read credential on every call.
    assert all(path in ("/api/bounces", "/api/campaigns/15") for path, _ in fake.calls)


# --- campaign_report keeps its columns and adds the split ------------------------


def test_report_appends_split_columns_without_moving_old_ones():
    old = ["id", "name", "started_at", "sent", "opens", "clicks", "open_rate", "click_rate",
           "click_to_open", "bounces_hard", "bounces_soft", "unsubscribes"]
    assert server.REPORT_COLUMNS[: len(old)] == old
    assert server.REPORT_COLUMNS[len(old):] == ["ses_dropped", "real_hard", "soft", "complaints",
                                                "real_bounce_rate", "real_hard_rate", "sequence", "seq_pos"]


def test_report_fills_split_columns(monkeypatch):
    class Now(server.datetime):
        @classmethod
        def now(cls, tz=None):
            return server.datetime(2026, 12, 5, tzinfo=tz)
    monkeypatch.setattr(server, "datetime", Now)
    bounces = {15: mixed()}

    def fake(method, path, token=None, **kw):
        assert method == "GET" and token is None
        p = kw.get("params") or {}
        if path == "/api/campaigns":
            return {"results": [{"id": 15, "name": "India", "sent": 1000, "status": "finished",
                                 "started_at": "2026-12-04T04:30:04Z", "lists": [{"id": 1}]}]}
        if path == "/api/settings":
            return {"privacy.individual_tracking": True}
        if path == "/api/subscribers":
            return {"total": 0}
        if path == "/api/bounces":
            recs = bounces[p["campaign_id"]]
            return {"results": recs if p["page"] == 1 else [], "total": len(recs)}
        raise AssertionError(path)
    monkeypatch.setattr(server, "_request", fake)
    out = json.loads(server.campaign_report())
    row = dict(zip(out["columns"], out["rows"][0]))
    assert (row["ses_dropped"], row["real_hard"], row["soft"], row["complaints"], row["real_bounce_rate"]) \
        == (2, 4, 2, 1, 0.6)
    assert row["real_hard_rate"] == 0.4


# --- Logs ---------------------------------------------------------------------------


def test_request_urls_are_not_logged():
    """httpx logs full URLs at INFO; some carry email addresses."""
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
