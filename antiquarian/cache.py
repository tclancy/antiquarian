"""SQLite cache for commit features and narrative chunks.

The cache lives at ``<target_repo>/.antiquarian/cache.db`` and is keyed by
``(commit_sha, file_path)`` so larger compositions (module / repo / author
biographies) can reuse work done for a per-file story.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from antiquarian.models import (
    CachedDossier,
    CommitFeatures,
    FileTouch,
    IssueRef,
    MinedCommit,
    PrIssueRecord,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS commit_features (
    sha TEXT NOT NULL,
    file_path TEXT NOT NULL,
    id TEXT NOT NULL,
    jj_change_id TEXT,
    jj_commit_id TEXT,
    author TEXT NOT NULL,
    author_email TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    hour_of_day INTEGER NOT NULL,
    day_of_week INTEGER NOT NULL,
    message TEXT NOT NULL,
    files_changed TEXT NOT NULL,
    additions INTEGER NOT NULL,
    deletions INTEGER NOT NULL,
    pr_number INTEGER,
    pr_body TEXT,
    is_revert INTEGER NOT NULL DEFAULT 0,
    commit_binge_window_minutes INTEGER,
    PRIMARY KEY (sha, file_path)
);

CREATE TABLE IF NOT EXISTS narrative_chunks (
    sha TEXT NOT NULL,
    file_path TEXT NOT NULL,
    chunk_version INTEGER NOT NULL,
    chunk_text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (sha, file_path, chunk_version)
);

CREATE TABLE IF NOT EXISTS commits (
    sha TEXT PRIMARY KEY,
    uid TEXT NOT NULL,
    jj_change_id TEXT,
    jj_commit_id TEXT,
    author TEXT NOT NULL,
    author_email TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    hour_of_day INTEGER NOT NULL,
    day_of_week INTEGER NOT NULL,
    message TEXT NOT NULL,
    is_revert INTEGER NOT NULL DEFAULT 0,
    binge_minutes INTEGER
);

CREATE TABLE IF NOT EXISTS file_touches (
    sha TEXT NOT NULL,
    file_path TEXT NOT NULL,
    old_path TEXT,
    additions INTEGER NOT NULL,
    deletions INTEGER NOT NULL,
    PRIMARY KEY (sha, file_path)
);

CREATE TABLE IF NOT EXISTS prs_issues (
    sha TEXT PRIMARY KEY,
    pr_number INTEGER,
    pr_title TEXT,
    pr_body TEXT,
    issues_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS dossiers (
    scope_key TEXT PRIMARY KEY,
    input_digest TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    markdown TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def cache_path_for_repo(repo_path: str | Path) -> Path:
    return Path(repo_path) / ".antiquarian" / "cache.db"


def archive_root() -> Path:
    """Where archived caches live: ``$ANTIQUARIAN_CACHE_ARCHIVE`` or ~default."""
    env = os.environ.get("ANTIQUARIAN_CACHE_ARCHIVE")
    if env:
        return Path(env)
    return Path.home() / ".antiquarian" / "caches"


def project_name_for_repo(repo_path: str | Path) -> str:
    """Project label for the archive — the resolved repo directory name."""
    return Path(repo_path).resolve().name


def archive_cache(repo_path: str | Path, *, root: Path | None = None) -> Path | None:
    """Copy ``<repo>/.antiquarian/cache.db`` into the project-named archive (#139).

    Returns the destination path, or ``None`` if the repo has no cache yet.
    Idempotent — overwrites any prior copy. So any project can be re-rendered
    for free later without its original checkout.
    """
    src = cache_path_for_repo(repo_path)
    if not src.exists():
        return None
    dest_root = root if root is not None else archive_root()
    dest = dest_root / project_name_for_repo(repo_path) / "cache.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return dest


_MIGRATIONS = [
    "ALTER TABLE commit_features ADD COLUMN is_revert INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE commit_features ADD COLUMN commit_binge_window_minutes INTEGER",
]


@contextmanager
def open_cache(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        conn.executescript(SCHEMA)
        for migration in _MIGRATIONS:
            try:
                conn.execute(migration)
            except sqlite3.OperationalError:
                pass
        yield conn
        conn.commit()
    finally:
        conn.close()


def get_commit(
    conn: sqlite3.Connection, sha: str, file_path: str
) -> CommitFeatures | None:
    row = conn.execute(
        "SELECT * FROM commit_features WHERE sha = ? AND file_path = ?",
        (sha, file_path),
    ).fetchone()
    if row is None:
        return None
    return _row_to_features(row)


def put_commit(
    conn: sqlite3.Connection, features: CommitFeatures, file_path: str
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO commit_features (
            sha, file_path, id, jj_change_id, jj_commit_id,
            author, author_email, timestamp, hour_of_day, day_of_week,
            message, files_changed, additions, deletions, pr_number, pr_body,
            is_revert, commit_binge_window_minutes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            features.git_sha,
            file_path,
            features.id,
            features.jj_change_id,
            features.jj_commit_id,
            features.author,
            features.author_email,
            features.timestamp.isoformat(),
            features.hour_of_day,
            features.day_of_week,
            features.message,
            json.dumps(features.files_changed),
            features.additions,
            features.deletions,
            features.pr_number,
            features.pr_body,
            int(features.is_revert),
            features.commit_binge_window_minutes,
        ),
    )


def get_narrative_chunk(
    conn: sqlite3.Connection,
    sha: str,
    file_path: str,
    chunk_version: int,
) -> str | None:
    row = conn.execute(
        """
        SELECT chunk_text FROM narrative_chunks
        WHERE sha = ? AND file_path = ? AND chunk_version = ?
        """,
        (sha, file_path, chunk_version),
    ).fetchone()
    return row["chunk_text"] if row else None


def put_narrative_chunk(
    conn: sqlite3.Connection,
    sha: str,
    file_path: str,
    chunk_version: int,
    chunk_text: str,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO narrative_chunks (
            sha, file_path, chunk_version, chunk_text, created_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            sha,
            file_path,
            chunk_version,
            chunk_text,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _row_to_features(row: sqlite3.Row) -> CommitFeatures:
    return CommitFeatures(
        id=row["id"],
        git_sha=row["sha"],
        jj_change_id=row["jj_change_id"],
        jj_commit_id=row["jj_commit_id"],
        author=row["author"],
        author_email=row["author_email"],
        timestamp=datetime.fromisoformat(row["timestamp"]),
        hour_of_day=row["hour_of_day"],
        day_of_week=row["day_of_week"],
        message=row["message"],
        files_changed=json.loads(row["files_changed"]),
        additions=row["additions"],
        deletions=row["deletions"],
        pr_number=row["pr_number"],
        pr_body=row["pr_body"],
        is_revert=bool(row["is_revert"]),
        commit_binge_window_minutes=row["commit_binge_window_minutes"],
    )


# --- Normalized v2 cache operations ----------------------------------------


def known_mined_shas(conn: sqlite3.Connection) -> set[str]:
    """Return all commit SHAs present in the normalized ``commits`` table."""
    rows = conn.execute("SELECT sha FROM commits").fetchall()
    return {row["sha"] for row in rows}


def put_mined_commit(conn: sqlite3.Connection, commit: MinedCommit) -> None:
    """Persist one ``MinedCommit`` and its normalized ``file_touches`` rows."""
    conn.execute(
        """
        INSERT OR REPLACE INTO commits (
            sha, uid, jj_change_id, jj_commit_id, author, author_email,
            timestamp, hour_of_day, day_of_week, message, is_revert, binge_minutes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            commit.sha,
            commit.id,
            commit.jj_change_id,
            commit.jj_commit_id,
            commit.author,
            commit.author_email,
            commit.timestamp.isoformat(),
            commit.hour_of_day,
            commit.day_of_week,
            commit.message,
            int(commit.is_revert),
            commit.binge_minutes,
        ),
    )
    conn.execute("DELETE FROM file_touches WHERE sha = ?", (commit.sha,))
    conn.executemany(
        """
        INSERT INTO file_touches (sha, file_path, old_path, additions, deletions)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (commit.sha, ft.file_path, ft.old_path, ft.additions, ft.deletions)
            for ft in commit.file_touches
        ],
    )


def _row_to_mined_commit(
    row: sqlite3.Row, touches: tuple[FileTouch, ...]
) -> MinedCommit:
    return MinedCommit(
        id=row["uid"],
        sha=row["sha"],
        jj_change_id=row["jj_change_id"],
        jj_commit_id=row["jj_commit_id"],
        author=row["author"],
        author_email=row["author_email"],
        timestamp=datetime.fromisoformat(row["timestamp"]),
        hour_of_day=row["hour_of_day"],
        day_of_week=row["day_of_week"],
        message=row["message"],
        file_touches=touches,
        is_revert=bool(row["is_revert"]),
        binge_minutes=row["binge_minutes"],
    )


def get_mined_commit(conn: sqlite3.Connection, sha: str) -> MinedCommit | None:
    """Fetch a single normalized ``MinedCommit`` and its ``file_touches``."""
    row = conn.execute("SELECT * FROM commits WHERE sha = ?", (sha,)).fetchone()
    if row is None:
        return None
    touch_rows = conn.execute(
        "SELECT file_path, old_path, additions, deletions FROM file_touches "
        "WHERE sha = ? ORDER BY rowid",
        (sha,),
    ).fetchall()
    touches = tuple(
        FileTouch(
            file_path=tr["file_path"],
            additions=tr["additions"],
            deletions=tr["deletions"],
            old_path=tr["old_path"],
        )
        for tr in touch_rows
    )
    return _row_to_mined_commit(row, touches)


def list_mined_commits(conn: sqlite3.Connection) -> list[MinedCommit]:
    """Load all normalized commits ordered chronologically without N+1 queries."""
    commit_rows = conn.execute(
        "SELECT * FROM commits ORDER BY timestamp ASC, rowid ASC"
    ).fetchall()
    if not commit_rows:
        return []
    touches_by_sha: dict[str, list[FileTouch]] = defaultdict(list)
    for tr in conn.execute(
        "SELECT sha, file_path, old_path, additions, deletions "
        "FROM file_touches ORDER BY rowid ASC"
    ).fetchall():
        touches_by_sha[tr["sha"]].append(
            FileTouch(
                file_path=tr["file_path"],
                additions=tr["additions"],
                deletions=tr["deletions"],
                old_path=tr["old_path"],
            )
        )
    return [
        _row_to_mined_commit(row, tuple(touches_by_sha.get(row["sha"], ())))
        for row in commit_rows
    ]


def put_pr_issue_record(conn: sqlite3.Connection, record: PrIssueRecord) -> None:
    """Persist PR and linked-Issue metadata for a single commit SHA."""
    issues_payload = json.dumps(
        [{"number": i.number, "title": i.title, "body": i.body} for i in record.issues]
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO prs_issues (sha, pr_number, pr_title, pr_body, issues_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (record.sha, record.pr_number, record.pr_title, record.pr_body, issues_payload),
    )


def get_pr_issue_record(conn: sqlite3.Connection, sha: str) -> PrIssueRecord | None:
    """Load cached PR and linked-Issue metadata for ``sha``."""
    row = conn.execute("SELECT * FROM prs_issues WHERE sha = ?", (sha,)).fetchone()
    if row is None:
        return None
    raw_issues = json.loads(row["issues_json"] or "[]")
    issues = tuple(
        IssueRef(number=int(item["number"]), title=item["title"], body=item["body"])
        for item in raw_issues
    )
    return PrIssueRecord(
        sha=row["sha"],
        pr_number=row["pr_number"],
        pr_title=row["pr_title"],
        pr_body=row["pr_body"],
        issues=issues,
    )


def put_dossier(
    conn: sqlite3.Connection,
    scope_key: str,
    input_digest: str,
    prompt_version: int,
    markdown: str,
) -> None:
    """Store a synthesized dossier keyed by scope, input digest, and prompt version."""
    conn.execute(
        """
        INSERT OR REPLACE INTO dossiers (
            scope_key, input_digest, prompt_version, markdown, updated_at
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (
            scope_key,
            input_digest,
            prompt_version,
            markdown,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def get_dossier(
    conn: sqlite3.Connection,
    scope_key: str,
    *,
    input_digest: str | None = None,
    prompt_version: int | None = None,
) -> CachedDossier | None:
    """Return cached dossier when ``scope_key`` (and optional digest/version) match."""
    row = conn.execute(
        "SELECT * FROM dossiers WHERE scope_key = ?", (scope_key,)
    ).fetchone()
    if row is None:
        return None
    if input_digest is not None and row["input_digest"] != input_digest:
        return None
    if prompt_version is not None and row["prompt_version"] != prompt_version:
        return None
    return CachedDossier(
        scope_key=row["scope_key"],
        input_digest=row["input_digest"],
        prompt_version=row["prompt_version"],
        markdown=row["markdown"],
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )
