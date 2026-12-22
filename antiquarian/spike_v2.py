"""Antiquarian v2 proof-of-concept spike: What-Summary vs. HEAD-backward Why-Dossier.

Validates two core v2 hypotheses against a real repository without modifying it:
1. Resource efficiency: deterministic Stage-0 triage skips boilerplate/config/vendor
   essay loops, producing a repo-wide "What" summary (1 LLM call) and module-level
   "Why" dossiers (1 LLM call per active code module).
2. "Why" over "What": feeding line-numbered HEAD source code, full multiline
   comment/docstring admissions (filtering out non-comment string literals),
   in-repo design notes, and actual per-commit unified diffs into a HEAD-backward
   "4am On-Call Field Guide" prompt recovers design intent, Chesterton's Fences,
   landmines, and abandoned dead ends.
"""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tokenize
from typing import Callable
import warnings

from ulid import ULID

from antiquarian.backends import NarrativeBackend, get_backend
from antiquarian.models import CommitFeatures
from antiquarian.profile import build_acts, build_author_baselines, build_co_changes
from antiquarian.selection import select_files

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
_ADMISSION_RE = re.compile(
    r"(?:@|\b)(TODO|FIXME|HACK|XXX|ASSUMPTION|BUG)\b\s*:?\s*(.*)"
    r"|\b(problem here)\s*:\s*(.*)",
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
class FilePatch:
    """Per-file diff statistics and unified patch within a commit."""

    file_path: str
    additions: int
    deletions: int
    patch: str


@dataclass(frozen=True)
class RepoCommit:
    """Single-pass mined commit with per-file numstats and unified patches."""

    sha: str
    author: str
    author_email: str
    timestamp: datetime
    message: str
    file_patches: tuple[FilePatch, ...]

    def to_commit_features(self) -> CommitFeatures:
        return CommitFeatures(
            id=str(ULID()),
            git_sha=self.sha,
            jj_change_id=None,
            jj_commit_id=None,
            author=self.author,
            author_email=self.author_email,
            timestamp=self.timestamp,
            hour_of_day=self.timestamp.hour,
            day_of_week=self.timestamp.weekday(),
            message=self.message,
            files_changed=[fp.file_path for fp in self.file_patches],
            additions=sum(fp.additions for fp in self.file_patches),
            deletions=sum(fp.deletions for fp in self.file_patches),
            pr_number=None,
            pr_body=None,
        )


@dataclass(frozen=True)
class CodeAdmission:
    """A multiline comment or docstring admission traced via git blame."""

    file_path: str
    kind: str
    line_number: int
    text: str
    introduced_sha: str
    introduced_by: str
    introduced_date: str
    age_days: int


@dataclass(frozen=True)
class CallTelemetry:
    """Token and payload accounting for a single LLM call."""

    label: str
    prompt_bytes: int
    output_bytes: int
    usage: dict[str, int]


@dataclass(frozen=True)
class SpikeResult:
    """Outputs and telemetry produced by running the v2 spike on a repo."""

    classification: RepoClassification
    what_prompt: str
    what_markdown: str
    why_prompts: dict[str, str]
    why_markdowns: dict[str, str]
    telemetry: tuple[CallTelemetry, ...]


def _read_head_text(repo_path: Path, file_path: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo_path), "show", f"HEAD:{file_path}"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    return res.stdout


def _is_boilerplate_file(file_path: str, content: str) -> bool:
    name = os.path.basename(file_path).lower()
    if name in _BOILERPLATE_NAMES or name.startswith(_BOILERPLATE_PREFIXES):
        return True
    if name.endswith(_BOILERPLATE_SUFFIXES):
        return True
    if name == "__init__.py" and len(content.strip()) == 0:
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


def _is_vendored_file(file_path: str, content: str, commits: list[RepoCommit]) -> bool:
    touching = [
        c for c in commits if any(p.file_path == file_path for p in c.file_patches)
    ]
    declared = _AUTHOR_DECL_RE.search(content)
    if declared and touching:
        decl_lower = declared.group(1).lower()
        git_authors = {c.author.lower() for c in touching}
        if not any(a in decl_lower or decl_lower in a for a in git_authors):
            return True
    if len(touching) == 1 and len(commits) >= 5 and len(content.splitlines()) >= 200:
        patch = next(p for p in touching[0].file_patches if p.file_path == file_path)
        if patch.deletions == 0 and patch.additions >= 200:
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
    repo_path: Path, files: list[str], commits: list[RepoCommit]
) -> RepoClassification:
    """Deterministically partition tracked files before any LLM call."""
    boilerplate: list[str] = []
    context_docs: list[str] = []
    vendored: list[str] = []
    by_module: dict[str, list[str]] = defaultdict(list)

    for fp in sorted(files):
        content = _read_head_text(repo_path, fp)
        if _is_context_doc(fp):
            context_docs.append(fp)
        elif _is_boilerplate_file(fp, content):
            boilerplate.append(fp)
        elif _is_vendored_file(fp, content, commits):
            vendored.append(fp)
        else:
            by_module[_module_key_for_path(fp)].append(fp)

    # Fold pure top-level test directories into root when a single root module exists
    if "tests" in by_module and len(by_module) == 2:
        other = next(k for k in by_module if k != "tests")
        by_module[other].extend(by_module.pop("tests"))

    return RepoClassification(
        boilerplate=tuple(boilerplate),
        context_docs=tuple(context_docs),
        vendored_code=tuple(vendored),
        modules={k: tuple(sorted(v)) for k, v in sorted(by_module.items())},
    )


