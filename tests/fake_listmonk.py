"""A fake listmonk API over an in-memory SQLite copy of listmonk's tables.

The tools' SQL fragments run here for real (same table and column names), so
tests check what the fragments select. Postgres-only bits are translated:
`attribs ? 'key'` and SPLIT_PART.
"""

from __future__ import annotations

import json
import re
import sqlite3

from mcp.server.mcpserver.exceptions import ToolError

SCHEMA = """
CREATE TABLE subscribers (id INTEGER PRIMARY KEY, email TEXT, name TEXT, attribs TEXT DEFAULT '{}',
                          status TEXT DEFAULT 'enabled', created_at TEXT DEFAULT '2026-01-01T00:00:00Z');
CREATE TABLE subscriber_lists (subscriber_id INT, list_id INT, status TEXT, created_at TEXT, updated_at TEXT,
                               PRIMARY KEY (subscriber_id, list_id));
CREATE TABLE campaigns (id INTEGER PRIMARY KEY, status TEXT, started_at TEXT, send_at TEXT);
CREATE TABLE campaign_lists (campaign_id INT, list_id INT);
CREATE TABLE campaign_views (campaign_id INT, subscriber_id INT, created_at TEXT);
CREATE TABLE link_clicks (campaign_id INT, link_id INT, subscriber_id INT, created_at TEXT);
CREATE TABLE bounces (subscriber_id INT, campaign_id INT, type TEXT, created_at TEXT, meta TEXT);
"""

SES_META = {
    "hard": {"notificationType": "Bounce", "bounce": {"bounceType": "Permanent", "bounceSubType": "General"}},
    "ses": {"notificationType": "Bounce", "bounce": {"bounceType": "Permanent",
                                                     "bounceSubType": "EmailValidationSuppressed"}},
    "soft": {"notificationType": "Bounce", "bounce": {"bounceType": "Transient", "bounceSubType": "MailboxFull"}},
    "complaint": {"notificationType": "Complaint", "complaint": {"complaintFeedbackType": "abuse"}},
}
UNSUB_TEMPLATE = '<html>{{ template "content" . }}<a href="{{ UnsubscribeURL }}">Unsubscribe</a></html>'


def _split_part(s, sep, n):
    parts = (s or "").split(sep)
    return parts[n - 1] if 0 < n <= len(parts) else ""


