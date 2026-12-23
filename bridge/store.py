"""SQLite page commits and deterministic latest-attempt reports."""

import fcntl
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple
from pathlib import Path
from typing import Any

from .model import Run, require

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
 source TEXT, project INTEGER, run_id INTEGER, attempt INTEGER,
 created TEXT, updated TEXT, status TEXT, conclusion TEXT,
 PRIMARY KEY(source,project,run_id,attempt)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS progress(
 source TEXT, project INTEGER, page INTEGER, coverage TEXT,
 PRIMARY KEY(source,project)
) WITHOUT ROWID;
"""

_MERGE = """
INSERT INTO runs VALUES (?,?,?,?,?,?,?,?)
ON CONFLICT(source,project,run_id,attempt) DO UPDATE SET
 updated=excluded.updated, status=excluded.status, conclusion=excluded.conclusion
WHERE excluded.updated>runs.updated
 OR (excluded.updated=runs.updated AND runs.status!='completed'
     AND excluded.status='completed')
"""


@contextmanager
def database(root: Path) -> Iterator[sqlite3.Connection]:
    """Open an owner-only database under root, serializing local commands."""
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
        "Use a private state directory (mode 700)",
    )
    path = root / "runs.sqlite"
    fd = os.open(root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db_fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(db_fd)
        finally:
            os.close(db_fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077,
            "Database must be private",
        )
        with closing(sqlite3.connect(path, autocommit=False)) as db:
            with db:
                db.executescript(_SCHEMA)
            yield db
    finally:
        os.close(fd)


def begin(db: sqlite3.Connection, source: str, project: int) -> None:
    """Mark a pass partial before I/O, preserving the last durable page."""
    with db:
        db.execute(
            """INSERT INTO progress VALUES (?,?,0,'partial')
        ON CONFLICT(source,project) DO UPDATE SET coverage='partial'""",
            (source, project),
        )


def commit_page(
    db: sqlite3.Connection, source: str, project: int, page: int, rows: list[Run], coverage: str
) -> None:
    """Advance the marker and upsert observations together or roll back both."""
    with db:
        db.executemany(_MERGE, [(source, project, *astuple(row)) for row in rows])
        db.execute(
            "UPDATE progress SET page=?,coverage=? WHERE source=? AND project=?",
            (page, coverage, source, project),
        )


def report(db: sqlite3.Connection, details: bool = False) -> dict[str, Any]:
    """Count each logical run once and optionally include retained observations."""
    counts = dict(db.execute("""
        WITH ranked AS (
          SELECT conclusion, row_number() OVER (
            PARTITION BY source,project,run_id ORDER BY attempt DESC
          ) AS position FROM runs
        )
        SELECT conclusion,count(*) FROM ranked WHERE position=1
        GROUP BY conclusion ORDER BY conclusion
    """))
    successes = counts.get("success", 0)
    decided = successes + counts.get("failure", 0)
    result: dict[str, Any] = {
        "attempts": db.execute("SELECT count(*) FROM runs").fetchone()[0],
        "logical_runs": sum(counts.values()),
        "outcomes": counts,
        "success_fraction": f"{successes}/{decided}" if decided else None,
        "sources": [
            dict(source=s, project=p, page=n, coverage=c)
            for s, p, n, c in db.execute("SELECT * FROM progress ORDER BY source,project")
        ],
    }
    if details:
        cursor = db.execute("SELECT * FROM runs ORDER BY source,project,run_id,attempt")
        result["records"] = [
            dict(zip([c[0] for c in cursor.description], row, strict=True)) for row in cursor
        ]
    return result
