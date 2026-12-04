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
import sqlite3

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from listmonk_mcp import server

T0 = "2026-12-01T15:30:00Z"     # campaign 1 started
BEFORE = "2026-11-20T00:00:00Z"
AFTER = "2026-12-02T00:00:00Z"

SCHEMA = """
CREATE TABLE subscribers (id INTEGER PRIMARY KEY, email TEXT, name TEXT, attribs TEXT DEFAULT '{}',
                          status TEXT DEFAULT 'enabled', created_at TEXT DEFAULT '2026-01-01T00:00:00Z');
CREATE TABLE subscriber_lists (subscriber_id INT, list_id INT, status TEXT, created_at TEXT, updated_at TEXT,
                               PRIMARY KEY (subscriber_id, list_id));
CREATE TABLE campaign_views (campaign_id INT, subscriber_id INT, created_at TEXT);
CREATE TABLE link_clicks (campaign_id INT, link_id INT, subscriber_id INT, created_at TEXT);
CREATE TABLE bounces (subscriber_id INT, campaign_id INT, type TEXT, created_at TEXT);
"""


def _split_part(s, sep, n):
    parts = (s or "").split(sep)
    return parts[n - 1] if 0 < n <= len(parts) else ""


class FakeListmonk:
    """listmonk's API over SQLite, enough for the read tools."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(SCHEMA)
        self.db.create_function("SPLIT_PART", 3, _split_part)
        self.tracking = True
        self.lists = {
            1: {"id": 1, "name": "Win-Back Reminder Dec", "optin": "single", "tags": ["cmo"]},
            2: {"id": 2, "name": "Waitlist", "optin": "single", "tags": []},
            3: {"id": 3, "name": "Double list", "optin": "double", "tags": []},
            45: {"id": 45, "name": "mailcheck: invalid (review)", "optin": "single",
                 "tags": ["mailcheck", "do-not-mail", "exclude"]},
            9: {"id": 9, "name": "Reminder target", "optin": "single", "tags": ["cmo"]},
        }
        self.campaigns = {
            1: {"id": 1, "name": "Dec promo", "subject": "Hello", "status": "finished", "started_at": T0,
                "send_at": "2026-12-01T15:30:00Z", "sent": 7, "to_send": 7, "views": 3, "clicks": 2,
                "lists": [{"id": 1, "name": "Win-Back Reminder Dec"}], "template_id": 5,
                "from_email": "Destiny <support@destinyaiastrology.com>",
                "body": '<p>Hi {{ .Subscriber.Attribs.city }}</p><a href="{{ TrackLink "https://a.example/x" }}">Go</a>',
                "altbody": "plain text"},
            2: {"id": 2, "name": "Draft", "subject": "x", "status": "draft", "started_at": None,
                "lists": [{"id": 1, "name": "Win-Back Reminder Dec"}]},
        }
        self.templates = {5: {"body": "<html>{{ template \"content\" . }}<a href=\"{{ UnsubscribeURL }}\">u</a></html>"}}
        self.calls = []

    # --- data helpers
    def sub(self, sid, email, name="", status="enabled", attribs=None):
        self.db.execute("INSERT INTO subscribers (id,email,name,attribs,status) VALUES (?,?,?,?,?)",
                        (sid, email, name, json.dumps(attribs or {}), status))

    def member(self, sid, lid, status="confirmed", created=BEFORE, updated=BEFORE):
        self.db.execute("INSERT INTO subscriber_lists VALUES (?,?,?,?,?)", (sid, lid, status, created, updated))

    def view(self, cid, sid):
        self.db.execute("INSERT INTO campaign_views VALUES (?,?,?)", (cid, sid, AFTER))

    def click(self, cid, sid):
        self.db.execute("INSERT INTO link_clicks VALUES (?,?,?,?)", (cid, 1, sid, AFTER))

    def bounce(self, sid, typ, cid=1):
        self.db.execute("INSERT INTO bounces VALUES (?,?,?,?)", (sid, cid, typ, AFTER))

    # --- SQL translation for SQLite (Postgres-only bits used by the tools)
    @staticmethod
    def sql(fragment: str) -> str:
        fragment = re.sub(r"subscribers\.attribs \? '(\w+)'",
                          r"json_type(subscribers.attribs,'$.\1') IS NOT NULL", fragment)
        assert ";" not in fragment
        return fragment

    def query(self, where, list_id=None, per_page=1, page=1):
        cond = self.sql(where) if where else "1=1"
        if list_id is not None:
            cond += f" AND EXISTS(SELECT 1 FROM subscriber_lists x WHERE x.subscriber_id=subscribers.id AND x.list_id={int(list_id)})"
        total = self.db.execute(f"SELECT COUNT(*) FROM subscribers WHERE {cond}").fetchone()[0]
        rows = self.db.execute(
            f"SELECT id,email,name,attribs,status,created_at FROM subscribers WHERE {cond} ORDER BY id "
            f"LIMIT {int(per_page)} OFFSET {(int(page) - 1) * int(per_page)}").fetchall()
        results = []
        for sid, email, name, attribs, status, created in rows:
            lists = self.db.execute("SELECT list_id, status FROM subscriber_lists WHERE subscriber_id=?",
                                    (sid,)).fetchall()
            results.append({"id": sid, "email": email, "name": name, "attribs": json.loads(attribs),
                            "status": status, "created_at": created,
                            "lists": [{"id": l, "name": self.lists.get(l, {}).get("name"),
                                       "subscription_status": st} for l, st in lists]})
        return {"results": results, "total": total}

    def __call__(self, method, path, token=None, **kw):
        assert token is None, "read tools must use the read credential"
        params = kw.get("params") or {}
        self.calls.append((method, path, params, kw.get("json")))
        if method == "GET" and path == "/api/settings":
            return {"privacy.individual_tracking": self.tracking}
        if method == "GET" and path == "/api/subscribers":
            return self.query(params.get("query"), params.get("list_id"),
                              params.get("per_page", 20), params.get("page", 1))
        if method == "GET" and re.fullmatch(r"/api/campaigns/\d+", path):
            return dict(self.campaigns[int(path.rsplit("/", 1)[1])])
        if method == "GET" and path == "/api/campaigns":
            wanted = params.get("status")
            wanted = [wanted] if isinstance(wanted, str) else wanted
            rows = [c for c in self.campaigns.values() if not wanted or c["status"] in wanted]
            return {"results": rows, "total": len(rows)}
        if method == "GET" and re.fullmatch(r"/api/lists/\d+", path):
            lid = int(path.rsplit("/", 1)[1])
            if lid not in self.lists:
                raise ToolError('listmonk returned 404: {"message":"List not found"}')
            return self.lists[lid]
        if method == "GET" and path == "/api/bounces":
            ses = {"hard": {"notificationType": "Bounce", "bounce": {"bounceType": "Permanent", "bounceSubType": "General"}},
                   "soft": {"notificationType": "Bounce", "bounce": {"bounceType": "Transient", "bounceSubType": "MailboxFull"}},
                   "complaint": {"notificationType": "Complaint", "complaint": {}}}
            rows = self.db.execute("SELECT subscriber_id, type FROM bounces WHERE campaign_id=?",
                                   (int(params["campaign_id"]),)).fetchall()
            recs = [{"subscriber_id": s, "type": t, "meta": ses[t]} for s, t in rows]
            return {"results": recs if params.get("page", 1) == 1 else [], "total": len(recs)}
        if method == "GET" and re.fullmatch(r"/api/templates/\d+", path):
            return self.templates[int(path.rsplit("/", 1)[1])]
        if method == "PUT" and path == "/api/subscribers/query/lists":
            body = kw["json"]
            ids = [r[0] for r in self.db.execute(f"SELECT id FROM subscribers WHERE {self.sql(body['query'])}")]
            for sid in ids:
                for lid in body["target_list_ids"]:
                    self.db.execute("INSERT OR IGNORE INTO subscriber_lists VALUES (?,?,?,?,?)",
                                    (sid, lid, body["status"], AFTER, AFTER))
            return True
        raise AssertionError(f"unexpected {method} {path}")

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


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


# --- campaign_followup -------------------------------------------------------


def test_followup_counts_reconcile(audience):
    d = j(server.campaign_followup(campaign_id=1))
    c, x = d["counts"], d["excluded"]
    # Recipients: on list 1 before T0 and subscribed at send time = 1,2,3,4,5,6,7,10 (8 joined later).
    assert c["sent"] == 8
    # Eligible now: 1,2,3,10 (4 mailcheck-invalid, 5 unsubscribed, 6 blocklisted, 7 hard bounce).
    assert c["eligible"] == 4
    assert x == {"unsubscribed_since": 2, "blocklisted": 1, "hard_bounced": 1, "mailcheck_invalid": 1,
                 "total_distinct": 4}
    assert (c["opened"], c["clicked"], c["opened_not_clicked"], c["not_opened"]) == (2, 1, 1, 2)
    assert c["clicked"] + d["segment_count"] == c["sent"] - x["total_distinct"]  # clicked + not_clicked


@pytest.mark.parametrize("segment,ids", [
    ("not_clicked", [2, 3, 10]), ("opened_not_clicked", [2]), ("not_opened", [3, 10]), ("clicked", [1]),
])
def test_followup_segments_select_the_right_people(audience, segment, ids):
    d = j(server.campaign_followup(campaign_id=1, segment=segment, sample_limit=50))
    assert d["segment_count"] == len(ids)
    assert [r[0] for r in d["sample"]["rows"]] == ids


def test_followup_query_feeds_add_matching_to_list_exactly(audience):
    d = j(server.campaign_followup(campaign_id=1))
    out = server.add_matching_to_list(query=d["query"], list_id=9)
    added = audience.db.execute("SELECT COUNT(*) FROM subscriber_lists WHERE list_id=9").fetchone()[0]
    assert out["added_up_to"] == d["segment_count"] == added == 3


def test_followup_anonymous_click_rows_dont_empty_the_segment(audience):
    # link_clicks has a NULL subscriber_id row; NOT IN would have returned nobody.
    assert j(server.campaign_followup(campaign_id=1))["segment_count"] == 3


def test_followup_can_keep_mailcheck_invalid(audience):
    d = j(server.campaign_followup(campaign_id=1, exclude_mailcheck_invalid=False, sample_limit=50))
    assert 4 in [r[0] for r in d["sample"]["rows"]]
    assert d["excluded"]["total_distinct"] == 3


def test_followup_sample_hides_auto_names_and_pages(audience):
    d = j(server.campaign_followup(campaign_id=1, segment="clicked"))
    assert d["sample"]["rows"] == [[1, "ann@x.com", "Ann Lee"]]
    nc = j(server.campaign_followup(campaign_id=1, sample_limit=2, page=2))
    assert [r[0] for r in nc["sample"]["rows"]] == [10] and nc["sample"]["rows"][0][2] is None


def test_followup_tracking_off_setting_returns_the_error(audience):
    audience.tracking = False
    with pytest.raises(ToolError) as e:
        server.campaign_followup(campaign_id=1)
    assert json.loads(str(e.value)) == {"error": "individual subscriber tracking is off",
                                        "fix": "Settings > Privacy > Individual subscriber tracking"}


def test_followup_views_without_subscriber_ids_return_the_error(audience):
    audience.db.execute("UPDATE campaign_views SET subscriber_id=NULL")
    audience.db.execute("UPDATE link_clicks SET subscriber_id=NULL")
    with pytest.raises(ToolError, match="without subscriber IDs"):
        server.campaign_followup(campaign_id=1)


def test_followup_refuses_unsent_campaigns(lm):
    with pytest.raises(ToolError, match="draft"):
        server.campaign_followup(campaign_id=2)


def test_followup_writes_nothing(audience):
    server.campaign_followup(campaign_id=1)
    assert audience.writes() == []


# --- presend_audit -----------------------------------------------------------


def test_audit_blocks_the_review_list(audience):
    d = j(server.presend_audit(list_ids=[1, 45]))
    assert d["verdict"] == "block" and any("review" in r for r in d["reasons"])


def test_audit_warns_on_typo_and_reports_corrected_exists(lm):
    lm.sub(1, "ann@gmail.con"); lm.member(1, 2)
    lm.sub(2, "ann@gmail.com"); lm.member(2, 3)          # corrected address exists (other list)
    lm.sub(3, "bob@gmial.com"); lm.member(3, 2)          # corrected address doesn't
    d = j(server.presend_audit(list_ids=[2]))
    assert d["verdict"] == "warn" and d["typo_count"] == 2
    assert d["typos"] == [{"email": "ann@gmail.con", "suggested": "ann@gmail.com", "corrected_exists": True},
                          {"email": "bob@gmial.com", "suggested": "bob@gmail.com", "corrected_exists": False}]
    assert d["audience"]["after_exclusions"] == 0  # typo addresses are left out, not blocklisted
    assert lm.writes() == []


def test_audit_counts_audience_mailcheck_bounces_and_roles(audience):
    audience.sub(20, "info@shop.com", attribs={"mailcheck": {"status": "valid", "checked_at": "2025-01-01T00:00:00Z"}})
    audience.member(20, 1)
    audience.bounce(3, "soft")
    d = j(server.presend_audit(list_ids=[1]))
    a = d["audience"]
    assert (a["members"], a["blocklisted"], a["unsubscribed"]) == (10, 1, 2)
    # sendable: enabled + subscribed = 1,2,3,4,7,8,10,20
    assert a["sendable"] == 8 and a["after_exclusions"] == 6  # minus 4 (invalid) and 7 (hard bounce)
    assert d["mailcheck"]["invalid"] == 1 and d["mailcheck"]["stale"] == 1
    assert d["mailcheck"]["never_checked"] == 3  # 7, 8, 10
    assert d["bounces"] == {"soft_any": 1, "hard_or_complaint": 1}
    assert d["role_addresses"] == 1


def test_audit_flags_campaign_without_unsubscribe_link(audience):
    audience.templates[5] = {"body": "<html>{{ template \"content\" . }}</html>"}
    d = j(server.presend_audit(list_ids=[1], campaign_id=1))
    assert d["verdict"] == "block"
    assert any("unsubscribe" in i.lower() for i in d["campaign"]["issues"])


def test_audit_campaign_checks(audience):
    audience.campaigns[1]["body"] += " TODO lorem"
    audience.campaigns[1]["send_at"] = "2026-12-05T04:30:00Z"   # 10 AM IST, not 7:30 AM PST
    audience.db.execute("UPDATE subscribers SET attribs=json_set(attribs,'$.country','India') WHERE id=1")
    audience.db.execute("UPDATE subscribers SET attribs=json_set(attribs,'$.country','United States') WHERE id=2")
    d = j(server.presend_audit(list_ids=[1], campaign_id=1))
    camp = d["campaign"]
    assert camp["send_at_utc"] == "2026-12-05T04:30:00Z"
    assert camp["send_at_pst"] == "2026-12-04 20:30 PST" and camp["send_at_ist"] == "2026-12-05 10:00 IST"
    issues = " | ".join(camp["issues"])
    assert "Attribs.city but no sendable subscriber" in issues
    assert "leftover text" in issues and "lorem" in issues
    assert "several countries" in issues
    assert d["verdict"] == "warn"  # warnings only: has unsubscribe via template, lists match


def test_audit_campaign_list_mismatch_blocks(audience):
    d = j(server.presend_audit(list_ids=[2], campaign_id=1))
    assert d["verdict"] == "block" and any("targets lists [1]" in r for r in d["reasons"])


def test_audit_clean_audience_is_ok(lm):
    lm.sub(1, "ann@x.com", attribs={"mailcheck": {"status": "valid", "checked_at": "2026-12-01T00:00:00Z"}})
    lm.member(1, 2)
    assert j(server.presend_audit(list_ids=[2]))["verdict"] == "ok"


def test_audit_do_not_mail_tag_blocks(lm):
    lm.lists[2]["tags"] = ["do-not-mail"]
    assert j(server.presend_audit(list_ids=[2]))["verdict"] == "block"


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