def _parse_commit_patches(repo_path: Path, sha: str) -> tuple[FilePatch, ...]:
    numstat = subprocess.run(
        ["git", "-C", str(repo_path), "show", "--numstat", "--format=", sha],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    ).stdout
    stats: list[tuple[str, int, int]] = []
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        add_s, del_s, raw_path = parts
        add = int(add_s) if add_s.isdigit() else 0
        dele = int(del_s) if del_s.isdigit() else 0
        stats.append((raw_path, add, dele))

    patches: list[FilePatch] = []
    for raw_path, add, dele in stats:
        clean_path = raw_path.split(" => ")[-1].rstrip("}")
        if "{" in raw_path and " => " in raw_path:
            prefix, rest = raw_path.split("{", 1)
            _, after = rest.split(" => ", 1)
            suffix_part, tail = after.split("}", 1)
            clean_path = f"{prefix}{suffix_part}{tail}"
        diff_out = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "show",
                "--format=",
                "--unified=3",
                sha,
                "--",
                clean_path,
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        ).stdout.strip()
        patches.append(
            FilePatch(
                file_path=clean_path,
                additions=add,
                deletions=dele,
                patch=diff_out,
            )
        )
    return tuple(patches)


def mine_repo_commits(repo_path: Path) -> list[RepoCommit]:
    """Single-pass repository commit mining with exact per-file diffs."""
    sep = "\x1f"
    rec_sep = "\x1e"
    fmt = f"%H{sep}%an{sep}%ae{sep}%cI{sep}%B{rec_sep}"
    raw = subprocess.run(
        ["git", "-C", str(repo_path), "log", "--reverse", f"--format={fmt}"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    ).stdout

    commits: list[RepoCommit] = []
    for record in raw.split(rec_sep):
        record = record.strip()
        if not record:
            continue
        fields = record.split(sep, 4)
        if len(fields) != 5:
            continue
        sha, author, email, iso_ts, msg = fields
        ts = datetime.fromisoformat(iso_ts.strip())
        commits.append(
            RepoCommit(
                sha=sha.strip(),
                author=author.strip(),
                author_email=email.strip(),
                timestamp=ts,
                message=msg.strip(),
                file_patches=_parse_commit_patches(repo_path, sha.strip()),
            )
        )
    return commits


def _python_docstring_ranges(source: str) -> list[tuple[int, str]]:
    """Extract real AST docstrings (module/class/function) with start line numbers."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError:
        return _regex_triple_quote_docstrings(source)

    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                expr = node.body[0]
                out.append((expr.lineno, expr.value.value))
    return out


def _regex_triple_quote_docstrings(source: str) -> list[tuple[int, str]]:
    """Fallback for Python 2 syntax files that fail Python 3 ``ast.parse``."""
    pattern = re.compile(
        r"(?:^\s*(?:def|class)\s+[^\n]+:\s*\n|^\A(?:#[^\n]*\n|\s*\n)*)"
        r'\s*("""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\')',
        re.MULTILINE,
    )
    results: list[tuple[int, str]] = []
    for m in pattern.finditer(source):
        quote_start = m.start(1)
        lineno = source.count("\n", 0, quote_start) + 1
        body = m.group(1)[3:-3]
        results.append((lineno, body))
    return results


