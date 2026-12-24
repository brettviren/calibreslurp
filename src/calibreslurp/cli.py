"""Command line interface."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit

import click

from . import addmany
from . import db as dbm
from . import download as dl
from . import query as q
from .client import CalibreClient, ClientError, book_page_url, default_name, normalize_url
from .completers import complete_book, complete_format, complete_library, complete_query, complete_site
from .completions import add_completions
from .scrape import ScrapeError, Stopped, find_resumable, slurp_site


# ---------------------------------------------------------------- helpers


def table(rows: list[list], headers: list[str], maxw: dict[int, int] | None = None):
    maxw = maxw or {}
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    for r in rows:
        for i, w in maxw.items():
            if len(r[i]) > w:
                r[i] = r[i][: w - 1] + "…"
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h)
              for i, h in enumerate(headers)]
    click.echo("  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip())
    for r in rows:
        click.echo("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def human(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def ts(t: str | None) -> str:
    return t.replace("T", " ").rstrip("Z") if t else "-"


def get_db(ctx) -> "sqlite3.Connection":
    if "db" not in ctx.obj:
        ctx.obj["db"] = dbm.connect(ctx.obj["db_path"])
    return ctx.obj["db"]


def resolve_site(db, ref: str):
    """Find a site by id, exact name, URL, or unique substring of name/URL."""
    rows = db.execute("SELECT * FROM site").fetchall()
    try:
        url = normalize_url(ref)
    except ValueError:
        url = None
    for r in rows:
        if ref == str(r["id"]) or ref == r["name"] or url == r["url"]:
            return r
    hits = [r for r in rows if ref.lower() in r["name"].lower() or ref.lower() in r["url"].lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise click.ClickException(f"no such site: {ref!r} (see `calibreslurp sites`)")
    raise click.ClickException(
        f"{ref!r} is ambiguous: " + ", ".join(h["name"] for h in hits))


def resolve_sites(db, refs) -> list:
    if refs:
        return [resolve_site(db, r) for r in refs]
    return db.execute("SELECT * FROM site ORDER BY name").fetchall()


def site_option(f):
    f = click.option("--library", "-L", shell_complete=complete_library,
                     help="Restrict to this library (key or name).")(f)
    return click.option("--site", "-s", shell_complete=complete_site,
                        help="Restrict to this site (name, id, or URL).")(f)


def scope_ids(db, site, library):
    return (resolve_site(db, site)["id"] if site else None), library


# ---------------------------------------------------------------- group


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--db", "db_path", type=click.Path(dir_okay=False, path_type=Path),
              default=dbm.default_db_path, show_default="~/.config/calibreslurp/calibreslurp.db", envvar="CALIBRESLURP_DB",
              help="SQLite catalog file.")
@click.version_option(package_name="calibreslurp")
@click.pass_context
def main(ctx, db_path):
    """Slurp Calibre content servers into a local catalog.

    Typical use:

    \b
      calibreslurp add http://host:8080 --slurp
      calibreslurp sites
      calibreslurp search 'author:vonnegut'
      calibreslurp download 'author:vonnegut' --format epub --dest books/
    """
    ctx.ensure_object(dict)
    ctx.obj["db_path"] = db_path


add_completions(main, "calibreslurp")


# ---------------------------------------------------------------- sites


def unique_name(db, base: str, url: str) -> str:
    """Default site name, disambiguated if another site already uses it."""
    def taken(n):
        return db.execute("SELECT 1 FROM site WHERE name=?", (n,)).fetchone() is not None
    if not taken(base):
        return base
    path = urlsplit(url).path.strip("/")
    if path and not taken(f"{base}/{path}"):
        return f"{base}/{path}"
    i = 2
    while taken(f"{base}-{i}"):
        i += 1
    return f"{base}-{i}"


def register_site(db, name: str, url: str, p: addmany.Probe, notes: str | None,
                  insecure: bool = False) -> list[str]:
    site_id = dbm.add_site(db, name, url, p.version, insecure)
    if notes:
        db.execute("UPDATE site SET notes=? WHERE id=?", (notes, site_id))
        db.commit()
    return list(dbm.sync_libraries(db, site_id, p.info))


def describe_libs(p: addmany.Probe, libs: list[str]) -> str:
    return (f"calibre {p.version or '?'}, {len(libs)} librar{'y' if len(libs) == 1 else 'ies'}: "
            + ", ".join(libs))


@main.command()
@click.argument("url", required=False)
@click.option("--from-file", "-f", "from_file", type=click.File("r"),
              help="Add every URL in this text file (one per line, '#' comments; '-' = stdin).")
@click.option("--name", help="Short name for the site [default: host:port].  Single URL only.")
@click.option("--notes", help="Free-form note stored with the site(s).")
@click.option("--jobs", "-j", default=16, show_default=True, type=click.IntRange(min=1),
              help="Servers to probe in parallel with --from-file (and to scrape in parallel with --slurp).")
@click.option("--timeout", default=15.0, show_default=True, type=click.FloatRange(min=0.1),
              help="Seconds allowed for a server to answer before it is given up on.")
@click.option("--no-check-certificate", "insecure", is_flag=True,
              help="Do not verify HTTPS certificates (self-signed, expired, wrong host). "
                   "Remembered per site and used for every later request to it; "
                   "traffic can then be intercepted, so only use for servers you accept that for.")
@click.option("--slurp", "do_slurp", is_flag=True, help="Scrape newly added site(s) right away.")
@click.pass_context
def add(ctx, url, from_file, name, notes, jobs, timeout, insecure, do_slurp):
    """Add Calibre content server(s) to the list of sites to crawl.

    Give either one URL, or --from-file with a list.  Each server is probed
    and only registered if it answers like a Calibre content server.  With
    --from-file, servers that hang, are unreachable, are not Calibre, or are
    already registered are reported and skipped; the rest are still added.
    Exits 1 if any URL could not be added (already-registered is not a failure).
    """
    if bool(url) == bool(from_file):
        raise click.UsageError("give exactly one of URL or --from-file")
    db = get_db(ctx)
    if from_file:
        if name:
            raise click.UsageError("--name only makes sense with a single URL")
        return add_many(ctx, db, from_file.read(), notes, jobs, timeout, insecure, do_slurp)

    try:
        url = normalize_url(url)
    except ValueError as e:
        raise click.BadParameter(str(e))
    if db.execute("SELECT 1 FROM site WHERE url=?", (url,)).fetchone():
        raise click.ClickException(f"{url} is already registered")
    if name and db.execute("SELECT 1 FROM site WHERE name=?", (name,)).fetchone():
        raise click.ClickException(f"a site named {name!r} exists; choose another with --name")
    name = name or unique_name(db, default_name(url), url)
    p = addmany.probe(url, timeout, insecure)
    if not p.ok:
        raise click.ClickException(f"{url}: {p.error}")
    libs = register_site(db, name, url, p, notes, insecure)
    click.echo(f"added {name} ({url}): {describe_libs(p, libs)}")
    if do_slurp:
        ctx.invoke(slurp, sites=(name,), jobs=1)


def add_many(ctx, db, text, notes, jobs, timeout, insecure, do_slurp):
    urls, bad, dups = addmany.parse_url_list(text)
    for n, raw, err in bad:
        click.echo(f"invalid   line {n}: {err}")
    if dups:
        click.echo(f"ignored {dups} duplicate line(s)", err=True)
    known = {r[0] for r in db.execute("SELECT url FROM site")}
    todo = [u for u in urls if u not in known]
    counts = {"added": 0, "exists": len(urls) - len(todo), "failed": len(bad)}
    for u in urls:
        if u in known:
            click.echo(f"exists    {u}")
    added, failures, total = [], [], len(todo)
    click.echo(f"probing {total} server(s), {jobs} at a time, {timeout:g}s timeout each", err=True)
    interrupted = False
    try:
        for i, p in enumerate(addmany.run_probes(todo, jobs=jobs, timeout=timeout, insecure=insecure), 1):
            tag = f"[{i}/{total}]"
            if not p.ok:
                counts["failed"] += 1
                failures.append(p)
                click.echo(f"{p.kind or 'failed':<9} {p.url}: {p.error}  {tag}")
                continue
            name = unique_name(db, default_name(p.url), p.url)
            try:
                libs = register_site(db, name, p.url, p, notes, insecure)
            except sqlite3.IntegrityError:  # raced with another `add`
                counts["exists"] += 1
                click.echo(f"exists    {p.url}  {tag}")
                continue
            counts["added"] += 1
            added.append(name)
            click.echo(f"added     {p.url}: {describe_libs(p, libs)}  {tag}")
    except KeyboardInterrupt:
        interrupted = True
        click.echo("\ninterrupted; servers added so far are kept", err=True)
    click.echo(f"{counts['added']} added, {counts['exists']} already registered, "
               f"{counts['failed']} failed")
    code = 130 if interrupted else int(counts["failed"] > 0)
    if do_slurp and added and not interrupted:
        try:
            ctx.invoke(slurp, sites=tuple(added), jobs=jobs)
        except SystemExit as e:
            code = code or int(e.code or 0)
    sys.exit(code)


@main.command()
@click.argument("sites", nargs=-1, shell_complete=complete_site)
@click.confirmation_option(prompt="Delete the site(s) and every record located only there?")
@click.pass_context
def remove(ctx, sites):
    """Remove sites and their locations from the catalog."""
    db = get_db(ctx)
    if not sites:
        raise click.UsageError("name at least one site")
    for s in resolve_sites(db, sites):
        db.execute("DELETE FROM site WHERE id=?", (s["id"],))
        click.echo(f"removed {s['name']}")
    # books no site provides any more
    db.execute("DELETE FROM book WHERE id NOT IN (SELECT book_id FROM book_location)")
    db.commit()


@main.command("sites")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON.")
@click.pass_context
def list_sites(ctx, as_json):
    """List known sites with a summary of what each holds."""
    db = get_db(ctx)
    rows = []
    for s in db.execute("SELECT * FROM site ORDER BY name"):
        stats = db.execute(
            "SELECT COUNT(DISTINCT l.id) libs, (SELECT COUNT(*) FROM book_location WHERE site_id=s.id) books,"
            " (SELECT COALESCE(SUM(bf.size),0) FROM book_format bf JOIN book_location bl ON"
            "  bl.id=bf.location_id WHERE bl.site_id=s.id) size,"
            " (SELECT COUNT(*) FROM book_location bl WHERE bl.site_id=s.id AND NOT EXISTS ("
            "  SELECT 1 FROM book_location o WHERE o.book_id=bl.book_id AND o.site_id!=bl.site_id)) uniq"
            " FROM site s LEFT JOIN library l ON l.site_id=s.id WHERE s.id=?", (s["id"],)).fetchone()
        last = db.execute("SELECT * FROM scrape WHERE site_id=? ORDER BY id DESC LIMIT 1",
                          (s["id"],)).fetchone()
        done = db.execute("SELECT finished_at FROM scrape WHERE site_id=? AND status='completed'"
                          " ORDER BY id DESC LIMIT 1", (s["id"],)).fetchone()
        rows.append(dict(s, **dict(stats), last_scrape=dict(last) if last else None,
                         last_complete=done[0] if done else None))
    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo("no sites yet; try `calibreslurp add URL`")
        return
    table([[r["id"], r["name"], r["status"], r["server_version"] or "-", r["libs"], r["books"],
            r["uniq"], human(r["size"]),
            (r["last_scrape"]["status"] if r["last_scrape"] else "never"),
            ts(r["last_complete"])] for r in rows],
          ["ID", "NAME", "STATUS", "CALIBRE", "LIBS", "BOOKS", "ONLY-HERE", "SIZE", "LAST SCRAPE",
           "LAST COMPLETE"])


@main.command()
@click.argument("site", shell_complete=complete_site)
@click.pass_context
def info(ctx, site):
    """Show a site's libraries, structure, formats, and top authors/tags."""
    db = get_db(ctx)
    s = resolve_site(db, site)
    click.echo(f"{s['name']}  {s['url']}")
    click.echo(f"  status {s['status']}, calibre {s['server_version'] or '?'}, added {ts(s['added_at'])},"
               f" checked {ts(s['last_checked_at'])}, last up {ts(s['last_up_at'])}")
    if s["insecure"]:
        click.echo("  TLS certificate verification disabled (added with --no-check-certificate)")
    if s["last_error"]:
        click.echo(f"  last error: {s['last_error']}")
    if s["notes"]:
        click.echo(f"  notes: {s['notes']}")
    for lib in db.execute("SELECT * FROM library WHERE site_id=? ORDER BY key", (s["id"],)):
        n = db.execute("SELECT COUNT(*) FROM book_location WHERE library_id=?", (lib["id"],)).fetchone()[0]
        click.echo(f"\nlibrary {lib['key']}" + (" (default)" if lib["is_default"] else "")
                   + f": {n} books catalogued, {lib['book_count'] if lib['book_count'] is not None else '?'}"
                     " reported by server")
        cats = db.execute("SELECT * FROM category WHERE library_id=? ORDER BY rowid", (lib["id"],)).fetchall()
        if cats:
            click.echo("  categories: " + ", ".join(
                f"{c['name']}" + (f" ({c['item_count']})" if c["item_count"] is not None else "")
                for c in cats if c["is_category"]))
        cc = db.execute("SELECT * FROM custom_column WHERE library_id=?", (lib["id"],)).fetchall()
        if cc:
            click.echo("  custom columns: " + ", ".join(f"{c['key']} [{c['datatype']}]" for c in cc))
        fm = db.execute("SELECT bf.fmt, COUNT(*) n, SUM(bf.size) sz FROM book_format bf JOIN book_location bl"
                        " ON bl.id=bf.location_id WHERE bl.library_id=? GROUP BY bf.fmt ORDER BY n DESC",
                        (lib["id"],)).fetchall()
        if fm:
            click.echo("  formats: " + ", ".join(f"{r['fmt']} {r['n']} ({human(r['sz'])})" for r in fm))
        for label, sql in (
                ("languages", "SELECT g.code, COUNT(*) n FROM book_language x JOIN language g ON g.id=x.language_id"
                              " JOIN book_location bl ON bl.book_id=x.book_id WHERE bl.library_id=?"
                              " GROUP BY g.code ORDER BY n DESC LIMIT 8"),
                ("top authors", "SELECT a.name, COUNT(*) n FROM book_author x JOIN author a ON a.id=x.author_id"
                                " JOIN book_location bl ON bl.book_id=x.book_id WHERE bl.library_id=?"
                                " GROUP BY a.id ORDER BY n DESC, a.name LIMIT 5"),
                ("top tags", "SELECT t.name, COUNT(*) n FROM book_tag x JOIN tag t ON t.id=x.tag_id"
                             " JOIN book_location bl ON bl.book_id=x.book_id WHERE bl.library_id=?"
                             " GROUP BY t.id ORDER BY n DESC, t.name LIMIT 8")):
            r = db.execute(sql, (lib["id"],)).fetchall()
            if r:
                click.echo(f"  {label}: " + ", ".join(f"{x[0]} ({x[1]})" for x in r))


