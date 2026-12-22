"""Stage-0 deterministic file triage, proportional word budgets, and Top-K diff selection."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from math import sqrt
import os
from pathlib import Path
import re
import subprocess
from typing import Literal

from antiquarian.models import CodeAdmission, MinedCommit, PrIssueRecord

_BOILERPLATE_NAMES = frozenset(
    {
        ".gitignore",
        ".gitattributes",
        ".gitmodules",
        ".mailmap",
        ".editorconfig",
        ".pre-commit-config.yaml",
        "cname",
        "py.typed",
        "uv.lock",
        "poetry.lock",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
    }
)
_BOILERPLATE_PREFIXES = ("license", "copying", "requirements", "funding")
_BOILERPLATE_SUFFIXES = (
    ".example",
    ".sample",
    ".conf",
    ".ini",
    ".cfg",
    ".lock",
    ".pbxproj",
)
_STATIC_MARKUP_SUFFIXES = (".html", ".htm", ".css", ".svg")
_CONTEXT_DOC_PREFIXES = ("readme", "notes", "todo", "changelog", "history", "design")
_AUTHOR_DECL_RE = re.compile(r"""^__author__\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)
_ISSUE_MENTION_RE = re.compile(r"(?:^|\s)#\d+\b")
_OPAQUE_FILLER_RE = re.compile(
    r"^(?:fix(?:es)?|clean\s*up|wip|stuff|no\s+idea\b.*|updates?|notes?|tweaks?|refactor|pep\s*8\b.*)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RepoClassification:
    """Deterministic Stage-0 partitioning of tracked repository files."""

    boilerplate: tuple[str, ...]
    context_docs: tuple[str, ...]
    vendored_code: tuple[str, ...]
    modules: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class WordBudget:
    """Proportional prose ceiling and item caps for a module dossier."""

    tier: Literal["small", "medium", "large"]
    min_words: int
    max_words: int
    max_fences: int
    max_reversals: int


@dataclass(frozen=True)
class SelectedDiff:
    """A high-signal commit selected for unified-diff inspection in Stage 2."""

    sha: str
    reasons: tuple[str, ...]
    file_patches: dict[str, str]


def compute_word_budget(active_loc: int, module_commit_count: int) -> WordBudget:
    """Scale module dossier word ceiling deterministically from LoC and commit count."""
    if active_loc < 600 or module_commit_count < 30:
        return WordBudget(
            tier="small", min_words=250, max_words=450, max_fences=5, max_reversals=3
        )
    if active_loc <= 3000:
        return WordBudget(
            tier="medium", min_words=450, max_words=750, max_fences=8, max_reversals=5
        )
    return WordBudget(
        tier="large", min_words=750, max_words=1100, max_fences=12, max_reversals=7
    )


def _read_head_text(repo_path: Path, file_path: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "show", f"HEAD:{file_path}"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    return proc.stdout


def _is_boilerplate_file(file_path: str, content: str) -> bool:
    name = os.path.basename(file_path).lower()
    if name in _BOILERPLATE_NAMES or name.startswith(_BOILERPLATE_PREFIXES):
        return True
    if name.endswith(_BOILERPLATE_SUFFIXES):
        return True
    if name == "__init__.py" and not content.strip():
        return True
    if name.endswith(_STATIC_MARKUP_SUFFIXES) and len(content.splitlines()) <= 60:
        return True
    return False


def _is_context_doc(file_path: str) -> bool:
    parts = file_path.lower().split("/")
    name = parts[-1]
    stem = os.path.splitext(name)[0]
    if parts[0] in {"docs", "doc"} and name.endswith((".md", ".rst", ".txt")):
        return True
    return stem in _CONTEXT_DOC_PREFIXES or name.startswith(_CONTEXT_DOC_PREFIXES)


def _is_vendored_file(
    file_path: str, content: str, commits: Sequence[MinedCommit]
) -> bool:
    touching = [
        c for c in commits if any(ft.file_path == file_path for ft in c.file_touches)
    ]
    declared = _AUTHOR_DECL_RE.search(content)
    if declared and touching:
        decl_lower = declared.group(1).lower()
        git_authors = {c.author.lower() for c in touching}
        if not any(a in decl_lower or decl_lower in a for a in git_authors):
            return True
    if len(touching) == 1 and len(commits) >= 5 and len(content.splitlines()) >= 200:
        touch = next(ft for ft in touching[0].file_touches if ft.file_path == file_path)
        if touch.deletions == 0 and touch.additions >= 200:
            return True
    return False


def _module_key_for_path(file_path: str) -> str:
    parts = file_path.split("/")
    if len(parts) == 1:
        return "root"
    if parts[0] in {"src", "lib"} and len(parts) > 2:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def classify_repo_files(
    repo_path: str | Path,
    files: Sequence[str],
    commits: Sequence[MinedCommit],
) -> RepoClassification:
    """Partition tracked files into boilerplate, context docs, vendored, and active modules."""
    repo = Path(repo_path)
    boilerplate: list[str] = []
    context_docs: list[str] = []
    vendored: list[str] = []
    by_module: dict[str, list[str]] = defaultdict(list)

    for fp in sorted(files):
        content = _read_head_text(repo, fp)
        if _is_context_doc(fp):
            context_docs.append(fp)
        elif _is_boilerplate_file(fp, content):
            boilerplate.append(fp)
        elif _is_vendored_file(fp, content, commits):
            vendored.append(fp)
        else:
            by_module[_module_key_for_path(fp)].append(fp)

    if "tests" in by_module and len(by_module) == 2:
        other = next(k for k in by_module if k != "tests")
        by_module[other].extend(by_module.pop("tests"))

    return RepoClassification(
        boilerplate=tuple(boilerplate),
        context_docs=tuple(context_docs),
        vendored_code=tuple(vendored),
        modules={k: tuple(sorted(v)) for k, v in sorted(by_module.items())},
    )


def blamed_head_shas(repo_path: str | Path, file_paths: Sequence[str]) -> set[str]:
    """Return commit SHAs that currently own at least one line in ``file_paths`` at HEAD."""
    repo = Path(repo_path)
    shas: set[str] = set()
    for fp in file_paths:
        proc = subprocess.run(
            ["git", "-C", str(repo), "blame", "--line-porcelain", "HEAD", "--", fp],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        for line in proc.stdout.splitlines():
            if len(line) >= 40 and all(ch in "0123456789abcdef" for ch in line[:40]):
                shas.add(line[:40])
    return shas


def _is_opaque_message(message: str) -> bool:
    subject = (message.strip().splitlines() or [""])[0].strip()
    if len(subject) <= 35:
        return True
    return bool(_OPAQUE_FILLER_RE.match(subject))


def _module_commit_churn(commit: MinedCommit, watched: set[str]) -> tuple[int, int]:
    adds = sum(
        ft.additions
        for ft in commit.file_touches
        if ft.file_path in watched or ft.old_path in watched
    )
    dels = sum(
        ft.deletions
        for ft in commit.file_touches
        if ft.file_path in watched or ft.old_path in watched
    )
    return adds, dels


def _churn_mean_and_sd(totals: list[int]) -> tuple[float, float]:
    if len(totals) < 2:
        return (float(totals[0]) if totals else 0.0), 0.0
    mean = sum(totals) / len(totals)
    var = sum((x - mean) ** 2 for x in totals) / (len(totals) - 1)
    return mean, (sqrt(var) if var > 0 else 0.0)


def _score_commit(
    commit: MinedCommit,
    *,
    is_origin: bool,
    is_latest: bool,
    adds: int,
    dels: int,
    head_shas: set[str],
    admission_shas: set[str],
    pr_record: PrIssueRecord | None,
    mean_churn: float,
    sd_churn: float,
) -> tuple[float, tuple[str, ...]]:
    score = 0.0
    reasons: list[str] = []
    total = adds + dels

    if is_origin:
        score += 100.0
        reasons.append("origin")
    if is_latest and not is_origin:
        score += 95.0
        reasons.append("latest-head")
    if commit.sha in admission_shas or any(
        commit.sha.startswith(a) or a.startswith(commit.sha) for a in admission_shas
    ):
        score += 90.0
        reasons.append("admission-anchor")
    if commit.sha in head_shas and _is_opaque_message(commit.message):
        score += 85.0
        reasons.append("blame-opaque")
    if commit.is_revert:
        score += 80.0
        reasons.append("revert")
    if dels >= 20:
        score += 75.0
        reasons.append("high-delete")
    if sd_churn > 0 and (total - mean_churn) / sd_churn > 1.5:
        score += 65.0
        reasons.append("churn-outlier")
    if (pr_record and pr_record.issues) or _ISSUE_MENTION_RE.search(commit.message):
        score += 50.0
        reasons.append("issue-linked")
    if not reasons:
        reasons.append("churn-rank")

    return score + min(total, 500) / 1000.0, tuple(reasons)


def _fetch_module_patches(
    repo: Path, commit: MinedCommit, watched: set[str]
) -> dict[str, str]:
    touched = [
        ft.file_path
        for ft in commit.file_touches
        if ft.file_path in watched or ft.old_path in watched
    ]
    patches: dict[str, str] = {}
    for path in touched:
        out = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "show",
                "--format=",
                "--unified=3",
                commit.sha,
                "--",
                path,
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        ).stdout.strip()
        patches[path] = out
    return patches


def select_inflection_diffs(
    repo_path: str | Path,
    module_files: Sequence[str],
    commits: Sequence[MinedCommit],
    admissions: Sequence[CodeAdmission] = (),
    pr_records: dict[str, PrIssueRecord] | None = None,
    *,
    top_k: int = 20,
) -> list[SelectedDiff]:
    """Select at most ``top_k`` highest-signal module diffs in chronological order."""
    repo = Path(repo_path)
    watched = set(module_files)
    touching = [
        c
        for c in commits
        if any(
            ft.file_path in watched or ft.old_path in watched for ft in c.file_touches
        )
    ]
    if not touching or top_k <= 0:
        return []

    head_shas = blamed_head_shas(repo, module_files)
    admission_shas = {a.introduced_sha for a in admissions}
    prs = pr_records or {}
    churns = [_module_commit_churn(c, watched) for c in touching]
    mean_c, sd_c = _churn_mean_and_sd([a + d for a, d in churns])

    scored: list[tuple[int, float, MinedCommit, tuple[str, ...]]] = []
    last_idx = len(touching) - 1
    for idx, (commit, (adds, dels)) in enumerate(zip(touching, churns)):
        sc, reasons = _score_commit(
            commit,
            is_origin=(idx == 0),
            is_latest=(idx == last_idx),
            adds=adds,
            dels=dels,
            head_shas=head_shas,
            admission_shas=admission_shas,
            pr_record=prs.get(commit.sha),
            mean_churn=mean_c,
            sd_churn=sd_c,
        )
        scored.append((idx, sc, commit, reasons))

    # Break ties toward more recent commits (-item[0]) since HEAD reflects recent state
    chosen = sorted(scored, key=lambda item: (-item[1], -item[0]))[:top_k]
    chosen.sort(key=lambda item: item[0])

    return [
        SelectedDiff(
            sha=commit.sha,
            reasons=reasons,
            file_patches=_fetch_module_patches(repo, commit, watched),
        )
        for _, _, commit, reasons in chosen
    ]