def _python_comment_blocks(source: str) -> list[tuple[int, str]]:
    """Group adjacent ``#`` comments using ``tokenize`` (ignores string literals)."""
    comments: list[tuple[int, str]] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError:
        tokens = []
    for tok_type, tok_str, (srow, _), _, _ in tokens:
        if tok_type == tokenize.COMMENT:
            comments.append((srow, tok_str.lstrip("#").strip()))

    if not comments:
        return []
    blocks: list[tuple[int, list[str]]] = []
    cur_start, cur_prev, cur_lines = comments[0][0], comments[0][0], [comments[0][1]]
    for line_no, text in comments[1:]:
        if line_no == cur_prev + 1:
            cur_lines.append(text)
            cur_prev = line_no
        else:
            blocks.append((cur_start, cur_lines))
            cur_start, cur_prev, cur_lines = line_no, line_no, [text]
    blocks.append((cur_start, cur_lines))
    return [(start, "\n".join(lines)) for start, lines in blocks]


def _extract_admissions_from_source(
    file_path: str, source: str
) -> list[tuple[str, int, str]]:
    """Return ``(kind, line_number, full_multiline_text)`` from comments & docstrings only."""
    found: list[tuple[str, int, str]] = []
    regions: list[tuple[int, str]] = []
    if file_path.endswith(".py"):
        regions.extend(_python_comment_blocks(source))
        regions.extend(_python_docstring_ranges(source))
    else:
        for idx, line in enumerate(source.splitlines(), start=1):
            if "#" in line or "//" in line:
                regions.append((idx, line))

    for base_line, block in sorted(regions, key=lambda r: r[0]):
        lines = block.splitlines()
        for offset, line in enumerate(lines):
            m = _ADMISSION_RE.search(line)
            if not m:
                continue
            kind = (m.group(1) or m.group(3) or "NOTE").upper()
            first = (m.group(2) or m.group(4) or "").strip()
            tail: list[str] = [first] if first else []
            for follow in lines[offset + 1 :]:
                stripped = follow.strip()
                if not stripped or _ADMISSION_RE.search(stripped):
                    break
                tail.append(stripped)
            found.append((kind, base_line + offset, " ".join(tail).strip()))
    return found


def _blame_single_line(
    repo_path: Path, file_path: str, line_no: int
) -> tuple[str, str, datetime]:
    out = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "blame",
            "--porcelain",
            f"-L{line_no},{line_no}",
            "--",
            file_path,
        ],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    ).stdout.splitlines()
    sha = out[0].split()[0]
    author = "unknown"
    ts = datetime.now(timezone.utc)
    for ln in out[1:]:
        if ln.startswith("author "):
            author = ln[len("author ") :]
        elif ln.startswith("author-time "):
            ts = datetime.fromtimestamp(int(ln.split()[1]), tz=timezone.utc)
    return sha, author, ts


def extract_code_admissions(
    repo_path: Path, file_paths: tuple[str, ...], ref_time: datetime
) -> list[CodeAdmission]:
    """Extract multiline comment/docstring admissions without string-literal false positives."""
    out: list[CodeAdmission] = []
    for fp in file_paths:
        source = _read_head_text(repo_path, fp)
        for kind, line_no, text in _extract_admissions_from_source(fp, source):
            sha, author, ts = _blame_single_line(repo_path, fp, line_no)
            age_days = max(0, (ref_time - ts).days)
            out.append(
                CodeAdmission(
                    file_path=fp,
                    kind=kind,
                    line_number=line_no,
                    text=text,
                    introduced_sha=sha,
                    introduced_by=author,
                    introduced_date=ts.date().isoformat(),
                    age_days=age_days,
                )
            )
    return out


WHAT_SUMMARY_SYSTEM_PROMPT = """\
You are Antiquarian, a software historian writing the top-level **Repo Summary ("The History of What")**.

Your reader wants a fast, accurate, high-signal map of what this repository is, how it evolved across its active eras, how its files couple together, where its history went quiet, and who built it.

# Rules
- Ground every claim in the supplied commit ledger, file triage, co-change pairs, acts, and project docs.
- Blameless postmortem voice: direct, concrete, unsentimental. Never use personal attacks ("blame", "fault", "culprit"). Do NOT pad prose with nervous verbal tics ("appears to have", "the evidence suggests") when the code or commit record shows something directly — reserve uncertainty language strictly for genuine gaps.
- Produce exactly these Markdown sections:
  1. `## What This Repository Is` (3-5 sentences: purpose, stack/era, and actual completion state at HEAD)
  2. `## Movements & Timeline` (narrate the project's distinct bursts/acts, key milestones, and pauses with concrete dates and short SHAs)
  3. `## File Map & Coupling Spine` (how active code, vendored dependencies, scratchpads/docs, and boilerplate fit together, anchored in co-change counts)
  4. `## Silences & Dark Windows` (dormancy gaps and where commit messages stopped carrying signal)
  5. `## Dramatis Personae` (1-2 crisp sentences per human author and any vendored upstream author)
"""


WHY_DOSSIER_SYSTEM_PROMPT = """\
You are Antiquarian, a software historian writing a **HEAD-Backward Module "Why" Dossier (4am On-Call Field Guide)**.

Unlike a chronological changelog ("On date X commit Y added Z"), you work **backwards from the code at `HEAD`** using the commit diffs, inline comments/docstrings, and design scratchpads to explain **WHY the code is shaped the way it is today, where its hidden traps sit, and what dead ends were already tried**.

# Rules
- Start from `HEAD` reality, NOT commit #1 throat-clearing. Cite exact `file:line` numbers from the line-numbered `HEAD` listings and exact 7-8 char commit SHAs from the diffs.
- Distinguish clearly between code authored in this repo vs. vendored third-party files.
- Reconstruct opaque commits (e.g. "fix", "cleanup", "no idea") by reading their actual unified diff hunks — tell the reader what the diff *actually did* and why.
- Blameless postmortem voice: charitable toward the human working under real constraints, **razor-sharp about technical reality**. If a refactor, PEP8 pass, or unfinished migration broke a code path, left dead lines, or created a silent failure in `HEAD`, state it plainly with `file:line` and SHA. Do NOT repeat boilerplate hedging ("appears to have", "the evidence suggests") when the code and diff prove the fact directly.

# Required Markdown Sections
1. `## Current Reality vs. Original Pitch`
   Compare what the module actually does at `HEAD` against the original design notes / README pitch. Call out major pivots (e.g. API format changes, scope shifts, OS migration).
2. `## Chesterton's Fences (Do Not Rip Out Lightly)`
   Specific non-obvious guards, regexes, lifecycle hooks, object splits, or workarounds in `HEAD` (`file:line`) — paired with the exact commit/constraint that forced them into existence.
3. `## Landmines & Half-Finished Seams in HEAD`
   Concrete places where `HEAD` currently misbehaves, contradicts its own comments, swallows results, or sits mid-migration between two designs (`file:line` + introducing commit SHA).
4. `## Graveyard & Reversals (Already Tried — Don't Re-invent)`
   Libraries, URL schemes, architectures, or features that existed in earlier commits or design notes and were removed or abandoned — and the concrete technical friction that killed them.
5. `## Implicit Couplings, Open Admissions & Dark Spots`
   Behavioral co-change rules, aged multiline `TODO`/`FIXME` admissions (preserving environment/OS clues), and any choices whose *why* remains genuinely unrecoverable even after reading the diffs.
"""


def _number_lines(text: str) -> str:
    return "\n".join(f"{i:4d} | {line}" for i, line in enumerate(text.splitlines(), 1))


def _summarize_vendored_file(repo_path: Path, file_path: str) -> str:
    text = _read_head_text(repo_path, file_path)
    preview = "\n".join(text.splitlines()[:55])
    return (
        f"### Vendored dependency: `{file_path}` ({len(text.splitlines())} lines total)\n"
        f"First 55 lines (provenance & module docstring):\n```python\n{preview}\n```"
    )