@main.command()
@click.argument("sites", nargs=-1, shell_complete=complete_site)
@click.option("--timeout", default=10.0, show_default=True, help="Seconds to wait per site.")
@click.pass_context
def check(ctx, sites, timeout):
    """Check whether sites are still reachable (all sites if none named).

    Exits non-zero if any site is down.
    """
    db = get_db(ctx)
    down = 0
    for s in resolve_sites(db, sites):
        with CalibreClient(s["url"], timeout=timeout, retries=1, verify=not s["insecure"]) as c:
            try:
                info = c.library_info()
            except ClientError as e:
                dbm.record_check(db, s["id"], False, None, str(e))
                click.echo(f"{s['name']}: DOWN ({e})")
                down += 1
                continue
        dbm.record_check(db, s["id"], True, c.version, None)
        dbm.sync_libraries(db, s["id"], info)
        click.echo(f"{s['name']}: up (calibre {c.version}, {len(info['library_map'])} libraries)")
    sys.exit(1 if down else 0)


# ---------------------------------------------------------------- scraping


@main.command()
@click.argument("sites", nargs=-1, shell_complete=complete_site)
@click.option("--fresh", is_flag=True, help="Start a new scrape instead of resuming an interrupted one.")
@click.option("--library", "-L", multiple=True, shell_complete=complete_library,
              help="Only these libraries (repeatable).")
