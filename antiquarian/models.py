"""Data shapes shared across Antiquarian. See GitHub issue #2 for design rationale."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal


@dataclass(frozen=True)
class CommitFeatures:
    id: str
    git_sha: str | None
    jj_change_id: str | None
    jj_commit_id: str | None
    author: str
    author_email: str
    timestamp: datetime
    hour_of_day: int
    day_of_week: int
    message: str
    files_changed: list[str]
    additions: int
    deletions: int
    pr_number: int | None
    pr_body: str | None
    is_revert: bool = False
    commit_binge_window_minutes: int | None = None


@dataclass(frozen=True)
class AuthorBaseline:
    author: str
    sample_size: int
    tenure_days: int
    commit_share: float
    median_message_len: int
    median_files_changed: int
    path_word_ratio: float
    typical_hours: tuple[int, int]
    typical_days: tuple[int, ...]
    regions_touched: dict[str, int]


@dataclass(frozen=True)
class RegionDefinition:
    name: str
    path_prefix: str
    introduced_in: str | None
    notable_evolutions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Act:
    """A top-level movement in the project's life (#149).

    Acts are the coarse narrative tier *above* arcs — the project's lifecycle
    told in 1-5 movements, with arcs demoted to the "scenes" beneath. They are
    derived structurally from the commit record (``build_acts``), named later by
    the emergent naming pass (``name`` stays ``None`` until then), and rendered
    as the top-level broadsheet atom.

    ``boundary_confidence`` scores the *start* boundary in ``[0, 1]``; a low
    value renders dashed/uncertain (#149 decision 7). The first Act's start is
    the project's origin and carries full confidence. ``signals`` records which
    structural inflections fired at the start boundary, for the naming pass and
    for debugging the segmentation.
    """

    id: str
    index: int
    start: datetime
    end: datetime
    commit_count: int
    boundary_confidence: float
    signals: tuple[str, ...] = ()
    name: str | None = None


@dataclass(frozen=True)
class RepoProfile:
    stage_marker: Literal["commit", "squash", "pr"]
    median_message_len: int
    path_word_ratio: float
    pr_signal_strength: float
    regions: list[RegionDefinition]
    per_author: dict[str, AuthorBaseline]
    per_region: dict[str, AuthorBaseline]
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SignificantChange:
    id: str
    commits: list[str]
    score: float
    reasons: list[str]
    region: str | None
    detector_name: str


@dataclass(frozen=True)
class CoChange:
    """A pair of files that changed together in one or more commits.

    Pairs are stored in canonical order (``file_a < file_b``) so each
    unordered pair has exactly one record. ``last_co_changed_at`` is the
    most recent commit timestamp where this pair appeared together —
    useful for "is this coupling still active or historical?" queries.

    ``commit_shas`` retains the joint-occurrence evidence — the SHAs
    (or UID fallback) of every commit where this pair appeared. Stored
    because aggregation otherwise discards information: pair counts
    alone can't distinguish "one commit touched A, B, and C" from
    "three separate AB / AC / BC commits." Intersecting two pairs'
    ``commit_shas`` reconstructs triples (and higher-order clusters) at
    query time, and the SHA list also gives the narrative engine
    concrete commits to anchor co-change claims to. ``count`` equals
    ``len(commit_shas)`` but is precomputed for sort/filter speed.
    """

    file_a: str
    file_b: str
    count: int
    last_co_changed_at: datetime
    commit_shas: tuple[str, ...]


@dataclass(frozen=True)
class TodoAnnotation:
    kind: Literal["TODO", "FIXME", "XXX", "HACK"]
    line_number: int
    text: str
    introduced_commit: str
    introduced_at: datetime
    introduced_by: str
    age_days: int


# --- Antiquarian v2 normalized models --------------------------------------


@dataclass(frozen=True)
class FileTouch:
    """Exact per-file churn and optional rename source within a single commit."""

    file_path: str
    additions: int
    deletions: int
    old_path: str | None = None


@dataclass(frozen=True)
class MinedCommit:
    """Repository-wide commit record with normalized per-file touches."""

    id: str
    sha: str
    author: str
    author_email: str
    timestamp: datetime
    hour_of_day: int
    day_of_week: int
    message: str
    file_touches: tuple[FileTouch, ...]
    is_revert: bool = False
    binge_minutes: int | None = None
    jj_change_id: str | None = None
    jj_commit_id: str | None = None

    def to_commit_features(
        self,
        *,
        pr_number: int | None = None,
        pr_body: str | None = None,
    ) -> CommitFeatures:
        """Project onto ``CommitFeatures`` for ``profile.py`` consumers."""
        return CommitFeatures(
            id=self.id,
            git_sha=self.sha,
            jj_change_id=self.jj_change_id,
            jj_commit_id=self.jj_commit_id,
            author=self.author,
            author_email=self.author_email,
            timestamp=self.timestamp,
            hour_of_day=self.hour_of_day,
            day_of_week=self.day_of_week,
            message=self.message,
            files_changed=[ft.file_path for ft in self.file_touches],
            additions=sum(ft.additions for ft in self.file_touches),
            deletions=sum(ft.deletions for ft in self.file_touches),
            pr_number=pr_number,
            pr_body=pr_body,
            is_revert=self.is_revert,
            commit_binge_window_minutes=self.binge_minutes,
        )


@dataclass(frozen=True)
class IssueRef:
    """A GitHub Issue closed or referenced by a commit's Pull Request."""

    number: int
    title: str
    body: str


@dataclass(frozen=True)
class PrIssueRecord:
    """Cached PR + linked-Issue metadata keyed once per commit SHA."""

    sha: str
    pr_number: int | None
    pr_title: str | None
    pr_body: str | None
    issues: tuple[IssueRef, ...] = ()


@dataclass(frozen=True)
class CachedDossier:
    """Digest-addressed synthesized Markdown artifact stored in ``cache.db``."""

    scope_key: str
    input_digest: str
    prompt_version: int
    markdown: str
    updated_at: datetime


@dataclass(frozen=True)
class CodeAdmission:
    """Multiline comment or docstring admission traced via ``git blame``."""

    file_path: str
    kind: str
    line_number: int
    text: str
    introduced_sha: str
    introduced_by: str
    introduced_at: datetime
    age_days: int
