"""Minimal fake Calibre content server for tests."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def make_book(i, title, authors, uuid=None, tags=(), fmts=("epub",), series=None, isbn=None):
    return {
        "application_id": i, "uuid": uuid or f"uuid-{i}", "title": title, "title_sort": title,
        "authors": list(authors), "author_sort_map": {a: a.split()[-1] for a in authors},
        "tags": list(tags), "languages": ["eng"], "publisher": "Pub", "series": series,
        "series_index": 1.0 if series else None, "rating": 0.0, "pages": 10,
        "identifiers": {"isbn": isbn} if isbn else {}, "comments": "<p>hi</p>",
        "timestamp": "2026-01-01T00:00:00+00:00", "pubdate": "2001-01-01T00:00:00+00:00",
        "last_modified": "2026-01-02T00:00:00+00:00",
        "formats": list(fmts),
        "format_metadata": {f: {"path": f"/x/{i}.{f}", "size": 100, "mtime": "2026-01-01T00:00:00+00:00"}
                            for f in fmts},
        "user_metadata": {"#read": {"label": "read", "name": "Read", "datatype": "bool",
                                    "is_multiple": None, "#value#": True, "display": {}}},
    }


class FakeCalibre:
    def __init__(self, libraries: dict[str, list[dict]], tls: tuple[str, str] | None = None):
        self.libraries = libraries
        self.fail_books_after = None  # number of /ajax/books calls before 500s begin
        self.books_calls = 0
        self.no_download = False
        self.latency = 0.0  # seconds of artificial delay per request
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Server", "calibre 9.9.9")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if outer.latency:
                    time.sleep(outer.latency)
                u = urlsplit(self.path)
                qs = {k: v[0] for k, v in parse_qs(u.query).items()}
                p = u.path.strip("/").split("/")
                if p[:2] == ["ajax", "library-info"]:
                    return self.send(200, {"library_map": {k: k for k in outer.libraries},
                                           "default_library": next(iter(outer.libraries))})
                if p[:2] == ["ajax", "search"]:
                    books = outer.libraries[p[2]]
                    num, off = int(qs.get("num", 100)), int(qs.get("offset", 0))
                    ids = [b["application_id"] for b in books][off:off + num]
                    return self.send(200, {"total_num": len(books), "book_ids": ids})
                if p[:2] == ["ajax", "books"]:
                    outer.books_calls += 1
                    if outer.fail_books_after is not None and outer.books_calls > outer.fail_books_after:
                        return self.send(503, {"err": "busy"})
                    want = {int(x) for x in qs["ids"].split(",")}
                    return self.send(200, {str(b["application_id"]): b
                                           for b in outer.libraries[p[2]] if b["application_id"] in want})
                if p[:2] == ["ajax", "categories"]:
                    lib = p[2]
                    return self.send(200, [
                        {"name": "Authors", "is_category": True, "url": f"/ajax/category/{b'authors'.hex()}/{lib}"},
                        {"name": "All books", "is_category": False, "url": f"/ajax/category/{b'allbooks'.hex()}/{lib}"}])
                if p[:2] == ["ajax", "category"]:
                    return self.send(200, {"total_num": 7})
                if p[0] == "get":
                    if outer.no_download:
                        return self.send(404, b"no", "text/plain")
                    return self.send(200, f"BOOK {p[1]} {p[2]} {p[3]}".encode(), "application/octet-stream")
                self.send(404, {"err": "nope"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        scheme = "http"
        if tls:
            import ssl
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(*tls)
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
            scheme = "https"
        self.url = f"{scheme}://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class OddServer:
    """Misbehaving servers: mode is 'html' (200 non-JSON), 'drip' (endless slow body),
    'hang' (accepts the connection, never answers) or 'huge' (endless fast body)."""

    def __init__(self, mode):
        import socket
        self.mode = mode
        self.stopping = False
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.conns = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stopping:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        import time
        try:
            if self.mode == "hang":
                time.sleep(60)
                return
            c.recv(4096)
            if self.mode == "html":
                body = b"<html>hello</html>"
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\n\r\n%s"
                          % (len(body), body))
                return
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")
            while not self.stopping:
                c.sendall(b" " * (1 << 16 if self.mode == "huge" else 1))
                if self.mode == "drip":
                    time.sleep(0.2)
        except OSError:
            pass
        finally:
            c.close()

    def stop(self):
        self.stopping = True
        self.sock.close()
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass
