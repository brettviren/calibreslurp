"""Crawl one site into the catalog, with resumable scrapes.

Resume works without a checkpoint blob: every book processed during scrape N
is stamped ``book_location.last_scrape_id = N``.  Resuming scrape N re-reads
the id list from the server and skips ids already stamped.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Callable

from . import db as dbm
from .client import CalibreClient, ClientError


class ScrapeError(Exception):
    pass


class Stopped(Exception):
    """Raised inside slurp_site when its ``stop`` event is set (cooperative Ctrl-C)."""


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def reap_stale(db: sqlite3.Connection, site_id: int):
    """A 'running' scrape whose process died was interrupted; mark it so."""
    for r in db.execute("SELECT id, pid FROM scrape WHERE site_id=? AND status='running'",
                        (site_id,)).fetchall():
        if r["pid"] != os.getpid() and not _pid_alive(r["pid"]):
            db.execute("UPDATE scrape SET status='interrupted', resumable=1, finished_at=?,"
                       " error=COALESCE(error,'process died') WHERE id=?", (dbm.now(), r["id"]))
    db.commit()


def find_resumable(db, site_id: int):
    reap_stale(db, site_id)
    row = db.execute("SELECT * FROM scrape WHERE site_id=? ORDER BY id DESC LIMIT 1",
                     (site_id,)).fetchone()
    if row and row["status"] in ("interrupted", "failed") and row["resumable"]:
        return row
    return None


def _live_scrape(db, site_id) -> bool:
    return db.execute("SELECT 1 FROM scrape WHERE site_id=? AND status='running' AND pid!=?",
                      (site_id, os.getpid())).fetchone() is not None


def slurp_site(db: sqlite3.Connection, site, client: CalibreClient, *,
               resume: bool = True, batch: int = 50, only_libraries: list[str] | None = None,
               stop: threading.Event | None = None,
               log: Callable[[str], None] = lambda s: None) -> sqlite3.Row:
    """Scrape every library of ``site``.  Returns the final scrape row.

    Raises ScrapeError on failure; the scrape row is left in 'interrupted'
    (resumable) or 'failed' (also resumable) state, and Ctrl-C leaves it 'interrupted'.
    Setting ``stop`` makes it finish the batch in hand and raise Stopped (state
    'interrupted').  Several sites may be scraped from several threads at once,
    provided each thread uses its own ``db`` connection.
    """
    sid = site["id"]
    if _live_scrape(db, sid):
        raise ScrapeError(f"{site['name']}: another scrape is already running")
    prev = find_resumable(db, sid) if resume else None
    if prev:
        scrape_id = prev["id"]
        db.execute("UPDATE scrape SET status='running', resumable=0, pid=?, finished_at=NULL,"
                   " error=NULL, resumed=resumed+1 WHERE id=?", (os.getpid(), scrape_id))
        log(f"resuming scrape #{scrape_id}")
    else:
        # starting afresh supersedes any abandoned scrape
        db.execute("UPDATE scrape SET resumable=0 WHERE site_id=?", (sid,))
        cur = db.execute("INSERT INTO scrape (site_id, started_at, status, pid)"
                         " VALUES (?,?, 'running', ?)", (sid, dbm.now(), os.getpid()))
        scrape_id = cur.lastrowid
        log(f"starting scrape #{scrape_id}")
    db.commit()

    try:
        info = client.library_info()
        libs = dbm.sync_libraries(db, sid, info)
        db.execute("UPDATE site SET status='up', last_checked_at=?, last_up_at=?, last_error=NULL,"
                   " server_version=COALESCE(?, server_version) WHERE id=?",
                   (dbm.now(), dbm.now(), client.version, sid))
        db.commit()
        for key, lib_id in libs.items():
            if only_libraries and key not in only_libraries:
                continue
            _slurp_library(db, site, client, scrape_id, key, lib_id, batch, stop, log)
        db.execute("UPDATE scrape SET status='completed', resumable=0, pid=NULL, finished_at=?"
                   " WHERE id=?", (dbm.now(), scrape_id))
        db.commit()
    except (KeyboardInterrupt, Stopped):
        _finish(db, scrape_id, "interrupted", 1, "interrupted by user")
        raise
    except ClientError as e:
        _finish(db, scrape_id, "interrupted", 1, str(e))
        dbm.record_check(db, sid, False, None, str(e))
        raise ScrapeError(f"{site['name']}: {e} (resumable)") from e
    except Exception as e:
        # unexpected, but resuming is idempotent so allow it (--fresh to abandon)
        _finish(db, scrape_id, "failed", 1, f"{type(e).__name__}: {e}")
        raise
    return db.execute("SELECT * FROM scrape WHERE id=?", (scrape_id,)).fetchone()


def _finish(db, scrape_id, status, resumable, error):
    if db.in_transaction:
        db.rollback()  # a half-written batch is dropped whole; resume redoes it
    db.execute("UPDATE scrape SET status=?, resumable=?, pid=NULL, finished_at=?, error=?"
               " WHERE id=?", (status, resumable, dbm.now(), error, scrape_id))
    db.commit()


def _slurp_library(db, site, client, scrape_id, key, lib_id, batch, stop, log):
    sl = db.execute("SELECT status FROM scrape_library WHERE scrape_id=? AND library_id=?",
                    (scrape_id, lib_id)).fetchone()
    if sl and sl["status"] == "completed":
        log(f"  {key}: already complete in this scrape")
        return
    if not sl:
        db.execute("INSERT INTO scrape_library (scrape_id, library_id, started_at) VALUES (?,?,?)",
                   (scrape_id, lib_id, dbm.now()))

    dbm.sync_categories(db, lib_id, client.categories(key))
    ids = client.search_ids(key)
    done = {r[0] for r in db.execute(
        "SELECT remote_id FROM book_location WHERE library_id=? AND last_scrape_id=?",
        (lib_id, scrape_id))}
    todo = [i for i in ids if i not in done]
    db.execute("UPDATE library SET book_count=? WHERE id=?", (len(ids), lib_id))
    db.execute("UPDATE scrape_library SET total_books=?, books_done=? WHERE scrape_id=? AND library_id=?",
               (len(ids), len(ids) - len(todo), scrape_id, lib_id))
    db.commit()
    log(f"  {key}: {len(ids)} books ({len(done)} done already)")

    last_log = time.monotonic()
    for n in range(0, len(todo), batch):
        if stop is not None and stop.is_set():
            raise Stopped()
        chunk = todo[n:n + batch]
        try:
            metas = client.books(key, chunk)
        except ClientError as e:
            if e.status is None or e.status >= 500:
                raise
            metas = {}  # e.g. URL too long or odd record: fall back to one by one
            for i in chunk:
                m = client.book(key, i)
                if m:
                    metas[i] = m
        # Take SQLite's write lock *before* the "does this uuid exist?" reads, so two
        # threads scraping mirrors of the same book cannot both decide to insert it.
        # The network fetch above is deliberately outside the lock.
        db.execute("BEGIN IMMEDIATE")
        try:
            new = 0
            for rid, meta in metas.items():
                new += dbm.upsert_book(db, site_id=site["id"], library_id=lib_id,
                                       scrape_id=scrape_id, remote_id=rid, meta=meta)
            db.execute("UPDATE scrape SET books_seen=books_seen+?, books_new=books_new+? WHERE id=?",
                       (len(metas), new, scrape_id))
            # ids the server listed but would not return still count as processed
            db.execute("UPDATE scrape_library SET books_done=books_done+? WHERE scrape_id=? AND library_id=?",
                       (len(chunk), scrape_id, lib_id))
            db.commit()
        except BaseException:
            db.rollback()
            raise
        final = n + batch >= len(todo)
        if final or time.monotonic() - last_log >= 5:
            last_log = time.monotonic()
            log(f"  {key}: {min(n + batch, len(todo)) + len(done)}/{len(ids)}")

    db.execute("UPDATE scrape_library SET status='completed', finished_at=? WHERE scrape_id=?"
               " AND library_id=?", (dbm.now(), scrape_id, lib_id))
    db.commit()
