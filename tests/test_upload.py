"""File import: one-time PUT link -> temp file -> import into the stored lists only."""

from __future__ import annotations

import asyncio
import io
import json
import time
import zipfile

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.applications import Starlette
from starlette.testclient import TestClient

from listmonk_mcp import server

HOST = "listmonkmcp.destinyaiastrology.com"
LISTS = {20: {"id": 20, "name": "Import test"}, 21: {"id": 21, "name": "Win-Back Reminder Dec"}}
CSV = b"email,name,attributes\na@x.com,Ann,{}\nb@y.org,,{\"plan\":\"plus\"}\nc@z.io,Cy,{}\n"


class Fake:
    def __init__(self):
        self.import_status = "none"
        self.post_error = None
        self.calls = []
        self.received = None  # (filename, bytes, content type, params)

    def __call__(self, method, path, token=None, **kw):
        self.calls.append((method, path, token))
        if method == "GET" and path.startswith("/api/lists/"):
            lid = int(path.rsplit("/", 1)[1])
            if lid not in LISTS:
                raise ToolError('listmonk returned 404: {"message":"List not found"}')
            return LISTS[lid]
        if method == "GET" and path == "/api/import/subscribers":
            return {"status": self.import_status, "total": 0, "imported": 0, "name": ""}
        if method == "POST" and path == "/api/import/subscribers":
            assert token is None  # read credential
            if self.post_error:
                raise ToolError(self.post_error)
            name, fobj, ctype = kw["files"]["file"]
            self.received = (name, fobj.read(), ctype, json.loads(kw["data"]["params"]))
            return {"status": "importing", "name": name, "total": 0, "imported": 0}
        raise AssertionError(f"unexpected {method} {path}")

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = Fake()
    monkeypatch.setattr(server, "_request", f)
    monkeypatch.setattr(server, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setenv("MCP_PUBLIC_HOST", HOST)
    monkeypatch.setattr(server, "_send_token", lambda: pytest.fail("send credential loaded"))
    server._uploads.clear()
    yield f
    server._uploads.clear()


@pytest.fixture
def client():
    return TestClient(Starlette(routes=server.UPLOAD_ROUTES), base_url=f"https://{HOST}")


def new_link(**kw):
    out = server.create_import_upload(list_ids=kw.pop("list_ids", [20]), **kw)
    return out, f"/upload/{out['token']}"


def stored_files(fake_dir):
    return sorted(p.name for p in fake_dir.glob("*")) if fake_dir.exists() else []


# --- create_import_upload ----------------------------------------------------


def test_create_returns_one_time_https_url_and_stores_lists(fake):
    out, path = new_link(list_ids=[21, 20, 21], overwrite=True)
    assert out["upload_url"] == f"https://{HOST}{path}" and out["method"] == "PUT"
    assert len(out["token"]) >= 40 and out["max_size_mb"] == 50 and out["expires_in_minutes"] == 30
    assert out["lists"] == [{"id": 20, "name": "Import test"}, {"id": 21, "name": "Win-Back Reminder Dec"}]
    stored = server._uploads[out["token"]]
    assert (stored.list_ids, stored.overwrite, stored.state) == ([20, 21], True, "waiting")
    assert fake.posts() == []


def test_create_refuses_unknown_list_and_no_lists(fake):
    with pytest.raises(ToolError, match="404"):
        server.create_import_upload(list_ids=[20, 99])
    with pytest.raises(ToolError, match="at least one list"):
        server.create_import_upload(list_ids=[])
    assert server._uploads == {}


def test_create_needs_the_remote_deployment(fake, monkeypatch):
    monkeypatch.delenv("MCP_PUBLIC_HOST")
    with pytest.raises(ToolError, match="remote"):
        server.create_import_upload(list_ids=[20])


# --- the upload endpoint -------------------------------------------------------


def test_put_csv_saves_privately_and_uses_the_link(fake, client):
    out, path = new_link()
    r = client.put(path, content=CSV)
    assert r.status_code == 200 and r.json()["type"] == "csv" and r.json()["bytes"] == len(CSV)
    assert r.headers["cache-control"] == "no-store"
    up = server._uploads[out["token"]]
    assert up.state == "uploaded" and up.path.read_bytes() == CSV
    assert up.path.stat().st_mode & 0o777 == 0o600
    assert out["token"] not in up.path.name  # file name doesn't reveal the token
    assert client.put(path, content=CSV).status_code == 410  # single use


def test_unknown_token_is_404(fake, client):
    assert client.put("/upload/not-a-real-token", content=CSV).status_code == 404


def test_expired_token_is_refused(fake, client):
    out, path = new_link()
    server._uploads[out["token"]].expires_at = time.time() - 1
    assert client.put(path, content=CSV).status_code == 404
    assert out["token"] not in server._uploads


@pytest.mark.parametrize("method", ["get", "post", "delete", "head", "options"])
def test_only_put_is_accepted_no_reads(fake, client, method):
    out, path = new_link()
    client.put(path, content=CSV)
    r = getattr(client, method)(path)
    assert r.status_code == 405
    assert CSV not in r.content


def test_no_directory_listing(fake, client):
    new_link()
    for p in ("/upload/", "/upload", "/upload/../", "/uploads/"):
        assert client.get(p).status_code in (404, 405)


def test_declared_size_over_limit_is_413_and_link_survives(fake, client, monkeypatch):
    monkeypatch.setattr(server, "UPLOAD_MAX_BYTES", 10)
    out, path = new_link()
    assert client.put(path, content=CSV).status_code == 413
    assert server._uploads[out["token"]].state == "waiting"
    assert stored_files(server.UPLOAD_DIR) == []


def test_streamed_body_over_limit_is_413_without_content_length(fake, client, monkeypatch):
    monkeypatch.setattr(server, "UPLOAD_MAX_BYTES", 30)
    out, path = new_link()

    def chunks():
        yield CSV[:20]
        yield CSV[20:]

    assert client.put(path, content=chunks()).status_code == 413
    assert stored_files(server.UPLOAD_DIR) == []


def test_empty_upload_is_refused(fake, client):
    out, path = new_link()
    assert client.put(path, content=b"").status_code == 400
    assert server._uploads[out["token"]].state == "waiting"


@pytest.mark.parametrize("body", [
    b"name,phone\nAnn,123\n",           # no email column
    b"\x89PNG\r\n\x1a\n binary",        # not text
    b"<html><body>hi</body></html>",
])
def test_non_subscriber_files_are_refused(fake, client, body):
    out, path = new_link()
    assert client.put(path, content=body).status_code == 415
    assert stored_files(server.UPLOAD_DIR) == []
    assert client.put(path, content=CSV).status_code == 200  # link still usable


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_zip_with_a_csv_is_accepted(fake, client):
    out, path = new_link()
    r = client.put(path, content=_zip({"people.csv": CSV}))
    assert r.status_code == 200 and r.json()["type"] == "zip"
    assert server._uploads[out["token"]].path.suffix == ".zip"


def test_zip_without_csv_is_refused(fake, client):
    out, path = new_link()
    assert client.put(path, content=_zip({"readme.txt": b"hi"})).status_code == 415


def test_zip_bomb_is_refused(fake, client, monkeypatch):
    monkeypatch.setattr(server, "ZIP_MAX_UNCOMPRESSED", 1000)
    out, path = new_link()
    assert client.put(path, content=_zip({"big.csv": b"email\n" + b"a" * 5000})).status_code == 415


def test_limit_on_files_waiting_to_be_imported(fake, client):
    for _ in range(server.UPLOAD_MAX_STORED):
        assert client.put(new_link()[1], content=CSV).status_code == 200
    assert client.put(new_link()[1], content=CSV).status_code == 409


# --- import_uploaded_file -----------------------------------------------------


def test_import_sends_file_with_stored_lists_then_deletes_it(fake, client):
    out, path = new_link(list_ids=[20], overwrite=True)
    client.put(path, content=CSV)
    saved = server._uploads[out["token"]].path
    res = server.import_uploaded_file(out["token"])
    name, body, ctype, params = fake.received
    assert (name, body, ctype) == ("upload.csv", CSV, "text/csv")
    assert params == {
        "mode": "subscribe", "subscription_status": "confirmed", "delim": ",", "lists": [20],
        "overwrite": False, "overwrite_userinfo": True, "overwrite_subscription_status": False,
    }
    assert res["started"] and res["rows_in_file"] == 3 and res["lists"] == [20]
    assert not saved.exists() and stored_files(server.UPLOAD_DIR) == []


def test_zip_is_sent_as_zip(fake, client):
    out, path = new_link()
    client.put(path, content=_zip({"people.csv": CSV}))
    server.import_uploaded_file(out["token"])
    assert fake.received[0] == "upload.zip" and fake.received[2] == "application/zip"


def test_a_file_is_imported_only_once(fake, client):
    out, path = new_link()
    client.put(path, content=CSV)
    server.import_uploaded_file(out["token"])
    with pytest.raises(ToolError, match="already been imported"):
        server.import_uploaded_file(out["token"])
    assert len(fake.posts()) == 1


def test_import_before_upload_is_refused(fake):
    out, _ = new_link()
    with pytest.raises(ToolError, match="Nothing has been uploaded"):
        server.import_uploaded_file(out["token"])
    assert fake.posts() == []


def test_unknown_token_import_is_refused(fake):
    with pytest.raises(ToolError, match="Unknown or expired"):
        server.import_uploaded_file("nope")


@pytest.mark.parametrize("state", ["importing", "stopping"])
def test_busy_keeps_the_file_for_a_retry(fake, client, state):
    out, path = new_link()
    client.put(path, content=CSV)
    fake.import_status = state
    with pytest.raises(ToolError, match="busy"):
        server.import_uploaded_file(out["token"])
    assert fake.posts() == [] and server._uploads[out["token"]].path.exists()
    fake.import_status = "finished"
    assert server.import_uploaded_file(out["token"])["started"]


def test_race_with_another_import_keeps_the_file(fake, client):
    out, path = new_link()
    client.put(path, content=CSV)
    fake.post_error = 'listmonk returned 400: {"message":"An import is already running."}'
    with pytest.raises(ToolError, match="busy"):
        server.import_uploaded_file(out["token"])
    assert server._uploads[out["token"]].state == "uploaded"


def test_other_errors_delete_the_file(fake, client):
    out, path = new_link()
    client.put(path, content=CSV)
    fake.post_error = 'listmonk returned 400: {"message":"Invalid file"}'
    with pytest.raises(ToolError, match="Invalid file"):
        server.import_uploaded_file(out["token"])
    assert stored_files(server.UPLOAD_DIR) == []


def test_the_upload_cannot_change_the_lists(fake, client):
    """Lists come only from the token; nothing in the request can add one."""
    out, path = new_link(list_ids=[20])
    client.put(path + "?lists=21&mode=blocklist", content=CSV,
               headers={"X-Lists": "21", "X-Mode": "blocklist"})
    server.import_uploaded_file(out["token"])
    params = fake.received[3]
    assert params["lists"] == [20] and params["mode"] == "subscribe"


def test_tools_are_registered():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"create_import_upload", "import_uploaded_file", "get_import_status"} <= names