@click.option("--jobs", "-j", default=8, show_default=True, type=click.IntRange(min=1),
              help="Sites to scrape at the same time (each site is still scraped serially).")
@click.option("--batch", default=50, show_default=True, type=click.IntRange(min=1),
              help="Books fetched per request; see the README for trade-offs.")
@click.option("--delay", default=0.0, show_default=True,
              help="Seconds to pause before each request to a site.")
@click.pass_context
def slurp(ctx, sites, fresh, library, jobs, batch, delay):
    """Crawl sites into the catalog (all sites if none named).

    Up to --jobs sites are scraped in parallel.  An interrupted or failed
    scrape is continued where it left off unless --fresh is given.  Ctrl-C is
    safe: running scrapes stop after their current batch and can be resumed
    (press it twice to quit immediately).  Exits 1 if any site failed.
    """
    db = get_db(ctx)
    todo = resolve_sites(db, sites)
    if not todo:
        click.echo("no sites to scrape")
        return
    stop = threading.Event()
    out_lock = threading.Lock()
    inline = jobs == 1 or len(todo) == 1

    def say(msg):
        with out_lock:
            click.echo(msg, err=True)

    def one(s, conn) -> tuple[bool, str]:
        prefix = f"[{s['name']}] " if len(todo) > 1 else ""
        try:
            with CalibreClient(s["url"], delay=delay, verify=not s["insecure"]) as c:
                row = slurp_site(conn, s, c, resume=not fresh, batch=batch,
                                 only_libraries=list(library) or None, stop=stop,
                                 log=lambda m: say(prefix + m))
        except ScrapeError as e:
            return False, f"error: {e}"
        except Stopped:
            return False, f"{s['name']}: stopped (resumable)"
        except Exception as e:  # one site's bug or DB hiccup must not sink the others
            return False, f"error: {s['name']}: {type(e).__name__}: {e}"
        return True, (f"{s['name']}: scrape #{row['id']} {row['status']}: "
                      f"{row['books_seen']} books seen, {row['books_new']} new locations")

    def worker(s):
        conn = dbm.connect(ctx.obj["db_path"])  # sqlite connections are per-thread
        try:
            return one(s, conn)
        finally:
            conn.close()

    failed = 0
    if inline:
        try:
            for s in todo:
                ok, line = one(s, db)
                click.echo(line, err=not ok)
                failed += not ok
        except KeyboardInterrupt:
            click.echo(f"\ninterrupted; rerun `calibreslurp slurp` to continue", err=True)
            sys.exit(130)
        sys.exit(1 if failed else 0)

    ex = ThreadPoolExecutor(max_workers=min(jobs, len(todo)), thread_name_prefix="slurp")
    futs = [ex.submit(worker, s) for s in todo]
    reported: set = set()

    def report(f):
        nonlocal failed
        if f in reported or f.cancelled() or not f.done():
            return
        reported.add(f)
        ok, line = f.result()
        with out_lock:
            click.echo(line, err=not ok)
        failed += not ok

    try:
        for f in as_completed(futs):
            report(f)
    except KeyboardInterrupt:
        stop.set()
        running = sum(not f.done() for f in futs)
        say(f"\ninterrupting: letting {running} running/queued site(s) finish their current "
            "batch (Ctrl-C again to quit now)")
        try:
            ex.shutdown(wait=True, cancel_futures=True)
        except KeyboardInterrupt:
            # rows left 'running' by a dead process are marked resumable on the next run
            os._exit(130)
        for f in futs:
            report(f)
        click.echo("interrupted; rerun `calibreslurp slurp` to continue", err=True)
        sys.exit(130)
    ex.shutdown()
    click.echo(f"{len(todo) - failed} of {len(todo)} site(s) scraped", err=failed > 0)
    sys.exit(1 if failed else 0)


