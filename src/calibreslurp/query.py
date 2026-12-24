"""Catalog queries.

Query syntax (whitespace separated terms, all must match; quote with "..."):

    kurt vonnegut          bare words match title, author, series, tag, publisher
    author:vonnegut        field match (substring, case-insensitive)
    author:="Kurt Vonnegut"   '=' makes it an exact match
    -tag:horror            a leading '-' (or '~') negates a term; on the command
                           line prefer ~tag:horror, or put -- before the query

Fields: title author tag series publisher lang format comments uuid id year
site library, plus any identifier type (isbn:978... asin: doi: ...) or
``ident:type=value``.
"""

from __future__ import annotations

import shlex

FIELDS = {
    "title": "title", "author": "author", "authors": "author", "tag": "tag", "tags": "tag",
    "series": "series", "publisher": "publisher", "lang": "lang", "language": "lang",
    "languages": "lang", "format": "format", "formats": "format", "comments": "comments",
    "uuid": "uuid", "id": "id", "year": "year", "site": "site", "library": "library",
    "ident": "ident", "identifier": "ident",
}
ID_TYPES = {"isbn", "asin", "mobi-asin", "doi", "google", "goodreads", "amazon", "oclc",
            "issn", "lccn", "uri", "url", "arxiv", "isbn13", "isbn10"}

ORDERS = {
    "title": "b.title_sort COLLATE NOCASE, b.title COLLATE NOCASE",
    "added": "b.timestamp DESC",
    "pubdate": "b.pubdate DESC",
    "series": "b.series COLLATE NOCASE, b.series_index",
    "id": "b.id",
}


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _match(col: str, val: str) -> tuple[str, list]:
    if val.startswith("="):
        return f"{col} = ? COLLATE NOCASE", [val[1:]]
    return f"{col} LIKE ? ESCAPE '\\'", [f"%{_esc(val)}%"]


def parse(q: str) -> list[tuple[bool, str | None, str]]:
    try:
        toks = shlex.split(q or "")
    except ValueError:
        toks = (q or "").split()
    terms = []
    for tok in toks:
        neg = tok[:1] in ("-", "~") and len(tok) > 1
        if neg:
            tok = tok[1:]
        field = None
        if ":" in tok:
            f, _, v = tok.partition(":")
            f = f.lower()
            if f in FIELDS:
                field, tok = FIELDS[f], v
            elif f in ID_TYPES:
                field, tok = "ident", f"{f}={v}"
        terms.append((neg, field, tok))
    return terms


def scope(site_id: int | None, library: str | None, alias: str = "bl") -> tuple[str, list]:
    """SQL fragment (starting with AND) restricting a book_location alias."""
    sql, params = "", []
    if site_id is not None:
        sql += f" AND {alias}.site_id = ?"
        params.append(site_id)
    if library:
        sql += (f" AND {alias}.library_id IN (SELECT id FROM library"
                f" WHERE site_id = {alias}.site_id AND (key = ? OR name = ?))")
        params += [library, library]
    return sql, params


def _term(field: str | None, val: str, sc: str, scp: list) -> tuple[str, list]:
    if field is None:
        parts, params = [], []
        for col in ("b.title", "b.series", "b.publisher"):
            s, p = _match(col, val)
            parts.append(s)
            params += p
        for tbl, join, col in (("book_author", "author a ON a.id=x.author_id", "a.name"),
                               ("book_tag", "tag a ON a.id=x.tag_id", "a.name")):
            s, p = _match(col, val)
            parts.append(f"EXISTS (SELECT 1 FROM {tbl} x JOIN {join} WHERE x.book_id=b.id AND {s})")
            params += p
        return "(" + " OR ".join(parts) + ")", params
    if field in ("title", "series", "publisher", "comments", "uuid"):
        return _match(f"b.{field}", val)
    if field == "author":
        s, p = _match("a.name", val)
        return (f"EXISTS (SELECT 1 FROM book_author x JOIN author a ON a.id=x.author_id"
                f" WHERE x.book_id=b.id AND {s})", p)
    if field == "tag":
        s, p = _match("a.name", val)
        return (f"EXISTS (SELECT 1 FROM book_tag x JOIN tag a ON a.id=x.tag_id"
                f" WHERE x.book_id=b.id AND {s})", p)
    if field == "lang":
        s, p = _match("a.code", val)
        return (f"EXISTS (SELECT 1 FROM book_language x JOIN language a ON a.id=x.language_id"
                f" WHERE x.book_id=b.id AND {s})", p)
    if field == "format":
        return (f"EXISTS (SELECT 1 FROM book_location bl JOIN book_format bf ON bf.location_id=bl.id"
                f" WHERE bl.book_id=b.id AND bf.fmt = ?{sc})", [val.lstrip("=").lower(), *scp])
    if field == "ident":
        typ, _, v = val.partition("=")
        if not _:
            typ, v = None, val
        s, p = _match("i.value", v)
        if typ:
            s, p = f"i.type = ? AND {s}", [typ.lower(), *p]
        return f"EXISTS (SELECT 1 FROM identifier i WHERE i.book_id=b.id AND {s})", p
    if field == "id":
        return "b.id = ?", [int(val) if val.isdigit() else -1]
    if field == "year":
        return "substr(b.pubdate,1,4) = ?", [val]
    if field == "site":
        s1, p1 = _match("s.name", val)
        s2, p2 = _match("s.url", val)
        return (f"EXISTS (SELECT 1 FROM book_location bl JOIN site s ON s.id=bl.site_id"
                f" WHERE bl.book_id=b.id AND ({s1} OR {s2}){sc})", [*p1, *p2, *scp])
    if field == "library":
        s1, p1 = _match("l.key", val)
        s2, p2 = _match("l.name", val)
        return (f"EXISTS (SELECT 1 FROM book_location bl JOIN library l ON l.id=bl.library_id"
                f" WHERE bl.book_id=b.id AND ({s1} OR {s2}){sc})", [*p1, *p2, *scp])
    raise ValueError(field)


