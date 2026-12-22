"""Mine commit features from a git repository for a specific file."""

from __future__ import annotations

import re
import subprocess
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Iterator

from pydriller import Repository
from ulid import ULID

from antiquarian.models import CommitFeatures, FileTouch, MinedCommit

_REVERT_PATTERNS = [
    re.compile(r'^Revert "', re.MULTILINE),
    re.compile(r"^revert:\s", re.MULTILINE),
    re.compile(r"Reverts? commit [0-9a-f]{7,}", re.IGNORECASE),
]


def _detect_revert(message: str, additions: int, deletions: int) -> bool:
    for pat in _REVERT_PATTERNS:
        if pat.search(message):
            return True
    if additions >= 5 and deletions >= 5:
        smaller, larger = sorted([additions, deletions])
        if larger / smaller <= 1.1:
            return True
    return False


def historical_shas(repo_path: str | Path, file_path: str) -> list[str]:
    """Return SHAs that ever touched ``file_path`` (following renames), oldest first.

    ``git log --follow --reverse`` is a toxic combination that truncates history
    to 0-1 commits because ``--follow`` runs in git's output layer while
    ``--reverse`` reorders the walker before ``--follow`` sees it. We emit
    chronological-descending via ``--follow`` alone and reverse in Python.
    See issue #13.
    """
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "log",
            "--follow",
            "--pretty=format:%H",
            "--",
            file_path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    shas = [sha for sha in result.stdout.strip().split("\n") if sha]
    shas.reverse()
    return shas


def mine_file_history(
    repo_path: str | Path,
    file_path: str,
) -> Iterator[CommitFeatures]:
    """Yield ``CommitFeatures`` for every commit that touched ``file_path``, oldest first."""
    shas = historical_shas(repo_path, file_path)
    if not shas:
        return

    for commit in Repository(str(repo_path), only_commits=shas).traverse_commits():
        ts = commit.committer_date
        files_changed = [m.new_path or m.old_path for m in commit.modified_files]

        yield CommitFeatures(
            id=str(ULID()),
            git_sha=commit.hash,
            jj_change_id=None,
            jj_commit_id=None,
            author=commit.author.name,
            author_email=commit.author.email,
            timestamp=ts,
            hour_of_day=ts.hour,
            day_of_week=ts.weekday(),
            message=commit.msg,
            files_changed=[f for f in files_changed if f is not None],
            additions=commit.insertions,
            deletions=commit.deletions,
            pr_number=None,
            pr_body=None,
            is_revert=_detect_revert(commit.msg, commit.insertions, commit.deletions),
        )


def compute_binge_windows(
    commits: list[CommitFeatures],
) -> list[CommitFeatures]:
    """Enrich commits with nearest same-author neighbor distance in minutes.

    Returns new CommitFeatures instances (frozen dataclass) with
    commit_binge_window_minutes populated.
    """
    if not commits:
        return []

    by_author: dict[str, list[int]] = defaultdict(list)
    for i, c in enumerate(commits):
        by_author[c.author].append(i)

    result: list[CommitFeatures] = []
    for c in commits:
        indices = by_author[c.author]
        if len(indices) < 2:
            result.append(c)
            continue

        author_commits = [commits[j] for j in indices]
        author_commits.sort(key=lambda x: x.timestamp)
        ts = c.timestamp
        min_delta: int | None = None
        for ac in author_commits:
            if ac is c:
                continue
            delta = abs(int((ts - ac.timestamp).total_seconds())) // 60
            if min_delta is None or delta < min_delta:
                min_delta = delta

        result.append(replace(c, commit_binge_window_minutes=min_delta))

    return result


# --- Single-pass v2 repository history miner -------------------------------

_REC_SEP = "\x1e"
_FIELD_SEP = "\x1f"
_BODY_END = "\x1d"
_BRACE_RENAME_RE = re.compile(r"^(.*?)\{(.*?) => (.*?)\}(.*)$")


