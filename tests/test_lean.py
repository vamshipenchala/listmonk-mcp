"""Lean read tools: compact output, and task tools whose SQL is run for real.

The SQL fragments the tools build are executed against an in-memory SQLite
copy of listmonk's tables (same names and columns), through a fake listmonk
API. So these tests check what the fragments actually select -- reconciliation,
exclusions, segments, NULL subscriber ids -- not just how they look.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from fake_listmonk import FakeListmonk as BaseFake
from listmonk_mcp import server

T0 = "2026-12-01T15:30:00Z"     # campaign 1 started
BEFORE = "2026-11-20T00:00:00Z"
AFTER = "2026-12-02T00:00:00Z"

class FakeListmonk(BaseFake):
    """The shared fake, preloaded with the lists and campaigns these tests use."""

    def __init__(self):
        super().__init__()
        self.add_list(1, "Win-Back Reminder Dec", tags=["cmo"])
        self.add_list(2, "Waitlist")
        self.add_list(3, "Double list", optin="double")
        self.add_list(45, "mailcheck: invalid (review)", tags=["mailcheck", "do-not-mail", "exclude"])
        self.add_list(9, "Reminder target", tags=["cmo"])
        self.campaign(1, [1], started_at=T0, send_at=T0, sent=7, name="Dec promo", subject="Hello",
                      views=3, clicks=2, altbody="plain text",
                      body='<p>Hi {{ .Subscriber.Attribs.city }}</p><a href="{{ TrackLink "https://a.example/x" }}">Go</a>')
        self.campaign(2, [1], status="draft", name="Draft", subject="x")

    def member(self, sid, lid, status="confirmed", created=BEFORE, updated=BEFORE):
        super().member(sid, lid, status, created, updated)

    def bounce(self, sid, typ, cid=1):
        super().bounce(sid, typ, cid)


@pytest.fixture
def lm(monkeypatch):
    fake = FakeListmonk()
    monkeypatch.setattr(server, "_request", fake)
    monkeypatch.setattr(server, "_send_token", lambda: pytest.fail("send credential loaded"))
    return fake


@pytest.fixture
def audience(lm):
    """Campaign 1 went to list 1 at T0. Who's who:
    1 opened+clicked   2 opened only   3 nothing   4 nothing, mailcheck invalid
    5 clicked, then unsubscribed       6 blocklisted since   7 hard bounce, opened
    8 joined after the send (not a recipient)   9 on another list only
    10 never-checked attribs, nothing
    """
    for sid, email, status, attribs in [
        (1, "ann@x.com", "enabled", {"mailcheck": {"status": "valid"}}),
        (2, "bo@x.com", "enabled", {"mailcheck": {"status": "unknown"}}),
        (3, "cy@x.com", "enabled", {"mailcheck": {"status": "risky"}}),
        (4, "di@x.com", "enabled", {"mailcheck": {"status": "invalid"}}),
        (5, "ed@x.com", "enabled", {}),
        (6, "fay@x.com", "blocklisted", {}),
        (7, "gus@x.com", "enabled", {}),
        (8, "hal@x.com", "enabled", {}),
        (9, "ivy@x.com", "enabled", {}),
        (10, "jo@x.com", "enabled", {}),
    ]:
        lm.sub(sid, email, name=email.split("@")[0].title() if sid != 1 else "Ann Lee", status=status, attribs=attribs)
    for sid in (1, 2, 3, 4, 7, 10):
        lm.member(sid, 1)
    lm.member(5, 1, status="unsubscribed", updated=AFTER)
    lm.member(6, 1, status="unsubscribed", updated=AFTER)   # blocklisting unsubscribes
    lm.member(8, 1, created=AFTER, updated=AFTER)
    lm.member(9, 2)
    for sid in (1, 2, 7):
        lm.view(1, sid)
    for sid in (1, 5):
        lm.click(1, sid)
    lm.db.execute("INSERT INTO link_clicks VALUES (1, 1, NULL, ?)", (AFTER,))  # anonymous click
    lm.bounce(7, "hard")
    return lm


def j(text):
    return json.loads(text)


# --- Response rules -----------------------------------------------------------


def test_prune_drops_empty_but_keeps_zero_and_false():
    assert server._prune({"a": None, "b": "", "c": [], "d": {}, "e": 0, "f": False, "g": {"h": None}}) \
        == {"e": 0, "f": False}


def test_output_is_compact():
    assert server._out({"a": 1, "b": [1, 2]}) == '{"a":1,"b":[1,2]}'


@pytest.mark.parametrize("tool", ["get_campaign", "list_campaigns", "list_subscribers", "get_campaign_analytics",
                                  "campaign_followup", "presend_audit", "campaign_report"])
def test_lean_tools_do_not_duplicate_output_as_structured_content(tool):
    t = next(t for t in asyncio.run(server.mcp.list_tools()) if t.name == tool)
    assert t.output_schema is None  # structured_output=False: text sent once


def test_errors_are_one_line_with_a_fix(lm):
    with pytest.raises(ToolError) as e:
        server.campaign_followup(campaign_id=2)
    err = json.loads(str(e.value))
    assert set(err) == {"error", "fix"} and "draft" in err["error"]


# --- Part A ---------------------------------------------------------------------


def test_get_campaign_defaults_to_metadata_under_1kb(lm):
    out = server.get_campaign(campaign_id=1)
    d = j(out)
    assert len(out.encode()) < 1024
    assert "body" not in d and "altbody" not in d
    assert d["body_chars"] == len(lm.campaigns[1]["body"]) and d["link_count"] == 1
    assert d["lists"] == [{"id": 1, "name": "Win-Back Reminder Dec"}] and d["started_at"] == T0


def test_get_campaign_body_and_altbody_are_opt_in(lm):
    d = j(server.get_campaign(campaign_id=1, include_body=True))
    assert d["body"] == lm.campaigns[1]["body"] and "altbody" not in d
    assert j(server.get_campaign(campaign_id=1, include_altbody=True))["altbody"] == "plain text"


def test_list_subscribers_defaults_20_rows_4_fields_and_total(lm):
    for i in range(1, 31):
        lm.sub(i, f"u{i}@x.com", name=f"User {i}")
        lm.member(i, 2)
    d = j(server.list_subscribers(list_id=2))
    assert d["total"] == 30 and d["columns"] == ["id", "email", "name", "status"]
    assert len(d["rows"]) == 20 and all(len(r) == 4 for r in d["rows"])
    assert list(d).index("total") < list(d).index("rows")  # counts before rows


def test_list_subscribers_extra_fields_and_caps(lm):
    lm.sub(1, "a@x.com", attribs={"mailcheck": {"status": "valid"}, "city": "Pune"})
    lm.member(1, 2)
    d = j(server.list_subscribers(list_id=2, fields=["mailcheck", "lists"], per_page=500))
    assert d["columns"] == ["id", "email", "name", "status", "mailcheck", "lists"]
    assert d["rows"][0][4] == {"status": "valid"}  # only attribs.mailcheck
    assert d["per_page"] == 100
    with pytest.raises(ToolError, match="unknown field"):
        server.list_subscribers(fields=["password"])


def test_list_campaigns_has_no_bodies_and_caps_per_page(lm):
    d = j(server.list_campaigns(per_page=500))
    assert d["columns"] == ["id", "name", "subject", "status", "lists", "when", "sent"]
    assert "Hi" not in json.dumps(d)  # no body text
    get = next(c for c in lm.calls if c[1] == "/api/campaigns")
    assert get[2]["per_page"] == 50 and get[2]["no_body"] == "true"


def test_analytics_summary_totals_and_links_top10(lm, audience, monkeypatch):
    d = j(server.get_campaign_analytics(campaign_ids=[1]))
    (row,) = d["campaigns"]
    assert (row["views"], row["clicks"], row["unique_clickers"]) == (3, 2, 2)
    assert row["bounces"] == {"hard": 1, "soft": 0, "complaint": 0}

    links = [{"url": f"https://x.example/{i}", "count": i} for i in range(15)]
    real = server._request
    monkeypatch.setattr(server, "_request",
                        lambda m, p, t=None, **kw: links if "analytics/links" in p else real(m, p, t, **kw))
    top = j(server.get_campaign_analytics(campaign_ids=[1], metric="links"))
    assert top["links_total"] == 15 and len(top["top"]) == 10 and top["top"][0]["clicks"] == 14
    assert len(j(server.get_campaign_analytics(campaign_ids=[1], metric="links", limit=3))["top"]) == 3


def test_analytics_always_sends_dates_listmonk_requires(lm, monkeypatch):
    seen = {}
    real = server._request

    def spy(m, p, t=None, **kw):
        if "analytics/" in p:
            seen.update(kw["params"])
            return []
        return real(m, p, t, **kw)
    monkeypatch.setattr(server, "_request", spy)
    server.get_campaign_analytics(campaign_ids=[1], detail="daily")
    assert seen["from"] == "2026-12-01" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", seen["to"])


# --- campaign_report -----------------------------------------------------------


def test_report_rows_and_rates(audience, monkeypatch):
    class Now(server.datetime):
        @classmethod
        def now(cls, tz=None):
            return server.datetime(2026, 12, 3, tzinfo=tz)
    monkeypatch.setattr(server, "datetime", Now)
    d = j(server.campaign_report())
    assert d["campaigns"] == 1
    row = dict(zip(d["columns"], d["rows"][0]))
    assert row["id"] == 1 and row["sent"] == 7 and row["opens"] == 3 and row["clicks"] == 2
    assert row["open_rate"] == 42.9 and row["click_rate"] == 28.6 and row["click_to_open"] == 66.7
    assert row["bounces_hard"] == 1 and row["unsubscribes"] == 2
    assert (row["ses_dropped"], row["real_hard"], row["soft"], row["complaints"]) == (0, 1, 0, 0)
    assert row["real_bounce_rate"] == 14.3  # 1 of 7


def test_report_rejects_unknown_status(lm):
    with pytest.raises(ToolError, match="unknown status"):
        server.campaign_report(status=["draft; DROP TABLE"])


# --- Safety -------------------------------------------------------------------


def test_no_caller_text_reaches_sql(audience):
    """Parameters are ints/enums; list names, emails and attrs in SQL come from
    validated values only."""
    with pytest.raises(Exception):
        server.campaign_followup(campaign_id="1 OR 1=1")  # type: ignore[arg-type]
    with pytest.raises(Exception):
        server.presend_audit(list_ids=["1) OR (1=1"])  # type: ignore[list-item]


def test_get_retries_once_on_dropped_connection(monkeypatch):
    import httpx
    calls = []

    def flaky(method, url, **kw):
        calls.append(method)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected")
        return httpx.Response(200, json={"data": {"ok": True}})
    monkeypatch.setattr(httpx, "request", flaky)
    monkeypatch.setattr(server, "_token", lambda: "u:t")
    assert server._request("GET", "/api/x") == {"ok": True} and len(calls) == 2


def test_writes_never_retry(monkeypatch):
    import httpx
    calls = []

    def flaky(method, url, **kw):
        calls.append(method)
        raise httpx.RemoteProtocolError("Server disconnected")
    monkeypatch.setattr(httpx, "request", flaky)
    monkeypatch.setattr(server, "_token", lambda: "u:t")
    with pytest.raises(ToolError, match="Could not reach"):
        server._request("PUT", "/api/x", json={})
    assert calls == ["PUT"]


def test_new_tools_registered():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"campaign_followup", "presend_audit", "campaign_report"} <= names
