import os
import signal
import subprocess
import sys
import time

import pytest
from click.testing import CliRunner

from calibreslurp import db as dbm
from calibreslurp.cli import main
from fakeserver import FakeCalibre, make_book


def books(n, shared=False, tag=""):
    return [make_book(i, f"Book {i}", [f"Author {i % 7}", "Common Author"], tags=["t1", f"t{i % 5}"],
                      uuid=f"shared-{i}" if shared else f"{tag}-{i}") for i in range(1, n + 1)]


@pytest.fixture
def dbfile(tmp_path):
    return tmp_path / "t.db"


def cli(dbfile, *args, code=0):
    r = CliRunner().invoke(main, ["--db", str(dbfile), *map(str, args)])
    assert r.exit_code == code, r.output
    return r.output


def add_all(dbfile, servers):
    for i, s in enumerate(servers):
        cli(dbfile, "add", s.url, "--name", f"s{i}")


def test_parallel_is_faster_and_correct(dbfile):
    servers = [FakeCalibre({"lib": books(40, tag=f"s{i}")}) for i in range(6)]
    try:
        for s in servers:
            s.latency = 0.1
        add_all(dbfile, servers)
        t0 = time.monotonic()
        cli(dbfile, "slurp", "-j", "1", "--batch", "10")
        serial = time.monotonic() - t0
        for s in servers:
            s.books_calls = 0
        t0 = time.monotonic()
        out = cli(dbfile, "slurp", "-j", "6", "--batch", "10", "--fresh")
        parallel = time.monotonic() - t0
        assert parallel < serial / 2, (serial, parallel)
        assert "6 of 6 site(s) scraped" in out
        assert "[s3]" in out  # progress lines are attributed to their site
        db = dbm.connect(dbfile)
        assert db.execute("SELECT COUNT(*) FROM book_location").fetchone()[0] == 240
        assert db.execute("SELECT COUNT(*) FROM scrape WHERE status='completed'").fetchone()[0] == 12
    finally:
        for s in servers:
            s.stop()


def test_concurrent_scrape_of_mirrors_does_not_race(dbfile):
    """Eight servers hold the *same* 120 books; scraping them at once must not trip
    UNIQUE constraints (uuid, author, tag) or lose rows."""
    servers = [FakeCalibre({"lib": books(120, shared=True)}) for _ in range(8)]
    try:
        add_all(dbfile, servers)
        out = cli(dbfile, "slurp", "-j", "8", "--batch", "5")
        assert "8 of 8 site(s) scraped" in out, out
        db = dbm.connect(dbfile)
        assert db.execute("SELECT COUNT(*) FROM book").fetchone()[0] == 120
        assert db.execute("SELECT COUNT(*) FROM book_location").fetchone()[0] == 960
        assert db.execute("SELECT COUNT(*) FROM author").fetchone()[0] == 8
        assert db.execute("SELECT COUNT(*) FROM tag").fetchone()[0] == 5  # t0..t4
        assert db.execute("SELECT COUNT(DISTINCT book_id) FROM book_location").fetchone()[0] == 120
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        for s in servers:
            s.stop()


def test_one_bad_site_does_not_sink_the_rest(dbfile):
    good = [FakeCalibre({"lib": books(10, tag=f"g{i}")}) for i in range(3)]
    bad = FakeCalibre({"lib": books(10, tag="bad")})
    try:
        add_all(dbfile, [*good, bad])
        bad.fail_books_after = 0  # every metadata request 503s
        out = cli(dbfile, "slurp", "-j", "4", code=1)
        assert "3 of 4 site(s) scraped" in out
        db = dbm.connect(dbfile)
        st = {r["name"]: (r["status"], r["resumable"]) for r in db.execute(
            "SELECT s.name, sc.status, sc.resumable FROM scrape sc JOIN site s ON s.id=sc.site_id")}
        assert st["s3"] == ("interrupted", 1)
        assert all(st[f"s{i}"][0] == "completed" for i in range(3))
    finally:
        for s in (*good, bad):
            s.stop()


def test_sigint_in_parallel_mode_stops_cleanly_and_resumes(dbfile):
    servers = [FakeCalibre({"lib": books(120, tag=f"s{i}")}) for i in range(3)]
    try:
        for s in servers:
            s.latency = 0.15
        add_all(dbfile, servers)
        p = subprocess.Popen([sys.executable, "-m", "calibreslurp", "--db", str(dbfile), "slurp",
                              "-j", "3", "--batch", "5"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        time.sleep(3)
        p.send_signal(signal.SIGINT)
        out, err = p.communicate(timeout=30)
        assert p.returncode == 130, err
        assert "interrupting" in err
        db = dbm.connect(dbfile)
        rows = db.execute("SELECT status, resumable FROM scrape").fetchall()
        assert len(rows) == 3 and all((r[0], r[1]) == ("interrupted", 1) for r in rows), [tuple(r) for r in rows]
        partial = db.execute("SELECT COUNT(*) FROM book_location").fetchone()[0]
        assert 0 < partial < 360
        db.close()
        for s in servers:
            s.latency = 0
        out = cli(dbfile, "slurp", "-j", "3", "--batch", "5")
        assert "3 of 3 site(s) scraped" in out
        db = dbm.connect(dbfile)
        assert db.execute("SELECT COUNT(*) FROM book_location").fetchone()[0] == 360
        assert db.execute("SELECT COUNT(*) FROM scrape").fetchone()[0] == 3  # resumed, not restarted
        assert db.execute("SELECT SUM(resumed) FROM scrape").fetchone()[0] == 3
    finally:
        for s in servers:
            s.stop()
