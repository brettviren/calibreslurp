import json

import pytest
from click.testing import CliRunner

from calibreslurp import db as dbm
from calibreslurp.cli import main
from calibreslurp.client import normalize_url
from fakeserver import FakeCalibre, make_book


@pytest.fixture
def run(tmp_path):
    dbfile = tmp_path / "t.db"

    def _run(*args, code=0):
        r = CliRunner().invoke(main, ["--db", str(dbfile), *map(str, args)])
        assert r.exit_code == code, r.output
        return r.output

    _run.db = lambda: dbm.connect(dbfile)
    _run.tmp = tmp_path
    return _run


@pytest.fixture
def servers():
    shared = make_book(1, "Shared Book", ["Ann Author"], uuid="shared", isbn="123", fmts=("epub", "pdf"))
    a = FakeCalibre({
        "lib1": [dict(shared), make_book(2, "Only A", ["Bob Writer"], tags=["horror"], series="Saga")],
        "lib2": [make_book(1, "In Lib Two", ["Cy Third"])],
    })
    b = FakeCalibre({"main": [dict(shared, application_id=77), make_book(5, "Only B", ["Ann Author"])]})
    yield a, b
    a.stop()
    b.stop()


def test_normalize_url():
    assert normalize_url("Example.com:8080/") == "http://example.com:8080"
    assert normalize_url("http://h/calibre/mobile") == "http://h/calibre"


def test_add_slurp_search_dedupe(run, servers):
    a, b = servers
    run("add", a.url, "--name", "A")
    run("add", b.url, "--name", "B")
    run("add", b.url, "--name", "B2", code=1)  # duplicate URL
    run("slurp")
    db = run.db()
    # 4 distinct books, 5 locations: the shared uuid appears at A/lib1 and B
    assert db.execute("SELECT COUNT(*) FROM book").fetchone()[0] == 4
    assert db.execute("SELECT COUNT(*) FROM book_location").fetchone()[0] == 5
    shared = db.execute("SELECT id FROM book WHERE uuid='shared'").fetchone()[0]
    sites = {r[0] for r in db.execute(
        "SELECT s.name FROM book_location bl JOIN site s ON s.id=bl.site_id WHERE book_id=?", (shared,))}
    assert sites == {"A", "B"}
    # structure
    assert db.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 3
    assert db.execute("SELECT item_count FROM category WHERE key='authors' LIMIT 1").fetchone()[0] == 7
    assert db.execute("SELECT datatype FROM custom_column WHERE key='#read' LIMIT 1").fetchone()[0] == "bool"

    assert run("search", "--count") .strip() == "4"
    assert run("search", "author:ann", "--count").strip() == "2"
    assert run("search", "ann", "-s", "B", "--count").strip() == "2"
    assert run("search", "ann", "-s", "A", "--count").strip() == "1"
    assert run("search", "~tag:horror", "--count").strip() == "3"
    assert run("search", "isbn:123", "--count").strip() == "1"
    assert run("search", "format:pdf", "-s", "B", "--count").strip() == "1"
    assert run("search", 'title:="only a"', "--count").strip() == "1"
    assert run("search", "-L", "lib2", "--count").strip() == "1"
    recs = json.loads(run("search", "isbn:123", "--json"))
    assert len(recs[0]["locations"]) == 2
    assert "Shared Book" in run("show", shared)
    assert "A" in run("sites") and "B" in run("sites")


def test_last_seen_updates_on_rescrape(run, servers):
    a, _ = servers
    run("add", a.url, "--name", "A")
    run("slurp", "A")
    db = run.db()
    db.execute("UPDATE book_location SET last_seen='2000-01-01T00:00:00Z'")
    db.commit()
    run("slurp", "A", "--fresh")
    assert db.execute("SELECT MIN(last_seen) FROM book_location").fetchone()[0] > "2020"
    assert db.execute("SELECT COUNT(*) FROM book").fetchone()[0] == 3


def test_resume_after_server_failure(run, servers):
    a, _ = servers
    run("add", a.url, "--name", "A")
    a.fail_books_after = 1
    run("slurp", "A", "--batch", "1", code=1)
    db = run.db()
    s = db.execute("SELECT * FROM scrape").fetchall()
    assert [(r["status"], r["resumable"]) for r in s] == [("interrupted", 1)]
    done = db.execute("SELECT COUNT(*) FROM book_location").fetchone()[0]
    assert 0 < done < 3
    a.fail_books_after = None
    run("slurp", "A", "--batch", "1")
    s = db.execute("SELECT * FROM scrape").fetchall()
    assert len(s) == 1 and s[0]["status"] == "completed" and s[0]["resumed"] == 1
    assert s[0]["finished_at"]
    assert db.execute("SELECT COUNT(*) FROM book_location").fetchone()[0] == 3


