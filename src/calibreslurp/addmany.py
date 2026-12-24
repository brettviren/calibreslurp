"""Probe many candidate server URLs in parallel, defensively.

Servers found in the wild hang, time out, speak something other than HTTP, or
are not Calibre at all.  Each probe runs in its own daemon thread under a hard
deadline; a thread that outlives it (e.g. stuck in a DNS lookup that cannot be
interrupted) is abandoned rather than allowed to stall the batch or block exit.
Only the calling thread touches the database.
"""

from __future__ import annotations

import queue
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from functools import partial
from typing import Callable, Iterable, Iterator

from .client import CalibreClient, ClientError, normalize_url


@dataclass
class Probe:
    url: str
    ok: bool
    info: dict | None = None
    version: str | None = None
    error: str | None = None
    kind: str | None = None


def probe(url: str, timeout: float, insecure: bool = False) -> Probe:
    """Check that url is a live Calibre content server."""
    try:
        with CalibreClient(url, timeout=timeout, retries=1, verify=not insecure) as c:
            info = c.probe(timeout)
            return Probe(url, True, info=info, version=c.version)
    except ClientError as e:
        return Probe(url, False, error=str(e), kind=e.kind or "error")
    except Exception as e:  # never let one odd server kill the batch
        return Probe(url, False, error=f"{type(e).__name__}: {e}", kind="error")


def parse_url_list(text: str) -> tuple[list[str], list[tuple[int, str, str]], int]:
    """Parse one-URL-per-line text.

    Blank lines and ``#`` comments (whole-line or trailing) are ignored; a
    line holding anything but one URL is reported as bad.  Returns
    (unique normalized urls in order, [(lineno, raw, error)] for bad lines,
    number of duplicate lines dropped).
    """
    urls, bad, seen, dups = [], [], set(), 0
    for n, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        if not line:
            continue
        if len(line.split()) > 1:
            bad.append((n, line, f"expected a single URL per line: {line!r}"))
            continue
        raw = line.strip("<>\"'")
        try:
            url = normalize_url(raw)
        except ValueError as e:
            bad.append((n, raw, str(e)))
            continue
        if url in seen:
            dups += 1
            continue
        seen.add(url)
        urls.append(url)
    return urls, bad, dups


def run_probes(urls: Iterable[str], *, jobs: int, timeout: float,
               probe_fn: Callable[[str, float], Probe] | None = None,
               insecure: bool = False,
               hard_timeout: float | None = None) -> Iterator[Probe]:
    """Probe urls with up to ``jobs`` in flight; yield results as they finish.

    A probe still running after ``hard_timeout`` seconds (default timeout+15)
    is abandoned and reported as a timeout.
    """
    probe_fn = probe_fn or partial(probe, insecure=insecure)
    hard = hard_timeout if hard_timeout is not None else timeout + 15
    pending = deque(urls)
    running: dict[str, float] = {}
    results: queue.Queue[Probe] = queue.Queue()

    def work(url):
        results.put(probe_fn(url, timeout))

    while pending or running:
        while pending and len(running) < jobs:
            url = pending.popleft()
            running[url] = time.monotonic()
            threading.Thread(target=work, args=(url,), daemon=True).start()
        try:
            res = results.get(timeout=0.1)
        except queue.Empty:
            res = None
        if res is not None:
            if running.pop(res.url, None) is not None:  # else: a late result from an abandoned probe
                yield res
        now = time.monotonic()
        for url, t0 in list(running.items()):
            if now - t0 > hard:
                del running[url]
                yield Probe(url, False, kind="timeout",
                            error=f"no response within {hard:g}s (abandoned)")
