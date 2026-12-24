"""What the shell can complete from the catalog.

Each completer is the ``shell_complete`` of a parameter in cli.py.  They run
while a command line is being typed, so they never create or migrate the
catalog, and whatever goes wrong they say nothing.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from functools import wraps
from pathlib import Path

import click
from click.shell_completion import CompletionItem

from . import query as q

LIMIT = 200  # of what may be many thousands


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open the catalog without leaving any trace, unlike db.connect()."""
    path = path.expanduser().resolve()
    # Even a reader creates the -wal and -shm files of a WAL database, unless it is
    # said to be immutable.  With no -wal file, nobody is writing.
    immutable = "" if Path(f"{path}-wal").exists() else "&immutable=1"
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro{immutable}", uri=True, timeout=0.2)
    db.row_factory = sqlite3.Row
    return db


def _unsplit(words) -> list[str]:
    """Rejoin words that bash split at colons (host:port, field:value, field:=value)."""
    return re.sub(r" (:=?)(?: |$)", r"\1", " ".join(words)).split(" ")


def completer(find):
    """Make a ``shell_complete`` of find(db, ctx, typed), which yields (value, help) pairs."""

    @wraps(find)
    def shell_complete(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
        many = param.nargs == -1 or getattr(param, "multiple", False)
        given, typed = (ctx.params.get(param.name) or ()) if many else (), incomplete
        if param.nargs == -1:
            *given, typed = _unsplit([*given, incomplete])
        # bash replaces only what follows the colon
        cut = len(typed) if incomplete in (":", ":=") else len(typed) - len(incomplete)
        try:
            with closing(open_readonly(ctx.find_root().params["db_path"])) as db:
                found = dict(find(db, ctx, typed))
        except Exception:  # a traceback would garble the command line being typed
            return []
        return [CompletionItem(v[cut:], help=h) for v, h in found.items()
                if v.startswith(typed) and v not in given and not re.search(r"\s", v)]

    return shell_complete


def _sites(db):
    for name, url, status in db.execute("SELECT name, url, status FROM site ORDER BY name"):
        if not re.search(r":.*@", name):  # a default name can hold the URL's user:password
            yield name, f"{status} {re.sub('//.*@', '//', url)}"


def _libraries(db, ctx):
    """Libraries, of the sites already given if any."""
    from .cli import resolve_sites

    if "site" in ctx.params:  # an option
        refs = [ctx.params["site"]] if ctx.params["site"] else []
    else:  # click leaves arguments in ctx.args when an option still lacks its value
        refs = _unsplit(ctx.params.get("sites") or ctx.args)
    try:
        ids = {s["id"] for s in resolve_sites(db, [r for r in refs if r])}
    except click.ClickException:  # unknown or ambiguous
        ids = None
    for site_id, key, name in db.execute("SELECT site_id, key, name FROM library ORDER BY key"):
        if ids is None or site_id in ids:
            yield key, " ".join((name or "").split()) or None


def _formats(db):
    # a sample, as reading all of a big catalog is slow
    return [(r[0], None) for r in db.execute(
        "SELECT DISTINCT fmt FROM (SELECT fmt FROM book_format LIMIT 100000) WHERE fmt != '' ORDER BY fmt")]


@completer
def complete_site(db, ctx, typed):
    return _sites(db)


@completer
def complete_library(db, ctx, typed):
    return _libraries(db, ctx)


@completer
def complete_format(db, ctx, typed):
    return _formats(db)


@completer
def complete_book(db, ctx, typed):
    """Ids starting with the digits typed, with titles."""
    top = db.execute("SELECT MAX(id) FROM book").fetchone()[0] or 0
    if not typed:
        ranges = [(1, top)]
    elif not re.fullmatch("[1-9][0-9]*", typed):
        return
    else:
        ranges = [(int(typed) * 10**k, (int(typed) + 1) * 10**k - 1) for k in range(len(str(top)))]
    left = LIMIT
    for low, high in ranges:  # rather than LIKE, which would read the whole table
        for book_id, title in db.execute(
                "SELECT id, title FROM book WHERE id BETWEEN ? AND ? ORDER BY id LIMIT ?", (low, high, left)):
            left -= 1
            yield str(book_id), " ".join(title.split())[:60]


@completer
def complete_query(db, ctx, typed):
    """A field name, or the value of a field that has few or one-word values."""
    neg, field, exact, value = re.fullmatch(r"(~?)(?:(\w+):(=?))?(.*)", typed).groups()
    if field is None:
        return [(f"{neg}{f}:", None) for f in dict.fromkeys(q.FIELDS.values()) if f != "ident"]
    kind = q.FIELDS.get(field.lower())
    if kind == "site":
        found = _sites(db)
    elif kind == "library":
        found = _libraries(db, ctx)
    elif kind == "format":
        found = _formats(db)
    elif kind == "lang":
        found = [(r[0], None) for r in db.execute("SELECT code FROM language ORDER BY code")]
    elif kind == "tag":
        found = [(r[0], None) for r in db.execute(
            "SELECT name FROM tag WHERE substr(name, 1, ?) = ? AND name NOT GLOB '*[ ,]*'"
            " ORDER BY name LIMIT ?", (len(value), value, LIMIT))]
    else:
        found = []
    return [(f"{neg}{field}:{exact}{v}", h) for v, h in found]