def _parse_numstat_path(raw_path: str) -> tuple[str, str | None]:
    """Decode ``git log -M --numstat`` path column into ``(new_path, old_path)``."""
    brace = _BRACE_RENAME_RE.match(raw_path)
    if brace:
        pre, old_mid, new_mid, suf = brace.groups()
        new_path = re.sub(r"//+", "/", f"{pre}{new_mid}{suf}").strip("/")
        old_path = re.sub(r"//+", "/", f"{pre}{old_mid}{suf}").strip("/")
        return new_path, (old_path if old_path != new_path else None)
    if " => " in raw_path:
        old_path, new_path = raw_path.split(" => ", 1)
        return new_path.strip(), old_path.strip()
    return raw_path, None


def _parse_numstat_block(block: str) -> tuple[FileTouch, ...]:
    touches: list[FileTouch] = []
    for line in block.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        add_s, del_s, raw_path = parts
        add = int(add_s) if add_s.isdigit() else 0
        dele = int(del_s) if del_s.isdigit() else 0
        new_path, old_path = _parse_numstat_path(raw_path)
        touches.append(
            FileTouch(
                file_path=new_path,
                additions=add,
                deletions=dele,
                old_path=old_path,
            )
        )
    return tuple(touches)


def compute_mined_binge_windows(commits: list[MinedCommit]) -> list[MinedCommit]:
    """Attach nearest same-author neighbor distance in minutes to each ``MinedCommit``."""
    by_author: dict[str, list[MinedCommit]] = defaultdict(list)
    for c in commits:
        by_author[c.author].append(c)
    for group in by_author.values():
        group.sort(key=lambda c: c.timestamp)

    nearest: dict[str, int] = {}
    for group in by_author.values():
        if len(group) < 2:
            continue
        for idx, cur in enumerate(group):
            candidates: list[int] = []
            if idx > 0:
                candidates.append(
                    abs(int((cur.timestamp - group[idx - 1].timestamp).total_seconds()))
                    // 60
                )
            if idx + 1 < len(group):
                candidates.append(
                    abs(int((group[idx + 1].timestamp - cur.timestamp).total_seconds()))
                    // 60
                )
            nearest[cur.sha] = min(candidates)

    return [
        replace(c, binge_minutes=nearest[c.sha]) if c.sha in nearest else c
        for c in commits
    ]


def mine_repo_history(
    repo_path: str | Path,
    *,
    skip_shas: set[str] | None = None,
) -> list[MinedCommit]:
    """Mine repository commits and exact per-file churn in a single ``git log`` pass."""
    fmt = f"{_REC_SEP}%H{_FIELD_SEP}%an{_FIELD_SEP}%ae{_FIELD_SEP}%cI{_FIELD_SEP}%B{_BODY_END}"
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "log",
            "--reverse",
            "-M",
            "--numstat",
            f"--format={fmt}",
        ],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    skip = skip_shas or set()
    mined: list[MinedCommit] = []

    for raw_rec in proc.stdout.split(_REC_SEP):
        if _BODY_END not in raw_rec:
            continue
        header, numstat_block = raw_rec.split(_BODY_END, 1)
        fields = header.split(_FIELD_SEP, 4)
        if len(fields) != 5:
            continue
        sha, author, email, iso_ts, message = fields
        sha = sha.strip()
        if not sha or sha in skip:
            continue
        ts = datetime.fromisoformat(iso_ts.strip())
        touches = _parse_numstat_block(numstat_block)
        total_add = sum(t.additions for t in touches)
        total_del = sum(t.deletions for t in touches)
        msg_clean = message.strip()
        mined.append(
            MinedCommit(
                id=str(ULID()),
                sha=sha,
                author=author.strip(),
                author_email=email.strip(),
                timestamp=ts,
                hour_of_day=ts.hour,
                day_of_week=ts.weekday(),
                message=msg_clean,
                file_touches=touches,
                is_revert=_detect_revert(msg_clean, total_add, total_del),
            )
        )

    return compute_mined_binge_windows(mined)
