import pytest
from click.shell_completion import ShellComplete

from calibreslurp import db as dbm
from calibreslurp.cli import main
from fakeserver import make_book


def complete(*args, incomplete=""):
    items = ShellComplete(main, {}, "calibreslurp", "").get_completions(list(map(str, args)), incomplete)
    return {i.value: i.help for i in items}


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    monkeypatch.setenv("CALIBRESLURP_DB", str(path))
    db = dbm.connect(path)
    for name, url, libs in (("alpha", "http://alpha", {"fic": "Fiction\nshelf", "sci": "sci"}),
                            ("h:80", "http://h:80", {"main": None}),
                            ("h:81", "http://me:secret@h:81", {}),
                            ("me:secret@h", "http://me:secret@h", {}),
                            ("two words", "http://two", {})):
        site = dbm.add_site(db, name, url)
        ids = dbm.sync_libraries(db, site, {"library_map": libs})
        if name == "alpha":
            scrape = db.execute("INSERT INTO scrape (site_id, started_at) VALUES (?, '')", (site,)).lastrowid
            for n in range(1, 13):
                dbm.upsert_book(db, site_id=site, library_id=ids["fic"], scrape_id=scrape, remote_id=n,
                                meta=make_book(n, f"Book\n{n}", ["Ann Author"], uuid=f"u{n}",
                                               tags=["horror", "hot air", "Epic"], fmts=("epub", "pdf")))
    db.commit()
    db.close()
    return path


def test_sites(catalog):
    everything = complete("slurp")
    assert everything == {"alpha": "up http://alpha", "h:80": "up http://h:80", "h:81": "up http://h:81"}
    assert complete("info") == complete("scrapes") == complete("search", "-s") == everything
    assert list(complete("check", "alpha")) == ["h:80", "h:81"]
    assert list(complete("remove", incomplete="al")) == ["alpha"]


def test_words_split_at_colons_by_bash(catalog):
    assert list(complete("slurp", "h", incomplete=":")) == ["80", "81"]
    assert list(complete("slurp", "h", ":", "80", "h", ":", incomplete="8")) == ["81"]
    assert list(complete("search", "x", "format", ":", incomplete="e")) == ["epub"]
    assert list(complete("search", "format", incomplete=":=")) == ["epub", "pdf"]


def test_libraries(catalog):
    assert complete("search", "-L") == {"fic": "Fiction shelf", "main": None, "sci": "sci"}
    assert list(complete("search", "-s", "alpha", "-L")) == ["fic", "sci"]
    assert list(complete("slurp", "h", ":", "80", "-L")) == ["main"]
    assert list(complete("slurp", "alpha", "-L", "fic", "-L")) == ["sci"]
    assert list(complete("search", "-s", "nowhere", "-L", incomplete="m")) == ["main"]


def test_formats(catalog):
    assert list(complete("download", "-f")) == ["epub", "pdf"]
    assert list(complete("download", "-f", "pdf", "-f")) == ["epub"]


def test_books(catalog):
    assert complete("show", incomplete="1") == {"1": "Book 1", "10": "Book 10", "11": "Book 11", "12": "Book 12"}
    assert len(complete("show")) == 12
    assert complete("show", incomplete="x") == complete("show", incomplete="0") == {}


def test_query(catalog):
    assert list(complete("search", incomplete="ti")) == ["title:"]
    assert list(complete("download", incomplete="~ta")) == ["~tag:"]
    assert list(complete("search", incomplete="format:e")) == ["format:epub"]
    assert list(complete("search", incomplete="~tags:=h")) == ["~tags:=horror"]
    assert list(complete("search", incomplete="library:s")) == ["library:sci"]
    assert complete("search", incomplete="author:A") == complete("search", incomplete="nosuch:A") == {}


def test_leaves_no_trace(catalog):
    before = {p.name for p in catalog.parent.iterdir()}
    assert complete("slurp")
    assert {p.name for p in catalog.parent.iterdir()} == before == {"t.db"}


def test_sees_what_a_writer_has_committed(catalog):
    db = dbm.connect(catalog)
    dbm.add_site(db, "new", "http://new")
    assert "new" in complete("slurp")
    db.close()


def test_missing_or_broken(tmp_path, monkeypatch, capfd):
    monkeypatch.delenv("CALIBRESLURP_DB", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "conf"))
    assert complete("slurp") == complete("show") == complete("search", "-L") == {}
    assert list(tmp_path.iterdir()) == []
    bad = tmp_path / "bad.db"
    bad.write_text("not a database, " * 100)
    assert complete("--db", bad, "slurp") == {}
    bad.write_bytes(b"")  # which db.connect() would fill
    assert complete("--db", bad, "slurp") == {}
    assert bad.stat().st_size == 0
    assert capfd.readouterr() == ("", "")
