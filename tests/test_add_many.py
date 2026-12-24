import socket
import time

import pytest
from click.testing import CliRunner

from calibreslurp import addmany, db as dbm
from calibreslurp.cli import main
from fakeserver import FakeCalibre, OddServer, make_book


def closed_port_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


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


def test_parse_url_list():
    text = """
# a comment
host1:8080
  http://host2:8081/mobile   # trailing comment
<http://host3>
HOST1:8080/
host1:8080
ftp://nope
http://host:notaport
two words
"""
    urls, bad, dups = addmany.parse_url_list(text)
    assert urls == ["http://host1:8080", "http://host2:8081", "http://host3"]
    assert dups == 2
    assert [b[0] for b in bad] == [8, 9, 10]


def test_add_from_file_mixed(run):
    good1 = FakeCalibre({"a": [make_book(1, "One", ["X Y"])]})
    good2 = FakeCalibre({"b": [make_book(1, "Two", ["Z"])], "c": []})
    dup = FakeCalibre({"d": []})
    html, drip, hang, huge = OddServer("html"), OddServer("drip"), OddServer("hang"), OddServer("huge")
    try:
        run("add", dup.url, "--name", "already")
        f = run.tmp / "urls.txt"
        f.write_text("\n".join([
            "# servers", good1.url, good2.url, dup.url, good1.url, html.url, drip.url, hang.url,
            huge.url, closed_port_url(), "not a url at all://", "",
        ]))
        t0 = time.monotonic()
        out = run("add", "--from-file", f, "--timeout", "1.5", "-j", "4", code=1)
        elapsed = time.monotonic() - t0
        # hang/drip each cost ~1.5s but run in parallel; nothing may stall the batch
        assert elapsed < 8, (elapsed, out)
        assert "2 added, 1 already registered, 6 failed" in out, out
        assert "not-calibre" in out and "timeout" in out and "unreachable" in out
        assert "invalid" in out
        names = {r["url"] for r in run.db().execute("SELECT url FROM site")}
        assert names == {dup.url, good1.url, good2.url}
        assert run.db().execute("SELECT COUNT(*) FROM library").fetchone()[0] == 4
        # re-running is idempotent: everything good is now 'already registered'
        out = run("add", "-f", f, "--timeout", "1", code=1)
        assert "0 added, 3 already registered" in out
    finally:
        for s in (good1, good2, dup, html, drip, hang, huge):
            s.stop()


def test_add_from_stdin_and_slurp(run):
    srv = FakeCalibre({"a": [make_book(1, "One", ["X Y"]), make_book(2, "Two", ["X Y"])]})
    try:
        out = run("add", "-f", "-", "--slurp", input=srv.url + "\n")
        assert "1 added" in out and "completed: 2 books seen" in out
        assert run("search", "--count").strip() == "2"
    finally:
        srv.stop()


def test_usage_errors(run):
    run("add", code=2)
    run("add", "http://x", "-f", "-", code=2)
    f = run.tmp / "u.txt"
    f.write_text("http://x\n")
    run("add", "-f", f, "--name", "n", code=2)


def test_single_add_hang_is_bounded(run):
    hang = OddServer("hang")
    try:
        t0 = time.monotonic()
        out = run("add", hang.url, "--timeout", "1", code=1)
        assert time.monotonic() - t0 < 6
        assert "timed out" in out
        assert run.db().execute("SELECT COUNT(*) FROM site").fetchone()[0] == 0
    finally:
        hang.stop()


def test_stuck_probe_is_abandoned():
    """A probe that never returns (e.g. blocked in DNS) must not stall the batch."""
    def fake(url, timeout):
        if "stuck" in url:
            time.sleep(30)
        return addmany.Probe(url, True, info={"library_map": {}})

    t0 = time.monotonic()
    res = list(addmany.run_probes(["http://stuck", "http://ok1", "http://ok2", "http://ok3"],
                                  jobs=2, timeout=1, probe_fn=fake, hard_timeout=1))
    assert time.monotonic() - t0 < 5
    by = {r.url: r for r in res}
    assert len(res) == 4
    assert not by["http://stuck"].ok and "abandoned" in by["http://stuck"].error
    assert all(by[u].ok for u in ("http://ok1", "http://ok2", "http://ok3"))
