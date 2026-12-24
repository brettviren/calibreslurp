"""SQLite catalog: schema, connection, and write helpers.

Model overview
--------------
site            a Calibre content server (base URL) we know about
library         a library hosted by a site (one server can serve several)
category        library structure: the browse categories a library exposes
custom_column   library structure: custom columns discovered in book metadata
scrape          one crawl of a site (start/finish times, resumable state)
scrape_library  per-library progress inside a scrape
book            one ebook *record*, global, identified by Calibre's uuid
book_location   join table: which library (hence site) provides a book, with
                the remote id, first_seen and last_seen
book_format     formats offered by a given location (size, mtime, remote path)
author/tag/language/identifier + join tables: normalised metadata
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2

# MIGRATIONS[n] upgrades a version-n database to n+1
MIGRATIONS = {
    1: "ALTER TABLE site ADD COLUMN insecure INTEGER NOT NULL DEFAULT 0",
}

SCHEMA = """
CREATE TABLE site (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    url             TEXT NOT NULL UNIQUE,
    server_version  TEXT,
    added_at        TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'unknown'
                    CHECK (status IN ('up','down','unknown')),
    last_checked_at TEXT,
    last_up_at      TEXT,
    last_error      TEXT,
    notes           TEXT,
    insecure        INTEGER NOT NULL DEFAULT 0   -- 1: do not verify the server's TLS certificate
);

CREATE TABLE library (
    id          INTEGER PRIMARY KEY,
    site_id     INTEGER NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    key         TEXT NOT NULL,            -- Calibre library_id used in URLs
    name        TEXT,                     -- display name from library-info
    is_default  INTEGER NOT NULL DEFAULT 0,
    book_count  INTEGER,                  -- as reported by server at last scrape
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    structure_at TEXT,                    -- when category/custom column info was last read
    UNIQUE (site_id, key)
);

CREATE TABLE category (
    id          INTEGER PRIMARY KEY,
    library_id  INTEGER NOT NULL REFERENCES library(id) ON DELETE CASCADE,
    key         TEXT NOT NULL,            -- e.g. authors, tags, series, #mycol
    name        TEXT NOT NULL,
    is_category INTEGER NOT NULL,         -- 0 for pseudo entries like Newest/All books
    item_count  INTEGER,                  -- number of items (authors, tags, ...)
    url         TEXT,
    UNIQUE (library_id, key)
);

CREATE TABLE custom_column (
    id          INTEGER PRIMARY KEY,
    library_id  INTEGER NOT NULL REFERENCES library(id) ON DELETE CASCADE,
    key         TEXT NOT NULL,            -- lookup name, e.g. #read
    label       TEXT,
    name        TEXT,
    datatype    TEXT,
    is_multiple INTEGER NOT NULL DEFAULT 0,
    is_category INTEGER NOT NULL DEFAULT 0,
    display     TEXT,                     -- JSON
    UNIQUE (library_id, key)
);

CREATE TABLE scrape (
    id          INTEGER PRIMARY KEY,
    site_id     INTEGER NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL DEFAULT 'running'
                CHECK (status IN ('running','completed','interrupted','failed')),
    resumable   INTEGER NOT NULL DEFAULT 0,
    pid         INTEGER,                  -- process driving a 'running' scrape
    resumed     INTEGER NOT NULL DEFAULT 0,
    books_seen  INTEGER NOT NULL DEFAULT 0,
    books_new   INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);
CREATE INDEX scrape_site ON scrape(site_id, id);