def test_check_down(run, servers):
    a, b = servers
    run("add", a.url, "--name", "A")
    run("add", b.url, "--name", "B")
    b.stop()
    out = run("check", code=1)
    assert "A: up" in out and "B: DOWN" in out
    statuses = {r["name"]: r["status"] for r in run.db().execute("SELECT * FROM site")}
    assert statuses == {"A": "up", "B": "down"}


def test_download_with_fallback(run, servers):
    a, b = servers
    run("add", a.url, "--name", "A")
    run("add", b.url, "--name", "B")
    run("slurp")
    a.no_download = True  # A 404s, so the shared book must come from B
    dest = run.tmp / "out"
    out = run("download", "isbn:123", "-d", dest, "-y")
    assert "1 downloaded" in out
    (f,) = dest.glob("*.epub")
    assert f.read_text() == "BOOK epub 77 main"
    assert not list(dest.glob("*.part"))
    assert "skipped" in run("download", "isbn:123", "-d", dest, "-y")
    run("download", "isbn:123", "-d", dest, "--all-formats", "-y")
    assert len(list(dest.iterdir())) == 2  # epub + pdf
    assert "Only A" in run("download", "only a", "--dry-run")
    a.no_download = True
    run("download", "title:only", "-s", "A", "-d", dest, "-y", code=1)


def test_remove(run, servers):
    a, b = servers
    run("add", a.url, "--name", "A")
    run("add", b.url, "--name", "B")
    run("slurp")
    run("remove", "B", "--yes")
    assert run("search", "--count").strip() == "3"
    assert run("search", "isbn:123", "--count").strip() == "1"


def test_show_url(run, servers):
    a, b = servers
    run("add", a.url, "--name", "A")
    run("add", b.url, "--name", "B")
    run("slurp")
    db = run.db()
    shared = db.execute("SELECT id FROM book WHERE uuid='shared'").fetchone()[0]
    only_a = db.execute("SELECT id FROM book WHERE title='Only A'").fetchone()[0]
    out = run("show", shared, "--url").splitlines()
    # one line per location, nothing but URLs; the remote ids differ per site (1 on A, 77 on B)
    assert sorted(out) == sorted([
        f"{a.url}/#book_id=1&library_id=lib1&panel=book_details",
        f"{b.url}/#book_id=77&library_id=main&panel=book_details",
    ])
    assert run("show", only_a, "--url").strip() == f"{a.url}/#book_id=2&library_id=lib1&panel=book_details"
    assert "Shared Book" in run("show", shared)  # default summary unchanged
    run("show", 99999, "--url", code=1)


def test_book_page_url_quoting():
    from calibreslurp.client import book_page_url
    assert book_page_url("http://h/calibre/", "My Lib&x", 5) == \
        "http://h/calibre/#book_id=5&library_id=My%20Lib%26x&panel=book_details"


def test_completions_command(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    monkeypatch.delenv("CALIBRESLURP_DB", raising=False)
    # Generating completions must not open the catalog, even a broken one.
    bad = tmp_path / "bad.db"
    bad.write_text("not a database")
    invoke = CliRunner().invoke

    res = invoke(main, ["--db", str(bad), "completions", "-s", "bash"])
    assert res.exit_code == 0, res.output
    assert "_CALIBRESLURP_COMPLETE=bash_complete" in res.output

    out = tmp_path / "x" / "_calibreslurp"
    assert invoke(main, ["completions", "-s", "zsh", "-o", str(out)]).exit_code == 0
    assert out.read_text().startswith("#compdef calibreslurp")
    res = invoke(main, ["completions", "-s", "zsh", "-o", str(out)])
    assert res.exit_code != 0 and "--force" in res.output
    assert invoke(main, ["completions", "-s", "zsh", "-o", str(out), "-f"]).exit_code == 0

    res = invoke(main, ["completions", "-s", "fish", "-i"])
    path = tmp_path / "conf" / "fish" / "completions" / "calibreslurp.fish"
    assert res.exit_code == 0 and res.output.strip() == str(path)
    assert "fish_complete" in path.read_text()

    res = invoke(main, ["completions", "-s", "bash", "-i"])
    assert res.output.strip() == str(tmp_path / "data" / "bash-completion" / "completions" / "calibreslurp")
    assert invoke(main, ["completions", "-s", "zsh", "-i"]).exit_code != 0
    assert invoke(main, ["completions", "-s", "bash", "-i", "-o", str(out)]).exit_code != 0
    assert not (tmp_path / "conf" / "calibreslurp").exists()
