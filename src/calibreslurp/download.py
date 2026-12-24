"""Choose where/what to fetch for a set of catalog books, and fetch it."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from .client import CalibreClient, ClientError

# when no --format is given, fetch the single best format available
PREFERENCE = ["epub", "kepub", "azw3", "mobi", "azw", "fb2", "pdf", "docx", "txt", "rtf", "cbz", "cbr"]


def safe_name(s: str, limit: int = 100) -> str:
    s = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", s).strip(" .")
    return s[:limit].rstrip(" .") or "untitled"


def plan(books: list[dict], formats: list[str] | None, all_formats: bool) -> list[dict]:
    """Expand described books (query.describe) into download jobs.

    Each job: book, fmt, candidates=[(location, format-row), ...] best first.
    """
    jobs = []
    for b in books:
        by_fmt: dict[str, list] = {}
        for loc in b["locations"]:
            for f in loc["formats"]:
                by_fmt.setdefault(f["fmt"], []).append((loc, f))
        if not by_fmt:
            continue
        if all_formats:
            want = sorted(by_fmt)
        elif formats:
            want = [f for f in formats if f in by_fmt]
        else:
            rank = {f: i for i, f in enumerate(PREFERENCE)}
            want = [min(by_fmt, key=lambda f: (rank.get(f, len(rank)), f))]
        for fmt in want:
            jobs.append({"book": b, "fmt": fmt, "candidates": by_fmt[fmt]})
    return jobs


def filename(book: dict, fmt: str) -> str:
    author = book["authors"][0] if book["authors"] else "Unknown"
    if len(book["authors"]) > 2:
        author += " et al."
    return f"{safe_name(book['title'], 90)} - {safe_name(author, 40)} [{book['id']}].{fmt}"


def fetch(job: dict, dest_dir: Path, clients: dict[str, CalibreClient], *, overwrite=False,
          progress: Callable[[int], None] | None = None) -> tuple[str, Path | None, str]:
    """Download one job trying candidate locations in order.

    Returns (outcome, path, detail) with outcome in 'ok', 'skipped', 'failed'.
    """
    path = dest_dir / filename(job["book"], job["fmt"])
    errors = []
    for loc, f in job["candidates"]:
        # the server rewrites embedded metadata on download, so sizes differ from the catalog
        if path.exists() and not overwrite and path.stat().st_size > 0:
            return "skipped", path, "already exists"
        client = clients.get(loc["url"])
        if client is None:
            client = clients[loc["url"]] = CalibreClient(loc["url"], verify=not loc["insecure"])
        try:
            client.download(client.format_path(job["fmt"], loc["remote_id"], loc["library"]),
                            path, progress)
            return "ok", path, loc["site"]
        except ClientError as e:
            errors.append(f"{loc['site']}: {e}")
    return "failed", None, "; ".join(errors)
