"""Thin client for the JSON API behind Calibre's JavaScript content server UI.

The browser UI at ``/`` is a JS app; everything it shows comes from
``/ajax/*`` endpoints which we use directly, so no JS execution or HTML
scraping is needed.
"""

from __future__ import annotations

import json
import ssl
import time
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

USER_AGENT = "calibreslurp/0.1 (+https://github.com/brettviren/calibreslurp)"


class ClientError(Exception):
    """kind (when set): timeout, unreachable, http, auth, not-calibre, error."""

    def __init__(self, msg: str, status: int | None = None, kind: str | None = None):
        super().__init__(msg)
        self.status = status
        self.kind = kind


def normalize_url(url: str) -> str:
    """Canonical base URL: scheme added, no query/fragment, no trailing slash."""
    url = url.strip()
    if "://" not in url:
        url = "http://" + url
    try:
        p = urlsplit(url)
        p.port  # raises ValueError for a non-numeric / out of range port
    except ValueError:
        raise ValueError(f"bad URL: {url!r}") from None
    if not p.hostname or p.scheme.lower() not in ("http", "https"):
        raise ValueError(f"bad URL (need http[s]://host[:port]): {url!r}")
    path = p.path.rstrip("/")
    # a user pasting the UI link may leave /mobile or /#... on the end
    for suffix in ("/mobile", "/index.html"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, "", ""))


def default_name(url: str) -> str:
    return urlsplit(url).netloc


def book_page_url(base_url: str, library: str, book_id: int) -> str:
    """URL of a book's details page in the Calibre web UI.

    The UI routes on the URL fragment (keys sorted, as its own encode_query does):
    ``<base>/#book_id=N&library_id=LIB&panel=book_details``.
    """
    # encodeURIComponent plus the few characters the UI leaves unescaped
    lib = quote(library, safe="/@[]^:!*'()")
    return f"{base_url.rstrip('/')}/#book_id={book_id}&library_id={lib}&panel=book_details"


def category_key(url: str) -> str:
    """Decode '/ajax/category/<hex>/<lib>' to the plain category key."""
    parts = url.split("?")[0].split("/")
    try:
        return bytes.fromhex(parts[parts.index("category") + 1]).decode()
    except (ValueError, IndexError, UnicodeDecodeError):
        return url


def _causes(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _is_cert_error(exc: BaseException) -> bool:
    return any(isinstance(e, ssl.SSLCertVerificationError) for e in _causes(exc))


def _cert_reason(exc: BaseException) -> str:
    for e in _causes(exc):
        if isinstance(e, ssl.SSLCertVerificationError):
            return e.verify_message or str(e)
    return "unknown"


class CalibreClient:
    def __init__(self, base_url: str, *, timeout: float = 30.0, retries: int = 3,
                 delay: float = 0.0, verify: bool = True):
        self.base_url = normalize_url(base_url)
        self.retries = retries
        self.delay = delay
        self.server: str | None = None  # Server: header, e.g. "calibre 9.8.0"
        self._http = httpx.Client(
            timeout=timeout, follow_redirects=True, verify=verify,
            headers={"User-Agent": USER_AGENT})

    def close(self):
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @property
    def version(self) -> str | None:
        s = self.server or ""
        return s.removeprefix("calibre ").strip() if s.startswith("calibre") else (s or None)

    def url(self, path: str) -> str:
        return self.base_url + path

    # ------------------------------------------------------------ transport

    def _request(self, path: str, params: dict | None = None) -> httpx.Response:
        last: Exception | None = None
        for attempt in range(self.retries):
            if self.delay:
                time.sleep(self.delay)
            try:
                r = self._http.get(self.url(path), params=params)
            except httpx.HTTPError as e:
                last = ClientError(f"{type(e).__name__}: {e}")
            else:
                self.server = r.headers.get("server", self.server)
                if r.status_code < 400:
                    return r
                last = ClientError(f"HTTP {r.status_code} for {path}", r.status_code)
                if r.status_code < 500:
                    break  # client errors will not get better by retrying
            time.sleep(min(2 ** attempt, 8))
        assert last is not None
        raise last

    def get_json(self, path: str, **params):
        params = {k: v for k, v in params.items() if v is not None}
        r = self._request(path, params)
        try:
            return r.json()
        except ValueError:
            raise ClientError(f"non-JSON response for {path}: not a Calibre content server?")

    def probe(self, total_timeout: float, max_bytes: int = 1 << 20) -> dict:
        """Fetch /ajax/library-info defensively and return it.

        Bounded in wall-clock time (not just per-read, so a server that drips
        bytes forever is cut off) and in size.  Raises ClientError with a
        ``kind`` saying what was wrong.
        """
        start = time.monotonic()
        path = "/ajax/library-info"
        try:
            with self._http.stream("GET", self.url(path),
                                   timeout=httpx.Timeout(total_timeout)) as r:
                self.server = r.headers.get("server", self.server)
                if r.status_code in (401, 403):
                    raise ClientError(f"HTTP {r.status_code}: authentication required",
                                      r.status_code, "auth")
                if r.status_code >= 400:
                    raise ClientError(f"HTTP {r.status_code}: not a Calibre content server",
                                      r.status_code, "not-calibre" if r.status_code == 404 else "http")
                buf = bytearray()
                # no chunk size: a sized iter_bytes() waits to fill the chunk, which
                # would let a byte-at-a-time server starve the deadline check below
                for chunk in r.iter_bytes():
                    buf += chunk
                    if len(buf) > max_bytes:
                        raise ClientError("response too large: not a Calibre content server",
                                          kind="not-calibre")
                    if time.monotonic() - start > total_timeout:
                        raise ClientError(f"no complete response within {total_timeout:g}s",
                                          kind="timeout")
        except httpx.TimeoutException:
            raise ClientError(f"timed out after {total_timeout:g}s", kind="timeout") from None
        except httpx.ConnectError as e:
            if _is_cert_error(e):
                raise ClientError(
                    f"TLS certificate verification failed ({_cert_reason(e)}); "
                    "use --no-check-certificate to accept it", kind="tls") from None
            raise ClientError(f"cannot connect: {e}", kind="unreachable") from None
        except httpx.HTTPError as e:
            raise ClientError(f"{type(e).__name__}: {e}", kind="error") from None
        try:
            info = json.loads(bytes(buf))
        except ValueError:
            info = None
        if not isinstance(info, dict) or not isinstance(info.get("library_map"), dict):
            raise ClientError("not a Calibre content server (no library-info JSON)",
                              kind="not-calibre")
        return info

    # ------------------------------------------------------------ API

    def library_info(self) -> dict:
        info = self.get_json("/ajax/library-info")
        if not isinstance(info, dict) or "library_map" not in info:
            raise ClientError("unexpected library-info response: not a Calibre content server?")
        return info

    def search_ids(self, lib: str, query: str | None = None, page: int = 1000) -> list[int]:
        """All book ids in a library (optionally matching a Calibre search)."""
        ids: list[int] = []
        total = None
        while total is None or len(ids) < total:
            d = self.get_json(f"/ajax/search/{quote(lib, safe='')}", query=query or None,
                              num=page, offset=len(ids), sort="timestamp", sort_order="asc")
            total = d.get("total_num", 0)
            got = d.get("book_ids") or []
            if not got:
                break
            ids.extend(got)
        return ids

    def total_books(self, lib: str) -> int:
        return self.get_json(f"/ajax/search/{quote(lib, safe='')}", num=0).get("total_num", 0)

    def books(self, lib: str, ids: list[int]) -> dict[int, dict]:
        """Metadata for several books in one request; unknown ids are omitted."""
        d = self.get_json(f"/ajax/books/{quote(lib, safe='')}",
                          ids=",".join(map(str, ids)), category_urls="false")
        return {int(k): v for k, v in d.items() if v}

    def book(self, lib: str, book_id: int) -> dict | None:
        try:
            return self.get_json(f"/ajax/book/{book_id}/{quote(lib, safe='')}")
        except ClientError as e:
            if e.status == 404:
                return None
            raise

    def categories(self, lib: str, count_items: bool = True) -> list[dict]:
        """Browse categories of a library, normalised for db.sync_categories."""
        out = []
        for c in self.get_json(f"/ajax/categories/{quote(lib, safe='')}"):
            entry = {
                "key": category_key(c["url"]),
                "name": c["name"],
                "is_category": bool(c.get("is_category")),
                "url": c["url"],
                "item_count": None,
            }
            if count_items and entry["is_category"]:
                try:
                    entry["item_count"] = self.get_json(c["url"], num=0).get("total_num")
                except ClientError:
                    pass
            out.append(entry)
        return out

    def format_path(self, fmt: str, book_id: int, lib: str) -> str:
        return f"/get/{quote(fmt, safe='')}/{book_id}/{quote(lib, safe='')}"

    def download(self, path: str, dest: Path, progress=None) -> int:
        """Stream a file to dest (via dest.part). Returns bytes written."""
        part = dest.with_name(dest.name + ".part")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._http.stream("GET", self.url(path)) as r:
                self.server = r.headers.get("server", self.server)
                if r.status_code >= 400:
                    raise ClientError(f"HTTP {r.status_code} for {path}", r.status_code)
                n = 0
                with open(part, "wb") as f:
                    for chunk in r.iter_bytes(65536):
                        f.write(chunk)
                        n += len(chunk)
                        if progress:
                            progress(n)
            part.replace(dest)
            return n
        except httpx.HTTPError as e:
            raise ClientError(f"{type(e).__name__}: {e}")
        finally:
            part.unlink(missing_ok=True)