@main.command()
@click.argument("site", required=False, shell_complete=complete_site)
@click.pass_context
def scrapes(ctx, site):
    """Show scrape history (start/finish times, state, resumability)."""
    db = get_db(ctx)
    params, where = [], ""
    if site:
        where, params = "WHERE sc.site_id=?", [resolve_site(db, site)["id"]]
    rows = db.execute(
        f"SELECT sc.*, s.name site FROM scrape sc JOIN site s ON s.id=sc.site_id {where}"
        " ORDER BY sc.id DESC", params).fetchall()
    table([[r["id"], r["site"], r["status"], "yes" if r["resumable"] else "", ts(r["started_at"]),
            ts(r["finished_at"]), r["books_seen"], r["books_new"], r["resumed"], r["error"] or ""]
           for r in rows],
          ["ID", "SITE", "STATUS", "RESUMABLE", "STARTED", "FINISHED", "SEEN", "NEW", "RESUMES", "ERROR"],
          {9: 50})


# ---------------------------------------------------------------- queries


def _series(b):
    if not b["series"]:
        return ""
    i = b["series_index"]
    return b["series"] + (f" #{i:g}" if i else "")


def _authors(b):
    return " & ".join(b["authors"]) or "-"


@main.command(context_settings={"ignore_unknown_options": True})
@click.argument("query", nargs=-1, type=click.UNPROCESSED, shell_complete=complete_query)
@site_option
@click.option("--sort", "order", type=click.Choice(list(q.ORDERS)), default="title", show_default=True)
@click.option("--limit", "-n", default=50, show_default=True, help="Max results (0 = all).")
@click.option("--json", "as_json", is_flag=True, help="Emit full records as JSON.")
@click.option("--count", "count_only", is_flag=True, help="Only print the number of matches.")
@click.pass_context
def search(ctx, query, site, library, order, limit, as_json, count_only):
    """Query the catalog (see `calibreslurp search` examples below).

    \b
      search vonnegut                    words match title/author/series/tag/publisher
      search author:vonnegut format:epub
      search 'title:"slaughterhouse"' ~tag:horror   (~ negates)
      search isbn:9780440339069
      search -s myserver series:dune     only one site
    """
    db = get_db(ctx)
    sid, lib = scope_ids(db, site, library)
    text = " ".join(query)
    if count_only:
        click.echo(q.count(db, text, site_id=sid, library=lib))
        return
    ids = q.search(db, text, site_id=sid, library=lib, order=order, limit=limit or None)
    books = q.describe(db, ids, sid, lib)
    if as_json:
        click.echo(json.dumps(books, indent=2))
        return
    table([[b["id"], b["title"], _authors(b), _series(b),
            ",".join(sorted({f["fmt"] for loc in b["locations"] for f in loc["formats"]})),
            len(b["locations"])] for b in books],
          ["ID", "TITLE", "AUTHORS", "SERIES", "FORMATS", "LOCS"], {1: 50, 2: 35, 3: 30})
    total = q.count(db, text, site_id=sid, library=lib)
    if total > len(books):
        click.echo(f"({len(books)} of {total} shown; use --limit)", err=True)