def where(q: str, site_id: int | None = None, library: str | None = None) -> tuple[str, list]:
    sc, scp = scope(site_id, library)
    conds = [f"EXISTS (SELECT 1 FROM book_location bl WHERE bl.book_id=b.id{sc})"]
    params = list(scp)
    for neg, field, val in parse(q):
        s, p = _term(field, val, sc, scp)
        conds.append(f"NOT ({s})" if neg else s)
        params += p
    return " AND ".join(conds), params


def search(db, q: str = "", *, site_id: int | None = None, library: str | None = None,
           order: str = "title", limit: int | None = None, offset: int = 0) -> list[int]:
    w, params = where(q, site_id, library)
    sql = f"SELECT b.id FROM book b WHERE {w} ORDER BY {ORDERS[order]}"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params += [limit, offset]
    return [r[0] for r in db.execute(sql, params)]


def count(db, q: str = "", *, site_id=None, library=None) -> int:
    w, params = where(q, site_id, library)
    return db.execute(f"SELECT COUNT(*) FROM book b WHERE {w}", params).fetchone()[0]


def describe(db, ids: list[int], site_id: int | None = None, library: str | None = None) -> list[dict]:
    """Full records (with authors, tags, languages, identifiers, locations) for ids."""
    out = []
    sc, scp = scope(site_id, library)
    for bid in ids:
        b = dict(db.execute("SELECT * FROM book WHERE id=?", (bid,)).fetchone())
        b["authors"] = [r[0] for r in db.execute(
            "SELECT a.name FROM book_author x JOIN author a ON a.id=x.author_id"
            " WHERE x.book_id=? ORDER BY x.position", (bid,))]
        b["tags"] = [r[0] for r in db.execute(
            "SELECT t.name FROM book_tag x JOIN tag t ON t.id=x.tag_id WHERE x.book_id=?"
            " ORDER BY t.name", (bid,))]
        b["languages"] = [r[0] for r in db.execute(
            "SELECT l.code FROM book_language x JOIN language l ON l.id=x.language_id"
            " WHERE x.book_id=?", (bid,))]
        b["identifiers"] = {r[0]: r[1] for r in db.execute(
            "SELECT type, value FROM identifier WHERE book_id=?", (bid,))}
        locs = []
        for r in db.execute(
                "SELECT bl.id, bl.remote_id, bl.first_seen, bl.last_seen, s.id site_id, s.name site,"
                " s.url, s.status, s.insecure, l.key library FROM book_location bl"
                " JOIN site s ON s.id=bl.site_id JOIN library l ON l.id=bl.library_id"
                f" WHERE bl.book_id=?{sc}"
                " ORDER BY (s.status='up') DESC, bl.last_seen DESC", (bid, *scp)):
            loc = dict(r)
            loc["formats"] = [dict(f) for f in db.execute(
                "SELECT fmt, size, mtime, remote_path FROM book_format WHERE location_id=?"
                " ORDER BY fmt", (r["id"],))]
            locs.append(loc)
        b["locations"] = locs
        out.append(b)
    return out
