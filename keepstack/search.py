"""Search and discovery.

Three complementary modes over one catalog:

  * keyword  - FTS5 full-text across title, description, tags, metadata
  * filter   - faceted structured filters (media type, tag, status, dates)
  * semantic - embedding cosine ranking ("natural language" / more-like-this)

Facet counts are returned alongside results so the UI can render a live,
drill-down sidebar.
"""
from __future__ import annotations

import csv
import io
import json
from itertools import groupby
from typing import Optional

from . import ai
from .db import get_conn, open_conn

SORTS = {
    "newest": "a.created_at DESC, a.id DESC",
    "oldest": "a.created_at ASC, a.id ASC",
    "name": "a.title ASC, a.id ASC",
    "largest": "a.size DESC, a.id DESC",
}


def _fts_query(q: str) -> str:
    """Turn user text into a safe FTS5 prefix query."""
    terms = [t for t in "".join(c if c.isalnum() or c.isspace() else " " for c in q).split() if t]
    return " ".join(f'"{t}"*' for t in terms)


def _selection(*, q="", media_type=None, collection_id=None, include_tag=(),
               exclude_tag=(), sort="newest", status="active"):
    """Build one row per matching asset. Bind values in WHERE order."""
    where = ["a.status = ?"]
    params = [status]
    if q.strip():
        terms = _fts_query(q)
        if terms:
            where.append("a.id IN (SELECT rowid FROM asset_fts WHERE asset_fts MATCH ?)")
            params.append(terms)
        else:
            where.append("0")  # punctuation alone is not a valid MATCH expression
    if media_type:
        where.append("a.media_type = ?")
        params.append(media_type)
    if collection_id is not None:
        where.append("EXISTS (SELECT 1 FROM collection_assets "
                     "WHERE asset_id = a.id AND collection_id = ?)")
        params.append(collection_id)

    for names, required in ((include_tag, True), (exclude_tag, False)):
        tags = sorted({name.strip().lower() for name in names if name.strip()})
        if not tags:
            continue
        marks = ",".join("?" for _ in tags)
        matches = ("FROM asset_tags at JOIN tags t ON t.id = at.tag_id "
                   f"WHERE at.asset_id = a.id AND t.name IN ({marks})")
        params.extend(tags)
        if required:
            # Both tag names and asset/tag pairs are unique.
            where.append(f"(SELECT COUNT(*) {matches}) = ?")
            params.append(len(tags))
        else:
            where.append(f"NOT EXISTS (SELECT 1 {matches})")

    return "WHERE " + " AND ".join(where), params, SORTS.get(sort, SORTS["newest"])