def build_what_summary_prompt(
    repo_path: Path,
    classification: RepoClassification,
    commits: list[RepoCommit],
) -> str:
    features = [c.to_commit_features() for c in commits]
    acts = build_acts(features)
    co_changes = build_co_changes(features)
    baselines = build_author_baselines(features)

    lines = [
        f"# Repository: `{repo_path.name}`",
        f"- Total commits: {len(commits)}",
        f"- Active code modules: { {k: list(v) for k, v in classification.modules.items()} }",
        f"- Vendored third-party files (0 standalone essays): {list(classification.vendored_code)}",
        f"- Context docs / scratchpads: {list(classification.context_docs)}",
        f"- Skipped boilerplate/static files (0 LLM calls): {list(classification.boilerplate)}",
        "",
        "## Structural Acts (`profile.build_acts`)",
    ]
    for a in acts:
        lines.append(
            f"- Act {a.index}: {a.start.date().isoformat()} → {a.end.date().isoformat()} "
            f"({a.commit_count} commits, confidence={a.boundary_confidence}, signals={list(a.signals)})"
        )

    lines.append("\n## Author Baselines")
    for name, b in baselines.items():
        lines.append(
            f"- {name}: {b.sample_size} commits over {b.tenure_days}d ({b.commit_share:.0%}), "
            f"median msg {b.median_message_len} chars, typical hours {b.typical_hours}"
        )

    lines.append("\n## Top Co-Change Pairs")
    for cc in co_changes[:15]:
        lines.append(
            f"- `{cc.file_a}` ↔ `{cc.file_b}`: {cc.count} co-changes "
            f"(last {cc.last_co_changed_at.date().isoformat()})"
        )

    lines.append("\n## In-Repo Context Docs at HEAD")
    for doc_path in classification.context_docs:
        lines.append(
            f"### `{doc_path}`\n```\n{_read_head_text(repo_path, doc_path)}\n```"
        )

    for v_path in classification.vendored_code:
        lines.append(_summarize_vendored_file(repo_path, v_path))

    lines.append("\n## Complete Chronological Commit Ledger (per-file numstats)")
    for idx, c in enumerate(commits, 1):
        stats = ", ".join(
            f"{p.file_path}(+{p.additions}/-{p.deletions})" for p in c.file_patches
        )
        msg_one = " / ".join(ln.strip() for ln in c.message.splitlines() if ln.strip())
        lines.append(
            f"{idx:2d}. `{c.sha[:8]}` ({c.timestamp.strftime('%Y-%m-%d %H:%M')}, {c.author}) "
            f"[{stats}] — {msg_one}"
        )

    return "\n".join(lines)


def build_why_dossier_prompt(
    repo_path: Path,
    module_name: str,
    module_files: tuple[str, ...],
    classification: RepoClassification,
    commits: list[RepoCommit],
) -> str:
    ref_time = commits[-1].timestamp if commits else datetime.now(timezone.utc)
    admissions = extract_code_admissions(repo_path, module_files, ref_time)
    co_changes = build_co_changes([c.to_commit_features() for c in commits])
    watched = set(module_files) | set(classification.context_docs)

    lines = [
        f"# Module `{module_name}` in `{repo_path.name}`",
        f"Active module files: {list(module_files)}",
        "",
        "## 1. Current `HEAD` Source Code (Line-Numbered Ground Truth)",
    ]
    for fp in module_files:
        lines.append(
            f"### `{fp}` at HEAD\n```\n{_number_lines(_read_head_text(repo_path, fp))}\n```"
        )

    if classification.vendored_code:
        lines.append("\n## 2. Vendored Dependencies in Tree")
        for vp in classification.vendored_code:
            lines.append(_summarize_vendored_file(repo_path, vp))

    if classification.context_docs:
        lines.append("\n## 3. Design Notes & Scratchpads at HEAD")
        for dp in classification.context_docs:
            lines.append(f"### `{dp}`\n```\n{_read_head_text(repo_path, dp)}\n```")

    lines.append(
        "\n## 4. Comment & Docstring Admissions (Blamed, String-Literals Excluded)"
    )
    if admissions:
        for adm in admissions:
            lines.append(
                f"- `{adm.file_path}:{adm.line_number}` [{adm.kind}] "
                f"(planted in `{adm.introduced_sha[:8]}` on {adm.introduced_date} by {adm.introduced_by}): "
                f"{adm.text}"
            )
    else:
        lines.append("- None in active module files.")

    lines.append("\n## 5. Co-Change Couplings Touching This Module")
    for cc in co_changes[:15]:
        if cc.file_a in module_files or cc.file_b in module_files:
            lines.append(f"- `{cc.file_a}` ↔ `{cc.file_b}` ({cc.count} commits)")

    lines.append(
        "\n## 6. Commit Diff Ledger (Actual Unified Diffs Touching Module & Notes)"
    )
    for idx, c in enumerate(commits, 1):
        relevant = [
            p
            for p in c.file_patches
            if p.file_path in watched or p.file_path == "requirements.txt"
        ]
        if not relevant:
            continue
        lines.append(
            f"### Commit [{idx}] `{c.sha[:8]}` — {c.timestamp.strftime('%Y-%m-%d %H:%M')} — {c.author}\n"
            f"Message: {c.message}"
        )
        for p in relevant:
            lines.append(
                f"#### `{p.file_path}` (+{p.additions}/-{p.deletions})\n```diff\n{p.patch}\n```"
            )

    return "\n".join(lines)