class FakeListmonk:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(SCHEMA)
        self.db.create_function("SPLIT_PART", 3, _split_part)
        self.tracking = True
        self.lists: dict[int, dict] = {}
        self.campaigns: dict[int, dict] = {}
        self.templates = {5: {"body": UNSUB_TEMPLATE}}
        self.calls: list[tuple] = []
        self.next_list_id = 100

    # --- data helpers -----------------------------------------------------------
    def add_list(self, lid, name, optin="single", tags=()):
        self.lists[lid] = {"id": lid, "name": name, "optin": optin, "tags": list(tags), "type": "private"}

    def sub(self, sid, email, name="", status="enabled", attribs=None):
        self.db.execute("INSERT INTO subscribers (id,email,name,attribs,status) VALUES (?,?,?,?,?)",
                        (sid, email, name, json.dumps(attribs or {}), status))

    def member(self, sid, lid, status="confirmed", created="2026-01-01T00:00:00Z", updated=None):
        self.db.execute("INSERT INTO subscriber_lists VALUES (?,?,?,?,?)",
                        (sid, lid, status, created, updated or created))

    def campaign(self, cid, lists, status="finished", started_at=None, send_at=None, sent=0, **kw):
        c = {"id": cid, "name": kw.pop("name", f"Campaign {cid}"), "status": status, "started_at": started_at,
             "send_at": send_at, "sent": sent, "to_send": kw.pop("to_send", sent),
             "lists": [{"id": l, "name": self.lists.get(l, {}).get("name", f"List {l}")} for l in lists],
             "tags": kw.pop("tags", []), "subject": kw.pop("subject", f"Subject {cid}"),
             "body": kw.pop("body", ""), "template_id": kw.pop("template_id", 5),
             "from_email": "Destiny <support@destinyaiastrology.com>", "content_type": "html",
             "created_at": kw.pop("created_at", started_at or send_at or "2026-12-01T00:00:00Z"),
             "updated_at": kw.pop("updated_at", "2026-12-01T00:00:00Z"), "views": 0, "clicks": 0,
             "type": "regular", "messenger": "email", "headers": [], "attribs": {}, "altbody": None}
        c.update(kw)
        self.campaigns[cid] = c
        return c

    def view(self, cid, sid, at="2026-12-02T00:00:00Z"):
        self.db.execute("INSERT INTO campaign_views VALUES (?,?,?)", (cid, sid, at))

    def click(self, cid, sid, at="2026-12-02T00:00:00Z"):
        self.db.execute("INSERT INTO link_clicks VALUES (?,?,?,?)", (cid, 1, sid, at))

    def bounce(self, sid, kind, cid):
        """kind: hard | ses | soft | complaint."""
        typ = {"ses": "hard"}.get(kind, kind)
        self.db.execute("INSERT INTO bounces VALUES (?,?,?,?,?)",
                        (sid, cid, typ, "2026-12-02T00:00:00Z", json.dumps(SES_META[kind])))

    # --- SQL ------------------------------------------------------------------------
    @staticmethod
    def sql(fragment: str) -> str:
        assert ";" not in fragment
        return re.sub(r"subscribers\.attribs \? '(\w+)'", r"json_type(subscribers.attribs,'$.\1') IS NOT NULL",
                      fragment)

    def _sync(self):
        self.db.execute("DELETE FROM campaigns")
        self.db.execute("DELETE FROM campaign_lists")
        for c in self.campaigns.values():
            self.db.execute("INSERT INTO campaigns VALUES (?,?,?,?)",
                            (c["id"], c["status"], c.get("started_at"), c.get("send_at")))
            for l in c["lists"]:
                self.db.execute("INSERT INTO campaign_lists VALUES (?,?)", (c["id"], l["id"]))

    def where(self, fragment):
        self._sync()
        return [r[0] for r in self.db.execute(f"SELECT id FROM subscribers WHERE {self.sql(fragment)} ORDER BY id")]

    def query(self, where, list_id=None, per_page=1, page=1):
        self._sync()
        cond = self.sql(where) if where else "1=1"
        if list_id is not None:
            cond += (f" AND EXISTS(SELECT 1 FROM subscriber_lists z WHERE z.subscriber_id=subscribers.id "
                     f"AND z.list_id={int(list_id)})")
        total = self.db.execute(f"SELECT COUNT(*) FROM subscribers WHERE {cond}").fetchone()[0]
        per = 10**6 if per_page == "all" else int(per_page)
        rows = self.db.execute(
            f"SELECT id,email,name,attribs,status,created_at FROM subscribers WHERE {cond} ORDER BY id "
            f"LIMIT {per} OFFSET {(int(page) - 1) * per}").fetchall()
        results = []
        for sid, email, name, attribs, status, created in rows:
            lists = self.db.execute("SELECT list_id, status FROM subscriber_lists WHERE subscriber_id=?",
                                    (sid,)).fetchall()
            results.append({"id": sid, "email": email, "name": name, "attribs": json.loads(attribs),
                            "status": status, "created_at": created,
                            "lists": [{"id": l, "name": self.lists.get(l, {}).get("name"),
                                       "subscription_status": st} for l, st in lists]})
        return {"results": results, "total": total}

    # --- the API ----------------------------------------------------------------------
    def __call__(self, method, path, token=None, raw=False, **kw):
        assert token is None, "tools must use the read credential"
        params = kw.get("params") or {}
        body = kw.get("json")
        self.calls.append((method, path, params, body))
        if method == "GET" and path == "/api/settings":
            return {"privacy.individual_tracking": self.tracking}
        if method == "GET" and path == "/api/subscribers":
            return self.query(params.get("query"), params.get("list_id"), params.get("per_page", 20),
                              params.get("page", 1))
        if method == "GET" and path == "/api/campaigns":
            wanted = params.get("status")
            wanted = [wanted] if isinstance(wanted, str) else wanted
            rows = [dict(c) for c in sorted(self.campaigns.values(), key=lambda c: -c["id"])
                    if not wanted or c["status"] in wanted]
            return {"results": rows, "total": len(rows)}
        if method == "GET" and re.fullmatch(r"/api/campaigns/\d+", path):
            return dict(self.campaigns[int(path.rsplit("/", 1)[1])])
        if method == "POST" and re.fullmatch(r"/api/campaigns/\d+/preview", path):
            c = self.campaigns[int(path.split("/")[3])]
            if "{{ broken" in c["body"]:
                raise ToolError('listmonk returned 400: {"message":"Error compiling template"}')
            return "<html>preview</html>"
        if method == "POST" and re.fullmatch(r"/api/campaigns/\d+/test", path):
            return True
        if method == "GET" and path == "/api/lists":
            return [dict(l) for l in self.lists.values()]
        if method == "GET" and re.fullmatch(r"/api/lists/\d+", path):
            lid = int(path.rsplit("/", 1)[1])
            if lid not in self.lists:
                raise ToolError('listmonk returned 404: {"message":"List not found"}')
            return self.lists[lid]
        if method == "POST" and path == "/api/lists":
            lid = self.next_list_id
            self.next_list_id += 1
            self.add_list(lid, body["name"], body.get("optin", "single"), body.get("tags", []))
            self.lists[lid]["type"] = body.get("type")
            return {"id": lid, **self.lists[lid]}
        if method == "PUT" and path == "/api/subscribers/query/lists":
            for sid in self.where(body["query"]):
                for lid in body["target_list_ids"]:
                    self.db.execute("INSERT OR IGNORE INTO subscriber_lists VALUES (?,?,?,?,?)",
                                    (sid, lid, body["status"], "2026-12-09T00:00:00Z", "2026-12-09T00:00:00Z"))
            return True
        if method == "PUT" and path == "/api/subscribers/lists":
            assert body["action"] == "remove", "only removal is ever used on this endpoint"
            for sid in body["ids"]:
                for lid in body["target_list_ids"]:
                    self.db.execute("DELETE FROM subscriber_lists WHERE subscriber_id=? AND list_id=?", (sid, lid))
            return True
        if method == "GET" and re.fullmatch(r"/api/templates/\d+", path):
            return self.templates[int(path.rsplit("/", 1)[1])]
        if method == "GET" and path == "/api/bounces":
            rows = self.db.execute("SELECT subscriber_id, type, meta FROM bounces WHERE campaign_id=?",
                                   (int(params["campaign_id"]),)).fetchall()
            recs = [{"subscriber_id": s, "type": t, "email": f"s{s}@x.com", "meta": json.loads(meta)}
                    for s, t, meta in rows]
            return {"results": recs if params.get("page", 1) == 1 else [], "total": len(recs)}
        raise AssertionError(f"unexpected {method} {path}")

    def writes(self):
        return [c for c in self.calls if c[0] != "GET" and not c[1].endswith("/preview")]
