"""import_subscribers and get_import_status: subscribe-only, named lists, bounded."""

from __future__ import annotations

import asyncio
import csv
import io
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from listmonk_mcp import server

LISTS = {7: {"id": 7, "name": "Import test"}, 8: {"id": 8, "name": "Win-Back Reminder Nov"}}


class Fake:
    def __init__(self, import_status="none", post_error=None, logs=""):
        self.import_status = import_status
        self.post_error = post_error
        self.logs = logs
        self.calls = []

    def __call__(self, method, path, token=None, **kw):
        self.calls.append((method, path, token, kw))
        if method == "GET" and path.startswith("/api/lists/"):
            lid = int(path.rsplit("/", 1)[1])
            if lid not in LISTS:
                raise ToolError('listmonk returned 404: {"message":"List not found"}')
            return LISTS[lid]
        if method == "GET" and path == "/api/import/subscribers":
            return {"name": "mcp-import.csv", "total": 3, "imported": 2, "status": self.import_status}
        if method == "GET" and path == "/api/import/subscribers/logs":
            return self.logs
        if method == "POST" and path == "/api/import/subscribers":
            if self.post_error:
                raise ToolError(self.post_error)
            return {"name": "mcp-import.csv", "total": 0, "imported": 0, "status": "importing"}
        raise AssertionError(f"unexpected {method} {path}")

    def posts(self):
        return [c for c in self.calls if c[0] != "GET"]

    def sent(self):
        """(params, csv rows) of the single import POST."""
        (_, _, token, kw), = self.posts()
        assert token is None  # read credential, like every other tool
        name, body, ctype = kw["files"]["file"]
        assert name.endswith(".csv") and ctype == "text/csv"
        return json.loads(kw["data"]["params"]), list(csv.DictReader(io.StringIO(body.decode())))


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(server, "_request", f)
    return f


ROWS = [
    {"email": "a@x.com", "name": "Ann", "attribs": {"city": "Pune", "plan": "plus"}},
    {"email": "b@y.org"},
    {"email": "c@z.io", "name": 'Quote "Comma", Inc'},
]


def test_builds_csv_and_sends_fixed_subscribe_params(fake):
    out = server.import_subscribers(list_ids=[7], rows=ROWS)
    params, rows = fake.sent()
    assert params == {
        "mode": "subscribe", "subscription_status": "confirmed", "delim": ",", "lists": [7],
        "overwrite": False, "overwrite_userinfo": False, "overwrite_subscription_status": False,
    }
    assert [r["email"] for r in rows] == ["a@x.com", "b@y.org", "c@z.io"]
    assert json.loads(rows[0]["attributes"]) == {"city": "Pune", "plan": "plus"}
    assert rows[1]["name"] == "" and json.loads(rows[1]["attributes"]) == {}
    assert rows[2]["name"] == 'Quote "Comma", Inc'  # CSV quoting survives
    assert out["started"] and out["rows_sent"] == 3
    assert out["lists"] == [{"id": 7, "name": "Import test"}]


def test_overwrite_touches_names_and_attribs_but_never_subscription_status(fake):
    server.import_subscribers(list_ids=[7], rows=ROWS, overwrite=True)
    params, _ = fake.sent()
    # listmonk's own `overwrite` would re-confirm people who unsubscribed.
    assert params["overwrite"] is False
    assert params["overwrite_userinfo"] is True
    assert params["overwrite_subscription_status"] is False


def test_only_the_named_lists_are_sent(fake):
    server.import_subscribers(list_ids=[8, 7, 8], rows=ROWS)
    params, _ = fake.sent()
    assert params["lists"] == [7, 8]


def test_unknown_list_is_refused_before_anything_is_sent(fake):
    with pytest.raises(ToolError, match="404"):
        server.import_subscribers(list_ids=[7, 99], rows=ROWS)
    assert fake.posts() == []


def test_no_lists_is_refused(fake):
    with pytest.raises(ToolError, match="at least one list"):
        server.import_subscribers(list_ids=[], rows=ROWS)
    assert fake.calls == []