@main.command()
@click.argument("book_id", type=int, shell_complete=complete_book)
@click.option("--url", "urls", is_flag=True,
              help="Instead of the summary, print the URL of the book's page on each site "
                   "that has it, one per line (sites that are up first).")
@click.pass_context
def show(ctx, book_id, urls):
    """Show one catalog record and every location that provides it."""
    db = get_db(ctx)
    if not db.execute("SELECT 1 FROM book WHERE id=?", (book_id,)).fetchone():
        raise click.ClickException(f"no book with id {book_id}")
    b = q.describe(db, [book_id])[0]
    if urls:
        for loc in b["locations"]:
            click.echo(book_page_url(loc["url"], loc["library"], loc["remote_id"]))
        return
    click.echo(f"{b['title']}\n  by {_authors(b)}")
    for k in ("series", "publisher", "pubdate", "rating", "pages", "uuid"):
        if k == "series" and b[k]:
            click.echo(f"  series: {_series(b)}")
        elif k != "series" and b[k] is not None:
            click.echo(f"  {k}: {b[k]}")
    for k in ("tags", "languages"):
        if b[k]:
            click.echo(f"  {k}: {', '.join(b[k])}")
    if b["identifiers"]:
        click.echo("  identifiers: " + ", ".join(f"{k}:{v}" for k, v in b["identifiers"].items()))
    for loc in b["locations"]:
        fm = ", ".join(f"{f['fmt']} {human(f['size'])}" for f in loc["formats"])
        click.echo(f"  @ {loc['site']}/{loc['library']} #{loc['remote_id']} [{loc['status']}] {fm}\n"
                   f"      first seen {ts(loc['first_seen'])}, last seen {ts(loc['last_seen'])}")
    if b["comments"]:
        import re
        text = re.sub(r"<[^>]+>", " ", b["comments"])
        click.echo("\n  " + " ".join(text.split())[:600])


# ---------------------------------------------------------------- download


@main.command(context_settings={"ignore_unknown_options": True})
@click.argument("query", nargs=-1, type=click.UNPROCESSED, shell_complete=complete_query)
@site_option
@click.option("--format", "-f", "formats", multiple=True, shell_complete=complete_format,
              help="Format(s) to fetch, repeatable (default: best single format).")
@click.option("--all-formats", is_flag=True, help="Fetch every available format.")
@click.option("--dest", "-d", type=click.Path(file_okay=False, path_type=Path), default=Path("."),
              show_default=True, help="Destination directory.")
@click.option("--limit", "-n", type=int, help="Download at most this many books.")
@click.option("--overwrite", is_flag=True, help="Replace existing files.")
@click.option("--dry-run", is_flag=True, help="Show what would be downloaded.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
@click.pass_context
def download(ctx, query, site, library, formats, all_formats, dest, limit, overwrite, dry_run, yes):
    """Download ebooks matching QUERY (same syntax as `search`).

    Each file is fetched from a live site that has it, falling back to other
    sites that provide the same record if one fails.
    """
    db = get_db(ctx)
    sid, lib = scope_ids(db, site, library)
    ids = q.search(db, " ".join(query), site_id=sid, library=lib, limit=limit)
    jobs = dl.plan(q.describe(db, ids, sid, lib), [f.lower() for f in formats], all_formats)
    if not jobs:
        click.echo("nothing to download")
        return
    total = sum(j["candidates"][0][1]["size"] or 0 for j in jobs)
    click.echo(f"{len(jobs)} file(s) from {len(ids)} book(s), about {human(total)}, to {dest}/")
    if dry_run:
        for j in jobs:
            loc = j["candidates"][0][0]
            click.echo(f"  {dl.filename(j['book'], j['fmt'])}  <- {loc['site']}/{loc['library']}")
        return
    if not yes and len(jobs) > 1:
        click.confirm("Proceed?", abort=True)
    clients: dict = {}
    counts = {"ok": 0, "skipped": 0, "failed": 0}
    try:
        for n, j in enumerate(jobs, 1):
            outcome, path, detail = dl.fetch(j, dest, clients, overwrite=overwrite)
            counts[outcome] += 1
            click.echo(f"[{n}/{len(jobs)}] {outcome}: {path.name if path else dl.filename(j['book'], j['fmt'])}"
                       f" ({detail})", err=outcome == "failed")
    finally:
        for c in clients.values():
            c.close()
    click.echo(f"done: {counts['ok']} downloaded, {counts['skipped']} skipped, {counts['failed']} failed")
    sys.exit(1 if counts["failed"] else 0)