def run_v2_spike(
    repo_path: Path,
    *,
    backend: NarrativeBackend,
    log: Callable[[str], None] = lambda _: None,
) -> SpikeResult:
    """Execute Stage 0 (triage/mine), Stage 1 (What), and Stage 2 (Why) on *repo_path*."""
    repo_path = repo_path.resolve()
    files = select_files(repo_path)
    commits = mine_repo_commits(repo_path)
    classification = classify_repo_files(repo_path, files, commits)

    log(
        f"[stage-0] {len(files)} tracked files → "
        f"{len(classification.modules)} active module(s) {list(classification.modules)}, "
        f"{len(classification.vendored_code)} vendored {list(classification.vendored_code)}, "
        f"{len(classification.context_docs)} context doc(s) {list(classification.context_docs)}, "
        f"{len(classification.boilerplate)} skipped boilerplate {list(classification.boilerplate)}"
    )

    telemetry: list[CallTelemetry] = []
    what_prompt = build_what_summary_prompt(repo_path, classification, commits)
    log(
        f"[stage-1] synthesizing Repo 'What' Summary ({len(what_prompt):,} bytes prompt)..."
    )
    what_md = backend.synthesize(WHAT_SUMMARY_SYSTEM_PROMPT, what_prompt, log=log)
    telemetry.append(
        CallTelemetry(
            label="repo-what-summary",
            prompt_bytes=len(what_prompt.encode("utf-8")),
            output_bytes=len(what_md.encode("utf-8")),
            usage=dict(getattr(backend, "last_usage", {})),
        )
    )

    why_prompts: dict[str, str] = {}
    why_mds: dict[str, str] = {}
    for mod_name, mod_files in classification.modules.items():
        prompt = build_why_dossier_prompt(
            repo_path, mod_name, mod_files, classification, commits
        )
        why_prompts[mod_name] = prompt
        log(
            f"[stage-2] synthesizing Module '{mod_name}' Why-Dossier "
            f"for {list(mod_files)} ({len(prompt):,} bytes prompt)..."
        )
        md = backend.synthesize(WHY_DOSSIER_SYSTEM_PROMPT, prompt, log=log)
        why_mds[mod_name] = md
        telemetry.append(
            CallTelemetry(
                label=f"why-dossier:{mod_name}",
                prompt_bytes=len(prompt.encode("utf-8")),
                output_bytes=len(md.encode("utf-8")),
                usage=dict(getattr(backend, "last_usage", {})),
            )
        )

    return SpikeResult(
        classification=classification,
        what_prompt=what_prompt,
        what_markdown=what_md,
        why_prompts=why_prompts,
        why_markdowns=why_mds,
        telemetry=tuple(telemetry),
    )


def _write_spike_outputs(
    result: SpikeResult, output_dir: Path, dump_prompt: bool
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "01-what-summary.md").write_text(
        result.what_markdown + "\n", encoding="utf-8"
    )
    for mod_name, md in result.why_markdowns.items():
        slug = mod_name.replace("/", "__")
        (output_dir / f"02-why-{slug}.md").write_text(md + "\n", encoding="utf-8")
    if dump_prompt:
        (output_dir / "prompt-what.txt").write_text(
            result.what_prompt, encoding="utf-8"
        )
        for mod_name, prompt in result.why_prompts.items():
            slug = mod_name.replace("/", "__")
            (output_dir / f"prompt-why-{slug}.txt").write_text(prompt, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Antiquarian v2 Why-Dossier spike."
    )
    parser.add_argument("repo", type=Path, help="Target git repository (read-only).")
    parser.add_argument(
        "--backend",
        default="google-ai",
        help="Narrative backend name (default: google-ai).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory to write generated markdown artifacts.",
    )
    parser.add_argument(
        "--dump-prompt",
        action="store_true",
        help="Also write assembled prompts for inspection.",
    )
    args = parser.parse_args(argv)

    def _log(msg: str) -> None:
        print(msg, file=sys.stderr)

    backend = get_backend(args.backend)
    preflight = getattr(backend, "preflight", None)
    if preflight is not None:
        preflight()

    result = run_v2_spike(args.repo, backend=backend, log=_log)
    _write_spike_outputs(result, args.output_dir, args.dump_prompt)

    _log(f"[done] total LLM calls: {len(result.telemetry)}")
    for t in result.telemetry:
        _log(
            f"  - {t.label}: prompt={t.prompt_bytes:,}B output={t.output_bytes:,}B "
            f"usage={t.usage}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