def test_invalid_and_duplicate_rows_are_skipped_and_counted(fake):
    rows = ROWS + [
        {"email": ""}, {"name": "no email"}, {"email": "not-an-email"},
        {"email": "x@x.com' OR '1'='1"}, {"email": "ok@x.com", "attribs": "not an object"},
        {"email": "A@X.com"},  # duplicate of a@x.com, different case
        "just a string",
    ]
    out = server.import_subscribers(list_ids=[7], rows=rows)
    _, sent = fake.sent()
    assert [r["email"] for r in sent] == ["a@x.com", "b@y.org", "c@z.io"]
    assert out["skipped"]["invalid_email_or_attribs"] == 6
    assert out["skipped"]["duplicate_email"] == 1
    assert "(empty)" in out["skipped"]["invalid_examples"]


def test_all_rows_invalid_sends_nothing(fake):
    out = server.import_subscribers(list_ids=[7], rows=[{"email": "nope"}])
    assert out["started"] is False and fake.posts() == []
    assert out["skipped"]["invalid_email_or_attribs"] == 1


def test_row_cap(fake):
    rows = [{"email": f"u{i}@x.com"} for i in range(server.IMPORT_ROW_CAP + 1)]
    with pytest.raises(ToolError, match="5000"):
        server.import_subscribers(list_ids=[7], rows=rows)
    assert fake.calls == []


def test_5000_rows_is_allowed(fake):
    rows = [{"email": f"u{i}@x.com", "name": f"User {i}"} for i in range(server.IMPORT_ROW_CAP)]
    out = server.import_subscribers(list_ids=[7], rows=rows)
    assert out["rows_sent"] == 5000


def test_csv_size_cap(fake, monkeypatch):
    monkeypatch.setattr(server, "IMPORT_MAX_CSV_BYTES", 200)
    rows = [{"email": "a@x.com", "attribs": {"bio": "x" * 500}}]
    with pytest.raises(ToolError, match="MB"):
        server.import_subscribers(list_ids=[7], rows=rows)
    assert fake.posts() == []


@pytest.mark.parametrize("state", ["importing", "stopping"])
def test_busy_import_is_refused_with_a_clear_message(fake, state):
    fake.import_status = state
    with pytest.raises(ToolError, match="busy.*Try again"):
        server.import_subscribers(list_ids=[7], rows=ROWS)
    assert fake.posts() == []


@pytest.mark.parametrize("state", ["none", "finished", "failed"])
def test_idle_states_allow_an_import(fake, state):
    fake.import_status = state
    assert server.import_subscribers(list_ids=[7], rows=ROWS)["started"]


def test_race_with_another_import_reports_busy(fake):
    fake.post_error = 'listmonk returned 400: {"message":"An import is already running."}'
    with pytest.raises(ToolError, match="busy"):
        server.import_subscribers(list_ids=[7], rows=ROWS)


def test_other_listmonk_errors_pass_through(fake):
    fake.post_error = 'listmonk refused the request (403): {"message":"permission denied: subscribers:import"}'
    with pytest.raises(ToolError, match="subscribers:import"):
        server.import_subscribers(list_ids=[7], rows=ROWS)


def test_never_uses_blocklist_mode_or_send_credential(fake, monkeypatch):
    monkeypatch.setattr(server, "_send_token", lambda: pytest.fail("send credential loaded"))
    server.import_subscribers(list_ids=[7], rows=ROWS, overwrite=True)
    params, _ = fake.sent()
    assert params["mode"] == "subscribe"


# --- get_import_status -------------------------------------------------------


def test_status_reports_counts_and_errors(fake):
    fake.import_status = "finished"
    fake.logs = ("importing 'mcp-import.csv'\n"
                 "skipping line 3: invalid email: [bad]\n"
                 "imported finished\n")
    out = server.get_import_status()
    assert "untrusted" in out["_note"].lower() or out["_note"]
    d = out["data"]
    assert (d["status"], d["imported"], d["total"]) == ("finished", 2, 3)
    assert d["errors"] == ["skipping line 3: invalid email: [bad]"] and d["error_count"] == 1
    assert fake.posts() == []


def test_tools_are_registered():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"import_subscribers", "get_import_status"} <= names