def search(
    *,
    q: str = "",
    media_type: Optional[str] = None,
    tag: Optional[str] = None,
    include_tag: tuple[str, ...] = (),
    exclude_tag: tuple[str, ...] = (),
    collection_id: Optional[int] = None,
    status: str = "active",
    sort: str = "newest",
    mode: str = "keyword",
    limit: int = 60,
    offset: int = 0,
) -> dict:
    if mode == "semantic" and q.strip():
        return _semantic_search(q, media_type, status, limit, offset)

    selection, params, order = _selection(
        q=q, media_type=media_type, collection_id=collection_id, status=status, sort=sort,
        include_tag=(*include_tag, tag) if tag else include_tag, exclude_tag=exclude_tag,
    )
    conn = get_conn()
    total = conn.execute(f"SELECT COUNT(*) FROM assets a {selection}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT a.* FROM assets a {selection} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()

    return {
        "total": total,
        "items": [_card(dict(r)) for r in rows],
        "facets": _facets(status),
        "mode": mode,
    }


def export_csv(**filters):
    """Stream CSV in batches, grouping adjacent tags without per-asset queries."""
    selection, params, order = _selection(**filters)
    # Workers may serve writes while the client is still consuming this cursor.
    conn = open_conn(readonly=True)
    try:
        rows = conn.execute(
            f"""SELECT a.id, a.uuid, a.title, a.description, a.filename, a.media_type,
                       a.created_at, t.name
                FROM assets a
                LEFT JOIN asset_tags links ON links.asset_id = a.id
                LEFT JOIN tags t ON t.id = links.tag_id
                {selection} ORDER BY {order}, t.name""", params)
    except Exception:
        conn.close()
        raise

    def _chunks():
        try:
            buf = io.StringIO(newline="")
            buf.write("\ufeff")
            writer = csv.writer(buf)
            writer.writerow(["uuid", "title", "description", "filename", "media_type", "tags", "created_at"])
            for _, group in groupby(rows, key=lambda r: r["id"]):
                first = next(group)
                tags = [first["name"]] if first["name"] is not None else []
                tags.extend(row["name"] for row in group if row["name"] is not None)
                writer.writerow([first["uuid"], first["title"], first["description"], first["filename"],
                                 first["media_type"], json.dumps(tags, ensure_ascii=False), first["created_at"]])
                if buf.tell() >= 65536:
                    yield buf.getvalue()
                    buf.seek(0)
                    buf.truncate()
            if buf.tell():
                yield buf.getvalue()
        finally:
            rows.close()
            conn.close()

    return _chunks()


def _semantic_search(q, media_type, status, limit, offset) -> dict:
    conn = get_conn()
    qvec = ai.embed(q)
    where = ["status = ?", "embedding IS NOT NULL"]
    params: list = [status]
    if media_type:
        where.append("media_type = ?")
        params.append(media_type)
    rows = conn.execute(
        f"SELECT * FROM assets WHERE {' AND '.join(where)}", params
    ).fetchall()
    scored = []
    for r in rows:
        score = ai.cosine(qvec, ai.unpack_embedding(r["embedding"]))
        scored.append((score, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    page = scored[offset:offset + limit]
    items = []
    for score, r in page:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        items.append(card)
    return {"total": len(scored), "items": items, "facets": _facets(status), "mode": "semantic"}


def more_like(asset_id: int, limit: int = 12) -> list[dict]:
    conn = get_conn()
    base = conn.execute("SELECT embedding FROM assets WHERE id = ?", (asset_id,)).fetchone()
    if not base or not base["embedding"]:
        return []
    bvec = ai.unpack_embedding(base["embedding"])
    rows = conn.execute(
        "SELECT * FROM assets WHERE id != ? AND status = 'active' AND embedding IS NOT NULL",
        (asset_id,),
    ).fetchall()
    scored = [(ai.cosine(bvec, ai.unpack_embedding(r["embedding"])), r) for r in rows]
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, r in scored[:limit]:
        card = _card(dict(r))
        card["score"] = round(score, 4)
        out.append(card)
    return out


def _facets(status: str) -> dict:
    conn = get_conn()
    media = conn.execute(
        "SELECT media_type, COUNT(*) c FROM assets WHERE status = ? GROUP BY media_type ORDER BY c DESC",
        (status,),
    ).fetchall()
    tags = conn.execute(
        """SELECT t.name, COUNT(*) c FROM tags t
           JOIN asset_tags at ON at.tag_id = t.id
           JOIN assets a ON a.id = at.asset_id AND a.status = ?
           GROUP BY t.name ORDER BY c DESC LIMIT 25""",
        (status,),
    ).fetchall()
    return {
        "media_types": [{"value": r["media_type"], "count": r["c"]} for r in media],
        "tags": [{"value": r["name"], "count": r["c"]} for r in tags],
    }


def _card(a: dict) -> dict:
    """Compact asset representation for grid/list views."""
    return {
        "id": a["id"],
        "uuid": a["uuid"],
        "title": a["title"],
        "filename": a["filename"],
        "media_type": a["media_type"],
        "mime_type": a["mime_type"],
        "ext": a["ext"],
        "size": a["size"],
        "width": a["width"],
        "height": a["height"],
        "alt_text": a["alt_text"],
        "status": a["status"],
        "created_at": a["created_at"],
    }
