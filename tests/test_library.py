"""HTTP tests with a fresh SQLite catalog, real login and FTS index."""
import csv
import io
import json
import threading
from contextlib import closing
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

FILTERS = dict(q="harbor", collection_id=1, media_type="image",
               include_tag=["Approved", "campaign", "approved"],
               exclude_tag=["internal", "draft"])


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("KEEPSTACK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("KEEPSTACK_AI_ENABLED", "false")
    monkeypatch.setenv("KEEPSTACK_ADMIN_USER", "admin")
    monkeypatch.setenv("KEEPSTACK_ADMIN_PASSWORD", "admin")
    from keepstack import db, ingest
    from keepstack.app import app
    from keepstack.config import Config, config

    monkeypatch.setattr(config, "__dict__", vars(Config()))
    monkeypatch.setattr(db, "_local", threading.local())
    with TestClient(app) as http:
        login = http.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        http.headers["Authorization"] = "Bearer " + login.json()["token"]
        conn = db.get_conn()
        conn.execute("INSERT INTO collections(uuid,name,created_at) VALUES ('c','Coast','2026')")
        # Five hits (including a three-way tie), then one counterexample per condition.
        for i in range(13):
            date = f"2026-01-0{[2, 1, 2, 3, 2][i] if i < 5 else 4}"
            conn.execute(
                """INSERT INTO assets(uuid,sha256,filename,storage_key,title,media_type,status,
                   created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                (f"u{i}", str(i), f"{i}.jpg", str(i), "Lake" if i == 10 else "Harbor",
                 "video" if i == 9 else "image", "deleted" if i == 11 else "active", date, date))
            if i != 8:
                conn.execute("INSERT INTO collection_assets(collection_id,asset_id) VALUES (1,?)", (i+1,))
            tags = ["approved", "campaign"]
            if i == 5:
                tags = ["approved", "campaign-extra"]
            if i in (6, 7):
                tags.append("internal" if i == 6 else "draft")
            if i == 12:
                tags = []
            for tag in tags:
                conn.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (tag,))
                conn.execute("INSERT INTO asset_tags(asset_id,tag_id,source) "
                             "SELECT ?,id,'manual' FROM tags WHERE name=?", (i+1, tag))
            ingest.reindex_fts(i+1)
        yield http
        conn.close()


@pytest.mark.parametrize("sort", ["oldest", "newest"])
def test_combined_pages(client, sort):
    expected = ["u1", "u0", "u2", "u4", "u3"]
    results = []
    for offset in range(0, 7, 2):
        params = dict(FILTERS, sort=sort, offset=offset, limit=2)
        page = client.get("/api/assets", params=params).json()
        assert page["total"] == 5
        results.extend(a["uuid"] for a in page["items"])
    assert results == (expected if sort == "oldest" else expected[::-1])


def test_boundaries(client):
    for invalid in ("offset=-1", "limit=0", "limit=201", "offset=99999999999999999999"):
        assert client.get("/api/assets?" + invalid).status_code == 422
    for params, total in [
        (dict(q="  ", status="deleted"), 12), (dict(q='("*&'), 0),
        (dict(tag="approved", exclude_tag="APPROVED"), 0),
        (dict(tag="campaign-extra"), 1), (dict(tag="camp"), 0),
        (dict(exclude_tag="approved"), 1), (dict(FILTERS, q='"harb*'), 5),
    ]:
        assert client.get("/api/assets", params=params).json()["total"] == total


def exported(client, **params):
    response = client.get("/api/assets/export.csv", params=params)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.content.startswith(b"\xef\xbb\xbf")
    assert response.headers["content-disposition"].startswith("attachment")
    reader = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline=""))
    assert reader.fieldnames == ["uuid", "title", "description", "filename", "media_type", "tags", "created_at"]
    return list(reader)


@pytest.mark.parametrize("sort", ["newest", "oldest"])
def test_export_all_pages(client, sort):
    params = dict(FILTERS, sort=sort)
    rows = exported(client, **params, offset=2, limit=2)
    expected = [a["uuid"] for offset in (0, 2, 4)
                for a in client.get("/api/assets", params=dict(params, offset=offset, limit=2)).json()["items"]]
    assert [r["uuid"] for r in rows] == expected
    assert all(json.loads(r["tags"]) == ["approved", "campaign"] for r in rows)
    assert exported(client, q="missing") == []
    assert exported(client, exclude_tag="approved")[0]["tags"] == "[]"
    client.headers.pop("Authorization")
    assert client.get("/api/assets").status_code == 401
    assert client.get("/api/assets/export.csv").status_code == 401


def test_edits_refresh_index_and_csv(client):
    path = "/api/assets/u0"
    edits = dict(title='海湾, "Sunrise"', description='第一行\n第二行, "Shoreline"')
    assert client.patch(path, json=edits).is_success
    assert client.get("/api/assets", params=FILTERS).json()["total"] == 4
    assert len(exported(client, **FILTERS)) == 4
    tag = 'coastal, "港口"/map'
    assert client.post(path + "/tags", json={"name": tag}).is_success
    for params in (dict(q="Sunrise Shoreline"), dict(q="coastal"), dict(include_tag=tag),
                   dict(q="海湾"), dict(q="第一行")):
        assert client.get("/api/assets", params=params).json()["total"] == 1
        row, = exported(client, **params)
        assert row["uuid"] == "u0" and tag in json.loads(row["tags"])
        assert all(row[k] == v for k, v in edits.items())
    assert client.delete(path + "/tags/" + quote(tag, safe="")).is_success
    for params in (dict(q="coastal"), dict(include_tag=tag)):
        assert client.get("/api/assets", params=params).json()["total"] == 0
        assert not exported(client, **params)


def test_export_crosses_page_cap_and_stream_chunks(client):
    from keepstack import db

    conn = db.get_conn()
    description = '多行, "第一行"\r\n第二行' * 40
    with conn:
        conn.executemany(
            """INSERT INTO assets(uuid,sha256,filename,storage_key,description,media_type,
               created_at,updated_at) VALUES (?, 'hash', 'file.txt', 'key', ?, 'text', '2026', '2026')""",
            [(f"bulk-{i}", description) for i in range(205)],
        )
    rows = exported(client, media_type="text", sort="oldest")
    assert [r["uuid"] for r in rows] == [f"bulk-{i}" for i in range(205)]
    assert all(r["description"] == description for r in rows)


def test_filter_validation_and_exclusions(client):
    for endpoint in ("/api/assets", "/api/assets/export.csv"):
        for invalid in ("sort=invalid", "collection_id=0", "collection_id=-1", "collection_id=abc"):
            assert client.get(endpoint + "?" + invalid).status_code == 422
    for invalid in ("offset=abc", "limit=abc"):
        assert client.get("/api/assets?" + invalid).status_code == 422
    assert not exported(client, tag="approved", exclude_tag="APPROVED")
    params = dict(FILTERS, exclude_tag=["Internal", " internal "])
    assert {r["uuid"] for r in exported(client, **params)} == {"u0", "u1", "u2", "u3", "u4", "u7"}


def test_streaming_export_does_not_block_concurrent_writes(client):
    import sqlite3
    from keepstack import db, search
    from keepstack.config import config

    conn = db.get_conn()
    with conn:
        conn.execute("UPDATE assets SET description = ?", ("x" * 20000,))
    with closing(search.export_csv(sort="oldest")) as stream:
        first = next(stream)
        assert len(first) >= 65536
        with closing(sqlite3.connect(config.db_path)) as writer, writer:
            writer.execute("UPDATE assets SET title = 'Updated' WHERE uuid = 'u1'")
        # Simulate the worker that started the stream being reused for another write.
        with conn:
            conn.execute("UPDATE assets SET title = 'Another edit' WHERE uuid = 'u2'")
        response = client.patch("/api/assets/u0", json={"title": "New title"})
        assert response.status_code == 200
        content = first + "".join(stream)
    rows = list(csv.DictReader(io.StringIO(content.removeprefix("\ufeff"))))
    assert len(rows) == 12
    assert {r["uuid"] for r in rows} == {f"u{i}" for i in range(13) if i != 11}
    assert rows[0]["title"] == "Harbor"
