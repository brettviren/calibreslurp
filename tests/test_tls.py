import shutil
import subprocess

import pytest
from click.testing import CliRunner

from calibreslurp import db as dbm
from calibreslurp.cli import main
from fakeserver import FakeCalibre, make_book

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    d = tmp_path_factory.mktemp("cert")
    key, crt = d / "k.pem", d / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                    "-out", crt, "-days", "2", "-subj", "/CN=not-localhost"],
                   check=True, capture_output=True)
    return str(crt), str(key)


@pytest.fixture
def tls_server(cert):
    s = FakeCalibre({"lib": [make_book(1, "Secret", ["A B"], isbn="42")]}, tls=cert)
    yield s
    s.stop()


@pytest.fixture
def run(tmp_path):
    dbfile = tmp_path / "t.db"

    def _run(*args, code=0, input=None):
        r = CliRunner().invoke(main, ["--db", str(dbfile), *map(str, args)], input=input)
        assert r.exit_code == code, r.output
        return r.output

    _run.db = lambda: dbm.connect(dbfile)
    _run.tmp = tmp_path
    return _run


def test_bad_cert_rejected_by_default(run, tls_server):
    out = run("add", tls_server.url, code=1)
    assert "certificate verification failed" in out and "--no-check-certificate" in out
    assert run.db().execute("SELECT COUNT(*) FROM site").fetchone()[0] == 0


def test_no_check_certificate_is_remembered_for_everything(run, tls_server):
    out = run("add", tls_server.url, "--no-check-certificate", "--name", "t")
    assert "added t" in out
    assert run.db().execute("SELECT insecure FROM site").fetchone()[0] == 1
    assert "TLS certificate verification disabled" in run("info", "t")
    # later commands must work with no flag of their own
    assert "t: up" in run("check")
    assert "completed: 1 books seen" in run("slurp")
    dest = run.tmp / "dl"
    assert "1 downloaded" in run("download", "isbn:42", "-d", dest, "-y")
    assert next(dest.glob("*.epub")).read_text() == "BOOK epub 1 lib"


def test_from_file_flag_applies_to_all(run, tls_server):
    plain = FakeCalibre({"p": []})
    try:
        f = run.tmp / "u.txt"
        f.write_text(f"{tls_server.url}\n{plain.url}\n")
        out = run("add", "-f", f, "--timeout", "3", code=1)
        assert sum(l.startswith("added") for l in out.splitlines()) == 1 and "certificate verification failed" in out
        out = run("add", "-f", f, "--timeout", "3", "--no-check-certificate")
        assert "1 added, 1 already registered" in out
    finally:
        plain.stop()


def test_migrates_v1_database(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    # reconstruct a v1 database: current schema minus the new column
    db.executescript(dbm.SCHEMA.replace(",\n    insecure        INTEGER NOT NULL DEFAULT 0   -- 1: do not verify the server's TLS certificate", ""))
    assert "insecure" not in [r[1] for r in db.execute("PRAGMA table_info(site)")]
    db.execute("INSERT INTO site (name, url, added_at) VALUES ('old','http://old',  '2026-01-01T00:00:00Z')")
    db.execute("PRAGMA user_version = 1")
    db.commit()
    db.close()
    db = dbm.connect(path)
    assert db.execute("PRAGMA user_version").fetchone()[0] == dbm.SCHEMA_VERSION
    assert db.execute("SELECT name, insecure FROM site").fetchone()[:] == ("old", 0)