CREATE TABLE scrape_library (
    scrape_id   INTEGER NOT NULL REFERENCES scrape(id) ON DELETE CASCADE,
    library_id  INTEGER NOT NULL REFERENCES library(id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT 'running'
                CHECK (status IN ('running','completed')),
    total_books INTEGER,
    books_done  INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY (scrape_id, library_id)
);

CREATE TABLE book (
    id            INTEGER PRIMARY KEY,
    uuid          TEXT NOT NULL UNIQUE,
    title         TEXT NOT NULL,
    title_sort    TEXT,
    series        TEXT,
    series_index  REAL,
    publisher     TEXT,
    pubdate       TEXT,
    timestamp     TEXT,                   -- date added to the remote library
    last_modified TEXT,
    rating        REAL,
    pages         INTEGER,
    comments      TEXT,
    first_seen    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX book_title ON book(title_sort);
CREATE INDEX book_series ON book(series);

CREATE TABLE author (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    sort TEXT
);
CREATE TABLE book_author (
    book_id   INTEGER NOT NULL REFERENCES book(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES author(id),
    position  INTEGER NOT NULL,
    PRIMARY KEY (book_id, author_id)
);
CREATE INDEX book_author_author ON book_author(author_id);

CREATE TABLE tag (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE book_tag (
    book_id INTEGER NOT NULL REFERENCES book(id) ON DELETE CASCADE,
    tag_id  INTEGER NOT NULL REFERENCES tag(id),
    PRIMARY KEY (book_id, tag_id)
);
CREATE INDEX book_tag_tag ON book_tag(tag_id);

CREATE TABLE language (
    id   INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE
);
CREATE TABLE book_language (
    book_id     INTEGER NOT NULL REFERENCES book(id) ON DELETE CASCADE,
    language_id INTEGER NOT NULL REFERENCES language(id),
    PRIMARY KEY (book_id, language_id)
);

CREATE TABLE identifier (
    book_id INTEGER NOT NULL REFERENCES book(id) ON DELETE CASCADE,
    type    TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (book_id, type, value)
);
CREATE INDEX identifier_value ON identifier(type, value);

-- Which libraries (hence sites) provide a book, and when we last saw it there.
CREATE TABLE book_location (
    id             INTEGER PRIMARY KEY,
    book_id        INTEGER NOT NULL REFERENCES book(id) ON DELETE CASCADE,
    library_id     INTEGER NOT NULL REFERENCES library(id) ON DELETE CASCADE,
    site_id        INTEGER NOT NULL REFERENCES site(id) ON DELETE CASCADE,
    remote_id      INTEGER NOT NULL,      -- Calibre's application_id in that library
    first_seen     TEXT NOT NULL,
    last_seen      TEXT NOT NULL,
    last_scrape_id INTEGER REFERENCES scrape(id) ON DELETE SET NULL,
    custom         TEXT,                  -- JSON of custom column values
    UNIQUE (library_id, remote_id),
    UNIQUE (library_id, book_id)
);
CREATE INDEX book_location_book ON book_location(book_id);
CREATE INDEX book_location_site ON book_location(site_id);
CREATE INDEX book_location_scrape ON book_location(library_id, last_scrape_id);

CREATE TABLE book_format (
    location_id INTEGER NOT NULL REFERENCES book_location(id) ON DELETE CASCADE,
    fmt         TEXT NOT NULL,            -- lowercase: epub, pdf, ...
    size        INTEGER,
    mtime       TEXT,
    remote_path TEXT,
    PRIMARY KEY (location_id, fmt)
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_db_path() -> Path:
    env = os.environ.get("CALIBRESLURP_DB")
    if env:
        return Path(env)
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "calibreslurp" / "calibreslurp.db"


def connect(path: str | os.PathLike) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        db.executescript(SCHEMA)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        db.commit()
        version = SCHEMA_VERSION
    while version in MIGRATIONS:
        db.execute(MIGRATIONS[version])
        version += 1
        db.execute(f"PRAGMA user_version = {version}")
        db.commit()
    if version != SCHEMA_VERSION:
        raise RuntimeError(
            f"{path}: schema version {version}, this calibreslurp expects {SCHEMA_VERSION}"
        )
    return db


# ---------------------------------------------------------------- sites


def add_site(db, name: str, url: str, version: str | None = None, insecure: bool = False) -> int:
    cur = db.execute(
        "INSERT INTO site (name, url, server_version, added_at, status, last_checked_at, last_up_at,"
        " insecure) VALUES (?,?,?,?, 'up', ?, ?, ?)",
        (name, url, version, now(), now(), now(), int(insecure)),
    )
    db.commit()
    return cur.lastrowid


def record_check(db, site_id: int, ok: bool, version: str | None, error: str | None):
    t = now()
    if ok:
        db.execute(
            "UPDATE site SET status='up', last_checked_at=?, last_up_at=?, last_error=NULL,"
            " server_version=COALESCE(?, server_version) WHERE id=?",
            (t, t, version, site_id),
        )
    else:
        db.execute(
            "UPDATE site SET status='down', last_checked_at=?, last_error=? WHERE id=?",
            (t, error, site_id),
        )
    db.commit()


def sync_libraries(db, site_id: int, info: dict) -> dict[str, int]:
    """Upsert the libraries listed by /ajax/library-info; return key -> library.id."""
    t = now()
    default = info.get("default_library")
    out = {}
    for key, name in (info.get("library_map") or {}).items():
        db.execute(
            "INSERT INTO library (site_id, key, name, is_default, first_seen, last_seen)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(site_id, key) DO UPDATE SET name=excluded.name,"
            " is_default=excluded.is_default, last_seen=excluded.last_seen",
            (site_id, key, name, int(key == default), t, t),
        )
        out[key] = db.execute(
            "SELECT id FROM library WHERE site_id=? AND key=?", (site_id, key)
        ).fetchone()[0]
    db.commit()
    return out


def sync_categories(db, library_id: int, cats: list[dict]):
    """Record the browse categories of a library (its 'structure')."""
    for c in cats:
        db.execute(
            "INSERT INTO category (library_id, key, name, is_category, item_count, url)"
            " VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(library_id, key) DO UPDATE SET name=excluded.name,"
            " is_category=excluded.is_category, item_count=excluded.item_count, url=excluded.url",
            (library_id, c["key"], c["name"], int(c["is_category"]), c.get("item_count"), c.get("url")),
        )
    db.execute("UPDATE library SET structure_at=? WHERE id=?", (now(), library_id))
    db.commit()


# ---------------------------------------------------------------- books


def _intern(db, table: str, col: str, value: str, **extra) -> int:
    row = db.execute(f"SELECT id FROM {table} WHERE {col}=?", (value,)).fetchone()
    if row:
        return row[0]
    cols = [col, *extra]
    cur = db.execute(
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        (value, *extra.values()),
    )
    return cur.lastrowid


def synth_uuid(meta: dict) -> str:
    """Fallback identity for records lacking a uuid."""
    key = (meta.get("title") or "") + "\0" + "\0".join(meta.get("authors") or [])
    return "synth:" + hashlib.sha1(key.encode()).hexdigest()


def _num(v):
    return v if isinstance(v, (int, float)) else None


def upsert_book(db, *, site_id: int, library_id: int, scrape_id: int,
                remote_id: int, meta: dict) -> bool:
    """Insert/update one book record seen at a location. Returns True if the
    location is new (this library had not been seen to provide the book)."""
    t = now()
    uuid = meta.get("uuid") or synth_uuid(meta)
    lm = meta.get("last_modified")
    fields = dict(
        title=meta.get("title") or "(untitled)",
        title_sort=meta.get("title_sort"),
        series=meta.get("series"),
        series_index=_num(meta.get("series_index")),
        publisher=meta.get("publisher"),
        pubdate=meta.get("pubdate"),
        timestamp=meta.get("timestamp"),
        last_modified=lm,
        rating=_num(meta.get("rating")),
        pages=_num(meta.get("pages")),
        comments=meta.get("comments"),
    )

    row = db.execute("SELECT id, last_modified FROM book WHERE uuid=?", (uuid,)).fetchone()
    if row is None:
        cur = db.execute(
            f"INSERT INTO book (uuid, first_seen, updated_at, {','.join(fields)})"
            f" VALUES (?,?,?,{','.join('?' * len(fields))})",
            (uuid, t, t, *fields.values()),
        )
        book_id, refresh = cur.lastrowid, True
    else:
        book_id = row["id"]
        # Servers may hold different revisions of one record: keep the newest.
        refresh = row["last_modified"] is None or (lm or "") >= row["last_modified"]
        if refresh:
            sets = ",".join(f"{k}=?" for k in fields)
            db.execute(f"UPDATE book SET {sets}, updated_at=? WHERE id=?",
                       (*fields.values(), t, book_id))
    if refresh:
        _set_relations(db, book_id, meta)

    custom = {}
    for key, um in (meta.get("user_metadata") or {}).items():
        db.execute(
            "INSERT INTO custom_column (library_id, key, label, name, datatype, is_multiple,"
            " is_category, display) VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(library_id, key) DO UPDATE SET label=excluded.label, name=excluded.name,"
            " datatype=excluded.datatype, is_multiple=excluded.is_multiple,"
            " is_category=excluded.is_category, display=excluded.display",
            (library_id, key, um.get("label"), um.get("name"), um.get("datatype"),
             int(bool(um.get("is_multiple"))), int(bool(um.get("is_category"))),
             json.dumps(um.get("display") or {}, sort_keys=True)),
        )
        if um.get("#value#") is not None:
            custom[key] = um["#value#"]
    custom_json = json.dumps(custom, sort_keys=True) if custom else None

    loc = db.execute("SELECT id FROM book_location WHERE library_id=? AND remote_id=?",
                     (library_id, remote_id)).fetchone()
    is_new = loc is None
    if is_new:
        # a (library, book) pair is unique; tolerate remote id reuse for the same uuid
        loc = db.execute("SELECT id FROM book_location WHERE library_id=? AND book_id=?",
                         (library_id, book_id)).fetchone()
    if loc is None:
        cur = db.execute(
            "INSERT INTO book_location (book_id, library_id, site_id, remote_id, first_seen,"
            " last_seen, last_scrape_id, custom) VALUES (?,?,?,?,?,?,?,?)",
            (book_id, library_id, site_id, remote_id, t, t, scrape_id, custom_json))
        loc_id = cur.lastrowid
    else:
        loc_id = loc["id"]
        db.execute(
            "UPDATE book_location SET book_id=?, remote_id=?, last_seen=?, last_scrape_id=?,"
            " custom=? WHERE id=?",
            (book_id, remote_id, t, scrape_id, custom_json, loc_id))

    db.execute("DELETE FROM book_format WHERE location_id=?", (loc_id,))
    fmeta = meta.get("format_metadata") or {}
    for fmt in meta.get("formats") or list(fmeta):
        fm = fmeta.get(fmt) or {}
        db.execute(
            "INSERT OR REPLACE INTO book_format (location_id, fmt, size, mtime, remote_path)"
            " VALUES (?,?,?,?,?)",
            (loc_id, fmt.lower(), fm.get("size"), fm.get("mtime"), fm.get("path")))
    return is_new


def _set_relations(db, book_id: int, meta: dict):
    sort_map = meta.get("author_sort_map") or {}
    db.execute("DELETE FROM book_author WHERE book_id=?", (book_id,))
    for pos, name in enumerate(meta.get("authors") or []):
        aid = _intern(db, "author", "name", name, sort=sort_map.get(name))
        db.execute("INSERT OR IGNORE INTO book_author VALUES (?,?,?)", (book_id, aid, pos))
    db.execute("DELETE FROM book_tag WHERE book_id=?", (book_id,))
    for name in meta.get("tags") or []:
        db.execute("INSERT OR IGNORE INTO book_tag VALUES (?,?)",
                   (book_id, _intern(db, "tag", "name", name)))
    db.execute("DELETE FROM book_language WHERE book_id=?", (book_id,))
    for code in meta.get("languages") or []:
        db.execute("INSERT OR IGNORE INTO book_language VALUES (?,?)",
                   (book_id, _intern(db, "language", "code", code)))
    db.execute("DELETE FROM identifier WHERE book_id=?", (book_id,))
    for typ, val in (meta.get("identifiers") or {}).items():
        db.execute("INSERT OR IGNORE INTO identifier VALUES (?,?,?)", (book_id, typ, str(val)))
