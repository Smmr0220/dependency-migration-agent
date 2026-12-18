"""Full-text retrieval over a task's versioned guide. Pydantic 2.0.2 has a bundled guide."""

import re
import sqlite3
from collections.abc import Iterator, Sequence
from hashlib import sha256
from itertools import pairwise
from pathlib import Path

GUIDE_VERSION = "2.0.2"
GUIDE_COMMIT = "00dc93f33a10253f53bcec1c8dd5f4292fe0d731"
GUIDE_SHA256 = "fc8b2238bc21a0a401edb40a2cad10fa90efa1e72ea4d3750f2177dbd6ef1527"
GUIDE_PATH = Path(__file__).parent / "data" / "pydantic" / GUIDE_VERSION / "migration.md"
GUIDE_URL = f"https://github.com/pydantic/pydantic/blob/{GUIDE_COMMIT}/docs/migration.md"


def markdown_sections(markdown: str, *, rst=False) -> Iterator[tuple[str, str, int, int]]:
    """Yield each nonempty section's title, body and inclusive 1-based source lines."""
    lines = markdown.splitlines()
    first = lines.index("---", 1) + 1 if lines and lines[0] == "---" else 0
    while first < len(lines) and not lines[first].strip():
        first += 1
    headings = [(first, first, None)]
    fence = ""
    for index in range(first, len(lines)):
        line = lines[index]
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if marker:
            chars, tail = marker.groups()
            if not fence:
                fence = chars
            elif chars.startswith(fence) and not tail.strip():
                fence = ""
            continue
        heading = re.match(r"^ {0,3}#{1,6}[ \t]+(.+?)\s*$", line)
        if not fence and not rst and heading:
            headings.append((index, index + 1, heading[1]))
        if rst and line.strip() and index + 1 < len(lines) and re.fullmatch(r"([=~^-])\1{2,}", lines[index + 1].strip()):
            headings.append((index, index + 2, line.strip()))

    headings.append((len(lines), len(lines), None))
    for (start, body_start, title), (end, _, _) in pairwise(headings):
        while end > body_start and not lines[end - 1].strip():
            end -= 1
        body = "\n".join(lines[body_start:end]).strip("\n")
        if body.strip():
            yield title or "Introduction", body, start + 1, end


def index_guide(db: sqlite3.Connection, *, upgrade=None) -> int:
    """Build the index in an empty database and return its actual section count."""
    path, checksum, version, label = GUIDE_PATH, GUIDE_SHA256, GUIDE_VERSION, "Pydantic"
    if upgrade is not None:
        path, checksum, version, label = upgrade.guide, upgrade.guide_sha256, upgrade.target_version, upgrade.package
    data = path.read_bytes()
    if sha256(data).hexdigest() != checksum:
        raise ValueError(f"The local guide does not match the pinned {label} {version} document")
    rows = list(markdown_sections(data.decode("utf-8"), rst=path.suffix.lower() == ".rst"))
    db.execute(
        "CREATE VIRTUAL TABLE sections USING fts5(title, body, first_line UNINDEXED, last_line UNINDEXED, version UNINDEXED)"
    )
    db.executemany(
        "INSERT INTO sections(title, body, first_line, last_line, version) VALUES (?, ?, ?, ?, ?)",
        ((title, body, start, end, version) for title, body, start, end in rows),
    )
    return len(rows)


def search_sections(db: sqlite3.Connection, version: str, terms: Sequence[str], *, package="pydantic", source_url=GUIDE_URL) -> list[dict]:
    """Return up to three sections for this version. Each input term is a literal FTS phrase."""
    phrases = []
    for term in terms:
        if term.strip():
            escaped = term.strip().replace('"', '""')
            phrases.append(f'"{escaped}"')
    if not phrases:
        return []
    rows = db.execute(
        """SELECT title, body, first_line, last_line FROM sections
           WHERE sections MATCH ? AND version = ?
           ORDER BY bm25(sections), first_line LIMIT 3""",
        (" OR ".join(phrases), version),
    )
    return [
        {
            "rank": rank,
            "chunk_id": f"{package}/{version}/migration:L{start}",
            "title": title,
            "text": body,
            "first_line": start,
            "last_line": end,
            "source_url": f"{source_url}#L{start}-L{end}",
        }
        for rank, (title, body, start, end) in enumerate(rows, start=1)
    ]
